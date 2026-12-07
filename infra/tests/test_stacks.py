"""The lessons of stages 01-07, written down as checks on the synthesized templates.

    cd infra
    pip install -r requirements.txt -r requirements-dev.txt
    pytest tests

Each test pins a property an earlier stage chose on purpose, so a change that
quietly undoes it fails in the pull request instead of in production. Nothing
here talks to AWS: the stacks are synthesized in memory.
"""

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from learning_aws.app_stack import AppStack
from learning_aws.delivery_stack import DeliveryStack


def synthesize(**context):
    app = cdk.App(context=context)
    return Template.from_stack(AppStack(app, "Test"))


@pytest.fixture(scope="module")
def default():
    return synthesize()


@pytest.fixture(scope="module")
def with_exec():
    return synthesize(exec="true")


# --- Stage 01: deploy ------------------------------------------------------------


def test_no_nat_gateway_by_default(default):
    default.resource_count_is("AWS::EC2::NatGateway", 0)


def test_tasks_run_on_arm64(default):
    default.has_resource_properties(
        "AWS::ECS::TaskDefinition",
        {"RuntimePlatform": {"CpuArchitecture": "ARM64", "OperatingSystemFamily": "LINUX"}},
    )


def test_log_group_is_deleted_with_the_stack(default):
    default.has_resource("AWS::Logs::LogGroup", {"DeletionPolicy": "Delete"})


# --- Stage 02: persistence ---------------------------------------------------------


def test_database_is_private_and_encrypted(default):
    default.has_resource_properties(
        "AWS::RDS::DBInstance",
        {"PubliclyAccessible": False, "StorageEncrypted": True},
    )


def test_database_accepts_only_the_app_security_group(default):
    rules = default.find_resources(
        "AWS::EC2::SecurityGroupIngress",
        {"Properties": {"Description": "Postgres from the app tasks"}},
    )
    assert len(rules) == 1
    (rule,) = rules.values()
    assert "SourceSecurityGroupId" in rule["Properties"]
    assert "CidrIp" not in rule["Properties"]


def test_password_comes_from_secrets_manager(default):
    definition = default.find_resources("AWS::ECS::TaskDefinition")
    (task,) = definition.values()
    container = task["Properties"]["ContainerDefinitions"][0]
    secret_names = {secret["Name"] for secret in container["Secrets"]}
    assert "PGPASSWORD" in secret_names
    assert "PGPASSWORD" not in {variable["Name"] for variable in container["Environment"]}


# --- Stage 03: security ------------------------------------------------------------


def test_container_is_hardened_by_default(default):
    default.has_resource_properties(
        "AWS::ECS::TaskDefinition",
        {
            "ContainerDefinitions": [
                Match.object_like(
                    {
                        "ReadonlyRootFilesystem": True,
                        "Environment": Match.array_with(
                            [{"Name": "PGSSLMODE", "Value": "verify-full"}]
                        ),
                    }
                )
            ]
        },
    )
    default.has_resource_properties("AWS::ECS::Service", {"EnableExecuteCommand": False})


def test_exec_switch_trades_read_only_for_a_shell(with_exec):
    with_exec.has_resource_properties("AWS::ECS::Service", {"EnableExecuteCommand": True})
    with_exec.has_resource_properties(
        "AWS::ECS::TaskDefinition",
        {"ContainerDefinitions": [Match.object_like({"ReadonlyRootFilesystem": False})]},
    )


def test_chaos_endpoints_are_off_by_default(default):
    default.has_resource_properties(
        "AWS::ECS::TaskDefinition",
        {
            "ContainerDefinitions": [
                Match.object_like(
                    {"Environment": Match.array_with([{"Name": "CHAOS_ENDPOINTS", "Value": "false"}])}
                )
            ]
        },
    )


# --- Stage 04: observability -----------------------------------------------------------


def test_every_alarm_notifies_when_it_fires_and_recovers(default):
    alarms = default.find_resources("AWS::CloudWatch::Alarm")
    assert len(alarms) == 6
    for alarm in alarms.values():
        assert alarm["Properties"]["AlarmActions"]
        assert alarm["Properties"]["OKActions"]


# --- Stage 05: availability ----------------------------------------------------------


def test_deployments_keep_full_capacity(default):
    default.has_resource_properties(
        "AWS::ECS::Service",
        {
            "DeploymentConfiguration": Match.object_like(
                {"MinimumHealthyPercent": 100, "MaximumPercent": 200}
            )
        },
    )


