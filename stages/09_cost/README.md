# Stage 09: Cost

Know what the stack costs before the bill arrives, read the bill when it does, and get warned when it drifts. Then look back over the series: almost every earlier stage made a choice that moved the number.

## Intuition

A cloud bill is a sum of *quantity × unit price*, and almost every line falls into one of three kinds:

| Kind | Bills... | Examples in this stack |
|---|---|---|
| **By the hour** | while the resource exists, used or not | Fargate tasks, the load balancer, the database instance, NAT gateways, public IPv4 addresses |
| **By use** | per request, GB or second actually consumed | Load balancer capacity units, NAT data processed, log ingestion, data transfer |
| **By count per month** | per thing that exists that month | Alarms, secrets, dashboards, custom metrics, hosted zones |

The first kind dominates a small service, and it is why an idle stack costs money and why every stage ended with `cdk destroy`. So the question "what does it cost?" has two answers worth knowing:
- **per hour deployed**, which decides what a learning session costs;
- **per month always on**, which decides what a real service costs.

You can't manage what you can't see, so the second half of the stage is about **attribution** (which part of the bill belongs to what) and **early warning** (budgets and anomaly detection).

## Concepts

- **The template is a bill of materials.** The synthesized CloudFormation template lists exactly what will exist: how many tasks of what size, which database class with how much storage, how many load balancers, NAT gateways and alarms. `tools/cost_model.py` reads those quantities from it, and you supply the unit prices for your region.
- **Public IPv4 addresses are billed** per address per hour, whether attached to a task, a load balancer or a NAT gateway. Stage 01 avoided NAT gateways by giving every task a public IP, so this stack pays per task for addresses instead. A NAT gateway costs more per hour than an address, plus a charge per GB it processes. Below some number of tasks the public IPs are cheaper, above it the NAT gateway is: a **break-even** you can compute. (IPv6, where everything on the path supports it, avoids IPv4 charges altogether.)
- **Data transfer**: traffic into AWS is mostly free; traffic out to the internet is billed per GB. Traffic *between Availability Zones* is billed too, in both directions. A task in one zone talking to the database in the other pays for every query and result, which is a quiet cost of stage 05's spread.
- **Cost allocation tags.** Tags only appear in billing data after you **activate** them (Billing → Cost allocation tags), and only from then on: they are not applied retroactively. The tag has to be on the thing that is billed. Fargate bills per task, so the service now copies its tags onto every task it starts (`propagate_tags`). This stack tags everything with `project` (since stage 01) and now with `component`: `network`, `app`, `database` or `observability`.
- **Cost Explorer** shows costs by day or month, grouped by service, region, usage type or tag. The data lags by up to about a day.
- **AWS Budgets** compares actual and *forecast* spend for a period against a limit and emails you. Stage 00 created an account-wide budget by hand. This stage adds an optional one in code, scoped to the `project` tag (`-c budget=N`). A budget alerts you; it does not stop anything.
- **Cost Anomaly Detection** learns your normal spend per service and alerts on unusual jumps, without a threshold you have to guess. It is free, and set up in the Billing console (Cost Anomaly Detection → monitors).
- **Commitments.** For steady, long-running workloads, Savings Plans (which cover Fargate) and reserved database instances trade a one- or three-year commitment for a lower rate. That's irrelevant for a learning stack, and often the biggest lever for a real one.
- **Unit economics.** A total says little on its own; cost *per request*, per customer or per note stored says whether growth is healthy. Stage 04's request metrics give you the denominator.
- **The free tier** for new accounts has changed over the years. Check what yours includes; the model ignores it, so it errs on the high side.

## The code

`git diff stage-08 stage-09`:

| Change | Why |
|---|---|
| `component` tag on the VPC, the cluster and service, the database, the log group, alarms and topic | Split the bill by part of the system |
| `propagate_tags=SERVICE`, `enable_ecs_managed_tags=True` | Tasks carry the tags, so Fargate costs are attributed |
| `-c budget=N` (with `alarm_email`) | A monthly budget on the project tag: email at 80% of actual and 100% of forecast spend |
| [`tools/cost_model.py`](../../tools/cost_model.py), [`tools/prices.example.json`](../../tools/prices.example.json) | Quantities from the template × your region's prices = a monthly estimate, sorted by share, plus the cost per hour deployed |
| Tests | Component tags and tag propagation, the budget's scope, the cost model's counting. The pipeline now runs `tools/tests` too |

