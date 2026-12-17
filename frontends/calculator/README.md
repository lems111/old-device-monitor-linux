# Frontend: calculator

Status: implemented. A common pocket calculator on one card: a display and a keypad of tappable keys. Every key press goes to the collector, which keeps the sum; the device keeps none.

![calculator card](../../docs/screenshots/calculator.png)

## Run

```sh
cp frontends/calculator/config.example.json local/calculator.json   # fill in placeholders
python3 frontends/calculator/collector.py --config local/calculator.json --once   # print the frame
python3 frontends/calculator/collector.py --config local/calculator.json          # serve
python3 -m unittest discover -s frontends/calculator
```

Stdlib only. Installed on the server with `scripts/install_collector.py calculator`; add the frame to the device with another `--url` ([setup](../../docs/setup.md)). Config changes need `systemctl --user restart odm-collector-calculator`.

## How it works

- The first row is the display and `C`, `Del`, `±`, `%`; then 7–9 `÷`, 4–6 `×`, 1–3 `−`, and `0 . = +`. Each key carries a `tap` id (`k-7`, `op-add`, `eq`, ...; [frame protocol](../../docs/frame-protocol.md)).
- A tap sends `GET /tap/<id>`; the collector answers `204` and the device polls at once, so the new display costs one `200`. Otherwise every poll is a `304`.
- Immediate execution, like a pocket calculator: `2 + 3 × 4 =` is 20. Repeated `=` repeats the last operation, and `200 + 10 %` is 220.
- Decimal arithmetic (`0.1 + 0.2` is `0.3`), 12 digits, then an exponent (`1.234568e14`). Dividing by zero shows `Error` in the crit color until `C`.
- The display's label shows the left side of the sum (`128 ×`), and the operator waiting for its right side is marked `ok`.
- There is one sum per collector: every device showing the card shares it.

## Config

| Key | Default | Meaning |
|---|---|---|
| `title` | `Calculator` | Card title. |
| `clear_after` | 0 (never) | Seconds without a key press before the next frame starts from `0`. |
| `refresh`, `stale_after` | 3600, 604800 | Poll interval and staleness; taps trigger their own poll. |
| `bind`, `port`, `allow` | `127.0.0.1`, 8795 | Listen address and the device allowlist (`/frame`, `/tap`). |

## Cost

Measured 2026-12-14 ([measurements](../../docs/measurements/2026-12-14-calculator.md)).
