"""Scheduled drift job: PSI per input feature, last 24h of predictions vs the
production model's training reference distribution -> CloudWatch metrics."""
from __future__ import annotations

import datetime as dt
import time

import boto3
from boto3.dynamodb.conditions import Key

import common as c
import riskmodel as rm

cw = boto3.client("cloudwatch")
MIN_SAMPLES = 30


def recent_inputs(hours=24):
    now = dt.datetime.now(dt.timezone.utc)
    since = int(time.time()) - hours * 3600
    t = c.predictions_table()
    out = []
    for day in {now.strftime("%Y-%m-%d"), (now - dt.timedelta(days=1)).strftime("%Y-%m-%d")}:
        kw = {"IndexName": "byDay", "KeyConditionExpression": Key("day").eq(day)}
        while True:
            page = t.query(**kw)
            out += [c.from_ddb(i["inputs"]) for i in page["Items"] if int(i["epoch"]) >= since]
            if "LastEvaluatedKey" not in page:
                break
            kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return out


def handler(event, context):
    version = c.production_version()
    if not version:
        return {"skipped": "no production model"}
    ref = c.load_model_json(version)["reference"]
    rows = recent_inputs()
    now = dt.datetime.now(dt.timezone.utc)
    result = {"version": c.DRIFT_KEY, "computedAt": now.isoformat(timespec="seconds"),
              "modelVersion": version, "samples": len(rows), "psi": {}, "maxPsi": None}
    data = [{"MetricName": "DriftSampleCount", "Value": len(rows), "Unit": "Count"}]
    if len(rows) >= MIN_SAMPLES:
        for f, r in ref.items():
            result["psi"][f] = round(rm.psi(r["expected"], rm.bin_counts(r, [x[f] for x in rows])), 4)
        result["maxPsi"] = max(result["psi"].values())
        data += [{"MetricName": "FeaturePSI", "Dimensions": [{"Name": "Feature", "Value": f}],
                  "Value": v, "Unit": "None"} for f, v in result["psi"].items()]
        data.append({"MetricName": "MaxPSI", "Value": result["maxPsi"], "Unit": "None"})
    cw.put_metric_data(Namespace=c.METRIC_NS, MetricData=data)
    c.models_table().put_item(Item=c.to_ddb(result))
    c.logger.info("drift computed", extra={k: result[k] for k in ("samples", "maxPsi", "psi")})
    return result
