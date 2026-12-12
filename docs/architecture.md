# Architecture

Status: running end to end on the first device. Collector, frame protocol, renderer, and device image are implemented; see [setup](setup.md).

## Parts

| Part | Runs on | Job |
|---|---|---|
| Collector (one per frontend) | server | Gathers metrics, does all computation, and publishes a small "frame" document |
| Frame protocol | network | Versioned, compact description of what to draw: a grid of widgets with values and states |
| Renderer | device | Fetches frames and draws them straight to the screen (DRM/KMS, falling back to fbdev). No browser and no compositor |
| Device profile | build time | Kernel, firmware, display size, input, and power settings for one device |
| Image builder | server | Combines a device profile with the shared minimal userland and the renderer |

## Why this split

- The device does the least possible work: fetch, draw, sleep. That keeps idle RAM and CPU near zero and lets weak hardware stay useful.
- Frontends are data, not device code. Adding a frontend means adding a collector, with no reflash.
- Devices are build profiles. Adding a device means adding a profile, with no frontend changes.
- The renderer draws a fixed set of widget types (text, value, bar, sparkline, status) and a fixed set of shape icons, and lays them out for the device's resolution. Frames name them; unknown icons are skipped.
- A device can show several frontends: `--url` repeats (up to four). Each is polled on its own `refresh`, keeps its own ETag and staleness, and its pages form a deck in the carousel. A frontend that is down marks only its own cards stale.

## Frame protocol

Specified in [frame-protocol.md](frame-protocol.md): JSON over a polled HTTP GET with an ETag, versioned, with explicit staleness.

## Renderer

[`renderer/odm-render.c`](../renderer/odm-render.c): one C file, libc only, plus `stb_truetype.h` (public domain), which is fetched and checksum-verified at build time rather than committed. It is cross-compiled with zig into a static binary (about 110 KB for armv7). It polls with `If-None-Match`, redraws only on new data or when the stale state changes, and sleeps in `poll()` in between. A command-mode panel is updated with `DRM_IOCTL_MODE_DIRTYFB`. The same binary renders a frame to a PPM file (`--in frame.json --out shot.ppm`), for layout tests on the workstation.

Display power and look are device policy, set at install time, not frame content, so frontends stay unaware of them. The renderer shows cards in a row: each frontend's pages in `--url` order, the device's own battery, a clock, then settings. A horizontal swipe moves one card; dots at the bottom show each card, colored by the worst state on it. Nothing moves on its own: the chosen card stays until the next swipe. A status bar on every card shows the time, date, Wi-Fi signal and battery charge; it is device data, read by the renderer, never by frontends. The clock costs one redraw a minute while the screen is lit and none while it is off. Wi-Fi comes from nl80211 (the interface with a `phy80211` link, then `NL80211_CMD_GET_STATION` for the signal), read only when a frame poll is due. Swipes wrap from the last card to the first. A tap on the dots strip opens an overview: a grid with one tile per card, giving its title, what is on it, and its worst state the way a widget shows it. A tap on a tile jumps there; any other touch, or 10 s without one, closes it. It is drawn only while open, so it adds no idle cost, and any card is two taps away however many there are. `--screen grid` renders it. The clock card is a classic digital clock in every theme: white seven-segment digits drawn as shapes (no extra font), 12-hour with AM/PM, and the full date under it, on black; its status bar drops the time and date it would repeat. It redraws once a minute, and new frames redraw it only when the carousel dots change, so it is the cheapest card to leave up. `--screen clock --clock EPOCH` renders it to a PPM. The settings card is drawn by the renderer itself, so frontends never see it. It is honest about power: every brightness level is colored by its measured cost. It also picks the theme. It saves to `/var/lib/odm-render/settings`, which overrides the command-line values. The battery card shows the device's own battery, which the renderer builds as a version 1 frame from the kernel's `power_supply` class: the gauge is the first `Battery` supply with `capacity`, the charger the supply with `constant_charge_voltage`. Its states follow the theme rules like any widget; a newly crit battery wakes the screen and colors the status bar charge, without switching cards. The supplies are read only when a frame poll is due anyway: every poll while its card is shown, otherwise once a minute, so it adds no wakeups. `--screen battery` renders it to a PPM, and `--power-supply DIR` points at a fixture tree (`renderer/fixtures/power_supply`). The charge cap itself is device policy, applied by `scripts/set_charge_limit.py`. Touch is read straight from evdev (first direct-touch device), and the renderer sleeps on it in the same `poll()`. A swipe must travel at least an eighth of the screen width and be mostly sideways; a touch that barely moves is a tap, which presses settings buttons and wakes a dark screen. `--screen settings` renders the screen to a PPM. `--brightness PCT` sets the backlight as a percent of `max_brightness`. `--theme dark|light|epaper|cyberpunk` picks the palette ([Theme](theme.md)). `--rotate 0|90|180|270` is device policy too (the profile's `rotate`): the renderer draws on a canvas of the turned size, turns it into the panel in 32-row bands as it presents (column-at-a-time cost 6× the CPU), and turns touch back the same way, so swipes are always sideways on screen. Margins follow the short side, and type follows the panel height so it stays the same physical size. In landscape, each card's title moves into the status bar. `--backlight-power RAW:MW,...` passes the device profile's measured power curve (`backlight_power`); the settings screen interpolates it and colors each 5 % step: green within noise (≤3 % over the darkest level), then yellow ≤10 %, amber ≤25 %, orange ≤60 %, red above. Without a curve the levels are uncolored.

The screen turns off on demand: a press of the power key, or "Turn off now" on the settings screen. That disables the CRTC and the backlight. It stays off until a touch, another power-key press, or a widget that newly turns `crit` (one already crit when the screen went off does not, so a standing fault can't keep it on). There is no schedule, so no timer runs while the screen is off. The renderer grabs the power key (`EVIOCGRAB`) so the press never reaches elogind, whose default is to power the device off; while the renderer is not running, the key keeps the system's default behavior.

Text size is device policy too: `--min-cap PX`, from the profile's `panel`, sets the smallest readable text. The renderer makes text as big as it can while the frame fits on one screen, then falls back to pages, each one card in the swipe row ([theme](theme.md#type)). Paging has no timer.

The renderer runs as the unprivileged user `odm`, in groups `video` (DRM, fbdev, and backlight through a udev rule) and `tty`, with one ambient capability, `CAP_SYS_TTY_CONFIG`, for `KDSETMODE`.

All colors, fonts, and readability rules are in the [theme](theme.md), which `scripts/check_theme.py` enforces.

Decided: C instead of Zig (2026-11-27). Zig is used only as the cross compiler.

## Open questions

- Base system: reuse postmarketOS kernel and firmware with a minimal userland, or build fully custom with Buildroot. Decide by measuring idle RAM on the device.
- Battery: whether the kernel can cap charging on each device.
