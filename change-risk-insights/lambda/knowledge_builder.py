"""Regenerates s3://<KnowledgeBucket>/projectknowledge.md = curated narrative (bundled
with this function, updated with every deployment) + a live appendix discovered
from AWS (stacks, resource types, Lambda configs, model registry, alarms, runs).
Runs on every deploy, on any CloudFormation status change of a project stack,
and every 30 minutes."""
from __future__ import annotations

import datetime as dt
import json
import os

import shared as sh

BUCKET = os.environ["KNOWLEDGE_BUCKET"]
KEY = "projectknowledge.md"
HERE = os.path.dirname(os.path.abspath(__file__))


def _lambda_configs() -> list[dict]:
    out = []
    for name, region, label in sh.PROJECT_STACKS:
        if label not in ("advisor", "insights"):
            continue
        for r in sh.stack_resources(name, region):
            if r["ResourceType"] != "AWS::Lambda::Function":
                continue
            try:
                c = sh.client("lambda", region).get_function_configuration(FunctionName=r["PhysicalResourceId"])
            except Exception:  # noqa: BLE001
                continue
            env = (c.get("Environment") or {}).get("Variables", {})
            safe_env = {k: v for k, v in env.items() if k in ("BEDROCK_MODEL_ID", "CHAT_MODEL_ID")}
            out.append({"app": label, "logical_id": r["LogicalResourceId"], "runtime": c.get("Runtime"),
                        "architecture": (c.get("Architectures") or ["?"])[0], "memory_mb": c.get("MemorySize"),
                        "timeout_s": c.get("Timeout"), "handler": c.get("Handler"),
                        "tracing": (c.get("TracingConfig") or {}).get("Mode"),
                        "env_var_names": sorted(env), **safe_env})
    return out


def _table(rows: list[dict], cols: list[str]) -> str:
    if not rows:
        return "_none_\n"
    head = "| " + " | ".join(cols) + " |\n|" + "---|" * len(cols) + "\n"
    return head + "".join("| " + " | ".join(str(r.get(c, "")).replace("|", "/") for c in cols) + " |\n"
                          for r in rows)


