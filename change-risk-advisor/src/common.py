"""Shared helpers for the Lambdas: AWS clients, JSON/Decimal, EMF metrics, model cache."""
from __future__ import annotations

import decimal
import json
import logging
import os
import time

import boto3

logger = logging.getLogger("change-risk")
logger.setLevel(logging.INFO)

REGION = os.environ.get("AWS_REGION", "us-east-2")
ddb = boto3.resource("dynamodb")
ddb_client = boto3.client("dynamodb")  # low-level (typed values) for transactions
s3 = boto3.client("s3")
MODELS_TABLE = os.environ.get("MODELS_TABLE", "")
PREDICTIONS_TABLE = os.environ.get("PREDICTIONS_TABLE", "")
ARTIFACT_BUCKET = os.environ.get("ARTIFACT_BUCKET", "")
METRIC_NS = "ChangeRisk"

PROD_KEY = "_production"
COUNTER_KEY = "_counter"
DRIFT_KEY = "_drift"


def to_ddb(obj):
    """Python -> DynamoDB-safe (floats become Decimal)."""
    return json.loads(json.dumps(obj), parse_float=decimal.Decimal)


def from_ddb(obj):
    def default(o):
        if isinstance(o, decimal.Decimal):
            return int(o) if o == o.to_integral_value() else float(o)
        if isinstance(o, set):
            return list(o)
        raise TypeError(type(o))
    return json.loads(json.dumps(obj, default=default))


def emf(metrics: dict[str, tuple[float, str]], dimensions: dict[str, str] | None = None):
    """Emit CloudWatch Embedded Metric Format (no API call, no extra latency)."""
    dims = dimensions or {}
    doc = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": METRIC_NS,
                "Dimensions": [list(dims.keys())] if dims else [[]],
                "Metrics": [{"Name": k, "Unit": u} for k, (_, u) in metrics.items()],
            }],
        },
        **dims,
        **{k: v for k, (v, _) in metrics.items()},
    }
    print(json.dumps(doc))


def models_table():
    return ddb.Table(MODELS_TABLE)


def predictions_table():
    return ddb.Table(PREDICTIONS_TABLE)


def production_version() -> str | None:
    item = models_table().get_item(Key={"version": PROD_KEY}).get("Item")
    return item["current"] if item else None


def load_model_json(version: str) -> dict:
    obj = s3.get_object(Bucket=ARTIFACT_BUCKET, Key=f"models/{version}/model.json")
    return json.loads(obj["Body"].read())


def load_text(key: str) -> str | None:
    try:
        return s3.get_object(Bucket=ARTIFACT_BUCKET, Key=key)["Body"].read().decode()
    except s3.exceptions.NoSuchKey:
        return None


_cache: dict = {"version": None, "model": None, "checked": 0.0}


def production_model(max_age: float = 30.0):
    """Cached production model; re-checks the registry pointer every `max_age` s."""
    now = time.time()
    if _cache["model"] is None or now - _cache["checked"] > max_age:
        v = production_version()
        _cache["checked"] = now
        if v and v != _cache["version"]:
            _cache["model"] = load_model_json(v)
            _cache["version"] = v
            logger.info("loaded production model", extra={"model_version": v})
    return _cache["version"], _cache["model"]


def set_attrs(table, key: dict, values: dict, condition: str | None = None,
              cond_values: dict | None = None) -> None:
    """UpdateItem SET with every attribute name aliased (avoids DynamoDB reserved words)."""
    names = {f"#a{i}": k for i, k in enumerate(values)}
    vals = {f":v{i}": v for i, v in enumerate(values.values())}
    kw = {"Key": key, "UpdateExpression": "SET " + ", ".join(f"#a{i} = :v{i}" for i in range(len(values))),
          "ExpressionAttributeNames": names, "ExpressionAttributeValues": to_ddb({**vals, **(cond_values or {})})}
    if condition:  # conditions refer to the status attribute as `#status`
        names["#status"] = "status"
        kw["ConditionExpression"] = condition
    table.update_item(**kw)
