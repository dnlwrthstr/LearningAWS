# Stage 04: Observability

Make the running system visible and make it speak up when something breaks: logs you can query like data, the metrics AWS already collects, one dashboard laid out along the request path, and alarms that email you.

## Intuition

Until now, the only way to know whether the app worked was to `curl` it yourself. That doesn't scale past one person, and it tells you nothing about the requests you didn't send. Observability answers three different questions, each with its own tool:

| Question | Tool | Example |
|---|---|---|
| *Is something wrong right now?* | **Alarms** on metrics | "5xx responses for two minutes in a row" → email |
| *How is the system behaving over time?* | **Metrics** on a **dashboard** | Requests per minute, response time percentiles, CPU |
| *What exactly happened to this request?* | **Logs**, queried | The traceback, the path, the task, the duration |

An alarm gets your attention, the dashboard shows you the shape of the problem, and the logs explain it. A good setup lets you move from one to the next in a minute or two.

## Concepts

- **CloudWatch Logs.** Since stage 01, ECS has sent every line the container writes to stdout to a **log group**, one **log stream** per task. Each line becomes a **log event**.
- **Structured logs.** The app now writes one JSON object per line (`level`, `message`, `path`, `status`, `duration_ms`, `trace_id`, `served_by`). Plain text has to be parsed with patterns; JSON fields can be filtered, grouped and aggregated directly. A traceback goes into an `exception` field of the same object, so it stays one event instead of thirty.
- **What not to log.** `/health` is polled by the load balancer on every task every few seconds; logging it would bury everything else. Query strings and client IPs are left out because they can carry secrets or personal data, and logs are read by more people and kept longer than databases.
- **Trace id.** The load balancer adds an `X-Amzn-Trace-Id` header to every request it forwards. The app logs it and returns it as `X-Trace-Id`, so a single request can be found by the id a user (or `curl`) saw.
- **Logs Insights**: a query language over log groups (`filter`, `stats ... by`, `sort`, percentiles). You pay per GB scanned. This stack saves three queries for you.
- **CloudWatch metrics**: numbers over time, identified by namespace, name and dimensions. The load balancer publishes request counts, status codes and `TargetResponseTime`; ECS publishes CPU and memory; RDS publishes CPU, connections and free storage. They arrive in one-minute (or longer) data points.
- **Statistics and percentiles.** Each data point summarizes many samples. *Average* response time hides the slow requests; **p99** is the time within which 99% of responses finished, so it shows what the slowest 1% of users experience.
- **Metric filters** turn logs into metrics: here, every log line with `level = "ERROR"` adds 1 to a custom metric `LearningAWS/ErrorLogLines`. That metric sees failures the load balancer never sees, such as a task crashing at startup.
- **Alarms** watch one metric. "Alarm if the statistic over a **period** crosses a **threshold** for N **evaluation periods**." They are in one of three states: `OK`, `ALARM`, or `INSUFFICIENT_DATA`. **Missing data** needs a decision: no requests in a minute means no 5xx data point, which is fine, but no storage data point would mean something is badly wrong.
- **SNS** (Simple Notification Service): a topic that fans a message out to subscribers. The alarms publish to it on entering `ALARM` and on returning to `OK`. An email subscriber must click a confirmation link before anything is delivered.
- **Two kinds of 5xx.** `HTTPCode_Target_5XX_Count` counts 5xx responses *from the app*. `HTTPCode_ELB_5XX_Count` counts 5xx the *load balancer* produced itself, typically 502 or 503 because no healthy task could take the request. The second kind never appears in the app's logs.

## The code

`git diff stage-03 stage-04 -- app/ infra/`:

| Change | Why |
|---|---|
| `app/main.py`: `JsonFormatter`, uvicorn's loggers routed through it | One JSON object per line, from the app and from uvicorn |
| `app/main.py`: `log_requests` middleware | One line per request with path, status, duration and trace id; tracebacks caught and logged as one event; `/health` skipped |
| `app/main.py`: `/error` | A reliable source of 500s for the experiments |
| Dockerfile: `--no-access-log` | The middleware's log line replaces uvicorn's plain-text access log |
| `_observability()` in the stack: metric filter | `ErrorLogLines`, counted from the logs |
| Six alarms → SNS topic | App 5xx, load balancer 5xx, p99 latency, unhealthy tasks, error log lines, database storage |
| `-c alarm_email=you@example.com` | Subscribes your email to the topic |
| Dashboard | Alarm status, then traffic and errors, latency, tasks, database |
| Three saved Logs Insights queries | Recent errors, latency by path, requests per task |
| Outputs `DashboardUrl`, `LogGroupName`, `AlarmTopicArn` | Shortcuts for the experiments |

The thresholds are chosen so that the experiments can trip them in a few minutes. For a real service, you would derive them from what users notice and what the service normally does.

## Deploy

As with stage 03's switches, pass the email on every deploy. Leaving it out removes the subscription:

```bash
cd infra
source .venv/bin/activate
CONTEXT="-c alarm_email=you@example.com"        # plus $DOMAIN from stage 03, if you use one
cdk deploy $CONTEXT
```

Click the link in the *AWS Notification - Subscription Confirmation* email. Then save the outputs:

```bash
URL=http://<the printed load balancer DNS name>
LOG_GROUP=<the printed LogGroupName>
```

Open the `DashboardUrl` output in a browser and keep it open during the experiments.

