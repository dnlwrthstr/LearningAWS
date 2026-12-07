# Stage 03: Security

Since stage 02 the app holds data worth protecting. This stage hardens it in layers, each answering "if this other defence fails, what still holds?": HTTPS for visitors, a database that has to prove who it is, a container an attacker cannot modify, debug access that is off unless asked for, and a careful read of what every IAM policy allows.

## Intuition

Security work starts with a question: *who could attack what, along which path?* For this stack:

| Attacker | Path | Defence in this stage |
|---|---|---|
| Someone on the network between a visitor and the load balancer (public Wi-Fi, a compromised router) | Reads or changes plain-HTTP traffic | **HTTPS** with a certificate for your domain |
| Something pretending to be the database inside the network | The app encrypts its connection, but to the wrong server | **`verify-full`**: the database must prove its identity |
| An attacker who finds a bug that runs code in the app | Modifies the app's files, installs tools | **Read-only filesystem**, non-root user (stage 01's Dockerfile) |
| Someone with (stolen) AWS credentials | Opens a shell in a task and reads its environment, password included | **ECS Exec off** by default |
| Anyone scanning the internet | Connects directly to a task's public IP | **Security groups** (stage 01), optionally **private subnets** |
| Any of the above, once in | Uses the app's IAM roles to reach other AWS resources | **Least privilege**: roles that can do only what the app needs |

No single row is enough on its own, and none is perfect. Together they are **defence in depth**.

## Concepts

- **TLS and certificates.** HTTPS is HTTP inside TLS. TLS encrypts, and the server's **certificate** proves its name: a certificate authority (CA) that browsers trust has signed a statement saying "this public key belongs to `notes.example.com`".
- **ACM** (AWS Certificate Manager) issues free public certificates for use on AWS load balancers and renews them automatically. It issues only for domains you prove you control. With **DNS validation**, ACM asks for a special DNS record in your domain's zone, and CDK creates that record for you. ACM cannot issue a certificate for the load balancer's own `*.elb.amazonaws.com` name, because that domain belongs to AWS, so **HTTPS needs a domain of your own**.
- **Route 53 hosted zone**: the place where your domain's DNS records live. CDK adds an **alias record** pointing your name at the load balancer.
- **HTTP → HTTPS redirect.** Port 80 stays open, but only to answer `301 Moved Permanently, use https://`. The **TLS policy** decides which protocol versions and ciphers the load balancer accepts; this stack allows TLS 1.2 and 1.3 only.
- **`sslmode=require` vs `verify-full`.** `require` (stage 02) encrypts the database connection but accepts *any* certificate, so a server that answered in place of RDS would get an encrypted connection and the password. `verify-full` also checks that the certificate is signed by the RDS CA and names the host the app asked for. The app needs the RDS CA bundle for that; the Dockerfile adds it to the image.
- **Read-only root filesystem.** The container's files cannot be changed at run time. The app writes nothing to disk, so it does not notice; an attacker who gets code execution cannot install tools or modify the code.
- **CDK constructs come in levels.** L1 constructs (`Cfn...`) are raw CloudFormation resources. L2 constructs (`rds.DatabaseInstance`) add sensible defaults and helper methods. L3 constructs, or *patterns* (`ApplicationLoadBalancedFargateService`), wire several resources together. When a pattern does not expose a setting, an **escape hatch** reaches down to the L1 resource and sets the CloudFormation property directly. This stage uses one for the read-only filesystem.
- **ECS Exec is an access path.** Anyone allowed to call `ecs:ExecuteCommand` can open a shell in a task and read its environment, including `PGPASSWORD`. It is also incompatible with a read-only filesystem: the agent that runs the shell needs to write to the container's disk. So this stack treats it as a debugging tool you turn on briefly.
- **Public vs private subnets for tasks.** Stage 01's tasks have public IPs, but their security group admits only the load balancer's group, so nothing else on the internet can connect to them. Private subnets add a second, independent lock: the tasks have no public address at all, and a mistaken security group rule cannot expose them. The price: tasks still need outbound access to pull images and read secrets, so they need either a **NAT gateway** (billed per hour, plus per GB of traffic, even when idle) or **VPC endpoints** to each AWS service they use (billed per hour per endpoint per AZ). For a learning stack that is a real cost, so it is opt-in here.
- **Least privilege** means every identity can do what it needs and nothing more. CDK already scopes most permissions to specific resources (this repository, this secret, this log group). Some actions only work on `Resource: "*"`, because they are not about any one resource. `ecr:GetAuthorizationToken`, for example, gets a login token for the registry as a whole.

