# Keymap card with profile picker, 2026-12-13

Change: the keymap frontend went from a two-page cheat sheet (one `text` card per key) to one page of `key` widgets (12-column grid), a knob row, and a tappable profile row. The renderer gained the `key` widget type, `tap` ids, and up to 12 columns. An agent on the computer with the pad long-polls the collector.

## Device (OnePlus One, `scripts/measure_device.py`, 60 s, on battery)

| Metric | Before | After |
|---|---|---|
| RAM used | 389 MB | 386 MB |
| User-space anonymous memory | 17 MB | 17 MB |
| `odm-render` RSS | 9172 KB | 9060 KB |
| CPU busy | 0.3 % | 0.6 % |
| Power from battery | 1027 mW | 1031 mW |
| Binary size | 172204 B | 172340 B |

The keymap frame's `refresh` dropped from 3600 s to 60 s so the picker's agent status stays current; those polls get `304`. The CPU difference is within run-to-run noise at this level, and power is unchanged within 0.4 %.

## Collector (server, `scripts/measure_collector.py`, loopback, 2 s polls, 24 polls after 20 s idle)

| Metric | Before (static sheet) | After (profiles + picker) |
|---|---|---|
| RSS | 21.3 MB | 21.9 MB |
| CPU with no client | 0.00 s | 0.00 s |
| CPU per poll | 0.42 ms | 0.42 ms |
| Frame size | 1289 B | 1435 B |
| `304` responses | 23 of 24 | 23 of 24 |
| Latency p50 / max | 0.7 / 0.8 ms | 0.9 / 1.1 ms |

## Agent (macOS, launchd, Python 3.9)

| Metric | Value |
|---|---|
| RSS | 20 MB |
| CPU while idle | about 0.02 s per minute (one long poll and a HID read every 50 s) |
| Load (backup, write 25 keycodes, read back) | about 1 s, both directions, `VERIFY OK` |
