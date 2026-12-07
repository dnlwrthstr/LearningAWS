# Learning AWS

A hands-on path through the AWS infrastructure needed to deploy a containerized web backend with a Postgres database. One small toy app (a notes API) is deployed with **AWS CDK in Python** and then improved stage by stage. Each stage adds one non-functional property, explains it in layers (intuition, concepts, the code that adds it), and ends with an **experiment that proves the property holds**, usually by breaking something on purpose.

It is a sibling of `../LearningLinearAlgebra`, `../LearningCalculus`, `../LearningProbability` and `../LearningNeuralNetworks`, but it teaches through infrastructure code and experiments rather than notebooks.

## The mental model

Follow one request from a browser to the code and back. Every stage adds or hardens one hop:

```
browser ──▶ DNS (Route 53) ──▶ load balancer (ALB) ──▶ app tasks (ECS on Fargate) ──▶ Postgres (RDS)
                                  └──────────────── inside your VPC ────────────────────────┘
```

## Stages

| Stage | Property | What gets added | Experiment that proves it |
|---|---|---|---|
| [`00_setup`](./stages/00_setup/) | Safety | Account access through IAM Identity Center, a budget alarm, CDK bootstrap | `aws sts get-caller-identity` shows your SSO role, not root |
| [`01_deploy`](./stages/01_deploy/) | Deploy | ECR, ECS on Fargate, load balancer, VPC | `curl` the public URL; watch two tasks answer in turn |
| [`02_persistence`](./stages/02_persistence/) | Persistence | RDS Postgres in isolated subnets, Secrets Manager, security group rules, ECS Exec | Replace every task and the notes survive; the database is unreachable from outside |
| [`03_security`](./stages/03_security/) | Security | Database certificate verification, read-only container, ECS Exec off by default, a policy-by-policy IAM review; opt-in HTTPS on your domain and private task subnets | A database that cannot prove its identity is refused; the deploy rolls back |
| [`04_observability`](./stages/04_observability/) | Observability | JSON logs with trace ids, a dashboard, six alarms emailing through SNS, a metric counted from logs, saved Logs Insights queries | Make the app fail and receive the alert; find one request by its trace id |
| [`05_availability`](./stages/05_availability/) | Availability | Rolling deploys at full capacity, faster health checks, graceful shutdown, AZ rebalancing, an availability probe; opt-in Multi-AZ database and a `/crash` endpoint | A deploy with zero failed requests; a graceful stop versus a crash; a database failover, measured |
| [`06_scalability`](./stages/06_scalability/) | Scalability | Autoscaling (2–6 tasks) on CPU and requests per task, a database connection pool, a load generator | Find one task's capacity; watch the task count rise under load and fall after; stay within the connection budget |
| [`07_delivery`](./stages/07_delivery/) | Delivery | GitHub Actions pipeline (test, `cdk diff` on pull requests, deploy on merge) through OIDC with no stored keys; app and infrastructure tests; rollback on error alarms | Merge a change and it goes live; a broken version that passes every test is rolled back |
| [`08_recovery`](./stages/08_recovery/) | Recovery | Seven days of point-in-time recovery, opt-in deletion protection with final snapshots, a restore drill tool | Delete every note, restore to just before, time the restore and count what was lost |
| [`09_cost`](./stages/09_cost/) | Cost | Component tags carried onto tasks, an optional project budget, a cost model built from the template and your region's prices | Price the stack before deploying; read the real bill by component; find what still bills after `cdk destroy` |

The infrastructure is a single CDK stack that grows from stage to stage; each finished stage is marked with a git tag (`stage-01`, `stage-02`, ...), so `git diff stage-01 stage-02 -- infra/` shows exactly what a stage added.

## Layout

```
app/        the toy notes API (FastAPI), its Dockerfile, docker-compose for local Postgres, tests/
infra/      the CDK app: app.py (entry point), learning_aws/app_stack.py (the app),
            learning_aws/delivery_stack.py (the pipeline's AWS roles, stage 07), tests/
.github/    the GitHub Actions pipeline and Dependabot (stage 07)
stages/     one guide per stage: concepts, the change, the experiment, cleanup
tools/      probe.py: steady traffic and a report of what users would have seen (stage 05 on)
            load.py: a load generator with stages of increasing clients (stage 06)
            restore_drill.py: point-in-time restore, verified from inside the VPC (stage 08)
            cost_model.py: monthly estimate from the template and your prices (stage 09)
```

## Running it

Do [stage 00](./stages/00_setup/) once first. Then:

```bash
cd infra
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cdk synth      # writes CloudFormation to cdk.out/, costs nothing
cdk deploy     # creates real, billed resources
cdk destroy    # removes them again
```

> **Cost.** A deployed stack bills by the hour whether or not anyone uses it: the load balancer and the Fargate tasks from stage 01, RDS from stage 02. Destroy the stack at the end of every session, and keep the budget alarm from stage 00. `cdk synth` and `cdk diff` are free.

The app also runs locally without AWS:

```bash
cd app
docker compose up --build     # app + Postgres on localhost:8000
```
