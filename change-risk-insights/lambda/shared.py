"""Discovery + redaction helpers shared by the Insights Lambdas.

Everything is discovered live from CloudFormation, so new functionality in either
app shows up without code changes (new stacks, resources, log groups)."""
from __future__ import annotations

import json
import os
import re
import time

import boto3

ACCOUNT = os.environ.get("ACCOUNT_ID", "")
APP_REGION = os.environ.get("AWS_REGION", "us-east-2")
# (stack name, region, short label) - every stack this class deployment owns
PROJECT_STACKS = [
    ("ChangeRisk-Edge", "us-east-1", "advisor-edge"),
    ("ChangeRisk-App", APP_REGION, "advisor"),
    ("ChangeRiskInsights-Edge", "us-east-1", "insights-edge"),
    ("ChangeRiskInsights-App", APP_REGION, "insights"),
    ("CDKToolkit-cra", "us-east-1", "cdk-bootstrap-us-east-1"),
    ("CDKToolkit-cra", APP_REGION, f"cdk-bootstrap-{APP_REGION}"),
]
_clients: dict = {}


def client(service: str, region: str = APP_REGION):
    key = (service, region)
    if key not in _clients:
        _clients[key] = boto3.client(service, region_name=region)
    return _clients[key]


# ------------------------------------------------------------------ redaction
_PATTERNS = [
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[redacted-access-key]"),
    (re.compile(r"ASIA[0-9A-Z]{16}"), "[redacted-access-key]"),
    (re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"), "[redacted-jwt]"),
    (re.compile(r"(?i)(aws_secret_access_key|secret|password|api[_-]?key|token)(\"?\s*[:=]\s*\"?)([^\s\",}]{6,})"),
     r"\1\2[redacted]"),
]


def redact(text: str) -> str:
    for pat, rep in _PATTERNS:
        text = pat.sub(rep, text)
    return text


def redact_obj(obj):
    return json.loads(redact(json.dumps(obj, default=str)))


# ------------------------------------------------------------------ stacks
def stack_resources(name: str, region: str) -> list[dict]:
    cf = client("cloudformation", region)
    out, kw = [], {"StackName": name}
    try:
        while True:
            page = cf.list_stack_resources(**kw)
            out += page["StackResourceSummaries"]
            if "NextToken" not in page:
                return out
            kw["NextToken"] = page["NextToken"]
    except cf.exceptions.ClientError:
        return []


def describe_stack(name: str, region: str) -> dict | None:
    try:
        return client("cloudformation", region).describe_stacks(StackName=name)["Stacks"][0]
    except Exception:  # noqa: BLE001 - stack may not exist (yet / any more)
        return None


def inventory() -> dict:
    stacks, by_type = [], {}
    for name, region, label in PROJECT_STACKS:
        st = describe_stack(name, region)
        if not st:
            continue
        res = stack_resources(name, region)
        counts: dict[str, int] = {}
        for r in res:
            counts[r["ResourceType"]] = counts.get(r["ResourceType"], 0) + 1
            by_type[r["ResourceType"]] = by_type.get(r["ResourceType"], 0) + 1
        stacks.append({
            "stack": name, "region": region, "label": label, "status": st["StackStatus"],
            "last_updated": str(st.get("LastUpdatedTime") or st["CreationTime"]),
            "description": st.get("Description", ""), "resource_count": len(res),
            "resource_types": dict(sorted(counts.items())),
        })
    # AWS::CDK::Metadata is CDK bookkeeping, not a real AWS service resource
    aws_types = {t: n for t, n in by_type.items() if t.startswith("AWS::") and t != "AWS::CDK::Metadata"}
    services = sorted({t.split("::")[1] for t in aws_types})
    return {
        "stacks": stacks,
        "total_resources": sum(by_type.values()),
        "distinct_resource_types": len(by_type),
        "distinct_aws_resource_types": len(aws_types),
        "custom_resource_types": sorted(t for t in by_type if t not in aws_types),
        "aws_services": services,
        "resource_types": dict(sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


# ------------------------------------------------------------------ log sources
_HASH = re.compile(r"[0-9A-F]{8}$")


def _friendly(prefix: str, logical_id: str) -> str:
    base = _HASH.sub("", logical_id)
    base = re.sub(r"Logs$", "", base)
    kebab = re.sub(r"(?<!^)(?=[A-Z])", "-", base).lower().replace("fn", "lambda")
    return f"{prefix}-{kebab}"


DESCRIPTIONS = {
    "advisor-api-lambda": "Change Risk Advisor API Lambda: requests, predictions, errors, LLM reasoning for summaries",
    "advisor-registry-lambda": "Model registry steps (allocate version, quality gate, mark failed)",
    "advisor-drift-lambda": "Hourly PSI drift job",
    "advisor-training-build": "CodeBuild training job output (datagen, training metrics)",
    "advisor-train-pipeline": "Step Functions training pipeline execution events",
    "advisor-api-access": "API Gateway access logs (method, path, status, latency)",
    "advisor-api-execution": "API Gateway execution errors",
    "advisor-pre-signup-lambda": "Cognito pre-sign-up trigger (auto-confirm)",
    "advisor-post-confirm-lambda": "Cognito post-confirmation trigger (adds user to group)",
    "advisor-site-deploy": "S3 site deployment custom resource",
    "insights-chat-lambda": "Class Insights API/chatbot Lambda, incl. chatbot LLM reasoning",
    "insights-builder-lambda": "Knowledge builder that regenerates projectknowledge.md",
    "insights-api-access": "Class Insights API Gateway access logs",
}


def log_sources() -> dict[str, dict]:
    out = {}
    for name, region, label in PROJECT_STACKS:
        if region != APP_REGION or label not in ("advisor", "insights"):
            continue
        for r in stack_resources(name, region):
            if r["ResourceType"] == "AWS::Logs::LogGroup":
                key = _friendly(label, r["LogicalResourceId"])
                out[key] = {"log_group": r["PhysicalResourceId"],
                            "description": DESCRIPTIONS.get(key, f"{label} log group")}
    return dict(sorted(out.items()))


def logs_insights(log_groups: list[str], query: str, minutes: int, limit: int = 50,
                  timeout: float = 12.0) -> list[dict]:
    logs = client("logs")
    end = int(time.time())
    qid = logs.start_query(logGroupNames=log_groups, startTime=end - minutes * 60, endTime=end,
                           queryString=query, limit=limit)["queryId"]
    deadline = time.time() + timeout
    while True:
        r = logs.get_query_results(queryId=qid)
        if r["status"] in ("Complete", "Failed", "Cancelled", "Timeout") or time.time() > deadline:
            break
        time.sleep(0.5)
    rows = [{f["field"]: f["value"] for f in row if f["field"] != "@ptr"} for row in r.get("results", [])]
    return redact_obj(rows)


def model_registry() -> dict:
    table = next((r["PhysicalResourceId"] for r in stack_resources("ChangeRisk-App", APP_REGION)
                  if r["ResourceType"] == "AWS::DynamoDB::Table" and r["LogicalResourceId"].startswith("Models")), None)
    if not table:
        return {"error": "model registry table not found"}
    items = client("dynamodb").scan(TableName=table)["Items"]
    from boto3.dynamodb.types import TypeDeserializer
    de = TypeDeserializer()
    rows = [{k: de.deserialize(v) for k, v in i.items()} for i in items]
    rows = json.loads(json.dumps(rows, default=lambda o: float(o) if hasattr(o, "is_finite") else str(o)))
    prod = next((r.get("current") for r in rows if r["version"] == "_production"), None)
    drift = next((r for r in rows if r["version"] == "_drift"), None)
    models = sorted((r for r in rows if not r["version"].startswith("_")),
                    key=lambda r: int(r["version"].lstrip("v")))
    for m in models:
        m.pop("requestedBy", None)  # Cognito sub; usernames are kept
    return {"production": prod, "models": models, "latest_drift": drift}


def alarms() -> list[dict]:
    out = []
    for prefix in ("change-risk-advisor", "change-risk-insights"):
        for a in client("cloudwatch").describe_alarms(AlarmNamePrefix=prefix)["MetricAlarms"]:
            out.append({"name": a["AlarmName"], "state": a["StateValue"],
                        "metric": f"{a.get('Namespace')}/{a.get('MetricName')}",
                        "threshold": a.get("Threshold"), "description": a.get("AlarmDescription", ""),
                        "since": str(a["StateUpdatedTimestamp"])})
    return out


def training_runs(limit: int = 10) -> list[dict]:
    sm = f"arn:aws:states:{APP_REGION}:{ACCOUNT}:stateMachine:change-risk-advisor-train"
    try:
        ex = client("stepfunctions").list_executions(stateMachineArn=sm, maxResults=limit)["executions"]
    except Exception:  # noqa: BLE001
        return []
    return [{"name": e["name"], "status": e["status"], "start": str(e["startDate"]),
             "stop": str(e.get("stopDate") or "")} for e in ex]


def llm_selection() -> dict:
    """Live LLM selection of the main app, read from AWS AppConfig (application change-risk-advisor,
    environment demo): the 8 candidate models, the students' weights, the active model and the
    last evaluation (measured latency/cost per model and the switch decision)."""
    data = client("appconfigdata")
    out = {}
    for name in ("llm-catalog", "llm-preferences"):
        try:
            tok = data.start_configuration_session(
                ApplicationIdentifier="change-risk-advisor", EnvironmentIdentifier="demo",
                ConfigurationProfileIdentifier=name)["InitialConfigurationToken"]
            body = data.get_latest_configuration(ConfigurationToken=tok)["Configuration"].read()
            out[name] = json.loads(body) if body else None
        except Exception as e:  # noqa: BLE001
            out[name] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    cat, prefs = out.get("llm-catalog") or {}, out.get("llm-preferences") or {}
    models = cat.get("models", [])
    active = next((m for m in models if m.get("key") == prefs.get("activeModel")), {})
    return redact_obj({
        "appconfig": {"application": "change-risk-advisor", "environment": "demo",
                      "profiles": ["llm-catalog", "llm-preferences"]},
        "active_model": {"key": prefs.get("activeModel"), "name": active.get("name"),
                         "vendor": active.get("vendor"), "model_id": active.get("modelId")},
        "weights": prefs.get("weights"), "updated_by": prefs.get("updatedBy"), "updated_at": prefs.get("updatedAt"),
        "last_evaluation": prefs.get("lastEvaluation"),
        "candidates": [{k: m.get(k) for k in ("key", "name", "vendor", "modelId", "quality", "inputPerM",
                                              "outputPerM", "strengths")} for m in models],
        "sources": {k: cat.get(k) for k in ("pricingSource", "qualitySource", "latencySource")},
        "errors": {k: v["error"] for k, v in out.items() if isinstance(v, dict) and "error" in v},
    })
