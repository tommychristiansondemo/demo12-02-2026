"""Class Insights API + chatbot (Bedrock Converse, extended thinking, tool use).
Any signed-in user of the Change Risk Advisor Cognito pool (user or admin) has full access."""
from __future__ import annotations

import json
import logging
import os
import time

import boto3
from botocore.config import Config

import shared as sh

logger = logging.getLogger("class-insights")
logger.setLevel(logging.INFO)
BUCKET = os.environ.get("KNOWLEDGE_BUCKET", "")
BUILDER_FN = os.environ.get("BUILDER_FUNCTION", "")
MODEL_ID = os.environ.get("CHAT_MODEL_ID", "")
REASONING_BUDGET = 1024
MAX_TOOL_ROUNDS = 4
DEADLINE_S = 22  # API Gateway integration limit is 29 s
bedrock = boto3.client("bedrock-runtime", config=Config(read_timeout=25, connect_timeout=2,
                                                        retries={"max_attempts": 1}))
_kb = {"text": None, "at": 0.0}

SYSTEM = """You are "Class Insights", the teaching assistant for a cloud/ML engineering class.
Students ask about the Change Risk Advisor demo application and about you (the Class Insights app).
Ground every answer in PROJECT KNOWLEDGE below and in tool results. If something is not covered,
say so; never invent resource names, numbers or configuration. Prefer concrete facts (stack, resource
type, region, file path, metric). Use tools for anything live: logs, LLM reasoning traces, the model
registry, alarms, resource inventory. Keep answers concise and well structured (short paragraphs,
bullets, small tables are fine; Markdown is rendered). When you show log data, summarise it and
point out what matters. There are no API keys or secrets in this project; never output tokens.
Today is {today}.

PROJECT KNOWLEDGE (projectknowledge.md):
{knowledge}"""


def knowledge(max_age: float = 120.0) -> str:
    if _kb["text"] is None or time.time() - _kb["at"] > max_age:
        _kb["text"] = sh.client("s3").get_object(Bucket=BUCKET, Key="projectknowledge.md")["Body"].read().decode()
        _kb["at"] = time.time()
    return _kb["text"]


# ------------------------------------------------------------------ tools
def tool_query_logs(source: str, minutes: int = 60, filter_text: str = "", limit: int = 20):
    srcs = sh.log_sources()
    if source not in srcs:
        return {"error": f"unknown source; choose one of {sorted(srcs)}"}
    q = "fields @timestamp, @message"
    if filter_text:
        safe = filter_text.replace("/", "\\/")[:100]
        q += f" | filter @message like /(?i){safe}/"
    q += f" | sort @timestamp desc | limit {max(1, min(int(limit), 50))}"
    rows = sh.logs_insights([srcs[source]["log_group"]], q, max(1, min(int(minutes), 10080)))
    for r in rows:
        r["@message"] = r.get("@message", "")[:700]
    return {"source": source, "log_group": srcs[source]["log_group"], "rows": rows}


def tool_llm_reasoning(app: str = "all", limit: int = 5, minutes: int = 10080):
    srcs = sh.log_sources()
    groups = [srcs[k]["log_group"] for k in ("advisor-api-lambda", "insights-chat-lambda") if k in srcs]
    q = ("fields @timestamp, app, feature, model, user, prompt, reasoning, response, input_tokens, "
         "output_tokens, latency_ms | filter type = \"llm_reasoning\"")
    if app in ("change-risk-advisor", "class-insights-chatbot"):
        q += f" and app = \"{app}\""
    q += f" | sort @timestamp desc | limit {max(1, min(int(limit), 20))}"
    rows = sh.logs_insights(groups, q, max(1, min(int(minutes), 20160)))
    for r in rows:
        for k, n in (("prompt", 1500), ("reasoning", 3000), ("response", 1500)):
            if k in r:
                r[k] = r[k][:n]
    return {"rows": rows}


