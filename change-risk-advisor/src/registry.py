"""Model registry steps for the training state machine: allocate / register / fail."""
from __future__ import annotations

import datetime as dt
import json

import common as c
import registry_gate


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def allocate(event):
    t = c.models_table()
    n = int(t.update_item(Key={"version": c.COUNTER_KEY}, UpdateExpression="ADD n :one",
                          ExpressionAttributeValues={":one": 1}, ReturnValues="UPDATED_NEW")
            ["Attributes"]["n"])
    v = f"v{n}"
    champion = c.production_version() or "none"
    t.put_item(Item=c.to_ddb({
        "version": v, "status": "TRAINING", "createdAt": _now(), "seed": event.get("seed", 42),
        "rows": event.get("rows", 50000), "champion": champion,
        "requestedBy": event.get("requestedBy", "unknown"),
        "requestedByName": event.get("requestedByName", "unknown"),
    }))
    return {**event, "version": v, "champion": champion}


def register(event):
    v = event["version"]
    t = c.models_table()
    metrics = json.loads(c.load_text(f"models/{v}/metrics.json"))
    cand = {k: metrics["candidate"][k] for k in ("roc_auc", "pr_auc", "brier", "ece", "log_loss")}
    prod_v = c.production_version()
    champ = metrics.get("champion")
    if prod_v and (not champ or champ.get("version") != prod_v):
        ok, reasons = False, [f"FAILED: production changed to {prod_v} during training; retrain to compare fairly"]
    else:
        ok, reasons = registry_gate.evaluate_gate(cand, champ if prod_v else None)
    status = "PENDING_APPROVAL" if ok else "REJECTED_BY_GATE"
    c.set_attrs(t, {"version": v}, {
        "status": status, "metrics": cand, "algorithm": metrics["candidate_algorithm"],
        "baseline": {k: metrics["baseline_logreg"][k] for k in ("roc_auc", "pr_auc", "brier", "ece")},
        "gateReasons": reasons, "comparedTo": prod_v or "none", "sha256": metrics["sha256"],
        "registeredAt": _now(), "feedbackRows": metrics["feedback_rows"], "rows": metrics["rows"],
        "championMetrics": champ or {}})
    # Bootstrap only: first-ever model, requested by the deploy script (never via the API).
    if ok and not prod_v and event.get("autoApprove") and event.get("requestedBy") == "deploy-bootstrap":
        now = _now()
        c.set_attrs(t, {"version": v}, {"status": "PRODUCTION", "approvedBy": "deploy-bootstrap",
                                         "approvedAt": now})
        t.put_item(Item={"version": c.PROD_KEY, "current": v, "updatedAt": now})
        status = "PRODUCTION"
    c.logger.info("model registered", extra={"model_version": v, "status": status, "gate": reasons})
    return {"version": v, "status": status, "gate": reasons}


def fail(event):
    v = event.get("version")
    if v:
        err = event.get("error", {})
        c.set_attrs(c.models_table(), {"version": v},
                    {"status": "FAILED", "failure": str(err.get("Cause", err))[:1000]})
    return {"version": v, "status": "FAILED"}


def handler(event, context):
    action = event.pop("action")
    return {"allocate": allocate, "register": register, "fail": fail}[action](event)