## The code

`git diff stage-02 stage-03 -- infra/ app/`:

| Change | Why |
|---|---|
| `PGSSLMODE=verify-full`, `PGSSLROOTCERT=/etc/ssl/rds/global-bundle.pem` | The database must prove its identity |
| Dockerfile: `ADD` the RDS CA bundle, readable by the app user | `verify-full` needs it. (The first draft let `ADD` create the directory, which made it readable by root only, so every task would have failed to connect.) |
| Dockerfile: `PYTHONDONTWRITEBYTECODE=1` | Python must not try to write `.pyc` files on a read-only filesystem |
| Escape hatch: `ReadonlyRootFilesystem` = not `exec` | Read-only unless ECS Exec is on |
| `enable_execute_command=exec_enabled` | ECS Exec off by default (it was on in stage 02) |
| `drop_invalid_header_fields` on the load balancer | Rejects requests with malformed header names, a building block of request smuggling |
| `domain_name` (with `hosted_zone_id`, `hosted_zone_name`) → HTTPS listener, certificate, redirect, DNS record | HTTPS when you have a domain |
| `private_tasks` → private subnets, one NAT gateway, no public IPs | Optional second lock, with its cost |

The three switches are **CDK context values**, passed with `-c` on each command:

| Switch | Effect | Cost |
|---|---|---|
| `-c exec=true` | ECS Exec on, filesystem writable | None |
| `-c private_tasks=true` | Tasks in private subnets, one NAT gateway | The NAT gateway's hourly and per-GB charges |
| `-c domain_name=notes.example.com -c hosted_zone_id=Z0123... -c hosted_zone_name=example.com` | HTTPS on your domain | The certificate is free; the hosted zone has a small monthly charge, and the domain its yearly one |

A value given with `-c` applies to that one command only. Running `cdk deploy` later without it turns the switch off again, which for the domain means removing the HTTPS listener, the certificate and the DNS record. Keep the domain flags in a shell variable so you do not forget them:

```bash
DOMAIN="-c domain_name=notes.example.com -c hosted_zone_id=Z0123456789ABC -c hosted_zone_name=example.com"
cdk deploy $DOMAIN
```

If you have no domain, everything except HTTPS works without one. Route 53 can register one if you want to try that part; the hosted zone it creates is the one to use.

## Deploy

```bash
cd infra
source .venv/bin/activate
cdk diff          # stage 02 → 03: watch for the task definition and service changes
cdk deploy        # or: cdk deploy $DOMAIN
```

With a domain, the first deploy waits for ACM to validate it through DNS, which usually takes a few minutes. The `ServiceURL` output then starts with `https://`.

## Experiments

**1. Read every permission.** Synthesize and list each IAM statement, flagging those that apply to every resource:

```bash
cdk synth -q
python3 - <<'EOF'
import json
resources = json.load(open("cdk.out/LearningAws.template.json"))["Resources"]
for name, resource in resources.items():
    if resource["Type"] != "AWS::IAM::Policy":
        continue
    print(name)
    for statement in resource["Properties"]["PolicyDocument"]["Statement"]:
        scope = "ALL RESOURCES" if statement.get("Resource") == "*" else "scoped"
        print(f"  {scope:13}  {statement['Action']}")
EOF
```

Which role does each policy belong to? Why can `ecr:GetAuthorizationToken` not be scoped? There are two roles but only one policy: what can the app's own code (the *task* role) do in AWS right now? Now run the same with `cdk synth -q -c exec=true`, then compare: what does turning on ECS Exec add, and to which role?

**2. HTTPS (with a domain).** Predict the status code of the first command, then check:

```bash
curl -sI http://notes.example.com | head -3            # redirect
curl -s https://notes.example.com/                     # the app
echo | openssl s_client -connect notes.example.com:443 -servername notes.example.com 2>/dev/null \
  | openssl x509 -noout -subject -issuer -dates        # who vouches for the name, until when
echo | openssl s_client -connect notes.example.com:443 -tls1_1 2>&1 | tail -3   # an old protocol
```

Without a domain: run `curl -v http://<load balancer DNS>/notes` and point at the line where anyone on the path could read or change the response.

**3. A database that cannot prove its identity.** In `app_stack.py`, temporarily set `PGSSLROOTCERT` to `/etc/ssl/certs/ca-certificates.crt`. That file is the system's bundle of *web* CAs, which does not include the RDS CA. Before deploying, predict:
- what happens to the running tasks;
- what happens to the new tasks;
- how the deploy ends.

