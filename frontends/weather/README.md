# Frontend: weather

Status: collector implemented, installed, and measured ([numbers](../../docs/measurements/2026-11-27-oneplus-bacon.md#2026-12-12-weather-frontend-and-icons)). Installed on the server by `scripts/install_collector.py weather`.

## Run

```sh
cp frontends/weather/config.example.json local/weather.json   # fill in placeholders
python3 frontends/weather/collector.py --config local/weather.json --once   # fetch and print one frame
python3 frontends/weather/collector.py --config local/weather.json          # serve GET /frame
python3 -m unittest discover -s frontends/weather
```

Stdlib only. Add the frame to the device with a second `--url` ([setup](../../docs/setup.md)).

## Screen

- An alert, when the US National Weather Service has one for the location: the most severe event, when it ends, and how many more. `Severe` and `Extreme` alerts are `crit`, so they wake the screen; `Moderate` is `warn`.
- Now: conditions with an icon, temperature, feels-like (warn/crit on heat and cold), wind with direction (warn/crit on gusts).
- The next 24 hours of temperature and chance of rain.
- Six days: icon, high and low, and chance of rain.
- Humidity, sunrise, sunset.

## Config

| Key | Default | Meaning |
|---|---|---|
| `latitude`, `longitude` | required | Location. Keep it in `local/`. |
| `units` | `imperial` | `imperial` (°F, mph) or `metric` (°C, km/h). |
| `alerts` | none | `nws` for US alerts; omit elsewhere. |
| `refresh` | 120 | Seconds between device polls. |
| `fetch_every` | 600 | Seconds between upstream fetches. |
| `thresholds` | per unit | `heat`, `cold`, `gust`: `[warn, crit]` pairs. |
| `bind`, `port`, `allow` | `127.0.0.1`, 8793 | Listen address and CIDR allowlist. |

## Sources and cost

- [Open-Meteo](https://open-meteo.com/) forecast API: free, no key.
- [NWS alerts](https://www.weather.gov/documentation/services-web-api): free, no key, requires a User-Agent.

Upstream is fetched at most once per `fetch_every`, and only while a device polls. The fetch runs in the background, so a device request never waits on the internet. If a fetch fails, the last forecast stays up; after three missed intervals the card says how old it is.
