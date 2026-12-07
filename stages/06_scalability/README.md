# Stage 06: Scalability

Handle more load by adding tasks automatically, and remove them again when the load goes away. Along the way: find what one task can handle, see where the bottleneck moves once there are more tasks, and stop the database from becoming that bottleneck by reusing connections.

## Intuition

Every system has a **capacity**: the throughput it can sustain. Below it, more load means more throughput at about the same latency. At capacity, more load only means more waiting: throughput stays flat and latency climbs. That bend is the **knee** of the curve:

```
throughput                                   latency
    │          ┌───────────── saturated          │                      ╱
    │        ╱                                   │                    ╱
    │      ╱                                     │                 ╱
    │    ╱                                       │ ──────────────╯
    │  ╱                                         │
    └──────────────────────── load              └──────────────────────── load
                 ▲ knee                                         ▲ knee
```

There are two ways to move the knee to the right:
- **Vertical scaling** gives each task more resources (more vCPU, more memory). It is simple, has a ceiling, and changing it means replacing the tasks.
- **Horizontal scaling** adds more tasks. It has no hard ceiling and can change while the service runs, but it only works if the tasks are stateless: stage 02 moved the state into the database, which is what makes this stage possible.

Adding tasks does not remove the bottleneck; it **moves** it. Twice the tasks send the database twice the queries and open twice the connections. So scaling one layer is always a question about the next one.

## Concepts

- **Little's law**: requests in progress = throughput × latency. A client that waits for each answer before sending the next (a *closed loop*) sends 1 / latency requests per second, so `tools/load.py`'s throughput is *clients / latency*: when latency doubles, its throughput halves. Real users don't wait for each other (an *open loop*, like `tools/probe.py`), so on a real saturated service the queue keeps growing until requests time out.
- **What limits one task.** A Fargate task with 0.25 vCPU gets a quarter of a CPU core. The app runs in a single uvicorn process; synchronous endpoints run in its thread pool (40 threads by default), so about 40 requests can be in progress per task at once. A CPU-bound request (`/work`) is limited by the CPU; a waiting request (`/slow`, or a slow database call) is limited by the threads.
- **Application Auto Scaling** changes the ECS service's *desired count* between a minimum and a maximum. The maximum is a cost ceiling as much as a capacity limit.
- **Target tracking**: "keep this metric near this target". AWS creates two CloudWatch alarms per policy: one for too high, which adds tasks, and one for too low, which removes them. It sizes each step by how far off the metric is. This stack tracks two metrics:
  - **CPU** at 50%, averaged over the tasks;
  - **requests per task** at 600 per minute (`ALBRequestCountPerTarget`), which catches load that waits instead of computing.

  With several policies, the service scales out when *any* policy asks for more tasks, and scales in only when *all* of them agree it can have fewer.
- **Scale out fast, scale in slowly.** The too-high alarm fires after about three minutes above target; the too-low one waits around fifteen. Cooldowns add a pause after each step. Removing capacity too eagerly under bursty traffic means adding it again minutes later.
- **Time to scale.** A metric data point (1 minute) → the alarm (a few data points) → a new task starts (pulling the image) → it passes two health checks → it gets traffic. That's several minutes, so autoscaling handles ramps, not sudden spikes. Spikes need headroom (a higher minimum) or **scheduled scaling** before a known peak.
- **Who owns the desired count.** If the template says "2 tasks", every `cdk deploy` sets the service back to 2, possibly in the middle of a peak. So the stack no longer sets a count: the template has no `DesiredCount`, ECS starts a new service with one task, and autoscaling raises it to its minimum.
- **Connection pooling.** Opening a Postgres connection means a TCP connection, a TLS handshake with certificate verification (stage 03), and authentication. That can easily cost more than the query itself. A **pool** opens a few connections once and lends them to requests. It also caps how many connections each task holds.
- **The connection budget.** Postgres allows a limited number of connections (`max_connections`); on RDS the default depends on the instance's memory, so a `db.t4g.micro` allows on the order of a hundred. The budget is *maximum tasks × pool size* (plus deploys, when old and new tasks overlap, and your own sessions). Here that is 6 × 5 = 30. Scale the tasks further and you have to shrink the pools, grow the database, or put **RDS Proxy** (a managed pool shared by all tasks) in between.

