# Calculator card, 2026-12-14

Change: a fourth frontend, `frontends/calculator`, a pocket calculator whose keys are `tap` widgets; the collector keeps the sum. The device now polls four frame URLs (the renderer's maximum). No renderer change; the binary was rebuilt from the same source.

## Device (OnePlus One, `scripts/measure_device.py`, 60 s, on battery)

| Metric | Before (3 frontends, 2026-12-13) | After (4 frontends) |
|---|---|---|
| RAM used | 386 MB | 387 MB |
| User-space anonymous memory | 17 MB | 17 MB |
| `odm-render` RSS | 9060 KB | 9000 KB |
| CPU busy | 0.6 % | 0.7 % |
| Power from battery | 1031 mW | 1044 mW |
| Binary size | 172340 B | 172340 B |

The calculator frame has `refresh` 3600 s, so it adds one `304` poll an hour; a key press adds one tap request and one frame fetch. CPU and power differences are within run-to-run noise at this level (about 1 %).

## Collector (server, `scripts/measure_collector.py`, 5 s polls, 24 polls after 20 s idle)

| Metric | Value |
|---|---|
| RSS | 22.0 MB (15 MB cgroup memory under systemd) |
| CPU with no client | 0.00 s |
| CPU per poll | 0.42 ms |
| Frame size | 1358 B |
| `304` responses | 23 of 24 |
| Latency p50 / max | 0.7 / 1.2 ms |
| Key press (tap + frame), 70 presses, p50 / max | 0.4 / 94 ms |
