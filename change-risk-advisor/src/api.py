"""API Lambda (REST API proxy integration). Request bodies are validated by
API Gateway against the OpenAPI schema before reaching this code."""
from __future__ import annotations

import datetime as dt
import json
import os
import time
import uuid

import boto3
from boto3.dynamodb.conditions import Key

import common as c
import llm_select as llm
import riskmodel as rm

sfn = boto3.client("stepfunctions")
lam = boto3.client("lambda")
TRAIN_STATE_MACHINE = os.environ.get("TRAIN_STATE_MACHINE", "")
DRIFT_FUNCTION = os.environ.get("DRIFT_FUNCTION", "")
BEDROCK_MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "")  # fallback if AppConfig is unreachable
TTL_DAYS = 30
LOCK_KEY = "_llm_eval_lock"


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def resp(status: int, body) -> dict:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff"},
        "body": json.dumps(body, default=str),
    }


def claims(event) -> dict:
    cl = (event.get("requestContext", {}).get("authorizer") or {}).get("claims") or {}
    raw = cl.get("cognito:groups", "")
    groups = [g for g in raw.strip("[]").replace(",", " ").split() if g]
    return {"sub": cl.get("sub"), "username": cl.get("cognito:username", "unknown"),
            "groups": groups, "is_admin": "admin" in groups}


def require_admin(user):
    if not user["is_admin"]:
        raise HttpError(403, "admin group required")


def body(event) -> dict:
    try:
        return json.loads(event.get("body") or "{}")
    except json.JSONDecodeError as e:
        raise HttpError(400, "invalid JSON") from e


# ------------------------------------------------------------------ routes
def health(event, user):
    try:
        v = c.production_version()
        return 200, {"status": "ok", "production_model": v, "region": c.REGION,
                     "time": dt.datetime.now(dt.timezone.utc).isoformat()}
    except Exception:  # noqa: BLE001
        c.logger.exception("health check dependency failure")
        return 503, {"status": "degraded"}


def predict(event, user):
    t0 = time.perf_counter()
    try:
        r = rm.normalize(body(event))
    except (KeyError, ValueError, TypeError) as e:
        raise HttpError(400, f"invalid input: {e}") from e
    version, model = c.production_model()
    if not model:
        raise HttpError(503, "no production model approved yet")
    e = rm.explain(model, r)
    p = e["probability"]
    mit = rm.mitigations(model, r, p)
    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
    now = dt.datetime.now(dt.timezone.utc)
    pid = str(uuid.uuid4())
    result = {
        "prediction_id": pid, "model_version": version,
        "probability": round(p, 4), "risk_band": rm.risk_band(p),
        "base_probability": round(e["base_probability"], 4),
        "factors": e["factors"], "mitigations": mit, "latency_ms": latency_ms,
        "created_at": now.isoformat(timespec="seconds"),
    }
    c.predictions_table().put_item(Item=c.to_ddb({
        "id": pid, "userSub": user["sub"], "username": user["username"],
        "ts": result["created_at"], "day": now.strftime("%Y-%m-%d"),
        "epoch": int(now.timestamp()), "inputs": r, **{k: result[k] for k in (
            "model_version", "probability", "risk_band", "factors", "mitigations", "latency_ms")},
        "expiresAt": int(now.timestamp()) + TTL_DAYS * 86400,
    }))
    c.emf({"Predictions": (1, "Count"), "PredictionLatency": (latency_ms, "Milliseconds"),
           "RiskScore": (p, "None")})
    c.logger.info("prediction", extra={"prediction_id": pid, "model_version": version,
                                       "probability": round(p, 4), "latency_ms": latency_ms})
    return 200, result


def _get_prediction(pid, user):
    item = c.predictions_table().get_item(Key={"id": pid}).get("Item")
    if not item or (item["userSub"] != user["sub"] and not user["is_admin"]):
        raise HttpError(404, "prediction not found")
    return item


