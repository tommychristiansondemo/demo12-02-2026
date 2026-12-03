#!/usr/bin/env python3
"""Change Risk Advisor - CDK app. TRAINING DEMO - SYNTHETIC DATA."""
import os
import shutil

import aws_cdk as cdk
from cdk_nag import AwsSolutionsChecks

from infra.app_stack import AppStack
from infra.edge_stack import EdgeStack

ROOT = os.path.dirname(os.path.abspath(__file__))


def stage_training_source() -> str:
    """Training job source = ml/ + the shared pure-python runtime."""
    out = os.path.join(ROOT, "build", "training-src")
    shutil.rmtree(out, ignore_errors=True)
    shutil.copytree(os.path.join(ROOT, "ml"), os.path.join(out, "ml"),
                    ignore=shutil.ignore_patterns("__pycache__"))
    os.makedirs(os.path.join(out, "src"))
    shutil.copy(os.path.join(ROOT, "src", "riskmodel.py"), os.path.join(out, "src"))
    return out


app = cdk.App()
account = os.environ.get("CDK_DEFAULT_ACCOUNT")
synth = cdk.DefaultStackSynthesizer(qualifier="cra")
ctx = app.node.try_get_context

edge = EdgeStack(app, "ChangeRisk-Edge",
                 env=cdk.Environment(account=account, region="us-east-1"),
                 synthesizer=cdk.DefaultStackSynthesizer(qualifier="cra"),
                 cross_region_references=True,
                 description="Change Risk Advisor (training demo) - us-east-1 edge: ACM cert + CloudFront WAF")

AppStack(app, "ChangeRisk-App", edge=edge, training_src=stage_training_source(),
         env=cdk.Environment(account=account, region=ctx("appRegion")),
         synthesizer=synth, cross_region_references=True,
         description="Change Risk Advisor (training demo) - serverless app, ML pipeline, ops")

cdk.Tags.of(app).add("Project", "change-risk-advisor")
cdk.Tags.of(app).add("Environment", "training-demo")
cdk.Validations.of(app).add_plugins(AwsSolutionsChecks(app, verbose=True))
app.synth()
