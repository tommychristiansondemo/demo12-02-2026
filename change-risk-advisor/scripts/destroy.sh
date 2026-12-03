#!/usr/bin/env bash
# One command to remove everything this project created.
#   scripts/destroy.sh        -> both stacks + leftovers (ACM CNAME, CDK provider log groups)
#   scripts/destroy.sh --all  -> also the project's own CDK bootstrap stacks (CDKToolkit-cra)
# Never touches the default CDKToolkit stack, www.awsteach.com, or anything not ours.
set -euo pipefail
export CI=true  # non-interactive CDK CLI (avoids a post-deploy hang seen in agent/TTY-less shells)
cd "$(dirname "$0")/.."
export CDK_DEFAULT_ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
ZONE=Z02882605B7GUS0L3VHX

# 0. Class Insights depends on this app (Cognito pool, registry, logs): remove it first if deployed.
if aws cloudformation describe-stacks --region us-east-2 --stack-name ChangeRiskInsights-App >/dev/null 2>&1 \
   || aws cloudformation describe-stacks --region us-east-1 --stack-name ChangeRiskInsights-Edge >/dev/null 2>&1; then
  ../change-risk-insights/scripts/destroy.sh
fi

# 1. remember the ACM validation record for demo.awsteach.com (CloudFormation leaves it behind)
CERT=$(aws cloudformation describe-stacks --region us-east-1 --stack-name ChangeRisk-Edge \
  --query "Stacks[0].Outputs[?OutputKey=='CertificateArn'].OutputValue" --output text 2>/dev/null || true)
VAL_NAME=""; VAL_VALUE=""
if [ -n "$CERT" ] && [ "$CERT" != "None" ]; then
  read -r VAL_NAME VAL_VALUE < <(aws acm describe-certificate --region us-east-1 --certificate-arn "$CERT" \
    --query "Certificate.DomainValidationOptions[0].ResourceRecord.[Name,Value]" --output text)
fi

# 1b. AppConfig: students' "Evaluate and apply" clicks create hosted versions of llm-preferences
#     outside CloudFormation. Remove those (version > 1; v1 belongs to the stack) so the profile
#     can be deleted. Only touches the application named change-risk-advisor in us-east-2.
AC_APP=$(aws appconfig list-applications --region us-east-2 --query "Items[?Name=='change-risk-advisor'].Id" --output text)
if [ -n "$AC_APP" ] && [ "$AC_APP" != "None" ]; then
  for PROF in $(aws appconfig list-configuration-profiles --region us-east-2 --application-id "$AC_APP" --query "Items[].Id" --output text); do
    for V in $(aws appconfig list-hosted-configuration-versions --region us-east-2 --application-id "$AC_APP" \
                 --configuration-profile-id "$PROF" --query "Items[?VersionNumber>\`1\`].VersionNumber" --output text); do
      aws appconfig delete-hosted-configuration-version --region us-east-2 --application-id "$AC_APP" \
        --configuration-profile-id "$PROF" --version-number "$V"
    done
  done
  echo "removed student-created AppConfig versions"
fi

# 2. stacks (App first, then Edge - CDK orders this)
npx cdk destroy --all --force --toolkit-stack-name CDKToolkit-cra

# 3. ACM validation CNAME, only if it still exists with exactly our value
if [ -n "$VAL_NAME" ]; then
  CUR=$(aws route53 list-resource-record-sets --hosted-zone-id $ZONE --query \
    "ResourceRecordSets[?Name=='$VAL_NAME' && Type=='CNAME'].ResourceRecords[0].Value" --output text)
  if [ "$CUR" = "$VAL_VALUE" ]; then
    aws route53 change-resource-record-sets --hosted-zone-id $ZONE --change-batch "{\"Changes\":[{\"Action\":\"DELETE\",\"ResourceRecordSet\":{\"Name\":\"$VAL_NAME\",\"Type\":\"CNAME\",\"TTL\":300,\"ResourceRecords\":[{\"Value\":\"$VAL_VALUE\"}]}}]}" >/dev/null \
      && echo "deleted ACM validation record $VAL_NAME"
  fi
fi

# 4. log groups auto-created by CDK-managed custom-resource Lambdas (names contain our stack names)
for R in us-east-1 us-east-2; do
  for LG in $(aws logs describe-log-groups --region $R --query "logGroups[?contains(logGroupName,'ChangeRisk-App') || contains(logGroupName,'ChangeRisk-Edge')].logGroupName" --output text); do
    aws logs delete-log-group --region $R --log-group-name "$LG" && echo "deleted log group $R $LG"
  done
done

# 5. optional: this project's isolated bootstrap stacks
if [ "${1:-}" = "--all" ]; then
  for R in us-east-1 us-east-2; do
    B=$(aws cloudformation describe-stacks --region $R --stack-name CDKToolkit-cra \
      --query "Stacks[0].Outputs[?OutputKey=='BucketName'].OutputValue" --output text 2>/dev/null || true)
    if [ -n "$B" ] && [ "$B" != "None" ]; then
      .venv/bin/python - "$B" "$R" <<'PY'
import sys, boto3
b = boto3.resource("s3", region_name=sys.argv[2]).Bucket(sys.argv[1])
b.object_versions.delete(); print("emptied", sys.argv[1])
PY
    fi
    aws ecr delete-repository --region $R --repository-name "cdk-cra-container-assets-$CDK_DEFAULT_ACCOUNT-$R" --force >/dev/null 2>&1 || true
    aws cloudformation delete-stack --region $R --stack-name CDKToolkit-cra
    aws cloudformation wait stack-delete-complete --region $R --stack-name CDKToolkit-cra && echo "deleted CDKToolkit-cra in $R"
  done
fi
echo "Teardown complete. (KMS key is in its mandatory 7-day pending-deletion window.)"
