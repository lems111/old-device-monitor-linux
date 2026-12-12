#!/usr/bin/env python3
"""Weather collector: serves one frame document (see docs/frame-protocol.md).

Stdlib only. Forecasts come from Open-Meteo (free, no key) and, optionally,
active alerts from the US National Weather Service. Upstream is fetched at
most once per `fetch_every` seconds, and only while a device is polling: a
request that finds the data due starts one background fetch and is answered
from the cache at once, so a device never waits on the internet.
"""

import argparse
import hashlib
import ipaddress
import json
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FRAME_VERSION = 1
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
NWS_ALERTS = "https://api.weather.gov/alerts/active"
USER_AGENT = "old-device-monitor-linux weather collector (github.com/lems111/old-device-monitor-linux)"
DAYS = 6

# WMO weather code -> (words, day icon, night icon). Icon names are the
# renderer's (see docs/frame-protocol.md).
WMO = {
    0: ("Clear", "sun", "moon"),
    1: ("Mostly clear", "sun", "moon"),
    2: ("Partly cloudy", "partly", "partly-night"),
    3: ("Overcast", "cloud", "cloud"),
    45: ("Fog", "fog", "fog"),
    48: ("Freezing fog", "fog", "fog"),
    51: ("Light drizzle", "drizzle", "drizzle"),
    53: ("Drizzle", "drizzle", "drizzle"),
    55: ("Heavy drizzle", "drizzle", "drizzle"),
    56: ("Freezing drizzle", "sleet", "sleet"),
    57: ("Freezing drizzle", "sleet", "sleet"),
    61: ("Light rain", "rain", "rain"),
    63: ("Rain", "rain", "rain"),
    65: ("Heavy rain", "rain", "rain"),
    66: ("Freezing rain", "sleet", "sleet"),
    67: ("Freezing rain", "sleet", "sleet"),
    71: ("Light snow", "snow", "snow"),
    73: ("Snow", "snow", "snow"),
    75: ("Heavy snow", "snow", "snow"),
    77: ("Snow grains", "snow", "snow"),
    80: ("Rain showers", "rain", "rain"),
    81: ("Rain showers", "rain", "rain"),
    82: ("Heavy showers", "rain", "rain"),
    85: ("Snow showers", "snow", "snow"),
    86: ("Snow showers", "snow", "snow"),
    95: ("Thunderstorm", "storm", "storm"),
    96: ("Thunderstorm, hail", "storm", "storm"),
    99: ("Thunderstorm, hail", "storm", "storm"),
}

WET = {"drizzle", "rain", "snow", "sleet", "storm"}

# Per unit system: units shown, and default warn/crit thresholds on the
# feels-like temperature and on gusts.
UNITS = {
    "imperial": {"temp": "fahrenheit", "wind": "mph", "t": "\u00b0F", "w": "mph",
                 "heat": [90, 103], "cold": [10, -10], "gust": [40, 58]},
    "metric": {"temp": "celsius", "wind": "kmh", "t": "\u00b0C", "w": "km/h",
               "heat": [32, 39], "cold": [-12, -23], "gust": [64, 93]},
}

# NWS severity -> widget state. Severe and extreme alerts are crit, so they
# wake a dark screen.
SEVERITY = {"Extreme": "crit", "Severe": "crit", "Moderate": "warn", "Minor": "idle"}
SEVERITY_RANK = {"Extreme": 4, "Severe": 3, "Moderate": 2, "Minor": 1}


