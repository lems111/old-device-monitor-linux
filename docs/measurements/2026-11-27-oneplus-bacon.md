# Device measurement: oneplus-bacon, 2026-11-27

Command (from the workstation): `python3 scripts/measure_device.py oneplus-bacon --host <DEVICE_IP> --seconds 60 --label "..."`

Setup: postmarketOS edge, console UI, OpenRC, kernel 6.16, Wi-Fi on 5 GHz, USB attached but charger input switched to high impedance for the window, so the phone ran from its battery. The display was on the text console at backlight 80; no renderer yet. Each run is idle, with only the measuring SSH session.

| Metric | Stock image | After `scripts/trim_device.py` |
|---|---|---|
| Uptime at start | 4417 s | 363 s |
| RAM used (total - free - buffers - cache) | not captured¹ | 301 MB of 2894 MB |
| of which CMA in use (display, GPU, firmware) | not captured | 192 MB |
| User-space anonymous memory | not captured | 7 MB |
| RAM used (total - available)¹ | 796 MB | 721 MB |
| CPU busy, 60 s | 5.8 % | 0.2 % |
| Power from battery, mean of 30 samples | 1246 mW | 1028–1134 mW (two runs) |
| Processes | 33 | 27 |

With the renderer running (cold boot, DRM path, dashboard on screen, collector sending a changed frame every 5 s):

| Metric | Value |
|---|---|
| RAM used (total - free - buffers - cache) | 300 MB, CMA 192 MB of it |
| User-space anonymous memory | 16 MB |
| `odm-render` RSS | 8.6 MB, of which 8.3 MB is the 1080×1920 canvas |
| CPU busy, 120 s | 0.4 % |
| Power from battery, mean of 59 samples | 987 mW |
| Binary size, static armv7 | 109 KB |

Backlight sweep, renderer running, 40 s per level (`max_brightness` 255):

| Backlight | 0 | 10 | 40 | 80 | 160 | 255 |
|---|---|---|---|---|---|---|
| Power, mW | 978 | 975 | 981 | 975 | 1046 | 2250 |

Finer sweep, 35 s per level (a repeat of 80 at the end read 992 mW, so noise is about ±10 mW):

| Backlight | 80 | 110 | 130 | 150 | 170 | 190 | 210 | 230 | 255 |
|---|---|---|---|---|---|---|---|---|---|
| Power, mW | 991 | 999 | 1016 | 1041 | 1085 | 1165 | 1308 | 1566 | 2261 |

Up to 110, power is within noise of backlight 0. The profile stores this sweep as `backlight_power`, and the settings screen colors each brightness step by it (5–50 % of 255 is within noise).

Panel off (`--off` window: CRTC disabled, backlight 0): 772 mW and 0.2 % CPU over 60 s. That is 212 mW (22 %) less than on at backlight 80. The remaining power is the SoC, Wi-Fi and the regulators.

## Settings screen and touch

The renderer now holds the touchscreen open and sleeps in `poll()` on it, with no periodic wakeups. Same backlight (raw 79), 90 s each:

| | Before | After |
|---|---|---|
| Panel on, power | 994 mW | 990 mW |
| Panel on, CPU busy | 0.3 % | 0.4 % |
| Panel off, touch armed for wake | 772 mW | 773 mW |
| odm-render RSS | 8736 KB | 8748 KB |
| Binary (armv7, static) | 126 KB | 127 KB |

Every difference is within noise; touch costs nothing measurable.

Haptics (a 40 ms buzz when a press reaches 0.6 s) add one more open input device and a timer that runs only while a finger is down: 981 mW and 0.4 % CPU over 90 s, RSS 8748 KB, binary 127 KB. No change.

## Readable text size and pages (2026-11-28)

Text is now sized for 60 cm (`--min-cap 45`), the dashboard uses the biggest size that fits, and it falls back to two pages that a tap flips. Same backlight (31 %), live frame, 90 s each, battery power:

| | Previous binary | New binary |
|---|---|---|
| Power | 1048 mW | 1073 mW, then 1047 mW on a second run |
| CPU busy | 0.2 % | 0.5 %, then 0.4 % |
| odm-render RSS | n/a | 9032 KB, then 8788 KB |
| Binary (armv7, static) | 132 KB | 132 KB |

