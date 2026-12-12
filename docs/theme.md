# Theme

Four palettes, one set of rules, for every screen the renderer draws. Frontends never choose colors or fonts: they send a `state` per widget ([frame protocol](frame-protocol.md)), and the renderer maps it. That keeps every dashboard consistent and keeps frontends independent of devices. The theme is device policy: `--theme` at install time, or the settings screen.

The palettes are the `themes[]` table in `renderer/odm-render.c`; the `C_*` names point into the active one. `scripts/check_theme.py` parses that table, renders the sample frame `renderer/fixtures/theme-sample.json` in every theme, and fails on anything that breaks the rules below.

## Palettes

- **Dark** (default): comfortable in a dim room.
- **Light**: dark text on a light gray screen, for a bright room. State colors are darker versions of the dark theme's hues, so they stay above 4.5:1 on white cards.
- **E-paper**: black, white and grays only, for grayscale and e-ink panels or a paper look. Hue can't carry state, so state also changes shape: `warn` puts a full-height black band on the card's left edge, and `crit` inverts the card (white text on black), as well as a section strip. `ok` and `idle` stay as plain gray markers.

- **Cyberpunk** (the OnePlus One's profile default): near-black violet screen, cyan titles, magenta-violet panel edges with clipped corners, glowing sparklines and upper-case titles. Shape and size follow the same rules; a `warn` or `crit` card is outlined in its state color.

The clock card ignores the palette: it is always white on black, like a bedside digital clock, and `check_theme.py` checks it against that face in every theme.

None of them saves power on this LCD: an all-black screen draws only about 1 % less than an all-white one ([measurements](measurements/2026-11-27-oneplus-bacon.md)). On an OLED, dark would save power; on real e-paper, only the e-paper palette makes sense.

## Colors

Contrast is the WCAG 2 ratio of the color on `C_BG` / on `C_CARD`.

| Token | Use | Dark | Light | E-paper |
|---|---|---|---|---|
| `C_BG` | Screen background | `#0b0d10` | `#eef0f3` | `#ffffff` |
| `C_CARD` | Cards and panels | `#171b21` | `#ffffff` | `#eeeeee` |
| `C_LINE` | Dividers, bar tracks, buttons; disabled text | `#2a3038` 1.5 / 1.3 | `#d3d8de` 1.3 / 1.4 | `#bbbbbb` 1.9 / 1.7 |
| `C_TEXT` | Values, titles, button labels | `#e9edf2` 16.5 / 14.7 | `#14181d` 15.6 / 17.8 | `#000000` 21.0 / 18.1 |
| `C_DIM` | Labels, units, help text; state `unknown` | `#8a94a0` 6.3 / 5.6 | `#5a6370` 5.3 / 6.1 | `#444444` 9.7 / 8.4 |
| `C_OK` | State `ok`; brightness costs nothing extra | `#3ccf7a` 9.6 / 8.6 | `#17793f` 4.8 / 5.5 | `#555555` 7.5 / 6.4 |
| `C_IDLE` | State `idle` | `#6f8fb8` 5.8 / 5.2 | `#3a5f8f` 5.7 / 6.5 | `#666666` 5.7 / 4.9 |
| `C_WARN` | State `warn`; stale badge | `#f2b233` 10.4 / 9.2 | `#985700` 5.0 / 5.7 | `#000000` 21.0 / 18.1 |
| `C_CRIT` | State `crit` | `#ff5a52` 6.3 / 5.6 | `#c0281f` 5.2 / 5.9 | `#000000` 21.0 / 18.1 |
| `C_CAUTION` | Brightness cost band 2 | `#d8d443` 12.4 / 11.0 | `#6e6a00` 4.9 / 5.6 | `#555555` 7.5 / 6.4 |
| `C_HOT` | Brightness cost band 4 | `#ff8a3d` 8.3 / 7.4 | `#b04400` 5.0 / 5.7 | `#222222` 15.9 / 13.7 |

`SHADE()` is the only derived color: a quarter of the way from `C_BG` to the color. It is used for the stale screen and for unlit brightness segments, so in the light themes it fades toward white.

## Type

- Font: Droid Sans, regular and bold, from Alpine's `font-droid` package. It is a humanist sans with open shapes and equal-width digits, so numbers don't shift as they change. Use bold for values, titles, and buttons, and regular for labels, units, and help text. Don't add other fonts.
- Sizes come from the device, not the frame. The installer turns `panel` in `devices/<device>/image.json` into the smallest readable capital height (`--min-cap`, rule 4), and the renderer derives the minimum font size `T` from it. Labels are drawn at `L`, medium text (titles, bar values, status) at 1.15 `L`, and big numbers at 1.5 `L`.
- Bigger text first, then fewer cards. `L` starts at 1.4 `T` and steps down to `T` until the frame fits on one screen. A card that can't show its text at `T` in its column takes the full width. If the frame still doesn't fit at `T`, the dashboard splits into pages, breaking before a section when it can, and then uses the largest size that needs no more pages. Each page is a card in the swipe row; dots at the bottom show every card, each colored by the worst state on it. Nothing moves on its own, so a new `crit` shows only in its dot until you swipe to it, and wakes a dark screen.
- Text is only shrunk below `T` when even `T` cannot fit the width; `check_theme.py` reports that as a failure.

## Rules

1. Draw only theme colors. Add a token here and to every entry of `themes[]` before using a new color.
2. Color means state. `C_OK`, `C_IDLE`, `C_WARN`, and `C_CRIT` mark widget state and nothing else; plain values are `C_TEXT`, and only `warn`/`crit` values are tinted. A palette without hue (`mono`) must also show `warn` and `crit` by shape.
3. Active text needs at least 4.5:1 contrast. Disabled text (`C_LINE`) is exempt. Icons are graphics, which need 3:1 (WCAG 1.4.11), and every icon sits beside text that says the same thing.
4. Capital letters must be at least 16 arcminutes tall at the device's viewing distance, and 20 is preferred (ISO 9241-303 / ANSI HFES 100). The viewing distance and panel size are under `panel` in `devices/<device>/image.json`.
5. Run `python3 scripts/check_theme.py` after any renderer or layout change, and with `--frame` when a new frontend's frame looks different from the sample.

## Readability today

Checked on 2026-11-28 for the OnePlus One (5.5 in, 1080×1920, 401 ppi) at 60 cm, with the sample frame that matches the ai-homelab layout:

- All text passes. The sample frame needs two pages (GPU1 and the system stats are on page 2) at 1.18 `T`: labels and section headers are 22.5′, card values 29.4′, and nothing is under the 16′ minimum.
- A frame with about nine widgets fits on one page at 1.09 `T`.
- All three palettes pass: every active text run is at least 4.5:1 (light is the tightest, about 4.8:1 for `ok` on the screen background).
- The stale screen dims the old values to 1.3–1.8:1, so they are deliberately unreadable. The `STALE` badge and the error stay readable.
- Limits: at 40 cm and 60 cm everything passes. At 1 m the sample needs four pages and some values and the settings screen no longer fit the 1080 px width, so a device viewed from that far needs a bigger screen or shorter text.
