#!/usr/bin/env python3
"""End-to-end smoke test against https://demo.awsteach.com.
Self-registers throwaway user + admin accounts via the public Cognito API (the
same path students use), exercises every route, then deletes those accounts."""
import json
import sys
import time
import urllib.error
import urllib.request

import boto3

BASE = sys.argv[1] if len(sys.argv) > 1 else "https://demo.awsteach.com"
RESULTS = []


def http(method, path, token=None, body=None, base=BASE):
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "change-risk-smoke/1.0")
    if token:
        req.add_header("Authorization", token)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw.decode())
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode(errors="replace")


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")


def main():
    st, html = http("GET", "/")
    check("SPA served over HTTPS", st == 200 and "Training demo" in html, f"status {st}")
    st, cfg = http("GET", "/config.json")
    check("config.json", st == 200 and "clientId" in cfg)
    st, h = http("GET", "/api/health")
    check("health endpoint (public)", st == 200 and h.get("status") == "ok", json.dumps(h))
    st, _ = http("POST", "/api/predict", body={})
    check("predict requires auth", st == 401, f"status {st}")

    idp = boto3.client("cognito-idp", region_name=cfg["region"])
    stamp = int(time.time())
    users = {}
    for role in ("user", "admin"):
        name = f"smoke-{role}-{stamp}"
        idp.sign_up(ClientId=cfg["clientId"], Username=name, Password="smoke1",
                    UserAttributes=[{"Name": "custom:role", "Value": role}])
        tok = idp.initiate_auth(ClientId=cfg["clientId"], AuthFlow="USER_PASSWORD_AUTH",
                                AuthParameters={"USERNAME": name, "PASSWORD": "smoke1"}
                                )["AuthenticationResult"]["IdToken"]
        users[role] = (name, tok)
    check("self-registration (no email, 6-char password) as user and admin", len(users) == 2)
    utok, atok = users["user"][1], users["admin"][1]
    try:
        change = {"service_tier": 1, "change_type": "schema", "lines_changed": 900,
                  "files_changed": 22, "test_coverage_delta": -3.5, "has_rollback_plan": False,
                  "deploy_window": "freeze_exception", "author_tenure_months": 14,
                  "recent_incidents_30d": 3}
        st, p = http("POST", "/api/predict", utok, change)
        check("predict", st == 200 and 0 < p.get("probability", -1) < 1,
              f"p={p.get('probability')} band={p.get('risk_band')} model={p.get('model_version')} "
              f"latency={p.get('latency_ms')}ms")
        check("explanations + mitigations", len(p.get("factors", [])) >= 3 and p.get("mitigations"),
              ", ".join(f["feature"] for f in p.get("factors", [])[:3]))
        st, bad = http("POST", "/api/predict", utok, {**change, "service_tier": 9})
        check("OpenAPI request validation rejects bad input", st == 400, str(bad)[:120])
        st, s = http("POST", f"/api/predictions/{p['prediction_id']}/summary", utok)
        check("plain-English summary", st == 200 and len(s.get("summary", "")) > 40,
              f"source={s.get('source')}")
        st, lm = http("GET", "/api/llm", utok)
        rk = lm.get("ranking", []) if isinstance(lm, dict) else []
        check("LLM selection: 8 ranked models from >=4 vendors (AppConfig)",
              st == 200 and len(rk) == 8 and len({r["vendor"] for r in rk}) >= 4
              and sum(lm["weights"].values()) == 100,
              f"live={lm.get('activeModelName')} weights={lm.get('weights')} top={rk[0]['name'] if rk else None}")
        st, _ = http("POST", "/api/llm/evaluate", utok, {"weights": {"quality": 50, "cost": 30, "latency": 30}})
        check("LLM evaluate rejects weights that don't add to 100", st == 400, f"status {st}")
        st, o = http("POST", f"/api/predictions/{p['prediction_id']}/outcome", utok, {"incident": True})
        check("feedback outcome", st == 200 and o.get("recorded"))
        st, hist = http("GET", "/api/predictions", utok)
        check("prediction history", st == 200 and any(i["id"] == p["prediction_id"] for i in hist["items"]))
        st, m = http("GET", "/api/models", utok)
        check("model registry", st == 200 and m.get("production"), f"production={m.get('production')}")
        st, card = http("GET", f"/api/models/{m['production']}", utok)
        check("model card", st == 200 and "Model card" in (card.get("card_markdown") or ""))
        st, _ = http("POST", "/api/admin/retrain", utok, {})
        check("user cannot call admin routes", st == 403, f"status {st}")
        st, r = http("GET", "/api/admin/runs", atok)
        check("admin: training runs", st == 200 and "runs" in r, f"{len(r.get('runs', []))} runs")
        st, d = http("GET", "/api/admin/drift", atok)
        check("admin: drift report", st == 200)
    finally:
        for name, _ in users.values():
            idp.admin_delete_user(UserPoolId=cfg["userPoolId"], Username=name)
        print("cleaned up smoke-test accounts")
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
