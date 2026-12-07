# Stage 02: Persistence

Move the notes out of the tasks' memory into an RDS Postgres database, so that every task sees the same notes and they survive restarts and deploys. Along the way: a subnet with no internet route at all, a password nobody types, and a firewall rule that names a group instead of an address.

## Intuition

Stage 01's experiment 3 showed the problem: each task kept its own list of notes, so the answer depended on which task the load balancer picked, and stopping a task lost its notes. A load balancer in front of several copies only works if the copies are **stateless**: interchangeable, holding nothing that the next request needs. The state has to move somewhere all copies share and that outlives any one of them, which here is a database.

That database is the most valuable and most sensitive thing in the stack, so three questions come with it:

```
                    ┌─────────────── VPC ───────────────────────────────────────┐
internet ──▶ ALB ──▶│ app tasks (public subnets)  ──5432──▶  RDS (isolated subnets) │
                    │        ▲                                   ▲               │
                    └────────┼───────────────────────────────────┼───────────────┘
           how does the app get the password?          who may connect to it?
                    (Secrets Manager)                   (security group rule)
                                       where can it be reached from?
                                       (subnet with no internet route)
```

## Concepts

- **RDS** (Relational Database Service): AWS runs Postgres on a machine you never log in to. It handles the OS, minor version upgrades, storage, and daily automated backups. You connect to an **endpoint** (a DNS name) on port 5432, like any other Postgres server.
- **Isolated subnets**: subnets whose route table has no route to the internet gateway, in either direction. The database gets no public IP, so nothing on the internet can reach it, and it cannot reach out either. (Compare stage 01's *public* subnets, which do have that route.) A **DB subnet group** tells RDS which subnets it may use; here, one isolated subnet in each of the two AZs.
- **Security group rules that reference groups**: the database's security group allows port 5432 *from the app tasks' security group*. That answers the question from the overview: the blank in "allow 5432 from ____" is a security group, not IP addresses. Tasks get new IPs every time they start; group membership follows them.
- **Secrets Manager**: stores the database credentials. `Credentials.from_generated_secret` has it *generate* the password, so the password never appears in the code, the CloudFormation template, or the image. RDS adds the connection details (`host`, `port`, `dbname`, `username`, `password`) to the same secret as JSON.
- **ECS secrets**: the task definition lists *which* secret fields to inject as environment variables, by ARN. ECS fetches the values when a task starts. So:
  - the **task execution role** (used by ECS itself to start the task: pull the image, write logs, read secrets) gets permission to read the secret;
  - the **task role** (used by your app's code while it runs) does not need that permission. In this stack it only gets what ECS Exec needs (below).
- **Encryption**: in transit with `PGSSLMODE=require` (RDS for Postgres refuses unencrypted connections by default from version 15), and at rest with `storage_encrypted=True`. Verifying the server's certificate (`verify-full`) comes in stage 03.
- **ECS Exec**: opens a shell inside a running task through AWS Systems Manager, without SSH or open ports. Since the tasks are inside the VPC and allowed through the database's security group, a shell in a task is your way to look at the private database.

## The code

The diff in [`infra/learning_aws/app_stack.py`](../../infra/learning_aws/app_stack.py) (`git diff stage-01 stage-02 -- infra/`):

| Change | Why |
|---|---|
| A second subnet type, `PRIVATE_ISOLATED`, in the VPC | A place for the database with no internet route, and no NAT gateway to pay for |
| `rds.DatabaseInstance` with Postgres 17 on `db.t4g.micro` | The smallest Graviton class is enough for a toy |
| `publicly_accessible=False`, isolated subnets | Two independent locks: no public IP, no route |
| `Credentials.from_generated_secret("notes")` | Secrets Manager invents the password |
| `storage_encrypted=True` | Free, and cannot be turned on later without copying the data |
| `removal_policy=DESTROY`, `delete_automated_backups=True` | `cdk destroy` really deletes everything. The default would keep a final snapshot that bills until deleted by hand. Stage 08 is about keeping data deliberately |
| `secrets={"PGHOST": ..., "PGPASSWORD": ...}` and `PGSSLMODE=require` | ECS injects the connection details; the app (unchanged since stage 01) switches to Postgres when `PGHOST` is set |
| `database.connections.allow_default_port_from(service.service)` | The security group rule from the app's group to the database's |
| `enable_execute_command=True` | ECS Exec, for experiment 4 |

The app itself does not change: it already reads the standard `PG*` variables (see [`app/main.py`](../../app/main.py)). You can try the Postgres path locally first with `docker compose up --build` in `app/`.

## Deploy

```bash
cd infra
source .venv/bin/activate
cdk diff       # read what will change before changing it
cdk deploy
```

Creating the database is the slow part: expect the deploy to take noticeably longer than stage 01's, often ten minutes or more. CloudFormation creates the database before the tasks, because the tasks' secrets depend on it. If the stage 01 stack is still deployed, `cdk deploy` updates it in place.

```bash
URL=http://<the printed DNS name>
curl $URL/          # "storage" should now say "postgres"
```

## Experiments

**1. Stage 01's experiment 3, again.** Add a note, then list notes several times. Predict the result first, and check `served_by`:

```bash
curl -s -X POST $URL/notes -H 'content-type: application/json' -d '{"text": "hello"}'
for i in $(seq 6); do curl -s $URL/notes ; echo; done
```

**2. State outlives the tasks.** Force every task to be replaced, then list notes:

```bash
CLUSTER=$(aws ecs list-clusters --query 'clusterArns[0]' --output text)
SERVICE=$(aws ecs list-services --cluster $CLUSTER --query 'serviceArns[0]' --output text)
aws ecs update-service --cluster $CLUSTER --service $SERVICE --force-new-deployment > /dev/null
aws ecs wait services-stable --cluster $CLUSTER --services $SERVICE
for i in $(seq 4); do curl -s $URL/notes ; echo; done
```

The `served_by` values are new; the notes are not.

**3. Where is the password?** Look at what the task definition actually contains:

```bash
TASKDEF=$(aws ecs describe-services --cluster $CLUSTER --services $SERVICE \
  --query 'services[0].taskDefinition' --output text)
aws ecs describe-task-definition --task-definition $TASKDEF \
  --query 'taskDefinition.containerDefinitions[0].[environment, secrets]'
```

You see a secret ARN for each variable, not a value. Now find the secret in the Secrets Manager console and click *Retrieve secret value*. Which IAM identity let you do that, and which role lets the tasks do it?

**4. The database is unreachable from outside.** Get the endpoint and try to connect from your laptop:

```bash
DB_HOST=$(aws rds describe-db-instances \
  --query 'DBInstances[?DBName==`notes`].Endpoint.Address' --output text)
nc -vz -G 5 $DB_HOST 5432     # macOS: -G is the connect timeout
```

The name resolves, but to a private IP address (`10.0.x.x`) that your laptop has no route to. Now go in through the VPC instead, with ECS Exec. It needs the [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html) for the AWS CLI:

```bash
TASK=$(aws ecs list-tasks --cluster $CLUSTER --service-name $SERVICE --query 'taskArns[0]' --output text)
aws ecs execute-command --cluster $CLUSTER --task $TASK --container web --interactive \
  --command "python -c \"import psycopg; print(psycopg.connect().execute('SELECT count(*), version() FROM notes').fetchone())\""
```

The container's name comes from the CDK pattern; if it is not `web`, look it up with `aws ecs describe-tasks --cluster $CLUSTER --tasks $TASK --query 'tasks[0].containers[].name'`. The command runs inside the task, where the `PG*` variables are set, the route exists, and the security group rule applies.

**5. Break the rule, watch what fails.** Comment out the `allow_default_port_from` line, then `cdk deploy`. Before calling the app, predict: will the load balancer still consider the tasks healthy? Will `curl $URL/notes` answer? And what happens to *new* tasks, which create the table when they start? (Run experiment 2 to find out.) Put the line back and deploy again.

## Clean up

```bash
cdk destroy
```

This deletes the database, its automated backups and the secret, so the notes are gone for good. Check that the RDS console shows no instance and no snapshots, and that the secret is gone (or marked for deletion) in Secrets Manager.

## Check yourself

1. Why is it fine for the app tasks to be in public subnets but not the database?
2. Name the two IAM roles of a task and say which one needs permission to read the database secret, and why.
3. Experiment 4's `nc` and ECS Exec ran with the same credentials (yours). Why did one reach the database and the other not?
4. In experiment 5, why does `/health` keep answering 200 while `/notes` fails? Is that what you want?
5. `removal_policy=DESTROY` is right here. When would it be the wrong choice?

<details>
<summary>Answers</summary>

1. The tasks' security group accepts traffic only from the load balancer's security group, so a public IP does not expose them; they still need an internet route to pull images and read secrets without a NAT gateway. The database never needs to reach the internet, and isolated subnets take away even the possibility, so a misconfigured security group or a public-access flag alone cannot expose it.
2. The **execution role** reads the secret, because ECS reads it *before* the app starts, to set the environment variables. The **task role** is the app's own identity while it runs; it does not need the secret because the values are already in its environment.
3. Reaching a database is a network question, not an IAM question. Your laptop has no route into the VPC and is not in the app's security group. The ECS Exec command ran *inside* a task, which is in the VPC and in the app's security group. IAM only decided whether you were allowed to open that session.
4. `/health` deliberately does not touch the database (stage 01, question 2), so the load balancer keeps sending traffic and `/notes` times out or errors. For running tasks that is the intended trade-off: a database problem should not make ECS kill every task. But new tasks fail at startup when they try to create the table, so a deploy during the outage would fail and roll back.
5. Whenever the data matters: a real app's database should keep `SNAPSHOT` (or `RETAIN`) and `deletion_protection=True`, so that removing it from the code or destroying the stack cannot silently delete the data.

</details>

**Next:** stage 03 hardens what is now an app with data worth protecting: HTTPS with a certificate on the load balancer, verifying the database's certificate, private subnets for the tasks (and what that costs), and narrowing IAM permissions to least privilege.
