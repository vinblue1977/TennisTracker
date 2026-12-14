"""Infrastructure tests: the stack synthesizes, passes cdk-nag, and its table and deploy role are locked down."""

import functools
import json
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Annotations, Match, Template
from cdk_nag import AwsSolutionsChecks

from infra.stack import TennisTrackerStack

REPO = "test-owner@1/test-repo@2"
# The same feature flags as a real synth, so tests render the template the way a deploy does.
CDK_CONTEXT = {k: v for k, v in json.loads(Path("cdk.json").read_text())["context"].items() if k.startswith("@")}
CDK_CONTEXT["siteDir"] = "tests/fixtures/site"
CDK_CONTEXT["layerDir"] = (
    "tests/fixtures/layer"  # stand-in: tests don't need the built layer  # a stand-in app, so tests don't need a frontend build
)


def _stack(context: dict | None = None, account: str | None = "123456789012") -> TennisTrackerStack:
    app = cdk.App(context=CDK_CONTEXT | ({"githubRepo": REPO} if context is None else context))
    stack = TennisTrackerStack(app, "TennisTracker", env=cdk.Environment(account=account, region="us-east-2"))
    cdk.Aspects.of(app).add(AwsSolutionsChecks())
    return stack


@functools.cache
def _synthesized(context: str | None = None, account: str | None = "123456789012") -> tuple[TennisTrackerStack, Template]:
    """A stack and its template, built once per context (as JSON) and account: synthesizing is the slow part of these tests."""
    stack = _stack(None if context is None else json.loads(context), account)
    return stack, Template.from_stack(stack)


def _template(context: dict | None = None) -> Template:
    return _synthesized(None if context is None else json.dumps(context, sort_keys=True))[1]


def test_synthesizes_in_us_east_2() -> None:
    assert _synthesized()[0].region == "us-east-2"


@pytest.mark.parametrize("account", ["123456789012", None])  # None: CI synth without AWS credentials
def test_no_cdk_nag_findings(account: str | None) -> None:
    stack, _ = _synthesized(account=account)  # synthesizing runs the aspects
    annotations = Annotations.from_stack(stack)
    assert annotations.find_error("*", Match.string_like_regexp("AwsSolutions-.*")) == []
    assert annotations.find_warning("*", Match.string_like_regexp("AwsSolutions-.*")) == []


def test_table_is_protected_and_on_demand() -> None:
    template = _template()
    template.has_resource(
        "AWS::DynamoDB::GlobalTable",
        {
            "DeletionPolicy": "Retain",
            "Properties": Match.object_like(
                {
                    "BillingMode": "PAY_PER_REQUEST",
                    "Replicas": [
                        Match.object_like(
                            {
                                "DeletionProtectionEnabled": True,
                                "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True},
                            }
                        )
                    ],
                }
            ),
        },
    )


def test_deploy_role_trusts_only_this_repo_production_environment() -> None:
    template = _template()
    template.has_resource_properties(
        "AWS::IAM::Role",
        {
            "AssumeRolePolicyDocument": Match.object_like(
                {
                    "Statement": [
                        Match.object_like(
                            {
                                "Action": "sts:AssumeRoleWithWebIdentity",
                                "Condition": {
                                    "StringEquals": {
                                        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                                        "token.actions.githubusercontent.com:sub": f"repo:{REPO}:environment:production",
                                    }
                                },
                            }
                        )
                    ]
                }
            )
        },
    )
    # The provider is shared with another stack in the account, so this stack must not create one.
    template.resource_count_is("Custom::AWSCDKOpenIdConnectProvider", 0)
    template.resource_count_is("AWS::IAM::OIDCProvider", 0)


def test_no_deploy_role_without_repo() -> None:
    web_identity = {
        "AssumeRolePolicyDocument": Match.object_like(
            {"Statement": [Match.object_like({"Action": "sts:AssumeRoleWithWebIdentity"})]}
        )
    }
    _template({}).resource_properties_count_is("AWS::IAM::Role", web_identity, 0)


def test_no_wtn_lambda_and_logs_are_kept_a_week_and_crashes_alert() -> None:
    template = _template({"alertEmail": "alerts@example.com"})
    handlers = [v["Properties"].get("Handler") for v in template.find_resources("AWS::Lambda::Function").values()]
    assert "wtn_sync.handler.handler" not in handlers  # the sync runs on GitHub (ITF blocks AWS)
    template.has_resource_properties("AWS::SNS::Subscription", {"Protocol": "email", "Endpoint": "alerts@example.com"})
    template.has_resource_properties("AWS::Logs::LogGroup", {"RetentionInDays": 7})
    template.has_resource_properties("AWS::Logs::LogGroup", {"RetentionInDays": 14})  # the weekly backup