## Deploy

Through the pipeline: add `-c budget=10` (any amount) to `CDK_CONTEXT`, next to the alarm email, and merge. Or by hand:

```bash
cd infra
cdk deploy LearningAws $CONTEXT -c budget=10
```

Then activate the tags: Billing and Cost Management → *Cost allocation tags* → select `project` and `component` → *Activate*. They take up to a day to appear in Cost Explorer.

## Experiments

**1. What bills, before any prices.** Synthesize and list the quantities:

```bash
cd infra && cdk synth -q $CONTEXT && cd ..
python3 tools/cost_model.py --quantities-only
```

Which lines would grow if traffic grew tenfold? Which would not change at all? Which grow with the number of tasks?

**2. Price your stack.** Copy the example and fill in every price for your region from the AWS pricing pages (each field names the page and the unit). Then:

```bash
cp tools/prices.example.json tools/prices.json
python3 tools/cost_model.py --prices tools/prices.json
```

Which three items make up most of the total? What does one three-hour learning session cost, using the "per hour deployed" line, and what does forgetting `cdk destroy` for a month cost?

**3. What each switch costs.** Synthesize with different switches and compare the totals:

```bash
cd infra
cdk synth -q $CONTEXT -c private_tasks=true && cd .. && python3 tools/cost_model.py --prices tools/prices.json && cd infra
cdk synth -q $CONTEXT -c multi_az=true      && cd .. && python3 tools/cost_model.py --prices tools/prices.json && cd infra
cd .. && python3 tools/cost_model.py --prices tools/prices.json --tasks 6     # the autoscaling maximum
```

Rank the switches by what they add per month. Then work out the break-even between public IPs on every task and one NAT gateway: at how many tasks does `private_tasks` become the cheaper option on IPv4 and NAT charges alone?

**4. Read the real bill.** After the stack has run for a day with the tags active, open Cost Explorer:
- group by *Service* for the last few days, with daily granularity;
- then filter by tag `project = LearningAWS` and group by tag `component`.

Compare a day's actual cost with your model's daily share (monthly ÷ 30). Where do they differ, and why? Look for free tier credits, data transfer, load balancer capacity units, and anything your model does not include.

