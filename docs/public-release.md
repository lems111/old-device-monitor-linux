# Public release

The repository is meant to be published on GitHub. It is not published yet.

## May be published

- Source code, device profiles, frontend collectors, and docs.
- Measurements, with site-specific values replaced by placeholders.

## Must not be published

- Hostnames, IP addresses, MAC addresses, and device serial numbers.
- Tokens, API keys, passwords, and Wi-Fi credentials.
- Anything under `local/`.

## Before publishing

- License: MIT ([LICENSE](../LICENSE)), chosen 2026-11-27. `stb_truetype.h` is public domain and is fetched at build time, not committed.
- Run `scripts/check_public.py`. It scans the working tree and the full git history for private IPs, MAC addresses, any value found in `local/`, and binary or firmware files, and it exits non-zero on any hit. Firmware blobs must be fetched at build time instead of committed. The one binary exception is `docs/screenshots/*.png`: each must match, pixel for pixel, what `scripts/screenshots.py` renders from the fixtures, so no live data can reach an image.
