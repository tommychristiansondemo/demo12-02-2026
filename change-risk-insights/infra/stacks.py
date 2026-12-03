"""Class Insights stacks. Static content: S3 + CloudFront. Dynamic content: Lambda only."""
from __future__ import annotations

import os

import aws_cdk as cdk
from aws_cdk import aws_apigateway as apigw
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudfront as cf
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_route53 as r53
from aws_cdk import aws_route53_targets as r53t
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3deploy
from constructs import Construct

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DESTROY = cdk.RemovalPolicy.DESTROY


def ack(scope, rules: dict[str, str]):
    cdk.Validations.of(scope).acknowledge(*[cdk.Acknowledgment(id=k, reason=v) for k, v in rules.items()])


def zone(scope):
    ctx = scope.node.try_get_context
    return r53.HostedZone.from_hosted_zone_attributes(scope, "Zone", hosted_zone_id=ctx("hostedZoneId"),
                                                      zone_name=ctx("zoneName"))


class InsightsEdgeStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, **kw):
        super().__init__(scope, cid, **kw)
        self.certificate = acm.Certificate(self, "Cert", domain_name=self.node.try_get_context("domain"),
                                           validation=acm.CertificateValidation.from_dns(zone(self)))
        cdk.CfnOutput(self, "CertificateArn", value=self.certificate.certificate_arn)
        ack(self, {"AwsSolutions-IAM4": "CDK cross-region export writer uses the AWS basic execution role.",
                   "AwsSolutions-IAM5": "CDK cross-region export writer: SSM parameter wildcards under its prefix.",
                   "AwsSolutions-L1": "CDK-managed custom resource runtime."})


class InsightsAppStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, edge: InsightsEdgeStack, main: dict, **kw):
        super().__init__(scope, cid, **kw)
        ctx = self.node.try_get_context
        domain, model_id = ctx("domain"), ctx("chatModelId")
        acct, region = self.account, self.region

        def bucket(bid: str, **extra) -> s3.Bucket:
            return s3.Bucket(self, bid, encryption=s3.BucketEncryption.S3_MANAGED, enforce_ssl=True,
                             block_public_access=s3.BlockPublicAccess.BLOCK_ALL, removal_policy=DESTROY,
                             auto_delete_objects=True, **extra)
        access_logs = bucket("AccessLogs", object_ownership=s3.ObjectOwnership.OBJECT_WRITER,
                             lifecycle_rules=[s3.LifecycleRule(expiration=cdk.Duration.days(30))])
        site = bucket("Site", server_access_logs_bucket=access_logs, server_access_logs_prefix="s3-site/")
        knowledge = bucket("Knowledge", versioned=True, server_access_logs_bucket=access_logs,
                           server_access_logs_prefix="s3-knowledge/")

        def log_group(lid):
            return logs.LogGroup(self, lid, retention=logs.RetentionDays.TWO_WEEKS, removal_policy=DESTROY)

        code = lambda_.Code.from_asset(os.path.join(ROOT, "lambda"), exclude=["__pycache__", "*.pyc"])

        def fn(fid, handler, timeout, memory, env):
            return lambda_.Function(self, fid, runtime=lambda_.Runtime.PYTHON_3_13,
                                    architecture=lambda_.Architecture.ARM_64, code=code, handler=handler,
                                    timeout=cdk.Duration.seconds(timeout), memory_size=memory,
                                    environment={"ACCOUNT_ID": acct, "KNOWLEDGE_BUCKET": knowledge.bucket_name, **env},
                                    tracing=lambda_.Tracing.ACTIVE, logging_format=lambda_.LoggingFormat.JSON,
                                    log_group=log_group(f"{fid}Logs"))
        builder = fn("BuilderFn", "knowledge_builder.handler", 120, 512, {})
        chat = fn("ChatFn", "insights_api.handler", 29, 1024,
                  {"BUILDER_FUNCTION": builder.function_name, "CHAT_MODEL_ID": model_id})
        knowledge.grant_read_write(builder, "projectknowledge.md")
        knowledge.grant_read(chat, "projectknowledge.md")
        builder.grant_invoke(chat)

        # Read-only discovery, scoped to this class deployment's resources.
        read = [
            iam.PolicyStatement(actions=["cloudformation:DescribeStacks", "cloudformation:ListStackResources"],
                                resources=[f"arn:aws:cloudformation:*:{acct}:stack/ChangeRisk*/*",
                                           f"arn:aws:cloudformation:*:{acct}:stack/CDKToolkit-cra/*"]),
            iam.PolicyStatement(actions=["logs:StartQuery", "logs:FilterLogEvents", "logs:DescribeLogGroups"],
                                resources=[f"arn:aws:logs:{region}:{acct}:log-group:ChangeRisk-App-*",
                                           f"arn:aws:logs:{region}:{acct}:log-group:ChangeRiskInsights-App-*"]),
            iam.PolicyStatement(actions=["logs:GetQueryResults", "logs:StopQuery", "cloudwatch:DescribeAlarms"],
                                resources=["*"]),
            iam.PolicyStatement(actions=["dynamodb:Scan", "dynamodb:GetItem"],
                                resources=[f"arn:aws:dynamodb:{region}:{acct}:table/ChangeRisk-App-Models*"]),
            iam.PolicyStatement(actions=["kms:Decrypt"],  # main app's CMK encrypts the registry table
                                resources=[f"arn:aws:kms:{region}:{acct}:key/{main['KmsKeyId']}"]),
            iam.PolicyStatement(actions=["appconfig:StartConfigurationSession", "appconfig:GetLatestConfiguration"],
                                resources=[f"arn:aws:appconfig:{region}:{acct}:application/*"]),  # read the main app's LLM selection
            iam.PolicyStatement(actions=["states:ListExecutions"],
                                resources=[f"arn:aws:states:{region}:{acct}:stateMachine:change-risk-advisor-train"]),
        ]
        for f in (builder, chat):
            for st in read:
                f.add_to_role_policy(st)
        builder.add_to_role_policy(iam.PolicyStatement(
            actions=["lambda:GetFunctionConfiguration"],
            resources=[f"arn:aws:lambda:{region}:{acct}:function:ChangeRisk-App-*",
                       f"arn:aws:lambda:{region}:{acct}:function:ChangeRiskInsights-App-*"]))
        chat.add_to_role_policy(iam.PolicyStatement(
            actions=["bedrock:InvokeModel"],
            resources=[f"arn:aws:bedrock:{region}:{acct}:inference-profile/{model_id}",
                       f"arn:aws:bedrock:*::foundation-model/{model_id.split('.', 1)[1]}"]))

        # Keep projectknowledge.md current: any project stack status change + every 30 minutes.
        events.Rule(self, "OnStackChange", description="Rebuild projectknowledge.md after project deployments",
                    event_pattern=events.EventPattern(
                        source=["aws.cloudformation"], detail_type=["CloudFormation Stack Status Change"],
                        detail={"stack-id": [{"wildcard": f"arn:aws:cloudformation:{region}:{acct}:stack/ChangeRisk*"}],
                                "status-details": {"status": ["CREATE_COMPLETE", "UPDATE_COMPLETE",
                                                              "UPDATE_ROLLBACK_COMPLETE"]}}),
                    targets=[targets.LambdaFunction(builder)])
        events.Rule(self, "Every30Min", schedule=events.Schedule.rate(cdk.Duration.minutes(30)),
                    targets=[targets.LambdaFunction(builder)])

        # API: every route except /health requires a token from the MAIN app's user pool (any group).
        pool = cognito.UserPool.from_user_pool_id(self, "MainPool", main["UserPoolId"])
        auth = apigw.CognitoUserPoolsAuthorizer(self, "Auth", cognito_user_pools=[pool])
        api = apigw.RestApi(
            self, "Api", rest_api_name="change-risk-insights-api", cloud_watch_role=False,
            endpoint_types=[apigw.EndpointType.REGIONAL],
            deploy_options=apigw.StageOptions(
                stage_name="prod", tracing_enabled=True, metrics_enabled=True,
                throttling_rate_limit=20, throttling_burst_limit=40,
                access_log_destination=apigw.LogGroupLogDestination(log_group("ApiAccessLogs")),
                access_log_format=apigw.AccessLogFormat.json_with_standard_fields(
                    caller=False, http_method=True, ip=True, protocol=True, request_time=True,
                    resource_path=True, response_length=True, status=True, user=True)))
        integ = apigw.LambdaIntegration(chat)
        chat_model = api.add_model("ChatRequest", content_type="application/json", schema=apigw.JsonSchema(
            type=apigw.JsonSchemaType.OBJECT, required=["messages"], additional_properties=False,
            properties={"messages": apigw.JsonSchema(
                type=apigw.JsonSchemaType.ARRAY, min_items=1, max_items=20, items=apigw.JsonSchema(
                    type=apigw.JsonSchemaType.OBJECT, required=["role", "content"],
                    properties={"role": apigw.JsonSchema(type=apigw.JsonSchemaType.STRING, enum=["user", "assistant"]),
                                "content": apigw.JsonSchema(type=apigw.JsonSchemaType.STRING, max_length=8000)}))}))
        validator = api.add_request_validator("Validate", validate_request_body=True, validate_request_parameters=True)
        root = api.root.add_resource("api")
        protected = {"authorizer": auth, "authorization_type": apigw.AuthorizationType.COGNITO}
        root.add_resource("health").add_method("GET", integ)
        root.add_resource("chat").add_method("POST", integ, request_models={"application/json": chat_model},
                                             request_validator=validator, **protected)
        kn = root.add_resource("knowledge")
        kn.add_method("GET", integ, **protected)
        kn.add_resource("refresh").add_method("POST", integ, **protected)
        for path in ("logs", "log-sources", "reasoning", "inventory"):
            root.add_resource(path).add_method("GET", integ, **protected)

        # Static site
        dist = cf.Distribution(
            self, "Cdn", comment="Class Insights (training demo)", default_root_object="index.html",
            domain_names=[domain], certificate=edge.certificate,
            minimum_protocol_version=cf.SecurityPolicyProtocol.TLS_V1_2_2021,
            price_class=cf.PriceClass.PRICE_CLASS_100, http_version=cf.HttpVersion.HTTP2_AND_3,
            enable_logging=True, log_bucket=access_logs, log_file_prefix="cloudfront/",
            default_behavior=cf.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site),
                viewer_protocol_policy=cf.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cf.CachePolicy.CACHING_OPTIMIZED,
                response_headers_policy=cf.ResponseHeadersPolicy.SECURITY_HEADERS),
            additional_behaviors={"/api/*": cf.BehaviorOptions(
                origin=origins.HttpOrigin(f"{api.rest_api_id}.execute-api.{region}.amazonaws.com",
                                          origin_path="/prod", read_timeout=cdk.Duration.seconds(30)),
                viewer_protocol_policy=cf.ViewerProtocolPolicy.HTTPS_ONLY,
                allowed_methods=cf.AllowedMethods.ALLOW_ALL, cache_policy=cf.CachePolicy.CACHING_DISABLED,
                origin_request_policy=cf.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                response_headers_policy=cf.ResponseHeadersPolicy.SECURITY_HEADERS)})
        target = r53.RecordTarget.from_alias(r53t.CloudFrontTarget(dist))
        z = zone(self)
        r53.ARecord(self, "AliasA", zone=z, record_name=domain, target=target)
        r53.AaaaRecord(self, "AliasAAAA", zone=z, record_name=domain, target=target)
        s3deploy.BucketDeployment(
            self, "DeploySite", destination_bucket=site, distribution=dist, distribution_paths=["/*"],
            # browsers revalidate (ETag) on every visit, so a fix reaches students immediately
            cache_control=[s3deploy.CacheControl.from_string("no-cache")],
            log_group=log_group("SiteDeployLogs"),
            sources=[s3deploy.Source.asset(os.path.join(ROOT, "web")),
                     s3deploy.Source.json_data("config.json", {
                         "region": region, "userPoolId": main["UserPoolId"], "clientId": main["UserPoolClientId"],
                         "mainUrl": ctx("mainUrl")})])

        cw.Alarm(self, "ChatErrors", alarm_name="change-risk-insights-chat-errors",
                 metric=chat.metric_errors(period=cdk.Duration.minutes(5)), threshold=3, evaluation_periods=1,
                 treat_missing_data=cw.TreatMissingData.NOT_BREACHING, alarm_description="Class Insights API/chat Lambda errors")

        for k, v in {"Url": f"https://{domain}", "KnowledgeBucket": knowledge.bucket_name,
                     "KnowledgeFile": f"s3://{knowledge.bucket_name}/projectknowledge.md",
                     "BuilderFunction": builder.function_name, "ApiId": api.rest_api_id}.items():
            cdk.CfnOutput(self, k, value=v)

        ack(self, {
            "AwsSolutions-IAM4": "AWS-managed basic execution role for Lambda logging.",
            "AwsSolutions-IAM5": "Read-only wildcards scoped to project stacks/log groups/functions; AppConfig read of the main app's LLM selection (application id is generated, so application/*); Logs Insights GetQueryResults and DescribeAlarms do not support resource-level permissions; Bedrock foundation model in any US region for the cross-region profile; S3 grants; X-Ray.",
            "AwsSolutions-L1": "App functions use Python 3.13; CDK-managed providers pin their own runtime.",
            "AwsSolutions-APIG2": "The chat body is validated by a JSON-schema model; GET routes take bounded query params validated in code.",
            "AwsSolutions-APIG3": "No WAF on this low-traffic companion API: every route except /health needs a Cognito token, plus API throttling (20 rps).",
            "AwsSolutions-APIG4": "Only GET /api/health is public.",
            "AwsSolutions-COG4": "Only GET /api/health is public.",
            "AwsSolutions-APIG6": "Access logs + Lambda JSON logs + X-Ray; execution logging off (avoids an orphaned log group).",
            "AwsSolutions-CFR1": "No geo restriction: students join from anywhere.",
            "AwsSolutions-CFR2": "No WAF on this companion site (static content + authenticated API); cost kept near $0.",
            "AwsSolutions-S1": "The access-log bucket does not log to itself.",
        })