## The code

`git diff stage-05 stage-06 -- app/ infra/ tools/`:

| Change | Why |
|---|---|
| `app/main.py`: `psycopg_pool.ConnectionPool` per task, `DB_POOL_SIZE` (default 5; 0 = a connection per request) | Reuse connections; cap them per task |
| Pool `check=check_connection` | A connection is tested before it is lent out, so connections left dead by a failover (stage 05) are replaced instead of failing a request |
| No `desired_count` on the service | Autoscaling owns the count |
| `auto_scale_task_count(min_capacity=2, max_capacity=6)` | The bounds |
| `scale_on_cpu_utilization` (50%) and `scale_on_request_count` (600 per task per minute); scale-out cooldown 1 minute, scale-in 5 | The two target-tracking policies |
| `-c pool_size=N` | Compare pool sizes, or no pool, on AWS |
| Dashboard: requests per task | What the second policy tracks |
| `docker-compose.yml`: `cpus: 0.25`, `DB_POOL_SIZE` | The local app gets the same CPU as a Fargate task |
| [`tools/load.py`](../../tools/load.py) | A closed-loop load generator with stages of increasing clients |

## Local experiments first

These two cost nothing and show the shapes you will look for on AWS.

**1. One task's capacity.** Run the app on a quarter of a CPU and ramp up the clients on a CPU-bound endpoint:

```bash
cd app
docker build -t notes . && docker run -d --rm --cpus 0.25 --name notes-cap -p 8001:8000 notes
python3 ../tools/load.py "http://localhost:8001/work?ms=50" --stages 15:1,15:2,15:4,15:8 --report-every 15
docker stop notes-cap
```

Before you run it, predict at which stage throughput stops growing. Then find the knee in the output: which column keeps rising after it, and which stays flat? Check Little's law on one of the lines.

**2. Connection pool or not.** Run the compose stack with and without the pool, under the same load:

```bash
docker compose up -d --build --wait
python3 ../tools/load.py http://localhost:8000/notes --stages 20:4
docker compose exec db psql -U notes -tAc "select count(*) from pg_stat_activity where datname = 'notes'"
docker compose down

DB_POOL_SIZE=0 docker compose up -d --build --wait
python3 ../tools/load.py http://localhost:8000/notes --stages 20:4
docker compose down
```

(Use `APP_PORT=8001` with both `up` commands and port 8001 in the URLs if 8000 is taken. Wait a few seconds after `up` for the app to answer before starting the load. Requests sent while it starts fail immediately and show up as connection failures.)

Compare latency and throughput. Locally there is not even TLS, and the difference is still large; on AWS each new connection also does a TLS handshake with certificate verification.

## Deploy

```bash
cd infra
source .venv/bin/activate
cdk deploy $CONTEXT        # $CONTEXT from stage 04 (alarm email, domain)
```

Find the two target-tracking alarms per policy in the CloudWatch alarms list: their names start with `TargetTracking-`. You did not create them, AWS did, and they count as alarms on your bill.

To follow what autoscaling decides, and why:

```bash
aws application-autoscaling describe-scaling-activities --service-namespace ecs \
  --query 'ScalingActivities[].[StartTime, StatusCode, Cause]' --output text | head
```

## Experiments on AWS

Keep the stage 04 dashboard open. Its *Tasks* graph shows the task count, and the CPU and requests-per-task graphs show what the two policies see.

**3. Scale out on CPU.** Run a ramp on the CPU-bound endpoint for about ten minutes:

```bash
python3 tools/load.py "$URL/work?ms=100" --stages 120:2,360:20,120:2 --report-every 30
```

Write down the time when load went up, when the high-CPU alarm fired, when the new tasks started, and when the `tasks` column of the load output grew. How long did each step take? What did latency do while the service was saturated, before the new tasks arrived?

**4. Load that the CPU does not see.** Many clients on an endpoint that waits instead of computing:

```bash
python3 tools/load.py "$URL/slow?seconds=2" --stages 60:10,360:100,60:10 --report-every 30
```

Predict first: which policy reacts, and how many tasks does it ask for? (100 clients each waiting 2 seconds send about 50 requests per second; the target is 10 per task.) Look at the scaling activities: which policy's alarm is in the `Cause`? What was latency before the new tasks arrived, and why? (Count the threads per task.)

