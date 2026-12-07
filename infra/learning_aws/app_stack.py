"""The one stack that grows stage by stage.

Stage 01: the notes container on Fargate behind a public load balancer.
Each later stage edits this file; `git diff stage-01 stage-02 -- infra/` shows
exactly what a stage added.
"""

from pathlib import Path

from aws_cdk import RemovalPolicy, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_ecs_patterns as ecs_patterns
from aws_cdk import aws_logs as logs
from constructs import Construct

APP_DIR = Path(__file__).resolve().parents[2] / "app"


class AppStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # --- Network -----------------------------------------------------------
        # A VPC across two Availability Zones with public subnets only.
        # CDK's default VPC adds private subnets with NAT gateways, which bill by
        # the hour even when idle. For a learning stack we skip them and put the
        # tasks in public subnets; security groups still only let the load
        # balancer reach them. Stage 03 revisits this trade-off.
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
                )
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

        # --- Service -----------------------------------------------------------
        # One high-level construct creates: the ECR image (built from ../app and
        # pushed at deploy time), a task definition, an ECS service, a load
        # balancer with a listener and target group, the security groups between
        # them, IAM roles, and a CloudWatch log group. Run `cdk synth` to see them.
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
            assign_public_ip=True,  # needed to pull the image without a NAT gateway
            # If new tasks keep failing, roll back instead of retrying for hours.
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            task_image_options=ecs_patterns.ApplicationLoadBalancedTaskImageOptions(
                image=ecs.ContainerImage.from_asset(
                    str(APP_DIR),
                    platform=ecr_assets.Platform.LINUX_ARM64,
                ),
                container_port=8000,
                log_driver=ecs.LogDrivers.aws_logs(stream_prefix="api", log_group=log_group),
            ),
        )

        # The load balancer only sends traffic to tasks whose /health answers 200.
        service.target_group.configure_health_check(path="/health")
        # Shorter than the 300 s default, so deploys and experiments are quicker.
        service.target_group.set_attribute("deregistration_delay.timeout_seconds", "30")
