# Old-Device Monitor Linux

A barebones Linux that turns old Android devices into dedicated monitoring displays. One native renderer runs on every device; each monitoring frontend is a server-side collector. First device: OnePlus One (`oneplus-bacon`). First frontend: local-AI health on a homelab.

This repository is intended to be published on GitHub. See [docs/public-release.md](docs/public-release.md) before committing anything.

## Rules

1. Barebones Linux: ship only what the display needs. Every package, service, and daemon must have a reason to exist.
2. Barebones resource consumption on the devices and on the server. Prefer designs that idle near zero.
3. Resource management and optimization are a priority. Measure RAM, CPU, and power before and after each change, and keep the numbers in `docs/measurements/`.
4. After each milestone, hold a retrospective that keeps this project current:
   - Move deterministic, repeatable steps into Python scripts under `scripts/`.
   - Structure documentation for Progressive Disclosure: this file stays short, details live in linked docs, and actionable procedures live in skills under `skills/`.
   - Remove unused or stale content.
5. Keep devices and frontends independent. A new frontend must not require changes on the device; a new device must not require changes to any frontend.
6. Never commit site-specific data: hostnames, IPs, serial numbers, tokens, or Wi-Fi credentials. These live in `local/`, which is git-ignored.

## Map

- [Architecture](docs/architecture.md): renderer, frame protocol, collectors, and device profiles.
- [Theme](docs/theme.md): the colors, font, and readability rules every screen follows.
- [Setup](docs/setup.md): build, flash, provision, install, and measure, one script per step.
- [Devices](devices/): one directory per supported device.
- [Frontends](frontends/): one directory per monitoring frontend.
- [Public release](docs/public-release.md): what may and may not be published.

## Decisions

- Native renderer instead of a web UI, for resource use (2026-11-27).
- Devices may be bootloader-unlocked and wiped; approved for the OnePlus One on 2026-11-27.
- A custom-built Linux is acceptable if it fits the rules better than an existing distro.