TOOLS = {
    "query_logs": (tool_query_logs, "Fetch recent CloudWatch log events from one project log source. "
                   "Use list_log_sources first if unsure of the name.", {
                       "source": {"type": "string", "description": "log source name, e.g. advisor-api-lambda"},
                       "minutes": {"type": "integer", "description": "look-back window in minutes (default 60, max 10080)"},
                       "filter_text": {"type": "string", "description": "optional case-insensitive text to match, e.g. ERROR"},
                       "limit": {"type": "integer", "description": "max events (default 20, max 50)"}}, ["source"]),
    "get_llm_reasoning": (tool_llm_reasoning, "Fetch recent LLM reasoning traces (extended-thinking text, "
                          "prompt, response, tokens, latency) logged for every LLM call in the Change Risk "
                          "Advisor (prediction summaries) and in this chatbot.", {
                              "app": {"type": "string", "enum": ["all", "change-risk-advisor", "class-insights-chatbot"]},
                              "limit": {"type": "integer", "description": "max traces (default 5, max 20)"},
                              "minutes": {"type": "integer", "description": "look-back window (default 7 days)"}}, []),
    "list_log_sources": (lambda: sh.log_sources(), "List the log sources available to query_logs.", {}, []),
    "get_model_registry": (sh.model_registry, "Live model registry: versions, status, metrics, gate results, "
                           "approvals, latest drift report.", {}, []),
    "get_resource_inventory": (sh.inventory, "Live CloudFormation inventory of every project stack: "
                               "resource counts by type, distinct types, AWS services.", {}, []),
    "get_alarm_states": (sh.alarms, "Live CloudWatch alarm states for the project.", {}, []),
    "get_llm_selection": (sh.llm_selection, "Live LLM selection of the Change Risk Advisor from AWS AppConfig: "
                          "the 8 candidate Bedrock models, the students' quality/cost/latency weights, the model "
                          "currently used for summaries, who changed it, and the last evaluation (measured latency, "
                          "cost and the switch decision).", {}, []),
    "get_training_runs": (sh.training_runs, "Recent training pipeline (Step Functions) executions.", {}, []),
}


def tool_config():
    return {"tools": [{"toolSpec": {"name": n, "description": d, "inputSchema": {"json": {
        "type": "object", "properties": props, "required": req}}}} for n, (_, d, props, req) in TOOLS.items()]}


def run_tool(name, args):
    fn = TOOLS[name][0]
    try:
        return sh.redact_obj(fn(**(args or {})))
    except Exception as e:  # noqa: BLE001
        logger.warning("tool failed", exc_info=True)
        return {"error": f"{type(e).__name__}: {e}"[:300]}


