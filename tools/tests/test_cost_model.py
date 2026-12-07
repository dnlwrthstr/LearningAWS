"""Tests for tools/cost_model.py, on small hand-made templates.

    pytest tools/tests
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cost_model  # noqa: E402


def template(assign_public_ip="ENABLED", nat_gateways=0, multi_az=False, min_tasks=2, policies=2):
    resources = {
        "TaskDef": {"Type": "AWS::ECS::TaskDefinition", "Properties": {"Cpu": "256", "Memory": "512"}},
        "Service": {
            "Type": "AWS::ECS::Service",
            "Properties": {"NetworkConfiguration": {"AwsvpcConfiguration": {"AssignPublicIp": assign_public_ip}}},
        },
        "Scaling": {
            "Type": "AWS::ApplicationAutoScaling::ScalableTarget",
            "Properties": {"MinCapacity": min_tasks, "MaxCapacity": 6},
        },
        "LB": {
            "Type": "AWS::ElasticLoadBalancingV2::LoadBalancer",
            "Properties": {"Scheme": "internet-facing", "Subnets": ["a", "b"]},
        },
        "DB": {
            "Type": "AWS::RDS::DBInstance",
            "Properties": {"DBInstanceClass": "db.t4g.micro", "AllocatedStorage": "20", "MultiAZ": multi_az},
        },
        "Alarm": {"Type": "AWS::CloudWatch::Alarm", "Properties": {}},
        "Logs": {"Type": "AWS::Logs::LogGroup", "Properties": {"RetentionInDays": 7}},
    }
    for n in range(nat_gateways):
        resources[f"Nat{n}"] = {"Type": "AWS::EC2::NatGateway", "Properties": {}}
    for n in range(policies):
        resources[f"Policy{n}"] = {"Type": "AWS::ApplicationAutoScaling::ScalingPolicy", "Properties": {}}
    return {"Resources": resources}


def by_name(items):
    return {name: quantity for name, quantity, *_ in items}


def test_fargate_hours_follow_task_count_and_size():
    items = by_name(cost_model.quantities(template(), usage={"hours_per_month": 100}))
    assert items["Fargate vCPU"] == 2 * 0.25 * 100
    assert items["Fargate memory"] == 2 * 0.5 * 100


def test_tasks_override_the_autoscaling_minimum():
    items = by_name(cost_model.quantities(template(), tasks=6, usage={"hours_per_month": 1}))
    assert items["Fargate vCPU"] == 6 * 0.25


def test_public_ips_count_tasks_load_balancer_and_nat():
    public = by_name(cost_model.quantities(template(), usage={"hours_per_month": 1}))
    assert public["Public IPv4 addresses"] == 2 + 2  # two tasks, two load balancer subnets
    private = by_name(
        cost_model.quantities(template(assign_public_ip="DISABLED", nat_gateways=1), usage={"hours_per_month": 1})
    )
    assert private["Public IPv4 addresses"] == 2 + 1  # load balancer + the NAT gateway's address
    assert private["NAT gateway"] == 1


def test_no_nat_items_without_nat_gateways():
    items = by_name(cost_model.quantities(template()))
    assert "NAT gateway" not in items
    assert "NAT gateway data" not in items


def test_multi_az_doubles_the_database():
    single = by_name(cost_model.quantities(template(), usage={"hours_per_month": 1}))
    double = by_name(cost_model.quantities(template(multi_az=True), usage={"hours_per_month": 1}))
    assert double["Database instance"] == 2 * single["Database instance"]
    assert double["Database storage"] == 2 * single["Database storage"]


def test_alarms_include_the_ones_autoscaling_creates():
    items = by_name(cost_model.quantities(template(policies=2)))
    assert items["CloudWatch alarms"] == 1 + 4
