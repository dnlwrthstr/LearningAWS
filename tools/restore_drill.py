#!/usr/bin/env python3
"""Restore drill: prove the backups work, and measure how long a restore takes.

    python3 tools/restore_drill.py                                # latest restorable time
    python3 tools/restore_drill.py --restore-time 2026-12-07T14:03:00Z
    python3 tools/restore_drill.py --keep                         # leave the restored copy running

What it does, printing every AWS CLI command before running it:
1. Finds the stack's database and how far back it can be restored.
2. Restores it to a point in time as a NEW instance ("notes-drill-..."),
   in the same private subnets and security group. RDS never restores in place.
3. Waits until the copy is available.
4. Runs two one-off ECS tasks with the app's own image, network and
   credentials, which count the notes in the live database and in the copy.
   (Both databases are private: only something inside the VPC can reach them.)
5. Prints what each contains and how long each step took.
6. Deletes the copy, unless --keep.

The copy bills like the database while it exists. Uses the AWS CLI and your
current credentials (AWS_PROFILE); standard library only.
"""

import argparse
import json
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone

CONTAINER = "web"  # the container name the CDK pattern gives the app
DRILL_PREFIX = "notes-drill-"

# Runs inside the app's container (python and psycopg are there). The host is
# passed explicitly, so the database credentials ECS injects are reused, but
# pointed at whichever instance we want to look at.
VERIFY_SCRIPT = """
import json, os, psycopg
host = os.environ["VERIFY_HOST"]
with psycopg.connect(host=host, connect_timeout=10) as conn:
    count, max_id = conn.execute("SELECT count(*), max(id) FROM notes").fetchone()
    latest = conn.execute("SELECT id, text FROM notes ORDER BY id DESC LIMIT 3").fetchall()
print("VERIFY " + json.dumps({"host": host, "notes": count, "max_id": max_id, "latest": latest}))
"""


