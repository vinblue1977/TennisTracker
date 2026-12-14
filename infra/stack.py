"""The Tennis Tracker stack: data table, weekly WTN sync, sign-in, API, hosting and the GitHub deploy role."""

import re
from pathlib import Path

from aws_cdk import CfnOutput, DefaultStackSynthesizer, Duration, RemovalPolicy, Stack
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from cdk_nag import NagPackSuppression, NagSuppressions, RegexAppliesTo
from constructs import Construct

from infra.push import VAPID_PARAM, grant_vapid
from infra.web import Web

GITHUB = "token.actions.githubusercontent.com"


class TennisTrackerStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # One table for everything, keyed by user (PK) and item type (SK), as in the plan's data model.
        self.table = dynamodb.TableV2(
            self,
            "Table",
            partition_key=dynamodb.Attribute(name="PK", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="SK", type=dynamodb.AttributeType.STRING),
            billing=dynamodb.Billing.on_demand(),
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            deletion_protection=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        CfnOutput(self, "TableName", value=self.table.table_name)

        topic = self._alert_topic()
        # Locked runtime dependencies (layer/requirements-layer.txt), built by `make layer`.
        layer_dir = self.node.try_get_context("layerDir") or "build/layer"
        if not Path(layer_dir).is_dir():
            raise FileNotFoundError(f"Lambda layer not found at {layer_dir}; run `make layer` first")
        self.layer = lambda_.LayerVersion(
            self,
            "Deps",
            code=lambda_.Code.from_asset(layer_dir),
            compatible_runtimes=[lambda_.Runtime.PYTHON_3_14],
            compatible_architectures=[lambda_.Architecture.ARM_64],
            description="Locked runtime dependencies (layer/requirements-layer.txt)",
        )
        self.push_env = {"VAPID_KEY_PARAM": VAPID_PARAM, "VAPID_SUBJECT": "https://github.com/vinblue1977/TennisTracker"}
        # ITF's Cloudflare challenges AWS IPs (since 2026-12-02), so the WTN sync runs on GitHub Actions
        # (.github/workflows/wtn-sync.yml, also started by "Sync now"), not in a Lambda.
        self.scheduled_fns: list[lambda_.Function] = []
        calendar = self._scheduled(
            "CalendarSync", "calendar_sync.handler.handler", [events.Schedule.rate(Duration.minutes(30))], topic
        )
        self._scheduled("Reminders", "push.reminders.handler", [events.Schedule.rate(Duration.minutes(30))], topic)
        self._backup(topic)
        self._crash_alarm(topic)
        site_dir = self.node.try_get_context("siteDir") or "frontend/dist"
        web = Web(
            self,
            "Web",
            table=self.table,
            site_dir=site_dir,
            calendar_fn=calendar,  # pyright: ignore[reportArgumentType]
            layer=self.layer,
            push_env=self.push_env,
            topic=topic,  # pyright: ignore[reportArgumentType]
        )

        self._budget()

        github_repo: str = self.node.try_get_context("githubRepo") or ""
        if github_repo:
            self._github_deploy_role(github_repo, web.api_fn)
            self._github_wtn_sync_role(github_repo)

    def _budget(self) -> None:
        """Emails the alert address at 80% of the monthly limit (actual) and 100% (forecast). Two budgets are free."""
        alert_email: str = self.node.try_get_context("alertEmail") or ""
        if not alert_email:
            return
        limit = float(self.node.try_get_context("monthlyBudgetUsd") or 5)

        def notify(threshold: int, kind: str) -> budgets.CfnBudget.NotificationWithSubscribersProperty:
            return budgets.CfnBudget.NotificationWithSubscribersProperty(
                notification=budgets.CfnBudget.NotificationProperty(
                    comparison_operator="GREATER_THAN", notification_type=kind, threshold=threshold, threshold_type="PERCENTAGE"
                ),
                subscribers=[budgets.CfnBudget.SubscriberProperty(subscription_type="EMAIL", address=alert_email)],
            )

        budgets.CfnBudget(
            self,
            "MonthlyBudget",
            budget=budgets.CfnBudget.BudgetDataProperty(
                budget_type="COST",
                time_unit="MONTHLY",
                budget_limit=budgets.CfnBudget.SpendProperty(amount=limit, unit="USD"),
            ),
            notifications_with_subscribers=[notify(80, "ACTUAL"), notify(100, "FORECASTED")],
        )

    def _backup(self, topic: sns.Topic) -> None:
        """Sundays: the whole table as a JSON file in a private bucket, kept 90 days (point-in-time recovery stays on)."""
        bucket = s3.Bucket(
            self,
            "BackupBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            minimum_tls_version=1.2,
            lifecycle_rules=[
                s3.LifecycleRule(expiration=Duration.days(90), abort_incomplete_multipart_upload_after=Duration.days(1))
            ],
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            removal_policy=RemovalPolicy.RETAIN,
        )
        fn = self._scheduled(
            "Backup",
            "backup.handler.handler",
            [events.Schedule.cron(minute="0", hour="6", week_day="SUN")],
            topic,
            retention=logs.RetentionDays.TWO_WEEKS,  # a weekly job: keep the run before the failing one
        )
        fn.add_environment("BACKUP_BUCKET", bucket.bucket_name)
        fn.add_to_role_policy(iam.PolicyStatement(actions=["s3:PutObject"], resources=[bucket.arn_for_objects("backups/*")]))
        NagSuppressions.add_resource_suppressions(
            bucket, [NagPackSuppression(id="AwsSolutions-S1", reason="Backups only; access logging costs extra")]
        )

    def _crash_alarm(self, topic: sns.Topic) -> None:
        """One alarm for every scheduled Lambda (each alarm past the free 10 costs $0.10/month); the logs say which one."""
        metrics = {f"e{i}": fn.metric_errors(period=Duration.days(1)) for i, fn in enumerate(self.scheduled_fns)}
        total = cloudwatch.MathExpression(
            expression="+".join(f"FILL({k},0)" for k in metrics), using_metrics=metrics, period=Duration.days(1)
        )
        total.create_alarm(
            self,
            "ScheduledErrors",
            threshold=1,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            alarm_description="A scheduled Lambda crashed (calendar sync, reminders or backup)",
        ).add_alarm_action(cw_actions.SnsAction(topic))  # pyright: ignore[reportArgumentType]

    def _alert_topic(self) -> sns.Topic:
        topic = sns.Topic(self, "AlertTopic", enforce_ssl=True)
        alert_email: str = self.node.try_get_context("alertEmail") or ""
        if alert_email:
            topic.add_subscription(subs.EmailSubscription(alert_email))  # pyright: ignore[reportArgumentType]
        NagSuppressions.add_resource_suppressions(
            topic,
            [NagPackSuppression(id="AwsSolutions-SNS2", reason="Alerts hold no secrets; a customer-managed key costs $1/month")],
        )
        return topic

    def _scheduled(
        self,
        name: str,
        handler: str,
        schedules: list[events.Schedule],
        topic: sns.Topic,
        retention: logs.RetentionDays = logs.RetentionDays.ONE_WEEK,
    ) -> lambda_.Function:
        """A Lambda on a schedule, with table access and 7-day logs (14 for the weekly backup); `_crash_alarm` covers crashes."""
        fn = lambda_.Function(
            self,
            name,
            runtime=lambda_.Runtime.PYTHON_3_14,
            architecture=lambda_.Architecture.ARM_64,
            handler=handler,
            code=lambda_.Code.from_asset("backend", exclude=["**/__pycache__"]),
            memory_size=256,
            timeout=Duration.seconds(60),
            environment={"TABLE_NAME": self.table.table_name, "ALERT_TOPIC_ARN": topic.topic_arn, **self.push_env},
            layers=[self.layer],  # pyright: ignore[reportArgumentType]
            log_group=logs.LogGroup(self, f"{name}Logs", retention=retention),
        )
        self.table.grant_read_write_data(fn)
        grant_vapid(fn)
        topic.grant_publish(fn)
        target = targets.LambdaFunction(fn)  # pyright: ignore[reportArgumentType]
        for i, schedule in enumerate(schedules):
            suffix = "" if i == 0 else str(i + 1)
            events.Rule(self, f"{name}Schedule{suffix}", schedule=schedule, targets=[target])  # pyright: ignore[reportArgumentType]
        self.scheduled_fns.append(fn)
        CfnOutput(self, f"{name}Function", value=fn.function_name)
        NagSuppressions.add_resource_suppressions(
            fn,
            [
                NagPackSuppression(
                    id="AwsSolutions-IAM4",
                    reason="AWSLambdaBasicExecutionRole only allows writing this function's logs",
                    applies_to=["Policy::arn:<AWS::Partition>:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"],
                ),
                NagPackSuppression(
                    id="AwsSolutions-IAM5",
                    reason="CDK's table grant includes its indexes",
                    applies_to=[RegexAppliesTo(regex=r"/^Resource::<Table.+\.Arn>\/index\/\*$/g")],
                ),
            ],
            apply_to_children=True,
        )
        return fn

    def _github_deploy_role(self, github_repo: str, api_fn: lambda_.Function) -> None:
        """Role for GitHub Actions in this repo's production environment. Reuses the account's OIDC provider."""
        if not re.fullmatch(r"[\w.-]+(@\d+)?/[\w.-]+(@\d+)?", github_repo):
            raise ValueError("githubRepo must be owner/repo or owner@id/repo@id")
        synthesizer = self.synthesizer
        qualifier = (
            synthesizer.bootstrap_qualifier if isinstance(synthesizer, DefaultStackSynthesizer) else None
        ) or DefaultStackSynthesizer.DEFAULT_QUALIFIER
        provider_arn = f"arn:{self.partition}:iam::{self.account}:oidc-provider/{GITHUB}"
        role = iam.Role(
            self,
            "GitHubDeployRole",
            description=f"GitHub Actions deploys from {github_repo} (production environment only)",
            max_session_duration=Duration.hours(1),
            assumed_by=iam.WebIdentityPrincipal(  # pyright: ignore[reportArgumentType]
                provider_arn,
                conditions={
                    "StringEquals": {
                        f"{GITHUB}:aud": "sts.amazonaws.com",
                        f"{GITHUB}:sub": f"repo:{github_repo}:environment:production",
                    }
                },
            ),
        )
        # Deploys go through the CDK bootstrap roles.
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["sts:AssumeRole"],
                resources=[f"arn:{self.partition}:iam::{self.account}:role/cdk-{qualifier}-*-{self.account}-{self.region}"],
            )
        )
        self.table.grant(role, "dynamodb:DescribeTable")  # smoke test
        role.add_to_policy(  # smoke test: one call to the API function proves its code and layer import
            iam.PolicyStatement(actions=["lambda:InvokeFunction"], resources=[api_fn.function_arn])
        )
        NagSuppressions.add_resource_suppressions(
            role,
            [
                NagPackSuppression(
                    id="AwsSolutions-IAM5",
                    reason="Only sts:AssumeRole on this account's CDK bootstrap roles",
                    # Partition and account render as literals or tokens depending on flags and credentials.
                    applies_to=[RegexAppliesTo(regex=rf"/^Resource::arn:.+:iam::.+:role\/cdk-{qualifier}-\*-.+$/g")],
                )
            ],
            apply_to_children=True,
        )
        CfnOutput(self, "GitHubDeployRoleArn", value=role.role_arn)

    def _github_wtn_sync_role(self, github_repo: str) -> None:
        """Role for the scheduled WTN sync workflow: table items and the push key only, and only from this repo's main branch."""
        role = iam.Role(
            self,
            "GitHubWtnSyncRole",
            description=f"GitHub Actions WTN sync from {github_repo} (main branch only; table access only)",
            max_session_duration=Duration.hours(1),
            assumed_by=iam.WebIdentityPrincipal(  # pyright: ignore[reportArgumentType]
                f"arn:{self.partition}:iam::{self.account}:oidc-provider/{GITHUB}",
                conditions={
                    "StringEquals": {
                        f"{GITHUB}:aud": "sts.amazonaws.com",
                        f"{GITHUB}:sub": f"repo:{github_repo}:ref:refs/heads/main",
                    }
                },
            ),
        )
        # Sync (scan, get, put, batch write) plus web push to the user's devices (query; delete expired subscriptions).
        self.table.grant(
            role,
            "dynamodb:Scan",
            "dynamodb:GetItem",
            "dynamodb:PutItem",
            "dynamodb:BatchWriteItem",
            "dynamodb:Query",
            "dynamodb:DeleteItem",
        )
        grant_vapid(role)
        CfnOutput(self, "GitHubWtnSyncRoleArn", value=role.role_arn)
