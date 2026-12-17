# Setup

Every step runs from the workstation or the server; nothing is typed on the device. Site-specific values live in `local/` (git-ignored).

| Step | Command | Runs on |
|---|---|---|
| 1. Build the image | `scripts/build_image.py oneplus-bacon` | server |
| 2. Flash (one button hold, once) | `scripts/flash_device.py oneplus-bacon` | workstation, USB |
| 3. Wi-Fi | `scripts/provision_wifi.py oneplus-bacon --host <usb-ip>` reads `local/<device>.wifi.json` (networks, priorities, regulatory country); profiles retry forever, and `odm-wifi-watchdog` reboots the device if `wlan0` vanishes ([why](../devices/oneplus-bacon/README.md)) | workstation |
| 4. Trim services | `scripts/trim_device.py oneplus-bacon --host <ip>` uses `disable_services` and `disable_gettys` in `devices/<device>/image.json` | workstation |
| 5. Collector | `scripts/install_collector.py <frontend>` (`ai-homelab`, `weather`, `keymap`, `calculator`) installs a systemd user service with memory and CPU caps; allow-list the device IP in `local/<frontend>.json` | server |
| 6. Renderer | `scripts/build_renderer.py`, then `scripts/install_renderer.py oneplus-bacon --host <ip> --url http://<server>:<port>/frame [--url ...] --tz <Area/City>` (one `--url` per frontend) | workstation |
| 7. Measure | `scripts/measure_device.py oneplus-bacon --host <ip>`, `scripts/measure_collector.py` | workstation, server |
| 8. Before publishing | `scripts/check_public.py` | workstation |
| After renderer or layout changes | `scripts/check_theme.py` ([theme](theme.md)), then `scripts/screenshots.py` to refresh the README images | workstation |

## Brightness and screen off

Re-run the installer with only what changes. Settings are kept in `local/<device>.renderer.json`, and the service restarts in about a second:

```sh
scripts/install_renderer.py oneplus-bacon --host <ip> --brightness 30         # percent of max
scripts/install_renderer.py oneplus-bacon --host <ip> --theme light          # dark, light, epaper or cyberpunk
```

On the device, swipe left and right to move between cards: the dashboard's pages, the battery, and settings last. The chosen card stays until you swipe again. Settings has brightness (5–100 % in steps of 5, colored by power cost) and the theme; changes take effect at once and are saved on the device. To turn the screen off, press the power key or tap "Turn off now" in settings; a tap or the power key turns it back on, and so does a widget that newly turns critical. Re-running the installer with `--brightness` or `--theme` replaces whatever was set on the device. `--rotate 0|90|180|270` turns the picture (and touch) on the panel; the default comes from the device profile's `rotate` (90, landscape, for the OnePlus One).

"Battery" in settings opens the device's own battery screen: state, charge, temperature, voltage, current, the charge limit, health, wear against design capacity with the cycle count, and 6-hour temperature and charge history. A tap returns to the dashboard, as does a minute without touches. The screen also opens by itself, and stays, when the battery newly turns critical (55 °C or more, or a health fault), which wakes a screen that was off. Temperature turns yellow at 45 °C, the charge limit yellow above 4.1 V, and wear yellow under 80 % and red under 50 % of design.

A display stays plugged in, which holds a Li-ion cell at 100 %, where it ages fastest. Cap the charge voltage, now and on every boot:

```sh
scripts/set_charge_limit.py oneplus-bacon --host <ip>            # profile's charge_voltage_max_uv (4.0 V)
scripts/set_charge_limit.py oneplus-bacon --host <ip> --remove   # restore the previous limit
```

Above the cap the device runs from USB, and the battery is only topped up after it drops below it.

Brightness runs from 0 to 100 % of the backlight's full range. The settings screen colors each level by what it costs, from `backlight_power` in the device profile (measured whole-device mW at raw levels): green costs the same as the darkest level, then yellow, amber, orange and red as power rises. On the OnePlus One, 5–50 % is green, 55–65 % yellow (+5–10 %), 70–75 % amber (+14–19 %), 80–90 % orange (+29–60 %) and 95–100 % red (+94–131 %) ([measurements](measurements/2026-11-27-oneplus-bacon.md)). Turning the panel off is what saves power. For a new device, sweep the backlight with `scripts/measure_device.py` and add the profile key; without it the levels are shown uncolored.

Each install script is idempotent and has `--remove` or `--undo`.

Pitfalls found on the first device:

- Without a Wi-Fi regulatory country, wcn36xx does not see 5 GHz networks on some channels, and NetworkManager settles on 2.4 GHz.
- `plymouthd` never exits on a console-only image. It holds DRM master and uses about 5 % CPU, so both the trim and the renderer service end it.
- BusyBox `getty` on tty1 resets it to `root:root`, which blocks the unprivileged renderer's `KDSETMODE`. Set `"disable_gettys": true` in the device profile; a display has no keyboard anyway.
- `MemAvailable` overstates used memory by about 420 MB on this kernel because of the 256 MB CMA pool; `measure_device.py` reports allocated memory instead.