The two new-binary runs differ by 26 mW with nothing changed, so the difference from the previous binary is within noise. Renderer CPU time: 0.67 s over 120 s with no touch, and 0.67 s over 75 s that included a page flip and the return to page 1. A flip took 0.06 s. The return-to-page-1 timer exists only while page 2 is showing.

Pixel color: renderer stopped, backlight raw 79, a full-screen solid fill written to `/dev/fb0` and read back. Each run lasted 45–50 s.

| Fill | Power |
|---|---|
| Black | 987, 980, 980 mW |
| White | 993, 992, 990 mW |
| Red / green / blue | 991 / 993 / 1001 mW |

The panel is an LCD: the backlight lights every pixel whatever its color, and the liquid crystal only filters that light. An all-black screen saves about 10 mW (1 %) compared with all-white. The real UI is mostly dark already, so a different color palette cannot save a measurable amount.

Drawing costs no measurable power over the console at the same backlight. The renderer survived a 45 s collector outage without restarting.

¹ The first run used `MemTotal - MemAvailable`. That overstates use on this kernel by about 420 MB, because MemAvailable excludes the CMA pool and the watermark reserves. The script now reports allocated memory instead; the old metric is kept here only to compare the two runs.

What the trim changed:

- `plymouthd`, the boot splash, never exited on the console UI. It was the main CPU cost (about 5 % of a core) and held the display. It is now ended by `/etc/local.d/odm.start`.
- `sleep-inhibitor` (15 MB, Python) is removed from the runlevels. It only matters for suspend, which the display does not use.
- `haveged` is removed from the runlevels. The kernel's jitter entropy source already provides a full pool (256 bits at boot).

Notes:

- About 64 % of the allocated RAM is the kernel's CMA pool for display and GPU buffers, not processes. The largest process is NetworkManager at 11 MB.
- Power is dominated by the panel. The renderer, and dimming or blanking the panel when nothing changes, are the next levers.
- The 5 GHz network was invisible until the Wi-Fi regulatory country was set (`cfg80211 ieee80211_regdom`, via `scripts/provision_wifi.py`). The phone then fell back to 2.4 GHz on boot and stayed there.

## Collector on the server, same day

Installed as a systemd user service by `scripts/install_collector.py ai-homelab`, capped at 64 MB and 10 % CPU.

| Metric | Value |
|---|---|
| RSS | 24 MB |
| cgroup memory | 12 MB |
| CPU with no client, 60 s | 2 ms |

## Themes; screen-off schedule removed (2026-11-28)

The nightly off window was removed: the screen turns off on demand (power key or "Turn off now") and stays off until a touch, the power key, or a new crit. No timer runs while off. Added `--theme dark|light|epaper`, also selectable in settings.

Power per theme, 31 % backlight, live dashboard, 90 s each from battery (`measure_device.py`), run in this order:

| Theme | Power | CPU busy | odm-render RSS |
|---|---|---|---|
| dark | 1030 mW | 0.5 % | 8940 KB |
| light | 991 mW | 0.4 % | 8772 KB |
| epaper | 987 mW | 0.3 % | 8828 KB |
| dark (repeat) | 984 mW | 0.4 % | 8816 KB |

The two dark runs differ by 46 mW, more than the gap between themes, so the theme makes no measurable difference on this LCD, as the full-screen black/white test predicted. Binary: 126012 bytes (unchanged within a few hundred bytes).

## Battery screen and 4.0 V charge cap (2026-11-29)

Before: bq24196 charge voltage 4.208 V, gauge at 100 %, 28.4 °C, 1941 of 3000 mAh design (65 %), 1562 cycles, USB input limited to 500 mA. `scripts/set_charge_limit.py` set 4.000 V (boot script `/etc/local.d/odm-charge.start`, previous value kept in `/etc/odm-charge.default`).

| Metric | Value |
|---|---|
| Power from battery, backlight 153, dashboard, 90 s | 1040 mW (profile curve at raw 150: 1041 mW) |
| CPU busy, 90 s | 0.4 % |
| Renderer CPU time, 120 s, no touch | 0.80 s (0.67 s before) |
| odm-render RSS | 9056 KB (8788–9032 KB before) |
| Binary | 131900 bytes (+5.9 KB) |

No measurable power change. The extra CPU is the once-a-minute sysfs read.

