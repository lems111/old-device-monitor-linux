# Old-Device Monitor Linux

Turn an old Android phone into a dedicated, always-on status display. The phone runs a barebones Linux (postmarketOS) and a single 170 KB static C program that draws dashboards. All data gathering happens on a server, in small collectors that publish a JSON "frame".

![AI homelab dashboard on a OnePlus One](docs/screenshots/ai-homelab.png)

## Screens

| | |
|---|---|
| ![Weather with an active alert](docs/screenshots/weather.png) | ![Six-day forecast](docs/screenshots/weather-forecast.png) |
| Weather: NWS alert, now, next 24 h | Forecast, humidity, sunrise and sunset |
| ![Overview of every card](docs/screenshots/overview.png) | ![Device battery](docs/screenshots/battery.png) |
| Overview: tap the dots, then a tile | The phone's own battery, charge-capped at 4.0 V |
| ![Clock](docs/screenshots/clock.png) | ![Settings](docs/screenshots/settings.png) |
| Clock: the cheapest card to leave up | Brightness colored by measured power cost |

Themes: cyberpunk (above), dark, light, and e-paper (state shown by shape, not hue).

| | | |
|---|---|---|
| ![Dark](docs/screenshots/theme-dark.png) | ![Light](docs/screenshots/theme-light.png) | ![E-paper](docs/screenshots/theme-epaper.png) |

Swipe between cards; nothing moves on its own. A new critical value colors its dot and wakes a dark screen. The screenshots are rendered from the repository's fixtures by `scripts/screenshots.py`, with the same code and fonts the phone uses.

## Why

- **Small.** On a OnePlus One the renderer uses about 9 MB of RAM and about 1 % of one core, and sleeps in `poll()` between frames. The panel's backlight is the only real power cost ([measurements](docs/measurements/)).
- **No web stack.** No browser, no X or Wayland: the renderer writes straight to DRM and reads touch from evdev.
- **Devices only draw.** Collectors decide what a value means (`ok`, `warn`, `crit`); the renderer maps that to the theme. A new dashboard is a new collector, with no reflash.

## How it works

```
server                                     device
collector (one per dashboard) --HTTP-->    odm-render: polls each frame URL,
  GET /frame, JSON, ETag/304               lays out widgets, draws to DRM
```

- [Architecture](docs/architecture.md): renderer, collectors, and device profiles.
- [Frame protocol](docs/frame-protocol.md): the JSON a collector serves. Start here to write a dashboard.
- [Theme](docs/theme.md): colors, type sizes, and the readability checks.

## Devices and dashboards

| Device | Status |
|---|---|
| [OnePlus One (`oneplus-bacon`)](devices/oneplus-bacon/) | Running |

| Dashboard | Shows |
|---|---|
| [AI homelab](frontends/ai-homelab/) | AMD GPUs, the local LLM proxy, host memory and disk |
| [Weather](frontends/weather/) | Open-Meteo forecast and US NWS alerts, no API key |
| [Keymap](frontends/keymap/) | A macropad keymap on one card, with a tap-to-load profile picker |
| [Calculator](frontends/calculator/) | A common pocket calculator; every key is a tap |

## Get started

Every step is a script, run from a workstation or the server. Nothing is typed on the phone. See [Setup](docs/setup.md). The phone must be bootloader-unlocked, and flashing wipes it.

Site-specific values (addresses, Wi-Fi, location, tokens) live in the git-ignored `local/` directory. Each frontend ships a `config.example.json`.

## License

[MIT](LICENSE)
