# Frontend: keymap

Status: implemented and installed. Shows a macropad's keymap on one card, laid out like the pad: a grid of keys, a row for the knobs, and a row of profiles. Tapping a profile asks the computer the pad is plugged into to load it.

![keymap card](../../docs/screenshots/keymap.png)

## Run

```sh
cp frontends/keymap/config.example.json local/keymap.json   # fill in placeholders
python3 frontends/keymap/collector.py --config local/keymap.json --once   # print the frame
python3 frontends/keymap/collector.py --config local/keymap.json          # serve
python3 -m unittest discover -s frontends/keymap
```

Stdlib only. Installed on the server with `scripts/install_collector.py keymap`; add the frame to the device with another `--url` ([setup](../../docs/setup.md)). Profile files are re-read when they change; config changes need `systemctl --user restart odm-collector-keymap`.

## How a profile gets loaded

1. A tap on a profile key sends `GET /tap/p-<name>` ([frame protocol](../../docs/frame-protocol.md)). The collector remembers the request, marks the key `warn` and serves `refresh: 2` so the device follows along.
2. An agent on the computer with the pad long-polls `GET /agent?have=<profile on the pad>`. The reply carries the profiles and the one asked for; the agent writes it, reads it back, and reports `result=ok|fail` on its next poll.
3. The collector never writes to the pad, and a failed load is not retried until the next tap. The last key shows the agent: `ready`, `loading`, `failed`, `no pad`, or `offline` (no poll for 2 minutes).

The agent for the DOIO KB16 (VIA) lives with the pad's scripts, outside this repository; any program that speaks the two calls above works.

## Config

| Key | Default | Meaning |
|---|---|---|
| `profiles_dir` | none | Directory of profile files (below). Without it, `title`, `keys` and `knobs` describe one static sheet and there is no picker. |
| `title` | `Keymap` | Card title for the static sheet. |
| `keys`, `knobs` | | Static sheet only: rows of `[label, value]` per key; `[name, turn, press]` per knob. |
| `refresh`, `stale_after` | 60, 14400 | Poll interval while idle; while a load is pending it is 2 s. |
| `bind`, `port`, `allow` | `127.0.0.1`, 8794 | Listen address and the device allowlist (`/frame`, `/tap`). |
| `agent_allow`, `agent_token` | none | Allowlist and shared token (`X-Token` header) for `/agent`. Without both, `/agent` is closed. |

## Profile files

One JSON file per profile, shared with the pad's loader ([examples](fixtures/profiles/)):

```json
{"name": "office", "title": "Office keys", "short": "Office", "order": 1, "layer": 0,
 "grid": [[["LGUI+C", "Cmd C", "Copy"], ...4 per row], ...4 rows],
 "knobs": [{"label": "K1", "does": "Zoom · 100%", "ccw": "LGUI+MINUS", "cw": "LGUI+EQUAL", "press": "LGUI+N0"}, ...]}
```

Each cell is `[keycode, key hint, action, ...]`; the card shows the action, with the hint beside it when both fit. `short` labels the picker key. Fields after the third and the keycodes are for the loader and diagrams.

## Writing a sheet

- Keep actions to one or two short words (`Prev tab`): the card fits 4 keys a row at the readable size and drops the hint before shrinking text.
- Keys carry no `ok`/`warn`/`crit` state; only the picker does.

## Cost

Measured 2026-12-13 ([measurements](../../docs/measurements/2026-12-13-keymap-picker.md)): about 21.9 MB RSS, 0.4 ms CPU per poll, 1.4 KB frame, `304` while nothing changes. The long poll costs one idle thread.