**5. Cost per request.** Take a day's cost from Cost Explorer and that day's request count from the stage 04 dashboard (or the load balancer's `RequestCount` metric, summed over the day). What does one request cost? What would it cost at ten times the traffic, given which line items grow with use and which do not?

**6. What still bills after `cdk destroy`?** Destroy the stack, wait a day, and look at Cost Explorer for anything still tagged or still charging. Candidates from earlier stages:
- manual and final snapshots, and retained automated backups (stage 08);
- drill copies left with `--keep` (stage 08);
- the hosted zone of your domain (stage 03);
- the container images and files CDK uploaded to the bootstrap repository and bucket with every deploy. Recent CDK versions have an experimental `cdk gc` that removes unused ones.

## Cost

Tags, budgets (a small number per account are free), Cost Explorer in the console and anomaly detection cost nothing or next to nothing. The stage's resources are the same as stage 08's.

## Clean up: the whole series

This is the last stage, so here is everything the series can leave behind, in order:

```bash
cd infra
cdk destroy LearningAws $CONTEXT
cdk destroy LearningAwsDelivery -c github_repo=OWNER/REPO       # if you did stage 07
```

Then check by hand:
- **RDS** → snapshots (manual) and automated backups (retained): delete what is left from stage 08.
- **RDS** → databases: no `notes-drill-...` instances.
- **Route 53** → the hosted zone, if you registered a domain only for stage 03.
- **Budgets**: the stage 00 budget can stay; it costs nothing and watches the whole account.
- **CDK bootstrap** (`CDKToolkit` stack, its S3 bucket and ECR repository): keep it if you will use CDK again. To remove it, empty the bucket and the repository first, then delete the stack in the CloudFormation console.
- **GitHub**: the repository variables, the `production` environment, or the repository.
- **IAM Identity Center** user and the root MFA from stage 00 are worth keeping.

## Check yourself

1. Which line items bill when nobody uses the service? Which were the three largest in your estimate?
2. Write the break-even between public IPs on every task and one NAT gateway, in terms of the number of tasks and the unit prices.
3. Why do tags have to be on the tasks themselves, and why does a tag activated today not explain last month's bill?
4. What does each of these catch that the others miss: a budget, Cost Anomaly Detection, and stage 04's alarms?
5. Over the whole series, which single choice saved the most money, and which added the most?
6. Why does the autoscaling *minimum* matter more to the monthly bill than the *maximum*, for most services?
7. What can still bill after `cdk destroy`?

<details>
<summary>Answers</summary>

1. Everything billed by the hour: Fargate tasks (vCPU and memory), the load balancer (its hourly charge and a minimum of capacity units), the database instance and storage, public IPv4 addresses, and a NAT gateway if enabled. Plus monthly counts: alarms, secrets, dashboards, metrics. For this stack the database instance, the load balancer and the Fargate tasks are usually near the top, with public IPv4 addresses a surprisingly large share. Your ranking depends on your region and your switches.
2. Public IPs cost *tasks × IPv4 price per hour*. A NAT gateway costs *NAT price per hour + one IPv4 address for it + NAT price per GB × traffic*. Private tasks are cheaper once *tasks × IPv4 price > NAT price + IPv4 price + per-GB charges*. With typical prices that takes many tasks, which is why stage 01 started without NAT. Security (stage 03) and static stability (stage 05) may still justify private subnets earlier.
3. The bill attributes each charge to the resource that incurred it, and Fargate charges per task, so a tag that exists only on the service is not on the billed item. ECS has to copy it onto each task. Billing data is recorded with the tags that were active when the cost occurred, so activating a tag does not relabel older costs.
4. A budget catches the *total* crossing a line you chose, including slow creep, but you have to guess the line. Anomaly detection catches a sudden *change* in a service's spend, even one far below the budget, such as a forgotten drill instance. Stage 04's alarms catch the *cause* in operational terms (task count, traffic, errors) minutes after it starts, long before billing data, which lags by hours.
5. Saving the most: probably not having NAT gateways (stage 01), together with the small Graviton task and database sizes and destroying the stack after each session. Adding the most: Multi-AZ (stage 05) if you leave it on, which doubles the database, and the autoscaling maximum while load tests run. Your numbers decide; the model and Cost Explorer show it.
6. The minimum runs every hour of every day; the maximum only during peaks. A service at its minimum 95% of the time pays mostly for the minimum. Raising it by one task adds that task to every hour of the month; raising the maximum costs nothing until the load arrives.
7. Snapshots and retained automated backups (stage 08), drill instances left with `--keep`, a hosted zone, CDK's bootstrap bucket and repository with every asset ever uploaded, and anything created by hand during experiments outside the stack.

</details>

## Looking back

The AWS Well-Architected Framework names six pillars. This series has touched each of them:

| Pillar | Stages |
|---|---|
| Operational excellence | 04 observability, 07 delivery |
| Security | 00 setup, 03 security, 07 OIDC and least privilege |
| Reliability | 05 availability, 08 recovery |
| Performance efficiency | 06 scalability |
| Cost optimization | 09 cost, and the cost-conscious defaults of every stage |
| Sustainability | ARM64 (Graviton) tasks and database, autoscaling down when idle, destroying what you do not use |

**Next:** the series ends here, so there are a few directions to take it.
- Run all stages end to end on your own app instead of the notes API.
- Rebuild the same stack in Terraform and compare the experience with CDK.
- Read the Well-Architected Framework's questions for one pillar and check this stack against them.
- Take one stage further than it went here: multi-region recovery, RDS Proxy, private subnets with VPC endpoints, or a canary deployment instead of a rolling one.
