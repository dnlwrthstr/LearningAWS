# Stage 05: Availability

Keep answering requests while things fail and change underneath: deploys, crashed tasks, a lost Availability Zone, a database failover. This stage adds no new kind of resource. It tunes how the existing ones replace each other, adds a standby database, and gives you a probe to measure what users would have seen.

## Intuition

**Availability** is the fraction of time (or of requests) that the service works. It is usually quoted in "nines":

| Availability | Downtime per month (about 730 hours) |
|---|---|
| 99% | 7.3 hours |
| 99.9% | 43.8 minutes |
| 99.99% | 4.4 minutes |

Two rules decide how the parts of a system add up:

- **In series** (a request needs *every* part): availabilities multiply, so the whole is worse than its weakest part. Load balancer × app × database.
- **In parallel** (a request needs *any one* of several copies): the whole fails only if every copy fails at once, so for copies that fail independently, unavailability multiplies: two copies that are each down 1% of the time are both down about 0.01% of the time.

So the recipe is: put copies in parallel wherever there is a single copy, and make sure the copies don't fail together. That is what **Availability Zones** are for: separate data centres in a region, with separate power and networking, close enough for fast synchronous replication. Here is where the stack stands:

| Part | Copies | Fails together if... |
|---|---|---|
| Load balancer | Nodes in both AZs (AWS manages them) | The region fails |
| App tasks | 2, one per AZ | Both AZs fail, or a bad deploy breaks every task |
| Database | **1, in one AZ** | That instance or its AZ fails |
| NAT gateway (only with `private_tasks`) | **1, in one AZ** | That AZ fails: new tasks can no longer start |

The database is the single point of failure. But redundancy is only half the story. The other half is **how quickly a failed copy is taken out of service, and how gently a working copy is taken out on purpose**, because deploys stop every task, every time.

## Concepts

- **Failure domains**: a process crashes (a task), a machine fails (Fargate hides machines, but tasks on it die), a zone fails (every task and the database instance in it), a region fails (everything here; multi-region is out of scope). Each layer of redundancy covers some of these.
- **Rolling deployments.** `min_healthy_percent=100` and `max_healthy_percent=200` tell ECS: start the new tasks first, up to twice the desired count, and stop an old task only once a new one passes health checks. Capacity never drops. A lower minimum, such as 50%, allows ECS to stop half the tasks before replacing them. Defaults for this setting have differed between ECS, the console and CDK, so the stack spells it out.
- **Health checks decide detection time.** The load balancer marks a task unhealthy after *interval × unhealthy threshold*: with the defaults, 30 s × 5, so up to two and a half minutes of traffic to a broken task. This stage uses 10 s × 2, about 20 seconds. Faster is not free: a health check that fails briefly under load can get healthy tasks replaced at the worst moment.
- **Connection draining and graceful shutdown.** When ECS stops a task behind a load balancer (a deploy, a scale-in, your `stop-task`), it happens in order:

  ```
  1. deregister ── load balancer sends this task no NEW requests
  2. drain ─────── requests in flight may finish (deregistration delay: 30 s)
  3. SIGTERM ───── uvicorn stops accepting, finishes what it has (up to 20 s), exits
  4. SIGKILL ───── only if the container is still running 30 s after SIGTERM
  ```

  A **crash** skips all of that: the process is gone, requests in flight fail, and the load balancer keeps sending new ones until health checks or ECS notice.
- **AZ rebalancing.** After a zone has an outage, ECS's replacements all land in the surviving zone. With rebalancing on, ECS moves tasks back once both zones are healthy, so the *next* zone failure does not take out everything.
- **Static stability.** A system is statically stable if it survives a failure *without* having to start anything new. With one task per AZ, losing a zone halves capacity until ECS starts replacements. Running enough capacity that either zone alone can carry the load costs more but needs no reaction. Note what a single NAT gateway does here: if its zone fails, tasks in the other zone keep serving, but no *new* task can pull its image, so ECS cannot replace anything.
- **Multi-AZ RDS.** RDS keeps a standby instance in the other AZ and writes to it **synchronously**: a write is confirmed only once both copies have it, so a failover loses no committed data. On failure (or a forced failover), RDS points the endpoint's DNS name at the standby, usually within a minute or two. The standby serves no reads, and it doubles the database's cost. The app needs no change because it connects by name.
- **Retries and idempotency.** A client can hide a brief failure by retrying. That is safe for requests that do the same thing however often you send them (**idempotent**: `GET /notes`) and dangerous for those that do not (`POST /notes`: a retry after a lost response creates the note twice). APIs that need safe retries accept an idempotency key.