def chat(body, user):
    msgs = body.get("messages") or []
    if not msgs or len(msgs) > 20:
        return 400, {"message": "messages must contain 1-20 items"}
    convo = [{"role": m["role"], "content": [{"text": str(m["content"])[:4000]}]}
             for m in msgs if m.get("role") in ("user", "assistant") and m.get("content")]
    if not convo or convo[-1]["role"] != "user":
        return 400, {"message": "last message must be from the user"}
    question = convo[-1]["content"][0]["text"]
    system = [{"text": SYSTEM.format(today=time.strftime("%Y-%m-%d"), knowledge=knowledge())}]
    t_start = time.time()
    calls, reasoning_all = [], []
    answer = ""
    for rnd in range(MAX_TOOL_ROUNDS + 1):
        allow_tools = rnd < MAX_TOOL_ROUNDS and time.time() - t_start < DEADLINE_S - 8
        kw = {"toolConfig": tool_config()} if allow_tools or any("toolUse" in c for m in convo for c in m["content"]) else {}
        if kw and not allow_tools:  # out of budget: ask for a final answer (same user turn)
            convo[-1]["content"].append({"text": "Time is up for tools: answer now with what you have."})
        t0 = time.time()
        out = bedrock.converse(modelId=MODEL_ID, system=system, messages=convo,
                               inferenceConfig={"maxTokens": 3000}, **kw,
                               additionalModelRequestFields={"thinking": {"type": "enabled",
                                                                          "budget_tokens": REASONING_BUDGET}})
        msg = out["output"]["message"]
        convo.append(msg)
        text = "".join(c.get("text", "") for c in msg["content"])
        reasoning = "".join(c["reasoningContent"]["reasoningText"].get("text", "")
                            for c in msg["content"] if "reasoningContent" in c)
        uses = [c["toolUse"] for c in msg["content"] if "toolUse" in c]
        reasoning_all.append(reasoning)
        logger.info("llm_reasoning", extra={
            "type": "llm_reasoning", "app": "class-insights-chatbot", "feature": "chat", "round": rnd,
            "model": MODEL_ID, "user": user, "prompt": question[:6000],
            "reasoning": reasoning[:12000], "response": text[:4000],
            "tool_calls": json.dumps([{"name": u["name"], "input": u["input"]} for u in uses])[:1000],
            "input_tokens": out["usage"]["inputTokens"], "output_tokens": out["usage"]["outputTokens"],
            "latency_ms": round((time.time() - t0) * 1000)})
        if out["stopReason"] != "tool_use" or not uses:
            answer = text
            break
        results = []
        for u in uses:
            res = run_tool(u["name"], u["input"])
            calls.append({"name": u["name"], "input": u["input"], "result": res})
            results.append({"toolResult": {"toolUseId": u["toolUseId"],
                                           "content": [{"text": json.dumps(res, default=str)[:30000]}]}})
        convo.append({"role": "user", "content": results})
    return 200, {"answer": answer or "(no answer)", "tool_calls": calls, "reasoning": reasoning_all,
                 "model": MODEL_ID, "elapsed_ms": round((time.time() - t_start) * 1000)}


# ------------------------------------------------------------------ routes
def respond(status, body):
    return {"statusCode": status, "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
            "body": json.dumps(body, default=str)}


def handler(event, context):
    route = (event.get("httpMethod"), event.get("resource"))
    claims = (event.get("requestContext", {}).get("authorizer") or {}).get("claims") or {}
    user = claims.get("cognito:username", "anonymous")
    qs = event.get("queryStringParameters") or {}
    try:
        if route == ("GET", "/api/health"):
            return respond(200, {"status": "ok", "model": MODEL_ID})
        if route == ("POST", "/api/chat"):
            return respond(*chat(json.loads(event.get("body") or "{}"), user))
        if route == ("GET", "/api/knowledge"):
            obj = sh.client("s3").get_object(Bucket=BUCKET, Key="projectknowledge.md")
            return respond(200, {"markdown": obj["Body"].read().decode(), "updated": str(obj["LastModified"])})
        if route == ("POST", "/api/knowledge/refresh"):
            sh.client("lambda").invoke(FunctionName=BUILDER_FN, InvocationType="Event", Payload=b"{}")
            return respond(202, {"started": True})
        if route == ("GET", "/api/log-sources"):
            return respond(200, {"sources": sh.log_sources()})
        if route == ("GET", "/api/logs"):
            return respond(200, tool_query_logs(qs.get("source", ""), int(qs.get("minutes", 60)),
                                                qs.get("filter", ""), int(qs.get("limit", 50))))
        if route == ("GET", "/api/reasoning"):
            return respond(200, tool_llm_reasoning(qs.get("app", "all"), int(qs.get("limit", 10))))
        if route == ("GET", "/api/inventory"):
            return respond(200, sh.inventory())
        return respond(404, {"message": "not found"})
    except Exception:  # noqa: BLE001
        logger.exception("unhandled error", extra={"route": route[1]})
        return respond(500, {"message": "internal error", "request_id": getattr(context, "aws_request_id", None)})
