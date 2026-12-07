#!/usr/bin/env python3
"""CDK entry point: `cdk synth`, `cdk diff`, `cdk deploy`, `cdk destroy` all start here."""

import aws_cdk as cdk

from learning_aws.app_stack import AppStack

app = cdk.App()

# No env= here: the stack deploys to whatever account and region your AWS CLI
# profile points at (`aws configure sso`, then `export AWS_PROFILE=...`).
AppStack(app, "LearningAws")

# Tag everything, so the bill can be filtered by project (stage 09).
cdk.Tags.of(app).add("project", "LearningAWS")

app.synth()