**5. Scaling in.** After either experiment, stop the load and leave the dashboard open. How long does it take to get back to two tasks? Do the tasks leave one at a time or all at once? Run `tools/probe.py` during scale-in: does removing tasks cost any requests (stage 05's draining)?

**6. The connection budget.** Under experiment 3's load, but on `/notes`, watch *Database: connections* on the dashboard and compare it with *tasks × pool size*. Then deploy with `-c pool_size=0` and repeat. How do the connection count and the `/notes` latency change? (The saved query `LearningAWS/latency-by-path` from stage 04 shows the latency per endpoint.) What is the database's `max_connections`?

```bash
aws rds describe-db-parameters --db-parameter-group-name default.postgres17 \
  --query "Parameters[?ParameterName=='max_connections'].ParameterValue" --output text
```

That prints a formula over the instance's memory rather than a number. Work it out for `db.t4g.micro`, which has 1 GiB of memory (somewhat less is available to Postgres). Deploy without `pool_size` afterwards to get the pool back.

## Cost

Tasks bill per vCPU and GB per second while they run, so six tasks for ten minutes cost the same as two tasks for half an hour. The maximum capacity is the ceiling on that. The four target-tracking alarms bill like any other alarm. Everything goes away with `cdk destroy`.

## Clean up

```bash
cdk destroy $CONTEXT
```

## Check yourself

1. One task saturates at about R requests per second of `/work`, and the CPU target is 50%. Roughly how many tasks does a steady load of P requests per second settle at? Is a maximum of 6 enough for P = 5R?
2. Why does experiment 4 scale out through the request policy but not the CPU policy? What would happen if CPU were the only policy?
3. Why is scaling in so much slower than scaling out?
4. Someone raises the maximum to 30 tasks for a launch. What breaks first, and what are three ways to fix it?
5. Why does the stack no longer set `desired_count`?
6. Experiment 3 at 20 clients showed flat throughput and high latency until the new tasks arrived. Real users at that moment would have seen something worse. What, and why?
7. A marketing email goes out at 9:00 and traffic jumps tenfold within a minute. What happens, and what should you have done?

<details>
<summary>Answers</summary>

1. At 50% CPU, each task carries about R/2, so about 2P/R tasks. For P = 5R that is 10 tasks, so the maximum of 6 caps it: the tasks run hotter than the target (close to saturation), latency rises, and the policy keeps asking for tasks it cannot get. Raise the maximum (and check the connection budget), use bigger tasks, or make `/work` cheaper.
2. Waiting threads use no CPU, so CPU stays low while every task's thread pool is full and requests queue. The request count per task is high, so that policy scales out. With CPU alone, the service would stay at two tasks with 80 requests in progress at a time, the rest waiting, and latency growing.
3. Removing capacity too early is the more expensive mistake: if traffic comes back, the service is saturated for the several minutes it takes to scale out again. Keeping a task a few minutes longer costs little. So the scale-in alarm needs a long stretch of low values, and the cooldown adds a pause after each removal.
4. The database connections: 30 tasks × 5 connections (more during a deploy) approach or exceed what a `db.t4g.micro` allows, and new connections fail. Fixes: smaller pools per task; a bigger database instance (more memory, more connections, more CPU); RDS Proxy sharing a pool across all tasks. Also check whether the database's CPU can take 15 times the queries at all.
5. A count in the template is applied on every deploy, so a service that autoscaling grew to 5 tasks would drop to 2 in the middle of a deploy, just when it needs the capacity. Without it, autoscaling alone decides the count.
6. Timeouts and errors. The load tool's clients wait for each answer, so the load backed off as latency rose. Real users keep arriving at the same rate, so the queue keeps growing. Once requests wait longer than the clients' or the load balancer's timeouts, they fail, and retries add even more load.
7. Autoscaling notices after a few minutes and adds tasks a few minutes after that. Until then, the two tasks are saturated and many requests fail. A known peak calls for scheduled scaling (raise the minimum before 9:00) or permanent headroom; autoscaling is for the gradual changes in between.

</details>

**Next:** stage 07 is about delivery: a GitHub Actions pipeline that tests the app, runs `cdk diff` on pull requests and `cdk deploy` on merges, authenticating to AWS through OIDC with a narrowly scoped role instead of stored keys.
