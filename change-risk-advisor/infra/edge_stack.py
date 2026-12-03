"""us-east-1 resources that CloudFront requires: ACM certificate and CLOUDFRONT-scope WAF."""
import aws_cdk as cdk
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_route53 as r53
from aws_cdk import aws_wafv2 as waf
from constructs import Construct

from infra.nag import ack as _ack


def managed_rule(name: str, priority: int, vendor: str = "AWS") -> waf.CfnWebACL.RuleProperty:
    return waf.CfnWebACL.RuleProperty(
        name=name, priority=priority,
        statement=waf.CfnWebACL.StatementProperty(
            managed_rule_group_statement=waf.CfnWebACL.ManagedRuleGroupStatementProperty(
                vendor_name=vendor, name=name)),
        override_action=waf.CfnWebACL.OverrideActionProperty(none={}),
        visibility_config=waf.CfnWebACL.VisibilityConfigProperty(
            cloud_watch_metrics_enabled=True, metric_name=name, sampled_requests_enabled=True))


def web_acl_rules(rate_limit: int) -> list:
    return [
        managed_rule("AWSManagedRulesCommonRuleSet", 10),
        managed_rule("AWSManagedRulesKnownBadInputsRuleSet", 20),
        managed_rule("AWSManagedRulesAmazonIpReputationList", 30),
        waf.CfnWebACL.RuleProperty(
            name="RateLimitPerIp", priority=40,
            action=waf.CfnWebACL.RuleActionProperty(block={}),
            statement=waf.CfnWebACL.StatementProperty(
                rate_based_statement=waf.CfnWebACL.RateBasedStatementProperty(
                    limit=rate_limit, aggregate_key_type="IP")),
            visibility_config=waf.CfnWebACL.VisibilityConfigProperty(
                cloud_watch_metrics_enabled=True, metric_name="RateLimitPerIp",
                sampled_requests_enabled=True)),
    ]


class EdgeStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, **kw):
        super().__init__(scope, cid, **kw)
        ctx = self.node.try_get_context
        zone = r53.HostedZone.from_hosted_zone_attributes(
            self, "Zone", hosted_zone_id=ctx("hostedZoneId"), zone_name=ctx("zoneName"))

        # Only demo.awsteach.com: never a wildcard, never www.
        self.certificate = acm.Certificate(
            self, "Cert", domain_name=ctx("domain"),
            validation=acm.CertificateValidation.from_dns(zone))

        self.web_acl = waf.CfnWebACL(
            self, "CloudFrontAcl", name="change-risk-advisor-cloudfront", scope="CLOUDFRONT",
            default_action=waf.CfnWebACL.DefaultActionProperty(allow={}),
            # A classroom often shares one public IP: 2000 req / 5 min / IP.
            rules=web_acl_rules(2000),
            visibility_config=waf.CfnWebACL.VisibilityConfigProperty(
                cloud_watch_metrics_enabled=True, metric_name="change-risk-advisor-cf",
                sampled_requests_enabled=True))
        cdk.CfnOutput(self, "CertificateArn", value=self.certificate.certificate_arn)
        _ack(self, [
            {"id": "AwsSolutions-IAM4", "reason": "CDK-generated cross-region export writer uses the AWS-managed basic execution role."},
            {"id": "AwsSolutions-IAM5", "reason": "CDK-generated cross-region export writer needs SSM parameter wildcards under its own prefix."},
            {"id": "AwsSolutions-L1", "reason": "CDK-managed custom resource provider runtime."},
        ])
