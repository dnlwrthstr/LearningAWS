"""The one stack that grows stage by stage.

Stage 01: the notes container on Fargate behind a public load balancer.
Stage 02: an RDS Postgres database in isolated subnets, its password in
          Secrets Manager, and a security group rule letting only the app in.
Stage 03: verify the database's certificate, a read-only container, invalid
          headers dropped at the load balancer, and three opt-in switches
          (CDK context, `cdk deploy -c name=value`):
            domain_name, hosted_zone_id, hosted_zone_name
                                  HTTPS on your own domain
            exec=true             ECS Exec (a shell in a running task)
            private_tasks=true    tasks in private subnets behind a NAT gateway
Stage 04: a CloudWatch dashboard, alarms that notify an SNS topic (and your
          email with `-c alarm_email=you@example.com`), a metric counted from
          the app's JSON logs, and saved Logs Insights queries.
Stage 05: deployments that never drop below full capacity, faster health
          checks, tasks rebalanced across Availability Zones, and an opt-in
          standby database in a second zone (`-c multi_az=true`), and an
          opt-in /crash endpoint for experiments (`-c chaos=true`).
Stage 06: autoscaling between 2 and 6 tasks on CPU and on requests per task,
          and a database connection pool per task (`-c pool_size=N`, 0 for
          a fresh connection per request).
Stage 07: deployments roll back automatically when the app's error alarms
          fire. (The pipeline's AWS side is in delivery_stack.py.)
Stage 08: seven days of point-in-time recovery (`-c backup_days=N`), and
          `-c protect_data=true` for what a real database needs: deletion
          protection, a final snapshot, backups kept after deletion.
Stage 09: a `component` tag on every part (network, app, database,
          observability), tags carried onto the running tasks, and an opt-in
          monthly budget for the project (`-c budget=N`, in USD, emailed to
          the alarm address).

Each stage edits this file; `git diff stage-08 stage-09 -- infra/` shows
exactly what a stage added.
"""

from pathlib import Path

from aws_cdk import Aws, CfnOutput, Duration, RemovalPolicy, Stack, Tags
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cloudwatch_actions
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_ecs_patterns as ecs_patterns
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_logs as logs
from aws_cdk import aws_rds as rds
from aws_cdk import aws_route53 as route53
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as sns_subscriptions
from constructs import Construct

APP_DIR = Path(__file__).resolve().parents[2] / "app"

# Where the Dockerfile puts the CA bundle that signs RDS certificates.
RDS_CA_BUNDLE = "/etc/ssl/rds/global-bundle.pem"


class AppStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # --- Switches (stage 03) -------------------------------------------------
        # Off by default: each one costs money, needs something you may not
        # have (a domain), or widens access. Turn one on with
        # `cdk deploy -c exec=true`; leave it out of the next deploy to turn it off.
        exec_enabled = self._flag("exec")
        private_tasks = self._flag("private_tasks")
        multi_az = self._flag("multi_az")  # stage 05
        chaos = self._flag("chaos")  # stage 05: the app's /crash endpoint
        # Stage 06: database connections each task keeps open (0 = no pool).
        pool_size_value = self.node.try_get_context("pool_size")
        pool_size = 5 if pool_size_value is None else int(pool_size_value)
        # Stage 08: how far back point-in-time recovery reaches (1-35 days),
        # and whether the database is protected against deletion.
        backup_days_value = self.node.try_get_context("backup_days")
        backup_days = 7 if backup_days_value is None else int(backup_days_value)
        protect_data = self._flag("protect_data")
        domain_name = self.node.try_get_context("domain_name")
        domain_zone = self._hosted_zone() if domain_name else None

        # --- Network -----------------------------------------------------------
        # A VPC across two Availability Zones with up to three kinds of subnet:
        # - public: a route to the internet gateway. The load balancer lives
        #   here, and the app tasks unless private_tasks is on.
        # - isolated: no route to or from the internet at all. The database
        #   lives here (stage 02).
        # - private (only with private_tasks): outbound-only internet through a
        #   NAT gateway, so tasks can pull images and read secrets without
        #   having public IPs. One NAT gateway, not one per AZ: cheaper, but
        #   that AZ becomes a single point of failure (stage 05).
        # New subnet types are appended at the end, so switching private_tasks
        # on or off leaves the existing subnets' address ranges unchanged.
        subnet_configuration = [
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
        ]
        if private_tasks:
            subnet_configuration.append(
                ec2.SubnetConfiguration(
                    name="private",
                    subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
                    cidr_mask=24,
                )
            )
        vpc = ec2.Vpc(
            self,
            "Vpc",
            max_azs=2,
            nat_gateways=1 if private_tasks else 0,
            subnet_configuration=subnet_configuration,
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
            # Multi-AZ (stage 05, opt-in because it doubles the database's
            # cost): RDS keeps a synchronous standby copy in the other AZ.
            # If the primary or its zone fails, RDS points the endpoint's DNS
            # name at the standby, usually within a minute or two. The app
            # needs no change, because it connects by name, not by IP.
            multi_az=multi_az,
            # Automated backups (stage 08): a daily snapshot plus the database's
            # transaction log, copied every few minutes. Together they allow a
            # restore to any second within the retention period, up to the
            # "latest restorable time", usually about five minutes ago.
            # Backup storage up to the size of the database is included in
            # its price; beyond that, and for longer retention, it is billed.
            backup_retention=Duration.days(backup_days),
            # Snapshots carry the stack's tags, so they show up in cost reports
            # (stage 09) and can be found by project.
            copy_tags_to_snapshot=True,
            # What happens when the database leaves the stack (`cdk destroy`, or
            # removing it from the code):
            # - default (learning): delete it, with its automated backups, so
            #   nothing keeps billing after an experiment;
            # - protect_data: refuse to delete it at all (deletion protection),
            #   and if that is switched off first, keep a final snapshot and
            #   the automated backups. This is what a real database needs.
            removal_policy=RemovalPolicy.SNAPSHOT if protect_data else RemovalPolicy.DESTROY,
            delete_automated_backups=not protect_data,
            deletion_protection=protect_data,
        )

        # --- Service -----------------------------------------------------------
        # One high-level construct creates: the ECR image (built from ../app and
        # pushed at deploy time), a task definition, an ECS service, a load
        # balancer with its listeners and target group, the security groups
        # between them, IAM roles, and the wiring to the log group. With a
        # domain it also creates the TLS certificate and the DNS record.
        # Run `cdk synth` to see them.
        https_options = {}
        if domain_name:
            https_options = dict(
                protocol=elbv2.ApplicationProtocol.HTTPS,
                domain_name=domain_name,
                domain_zone=domain_zone,
                # ACM issues the certificate after checking you control the
                # domain: CDK adds the DNS record ACM asks for to your zone.
                # Port 80 stays open only to answer "301, use https://".
                redirect_http=True,
                # TLS 1.2 and 1.3 only, with AWS's recommended ciphers.
                ssl_policy=elbv2.SslPolicy.RECOMMENDED_TLS,
            )

        task_subnet_type = (
            ec2.SubnetType.PRIVATE_WITH_EGRESS if private_tasks else ec2.SubnetType.PUBLIC
        )

        service = ecs_patterns.ApplicationLoadBalancedFargateService(
            self,
            "Api",
            cluster=cluster,
            # No desired_count (stage 06): autoscaling owns the number of tasks.
            # A fixed count in the template would reset a scaled-out service
            # to that number on every deploy. Left out, the template has no
            # DesiredCount: ECS starts the new service with one task, and
            # autoscaling raises it to its minimum of 2 within a few minutes.
            cpu=256,  # 0.25 vCPU, the smallest Fargate size
            memory_limit_mib=512,
            # Graviton (ARM64): cheaper per hour, and it matches the image an
            # Apple Silicon Mac builds. An ARM image on an x86 task fails to
            # start with "exec format error".
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.ARM64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ),
            task_subnets=ec2.SubnetSelection(subnet_type=task_subnet_type),
            # In public subnets, a task needs a public IP to pull its image and
            # read its secret; in private subnets it goes out through the NAT.
            assign_public_ip=not private_tasks,
            # If new tasks keep failing, roll back instead of retrying for hours.
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            # Rolling deployments (stage 05): start new tasks first (up to
            # 200% of desired_count), and stop an old task only once a new
            # one is healthy, so the service never runs below full capacity.
            # With a lower minimum (say 50%), ECS may stop half the tasks first;
            # defaults have differed between tools, so this spells it out.
            min_healthy_percent=100,
            max_healthy_percent=200,
            # Time a new task gets to start before failed health checks count.
            health_check_grace_period=Duration.seconds(30),
            # Stage 09: Fargate bills per *task*, so the tags have to reach the
            # tasks to show up in cost reports. ECS copies the service's tags
            # onto every task it starts, and adds its own (cluster, service).
            propagate_tags=ecs.PropagatedTagSource.SERVICE,
            enable_ecs_managed_tags=True,
            # ECS Exec opens a shell in a running task. Anyone allowed to call
            # ecs:ExecuteCommand can then read the task's environment, including
            # the database password, so it is off unless asked for (stage 03).
            enable_execute_command=exec_enabled,
            task_image_options=ecs_patterns.ApplicationLoadBalancedTaskImageOptions(
                image=ecs.ContainerImage.from_asset(
                    str(APP_DIR),
                    platform=ecr_assets.Platform.LINUX_ARM64,
                ),
                container_port=8000,
                log_driver=ecs.LogDrivers.aws_logs(stream_prefix="api", log_group=log_group),
                environment={
                    # verify-full: encrypt the connection (stage 02's `require`)
                    # *and* check that the server's certificate is signed by the
                    # RDS certificate authority and names the host we asked for.
                    # `require` alone would encrypt a connection to an impostor.
                    "PGSSLMODE": "verify-full",
                    "PGSSLROOTCERT": RDS_CA_BUNDLE,
                    # Stage 05: POST /crash kills a task, for experiments only.
                    "CHAOS_ENDPOINTS": "true" if chaos else "false",
                    # Stage 06: at most this many database connections per task.
                    "DB_POOL_SIZE": str(pool_size),
                },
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
            **https_options,
        )

        # A read-only root filesystem: an attacker who gets code execution in
        # the app cannot drop files into the image or modify it. The app writes
        # nothing to disk. ECS Exec needs a writable filesystem for its agent,
        # so the two are mutually exclusive: hardening versus debug access.
        # The pattern does not expose this setting, so we use an "escape hatch"
        # and set the CloudFormation property directly.
        task_definition = service.task_definition.node.default_child
        task_definition.add_property_override(
            "ContainerDefinitions.0.ReadonlyRootFilesystem", not exec_enabled
        )

        # The database's security group lets in Postgres traffic (port 5432)
        # only from members of the service's security group: the app tasks,
        # whatever IP addresses they happen to get.
        database.connections.allow_default_port_from(
            service.service, "Postgres from the app tasks"
        )

        # The load balancer rejects requests whose header names are not valid
        # HTTP, a building block of request smuggling attacks.
        service.load_balancer.set_attribute(
            "routing.http.drop_invalid_header_fields.enabled", "true"
        )

        # The load balancer only sends traffic to tasks whose /health answers 200.
        # Stage 05 tightens the defaults (every 30 s, 5 failures to be marked
        # unhealthy, so up to 2.5 minutes of traffic to a dead task) to every
        # 10 s and 2 failures: a broken task stops getting traffic in about 20 s.
        service.target_group.configure_health_check(
            path="/health",
            interval=Duration.seconds(10),
            timeout=Duration.seconds(5),
            healthy_threshold_count=2,
            unhealthy_threshold_count=2,
        )
        # When a task is stopped (deploy, scale-in, replacement), the load
        # balancer first stops sending it *new* requests and lets requests in
        # flight finish for up to this long ("draining"). Only then does ECS
        # send the container SIGTERM; uvicorn finishes what it is doing and
        # exits (see --timeout-graceful-shutdown in the Dockerfile).
        # Shorter than the 300 s default, so deploys and experiments are quicker.
        service.target_group.set_attribute("deregistration_delay.timeout_seconds", "30")

        # Keep tasks spread over both AZs: after a zone has an outage, ECS
        # moves tasks back once it recovers, instead of leaving them all in the
        # zone that survived. The pattern does not expose the setting, so
        # another escape hatch (stage 03) sets it on the CloudFormation resource.
        service.service.node.default_child.add_property_override(
            "AvailabilityZoneRebalancing", "ENABLED"
        )

        # --- Autoscaling (stage 06) ----------------------------------------------
        # Application Auto Scaling adjusts the service's desired count between
        # these bounds. The maximum is a cost ceiling as much as a capacity one,
        # and it bounds database connections: 6 tasks × pool_size.
        scaling = service.service.auto_scale_task_count(min_capacity=2, max_capacity=6)
        # Target tracking: "keep this metric near the target". AWS creates two
        # CloudWatch alarms per policy (too high: add tasks; too low: remove
        # tasks) and sizes each step from how far the metric is off.
        # Two policies: a service scales out when *either* wants more tasks and
        # scales in only when *both* agree it can do with fewer.
        scaling.scale_on_cpu_utilization(
            "CpuScaling",
            target_utilization_percent=50,
            scale_out_cooldown=Duration.minutes(1),
            # Remove capacity cautiously: scaling in too early under bursty
            # traffic means scaling out again minutes later.
            scale_in_cooldown=Duration.minutes(5),
        )
        # CPU misses load that waits instead of computing (slow downstream
        # calls, /slow): the tasks are busy but the CPU is idle. Requests per
        # task catch that.
        scaling.scale_on_request_count(
            "RequestScaling",
            requests_per_target=600,  # per task per minute, i.e. 10 per second
            target_group=service.target_group,
            scale_out_cooldown=Duration.minutes(1),
            scale_in_cooldown=Duration.minutes(5),
        )

        observability = self._observability(service, database, log_group)
        self._cost(
            components={
                "network": [vpc],
                "app": [cluster, service],
                "database": [database],
                "observability": [log_group, *observability],
            }
        )

    def _cost(self, components):
        """Stage 09: make the bill readable, and get warned before it surprises you.

        - Every resource gets a `component` tag (app.py already tags them all
          with `project`). After you activate both as cost allocation tags in
          the Billing console, Cost Explorer can split the bill by them.
        - With `-c budget=N` and `-c alarm_email=...`, a monthly budget on the
          project's tagged costs emails you at 80% of actual and 100% of
          forecast spend. It sees nothing until the `project` tag is activated;
          the account-wide budget from stage 00 stays the safety net.
        """
        for component, constructs in components.items():
            for construct in constructs:
                Tags.of(construct).add("component", component)

        budget = self.node.try_get_context("budget")
        alarm_email = self.node.try_get_context("alarm_email")
        if budget is None:
            return
        if not alarm_email:
            raise ValueError("budget needs alarm_email too: -c budget=20 -c alarm_email=you@example.com")

        def notify(notification_type, percent):
            return budgets.CfnBudget.NotificationWithSubscribersProperty(
                notification=budgets.CfnBudget.NotificationProperty(
                    notification_type=notification_type,
                    comparison_operator="GREATER_THAN",
                    threshold=percent,
                    threshold_type="PERCENTAGE",
                ),
                subscribers=[
                    budgets.CfnBudget.SubscriberProperty(subscription_type="EMAIL", address=alarm_email)
                ],
            )

        budgets.CfnBudget(
            self,
            "MonthlyBudget",
            budget=budgets.CfnBudget.BudgetDataProperty(
                budget_name=f"{Stack.of(self).stack_name}-monthly",
                budget_type="COST",
                time_unit="MONTHLY",
                budget_limit=budgets.CfnBudget.SpendProperty(amount=float(budget), unit="USD"),
                # Only costs tagged project=LearningAWS ("user:" marks a tag you defined).
                cost_filters={"TagKeyValue": ["user:project$LearningAWS"]},
            ),
            notifications_with_subscribers=[
                notify("ACTUAL", 80),
                notify("FORECASTED", 100),
            ],
        )

    def _observability(self, service, database, log_group):
        """Stage 04: see what the running system does, and hear when it breaks.

        Three sources of signal:
        - metrics AWS publishes anyway: the load balancer (requests, status
          codes, latency, healthy targets), ECS (CPU, memory), RDS;
        - a metric we derive from the app's JSON logs (a metric filter);
        - the logs themselves, queried with Logs Insights.
        """
        load_balancer = service.load_balancer
        target_group = service.target_group
        one_minute = Duration.minutes(1)

        # --- Metrics -----------------------------------------------------------
        requests = load_balancer.metrics.request_count(period=one_minute)
        target_5xx = load_balancer.metrics.http_code_target(
            elbv2.HttpCodeTarget.TARGET_5XX_COUNT, period=one_minute
        )
        # 5xx produced by the load balancer itself, e.g. 502/503 when no
        # healthy target can take the request: the app never saw these.
        elb_5xx = load_balancer.metrics.http_code_elb(
            elbv2.HttpCodeElb.ELB_5XX_COUNT, period=one_minute
        )

        def latency(statistic):
            return target_group.metrics.target_response_time(
                statistic=statistic, period=one_minute, label=statistic
            )

        healthy = target_group.metrics.healthy_host_count(statistic="Minimum", period=one_minute)
        unhealthy = target_group.metrics.unhealthy_host_count(
            statistic="Maximum", period=one_minute
        )

        # A metric counted from the logs: every log line whose level is ERROR.
        # This sees failures the load balancer cannot, such as a task that
        # crashes at startup before it ever serves a request.
        error_lines = logs.MetricFilter(
            self,
            "ErrorLogLines",
            log_group=log_group,
            metric_namespace="LearningAWS",
            metric_name="ErrorLogLines",
            filter_pattern=logs.FilterPattern.string_value("$.level", "=", "ERROR"),
            metric_value="1",
        ).metric(statistic="Sum", period=one_minute)

        # --- Alarms ------------------------------------------------------------
        # Every alarm should mean "a person should look at this now". Each one
        # notifies an SNS topic, both when it fires and when it recovers.
        topic = sns.Topic(self, "Alarms", display_name="LearningAWS alarms")
        alarm_email = self.node.try_get_context("alarm_email")
        if alarm_email:
            # AWS emails a confirmation link first; nothing arrives until you click it.
            topic.add_subscription(sns_subscriptions.EmailSubscription(alarm_email))

        # Missing data means no requests in that minute, which is not a failure.
        quiet_is_fine = cloudwatch.TreatMissingData.NOT_BREACHING
        alarms = [
            target_5xx.create_alarm(
                self,
                "AppServerErrorsAlarm",
                alarm_description="The app answered with 5xx at least 5 times a minute, 2 minutes in a row.",
                threshold=5,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                evaluation_periods=2,
                treat_missing_data=quiet_is_fine,
            ),
            elb_5xx.create_alarm(
                self,
                "LoadBalancerErrorsAlarm",
                alarm_description="The load balancer itself answered 5xx (often: no healthy target).",
                threshold=5,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                evaluation_periods=2,
                treat_missing_data=quiet_is_fine,
            ),
            latency("p99").create_alarm(
                self,
                "SlowResponsesAlarm",
                alarm_description="The slowest 1% of responses took over 2 seconds, 3 minutes in a row.",
                threshold=2,  # seconds
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                evaluation_periods=3,
                treat_missing_data=quiet_is_fine,
            ),
            unhealthy.create_alarm(
                self,
                "UnhealthyTasksAlarm",
                alarm_description="At least one task failed its health checks for 2 minutes.",
                threshold=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                evaluation_periods=2,
                treat_missing_data=quiet_is_fine,
            ),
            error_lines.create_alarm(
                self,
                "ErrorLogLinesAlarm",
                alarm_description="The app logged at least 10 ERROR lines a minute, 2 minutes in a row.",
                threshold=10,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                evaluation_periods=2,
                treat_missing_data=quiet_is_fine,
            ),
            database.metric_free_storage_space(period=Duration.minutes(5)).create_alarm(
                self,
                "DatabaseStorageAlarm",
                alarm_description="Less than 2 GiB of database storage left.",
                threshold=2 * 1024**3,  # bytes
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                evaluation_periods=1,
            ),
        ]
        for alarm in alarms:
            alarm.add_alarm_action(cloudwatch_actions.SnsAction(topic))
            alarm.add_ok_action(cloudwatch_actions.SnsAction(topic))

        # Stage 07: ECS watches these alarms during every deployment. If one
        # goes into ALARM before the deployment has settled, ECS rolls back to
        # the previous task definition, even though the new tasks passed their
        # health checks. Health checks catch "does not start"; these catch
        # "starts, but fails real requests".
        app_errors_alarm, error_lines_alarm = alarms[0], alarms[4]
        service.service.enable_deployment_alarms(
            [app_errors_alarm.alarm_name, error_lines_alarm.alarm_name],
            behavior=ecs.AlarmBehavior.ROLLBACK_ON_ALARM,
        )

        # --- Dashboard ---------------------------------------------------------
        # One page, laid out along the request path: traffic and errors at the
        # front door, then latency, then the tasks, then the database.
        dashboard = cloudwatch.Dashboard(
            self,
            "Dashboard",
            dashboard_name=f"{Stack.of(self).stack_name}-overview",
            default_interval=Duration.hours(3),
        )
        dashboard.add_widgets(
            cloudwatch.AlarmStatusWidget(title="Alarms", alarms=alarms, width=24, height=3)
        )
        dashboard.add_widgets(
            cloudwatch.GraphWidget(
                title="Requests and errors per minute",
                left=[requests],
                right=[target_5xx, elb_5xx, error_lines],
                width=12,
            ),
            cloudwatch.GraphWidget(
                title="Response time (seconds)",
                left=[latency("p50"), latency("p90"), latency("p99")],
                width=12,
            ),
        )
        dashboard.add_widgets(
            cloudwatch.GraphWidget(
                title="Tasks: healthy and unhealthy; requests per task (right)",
                left=[healthy, unhealthy],
                # Stage 06: what the request-count scaling policy tracks.
                right=[target_group.metrics.request_count_per_target(period=one_minute)],
                width=8,
            ),
            cloudwatch.GraphWidget(
                title="Tasks: CPU and memory (% of reserved)",
                left=[
                    service.service.metric_cpu_utilization(period=one_minute),
                    service.service.metric_memory_utilization(period=one_minute),
                ],
                width=8,
            ),
            cloudwatch.GraphWidget(
                title="Database: CPU (%) and connections",
                left=[database.metric_cpu_utilization(period=one_minute)],
                right=[database.metric_database_connections(period=one_minute)],
                width=8,
            ),
        )

        # --- Saved Logs Insights queries -----------------------------------------
        # They appear under "Saved queries" in the Logs Insights console.
        queries = {
            "recent-errors": logs.QueryString(
                fields=["@timestamp", "path", "status", "trace_id", "exception"],
                filter_statements=['level = "ERROR"'],
                sort="@timestamp desc",
                limit=50,
            ),
            "latency-by-path": logs.QueryString(
                filter_statements=['message = "request"'],
                stats_statements=[
                    "count(*) as requests, avg(duration_ms) as avg_ms, "
                    "pct(duration_ms, 99) as p99_ms by path"
                ],
                sort="requests desc",
            ),
            "requests-per-task": logs.QueryString(
                filter_statements=['message = "request"'],
                stats_statements=["count(*) as requests by served_by"],
            ),
        }
        for name, query in queries.items():
            logs.QueryDefinition(
                self,
                f"Query-{name}",
                query_definition_name=f"LearningAWS/{name}",
                query_string=query,
                log_groups=[log_group],
            )

        CfnOutput(
            self,
            "DashboardUrl",
            value=(
                f"https://{Aws.REGION}.console.aws.amazon.com/cloudwatch/home"
                f"?region={Aws.REGION}#dashboards:name={dashboard.dashboard_name}"
            ),
        )
        CfnOutput(self, "LogGroupName", value=log_group.log_group_name)
        CfnOutput(self, "AlarmTopicArn", value=topic.topic_arn)

        # For the component tags of stage 09 (dashboards cannot be tagged).
        return [topic, *alarms]

    def _flag(self, name):
        """A boolean context value: `-c name=true` turns it on."""
        return str(self.node.try_get_context(name)).lower() == "true"

    def _hosted_zone(self):
        """The Route 53 zone of your domain, from its ID and name.

        Given as two context values instead of looked up, so the stack stays
        independent of any particular account and region (a lookup would need
        both fixed in app.py).
        """
        zone_id = self.node.try_get_context("hosted_zone_id")
        zone_name = self.node.try_get_context("hosted_zone_name")
        if not zone_id or not zone_name:
            raise ValueError(
                "domain_name needs hosted_zone_id and hosted_zone_name too, e.g. "
                "-c domain_name=notes.example.com -c hosted_zone_id=Z0123456789 "
                "-c hosted_zone_name=example.com"
            )
        return route53.HostedZone.from_hosted_zone_attributes(
            self, "Zone", hosted_zone_id=zone_id, zone_name=zone_name
        )