def http_json(url, timeout=10, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def fetch_forecast(cfg, units):
    q = {
        "latitude": cfg["latitude"],
        "longitude": cfg["longitude"],
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,"
                   "wind_speed_10m,wind_direction_10m,wind_gusts_10m,is_day",
        "hourly": "temperature_2m,precipitation_probability",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
        "temperature_unit": units["temp"],
        "wind_speed_unit": units["wind"],
        "timezone": "auto",
        "forecast_days": DAYS,
        "forecast_hours": 24,
    }
    return http_json(OPEN_METEO + "?" + urllib.parse.urlencode(q))


def fetch_alerts(cfg):
    url = NWS_ALERTS + "?" + urllib.parse.urlencode({"point": "%.4f,%.4f" % (cfg["latitude"], cfg["longitude"])})
    data = http_json(url, headers={"Accept": "application/geo+json"})
    out = []
    for f in data.get("features", []):
        p = f.get("properties", {})
        out.append({"event": p.get("event") or "Alert", "severity": p.get("severity") or "Unknown",
                    "ends": p.get("ends") or p.get("expires")})
    return out


# --- frame ---------------------------------------------------------------

def compass(deg):
    if deg is None:
        return ""
    names = "N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW".split()
    return names[int((deg % 360) / 22.5 + 0.5) % 16]


def clock_time(iso):
    """'2026-12-12T07:14' -> '7:14 AM'."""
    try:
        t = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return "-"
    return "%d:%02d %s" % (t.hour % 12 or 12, t.minute, "AM" if t.hour < 12 else "PM")


def until(iso):
    """An alert's end as 'until Sun 6 PM', in the location's local time."""
    try:
        t = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    return "until %s %d%s %s" % (t.strftime("%a"), t.hour % 12 or 12,
                                 ":%02d" % t.minute if t.minute else "", "AM" if t.hour < 12 else "PM")


def high_state(value, warn, crit):
    if value is None:
        return "unknown"
    return "crit" if value >= crit else "warn" if value >= warn else "ok"


def low_state(value, warn, crit):
    if value is None:
        return "unknown"
    return "crit" if value <= crit else "warn" if value <= warn else "ok"


def worse(a, b):
    rank = {"crit": 3, "warn": 2, "unknown": 1, "ok": 0}
    return a if rank.get(a, 0) >= rank.get(b, 0) else b


def rnd(v):
    return None if v is None else int(round(v))


def build_widgets(cfg, units, fc, alerts, data_age, fetch_every, error):
    """The frame's widgets from a forecast (or None) and alerts."""
    w = []
    th = {k: cfg.get("thresholds", {}).get(k, units[k]) for k in ("heat", "cold", "gust")}
    if alerts:
        top = max(alerts, key=lambda a: SEVERITY_RANK.get(a["severity"], 0))
        more = len(alerts) - 1
        detail = ", ".join(x for x in (until(top["ends"]), "+%d more" % more if more else None) if x)
        a = {"type": "status", "span": 6, "label": "Alert", "icon": "alert", "value": top["event"],
             "state": SEVERITY.get(top["severity"], "warn")}
        if detail:
            a["detail"] = detail
        w.append(a)
    if fc is None:
        w.append({"type": "status", "span": 6, "label": "Weather", "icon": "cloud",
                  "value": "No data yet" if error else "Fetching", "state": "unknown",
                  **({"detail": error} if error else {})})
        return w, None
    if data_age > 3 * fetch_every:
        w.append({"type": "status", "span": 6, "label": "Weather", "icon": "cloud",
                  "value": "%d min old" % (data_age // 60), "state": "warn",
                  **({"detail": error} if error else {})})

    cur, daily, hourly = fc.get("current", {}), fc.get("daily", {}), fc.get("hourly", {})
    code, day = cur.get("weather_code"), cur.get("is_day", 1)
    words, dicon, nicon = WMO.get(code, ("Weather", "cloud", "cloud"))
    now_icon = dicon if day else nicon
    t, feels, gust = cur.get("temperature_2m"), cur.get("apparent_temperature"), cur.get("wind_gusts_10m")
    feel_state = worse(high_state(feels, *th["heat"]), low_state(feels, *th["cold"]))
    w.append({"type": "value", "span": 2, "label": words, "icon": now_icon, "value": rnd(t), "unit": units["t"]})
    w.append({"type": "value", "span": 2, "label": "Feels like", "icon": "thermo", "value": rnd(feels),
              "unit": units["t"], "state": feel_state})
    wind = cur.get("wind_speed_10m")
    w.append({"type": "value", "span": 2, "label": "Wind", "icon": "wind", "value": rnd(wind),
              "unit": ("%s %s" % (units["w"], compass(cur.get("wind_direction_10m")))).strip(),
              "state": high_state(gust, *th["gust"]) if gust is not None else "ok"})

    temps = [v for v in hourly.get("temperature_2m", []) if v is not None]
    rain = hourly.get("precipitation_probability", [])
    spark = {"type": "sparkline", "span": 3, "label": "Next 24 h", "icon": "thermo", "unit": units["t"],
             "values": [rnd(v) for v in hourly.get("temperature_2m", [])]}
    if temps:
        spark["min"], spark["max"] = int(min(temps)) - 2, int(max(temps) + 0.999) + 2
    w.append(spark)
    w.append({"type": "sparkline", "span": 3, "label": "Rain chance", "icon": "umbrella",
              "unit": "%", "max": 100, "values": rain})

    times = daily.get("time", [])
    for i, d in enumerate(times[:DAYS]):
        try:
            name = "Today" if i == 0 else datetime.fromisoformat(d).strftime("%a")
        except ValueError:
            name = d
        hi = rnd((daily.get("temperature_2m_max") or [None] * DAYS)[i])
        lo = rnd((daily.get("temperature_2m_min") or [None] * DAYS)[i])
        dcode = (daily.get("weather_code") or [None] * DAYS)[i]
        pop = (daily.get("precipitation_probability_max") or [None] * DAYS)[i]
        dicon = WMO.get(dcode, ("", "cloud", "cloud"))[1]
        if pop is not None and pop < 20 and dicon in WET:
            dicon = "cloud"  # a wet code the model gives little chance of: show the sky
        txt = "%s\u00b0 / %s\u00b0" % ("-" if hi is None else hi, "-" if lo is None else lo)
        w.append({"type": "text", "span": 2, "label": name if not pop else "%s, rain %d%%" % (name, pop),
                  "icon": dicon, "value": txt})

    rise, sset = (daily.get("sunrise") or [None])[0], (daily.get("sunset") or [None])[0]
    w.append({"type": "text", "span": 2, "label": "Humidity", "icon": "drop",
              "value": "-" if cur.get("relative_humidity_2m") is None else "%d %%" % cur["relative_humidity_2m"]})
    w.append({"type": "text", "span": 2, "label": "Sunrise", "icon": "sunrise", "value": clock_time(rise)})
    w.append({"type": "text", "span": 2, "label": "Sunset", "icon": "sunset", "value": clock_time(sset)})
    return w, now_icon


class Collector:
    def __init__(self, cfg, fetch_forecast=fetch_forecast, fetch_alerts=fetch_alerts, clock=time.time):
        self.cfg = cfg
        self.units = UNITS[cfg.get("units", "imperial")]
        self.refresh = int(cfg.get("refresh", 120))
        self.fetch_every = int(cfg.get("fetch_every", 600))
        self.alerts_on = cfg.get("alerts") == "nws"
        self._fetch_forecast, self._fetch_alerts, self.clock = fetch_forecast, fetch_alerts, clock
        self.lock = threading.Lock()
        self.fc = None
        self.alerts = []
        self.fetched_at = 0.0  # last successful forecast
        self.tried_at = 0.0
        self.error = None
        self.busy = False
        self.body, self.etag, self.seq, self.built_at = b"", "", 0, -1.0

    def fetch(self):
        """Fetch upstream once; keeps the last good data on failure."""
        try:
            fc = self._fetch_forecast(self.cfg, self.units)
            alerts = self._fetch_alerts(self.cfg) if self.alerts_on else []
            with self.lock:
                self.fc, self.alerts, self.fetched_at, self.error = fc, alerts, self.clock(), None
        except Exception as e:  # network, HTTP or JSON: report, keep old data
            with self.lock:
                self.error = type(e).__name__
        finally:
            with self.lock:
                self.busy = False
                self.built_at = -1.0  # rebuild the frame with what was fetched

    def frame(self, background=True):
        """Return (etag, body). Starts a fetch when the data is due."""
        with self.lock:
            now = self.clock()
            due = not self.busy and now - self.tried_at >= (self.fetch_every if self.fc else min(60, self.fetch_every))
            if due:
                self.busy, self.tried_at = True, now
        if due:
            if background:
                threading.Thread(target=self.fetch, daemon=True).start()
            else:
                self.fetch()
        with self.lock:
            if self.body and now - self.built_at < self.refresh and not due:
                return self.etag, self.body
            self._build(now)
            return self.etag, self.body

    def _build(self, now):
        age = int(now - self.fetched_at) if self.fc else 0
        widgets, icon = build_widgets(self.cfg, self.units, self.fc, self.alerts, age, self.fetch_every, self.error)
        content = json.dumps(widgets, separators=(",", ":"), ensure_ascii=False)
        etag = '"%s"' % hashlib.sha1(content.encode()).hexdigest()[:16]
        if etag != self.etag:
            self.seq += 1
        refresh = self.refresh if self.fc else 10  # retry soon until there is data
        frame = {
            "v": FRAME_VERSION,
            "seq": self.seq,
            "ts": int(now),
            "refresh": refresh,
            "stale_after": max(refresh * 3, 600 if self.fc else 30),
            "title": self.cfg.get("title", "Weather"),
            "cols": 6,
            "widgets": widgets,
        }
        if icon:
            frame["icon"] = icon
        self.body = json.dumps(frame, separators=(",", ":"), ensure_ascii=False).encode()
        self.etag = etag
        self.built_at = now


def make_handler(collector, allow):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002 - base-class signature
            pass

        def do_GET(self):
            if allow and not any(ipaddress.ip_address(self.client_address[0]) in n for n in allow):
                return self._send(403, b"")
            if self.path != "/frame":
                return self._send(404, b"")
            etag, body = collector.frame()
            if self.headers.get("If-None-Match") == etag:
                return self._send(304, b"", etag)
            self._send(200, body, etag)

        def _send(self, code, body, etag=None):
            self.send_response(code)
            if etag:
                self.send_header("ETag", etag)
            if body:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", required=True, help="JSON config (see config.example.json)")
    ap.add_argument("--once", action="store_true", help="fetch, print one frame and exit")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    collector = Collector(cfg)
    if args.once:
        print(collector.frame(background=False)[1].decode())
        return
    allow = [ipaddress.ip_network(a) for a in cfg.get("allow", [])]
    server = ThreadingHTTPServer((cfg.get("bind", "127.0.0.1"), int(cfg.get("port", 8793))),
                                 make_handler(collector, allow))
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
