"""Web Push signing key access, shared by the stack and the web construct."""

from aws_cdk import Stack
from aws_cdk import aws_iam as iam

VAPID_PARAM = "/tennis-tracker/vapid-private-key"  # SecureString, created once outside CloudFormation
# SecureString, created once outside CloudFormation: a fine-grained PAT with Actions write on this repo only
DISPATCH_TOKEN_PARAM = "/tennis-tracker/github-dispatch-token"  # noqa: S105 (an SSM name, not a secret)


def grant_param(grantee: iam.IGrantable, name: str) -> None:
    """Read-only access to one SSM parameter."""
    stack = Stack.of(grantee.grant_principal)  # pyright: ignore[reportArgumentType]
    iam.Grant.add_to_principal(
        grantee=grantee,
        actions=["ssm:GetParameter"],
        resource_arns=[f"arn:{stack.partition}:ssm:{stack.region}:{stack.account}:parameter{name}"],
    )


def grant_vapid(grantee: iam.IGrantable) -> None:
    """Read-only access to the Web Push signing key (SSM SecureString, AWS-managed key)."""
    grant_param(grantee, VAPID_PARAM)
