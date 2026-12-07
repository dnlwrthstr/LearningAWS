#!/usr/bin/env python3
"""CDK entry point: `cdk synth`, `cdk diff`, `cdk deploy`, `cdk destroy` all start here.

Two stacks:
- LearningAws: the app (stages 01-06). The pipeline deploys this one.
- LearningAwsDelivery: the roles GitHub Actions uses (stage 07). Only created
  when you pass -c github_repo=OWNER/REPO, and deployed by you, never by the
  pipeline. Name the stack on the command line (`cdk deploy LearningAws`) once
  both exist.
"""

import aws_cdk as cdk

from learning_aws.app_stack import AppStack
from learning_aws.delivery_stack import DeliveryStack

app = cdk.App()

# No env= here: the stacks deploy to whatever account and region your AWS CLI
# profile points at (`aws configure sso`, then `export AWS_PROFILE=...`), or
# that the pipeline's credentials belong to.
app_stack = AppStack(app, "LearningAws")

github_repo = app.node.try_get_context("github_repo")
if github_repo:
    DeliveryStack(
        app,
        "LearningAwsDelivery",
        github_repo=github_repo,
        app_stack_name=app_stack.stack_name,
        existing_oidc_provider_arn=app.node.try_get_context("github_oidc_provider_arn"),
    )

# Tag everything, so the bill can be filtered by project (stage 09).
cdk.Tags.of(app).add("project", "LearningAWS")

app.synth()
