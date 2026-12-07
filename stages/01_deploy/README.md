# Stage 01: Deploy

Get the notes container running on AWS behind a public URL, with two copies so that one can fail.

## Intuition

On your laptop, `docker run -p 8000:8000 notes` does four things at once: it finds the image, decides how much CPU and memory to give it, starts it, and connects a port to it. In AWS each of those jobs is a separate, named piece, because each one has to work when your laptop is off, the machine underneath dies, or traffic doubles:

```
docker build ──push──▶ ECR ──pull──▶ ECS service (on Fargate) ◀── load balancer ◀── internet
                       image         keeps N tasks running          one public URL
```

## Concepts

- **ECR** (Elastic Container Registry): a private Docker registry. CDK builds the image from `app/` and pushes it during `cdk deploy`.
- **Task definition**: the written-down `docker run`: image, CPU and memory, port, environment variables, log settings, CPU architecture.
- **Task**: one running copy of a task definition.
- **Service**: "keep `desired_count` tasks running and registered with the load balancer". If a task exits or fails its health check, the service starts a replacement.
- **Fargate**: runs tasks without you managing any servers. You choose CPU and memory per task and pay for those while the task runs.
- **Application Load Balancer (ALB)**: the public front door. A **listener** (port 80) forwards to a **target group**, the set of healthy tasks. The ALB polls `/health` on each task and sends traffic only to those that answer 200.
- **VPC** and **subnets**: your private network in a region, split into subnets per Availability Zone. This stage uses public subnets only (see the cost note below).
- **Security groups**: firewalls on each resource. CDK sets them up so the ALB accepts port 80 from anywhere, and the tasks accept traffic only *from the ALB's security group*.

## The code

All of it is in [`infra/learning_aws/app_stack.py`](../../infra/learning_aws/app_stack.py). The core is one construct, `ApplicationLoadBalancedFargateService`, which creates the service, the load balancer and everything between them. The choices worth noticing:

| Setting | Why |
|---|---|
| `nat_gateways=0`, public subnets only | NAT gateways bill by the hour even when idle; a learning stack does not need them yet |
| `assign_public_ip=True` | Without a NAT gateway, a task needs a public IP to pull its image from ECR |
| `CpuArchitecture.ARM64` and `Platform.LINUX_ARM64` | An Apple Silicon Mac builds ARM images; ARM (Graviton) Fargate is also cheaper. A mismatch fails with `exec format error` |
| `desired_count=2` | Two copies, so the experiments below have something to show |
| `circuit_breaker(rollback=True)` | A broken image rolls back instead of retrying for a long time |
| `configure_health_check(path="/health")` | The ALB checks the app's own health endpoint |
| Explicit `LogGroup`, one-week retention, `RemovalPolicy.DESTROY` | Log groups otherwise keep logs (and bill storage) forever, and the one the log driver creates on its own survives `cdk destroy` |

## Deploy

```bash
cd infra
source .venv/bin/activate
cdk synth > /tmp/template.yaml   # read it before deploying
cdk deploy
```

Docker Desktop must be running, because CDK builds the image locally. The first deploy takes several minutes. When it finishes, it prints an output like `LearningAws.ApiLoadBalancerDNS... = LearningAws-....elb.amazonaws.com`. Save it:

```bash
URL=http://<the printed DNS name>
curl $URL/
```

## Experiments

**1. What did those few lines create?** Count the resources in the synthesized template:

```bash
grep -c '^    Type: AWS::' /tmp/template.yaml
grep '^    Type: AWS::' /tmp/template.yaml | sort | uniq -c
```

Pick three resource types you did not expect and find out what each one does.

**2. Two copies, one URL.** Call the app several times and watch `served_by`:

```bash
for i in $(seq 10); do curl -s $URL/ ; echo; done
```

**3. Memory is not a database.** Add a note, then list notes several times:

```bash
curl -s -X POST $URL/notes -H 'content-type: application/json' -d '{"text": "hello"}'
for i in $(seq 6); do curl -s $URL/notes ; echo; done
```

Before running it, predict what you will see. Explain the result using `served_by`.

**4. Self-healing.** In the ECS console, open the cluster, then the service's *Tasks* tab, and stop one task. Keep running the loop from experiment 2 and watch the *Events* tab. How long until a replacement is serving traffic? What happened to the note from experiment 3?

**5. Logs.** Open CloudWatch Logs, find the log group of the service, and find the request lines from your `curl` loop.

## Clean up

```bash
cdk destroy
```

Check in the CloudFormation console that the `LearningAws` stack is gone. (The `CDKToolkit` stack from stage 00 stays; it costs almost nothing.)

## Check yourself

1. The ALB sends a request to a task whose security group allows traffic only from the ALB's security group. Why is that safer than allowing the ALB's IP addresses?
2. What happens if `/health` starts returning 500 on both tasks?
3. Why did experiment 3 behave the way it did, and which stage fixes it?

<details>
<summary>Answers</summary>

1. ALB IP addresses change as it scales, and an IP rule would also admit anything else that ends up at those addresses. A security group reference means "only network interfaces that belong to that group", whatever their IPs are.
2. The target group marks both tasks unhealthy. With no healthy target left, the ALB "fails open" and sends traffic to all of them anyway, while ECS keeps stopping the unhealthy tasks and starting replacements, which fail too: a restart loop. A health check that depends on something shared, like the database, can do this to every task at once, which is why `/health` here does not touch storage.
3. Each task keeps notes in its own memory, and the ALB alternates between tasks, so the note appears in some responses and not in others. Stopping a task loses its notes entirely. Stage 02 moves notes into Postgres, which all tasks share.

</details>

**Next:** stage 02 adds an RDS Postgres database, so that notes are shared between tasks and survive restarts, and introduces Secrets Manager and security group rules between the app and the database.
