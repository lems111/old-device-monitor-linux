# Frontend: keymap

Status: collector implemented and installed. Shows a macropad layer as a cheat sheet: one card per key, in the pad's physical order, then the knobs.

## Run

```sh
cp frontends/keymap/config.example.json local/keymap.json   # fill in placeholders, edit the sheet
python3 frontends/keymap/collector.py --config local/keymap.json --once   # print the frame
python3 frontends/keymap/collector.py --config local/keymap.json          # serve GET /frame
python3 -m unittest discover -s frontends/keymap
```

Stdlib only. Installed on the server with `scripts/install_collector.py keymap`; add the frame to the device with another `--url` ([setup](../../docs/setup.md)). After editing the sheet, restart the service (`systemctl --user restart odm-collector-keymap`).

## Config

| Key | Default | Meaning |
|---|---|---|
| `title` | `Keymap` | Card title. Keep it short (about 10 characters) so the overview tile stays readable. |
| `keys` | required | Rows of `[label, value]` pairs, one per key, all rows the same length. That length becomes `cols`. |
| `knobs` | none | `[name, turn, press]` per knob, under a Knobs section header. |
| `knobs_note` | empty | Text beside the Knobs header. |
| `refresh`, `stale_after` | 3600, 14400 | The sheet never changes, so the device polls rarely. |
| `bind`, `port`, `allow` | `127.0.0.1`, 8794 | Listen address and CIDR allowlist. |

## Writing a sheet

- Put the key and a group word in the label (`F · trees`) and the action in the value (`Mark`). Values of 9 characters or less keep a 4-column grid on a 1920-pixel landscape panel; longer ones push that card to full width. The test enforces this.
- A cheat sheet has no health, so widgets carry no `ok`/`warn`/`crit` state.

## Cost

The frame is built once at start. Its ETag covers content only, so the device gets `304` on every poll and never redraws for it.
