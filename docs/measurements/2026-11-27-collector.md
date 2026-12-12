# Collector measurement: ai-homelab, 2026-11-27

Command (on the server): `python3 scripts/measure_collector.py --config local/ai-homelab.json`

Setup: collector v1, Python 3.12 stdlib, loopback, 5 s refresh, 24 polls after 30 s with no client. Server: <SERVER_CPU>, 2 GPUs, one of them in an SMU fault state during the run.

| Metric | Value |
|---|---|
| RSS | 24.1 MB, unchanged across the run |
| CPU with no client (30 s) | 0.00 s |
| CPU per poll | 2.9 ms (about 0.06 % of one core at 5 s polling) |
| Frame size | 1567 bytes |
| `304` responses | 0 of 24. The sparkline adds a point every sample, so the content changes every poll. |
| Latency p50 / max | 12 ms / 34 ms (includes two authenticated calls to the LLM proxy) |
| Kernel SMU errors added on the faulted GPU | 1 (the collector backs off from sensor reads on that card for 5 minutes) |

Notes:

- Sampling is lazy: nothing runs between polls, so idle cost is zero.
- RSS is mostly the Python interpreter. Rewrite the collector in C only if 24 MB matters on the server, which it does not today.
