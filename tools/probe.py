#!/usr/bin/env python3
"""Send steady traffic to a URL and report what users would have seen.

    python3 tools/probe.py $URL/notes                 # 5 requests/s for 2 minutes
    python3 tools/probe.py $URL/notes --rate 10 --duration 600

Prints one line per second (successes, failures, which tasks answered), then a
summary: success rate, failures by kind, the longest stretch of time in which
requests failed, and latency percentiles. Stop early with Ctrl-C; the summary
still prints.

Standard library only, so it runs with any Python 3.9+ without installing anything.
"""

import argparse
import json
import statistics
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor


def send(url, timeout):
    """One request. Returns (ok, kind, latency_seconds, served_by)."""
    started = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            body = response.read()
            served_by = ""
            try:
                served_by = json.loads(body).get("served_by", "")
            except (ValueError, AttributeError):
                pass
            return True, str(response.status), time.monotonic() - started, served_by
    except urllib.error.HTTPError as error:
        return False, f"HTTP {error.code}", time.monotonic() - started, ""
    except urllib.error.URLError as error:
        return False, f"connection: {error.reason}", time.monotonic() - started, ""
    except TimeoutError:
        return False, "timeout", time.monotonic() - started, ""
    except OSError as error:
        return False, f"network: {error}", time.monotonic() - started, ""


def percentile(values, fraction):
    ordered = sorted(values)
    index = min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))
    return ordered[index]


def longest_failure_window(results):
    """The longest time between the first and last failure of a run of
    consecutive failures (by send time), and how many requests it held."""
    best_seconds, best_count = 0.0, 0
    run_start, run_count = None, 0
    for sent_at, ok, *_ in sorted(results):
        if ok:
            run_start, run_count = None, 0
            continue
        if run_start is None:
            run_start = sent_at
        run_count += 1
        if run_count > best_count:
            best_seconds, best_count = sent_at - run_start, run_count
    return best_seconds, best_count


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--rate", type=float, default=5, help="requests per second (default 5)")
    parser.add_argument("--duration", type=float, default=120, help="seconds (default 120)")
    parser.add_argument("--timeout", type=float, default=5, help="per request, seconds (default 5)")
    args = parser.parse_args()

    results = []  # (sent_at, ok, kind, latency, served_by), sent_at relative to start
    lock = threading.Lock()
    start = time.monotonic()

    def record(sent_at):
        ok, kind, latency, served_by = send(args.url, args.timeout)
        with lock:
            results.append((sent_at, ok, kind, latency, served_by))

    def report_second(second):
        with lock:
            in_second = [r for r in results if second <= r[0] < second + 1]
        ok = sum(1 for r in in_second if r[1])
        failed = len(in_second) - ok
        tasks = sorted({r[4][:6] for r in in_second if r[4]})
        marker = "  <-- FAILURES" if failed else ""
        print(f"{second:5d}s  {ok:3d} ok  {failed:3d} failed  tasks: {','.join(tasks)}{marker}", flush=True)

    interval = 1 / args.rate
    total = int(args.duration * args.rate)
    reported_up_to = 0
    print(f"probing {args.url} at {args.rate:g}/s for {args.duration:g}s (Ctrl-C to stop early)")
    with ThreadPoolExecutor(max_workers=max(8, int(args.rate * args.timeout) + 4)) as pool:
        try:
            for n in range(total):
                target = start + n * interval
                delay = target - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                pool.submit(record, target - start)
                # Report each second once its requests have had time to finish.
                elapsed = time.monotonic() - start
                while reported_up_to + 1 + args.timeout <= elapsed:
                    report_second(reported_up_to)
                    reported_up_to += 1
        except KeyboardInterrupt:
            print("\nstopping: waiting for requests in flight ...")
    end = max((r[0] for r in results), default=0)
    while reported_up_to <= end:
        report_second(reported_up_to)
        reported_up_to += 1

    ok_results = [r for r in results if r[1]]
    failures = Counter(r[2] for r in results if not r[1])
    print("\n--- summary")
    print(f"requests: {len(results)}, succeeded: {len(ok_results)} "
          f"({100 * len(ok_results) / max(1, len(results)):.2f}%)")
    for kind, count in failures.most_common():
        print(f"  failed with {kind}: {count}")
    window, count = longest_failure_window(results)
    if count:
        print(f"longest run of failures: {count} requests over {window:.1f}s")
    if ok_results:
        latencies = [r[3] * 1000 for r in ok_results]
        print(f"latency of successes (ms): p50 {statistics.median(latencies):.0f}, "
              f"p99 {percentile(latencies, 0.99):.0f}, max {max(latencies):.0f}")
    tasks = Counter(r[4] for r in ok_results if r[4])
    if tasks:
        print("answered by: " + ", ".join(f"{task[:12]} {n}" for task, n in tasks.most_common()))


if __name__ == "__main__":
    main()