def test_wtn_sync_role_is_table_and_push_key_only_and_main_branch_only() -> None:
    template = _template({"githubRepo": "me/tennis"})
    roles = template.find_resources("AWS::IAM::Role", {"Properties": {"Description": Match.string_like_regexp("WTN sync")}})
    ((role_id, role),) = roles.items()
    assert "repo:me/tennis:ref:refs/heads/main" in json.dumps(role["Properties"]["AssumeRolePolicyDocument"])
    policies = template.find_resources("AWS::IAM::Policy")
    statements = [
        s
        for p in policies.values()
        if role_id in json.dumps(p["Properties"]["Roles"])
        for s in p["Properties"]["PolicyDocument"]["Statement"]
    ]
    actions = {a for s in statements for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])}
    table_actions = {"Scan", "GetItem", "PutItem", "BatchWriteItem", "Query", "DeleteItem"}
    assert actions == {f"dynamodb:{a}" for a in table_actions} | {"ssm:GetParameter"}


def test_two_alarms_total() -> None:
    template = _template({"alertEmail": "alerts@example.com"})
    template.resource_count_is("AWS::CloudWatch::Alarm", 2)
    template.has_resource_properties("AWS::CloudWatch::Alarm", {"MetricName": "Errors", "Threshold": 3, "Period": 300})
    template.has_resource_properties(
        "AWS::CloudWatch::Alarm", {"Threshold": 1, "Metrics": Match.array_with([Match.object_like({"Id": "e2"})])}
    )
    alarms = template.find_resources("AWS::CloudWatch::Alarm")
    ids = {m.get("Id") for a in alarms.values() for m in a["Properties"].get("Metrics", [])}
    assert "e3" not in ids  # three scheduled Lambdas: calendar sync, reminders, backup


def test_budget_and_widget_throttle() -> None:
    template = _template({"alertEmail": "alerts@example.com"})
    template.has_resource_properties(
        "AWS::Budgets::Budget", {"Budget": Match.object_like({"BudgetLimit": {"Amount": 5, "Unit": "USD"}})}
    )
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Stage", {"RouteSettings": {"GET /widget": {"ThrottlingRateLimit": 1, "ThrottlingBurstLimit": 3}}}
    )
    _template({}).resource_count_is("AWS::Budgets::Budget", 0)


def test_rejects_malformed_repo() -> None:
    with pytest.raises(ValueError, match="githubRepo"):
        _stack({"githubRepo": "not a repo"})


def test_api_routes_require_sign_in_and_site_is_private() -> None:
    template = _template()
    routes = template.find_resources("AWS::ApiGatewayV2::Route")
    by_type = {r["Properties"]["RouteKey"]: r["Properties"]["AuthorizationType"] for r in routes.values()}
    assert len(by_type) == 30 and by_type.pop("GET /widget") == "NONE"  # token-checked in the handler
    assert set(by_type.values()) == {"JWT"}
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            }
        },
    )
    template.has_resource_properties("AWS::Cognito::UserPool", {"AdminCreateUserConfig": {"AllowAdminCreateUserOnly": True}})
    template.has_resource_properties(
        "AWS::CloudFront::Distribution",
        Match.object_like({"DistributionConfig": Match.object_like({"DefaultRootObject": "index.html"})}),
    )


def test_photo_bucket_is_private_and_kept() -> None:
    template = _template()
    template.has_resource(
        "AWS::S3::Bucket",
        {
            "DeletionPolicy": "Retain",
            "Properties": Match.object_like(
                {
                    "PublicAccessBlockConfiguration": Match.object_like({"BlockPublicAcls": True, "RestrictPublicBuckets": True}),
                    "CorsConfiguration": Match.object_like({"CorsRules": [Match.object_like({"AllowedMethods": ["POST"]})]}),
                    "VersioningConfiguration": {"Status": "Enabled"},
                }
            ),
        },
    )


def test_api_can_only_add_view_and_delete_photos() -> None:
    policies = _template().find_resources("AWS::IAM::Policy")
    statements = [s for p in policies.values() for s in p["Properties"]["PolicyDocument"]["Statement"]]
    photo = [s for s in statements if "PhotoBucket" in str(s.get("Resource"))]
    assert [sorted(s["Action"]) for s in photo] == [["s3:DeleteObject", "s3:GetObject", "s3:PutObject"]]


def test_sign_in_page_is_dark() -> None:
    _template().has_resource_properties(
        "AWS::Cognito::ManagedLoginBranding",
        {
            "UseCognitoProvidedValues": False,
            "Settings": Match.object_like(
                {"categories": Match.object_like({"global": Match.object_like({"colorSchemeMode": "DARK"})})}
            ),
        },
    )


