#!/usr/bin/env python3
"""Estimate what the stack costs per month, from its synthesized template.

    cd infra && cdk synth -q $CONTEXT && cd ..
    python3 tools/cost_model.py --quantities-only           # what bills, and how much of it
    cp tools/prices.example.json tools/prices.json            # then fill in your region's prices
    python3 tools/cost_model.py --prices tools/prices.json
    python3 tools/cost_model.py --prices tools/prices.json --tasks 6   # at full scale

The template says *what* is deployed (how many tasks of which size, load
balancers, NAT gateways, public IP addresses, database class and storage,
alarms...). The prices file says what each unit costs in your region, plus a
few usage assumptions the template cannot know (log volume, traffic). No prices
are built in: they differ by region and change over time, and looking them up
is part of the exercise. The estimate ignores the free tier, taxes and data
transfer to the internet, so the real bill can differ in both directions.

Standard library only.
"""

import argparse
import json
import sys
from pathlib import Path

DEFAULT_TEMPLATE = Path(__file__).resolve().parents[1] / "infra" / "cdk.out" / "LearningAws.template.json"


def resources_of(template, resource_type):
    return [r for r in template["Resources"].values() if r["Type"] == resource_type]


def quantities(template, tasks=None, usage=None):
    """Count what bills, per month. Returns a list of line items:
    (name, quantity, unit, price key, note)."""
    usage = usage or {}
    hours = usage.get("hours_per_month", 730)

    task_definition = resources_of(template, "AWS::ECS::TaskDefinition")[0]["Properties"]
    vcpu = int(task_definition["Cpu"]) / 1024
    memory_gb = int(task_definition["Memory"]) / 1024
    scaling = resources_of(template, "AWS::ApplicationAutoScaling::ScalableTarget")
    service = resources_of(template, "AWS::ECS::Service")[0]["Properties"]
    if tasks is None:
        if scaling:
            tasks = scaling[0]["Properties"]["MinCapacity"]
        else:
            tasks = service.get("DesiredCount", 1)
    public_task_ips = (
        tasks
        if service["NetworkConfiguration"]["AwsvpcConfiguration"].get("AssignPublicIp") == "ENABLED"
        else 0
    )

    load_balancers = resources_of(template, "AWS::ElasticLoadBalancingV2::LoadBalancer")
    # An internet-facing load balancer has a public IPv4 address in each of its subnets.
    load_balancer_ips = sum(
        len(lb["Properties"].get("Subnets", []))
        for lb in load_balancers
        if lb["Properties"].get("Scheme", "internet-facing") == "internet-facing"
    )
    nat_gateways = len(resources_of(template, "AWS::EC2::NatGateway"))

    (db,) = [r["Properties"] for r in resources_of(template, "AWS::RDS::DBInstance")]
    db_copies = 2 if db.get("MultiAZ") is True else 1
    db_storage = int(db.get("AllocatedStorage", 20))

    alarms = len(resources_of(template, "AWS::CloudWatch::Alarm"))
    # Each target-tracking policy makes AWS create two alarms of its own (stage 06).
    scaling_alarms = 2 * len(resources_of(template, "AWS::ApplicationAutoScaling::ScalingPolicy"))
    log_groups = resources_of(template, "AWS::Logs::LogGroup")
    retention_days = log_groups[0]["Properties"].get("RetentionInDays", 30) if log_groups else 30
    log_gb = usage.get("log_gb_per_month", 1)

    items = [
        ("Fargate vCPU", tasks * vcpu * hours, "vCPU-hours", "fargate_vcpu_hour",
         f"{tasks} tasks x {vcpu:g} vCPU"),
        ("Fargate memory", tasks * memory_gb * hours, "GB-hours", "fargate_gb_hour",
         f"{tasks} tasks x {memory_gb:g} GB"),
        ("Load balancer", len(load_balancers) * hours, "hours", "alb_hour", ""),
        ("Load balancer capacity units", len(load_balancers) * usage.get("alb_lcu", 1) * hours,
         "LCU-hours", "alb_lcu_hour", f"assumes {usage.get('alb_lcu', 1)} LCU on average"),
        ("NAT gateway", nat_gateways * hours, "hours", "nat_hour", f"{nat_gateways} gateway(s)"),
        ("NAT gateway data", usage.get("nat_gb_per_month", 5) if nat_gateways else 0, "GB",
         "nat_gb", "assumed traffic through NAT"),
        ("Public IPv4 addresses", (public_task_ips + load_balancer_ips + nat_gateways) * hours,
         "address-hours", "public_ipv4_hour",
         f"{public_task_ips} tasks + {load_balancer_ips} load balancer + {nat_gateways} NAT"),
        ("Database instance", db_copies * hours, "instance-hours", "rds_instance_hour",
         f"{db['DBInstanceClass']}" + (", Multi-AZ: 2 instances" if db_copies == 2 else "")),
        ("Database storage", db_copies * db_storage, "GB-months", "rds_storage_gb_month",
         f"{db_storage} GB" + (" x 2 (Multi-AZ)" if db_copies == 2 else "")),
        ("Secrets", len(resources_of(template, "AWS::SecretsManager::Secret")), "secret-months",
         "secret_month", ""),
        ("CloudWatch alarms", alarms + scaling_alarms, "alarm-months", "alarm_month",
         f"{alarms} in the stack + {scaling_alarms} from autoscaling"),
        ("CloudWatch dashboards", len(resources_of(template, "AWS::CloudWatch::Dashboard")),
         "dashboard-months", "dashboard_month", ""),
        ("Custom metrics", len(resources_of(template, "AWS::Logs::MetricFilter")), "metric-months",
         "custom_metric_month", "from metric filters"),
        ("Log ingestion", log_gb, "GB", "logs_ingest_gb", "assumed log volume"),
        ("Log storage", log_gb * retention_days / 30, "GB-months", "logs_store_gb_month",
         f"kept {retention_days} days"),
        ("Container image storage", usage.get("image_gb", 0.5), "GB-months", "ecr_gb_month",
         "assumed image size"),
    ]
    if resources_of(template, "AWS::Route53::RecordSet"):
        items.append(("Hosted zone", 1, "zone-months", "hosted_zone_month", "your domain (not in the stack)"))
    return [item for item in items if item[1]]


