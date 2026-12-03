#!/usr/bin/env python3
"""End-to-end smoke test for Class Insights. Registers a throwaway *user* (not admin) in the
main app's pool to prove any user type has full access, then deletes it."""
import json
import sys
import time
import urllib.error
import urllib.request

import boto3

MAIN, INS = "https://demo.awsteach.com", "https://demo-insights.awsteach.com"
RESULTS = []


def http(method, url, token=None, body=None, timeout=60):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "User-Agent": "insights-smoke/1.0",
                                          **({"Authorization": token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw.decode())
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode(errors="replace")


def check(name, ok, detail=""):
    ok = bool(ok)
    RESULTS.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")


def main():
    st, html = http("GET", INS + "/")
    check("Insights SPA over HTTPS", st == 200 and "Class Insights" in html)
    st, main_html = http("GET", MAIN + "/")
    check("main app links to Class Insights", "demo-insights.awsteach.com" in main_html + http("GET", MAIN + "/app.js")[1])
    st, h = http("GET", INS + "/api/health")
    check("Insights health (public)", st == 200, json.dumps(h))
    st, _ = http("GET", INS + "/api/knowledge")
    check("Insights API requires sign-in", st == 401, f"status {st}")

    cfg = http("GET", MAIN + "/config.json")[1]
    idp = boto3.client("cognito-idp", region_name=cfg["region"])
    name = f"smoke-insights-{int(time.time())}"
    idp.sign_up(ClientId=cfg["clientId"], Username=name, Password="smoke1",
                UserAttributes=[{"Name": "custom:role", "Value": "user"}])
    tok = idp.initiate_auth(ClientId=cfg["clientId"], AuthFlow="USER_PASSWORD_AUTH",
                            AuthParameters={"USERNAME": name, "PASSWORD": "smoke1"})["AuthenticationResult"]["IdToken"]
    try:
        # produce one main-app LLM call so a reasoning trace exists
        st, p = http("POST", MAIN + "/api/predict", tok, {
            "service_tier": 1, "change_type": "schema", "lines_changed": 900, "files_changed": 22,
            "test_coverage_delta": -3.5, "has_rollback_plan": False, "deploy_window": "freeze_exception",
            "author_tenure_months": 14, "recent_incidents_30d": 3})
        st, s = http("POST", f"{MAIN}/api/predictions/{p['prediction_id']}/summary", tok)
        check("main app summary via Bedrock (with extended thinking)", st == 200 and s.get("source") == "bedrock",
              f"source={s.get('source')}")
        st, k = http("GET", INS + "/api/knowledge", tok)
        check("projectknowledge.md served (main-app *user* token accepted)", st == 200 and "APPENDIX" in k.get("markdown", ""),
              f"{len(k.get('markdown', ''))} bytes, updated {k.get('updated')}")
        st, srcs = http("GET", INS + "/api/log-sources", tok)
        check("log sources", st == 200 and "advisor-api-lambda" in srcs.get("sources", {}), f"{len(srcs.get('sources', {}))} sources")
        st, lg = http("GET", INS + "/api/logs?source=advisor-api-lambda&minutes=60&limit=5", tok)
        check("log query", st == 200 and len(lg.get("rows", [])) > 0, f"{len(lg.get('rows', []))} rows")
        st, inv = http("GET", INS + "/api/inventory", tok)
        check("inventory", st == 200 and inv.get("distinct_resource_types", 0) > 20,
              f"{inv.get('total_resources')} resources, {inv.get('distinct_aws_resource_types')} AWS types")
        time.sleep(5)  # Logs Insights ingestion lag
        st, rs = http("GET", INS + "/api/reasoning?app=change-risk-advisor&limit=3", tok)
        rows = rs.get("rows", []) if isinstance(rs, dict) else []
        check("main-app LLM reasoning trace visible", st == 200 and rows and rows[0].get("reasoning"),
              (rows[0].get("reasoning", "")[:100] + "…") if rows else "no rows")
        for q, must in [("Where does the training data come from?", "synthetic"),
                        ("How many different types of AWS resources are in use?", ""),
                        ("Which LLM is in use?", "haiku"),
                        ("Which LLM is live right now for prediction summaries, and what weights are configured in AppConfig?", "appconfig"),
                        ("Show me the most recent LLM reasoning trace from the Change Risk Advisor.", "")]:
            t0 = time.time()
            st, r = http("POST", INS + "/api/chat", tok, {"messages": [{"role": "user", "content": q}]})
            ans = r.get("answer", "") if isinstance(r, dict) else str(r)
            tools = [t["name"] for t in r.get("tool_calls", [])] if isinstance(r, dict) else []
            check(f"chat: {q}", st == 200 and len(ans) > 40 and must in ans.lower(),
                  f"{time.time() - t0:.1f}s tools={tools} :: {ans[:160].replace(chr(10), ' ')}…")
        st, rs = http("GET", INS + "/api/reasoning?app=class-insights-chatbot&limit=1", tok)
        check("chatbot's own reasoning trace logged", st == 200 and rs.get("rows"), "")
    finally:
        idp.admin_delete_user(UserPoolId=cfg["userPoolId"], Username=name)
    print(f"\n{sum(RESULTS)}/{len(RESULTS)} checks passed")
    sys.exit(0 if all(RESULTS) else 1)


if __name__ == "__main__":
    main()