def list_predictions(event, user):
    q = c.predictions_table().query(
        IndexName="byUser", KeyConditionExpression=Key("userSub").eq(user["sub"]),
        ScanIndexForward=False, Limit=25)
    keep = ("id", "ts", "inputs", "probability", "risk_band", "model_version", "outcome",
            "latency_ms")
    return 200, {"items": [{k: i.get(k) for k in keep} for i in c.from_ddb(q["Items"])]}


def record_outcome(event, user):
    pid = event["pathParameters"]["id"]
    _get_prediction(pid, user)
    b = body(event)
    incident = bool(b["incident"])
    c.set_attrs(c.predictions_table(), {"id": pid}, {
        "outcome": incident, "outcomeAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "outcomeBy": user["username"], "outcomeNote": str(b.get("note", ""))[:500]})
    c.emf({"OutcomesRecorded": (1, "Count")})
    return 200, {"prediction_id": pid, "incident": incident, "recorded": True}


def _template_summary(item) -> str:
    f = item["factors"][:3]
    drivers = ", ".join(f"{x['label'].lower()} ({x['direction']} risk ×{x['odds_multiplier']} odds)"
                        for x in f)
    s = (f"This change has an estimated {float(item['probability']):.0%} chance of causing an "
         f"incident ({item['risk_band']} risk). The biggest drivers are {drivers}.")
    if item.get("mitigations"):
        m = item["mitigations"][0]
        s += (f" The most effective mitigation is to {m['action'][0].lower()}{m['action'][1:]}, "
              f"which lowers the estimate to {float(m['new_probability']):.0%}.")
    return s


def _summary_model() -> dict | None:
    """The live model comes from AppConfig (llm-preferences.activeModel -> llm-catalog)."""
    try:
        return llm.active_model()
    except Exception:  # noqa: BLE001 - fall back to the deploy-time model
        c.logger.warning("AppConfig unavailable, using BEDROCK_MODEL_ID", exc_info=True)
        if not BEDROCK_MODEL_ID:
            return None
        return {"key": "fallback", "name": BEDROCK_MODEL_ID, "vendor": "?", "modelId": BEDROCK_MODEL_ID,
                "extendedThinking": "anthropic" in BEDROCK_MODEL_ID}


def summary(event, user):
    pid = event["pathParameters"]["id"]
    item = c.from_ddb(_get_prediction(pid, user))
    model = _summary_model()
    cached = item.get("summaryModel") or {}
    # reuse a cached summary only while the same LLM is live, so a model switch is visible
    if item.get("summary") and (item.get("summarySource") != "bedrock" or not model
                                or cached.get("modelId") == model["modelId"]):
        return 200, {"summary": item["summary"], "source": item.get("summarySource", "cached"),
                     "model": item.get("summaryModel")}
    text, source = None, "template"
    if model:
        try:
            facts = {k: item[k] for k in ("probability", "risk_band", "inputs", "factors",
                                          "mitigations", "model_version")}
            prompt = json.dumps(facts)
            t0 = time.perf_counter()
            out = llm.bedrock(20).converse(**llm.converse_kwargs(model, llm.SYSTEM_PROMPT, prompt))
            text, reasoning = llm.parse_output(out)
            latency = round((time.perf_counter() - t0) * 1000)
            source = "bedrock"
            # Reasoning log (read by the Class Insights app): one structured event per LLM call.
            c.logger.info("llm_reasoning", extra={
                "type": "llm_reasoning", "app": "change-risk-advisor", "feature": "prediction-summary",
                "model": model["modelId"], "model_name": model["name"], "vendor": model["vendor"],
                "user": user["username"], "prediction_id": pid,
                "system_prompt": llm.SYSTEM_PROMPT, "prompt": prompt[:6000],
                "reasoning": reasoning[:12000] or "(this model does not expose its reasoning)",
                "response": text[:4000], "input_tokens": out["usage"]["inputTokens"],
                "output_tokens": out["usage"]["outputTokens"], "latency_ms": latency})
            c.emf({"SummaryLatency": (latency, "Milliseconds")})
        except Exception:  # noqa: BLE001 - optional feature, fall back
            c.logger.warning("bedrock summary unavailable, using template", exc_info=True)
            text = None
    text = text or _template_summary(item)
    used = {"name": model["name"], "vendor": model["vendor"], "modelId": model["modelId"]} \
        if (model and source == "bedrock") else None
    c.set_attrs(c.predictions_table(), {"id": pid}, {"summary": text, "summarySource": source,
                                                     "summaryModel": used})
    return 200, {"summary": text, "source": source, "model": used}


# ------------------------------------------------------------------ LLM selection (AppConfig)
def _llm_state(prefs: dict, cat: dict) -> dict:
    last = prefs.get("lastEvaluation") or {}
    ranking = llm.rank(cat, prefs["weights"], last.get("measurements"))
    active = next((m for m in cat["models"] if m["key"] == prefs["activeModel"]), {})
    return {"weights": prefs["weights"], "activeModel": prefs["activeModel"],
            "activeModelName": active.get("name"), "activeModelId": active.get("modelId"),
            "updatedBy": prefs.get("updatedBy"), "updatedAt": prefs.get("updatedAt"),
            "lastEvaluation": {k: last.get(k) for k in ("at", "by", "decision", "weights",
                                                         "appconfig")} if last else None,
            "ranking": ranking, "switchMargin": llm.SWITCH_MARGIN,
            "sources": {k: cat.get(k) for k in ("pricingSource", "qualitySource", "latencySource")},
            "appconfig": {"application": "change-risk-advisor", "environment": "demo",
                          "profiles": ["llm-catalog", "llm-preferences"]}}


def llm_get(event, user):
    return 200, _llm_state(llm.preferences(), llm.catalog())


def llm_evaluate(event, user):
    try:
        weights = llm.validate_weights(body(event).get("weights") or {})
    except ValueError as e:
        raise HttpError(400, str(e)) from e
    now = int(time.time())
    t = c.models_table()
    try:  # one evaluation at a time (AppConfig allows one deployment per environment at a time)
        t.put_item(Item={"version": LOCK_KEY, "by": user["username"], "expiresAt": now + 45},
                   ConditionExpression="attribute_not_exists(version) OR expiresAt < :now",
                   ExpressionAttributeValues={":now": now})
    except t.meta.client.exceptions.ConditionalCheckFailedException as e:
        raise HttpError(409, "another student's evaluation is running - try again in a few seconds") from e
    try:
        t0 = time.perf_counter()
        cat, prefs = llm.catalog(), dict(llm.preferences())
        measurements = llm.probe_all(cat)
        ranking = llm.rank(cat, weights, measurements)
        decision = llm.decide(ranking, prefs["activeModel"])
        names = {m["key"]: m["name"] for m in cat["models"]}
        decision.update(fromName=names.get(decision["from"]), toName=names.get(decision["to"]))
        prefs.update(weights=weights, activeModel=decision["to"], updatedBy=user["username"],
                     updatedAt=llm.now_iso())
        prefs["lastEvaluation"] = {"at": prefs["updatedAt"], "by": user["username"],
                                   "weights": weights, "measurements": measurements,
                                   "decision": decision}
        desc = (f"{user['username']}: weights Q{weights['quality']}/C{weights['cost']}/"
                f"L{weights['latency']} -> {decision['toName']}"
                f"{' (switched)' if decision['switch'] else ''}")
        dep = llm.deploy_preferences(prefs, desc)
        prefs["lastEvaluation"]["appconfig"] = dep
    finally:
        t.delete_item(Key={"version": LOCK_KEY})
    took = round((time.perf_counter() - t0) * 1000)
    c.logger.info("llm_selection", extra={
        "type": "llm_selection", "user": user["username"], "weights": weights,
        "decision": decision, "appconfig": dep, "duration_ms": took,
        "ranking": [{k: r[k] for k in ("rank", "name", "score", "subscores", "latencyMs",
                                       "costPerCallUsd", "available")} for r in ranking]})
    c.emf({"LlmEvaluations": (1, "Count"), "LlmSwitches": (int(decision["switch"]), "Count")})
    state = _llm_state(prefs, cat)
    state["evaluation"] = {"durationMs": took, "decision": decision, "appconfig": dep,
                           "samples": {k: v.get("sample") for k, v in measurements.items()}}
    return 200, state


def _model_items():
    items = c.from_ddb(c.models_table().scan()["Items"])
    return sorted((i for i in items if not i["version"].startswith("_")),
                  key=lambda i: -int(i["version"].lstrip("v")))


def list_models(event, user):
    return 200, {"production": c.production_version(), "models": _model_items()}


def get_model(event, user):
    v = event["pathParameters"]["version"]
    item = c.models_table().get_item(Key={"version": v}).get("Item")
    if not item or v.startswith("_"):
        raise HttpError(404, "model not found")
    metrics = c.load_text(f"models/{v}/metrics.json")
    return 200, {"model": c.from_ddb(item), "card_markdown": c.load_text(f"models/{v}/model_card.md"),
                 "metrics": json.loads(metrics) if metrics else None}


def approve(event, user):
    require_admin(user)
    v = event["pathParameters"]["version"]
    t = c.models_table()
    item = c.from_ddb(t.get_item(Key={"version": v}).get("Item") or {})
    if item.get("status") != "PENDING_APPROVAL":
        raise HttpError(409, f"model {v} is not pending approval (status {item.get('status')})")
    if item.get("requestedBy") == user["sub"]:
        raise HttpError(403, "segregation of duties: the admin who requested this training run "
                             "cannot approve it - sign in as a different admin")
    prod = c.production_version()
    if (item.get("comparedTo") or "none") != (prod or "none"):
        c.set_attrs(t, {"version": v}, {"status": "REJECTED_BY_GATE", "gateReasons": [
            f"FAILED: production changed to {prod} after this candidate was evaluated against "
            f"{item.get('comparedTo')}; retrain to compare on the same test set"]})
        raise HttpError(409, f"stale candidate: it was evaluated against {item.get('comparedTo')}, "
                             f"but production is now {prod}. Retrain.")
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    tx = [
        {"Update": {"TableName": c.MODELS_TABLE, "Key": {"version": {"S": v}},
                    "UpdateExpression": "SET #s = :p, approvedBy = :u, approvedAt = :t",
                    "ConditionExpression": "#s = :pending",
                    "ExpressionAttributeNames": {"#s": "status"},
                    "ExpressionAttributeValues": {":p": {"S": "PRODUCTION"}, ":u": {"S": user["username"]},
                                                  ":t": {"S": now}, ":pending": {"S": "PENDING_APPROVAL"}}}},
        {"Put": {"TableName": c.MODELS_TABLE, "Item": {
            "version": {"S": c.PROD_KEY}, "current": {"S": v}, "updatedAt": {"S": now}}}},
    ]
    if prod:
        tx.append({"Update": {"TableName": c.MODELS_TABLE, "Key": {"version": {"S": prod}},
                              "UpdateExpression": "SET #s = :a, archivedAt = :t",
                              "ExpressionAttributeNames": {"#s": "status"},
                              "ExpressionAttributeValues": {":a": {"S": "ARCHIVED"}, ":t": {"S": now}}}})
    c.ddb_client.transact_write_items(TransactItems=tx)
    c.logger.info("model approved", extra={"model_version": v, "approved_by": user["username"],
                                           "previous": prod})
    return 200, {"version": v, "status": "PRODUCTION", "previous_production": prod}


def reject(event, user):
    require_admin(user)
    v = event["pathParameters"]["version"]
    reason = str(body(event).get("reason", ""))[:500]
    try:
        c.set_attrs(c.models_table(), {"version": v},
                    {"status": "REJECTED", "rejectedBy": user["username"], "rejectReason": reason},
                    condition="#status = :pending", cond_values={":pending": "PENDING_APPROVAL"})
    except c.ddb.meta.client.exceptions.ConditionalCheckFailedException as e:
        raise HttpError(409, f"model {v} is not pending approval") from e
    return 200, {"version": v, "status": "REJECTED"}


def retrain(event, user):
    require_admin(user)
    running = sfn.list_executions(stateMachineArn=TRAIN_STATE_MACHINE, statusFilter="RUNNING",
                                  maxResults=1)["executions"]
    if running:
        raise HttpError(409, "a training run is already in progress")
    b = body(event)
    seed = int(b.get("seed", 42))
    rows = int(b.get("rows", 50000))
    ex = sfn.start_execution(stateMachineArn=TRAIN_STATE_MACHINE, input=json.dumps({
        "requestedBy": user["sub"], "requestedByName": user["username"], "seed": seed, "rows": rows,
        "includeFeedback": bool(b.get("include_feedback", True)), "autoApprove": False}))
    c.logger.info("retrain started", extra={"execution": ex["executionArn"], "by": user["username"]})
    return 202, {"execution_arn": ex["executionArn"], "started": True}


def runs(event, user):
    require_admin(user)
    ex = sfn.list_executions(stateMachineArn=TRAIN_STATE_MACHINE, maxResults=10)["executions"]
    return 200, {"runs": [{"name": e["name"], "status": e["status"],
                           "start": e["startDate"].isoformat(),
                           "stop": e["stopDate"].isoformat() if e.get("stopDate") else None}
                          for e in ex]}


def drift(event, user):
    require_admin(user)
    item = c.models_table().get_item(Key={"version": c.DRIFT_KEY}).get("Item")
    return 200, {"drift": c.from_ddb(item) if item else None}


def drift_run(event, user):
    require_admin(user)
    lam.invoke(FunctionName=DRIFT_FUNCTION, InvocationType="Event", Payload=b"{}")
    return 202, {"started": True}


ROUTES = {
    ("GET", "/api/health"): health,
    ("POST", "/api/predict"): predict,
    ("GET", "/api/predictions"): list_predictions,
    ("POST", "/api/predictions/{id}/outcome"): record_outcome,
    ("POST", "/api/predictions/{id}/summary"): summary,
    ("GET", "/api/models"): list_models,
    ("GET", "/api/models/{version}"): get_model,
    ("POST", "/api/models/{version}/approve"): approve,
    ("POST", "/api/models/{version}/reject"): reject,
    ("POST", "/api/admin/retrain"): retrain,
    ("GET", "/api/admin/runs"): runs,
    ("GET", "/api/admin/drift"): drift,
    ("POST", "/api/admin/drift/run"): drift_run,
    ("GET", "/api/llm"): llm_get,
    ("POST", "/api/llm/evaluate"): llm_evaluate,
}


def handler(event, context):
    route = (event.get("httpMethod"), event.get("resource"))
    fn = ROUTES.get(route)
    if not fn:
        return resp(404, {"message": "not found"})
    user = claims(event)
    try:
        status, out = fn(event, user)
    except HttpError as e:
        status, out = e.status, {"message": e.message}
    except Exception:  # noqa: BLE001
        c.logger.exception("unhandled error", extra={"route": route[1]})
        status, out = 500, {"message": "internal error",
                            "request_id": getattr(context, "aws_request_id", None)}
    c.logger.info("request", extra={"route": route[1], "method": route[0], "status": status,
                                    "user": user["username"]})
    return resp(status, out)
