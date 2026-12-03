"""Export labelled outcomes from the predictions table for retraining (JSONL)."""
import decimal
import json
import os
import sys

import boto3


def main(out):
    table = boto3.resource("dynamodb").Table(os.environ["PREDICTIONS_TABLE"])
    kw = {"FilterExpression": "attribute_exists(outcome)",
          "ProjectionExpression": "inputs, outcome"}
    n = 0
    with open(out, "w") as f:
        while True:
            page = table.scan(**kw)
            for i in page["Items"]:
                f.write(json.dumps({"inputs": i["inputs"], "incident": bool(i["outcome"])},
                                   default=lambda o: float(o) if isinstance(o, decimal.Decimal) else o) + "\n")
                n += 1
            if "LastEvaluatedKey" not in page:
                break
            kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    print(f"exported {n} feedback rows")


if __name__ == "__main__":
    main(sys.argv[1])