## 2026-11-29: Card carousel and status bar

Swipes move between cards (dashboard pages, battery, settings). A status bar shows the time, date, Wi-Fi and battery. The long press, the haptics, the one-minute return to page 1 and the jump to the battery screen are removed. The new cost is one redraw a minute for the clock while the screen is lit, plus one nl80211 query per frame poll.

| Metric | Value |
|---|---|
| CPU busy over 120 s | 0.4 % |
| Power from battery, backlight 153 | 1028 mW, mean of 60 samples (1040 mW before) |
| Renderer CPU time, 120 s, no touch | 0.83 s (0.80 s before) |
| odm-render RSS | 9204 KB (9056 KB before) |
| Binary | 141580 bytes (+9.7 KB) |

No measurable power change.

## 2026-12-12: Landscape, cyberpunk theme, both GPUs on one card

Same idle setup as the carousel run. The collector now sends `cols` 6, with the GPUs side by side, so both are on the first card. Renderer CPU comes from `/proc/<pid>/stat` (utime+stime) over 120 s. Both A/B runs used the same new binary, back to back, while GPU1 was busy, so the frame changed on every 5 s poll.

| Run | Renderer CPU / 120 s | Renderer RSS | Power from battery | Binary |
|---|---|---|---|---|
| Carousel baseline (2026-11-30, quieter load) | 0.83 s | 9204 KB | 1028 mW | 141580 B |
| Landscape, column-at-a-time turn | 4.89 s | 8964 KB | 1029 mW | 144884 B |
| Landscape, 32-row band turn | 2.13 s | 8940 KB | not taken | 145180 B |
| A/B, same load: portrait, dark | 0.95 s | — | — | 145180 B |
| A/B, same load: landscape, cyberpunk | 1.63 s | — | — | 145180 B |

Findings:

- Reading one canvas column per panel row missed the cache on every pixel. Banding cut the renderer's CPU by 2.3×. The quarter turn still costs about 0.7 s per 120 s (about 16 MB of extra memory traffic per redraw), roughly 0.15 % of one core.
- The theme costs nothing measurable: on the phone, 5 renders take the same time in dark and cyberpunk, with or without rotation.
- Power is unchanged within noise (1029 mW against 1028 mW); the backlight dominates.

## 2026-12-12: Clock card

The clock card is a fixed white-on-black face with seven-segment digits drawn as shapes (no new font). It redraws once a minute, and new frames redraw it only when the carousel dots change. Renderer CPU from `/proc/<pid>/stat` over 120 s, landscape, with the dashboard busy:

| Card shown | Renderer CPU / 120 s | Renderer RSS | Binary |
|---|---|---|---|
| Dashboard (landscape, cyberpunk) | 1.63 s | 8940 KB | 145180 B |
| Clock | 0.21 s | 9052 KB | 148828 B |

## 2026-12-12: Overview grid and wrap-around

Tapping the dots opens a grid of the cards; swipes wrap at the ends. The grid is drawn only while it is open (it closes after 10 s), so idle cost is unchanged.

| Card shown | Renderer CPU / 120 s | Renderer RSS | Binary |
|---|---|---|---|
| Dashboard page 1 (landscape, cyberpunk) | 1.74 s | 9148 KB | 154740 B |

## 2026-12-12: Weather frontend and icons

The renderer now polls one URL per frontend (here two: AI homelab every 5 s, weather every 120 s) and draws shape icons. Renderer CPU from `/proc/<pid>/stat` over 120 s, landscape, cyberpunk, 8 cards:

| Card shown | Renderer CPU / 120 s | Renderer RSS | Binary |
|---|---|---|---|
| Dashboard page 1, before (one URL) | 1.74 s | 9148 KB | 154740 B |
| AI homelab page 2 (two URLs, icons) | 1.38 s | 9184 KB | 170540 B |
| Weather page 2 | 0.38 s | 9144 KB | 170540 B |

Weather collector on the server: 25 MB RSS (13 MB cgroup), 1.45 KB frame, about 40 ms CPU per upstream fetch (one per 10 min while polled), ETag/304 in between.

Findings:

- The second frontend adds no measurable renderer cost: off its card, a new frame is only measured for the dots.
- Icons add 15.8 KB to the binary and no RAM.
