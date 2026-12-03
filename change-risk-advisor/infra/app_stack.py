"""us-east-2 application stack: SPA hosting, API, auth, ML pipeline, ops, budget.
(CloudFront and the Route 53 record are global resources defined here.)"""
from __future__ import annotations

import json
import os

import aws_cdk as cdk
import yaml
from aws_cdk import aws_apigateway as apigw
from aws_cdk import aws_appconfig as appconfig
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_cloudfront as cf
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_codebuild as codebuild
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_dynamodb as ddb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_route53 as r53
from aws_cdk import aws_route53_targets as r53t
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_assets as s3_assets
from aws_cdk import aws_s3_deployment as s3deploy
from aws_cdk import aws_sns as sns
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from aws_cdk import aws_wafv2 as waf
from constructs import Construct

from infra.edge_stack import EdgeStack, web_acl_rules
from infra.nag import ack as _ack

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DESTROY = cdk.RemovalPolicy.DESTROY
PY = lambda_.Runtime.PYTHON_3_13


class AppStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, edge: EdgeStack, training_src: str, **kw):
        super().__init__(scope, cid, **kw)
        ctx = self.node.try_get_context
        domain = ctx("domain")

        # ------------------------------------------------------------ encryption
        key = kms.Key(self, "DataKey", alias="alias/change-risk-advisor", enable_key_rotation=True,
                      removal_policy=DESTROY, pending_window=cdk.Duration.days(7),
                      description="Change Risk Advisor data at rest (S3 artifacts, DynamoDB, logs)")
        key.add_to_resource_policy(iam.PolicyStatement(
            principals=[iam.ServicePrincipal(f"logs.{self.region}.amazonaws.com")],
            actions=["kms:Encrypt*", "kms:Decrypt*", "kms:ReEncrypt*", "kms:GenerateDataKey*",
                     "kms:Describe*"],
            resources=["*"],
            conditions={"ArnLike": {"kms:EncryptionContext:aws:logs:arn":
                                    f"arn:aws:logs:{self.region}:{self.account}:log-group:*"}}))

        def log_group(lid: str, name: str | None = None) -> logs.LogGroup:
            return logs.LogGroup(self, lid, log_group_name=name, encryption_key=key,
                                 retention=logs.RetentionDays.TWO_WEEKS, removal_policy=DESTROY)

        # ------------------------------------------------------------ storage
        access_logs = s3.Bucket(
            self, "AccessLogs", encryption=s3.BucketEncryption.S3_MANAGED, enforce_ssl=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            object_ownership=s3.ObjectOwnership.OBJECT_WRITER,  # CloudFront standard logs
            lifecycle_rules=[s3.LifecycleRule(expiration=cdk.Duration.days(30))],
            removal_policy=DESTROY, auto_delete_objects=True)
        site = s3.Bucket(
            self, "Site", encryption=s3.BucketEncryption.S3_MANAGED, enforce_ssl=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            server_access_logs_bucket=access_logs, server_access_logs_prefix="s3-site/",
            removal_policy=DESTROY, auto_delete_objects=True)
        artifacts = s3.Bucket(
            self, "Artifacts", encryption=s3.BucketEncryption.KMS, encryption_key=key,
            bucket_key_enabled=True, enforce_ssl=True, versioned=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            server_access_logs_bucket=access_logs, server_access_logs_prefix="s3-artifacts/",
            removal_policy=DESTROY, auto_delete_objects=True)

        predictions = ddb.Table(
            self, "Predictions", partition_key=ddb.Attribute(name="id", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST, encryption=ddb.TableEncryption.CUSTOMER_MANAGED,
            encryption_key=key, point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True),
            time_to_live_attribute="expiresAt", removal_policy=DESTROY)
        predictions.add_global_secondary_index(
            index_name="byUser", partition_key=ddb.Attribute(name="userSub", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="ts", type=ddb.AttributeType.STRING))
        predictions.add_global_secondary_index(
            index_name="byDay", partition_key=ddb.Attribute(name="day", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="ts", type=ddb.AttributeType.STRING))
        models = ddb.Table(
            self, "Models", partition_key=ddb.Attribute(name="version", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST, encryption=ddb.TableEncryption.CUSTOMER_MANAGED,
            encryption_key=key, point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True),
            removal_policy=DESTROY)

        # ------------------------------------------------------------ lambdas
        code = lambda_.Code.from_asset(os.path.join(ROOT, "src"), exclude=["__pycache__", "*.pyc"])
        common_env = {"MODELS_TABLE": models.table_name, "PREDICTIONS_TABLE": predictions.table_name,
                      "ARTIFACT_BUCKET": artifacts.bucket_name}

        def fn(fid: str, handler: str, *, env=None, timeout=10, memory=512) -> lambda_.Function:
            return lambda_.Function(
                self, fid, runtime=PY, architecture=lambda_.Architecture.ARM_64, code=code,
                handler=handler, timeout=cdk.Duration.seconds(timeout), memory_size=memory,
                environment={**common_env, **(env or {})}, tracing=lambda_.Tracing.ACTIVE,
                logging_format=lambda_.LoggingFormat.JSON,
                log_group=log_group(f"{fid}Logs"))

        drift_fn = fn("DriftFn", "drift.handler", timeout=120, memory=512)
        registry_fn = fn("RegistryFn", "registry.handler", timeout=30, memory=256)
        api_fn = fn("ApiFn", "api.handler", timeout=29, memory=1024,
                    env={"DRIFT_FUNCTION": drift_fn.function_name,
                         "BEDROCK_MODEL_ID": ctx("bedrockModelId") or ""})
        for f in (api_fn, drift_fn, registry_fn):
            artifacts.grant_read(f, "models/*")
        models.grant_read_write_data(api_fn)
        models.grant_read_write_data(registry_fn)
        models.grant_read_write_data(drift_fn)
        predictions.grant_read_write_data(api_fn)
        predictions.grant_read_data(drift_fn)
        drift_fn.grant_invoke(api_fn)
        drift_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"], resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": "ChangeRisk"}}))
        # ------------------------------------------------------------ LLM selection (AppConfig)
        def cfg(name):
            with open(os.path.join(ROOT, "config", name)) as f:
                return json.load(f)
        catalog, prefs, schema = (cfg("llm_catalog.json"), cfg("llm_preferences.json"),
                                  cfg("llm_preferences.schema.json"))
        ac_app = appconfig.CfnApplication(
            self, "LlmConfigApp", name="change-risk-advisor",
            description="Runtime LLM selection for Change Risk Advisor (training demo)")
        ac_env = appconfig.CfnEnvironment(self, "LlmConfigEnv", application_id=ac_app.ref, name="demo")
        strategy = appconfig.CfnDeploymentStrategy(
            self, "LlmInstant", name="change-risk-advisor-instant", replicate_to="NONE",
            deployment_duration_in_minutes=0, growth_factor=100, final_bake_time_in_minutes=0,
            growth_type="LINEAR", description="All at once, no bake time (classroom demo)")
        cat_profile = appconfig.CfnConfigurationProfile(
            self, "LlmCatalogProfile", application_id=ac_app.ref, name="llm-catalog",
            location_uri="hosted", type="AWS.Freeform",
            description="8 candidate Bedrock LLMs: quality index, prices, model ids")
        pref_profile = appconfig.CfnConfigurationProfile(
            self, "LlmPrefsProfile", application_id=ac_app.ref, name="llm-preferences",
            location_uri="hosted", type="AWS.Freeform",
            description="Student-set weights (quality/cost/latency) and the active model",
            validators=[appconfig.CfnConfigurationProfile.ValidatorsProperty(
                type="JSON_SCHEMA", content=json.dumps(schema))])
        last_dep = None
        for cid, profile, doc in (("LlmCatalog", cat_profile, catalog), ("LlmPrefs", pref_profile, prefs)):
            ver = appconfig.CfnHostedConfigurationVersion(
                self, f"{cid}V1", application_id=ac_app.ref, configuration_profile_id=profile.ref,
                content=json.dumps(doc), content_type="application/json")
            dep = appconfig.CfnDeployment(
                self, f"{cid}Deploy", application_id=ac_app.ref, environment_id=ac_env.ref,
                configuration_profile_id=profile.ref, configuration_version=ver.ref,
                deployment_strategy_id=strategy.ref)
            if last_dep:  # one deployment per environment at a time
                dep.add_dependency(last_dep)
            last_dep = dep
        api_fn.add_environment("APPCONFIG_APP_ID", ac_app.ref)
        api_fn.add_environment("APPCONFIG_ENV_ID", ac_env.ref)
        api_fn.add_environment("APPCONFIG_CATALOG_PROFILE_ID", cat_profile.ref)
        api_fn.add_environment("APPCONFIG_PREFS_PROFILE_ID", pref_profile.ref)
        api_fn.add_environment("APPCONFIG_STRATEGY_ID", strategy.ref)
        ac_arn = f"arn:aws:appconfig:{self.region}:{self.account}:application/{ac_app.ref}"
        api_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["appconfig:StartConfigurationSession", "appconfig:GetLatestConfiguration"],
            resources=[f"{ac_arn}/environment/{ac_env.ref}/configuration/*"]))
        api_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["appconfig:CreateHostedConfigurationVersion", "appconfig:StartDeployment",
                     "appconfig:GetDeployment"],
            # CreateHostedConfigurationVersion is authorized against the application ARN
            resources=[ac_arn, f"{ac_arn}/configurationprofile/{pref_profile.ref}",
                       f"{ac_arn}/environment/{ac_env.ref}",
                       f"{ac_arn}/environment/{ac_env.ref}/deployment/*",
                       f"arn:aws:appconfig:{self.region}:{self.account}:deploymentstrategy/{strategy.ref}"]))
        # Bedrock: exactly the 8 catalog models (US inference profiles + their foundation models).
        bedrock_arns = []
        for m in catalog["models"]:
            mid = m["modelId"]
            if mid.startswith("us."):
                bedrock_arns += [f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/{mid}",
                                 f"arn:aws:bedrock:*::foundation-model/{mid.split('.', 1)[1]}"]
            else:
                bedrock_arns.append(f"arn:aws:bedrock:{self.region}::foundation-model/{mid}")
        api_fn.add_to_role_policy(iam.PolicyStatement(actions=["bedrock:InvokeModel"],
                                                      resources=bedrock_arns))

        # ------------------------------------------------------------ cognito
        pre_signup = fn("PreSignupFn", "cognito_triggers.pre_signup", timeout=5, memory=128)
        post_confirm = fn("PostConfirmFn", "cognito_triggers.post_confirmation", timeout=5, memory=128)
        post_confirm.add_to_role_policy(iam.PolicyStatement(
            actions=["cognito-idp:AdminAddUserToGroup"],
            resources=[f"arn:aws:cognito-idp:{self.region}:{self.account}:userpool/*"]))
        pool = cognito.UserPool(
            self, "Users", user_pool_name="change-risk-advisor-users",
            self_sign_up_enabled=True,  # instructor rule: students self-register as user or admin
            sign_in_aliases=cognito.SignInAliases(username=True), sign_in_case_sensitive=False,
            auto_verify=cognito.AutoVerifiedAttrs(email=False, phone=False),
            password_policy=cognito.PasswordPolicy(
                min_length=6, require_lowercase=False, require_uppercase=False,
                require_digits=False, require_symbols=False),
            mfa=cognito.Mfa.OFF, account_recovery=cognito.AccountRecovery.NONE,
            custom_attributes={"role": cognito.StringAttribute(min_len=4, max_len=5, mutable=False)},
            lambda_triggers=cognito.UserPoolTriggers(pre_sign_up=pre_signup,
                                                     post_confirmation=post_confirm),
            feature_plan=cognito.FeaturePlan.ESSENTIALS, deletion_protection=False,
            removal_policy=DESTROY)
        for g in ("user", "admin"):
            cognito.CfnUserPoolGroup(self, f"Group{g.title()}", user_pool_id=pool.user_pool_id,
                                     group_name=g, description=f"Change Risk Advisor {g}s")
        client = pool.add_client(
            "WebClient", user_pool_client_name="spa", generate_secret=False,
            auth_flows=cognito.AuthFlow(user_password=True),
            id_token_validity=cdk.Duration.hours(1), access_token_validity=cdk.Duration.hours(1),
            refresh_token_validity=cdk.Duration.days(1), prevent_user_existence_errors=True)

        # ------------------------------------------------------------ training pipeline
        train_src = s3_assets.Asset(self, "TrainingSource", path=training_src)
        build_logs = log_group("TrainingBuildLogs")
        project = codebuild.Project(
            self, "Training", project_name="change-risk-advisor-training",
            description="Reproducible datagen + train + eval for Change Risk Advisor",
            source=codebuild.Source.s3(bucket=train_src.bucket, path=train_src.s3_object_key),
            build_spec=codebuild.BuildSpec.from_source_filename("ml/buildspec.yml"),
            environment=codebuild.BuildEnvironment(
                build_image=codebuild.LinuxBuildImage.STANDARD_7_0,
                compute_type=codebuild.ComputeType.MEDIUM),
            environment_variables={
                "ARTIFACT_BUCKET": codebuild.BuildEnvironmentVariable(value=artifacts.bucket_name),
                "PREDICTIONS_TABLE": codebuild.BuildEnvironmentVariable(value=predictions.table_name),
            },
            encryption_key=key, timeout=cdk.Duration.minutes(30),
            logging=codebuild.LoggingOptions(cloud_watch=codebuild.CloudWatchLoggingOptions(
                log_group=build_logs)))
        artifacts.grant_read_write(project, "models/*")
        artifacts.grant_put(project, "data/*")
        predictions.grant_read_data(project)


        allocate = tasks.LambdaInvoke(
            self, "AllocateVersion", lambda_function=registry_fn,
            payload=sfn.TaskInput.from_object({
                "action": "allocate", "seed.$": "$.seed", "rows.$": "$.rows", "requestedBy.$": "$.requestedBy",
                "requestedByName.$": "$.requestedByName", "includeFeedback.$": "$.includeFeedback",
                "autoApprove.$": "$.autoApprove"}),
            payload_response_only=True)
        train = tasks.CodeBuildStartBuild(
            self, "TrainAndEvaluate", project=project,
            integration_pattern=sfn.IntegrationPattern.RUN_JOB,
            environment_variables_override={
                "MODEL_VERSION": codebuild.BuildEnvironmentVariable(value=sfn.JsonPath.string_at("$.version")),
                "SEED": codebuild.BuildEnvironmentVariable(value=sfn.JsonPath.string_at("States.JsonToString($.seed)")),
                "INCLUDE_FEEDBACK": codebuild.BuildEnvironmentVariable(value=sfn.JsonPath.string_at("States.JsonToString($.includeFeedback)")),
                "ROWS": codebuild.BuildEnvironmentVariable(value=sfn.JsonPath.string_at("States.JsonToString($.rows)")),
                "CHAMPION_VERSION": codebuild.BuildEnvironmentVariable(value=sfn.JsonPath.string_at("$.champion")),
            },
            result_path=sfn.JsonPath.DISCARD)
        register = tasks.LambdaInvoke(
            self, "RegisterAndGate", lambda_function=registry_fn,
            payload=sfn.TaskInput.from_object({
                "action": "register", "version.$": "$.version", "requestedBy.$": "$.requestedBy",
                "autoApprove.$": "$.autoApprove"}),
            payload_response_only=True)
        mark_failed = tasks.LambdaInvoke(
            self, "MarkFailed", lambda_function=registry_fn,
            payload=sfn.TaskInput.from_object({
                "action": "fail", "version.$": "$.version", "error.$": "$.error"}),
            payload_response_only=True).next(sfn.Fail(self, "TrainingFailed"))
        train.add_catch(mark_failed, result_path="$.error")
        register.add_catch(mark_failed, result_path="$.error")
        definition = allocate.next(train).next(register).next(sfn.Succeed(self, "Registered"))
        machine = sfn.StateMachine(
            self, "TrainPipeline", state_machine_name="change-risk-advisor-train",
            definition_body=sfn.DefinitionBody.from_chainable(definition),
            timeout=cdk.Duration.minutes(45), tracing_enabled=True,
            logs=sfn.LogOptions(destination=log_group("TrainPipelineLogs"),
                                level=sfn.LogLevel.ALL, include_execution_data=False))
        api_fn.add_environment("TRAIN_STATE_MACHINE", machine.state_machine_arn)
        machine.grant_start_execution(api_fn)
        api_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["states:ListExecutions"], resources=[machine.state_machine_arn]))

        # ------------------------------------------------------------ drift schedule
        events.Rule(self, "DriftSchedule", schedule=events.Schedule.rate(cdk.Duration.hours(1)),
                    targets=[targets.LambdaFunction(drift_fn)],
                    description="Hourly PSI drift job for Change Risk Advisor")

        # ------------------------------------------------------------ API (OpenAPI)
        with open(os.path.join(ROOT, "api", "openapi.yaml")) as f:
            spec = yaml.safe_load(f)
        spec.pop("x-common-integration", None)
        invoke_uri = (f"arn:aws:apigateway:{self.region}:lambda:path/2015-03-31/functions/"
                      f"{api_fn.function_arn}/invocations")

        def fill(o):
            if isinstance(o, dict):
                return {k: fill(v) for k, v in o.items()}
            if isinstance(o, list):
                return [fill(v) for v in o]
            if o == "${ApiFunctionInvokeUri}":
                return invoke_uri
            if o == "${UserPoolArn}":
                return pool.user_pool_arn
            return o
        access_log = log_group("ApiAccessLogs")
        api = apigw.SpecRestApi(
            self, "Api", rest_api_name="change-risk-advisor-api",
            api_definition=apigw.ApiDefinition.from_inline(fill(spec)),
            endpoint_types=[apigw.EndpointType.REGIONAL],
            cloud_watch_role=True, cloud_watch_role_removal_policy=DESTROY,
            deploy_options=apigw.StageOptions(
                stage_name="prod", tracing_enabled=True, metrics_enabled=True,
                logging_level=apigw.MethodLoggingLevel.ERROR, data_trace_enabled=False,
                throttling_rate_limit=50, throttling_burst_limit=100,
                access_log_destination=apigw.LogGroupLogDestination(access_log),
                access_log_format=apigw.AccessLogFormat.json_with_standard_fields(
                    caller=False, http_method=True, ip=True, protocol=True, request_time=True,
                    resource_path=True, response_length=True, status=True, user=True)))
        # Pre-create the execution log group API Gateway would otherwise create (and orphan).
        logs.LogGroup(self, "ApiExecutionLogs",
                      log_group_name=f"API-Gateway-Execution-Logs_{api.rest_api_id}/prod",
                      retention=logs.RetentionDays.TWO_WEEKS, encryption_key=key, removal_policy=DESTROY)
        api_fn.add_permission("ApiInvoke", principal=iam.ServicePrincipal("apigateway.amazonaws.com"),
                              source_arn=api.arn_for_execute_api())

        regional_acl = waf.CfnWebACL(
            self, "ApiAcl", name="change-risk-advisor-api", scope="REGIONAL",
            default_action=waf.CfnWebACL.DefaultActionProperty(allow={}), rules=web_acl_rules(2000),
            visibility_config=waf.CfnWebACL.VisibilityConfigProperty(
                cloud_watch_metrics_enabled=True, metric_name="change-risk-advisor-api",
                sampled_requests_enabled=True))
        waf.CfnWebACLAssociation(self, "ApiAclAssoc", web_acl_arn=regional_acl.attr_arn,
                                 resource_arn=api.deployment_stage.stage_arn)

        # ------------------------------------------------------------ CloudFront + DNS
        api_origin = origins.HttpOrigin(
            f"{api.rest_api_id}.execute-api.{self.region}.amazonaws.com", origin_path="/prod",
            protocol_policy=cf.OriginProtocolPolicy.HTTPS_ONLY,
            origin_ssl_protocols=[cf.OriginSslPolicy.TLS_V1_2])
        dist = cf.Distribution(
            self, "Cdn", comment="Change Risk Advisor (training demo)",
            default_root_object="index.html", domain_names=[domain],
            certificate=edge.certificate, web_acl_id=edge.web_acl.attr_arn,
            minimum_protocol_version=cf.SecurityPolicyProtocol.TLS_V1_2_2021,
            price_class=cf.PriceClass.PRICE_CLASS_100, http_version=cf.HttpVersion.HTTP2_AND_3,
            enable_logging=True, log_bucket=access_logs, log_file_prefix="cloudfront/",
            default_behavior=cf.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site),
                viewer_protocol_policy=cf.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cf.CachePolicy.CACHING_OPTIMIZED,
                response_headers_policy=cf.ResponseHeadersPolicy.SECURITY_HEADERS),
            additional_behaviors={"/api/*": cf.BehaviorOptions(
                origin=api_origin, viewer_protocol_policy=cf.ViewerProtocolPolicy.HTTPS_ONLY,
                allowed_methods=cf.AllowedMethods.ALLOW_ALL,
                cache_policy=cf.CachePolicy.CACHING_DISABLED,
                origin_request_policy=cf.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                response_headers_policy=cf.ResponseHeadersPolicy.SECURITY_HEADERS)})

        zone = r53.HostedZone.from_hosted_zone_attributes(
            self, "Zone", hosted_zone_id=ctx("hostedZoneId"), zone_name=ctx("zoneName"))
        target = r53.RecordTarget.from_alias(r53t.CloudFrontTarget(dist))
        r53.ARecord(self, "AliasA", zone=zone, record_name=domain, target=target)
        r53.AaaaRecord(self, "AliasAAAA", zone=zone, record_name=domain, target=target)

        s3deploy.BucketDeployment(
            self, "DeploySite", destination_bucket=site, distribution=dist,
            distribution_paths=["/*"], memory_limit=256,
            # browsers revalidate (ETag) on every visit, so a fix reaches students immediately
            cache_control=[s3deploy.CacheControl.from_string("no-cache")],
            log_group=log_group("SiteDeployLogs"),
            sources=[s3deploy.Source.asset(os.path.join(ROOT, "web")),
                     s3deploy.Source.json_data("config.json", {
                         "region": self.region, "userPoolId": pool.user_pool_id,
                         "clientId": client.user_pool_client_id})])

        # ------------------------------------------------------------ ops: alarms + dashboard
        topic = sns.Topic(self, "OpsTopic", topic_name="change-risk-advisor-ops",
                          display_name="Change Risk Advisor ops (no subscribers: demo)",
                          enforce_ssl=True, master_key=key)
        key.grant_encrypt_decrypt(iam.ServicePrincipal("cloudwatch.amazonaws.com"))
        key.grant_encrypt_decrypt(iam.ServicePrincipal("budgets.amazonaws.com"))
        topic.add_to_resource_policy(iam.PolicyStatement(
            principals=[iam.ServicePrincipal("budgets.amazonaws.com")], actions=["sns:Publish"],
            resources=[topic.topic_arn],
            conditions={"StringEquals": {"aws:SourceAccount": self.account}}))
        action = cw_actions.SnsAction(topic)
        five = cdk.Duration.minutes(5)
        api_dims = {"ApiName": "change-risk-advisor-api", "Stage": "prod"}
        m_5xx = cw.Metric(namespace="AWS/ApiGateway", metric_name="5XXError", dimensions_map=api_dims,
                          statistic="Sum", period=five)
        m_4xx = cw.Metric(namespace="AWS/ApiGateway", metric_name="4XXError", dimensions_map=api_dims,
                          statistic="Sum", period=five)
        m_count = cw.Metric(namespace="AWS/ApiGateway", metric_name="Count", dimensions_map=api_dims,
                            statistic="Sum", period=five)
        m_p95 = cw.Metric(namespace="AWS/ApiGateway", metric_name="Latency", dimensions_map=api_dims,
                          statistic="p95", period=five)
        m_psi = cw.Metric(namespace="ChangeRisk", metric_name="MaxPSI", statistic="Maximum",
                          period=cdk.Duration.hours(1))
        m_pred_lat = cw.Metric(namespace="ChangeRisk", metric_name="PredictionLatency",
                               statistic="p95", period=five)
        alarms = [
            cw.Alarm(self, "Api5xx", alarm_name="change-risk-advisor-api-5xx", metric=m_5xx,
                     threshold=5, evaluation_periods=1,
                     treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
                     alarm_description="API returned 5 or more 5xx responses in 5 minutes"),
            cw.Alarm(self, "ApiP95", alarm_name="change-risk-advisor-api-p95-latency", metric=m_p95,
                     threshold=2000, evaluation_periods=2,
                     treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
                     alarm_description="API p95 latency above 2 s for 10 minutes"),
            cw.Alarm(self, "Drift", alarm_name="change-risk-advisor-drift", metric=m_psi,
                     threshold=0.25, evaluation_periods=1,
                     comparison_operator=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
                     treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
                     alarm_description="Max feature PSI > 0.25 (significant drift) - consider retraining"),
            cw.Alarm(self, "TrainingFailedAlarm", alarm_name="change-risk-advisor-training-failed",
                     metric=machine.metric_failed(period=five), threshold=1, evaluation_periods=1,
                     treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
                     alarm_description="Training pipeline execution failed"),
            cw.Alarm(self, "LlmEvalLatency", alarm_name="change-risk-advisor-llm-summary-latency",
                     metric=cw.Metric(namespace="ChangeRisk", metric_name="SummaryLatency",
                                      statistic="p90", period=five),
                     threshold=15000, evaluation_periods=1,
                     treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
                     alarm_description="Plain-English summary p90 latency above 15 s (check the active LLM)"),
            cw.Alarm(self, "ApiFnErrors", alarm_name="change-risk-advisor-api-lambda-errors",
                     metric=api_fn.metric_errors(period=five), threshold=3, evaluation_periods=1,
                     treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
                     alarm_description="API Lambda errors"),
        ]
        for a in alarms:
            a.add_alarm_action(action)

        features = ["service_tier", "change_type", "lines_changed", "files_changed",
                    "test_coverage_delta", "has_rollback_plan", "deploy_window",
                    "author_tenure_months", "recent_incidents_30d"]
        dash = cw.Dashboard(self, "Dashboard", dashboard_name="change-risk-advisor",
                            default_interval=cdk.Duration.hours(6))
        dash.add_widgets(cw.TextWidget(
            markdown="# Change Risk Advisor — training demo (synthetic data)\n"
                     f"[App](https://{domain}) · API p95, errors, prediction volume, PSI drift, training runs",
            width=24, height=2))
        dash.add_widgets(
            cw.GraphWidget(title="API requests & errors", left=[m_count], right=[m_4xx, m_5xx], width=8),
            cw.GraphWidget(title="Latency p95 (ms): API Gateway vs model scoring",
                           left=[m_p95, m_pred_lat], width=8),
            cw.SingleValueWidget(title="Predictions (6h)", metrics=[cw.Metric(
                namespace="ChangeRisk", metric_name="Predictions", statistic="Sum",
                period=cdk.Duration.hours(6))], width=4),
            cw.SingleValueWidget(title="Outcomes recorded (6h)", metrics=[cw.Metric(
                namespace="ChangeRisk", metric_name="OutcomesRecorded", statistic="Sum",
                period=cdk.Duration.hours(6))], width=4))
        dash.add_widgets(
            cw.GraphWidget(title="Feature drift (PSI, hourly) — alarm > 0.25", width=12,
                           left=[cw.Metric(namespace="ChangeRisk", metric_name="FeaturePSI",
                                           dimensions_map={"Feature": f}, statistic="Maximum",
                                           period=cdk.Duration.hours(1), label=f) for f in features],
                           left_annotations=[cw.HorizontalAnnotation(value=0.25, label="significant"),
                                             cw.HorizontalAnnotation(value=0.1, label="moderate")]),
            cw.GraphWidget(title="Mean predicted risk", width=6, left=[cw.Metric(
                namespace="ChangeRisk", metric_name="RiskScore", statistic="Average", period=five)]),
            cw.GraphWidget(title="Training runs", width=6, left=[
                machine.metric_succeeded(period=cdk.Duration.hours(1)),
                machine.metric_failed(period=cdk.Duration.hours(1))]))
        dash.add_widgets(cw.AlarmStatusWidget(title="Alarms", alarms=alarms, width=24, height=3))

        # ------------------------------------------------------------ budget
        budgets.CfnBudget(self, "Budget", budget=budgets.CfnBudget.BudgetDataProperty(
            budget_name="change-risk-advisor-monthly", budget_type="COST", time_unit="MONTHLY",
            budget_limit=budgets.CfnBudget.SpendProperty(amount=ctx("budgetUsd"), unit="USD"),
            cost_filters={"TagKeyValue": ["user:Project$change-risk-advisor"]}),
            notifications_with_subscribers=[
                budgets.CfnBudget.NotificationWithSubscribersProperty(
                    notification=budgets.CfnBudget.NotificationProperty(
                        comparison_operator="GREATER_THAN", notification_type=t, threshold=pct,
                        threshold_type="PERCENTAGE"),
                    subscribers=[budgets.CfnBudget.SubscriberProperty(
                        subscription_type="SNS", address=topic.topic_arn)])
                for t, pct in (("ACTUAL", 50), ("ACTUAL", 80), ("ACTUAL", 100), ("FORECASTED", 100))])

        # ------------------------------------------------------------ outputs
        out = {"Url": f"https://{domain}", "CloudFrontDomain": dist.distribution_domain_name,
               "ApiId": api.rest_api_id, "UserPoolId": pool.user_pool_id,
               "UserPoolClientId": client.user_pool_client_id,
               "TrainStateMachineArn": machine.state_machine_arn,
               "ArtifactBucket": artifacts.bucket_name,
               "DashboardUrl": (f"https://{self.region}.console.aws.amazon.com/cloudwatch/home?"
                                f"region={self.region}#dashboards:name=change-risk-advisor")}
        for k, v in out.items():
            cdk.CfnOutput(self, k, value=v)

        self._nag()

    def _nag(self):
        _ack(self, [
            {"id": "AwsSolutions-IAM4", "reason": "AWSLambdaBasicExecutionRole / API Gateway push-to-CloudWatch managed policies are the AWS-recommended minimum for logging."},
            {"id": "AwsSolutions-IAM5", "reason": "Wildcards are scoped: S3 object prefixes (models/*, data/*), KMS GenerateDataKey*, X-Ray, CloudWatch PutMetricData (namespace-conditioned), CodeBuild report groups, Cognito userpool/* (avoids pool<->trigger circular dependency), Bedrock foundation-model in any US region for the cross-region inference profile, and CDK-generated custom resources."},
            {"id": "AwsSolutions-L1", "reason": "App functions use Python 3.13; CDK-managed custom resource providers pin their own runtime."},
            {"id": "AwsSolutions-COG1", "reason": "Instructor requirement: minimum password policy (6 chars, no complexity) for a synthetic-data classroom demo."},
            {"id": "AwsSolutions-COG2", "reason": "Instructor requirement: no MFA in this classroom demo."},
            {"id": "AwsSolutions-COG3", "reason": "Threat protection (Plus tier) not needed for a synthetic-data demo; WAF rate limiting is in front."},
            {"id": "AwsSolutions-COG8", "reason": "Plus feature plan (threat protection) is not needed for a synthetic-data demo; WAF rate limiting is in front."},
            {"id": "AwsSolutions-APIG2", "reason": "Request validation is defined in the OpenAPI document (x-amazon-apigateway-request-validators), which cdk-nag cannot see."},
            {"id": "AwsSolutions-APIG4", "reason": "All routes use the Cognito authorizer except GET /api/health, which is intentionally public for health checks."},
            {"id": "AwsSolutions-COG4", "reason": "All routes use the Cognito authorizer (defined in OpenAPI) except GET /api/health."},
            {"id": "AwsSolutions-CFR1", "reason": "No geo restriction: students may join from anywhere."},
            {"id": "AwsSolutions-CFR2", "reason": "WAF web ACL is attached (created in us-east-1 Edge stack; cross-region reference)."},
            {"id": "AwsSolutions-S1", "reason": "The access-log bucket itself does not log to another bucket (would recurse)."},
            {"id": "AwsSolutions-SF1", "reason": "Logging level ALL is configured on the state machine."},
            {"id": "AwsSolutions-CB3", "reason": "Privileged mode is not enabled."},
        ])