Then `cdk deploy` and watch the service's *Events* tab and the log group. Look for the circuit breaker from stage 01 doing its job, and the `certificate verify failed` message in the logs. Put the line back afterwards. (You can see the same check fail locally: `verify-full` against the docker-compose Postgres, which does not offer TLS at all, fails with `server does not support SSL, but SSL was required`.)

**4. A filesystem nobody can change.** Locally:

```bash
cd app
docker build -t notes . && docker run -d --rm --read-only --name notes-ro -p 8001:8000 notes
curl -s localhost:8001/health
docker exec notes-ro sh -c 'whoami; touch /app/evil.py'
docker stop notes-ro
```

On AWS, with the default deploy, try `aws ecs execute-command` from stage 02's experiment 4. What does the error say?

**5. Debug access is an access path.** Deploy with `-c exec=true`, then open a shell and list the environment:

```bash
aws ecs execute-command --cluster $CLUSTER --task $TASK --container web --interactive --command "env"
```

Find `PGPASSWORD`. Who in your account could have done the same? Run `cdk deploy` without the flag to close the path again (and make the filesystem read-only again).

**6. Private tasks, and what they cost** (optional: the NAT gateway bills from the moment it exists). Deploy with `-c private_tasks=true`, then:

```bash
TASK=$(aws ecs list-tasks --cluster $CLUSTER --service-name $SERVICE --query 'taskArns[0]' --output text)
aws ecs describe-tasks --cluster $CLUSTER --tasks $TASK \
  --query 'tasks[0].attachments[0].details[?name==`privateIPv4Address` || name==`networkInterfaceId`]'
```

Look up the task's network interface in the EC2 console: it has no public IP. Find the NAT gateway in the VPC console. Then, from the *Amazon VPC pricing* page for your region, work out what one idle NAT gateway costs per month. Compare that with VPC endpoints for everything the tasks reach: ECR (two interface endpoints), S3 (a gateway endpoint, which is free), Secrets Manager and CloudWatch Logs, each in two AZs. Deploy without the flag to remove the NAT gateway.

## Clean up

```bash
cdk destroy       # with a domain: cdk destroy $DOMAIN
```

With a domain, check that the alias record and the validation record are gone from your hosted zone. The hosted zone itself is not part of the stack and stays.

## Check yourself

1. Why can ACM not issue a certificate for the load balancer's `...elb.amazonaws.com` name?
2. Inside a VPC, who could exploit a database connection that uses `require` instead of `verify-full`?
3. The tasks have public IPs. List what stops someone on the internet from reaching port 8000 on one. What do private subnets add?
4. Why does this stack never have ECS Exec and a read-only filesystem at the same time? Which would you choose in production?
5. Is `ecr:GetAuthorizationToken` on `Resource: "*"` a least-privilege violation?
6. You deploy once with the domain flags, and the next day run plain `cdk deploy`. What happens?

<details>
<summary>Answers</summary>

1. A CA issues a certificate only to whoever proves control of the domain, and `elb.amazonaws.com` belongs to AWS. If anyone could get a certificate for names under it, the certificates would prove nothing.
2. Anything that can intercept or redirect traffic between the tasks and the database: a compromised resource in the VPC, a misconfigured route or DNS entry, or a later change that points `PGHOST` somewhere unintended. With `require`, the app would send the password, encrypted, to whatever answered.
3. The task's security group: it admits port 8000 only from the load balancer's security group, and nothing else. Private subnets add a second, independent barrier: with no public address and no inbound route, a mistaken security group rule still could not expose the task. They are defence in depth, paid for with a NAT gateway or endpoints.
4. ECS Exec's agent must write files into the container, which a read-only filesystem forbids. In production, prefer the read-only filesystem and keep ECS Exec off, turning it on only during an investigation and with `ecs:ExecuteCommand` granted to few people. Good logs (stage 04) reduce the need for shells.
5. No. The action is not about a specific resource: it returns a token for the account's registry as a whole, and IAM does not support scoping it. Least privilege means *as narrow as the action allows*. What the token can then be used for is still limited by the scoped `ecr:BatchGetImage` permissions on the one repository.
6. The domain context is missing, so CDK generates a stack without the HTTPS listener, the certificate, the redirect and the DNS record, and CloudFormation deletes them. The app is back on plain HTTP at the load balancer's name. This is why the guide keeps the flags in a variable; a later stage (07, delivery) moves such settings into configuration that deploys read every time.

</details>

**Next:** stage 04 makes the running system visible: structured logs you can query, the metrics the load balancer and ECS already publish, and a CloudWatch alarm that emails you when the app starts failing.
