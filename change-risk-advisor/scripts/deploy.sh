#!/usr/bin/env bash
# One command to build, check, deploy, train v1 and smoke-test.
set -euo pipefail
export CI=true  # non-interactive CDK CLI (avoids a post-deploy hang seen in agent/TTY-less shells)
cd "$(dirname "$0")/.."
export CDK_DEFAULT_ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
CDK="npx cdk"
[ -d .venv ] || { python3 -m venv .venv && .venv/bin/pip install -q -r requirements-dev.txt; }
[ -d node_modules ] || npm ci
make check
$CDK bootstrap --qualifier cra --toolkit-stack-name CDKToolkit-cra --tags Project=change-risk-advisor \
  "aws://$CDK_DEFAULT_ACCOUNT/us-east-1" "aws://$CDK_DEFAULT_ACCOUNT/us-east-2"
aws ce update-cost-allocation-tags-status --cost-allocation-tags-status TagKey=Project,Status=Active >/dev/null || true
$CDK deploy --all --require-approval never --toolkit-stack-name CDKToolkit-cra
scripts/bootstrap_model.sh
.venv/bin/python scripts/smoke.py https://demo.awsteach.com