def build() -> str:
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    with open(os.path.join(HERE, "knowledge", "narrative.md")) as f:
        narrative = f.read()
    inv = sh.inventory()
    reg = sh.model_registry()
    parts = [narrative, f"\n\n---\n\n# APPENDIX — live state discovered from AWS\n\nGenerated {now} by the "
             "knowledge-builder Lambda (on every deploy, on every CloudFormation status change of a project "
             "stack, and every 30 minutes). Values that look like secrets are redacted automatically; the "
             "project uses no API keys or stored secrets.\n"]
    parts.append("\n## Resource inventory (CloudFormation)\n\n"
                 f"- Total resources across all project stacks: **{inv['total_resources']}**\n"
                 f"- Distinct CloudFormation resource types: **{inv['distinct_resource_types']}** "
                 f"(of which **{inv['distinct_aws_resource_types']}** are native AWS resource types; the rest are "
                 f"CDK-internal: Lambda-backed custom resources and CDK metadata: "
                 f"{', '.join(inv['custom_resource_types']) or 'none'})\n"
                 f"- AWS services used (from resource types): {', '.join(inv['aws_services'])}\n\n")
    parts.append(_table([{"stack": s["stack"], "region": s["region"], "status": s["status"],
                          "resources": s["resource_count"], "last_updated": s["last_updated"]}
                         for s in inv["stacks"]], ["stack", "region", "status", "resources", "last_updated"]))
    parts.append("\n### Resource counts by type (all stacks)\n\n")
    parts.append(_table([{"type": t, "count": n} for t, n in inv["resource_types"].items()], ["type", "count"]))
    for s in inv["stacks"]:
        parts.append(f"\n### {s['stack']} ({s['region']}) — {s['description']}\n\n")
        parts.append(_table([{"type": t, "count": n} for t, n in s["resource_types"].items()], ["type", "count"]))
    parts.append("\n## Lambda functions (live configuration)\n\n")
    parts.append(_table(_lambda_configs(), ["app", "logical_id", "runtime", "architecture", "memory_mb",
                                            "timeout_s", "handler", "tracing", "BEDROCK_MODEL_ID",
                                            "CHAT_MODEL_ID", "env_var_names"]))
    parts.append("\n## Stack outputs (public identifiers only)\n\n")
    for name, region, _ in sh.PROJECT_STACKS:
        st = sh.describe_stack(name, region)
        if st and st.get("Outputs") and not name.startswith("CDKToolkit"):
            parts.append(f"**{name}**\n\n" + _table([{"key": o["OutputKey"], "value": o["OutputValue"]}
                                                     for o in st["Outputs"]], ["key", "value"]) + "\n")
    parts.append("\n## Model registry (live)\n\n")
    parts.append(f"Current production model: **{reg.get('production')}**\n\n")
    parts.append(_table([{"version": m["version"], "status": m.get("status"), "algorithm": m.get("algorithm", ""),
                          "rows": m.get("rows", ""), "seed": m.get("seed", ""),
                          "roc_auc": (m.get("metrics") or {}).get("roc_auc", ""),
                          "pr_auc": (m.get("metrics") or {}).get("pr_auc", ""),
                          "brier": (m.get("metrics") or {}).get("brier", ""),
                          "requested_by": m.get("requestedByName", ""), "approved_by": m.get("approvedBy", ""),
                          "gate": "; ".join(m.get("gateReasons") or [])} for m in reg.get("models", [])],
                        ["version", "status", "algorithm", "rows", "seed", "roc_auc", "pr_auc", "brier",
                         "requested_by", "approved_by", "gate"]))
    if reg.get("latest_drift"):
        d = reg["latest_drift"]
        parts.append(f"\nLatest drift report ({d.get('computedAt')}, {d.get('samples')} requests, model "
                     f"{d.get('modelVersion')}): max PSI {d.get('maxPsi')}; per feature {json.dumps(d.get('psi'))}\n")
    sel = sh.llm_selection()
    am = sel.get("active_model") or {}
    w = sel.get("weights") or {}
    ev = sel.get("last_evaluation") or {}
    dec = ev.get("decision") or {}
    parts.append("\n## LLM selection (live, from AWS AppConfig)\n\n"
                 f"Model currently used for *Explain in plain English*: **{am.get('name')}** ({am.get('vendor')}, "
                 f"`{am.get('model_id')}`). Weights: quality {w.get('quality')}%, cost {w.get('cost')}%, "
                 f"latency {w.get('latency')}%. Last changed by {sel.get('updated_by')} at {sel.get('updated_at')}.\n\n")
    if dec:
        parts.append(f"Last evaluation ({ev.get('at')} by {ev.get('by')}): {dec.get('reason')}\n\n")
        meas = ev.get("measurements") or {}
        parts.append(_table([{"model": k, "ok": v.get("ok"), "latency_ms": v.get("latencyMs"),
                              "cost_usd": v.get("costUsd"), "tokens_in": v.get("inputTokens"),
                              "tokens_out": v.get("outputTokens")} for k, v in meas.items()],
                            ["model", "ok", "latency_ms", "cost_usd", "tokens_in", "tokens_out"]) + "\n")
    parts.append("\nCandidates:\n\n" + _table(sel.get("candidates", []),
                 ["name", "vendor", "modelId", "quality", "inputPerM", "outputPerM", "strengths"]))
    parts.append("\n## Recent training pipeline runs\n\n" + _table(sh.training_runs(), ["name", "status", "start", "stop"]))
    parts.append("\n## CloudWatch alarms (live state)\n\n" + _table(sh.alarms(), ["name", "state", "metric", "threshold",
                                                                                 "description", "since"]))
    srcs = sh.log_sources()
    parts.append("\n## Log sources the chatbot can query\n\n" + _table(
        [{"source": k, "log_group": v["log_group"], "description": v["description"]} for k, v in srcs.items()],
        ["source", "log_group", "description"]))
    return sh.redact("".join(parts))


def handler(event, context):
    md = build()
    sh.client("s3").put_object(Bucket=BUCKET, Key=KEY, Body=md.encode(), ContentType="text/markdown; charset=utf-8",
                               CacheControl="no-store")
    print(json.dumps({"message": "projectknowledge.md updated", "bytes": len(md),
                      "trigger": (event or {}).get("detail-type") or (event or {}).get("source") or "direct"}))
    return {"bytes": len(md)}
