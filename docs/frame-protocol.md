# Frame protocol, version 1

A device polls one URL and draws what it gets back. A frame is a full description of the screen: the device keeps no state and needs no frontend-specific code.

## Transport

- `GET /frame` over plain HTTP on the LAN. The collector should listen on loopback or an allow-listed address only.
- The response carries an `ETag`. The device sends it back in `If-None-Match`, and the collector answers `304` with no body when nothing changed.
- The device polls every `refresh` seconds. If it has no successful response for `stale_after` seconds, it must mark the screen stale (dim it and show the age of the data) rather than keep showing old values as current.

## Document

JSON, UTF-8, no whitespace. JSON was chosen because the measured frame is about 1.5 KB ([measurements](measurements/2026-11-27-collector.md)), and at that size a binary encoding saves too little to justify a second parser.

| Field | Type | Meaning |
|---|---|---|
| `v` | int | Protocol version. A device must refuse frames with an unknown major version and show an error. |
| `seq` | int | Increments whenever the widget content changes. |
| `ts` | int | Unix time the frame was sampled. |
| `refresh` | int | Seconds until the next poll. |
| `stale_after` | int | Seconds without a fresh frame before the screen is marked stale. |
| `title` | string | Header text. |
| `cols` | int | Grid columns. The renderer picks row height from the device's resolution. Spans are in these columns; a renderer short of width gives a card the full width. |
| `widgets` | array | Widgets, laid out left to right, top to bottom. |

## Widgets

Every widget has `type` and `label`. Optional fields: `state` and `span` (columns, default 1). `null` values render as `-`.

| `type` | Fields | Draws |
|---|---|---|
| `text` | `value` (string) | Label and a line of text |
| `value` | `value` (number or string), `unit` | A large number |
| `bar` | `value`, `max`, `unit` | A horizontal fill bar with `value / max unit` |
| `sparkline` | `values` (array, oldest first, may contain `null`), `max`, `unit` | A line of recent history, with the last value as text |
| `status` | `value` (string), `detail` | A colored dot or band with a word. A full-width `status` also acts as a section header |

`state` is one of `ok`, `warn`, `crit`, `idle`, or `unknown`. The renderer maps each one to a color, and that mapping is the only styling the protocol carries.
