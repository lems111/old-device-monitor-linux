# OnePlus One (`oneplus-bacon`)

Status: flashed with postmarketOS edge (kernel 6.16, OpenRC, console UI) and running the renderer. [Measurements](../../docs/measurements/2026-11-27-oneplus-bacon.md).

| Item | Value |
|---|---|
| SoC | Qualcomm MSM8974AC (Snapdragon 801), 4× Krait 400, Adreno 330 |
| RAM | 3 GB |
| Display | 1080×1920 IPS |
| Architecture | armv7 |
| Mainline kernel | postmarketOS `linux-postmarketos-qcom-msm8974`, 6.16 verified on device |
| Display path | DRM/KMS, DSI command-mode panel, 1080×1920 XRGB8888 |
| Wi-Fi | wcn36xx; set the regulatory country or 5 GHz is unreliable. A Wi-Fi firmware crash (seen when the router restarts) removes `wlan0` until a reboot (`IRQ tx not found` on re-probe), so `provision_wifi.py` installs `odm-wifi-watchdog`: reboot after 5 min without `wlan0`, at most hourly (~1 MB RSS). Profiles retry forever. |
| Backlight | `/sys/class/backlight/lcd-backlight`, max 255; power is flat to 110, +5 % at 150, doubles at 255 (curve in `backlight_power`) |
| Touch | Synaptics S3508 (rmi4, I2C), `/dev/input/event3`, 0..1080 × 0..1920, matches the panel; no measurable power cost while armed |
| Haptics | `pm8xxx_vib_ffmemless`, `/dev/input/event0`, FF_RUMBLE |
| Battery power measurement | bq24190 `f_en_hiz` disconnects USB input so the battery gauge reads true draw |
| Charge cap | bq24190 `constant_charge_voltage`, 4.0 V via `scripts/set_charge_limit.py` (stock 4.208 V); gauge is `bq27541-0` |

Known mainline gaps (unverified): audio, camera, calls, GPS. None are needed for a display.

The bootloader must be unlocked, which wipes the device.
