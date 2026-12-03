#!/usr/bin/env python3
"""Reset the demo between class sessions: clear prediction logs/feedback, drift report,
and every model except the bootstrap v1 (restored as production). Cognito users are
kept unless --users is given. Only touches this project's own stack resources."""
import argparse

import boto3

REGION = "us-east-2"
ap = argparse.ArgumentParser()
ap.add_argument("--users", action="store_true", help="also delete all self-registered Cognito users")
a = ap.parse_args()

out = {o["OutputKey"]: o["OutputValue"] for o in boto3.client("cloudformation", region_name=REGION)
       .describe_stacks(StackName="ChangeRisk-App")["Stacks"][0]["Outputs"]}
ddb = boto3.resource("dynamodb", region_name=REGION)
names = boto3.client("dynamodb", region_name=REGION).list_tables()["TableNames"]
models = ddb.Table(next(n for n in names if n.startswith("ChangeRisk-App-Models")))
preds = ddb.Table(next(n for n in names if n.startswith("ChangeRisk-App-Predictions")))


def wipe(table, key, keep=lambda i: False):
    n, kw = 0, {"ProjectionExpression": "#k", "ExpressionAttributeNames": {"#k": key}}
    with table.batch_writer() as bw:
        while True:
            page = table.scan(**kw)
            for i in page["Items"]:
                if not keep(i):
                    bw.delete_item(Key={key: i[key]})
                    n += 1
            if "LastEvaluatedKey" not in page:
                return n
            kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]


print("predictions deleted:", wipe(preds, "id"))
print("registry items deleted:", wipe(models, "version", keep=lambda i: i["version"] == "v1"))
models.update_item(Key={"version": "v1"}, UpdateExpression="SET #s = :p REMOVE archivedAt",
                   ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":p": "PRODUCTION"})
models.put_item(Item={"version": "_production", "current": "v1", "updatedAt": "reset"})
models.put_item(Item={"version": "_counter", "n": 1})
bucket = boto3.resource("s3", region_name=REGION).Bucket(out["ArtifactBucket"])
for prefix in ("models/", "data/"):
    stale = [{"Key": o.key, "VersionId": o.id} for o in bucket.object_versions.filter(Prefix=prefix)
             if not o.key.startswith(f"{prefix}v1/")]
    for i in range(0, len(stale), 1000):
        bucket.delete_objects(Delete={"Objects": stale[i:i + 1000]})
    print(f"{prefix} objects removed:", len(stale))
if a.users:
    idp = boto3.client("cognito-idp", region_name=REGION)
    n = 0
    for page in idp.get_paginator("list_users").paginate(UserPoolId=out["UserPoolId"]):
        for u in page["Users"]:
            idp.admin_delete_user(UserPoolId=out["UserPoolId"], Username=u["Username"])
            n += 1
    print("users deleted:", n)
print("reset complete: v1 is production")
