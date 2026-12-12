#!/usr/bin/env python3
"""Offline tests for the weather collector: fixtures stand in for upstream."""

import copy
import ipaddress
import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import collector  # noqa: E402

FORECAST = json.loads((HERE / "fixtures/open-meteo.json").read_text())
ALERTS = [{"event": p["event"], "severity": p["severity"], "ends": p.get("ends") or p.get("expires")}
          for p in (f["properties"] for f in json.loads((HERE / "fixtures/nws-alerts.json").read_text())["features"])]
CFG = {"latitude": 40.0, "longitude": -75.0, "units": "imperial", "refresh": 120, "fetch_every": 600, "alerts": "nws"}
ICONS = set(collector.WET) | {"sun", "moon", "partly", "partly-night", "cloud", "fog", "thermo", "wind", "umbrella",
                              "drop", "sunrise", "sunset", "alert"}


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def make(fc=FORECAST, alerts=(), cfg=CFG, clock=None):
    calls = {"fc": 0, "alerts": 0}

    def ffc(c, u):
        calls["fc"] += 1
        if isinstance(fc, Exception):
            raise fc
        return copy.deepcopy(fc)

    def fal(c):
        calls["alerts"] += 1
        return list(alerts)

    return collector.Collector(dict(cfg), ffc, fal, clock or Clock()), calls


def frame(c):
    return json.loads(c.frame(background=False)[1])


