"""The one stack that grows stage by stage.

Stage 01: the notes container on Fargate behind a public load balancer.
Stage 02: an RDS Postgres database in isolated subnets, its password in
          Secrets Manager, and a security group rule letting only the app in.

Each stage edits this file; `git diff stage-01 stage-02 -- infra/` shows
exactly what a stage added.
"""

from pathlib import Path

from aws_cdk import Duration, RemovalPolicy, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_ecs_patterns as ecs_patterns
from aws_cdk import aws_logs as logs
from aws_cdk import aws_rds as rds
from constructs import Construct

APP_DIR = Path(__file__).resolve().parents[2] / "app"


class AppStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # --- Network -----------------------------------------------------------
        # A VPC across two Availability Zones with two kinds of subnet:
        # - public: a route to the internet gateway. The load balancer and the
        #   app tasks live here. (CDK's default would add private subnets with
        #   NAT gateways, which bill by the hour even when idle; stage 03
        #   revisits that trade-off.)
        # - isolated: no route to or from the internet at all. The database
        #   lives here (stage 02). It needs no NAT gateway, because it never
        #   starts a connection to the internet.
        vpc = ec2.Vpc(
            self,
            "Vpc",
            max_azs=2,
            nat_gateways=0,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="public",
                    subnet_type=ec2.SubnetType.PUBLIC,
                    cidr_mask=24,
                ),
                ec2.SubnetConfiguration(
                    name="isolated",
                    subnet_type=ec2.SubnetType.PRIVATE_ISOLATED,
                    cidr_mask=24,
                ),
            ],
        )

        cluster = ecs.Cluster(self, "Cluster", vpc=vpc)

        # An explicit log group, because the one the log driver would create is
        # kept after `cdk destroy`. One week of logs is plenty for experiments.
        log_group = logs.LogGroup(
            self,
            "ApiLogs",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # --- Database (stage 02) -----------------------------------------------
        # RDS runs Postgres for us: the machine, the OS, Postgres upgrades within
        # the chosen version, and daily backups. `from_generated_secret` makes
        # Secrets Manager invent the password, so it never appears in this code,
        # in the CloudFormation template, or in the image.
        database = rds.DatabaseInstance(
            self,
            "Database",
            engine=rds.DatabaseInstanceEngine.postgres(
                version=rds.PostgresEngineVersion.VER_17
            ),
            # The smallest Graviton class: plenty for a toy, and among the cheapest.
            instance_type=ec2.InstanceType.of(
                ec2.InstanceClass.BURSTABLE4_GRAVITON, ec2.InstanceSize.MICRO
            ),
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            publicly_accessible=False,
            credentials=rds.Credentials.from_generated_secret("notes"),
            database_name="notes",
            allocated_storage=20,  # GiB, the minimum for gp storage
            # Encryption at rest with an AWS-managed key: no extra cost, and it
            # cannot be switched on later without copying the data.
            storage_encrypted=True,
            # One instance in one AZ for now; stage 05 is about Multi-AZ.
            multi_az=False,
            backup_retention=Duration.days(1),
            # Learning-stack choices: `cdk destroy` really deletes the database
            # and its automated backups. The default (SNAPSHOT) would keep a
            # final snapshot that bills storage until you delete it by hand.
            # Stage 08 is about keeping data safe on purpose.
            removal_policy=RemovalPolicy.DESTROY,
            delete_automated_backups=True,
            deletion_protection=False,
        )

        # --- Service -----------------------------------------------------------
        # One high-level construct creates: the ECR image (built from ../app and
        # pushed at deploy time), a task definition, an ECS service, a load
        # balancer with a listener and target group, the security groups between
        # them, IAM roles, and the wiring to the log group. Run `cdk synth` to see them.
        service = ecs_patterns.ApplicationLoadBalancedFargateService(
            self,
            "Api",
            cluster=cluster,
            desired_count=2,
            cpu=256,  # 0.25 vCPU, the smallest Fargate size
            memory_limit_mib=512,
            # Graviton (ARM64): cheaper per hour, and it matches the image an
            # Apple Silicon Mac builds. An ARM image on an x86 task fails to
            # start with "exec format error".
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.ARM64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ),
            task_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            # Needed to pull the image and read the secret without a NAT gateway.
            assign_public_ip=True,
            # If new tasks keep failing, roll back instead of retrying for hours.
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            # Lets you open a shell in a running task (`aws ecs execute-command`):
            # the way into the VPC for looking at the private database.
            enable_execute_command=True,
            task_image_options=ecs_patterns.ApplicationLoadBalancedTaskImageOptions(
                image=ecs.ContainerImage.from_asset(
                    str(APP_DIR),
                    platform=ecr_assets.Platform.LINUX_ARM64,
                ),
                container_port=8000,
                log_driver=ecs.LogDrivers.aws_logs(stream_prefix="api", log_group=log_group),
                # Encrypt the connection to the database. RDS for Postgres
                # rejects unencrypted connections by default from version 15.
                environment={"PGSSLMODE": "require"},
                # ECS reads these fields of the secret when a task starts and
                # passes them in as environment variables. The task definition
                # only holds the secret's ARN, never the password. CDK also gives
                # the task *execution* role permission to read this secret.
                # psycopg reads the PG* variables by itself (see app/main.py).
                secrets={
                    "PGHOST": ecs.Secret.from_secrets_manager(database.secret, "host"),
                    "PGPORT": ecs.Secret.from_secrets_manager(database.secret, "port"),
                    "PGDATABASE": ecs.Secret.from_secrets_manager(database.secret, "dbname"),
                    "PGUSER": ecs.Secret.from_secrets_manager(database.secret, "username"),
                    "PGPASSWORD": ecs.Secret.from_secrets_manager(database.secret, "password"),
                },
            ),
        )

        # The database's security group lets in Postgres traffic (port 5432)
        # only from members of the service's security group: the app tasks,
        # whatever IP addresses they happen to get.
        database.connections.allow_default_port_from(
            service.service, "Postgres from the app tasks"
        )

        # The load balancer only sends traffic to tasks whose /health answers 200.
        service.target_group.configure_health_check(path="/health")
        # Shorter than the 300 s default, so deploys and experiments are quicker.
        service.target_group.set_attribute("deregistration_delay.timeout_seconds", "30")
