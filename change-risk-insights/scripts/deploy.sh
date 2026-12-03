#!/usr/bin/env bash
# Deploy Class Insights (requires the Change Risk Advisor to be deployed first).
set -euo pipefail
export CI=true
cd "$(dirname "$0")/.."
export CDK_DEFAULT_ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
[ -d .venv ] || { python3 -m venv .venv && .venv/bin/pip install -q -r requirements-dev.txt; }
[ -d node_modules ] || npm ci
.venv/bin/ruff check lambda infra tests app.py
.venv/bin/python -m pytest -q tests
npx cdk deploy --all --require-approval never --toolkit-stack-name CDKToolkit-cra
FN=$(aws cloudformation describe-stacks --region us-east-2 --stack-name ChangeRiskInsights-App \
  --query "Stacks[0].Outputs[?OutputKey=='BuilderFunction'].OutputValue" --output text)
aws lambda invoke --region us-east-2 --function-name "$FN" /dev/null >/dev/null && echo "projectknowledge.md rebuilt"
