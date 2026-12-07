"""Stage 07: what GitHub Actions may do in this AWS account, and nothing more.

Deployed once, by you, from your laptop:

    cdk deploy LearningAwsDelivery -c github_repo=OWNER/REPO

The pipeline itself only ever deploys the app stack (`cdk deploy LearningAws`),
so it can never change its own permissions.

How a workflow gets AWS credentials without any stored keys:
1. GitHub's OIDC provider issues the running job a short-lived signed token
   (a JWT) naming the repository and the trigger, e.g.
   "repo:OWNER/REPO:environment:production".
2. The job calls sts:AssumeRoleWithWebIdentity with that token.
3. AWS checks the signature against the OIDC provider registered below and
   the claims against the role's trust policy, and returns credentials that
   expire within the hour.
"""

from aws_cdk import Aws, CfnOutput, Duration, Stack
from aws_cdk import aws_iam as iam
from constructs import Construct

GITHUB_OIDC_URL = "https://token.actions.githubusercontent.com"
GITHUB_OIDC_HOST = "token.actions.githubusercontent.com"

# CDK bootstrap (stage 00) creates roles with this qualifier in their names.
# `cdk deploy` does its work by assuming them: the deploy role drives
# CloudFormation, the publishing roles upload assets, the lookup role reads.
BOOTSTRAP_QUALIFIER = "hnb659fds"


class DeliveryStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        github_repo: str,
        app_stack_name: str,
        existing_oidc_provider_arn: str = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # One OIDC provider per URL per account. If another project already
        # registered GitHub's, pass its ARN with -c github_oidc_provider_arn=...
        if existing_oidc_provider_arn:
            provider_arn = existing_oidc_provider_arn
        else:
            provider = iam.OidcProviderNative(
                self,
                "GitHubOidc",
                url=GITHUB_OIDC_URL,
                client_ids=["sts.amazonaws.com"],
            )
            provider_arn = provider.oidc_provider_arn

        def github_principal(subject):
            """Trust tokens from GitHub, for this repository and trigger only."""
            return iam.WebIdentityPrincipal(
                provider_arn,
                conditions={
                    "StringEquals": {
                        f"{GITHUB_OIDC_HOST}:aud": "sts.amazonaws.com",
                        f"{GITHUB_OIDC_HOST}:sub": subject,
                    }
                },
            )

        account, region = Aws.ACCOUNT_ID, Aws.REGION

        def bootstrap_role(kind):
            return (
                f"arn:aws:iam::{account}:role/"
                f"cdk-{BOOTSTRAP_QUALIFIER}-{kind}-role-{account}-{region}"
            )

        # --- Diff role: pull requests, read-only ----------------------------------
        # Any pull request in the repository can get these credentials, so they
        # must not be able to change anything. `cdk diff` reads the deployed
        # template: through the bootstrap lookup role where it can, otherwise
        # with this role's own CloudFormation read permissions.
        diff_role = iam.Role(
            self,
            "DiffRole",
            description="GitHub Actions, pull requests: cdk diff (read only)",
            assumed_by=github_principal(f"repo:{github_repo}:pull_request"),
            max_session_duration=Duration.hours(1),
        )
        diff_role.add_to_policy(
            iam.PolicyStatement(
                actions=["sts:AssumeRole"],
                resources=[bootstrap_role("lookup")],
            )
        )
        diff_role.add_to_policy(
            iam.PolicyStatement(
                actions=[
                    "cloudformation:DescribeStacks",
                    "cloudformation:GetTemplate",
                    "cloudformation:ListStackResources",
                ],
                resources=[
                    f"arn:aws:cloudformation:{region}:{account}:stack/{app_stack_name}/*"
                ],
            )
        )
        diff_role.add_to_policy(
            iam.PolicyStatement(
                actions=["ssm:GetParameter"],
                resources=[
                    f"arn:aws:ssm:{region}:{account}:parameter/cdk-bootstrap/{BOOTSTRAP_QUALIFIER}/version"
                ],
            )
        )

        # --- Deploy role: the production environment only -----------------------------
        # The subject names a GitHub *environment*, not a branch: only jobs that
        # declare `environment: production` get it, and the environment's own
        # rules (allowed branches, required reviewers) apply before they run.
        deploy_role = iam.Role(
            self,
            "DeployRole",
            description="GitHub Actions, production environment: cdk deploy",
            assumed_by=github_principal(f"repo:{github_repo}:environment:production"),
            max_session_duration=Duration.hours(1),
        )
        # The role itself can do nothing but step into the bootstrap roles,
        # which are what CDK uses to publish assets and drive CloudFormation.
        deploy_role.add_to_policy(
            iam.PolicyStatement(
                actions=["sts:AssumeRole"],
                resources=[
                    bootstrap_role(kind)
                    for kind in ("deploy", "file-publishing", "image-publishing", "lookup")
                ],
            )
        )

        CfnOutput(self, "DiffRoleArn", value=diff_role.role_arn)
        CfnOutput(self, "DeployRoleArn", value=deploy_role.role_arn)
