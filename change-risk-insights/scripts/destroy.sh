#!/usr/bin/env bash
# Remove Class Insights: both stacks, the ACM validation CNAME for demo-insights.awsteach.com,
# and log groups left by CDK-managed custom-resource Lambdas (names contain "ChangeRiskInsights-").
set -euo pipefail
export CI=true
cd "$(dirname "$0")/.."
export CDK_DEFAULT_ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
# Synth needs the main app's outputs; if the main app is already gone, synth with placeholders.
if ! aws cloudformation describe-stacks --region us-east-2 --stack-name ChangeRisk-App >/dev/null 2>&1; then
  export INSIGHTS_OFFLINE_SYNTH=1
fi
ZONE=Z02882605B7GUS0L3VHX
CERT=$(aws cloudformation describe-stacks --region us-east-1 --stack-name ChangeRiskInsights-Edge \
  --query "Stacks[0].Outputs[?OutputKey=='CertificateArn'].OutputValue" --output text 2>/dev/null || true)
VAL_NAME=""; VAL_VALUE=""
if [ -n "$CERT" ] && [ "$CERT" != "None" ]; then
  read -r VAL_NAME VAL_VALUE < <(aws acm describe-certificate --region us-east-1 --certificate-arn "$CERT" \
    --query "Certificate.DomainValidationOptions[0].ResourceRecord.[Name,Value]" --output text)
fi

npx cdk destroy --all --force --toolkit-stack-name CDKToolkit-cra

if [ -n "$VAL_NAME" ]; then
  CUR=$(aws route53 list-resource-record-sets --hosted-zone-id "$ZONE" --query \
    "ResourceRecordSets[?Name=='$VAL_NAME' && Type=='CNAME'].ResourceRecords[0].Value" --output text)
  if [ "$CUR" = "$VAL_VALUE" ]; then
    aws route53 change-resource-record-sets --hosted-zone-id "$ZONE" --change-batch \
      "{\"Changes\":[{\"Action\":\"DELETE\",\"ResourceRecordSet\":{\"Name\":\"$VAL_NAME\",\"Type\":\"CNAME\",\"TTL\":300,\"ResourceRecords\":[{\"Value\":\"$VAL_VALUE\"}]}}]}" \
      >/dev/null && echo "deleted ACM validation record $VAL_NAME"
  fi
fi
for R in us-east-1 us-east-2; do
  for LG in $(aws logs describe-log-groups --region "$R" \
      --query "logGroups[?contains(logGroupName,'ChangeRiskInsights-')].logGroupName" --output text); do
    aws logs delete-log-group --region "$R" --log-group-name "$LG" && echo "deleted log group $R $LG"
  done
done
echo "Class Insights removed."