## The code

`git diff stage-04 stage-05 -- app/ infra/ tools/`:

| Change | Why |
|---|---|
| `min_healthy_percent=100`, `max_healthy_percent=200` | Deploys add new tasks before removing old ones |
| `health_check_grace_period=30 s` | A new task's startup is not counted as failing |
| Health check every 10 s, 2 failures to unhealthy, 2 successes to healthy | Faster detection, and faster entry for new tasks |
| `AvailabilityZoneRebalancing` (escape hatch) | Tasks spread back over both AZs after an outage |
| Dockerfile: `--timeout-graceful-shutdown 20` | Requests in flight at SIGTERM finish; exit comes before ECS's SIGKILL |
| `-c multi_az=true` → `multi_az` on the database | A synchronous standby in the other AZ |
| `-c chaos=true` → `POST /crash` exists | Kill a task the way a crash would, for experiment 3. Off by default: anyone who can reach it could take the app down |
| [`tools/probe.py`](../../tools/probe.py) | Steady traffic, per-second results, the longest run of failures |

## The probe

Every experiment below runs the probe in a second terminal while something fails. It needs only Python's standard library:

```bash
python3 tools/probe.py $URL/notes --rate 5 --duration 300
```

```
   41s    5 ok    0 failed  tasks: 3f2a9c,b71e04
   42s    3 ok    2 failed  tasks: b71e04  <-- FAILURES
...
--- summary
requests: 1500, succeeded: 1497 (99.80%)
  failed with HTTP 502: 2
  ...
longest run of failures: 3 requests over 0.4s
```

The `tasks` column shows which tasks answered in each second, so you can watch tasks appear and disappear. Checking it locally before using it on AWS is cheap: restarting a single container with `docker restart` while the probe runs shows a few connection errors, because there is nothing in front of the container to drain it.

## Deploy

```bash
cd infra
source .venv/bin/activate
cdk deploy $CONTEXT -c chaos=true      # $CONTEXT from stage 04 (alarm email, domain)
```

Leave `multi_az` off for now: experiment 5 compares the database without and with it.

```bash
CLUSTER=$(aws ecs list-clusters --query 'clusterArns[0]' --output text)
SERVICE=$(aws ecs list-services --cluster $CLUSTER --query 'serviceArns[0]' --output text)
```

## Experiments

For each one, predict the probe's summary before you start.

**1. A deploy nobody notices.** Start the probe for five minutes, then force a deployment that replaces every task:

```bash
aws ecs update-service --cluster $CLUSTER --service $SERVICE --force-new-deployment > /dev/null
```

Watch the `tasks` column: when do the new tasks start answering, and when do the old ones stop?

**2. The same deploy, done carelessly.** Change the deployment settings directly, bypassing CDK, so that ECS may stop every task first:

```bash
aws ecs update-service --cluster $CLUSTER --service $SERVICE \
  --deployment-configuration "minimumHealthyPercent=0,maximumPercent=100" > /dev/null
aws ecs update-service --cluster $CLUSTER --service $SERVICE --force-new-deployment > /dev/null
```

Afterwards, run CloudFormation's drift detection: it notices that the live service no longer matches the template.

```bash
aws cloudformation detect-stack-drift --stack-name LearningAws
# detection takes a minute or so; then:
aws cloudformation describe-stack-resource-drifts --stack-name LearningAws \
  --stack-resource-drift-status-filters MODIFIED \
  --query 'StackResourceDrifts[].{resource: LogicalResourceId, diff: PropertyDifferences}'
```

Put the settings back with `minimumHealthyPercent=100,maximumPercent=200`. Changing infrastructure by hand is how drift happens. Stage 07 makes CDK the only way changes get in.

**3. A graceful stop versus a crash.** With the probe running, stop one task the polite way:

```bash
TASK=$(aws ecs list-tasks --cluster $CLUSTER --service-name $SERVICE --query 'taskArns[0]' --output text)
aws ecs stop-task --cluster $CLUSTER --task $TASK > /dev/null
```

Once the service is back to two tasks, crash one instead:

```bash
curl -s -X POST $URL/crash
```

Compare the two summaries. Where did the crash's failures come from, and how long did they last? What sets that duration?

