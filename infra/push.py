"""Web Push signing key access, shared by the stack and the web construct."""

from aws_cdk import Stack
from aws_cdk import aws_iam as iam

VAPID_PARAM = "/tennis-tracker/vapid-private-key"  # SecureString, created once outside CloudFormation


def grant_vapid(grantee: iam.IGrantable) -> None:
    """Read-only access to the Web Push signing key (SSM SecureString, AWS-managed key)."""
    stack = Stack.of(grantee.grant_principal)  # pyright: ignore[reportArgumentType]
    iam.Grant.add_to_principal(
        grantee=grantee,
        actions=["ssm:GetParameter"],
        resource_arns=[f"arn:{stack.partition}:ssm:{stack.region}:{stack.account}:parameter{VAPID_PARAM}"],
    )