## Experiments

Metrics arrive in one-minute data points and alarms need several of them, so expect each experiment to take a few minutes before anything changes state.

**1. Logs as data.** In a second terminal, follow the logs live:

```bash
aws logs tail $LOG_GROUP --follow --format short
```

In the first, send some traffic:

```bash
for i in $(seq 30); do curl -s -o /dev/null $URL/notes; curl -s -o /dev/null "$URL/slow?seconds=0.3"; done
```

Then open CloudWatch → *Logs Insights*, select the log group, and run the saved query `LearningAWS/requests-per-task`. Does the load balancer split traffic evenly? Run `LearningAWS/latency-by-path` and compare `/slow` with `/notes`.

**2. Follow one request.** Get a trace id and find that request's log line:

```bash
curl -si $URL/notes | grep -i x-trace-id
```

In Logs Insights:

```
fields @timestamp, path, status, duration_ms, served_by
| filter trace_id = "Root=1-..."
```

**3. Break it on purpose.** Before starting, predict which of the six alarms will fire, and how many `ErrorLogLines` one failed request produces. Then mix failing and working requests for about four minutes:

```bash
end=$((SECONDS + 240))
while [ $SECONDS -lt $end ]; do
  curl -s -o /dev/null $URL/error
  curl -s -o /dev/null $URL/notes
  sleep 0.5
done
```

Watch the dashboard's alarm row and your inbox. Then run the saved query `LearningAWS/recent-errors` and read one traceback. After you stop, how long until the *OK* emails arrive?

**4. Slow, not broken.** Three clients requesting a three-second page, for about five minutes:

```bash
for client in 1 2 3; do
  ( end=$((SECONDS + 300)); while [ $SECONDS -lt $end ]; do curl -s -o /dev/null "$URL/slow?seconds=3"; done ) &
done
wait
```

Which alarm fires? Compare the p50, p90 and p99 lines on the dashboard: why are they so close together here, and when would they spread apart?

**5. A task disappears.** In the ECS console, stop one task while sending light traffic (experiment 1's loop). Watch *Tasks: healthy and unhealthy* on the dashboard. Does any alarm fire? Should one?

**6. A failure the load balancer cannot see** (optional, needs a deploy). Repeat stage 03's experiment 3: point `PGSSLROOTCERT` at the wrong bundle and deploy. While the new tasks fail and the circuit breaker rolls back, which graphs on the dashboard move, and which stay flat? Find the startup failure with `LearningAWS/recent-errors`. Put the line back and deploy again.

## Cost

CloudWatch bills per alarm per month, per dashboard (a few are free), per custom metric (the metric filter creates one), per GB of logs ingested and stored, and per GB scanned by Logs Insights queries. At this stack's volume, all of that is small, and part of it falls within the AWS free tier, but alarms and the dashboard bill per month while they exist. `cdk destroy` removes all of them.

## Clean up

```bash
cdk destroy $CONTEXT
```

The SNS topic and its subscription go with the stack; there is nothing to unsubscribe from.

## Check yourself

1. What does a JSON log line give you in Logs Insights that a plain-text line like `GET /notes 200 12ms` does not?
2. One request to `/error` adds how much to `HTTPCode_Target_5XX_Count`, and how much to `ErrorLogLines`? Why is the error-lines threshold twice the 5xx one?
3. Why do the 5xx alarms treat missing data as "not breaching", while the database storage alarm does not?
4. Why alarm on p99 response time rather than the average?
5. Stopping a task in experiment 5 did not fire an alarm. Was that right?
6. The app is down because every task fails its health check. Which alarms fire, and which data would you find in the app's logs?

<details>
<summary>Answers</summary>

1. Fields. You can filter on `status >= 500`, compute `pct(duration_ms, 99) by path`, or count `by served_by`, without writing a parsing pattern for every message format, and the fields keep their meaning when the message text changes.
2. One target 5xx; two error lines, because the middleware logs the traceback (`unhandled error`) and then the request line, both at ERROR. So 5 failed requests are 10 error lines, and the thresholds correspond. Metrics derived from logs count *log events*, not requests: know what your metric counts.
3. No data point in a minute without requests is normal: there is nothing to count. RDS reports free storage regularly whatever the traffic, so a missing data point means the metric (or the database) has gone away, which the default treatment (missing) surfaces as `INSUFFICIENT_DATA` instead of silently staying `OK`.
4. An average mixes many fast responses with a few slow ones and hides the slow ones. If 2% of requests take ten seconds, the average barely moves, but p99 jumps. The users who wait are the ones who complain.
5. Probably yes. ECS replaced the task within a minute or two and the other task carried the traffic, so users were not affected, and nobody had anything to do. An alarm that fires when nothing needs doing teaches people to ignore alarms. A task that keeps failing, or a service stuck below its desired count, would be worth an alarm (stage 05 looks at availability more closely).
6. `UnhealthyTasksAlarm` (targets failing health checks) and, once no target is healthy, `LoadBalancerErrorsAlarm` for the 502s and 503s the load balancer returns, or `AppServerErrorsAlarm` if it fails open and the app answers 5xx. The app logs show no line for each failing health check, because `/health` is not logged. Look for startup errors, or tracebacks from the code that `/health` depends on.

</details>

**Next:** stage 05 is about availability: running across two Availability Zones, a Multi-AZ database, and proving with traffic running that losing a task or a zone does not mean losing requests.