def aws(*args):
    """Run an AWS CLI command, show it, and return its parsed JSON output."""
    command = ["aws", *args, "--output", "json"]
    print("$ " + shlex.join(command), flush=True)
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(f"command failed:\n{result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def step(title):
    print(f"\n=== {title}", flush=True)
    return time.monotonic()


def find_source_database(identifier):
    instances = aws("rds", "describe-db-instances")["DBInstances"]
    if identifier:
        matches = [db for db in instances if db["DBInstanceIdentifier"] == identifier]
    else:
        matches = [
            db for db in instances
            if db.get("DBName") == "notes" and not db["DBInstanceIdentifier"].startswith(DRILL_PREFIX)
        ]
    if len(matches) != 1:
        names = [db["DBInstanceIdentifier"] for db in matches]
        sys.exit(f"expected one database, found {names or 'none'}; pass --source")
    return matches[0]


def wait_for_database(identifier, timeout_minutes=60):
    deadline = time.monotonic() + timeout_minutes * 60
    last_status = None
    while time.monotonic() < deadline:
        (db,) = aws("rds", "describe-db-instances", "--db-instance-identifier", identifier)["DBInstances"]
        status = db["DBInstanceStatus"]
        if status != last_status:
            print(f"    status: {status}", flush=True)
            last_status = status
        if status == "available":
            return db
        time.sleep(30)
    sys.exit(f"{identifier} not available after {timeout_minutes} minutes")


def find_service():
    clusters = [arn for arn in aws("ecs", "list-clusters")["clusterArns"] if "LearningAws" in arn]
    if len(clusters) != 1:
        sys.exit(f"expected one LearningAws cluster, found {clusters}")
    cluster = clusters[0]
    (service_arn,) = aws("ecs", "list-services", "--cluster", cluster)["serviceArns"]
    (service,) = aws("ecs", "describe-services", "--cluster", cluster, "--services", service_arn)["services"]
    return cluster, service


def verify(cluster, service, host):
    """Count the notes on `host` from a one-off task inside the VPC."""
    network = service["networkConfiguration"]
    overrides = {
        "containerOverrides": [
            {
                "name": CONTAINER,
                "command": ["python", "-c", VERIFY_SCRIPT],
                "environment": [{"name": "VERIFY_HOST", "value": host}],
            }
        ]
    }
    (task,) = aws(
        "ecs", "run-task",
        "--cluster", cluster,
        "--task-definition", service["taskDefinition"],
        "--launch-type", "FARGATE",
        "--network-configuration", json.dumps(network),
        "--overrides", json.dumps(overrides),
    )["tasks"]
    task_arn = task["taskArn"]
    aws("ecs", "wait", "tasks-stopped", "--cluster", cluster, "--tasks", task_arn)
    (stopped,) = aws("ecs", "describe-tasks", "--cluster", cluster, "--tasks", task_arn)["tasks"]
    exit_code = stopped["containers"][0].get("exitCode")

    # The task's output is in the service's log group, stream "<prefix>/web/<task id>".
    definition = aws("ecs", "describe-task-definition", "--task-definition", service["taskDefinition"])
    options = definition["taskDefinition"]["containerDefinitions"][0]["logConfiguration"]["options"]
    stream = f"{options['awslogs-stream-prefix']}/{CONTAINER}/{task_arn.split('/')[-1]}"
    events = aws(
        "logs", "get-log-events",
        "--log-group-name", options["awslogs-group"],
        "--log-stream-name", stream,
        "--start-from-head",
    )["events"]
    for event in events:
        if event["message"].startswith("VERIFY "):
            return json.loads(event["message"][len("VERIFY "):])
    reason = stopped.get("stoppedReason", "")
    output = "\n".join(event["message"] for event in events[-10:])
    sys.exit(f"verification task failed (exit {exit_code}, {reason}):\n{output}")


def minutes(seconds):
    return f"{seconds / 60:.1f} min"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", help="database identifier (default: the stack's notes database)")
    parser.add_argument("--restore-time", help="UTC time to restore to, e.g. 2026-12-07T14:03:00Z "
                                               "(default: the latest restorable time)")
    parser.add_argument("--keep", action="store_true", help="do not delete the restored copy")
    args = parser.parse_args()

    started = step("Source database")
    source = find_source_database(args.source)
    source_id = source["DBInstanceIdentifier"]
    print(f"    {source_id}: earliest restorable {source.get('EarliestRestorableTime', '?')}, "
          f"latest restorable {source.get('LatestRestorableTime', '?')}")

    restore_started = step("Restore to a new instance")
    drill_id = DRILL_PREFIX + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    point = ["--restore-time", args.restore_time] if args.restore_time else ["--use-latest-restorable-time"]
    aws(
        "rds", "restore-db-instance-to-point-in-time",
        "--source-db-instance-identifier", source_id,
        "--target-db-instance-identifier", drill_id,
        *point,
        "--db-subnet-group-name", source["DBSubnetGroup"]["DBSubnetGroupName"],
        "--vpc-security-group-ids", *[group["VpcSecurityGroupId"] for group in source["VpcSecurityGroups"]],
        "--db-instance-class", source["DBInstanceClass"],
        "--no-multi-az",
        "--no-publicly-accessible",
        "--no-deletion-protection",
        "--copy-tags-to-snapshot",
        "--tags", "Key=project,Value=LearningAWS", "Key=purpose,Value=restore-drill",
    )
    drill = wait_for_database(drill_id)
    restore_seconds = time.monotonic() - restore_started

    verify_started = step("Verify both databases from inside the VPC")
    cluster, service = find_service()
    live = verify(cluster, service, source["Endpoint"]["Address"])
    restored = verify(cluster, service, drill["Endpoint"]["Address"])
    verify_seconds = time.monotonic() - verify_started

    step("Result")
    for label, result in (("live    ", live), ("restored", restored)):
        print(f"    {label}: {result['notes']} notes, highest id {result['max_id']}, latest {result['latest']}")
    print(f"    restore to point in time: {minutes(restore_seconds)}")
    print(f"    verification:             {minutes(verify_seconds)}")
    print(f"    total so far:             {minutes(time.monotonic() - started)}")

    if args.keep:
        print(f"\nKept {drill_id} (it bills until deleted):\n"
              f"  aws rds delete-db-instance --db-instance-identifier {drill_id} "
              f"--skip-final-snapshot --delete-automated-backups")
        return
    step("Delete the restored copy")
    aws(
        "rds", "delete-db-instance",
        "--db-instance-identifier", drill_id,
        "--skip-final-snapshot",
        "--delete-automated-backups",
    )
    print(f"    {drill_id} is being deleted")


if __name__ == "__main__":
    main()
