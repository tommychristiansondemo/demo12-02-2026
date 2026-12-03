"""cdk-nag v3 acknowledgements (documented exceptions)."""
import aws_cdk as cdk


def ack(scope, rules: list[dict]) -> None:
    cdk.Validations.of(scope).acknowledge(
        *[cdk.Acknowledgment(id=r["id"], reason=r["reason"]) for r in rules])
