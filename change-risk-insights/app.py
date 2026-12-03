#!/usr/bin/env python3
"""Class Insights - companion app for the Change Risk Advisor class deployment."""
import os

import aws_cdk as cdk
import boto3
from cdk_nag import AwsSolutionsChecks

from infra.stacks import InsightsAppStack, InsightsEdgeStack

app = cdk.App()
account = os.environ.get("CDK_DEFAULT_ACCOUNT") or boto3.client("sts").get_caller_identity()["Account"]
region = app.node.try_get_context("appRegion")


def main_app_refs() -> dict:
    """Read the Change Risk Advisor's public identifiers (it must be deployed first)."""
    if os.environ.get("INSIGHTS_OFFLINE_SYNTH"):  # CI synth without AWS access
        return {"UserPoolId": "us-east-2_example", "UserPoolClientId": "example", "KmsKeyId": "example"}
    cf = boto3.client("cloudformation", region_name=region)
    st = cf.describe_stacks(StackName="ChangeRisk-App")["Stacks"][0]
    refs = {o["OutputKey"]: o["OutputValue"] for o in st["Outputs"]}
    res = cf.list_stack_resources(StackName="ChangeRisk-App")["StackResourceSummaries"]
    refs["KmsKeyId"] = next(r["PhysicalResourceId"] for r in res if r["ResourceType"] == "AWS::KMS::Key")
    return refs


synth = cdk.DefaultStackSynthesizer(qualifier="cra")
edge = InsightsEdgeStack(app, "ChangeRiskInsights-Edge", env=cdk.Environment(account=account, region="us-east-1"),
                         synthesizer=synth, cross_region_references=True,
                         description="Class Insights (training demo) - us-east-1 ACM certificate")
InsightsAppStack(app, "ChangeRiskInsights-App", edge=edge, main=main_app_refs(),
                 env=cdk.Environment(account=account, region=region),
                 synthesizer=cdk.DefaultStackSynthesizer(qualifier="cra"), cross_region_references=True,
                 description="Class Insights (training demo) - knowledge base, chatbot, log explorer")
cdk.Tags.of(app).add("Project", "change-risk-advisor")
cdk.Tags.of(app).add("Component", "class-insights")
cdk.Validations.of(app).add_plugins(AwsSolutionsChecks(app, verbose=True))
app.synth()
