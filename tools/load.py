#!/usr/bin/env python3
"""A small load generator: a number of simulated clients that each send a
request, wait for the answer, and send the next one.

    python3 tools/load.py "$URL/work?ms=100" --stages 60:2,120:10,180:30,60:2

--stages is a list of seconds:clients. The example runs 2 clients for a minute,
ramps to 10 for two minutes, to 30 for three, and back to 2. Every
--report-every seconds (default 10) it prints the clients, the throughput
achieved, the share of failures, latency percentiles and how many different
tasks answered. Ctrl-C stops early and prints the summary.

This is a *closed-loop* load test: each client waits for its answer before
sending again, so when the service slows down, the load it receives drops too
(throughput = clients / latency, Little's law). Real users arrive whether or
not the service is slow; tools/probe.py sends at a fixed rate and behaves more
like them. Standard library only. A laptop running this tops out at a few
hundred requests per second; for more, use a dedicated tool such as k6 or Locust.
"""

import argparse
import json
import statistics
import threading
import time
import urllib.error
import urllib.request
from collections import Counter


def parse_stages(text):
    stages = []
    for part in text.split(","):
        seconds, clients = part.split(":")
        stages.append((float(seconds), int(clients)))
    return stages


def send(url, timeout):
    """One request. Returns (ok, latency_seconds, served_by or failure kind)."""
    started = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            body = response.read()
            try:
                served_by = json.loads(body).get("served_by", "")
            except (ValueError, AttributeError):
                served_by = ""
            return True, time.monotonic() - started, served_by
    except urllib.error.HTTPError as error:
        return False, time.monotonic() - started, f"HTTP {error.code}"
    except urllib.error.URLError as error:
        return False, time.monotonic() - started, f"connection: {error.reason}"
    except (TimeoutError, OSError) as error:
        return False, time.monotonic() - started, f"network: {type(error).__name__}"


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))]


def describe(results, seconds):
    """One line about a list of (finished_at, ok, latency, served_by)."""
    if not results:
        return "no responses"
    ok = [r for r in results if r[1]]
    failed_share = 100 * (len(results) - len(ok)) / len(results)
    line = f"{len(results) / seconds:7.1f} req/s  {failed_share:5.1f}% failed"
    if ok:
        latencies = [r[2] * 1000 for r in ok]
        line += (f"  latency ms p50 {statistics.median(latencies):6.0f}"
                 f" p99 {percentile(latencies, 0.99):6.0f}")
    tasks = {r[3] for r in ok if r[3]}
    return line + f"  tasks {len(tasks)}"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--stages", default="60:2,120:10,60:2",
                        help="seconds:clients,... (default 60:2,120:10,60:2)")
    parser.add_argument("--timeout", type=float, default=10, help="per request, seconds (default 10)")
    parser.add_argument("--report-every", type=float, default=10, help="seconds (default 10)")
    args = parser.parse_args()

    stages = parse_stages(args.stages)
    max_clients = max(clients for _, clients in stages)
    results = []
    lock = threading.Lock()
    active = {"clients": 0}
    stop = threading.Event()

    def client(index):
        # A client sends only while its index is below the current stage's count.
        while not stop.is_set():
            if index >= active["clients"]:
                time.sleep(0.05)
                continue
            ok, latency, served_by = send(args.url, args.timeout)
            with lock:
                results.append((time.monotonic(), ok, latency, served_by))

    threads = [threading.Thread(target=client, args=(i,), daemon=True) for i in range(max_clients)]
    for thread in threads:
        thread.start()

    start = time.monotonic()
    last_report = start
    reported = 0
    print(f"load on {args.url}: stages {args.stages} (Ctrl-C to stop early)")
    try:
        for seconds, clients in stages:
            active["clients"] = clients
            stage_end = time.monotonic() + seconds
            while time.monotonic() < stage_end:
                time.sleep(min(0.5, max(0, stage_end - time.monotonic())))
                now = time.monotonic()
                if now - last_report >= args.report_every:
                    with lock:
                        window = results[reported:]
                        reported = len(results)
                    print(f"{now - start:6.0f}s  {clients:3d} clients  {describe(window, now - last_report)}",
                          flush=True)
                    last_report = now
    except KeyboardInterrupt:
        print("\nstopping")
    stop.set()
    elapsed = time.monotonic() - start
    with lock:
        everything = list(results)
    print("\n--- summary")
    print(f"{len(everything)} requests in {elapsed:.0f}s: {describe(everything, elapsed)}")
    failures = Counter(r[3] for r in everything if not r[1])
    for kind, count in failures.most_common():
        print(f"  failed with {kind}: {count}")


if __name__ == "__main__":
    main()