# --- Stage 06: scalability -------------------------------------------------------------


def test_autoscaling_owns_the_task_count(default):
    default.has_resource_properties("AWS::ECS::Service", {"DesiredCount": Match.absent()})
    default.has_resource_properties(
        "AWS::ApplicationAutoScaling::ScalableTarget", {"MinCapacity": 2, "MaxCapacity": 6}
    )


# --- Stage 07: delivery ------------------------------------------------------------------


def test_deployments_roll_back_on_error_alarms(default):
    default.has_resource_properties(
        "AWS::ECS::Service",
        {
            "DeploymentConfiguration": Match.object_like(
                {"Alarms": Match.object_like({"Enable": True, "Rollback": True})}
            )
        },
    )


# --- Stage 08: recovery --------------------------------------------------------------------


def test_point_in_time_recovery_covers_a_week(default):
    default.has_resource_properties(
        "AWS::RDS::DBInstance", {"BackupRetentionPeriod": 7, "CopyTagsToSnapshot": True}
    )


def test_learning_default_deletes_the_database_with_the_stack(default):
    default.has_resource(
        "AWS::RDS::DBInstance",
        {"DeletionPolicy": "Delete", "Properties": Match.object_like({"DeletionProtection": False})},
    )


def test_protect_data_keeps_the_database_and_its_backups():
    protected = synthesize(protect_data="true")
    protected.has_resource(
        "AWS::RDS::DBInstance",
        {
            "DeletionPolicy": "Snapshot",
            "UpdateReplacePolicy": "Snapshot",
            "Properties": Match.object_like(
                {"DeletionProtection": True, "DeleteAutomatedBackups": False}
            ),
        },
    )


# --- Stage 09: cost ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "resource_type, component",
    [
        ("AWS::EC2::VPC", "network"),
        ("AWS::ECS::Service", "app"),
        ("AWS::ElasticLoadBalancingV2::LoadBalancer", "app"),
        ("AWS::RDS::DBInstance", "database"),
        ("AWS::CloudWatch::Alarm", "observability"),
    ],
)
def test_billed_resources_carry_a_component_tag(default, resource_type, component):
    for resource in default.find_resources(resource_type).values():
        tags = {tag["Key"]: tag["Value"] for tag in resource["Properties"]["Tags"]}
        assert tags.get("component") == component


def test_tasks_inherit_the_service_tags(default):
    default.has_resource_properties(
        "AWS::ECS::Service", {"PropagateTags": "SERVICE", "EnableECSManagedTags": True}
    )


def test_budget_only_on_request_and_scoped_to_the_project(default):
    default.resource_count_is("AWS::Budgets::Budget", 0)
    with_budget = synthesize(budget="20", alarm_email="someone@example.com")
    with_budget.has_resource_properties(
        "AWS::Budgets::Budget",
        {
            "Budget": Match.object_like(
                {
                    "BudgetLimit": {"Amount": 20, "Unit": "USD"},
                    "CostFilters": {"TagKeyValue": ["user:project$LearningAWS"]},
                }
            )
        },
    )


def test_budget_without_email_is_refused():
    with pytest.raises(Exception, match="alarm_email"):
        synthesize(budget="20")


@pytest.fixture(scope="module")
def delivery():
    app = cdk.App()
    stack = DeliveryStack(app, "Delivery", github_repo="octo/notes", app_stack_name="LearningAws")
    return Template.from_stack(stack)


def trust_subjects(template):
    subjects = {}
    for name, role in template.find_resources("AWS::IAM::Role").items():
        (statement,) = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
        condition = statement["Condition"]["StringEquals"]
        subjects[name] = condition["token.actions.githubusercontent.com:sub"]
    return subjects


def test_pipeline_roles_trust_only_this_repository(delivery):
    subjects = sorted(trust_subjects(delivery).values())
    assert subjects == [
        "repo:octo/notes:environment:production",
        "repo:octo/notes:pull_request",
    ]


def test_pull_request_role_cannot_deploy(delivery):
    for name, policy in delivery.find_resources("AWS::IAM::Policy").items():
        if not name.startswith("DiffRole"):
            continue
        text = str(policy["Properties"]["PolicyDocument"])
        assert "deploy-role" not in text
        assert "publishing-role" not in text
