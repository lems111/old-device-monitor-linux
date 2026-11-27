# Architecture

Status: design, not yet implemented.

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
- The renderer draws a fixed set of widget types (text, value, bar, sparkline, status) and lays them out for the device's resolution.

## Frame protocol (draft)

- Transport: HTTP GET of a single document, polled at an interval the frame itself specifies. Polling avoids keeping connections open.
- Format: to be decided by measurement (JSON vs. a compact binary encoding). Must carry a version number.
- The device should show stale data clearly when the collector is unreachable.

## Open questions

- Base system: reuse postmarketOS kernel and firmware with a minimal userland, or build fully custom with Buildroot. Decide by measuring idle RAM on the device.
- Renderer language: C or Zig for size; decide before the first prototype.
- Battery: whether the kernel can cap charging on each device.
