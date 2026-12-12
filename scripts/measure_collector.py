#!/usr/bin/env python3
"""Measure a collector's server-side cost: RSS, CPU per request, frame size.

Starts the collector, polls it like a device would, and prints JSON. Run on
the server:  python3 scripts/measure_collector.py --config local/ai-homelab.json
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def proc_stat(pid):
    with open("/proc/%d/stat" % pid) as f:
        fields = f.read().rsplit(")", 1)[1].split()
    ticks = os.sysconf("SC_CLK_TCK")
    utime, stime = int(fields[11]), int(fields[12])
    with open("/proc/%d/status" % pid) as f:
        rss = next(int(l.split()[1]) for l in f if l.startswith("VmRSS:"))
    return (utime + stime) / ticks, rss


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", required=True)
    ap.add_argument("--collector", default=os.path.join(ROOT, "frontends/ai-homelab/collector.py"))
    ap.add_argument("--polls", type=int, default=24)
    ap.add_argument("--idle", type=int, default=30, help="seconds idle with no client")
    args = ap.parse_args()
    cfg = json.load(open(args.config))
    url = "http://%s:%d/frame" % (cfg.get("bind", "127.0.0.1"), int(cfg.get("port", 8792)))
    refresh = int(cfg.get("refresh", 5))

    p = subprocess.Popen([sys.executable, args.collector, "--config", args.config])
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(url, timeout=1).read()
                break
            except OSError:
                time.sleep(0.1)
        cpu0, rss0 = proc_stat(p.pid)
        time.sleep(args.idle)
        cpu1, _ = proc_stat(p.pid)
        etag, sizes, latencies, not_modified = None, [], [], 0
        for _ in range(args.polls):
            req = urllib.request.Request(url, headers={"If-None-Match": etag} if etag else {})
            t = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    sizes.append(len(r.read()))
                    etag = r.headers["ETag"]
            except urllib.error.HTTPError as e:
                if e.code != 304:
                    raise
                not_modified += 1
            latencies.append(time.monotonic() - t)
            time.sleep(refresh)
        cpu2, rss2 = proc_stat(p.pid)
    finally:
        p.terminate()
        p.wait()
    latencies.sort()
    print(json.dumps({
        "rss_kb_start": rss0,
        "rss_kb_end": rss2,
        "idle_seconds": args.idle,
        "idle_cpu_seconds": round(cpu1 - cpu0, 3),
        "polls": args.polls,
        "poll_interval_s": refresh,
        "cpu_ms_per_poll": round(1000 * (cpu2 - cpu1) / args.polls, 2),
        "frame_bytes_max": max(sizes) if sizes else None,
        "responses_304": not_modified,
        "latency_ms_p50": round(1000 * latencies[len(latencies) // 2], 1),
        "latency_ms_max": round(1000 * latencies[-1], 1),
    }, indent=1))


if __name__ == "__main__":
    main()