**4. Lose a zone (almost).** Stop every task in one Availability Zone at once:

```bash
for task in $(aws ecs list-tasks --cluster $CLUSTER --service-name $SERVICE --query 'taskArns' --output text); do
  zone=$(aws ecs describe-tasks --cluster $CLUSTER --tasks $task --query 'tasks[0].availabilityZone' --output text)
  echo "$task $zone"
done
# pick one zone, then stop each task in it:
aws ecs stop-task --cluster $CLUSTER --task <task in that zone> > /dev/null
```

Where do the replacements start, and where are the tasks a few minutes later? A real zone failure is not graceful: it is experiment 3's crash, for every task in the zone at once, plus the database if it lived there. (AWS Fault Injection Service can simulate a zone losing power, if you want to go further.)

**5. Database failover.** Run two probes side by side: one on `/notes`, which needs the database, and one on `/`, which does not. Then reboot the database:

```bash
DB=$(aws rds describe-db-instances --query 'DBInstances[?DBName==`notes`].DBInstanceIdentifier' --output text)
aws rds reboot-db-instance --db-instance-identifier $DB > /dev/null
```

How long is `/notes` down? Does `/` notice? Does `UnhealthyTasksAlarm` from stage 04 fire, and why not?

Now deploy with `-c multi_az=true` (converting the database takes a while; it stays available meanwhile), note its zone, and force a failover with the probes running:

```bash
aws rds describe-db-instances --db-instance-identifier $DB --query 'DBInstances[0].[AvailabilityZone, SecondaryAvailabilityZone]'
aws rds reboot-db-instance --db-instance-identifier $DB --force-failover > /dev/null
```

Compare the two outages. Check the zones again afterwards: which one is the primary now?

## Clean up

Multi-AZ doubles the database's hourly cost. Turn it and the chaos endpoint off with a plain deploy, or remove everything:

```bash
cdk deploy $CONTEXT        # back to defaults
cdk destroy $CONTEXT       # or: remove the stack
```

## Check yourself

1. A load balancer at 99.99%, two independent tasks at 99% each, and one database at 99.9%. What is the availability of `/notes`, and about how many minutes per month is it down? Which part dominates?
2. Why does `min_healthy_percent=100` cost nothing extra on Fargate, but might fail on a cluster of your own EC2 machines?
3. In experiment 3, why did stopping a task lose no requests while crashing one did?
4. The probe sees a `POST /notes` fail with a timeout. Is it safe to retry it? What would make it safe?
5. Why not make the health check even stricter, say every 5 seconds with one failure?
6. With `private_tasks` on, the zone holding the NAT gateway fails. What keeps working, and what breaks?

<details>
<summary>Answers</summary>

1. The tasks in parallel: 1 − 0.01 × 0.01 = 99.99%. In series with the load balancer and the database: 0.9999 × 0.9999 × 0.999 ≈ 99.88%, about 50 minutes per month. The database dominates: it is the only part without a copy.
2. Fargate finds room for the extra tasks; you pay for them only for the minutes of the deploy. On your own EC2 machines, the cluster needs free capacity for up to twice the tasks, or the new tasks cannot be placed and the deploy waits.
3. A stop goes through deregistration and draining first: the load balancer stops sending it new requests, the requests in flight finish, and only then does the process exit. A crash cuts off requests in flight and leaves the task registered until health checks fail (about 20 seconds here) or ECS sees the task stop and deregisters it. Requests sent to it in between fail with 502.
4. Not blindly: the timeout says nothing about whether the note was created, so a retry may create it twice. An idempotency key (a client-generated id the server remembers) lets the server recognize the retry and return the first result.
5. A stricter check marks tasks unhealthy on brief, harmless slowness, such as a pause under heavy load. ECS then replaces healthy tasks, the remaining tasks get even more load, and they fail their checks too: a cascading failure. Detection speed trades against false alarms.
6. The tasks already running keep serving through the load balancer, because incoming traffic does not use the NAT gateway. What breaks is everything outbound: pulling images, reading secrets, writing logs, so no new task can start, including the replacements for tasks lost in the failed zone. One NAT gateway per AZ avoids this, at the cost of paying for two.

</details>

**Next:** stage 06 is about scalability: autoscaling the number of tasks on CPU and request load, a load test that pushes the service past what two tasks can handle, and watching it grow and shrink.