def test_reminders_run_every_30_minutes_and_lambdas_can_only_read_the_signing_key() -> None:
    template = _template()
    template.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "rate(30 minutes)"})
    template.has_resource_properties("AWS::Lambda::Function", {"Handler": "push.reminders.handler", "Layers": Match.any_value()})
    policies = template.find_resources("AWS::IAM::Policy")
    statements = [s for p in policies.values() for s in p["Properties"]["PolicyDocument"]["Statement"]]
    ssm = [s for s in statements if "ssm" in json.dumps(s["Action"])]
    assert ssm and all(s["Action"] == "ssm:GetParameter" and "vapid-private-key" in json.dumps(s["Resource"]) for s in ssm)


def test_unconfirmed_photo_uploads_expire_after_a_day() -> None:
    bucket = next(b for b in _template().find_resources("AWS::S3::Bucket").values() if b["Properties"].get("BucketName"))
    rules = bucket["Properties"]["LifecycleConfiguration"]["Rules"]
    assert any(r.get("Prefix") == "incoming/" and r["ExpirationInDays"] == 1 for r in rules)


def test_backup_runs_sundays_into_a_private_bucket_and_can_only_add_files() -> None:
    t = _template()
    t.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "cron(0 6 ? * SUN *)"})

    def expires_in_90_days(bucket: dict) -> bool:
        rules = bucket["Properties"].get("LifecycleConfiguration", {}).get("Rules", [])
        return any(r.get("ExpirationInDays") == 90 for r in rules)

    buckets = [b for b in t.find_resources("AWS::S3::Bucket").values() if expires_in_90_days(b)]
    assert len(buckets) == 1 and buckets[0]["DeletionPolicy"] == "Retain"
    assert buckets[0]["Properties"]["PublicAccessBlockConfiguration"]["BlockPublicAcls"] is True
    statements = [
        s for p in t.find_resources("AWS::IAM::Policy").values() for s in p["Properties"]["PolicyDocument"]["Statement"]
    ]
    assert len([s for s in statements if s["Action"] == "s3:PutObject"]) == 1


def test_localhost_is_allowed_only_with_the_dev_origin_context() -> None:
    assert "http://localhost:5173" not in json.dumps(_template().to_json())
    dev = _template({"githubRepo": REPO, "devOrigin": "true"})
    dev.has_resource_properties(
        "AWS::ApiGatewayV2::Api", {"CorsConfiguration": {"AllowOrigins": Match.array_with(["http://localhost:5173"])}}
    )
    dev.has_resource_properties("AWS::Cognito::UserPoolClient", {"CallbackURLs": Match.array_with(["http://localhost:5173/"])})


def test_files_are_revalidated_by_browsers_and_nothing_is_cached_immutably() -> None:
    template = _template()
    policies = template.find_resources("AWS::CloudFront::ResponseHeadersPolicy")
    values = [
        item["Value"]
        for policy in policies.values()
        for item in policy["Properties"]["ResponseHeadersPolicyConfig"]["CustomHeadersConfig"]["Items"]
        if item["Header"] == "Cache-Control"
    ]
    assert values == ["no-cache"]  # the SPA fallback turns missing files into index.html, so no long caching
    (distribution,) = template.find_resources("AWS::CloudFront::Distribution").values()
    assert "CacheBehaviors" not in distribution["Properties"]["DistributionConfig"]


def test_deploy_role_may_invoke_only_the_api_function() -> None:
    """The deploy smoke test calls the API Lambda itself; nothing wider than that one function."""
    template = _template()
    found = [
        s
        for policy in template.find_resources("AWS::IAM::Policy").values()
        if "GitHubDeployRole" in str(policy["Properties"]["Roles"])
        for s in policy["Properties"]["PolicyDocument"]["Statement"]
        if s["Action"] == "lambda:InvokeFunction"
    ]
    assert len(found) == 1
    function = found[0]["Resource"]["Fn::GetAtt"]  # [logical id, "Arn"]: exactly one function, no wildcard
    assert function[1] == "Arn" and function[0].startswith("WebApi")
    template.has_output("ApiFunction", {"Value": {"Ref": function[0]}})


def test_api_is_kept_warm_every_10_minutes_by_day_only() -> None:
    template = _template()
    all_rules = template.find_resources("AWS::Events::Rule").values()
    rules = [r for r in all_rules if "warmup" in json.dumps(r["Properties"]["Targets"])]
    assert len(rules) == 1
    assert rules[0]["Properties"]["ScheduleExpression"] == "cron(0/10 10-23,0-4 * * ? *)"
    assert json.dumps(rules[0]["Properties"]["Targets"][0]["Input"]) == json.dumps('{"warmup":true}')