def hourly_keys():
    """Line items that bill by the hour whether or not anyone uses the service."""
    return {"fargate_vcpu_hour", "fargate_gb_hour", "alb_hour", "alb_lcu_hour", "nat_hour",
            "public_ipv4_hour", "rds_instance_hour"}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE,
                        help="synthesized template (default: infra/cdk.out/LearningAws.template.json)")
    parser.add_argument("--prices", type=Path, help="prices file, see tools/prices.example.json")
    parser.add_argument("--tasks", type=int, help="number of tasks (default: the autoscaling minimum)")
    parser.add_argument("--quantities-only", action="store_true", help="list quantities, no prices")
    args = parser.parse_args()

    if not args.template.exists():
        sys.exit(f"{args.template} not found: run `cdk synth -q` in infra/ first")
    template = json.loads(args.template.read_text())

    price_file = json.loads(args.prices.read_text()) if args.prices else {}
    prices = price_file.get("prices", {})
    usage = price_file.get("usage", {})
    items = quantities(template, tasks=args.tasks, usage=usage)
    hours = usage.get("hours_per_month", 730)

    if args.quantities_only or not args.prices:
        print(f"What bills per month ({hours:g} hours), from {args.template.name}:\n")
        for name, quantity, unit, key, note in items:
            print(f"  {name:30} {quantity:12,.1f} {unit:16} {note}")
        if not args.prices:
            print("\nAdd --prices tools/prices.json (copy tools/prices.example.json) for amounts.")
        return

    missing = sorted({key for _, _, _, key, _ in items if prices.get(key) is None})
    if missing:
        help_text = price_file.get("_where_to_find", {})
        print("Fill in these prices first:\n")
        for key in missing:
            print(f"  {key:22} {help_text.get(key, '')}")
        sys.exit(2)

    rows = [(name, quantity, unit, prices[key], quantity * prices[key], key, note)
            for name, quantity, unit, key, note in items]
    total = sum(row[4] for row in rows)
    per_hour = sum(row[4] for row in rows if row[5] in hourly_keys()) / hours
    region = price_file.get("region", "?")
    currency = price_file.get("currency", "USD")

    print(f"Estimate per month ({hours:g} hours, region {region}, {currency}), from {args.template.name}:\n")
    print(f"  {'item':30} {'quantity':>12} {'unit':16} {'price':>10} {'per month':>10} {'share':>6}")
    for name, quantity, unit, price, cost, key, note in sorted(rows, key=lambda row: -row[4]):
        share = 100 * cost / total if total else 0
        print(f"  {name:30} {quantity:12,.1f} {unit:16} {price:10.4f} {cost:10.2f} {share:5.1f}%  {note}")
    print(f"\n  {'total per month':30} {'':12} {'':16} {'':10} {total:10.2f}")
    print(f"  {'of which by the hour, per hour deployed':58} {per_hour:10.4f}")


if __name__ == "__main__":
    main()