class WeatherTest(unittest.TestCase):
    def test_frame_shape(self):
        f = frame(make()[0])
        self.assertEqual(f["v"], 1)
        self.assertEqual(f["cols"], 6)
        self.assertIn(f["icon"], ICONS)
        labels = [w["label"] for w in f["widgets"]]
        self.assertEqual(labels[1:3], ["Feels like", "Wind"])
        self.assertIn("Today", labels)
        for w in f["widgets"]:
            self.assertIn(w["type"], {"text", "value", "bar", "sparkline", "status"})
            self.assertIn(w["icon"], ICONS)
            self.assertIn(w.get("span", 1), {1, 2, 3, 6})
        rows = sum(w.get("span", 1) for w in f["widgets"])
        self.assertEqual(rows % 6, 0, "widgets fill whole rows")
        self.assertLess(len(json.dumps(f)), 4096)

    def test_temperature_spark_is_scaled_to_the_data(self):
        spark = next(w for w in frame(make()[0])["widgets"] if w["label"] == "Next 24 h")
        vals = [v for v in spark["values"] if v is not None]
        self.assertLess(spark["min"], min(vals))
        self.assertGreater(spark["max"], max(vals))

    def test_codes(self):
        fc = copy.deepcopy(FORECAST)
        fc["current"].update(weather_code=95, is_day=0)
        w = frame(make(fc)[0])["widgets"][0]
        self.assertEqual((w["label"], w["icon"]), ("Thunderstorm", "storm"))
        fc["current"].update(weather_code=0)
        self.assertEqual(frame(make(fc)[0])["widgets"][0]["icon"], "moon")

    def test_unlikely_precipitation_shows_the_sky(self):
        fc = copy.deepcopy(FORECAST)
        fc["daily"]["weather_code"][0] = 61
        fc["daily"]["precipitation_probability_max"][0] = 5
        today = next(w for w in frame(make(fc)[0])["widgets"] if w["label"].startswith("Today"))
        self.assertEqual(today["icon"], "cloud")
        fc["daily"]["precipitation_probability_max"][0] = 80
        today = next(w for w in frame(make(fc)[0])["widgets"] if w["label"].startswith("Today"))
        self.assertEqual((today["label"], today["icon"]), ("Today, rain 80%", "rain"))

    def test_thresholds(self):
        fc = copy.deepcopy(FORECAST)
        fc["current"].update(apparent_temperature=-15, wind_gusts_10m=45)
        w = {x["label"]: x for x in frame(make(fc)[0])["widgets"]}
        self.assertEqual(w["Feels like"]["state"], "crit")
        self.assertEqual(w["Wind"]["state"], "warn")
        fc["current"].update(apparent_temperature=95, wind_gusts_10m=10)
        w = {x["label"]: x for x in frame(make(fc)[0])["widgets"]}
        self.assertEqual((w["Feels like"]["state"], w["Wind"]["state"]), ("warn", "ok"))

    def test_alert_heads_the_card(self):
        a = frame(make(alerts=ALERTS)[0])["widgets"][0]
        self.assertEqual((a["type"], a["span"], a["value"], a["state"]), ("status", 6, "Winter Storm Warning", "crit"))
        self.assertEqual(a["detail"], "until Mon 6 PM, +1 more")
        self.assertNotEqual(frame(make()[0])["widgets"][0]["label"], "Alert")

    def test_alerts_off(self):
        c, calls = make(alerts=ALERTS, cfg=dict(CFG, alerts=None))
        self.assertNotEqual(frame(c)["widgets"][0]["label"], "Alert")
        self.assertEqual(calls["alerts"], 0)

    def test_fetches_once_per_interval_and_keeps_data_on_failure(self):
        clock = Clock()
        c, calls = make(clock=clock)
        frame(c)
        clock.t += 300
        frame(c)
        self.assertEqual(calls["fc"], 1)
        clock.t += 301
        c._fetch_forecast = lambda cfg, u: (_ for _ in ()).throw(OSError("down"))
        f = frame(c)
        self.assertEqual(c.error, "OSError")
        self.assertEqual(f["widgets"][1]["label"], "Feels like", "old data still shown")
        clock.t += 3 * 600
        f = frame(c)
        self.assertEqual((f["widgets"][0]["label"], f["widgets"][0]["state"]), ("Weather", "warn"))

    def test_no_data_yet_retries_soon(self):
        clock = Clock()
        c, calls = make(fc=OSError("down"), clock=clock)
        f = frame(c)
        self.assertEqual((f["widgets"][0]["value"], f["refresh"]), ("No data yet", 10))
        clock.t += 61
        frame(c)
        self.assertEqual(calls["fc"], 2)

    def test_cached_within_refresh_and_seq_stable(self):
        clock = Clock()
        c, _ = make(clock=clock)
        e1, b1 = c.frame(background=False)
        clock.t += 60
        self.assertEqual(c.frame(background=False), (e1, b1))
        clock.t += 120
        e2, b2 = c.frame(background=False)
        self.assertEqual(e1, e2)
        self.assertEqual(json.loads(b1)["seq"], json.loads(b2)["seq"])

    def test_background_fetch_replaces_the_placeholder(self):
        c, _ = make()
        go, done, real = threading.Event(), threading.Event(), c._fetch_forecast
        c._fetch_forecast = lambda cfg, u: (go.wait(5), real(cfg, u))[1]
        real_fetch = c.fetch
        c.fetch = lambda: (real_fetch(), done.set())
        first = json.loads(c.frame(background=True)[1])
        go.set()
        self.assertTrue(done.wait(5))
        self.assertEqual(first["widgets"][0]["value"], "Fetching")
        self.assertEqual(json.loads(c.frame()[1])["widgets"][1]["label"], "Feels like")

    def test_metric(self):
        f = frame(make(cfg=dict(CFG, units="metric"))[0])
        self.assertEqual(f["widgets"][0]["unit"], "\u00b0C")

    def _serve(self, allow):
        c, _ = make()
        c.frame(background=False)
        server = ThreadingHTTPServer(("127.0.0.1", 0), collector.make_handler(c, allow))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d/frame" % server.server_port

    def test_http_etag_and_allow(self):
        url = self._serve([ipaddress.ip_network("127.0.0.1/32")])
        with urllib.request.urlopen(url) as r:
            etag = r.headers["ETag"]
            self.assertEqual(json.loads(r.read())["title"], "Weather")
        req = urllib.request.Request(url, headers={"If-None-Match": etag})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        self.assertEqual(e.exception.code, 304)

    def test_denied_client(self):
        url = self._serve([ipaddress.ip_network("10.0.0.1/32")])
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(url)
        self.assertEqual(e.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
