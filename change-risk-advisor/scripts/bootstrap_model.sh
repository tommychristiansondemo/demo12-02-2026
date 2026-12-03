#!/usr/bin/env bash
# Train v1 in AWS (Step Functions -> CodeBuild -> registry) and auto-approve it ONLY
# if no production model exists yet. Later versions always need an admin.
set -euo pipefail
REGION=us-east-2
SM=$(aws cloudformation describe-stacks --region $REGION --stack-name ChangeRisk-App \
  --query "Stacks[0].Outputs[?OutputKey=='TrainStateMachineArn'].OutputValue" --output text)
TABLE=$(aws dynamodb list-tables --region $REGION --query "TableNames[?contains(@,'ChangeRisk-App-Models')]|[0]" --output text)
if aws dynamodb get-item --region $REGION --table-name "$TABLE" --key '{"version":{"S":"_production"}}' --query Item.current.S --output text | grep -q '^v'; then
  echo "production model already exists - skipping bootstrap training"; exit 0
fi
ARN=$(aws stepfunctions start-execution --region $REGION --state-machine-arn "$SM" --name "bootstrap-$(date +%s)" \
  --input '{"requestedBy":"deploy-bootstrap","requestedByName":"deploy-bootstrap","seed":42,"rows":50000,"includeFeedback":false,"autoApprove":true}' \
  --query executionArn --output text)
echo "training v1: $ARN"
while true; do
  S=$(aws stepfunctions describe-execution --region $REGION --execution-arn "$ARN" --query status --output text)
  [ "$S" != "RUNNING" ] && break
  printf '.'; sleep 15
done
echo; echo "status: $S"
aws stepfunctions describe-execution --region $REGION --execution-arn "$ARN" --query output --output text
[ "$S" = "SUCCEEDED" ]
