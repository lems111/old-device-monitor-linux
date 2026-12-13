#!/usr/bin/env python3
"""Tests for the keymap collector."""

import ipaddress
import json
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import collector  # noqa: E402

CFG = {"profiles_dir": str(HERE / "fixtures/profiles"), "title": "Keymap"}
SHEET = {"title": "Sheet", "keys": [[["A", "a"], ["B", "b"]], [["C", "c"], ["D", "d"]]],
         "knobs": [["K1", "turn", "press"]]}
LOCAL = [ipaddress.ip_network("127.0.0.1/32")]


class FrameTest(unittest.TestCase):
    def test_one_key_per_pad_key(self):
        c = collector.Collector(CFG, clock=lambda: 1)
        c.agent("office")
        f = json.loads(c.frame()[1])
        self.assertEqual((f["v"], f["cols"], f["title"]), (1, 12, "Office keys"))
        self.assertTrue(all(w["type"] == "key" for w in f["widgets"]))
        self.assertEqual(f["widgets"][0]["value"], "Copy")
        self.assertEqual(sum(w["span"] for w in f["widgets"]) % 12, 0, "widgets fill whole rows")
        taps = [w["tap"] for w in f["widgets"] if "tap" in w]
        self.assertEqual(taps, ["p-office", "p-ats"])
        self.assertLess(len(json.dumps(f)), 4096)

    def test_static_sheet(self):
        f = json.loads(collector.Collector(SHEET).frame()[1])
        self.assertEqual([w["value"] for w in f["widgets"]], ["a", "b", "c", "d", "turn · press"])
        self.assertFalse(any("tap" in w for w in f["widgets"]), "one sheet, nothing to pick")

    def test_bad_sheets(self):
        with self.assertRaises(ValueError):
            collector.Collector({"keys": []})
        with self.assertRaises(ValueError):
            collector.Collector({"keys": [[["A", "a"], ["B", "b"]], [["C", "c"]]]})

    def test_profiles_match_pad(self):
        for p in collector.read_profiles(HERE / "fixtures/profiles"):
            self.assertEqual([len(r) for r in p["grid"]], [4] * 4, p["name"])
            self.assertEqual(len(p["knobs"]), 3, p["name"])


class PickTest(unittest.TestCase):
    def test_tap_then_agent_loads(self):
        c = collector.Collector(CFG, clock=lambda: 100)
        self.assertIsNone(c.agent("ats")["want"])
        etag = c.frame()[0]
        self.assertTrue(c.tap("p-office"))
        self.assertFalse(c.tap("p-nope"))
        self.assertFalse(c.tap("../etc"))
        self.assertEqual(json.loads(c.frame()[1])["refresh"], 2, "poll fast while loading")
        self.assertNotEqual(c.frame()[0], etag)
        self.assertEqual(c.agent("ats")["want"], "office")
        self.assertEqual(c.agent("office", "ok")["want"], None)
        f = json.loads(c.frame()[1])
        self.assertEqual(f["title"], "Office keys")
        self.assertEqual(f["widgets"][-1]["value"], "ready")

    def test_failed_load_is_not_retried(self):
        c = collector.Collector(CFG, clock=lambda: 1)
        c.agent("ats")
        c.tap("p-office")
        self.assertEqual(c.agent("ats", "fail")["want"], None)
        self.assertEqual(json.loads(c.frame()[1])["widgets"][-1]["value"], "failed")
        c.tap("p-office")  # a new tap retries
        self.assertEqual(c.agent("ats")["want"], "office")

    def test_long_poll_wakes_on_tap(self):
        c = collector.Collector(CFG)
        c.agent("ats")
        threading.Timer(0.2, c.tap, ["p-office"]).start()
        t = time.monotonic()
        self.assertEqual(c.agent("ats", wait=5)["want"], "office")
        self.assertLess(time.monotonic() - t, 2)

    def test_agent_gets_profiles_and_custom_is_not_wanted(self):
        c = collector.Collector(CFG)
        r = c.agent("custom")
        self.assertEqual(set(r["profiles"]), {"office", "ats"})
        self.assertIsNone(r["want"])
        self.assertIsNone(c.agent("ats")["want"], "a hand-edited layer is never reloaded over")

    def test_offline(self):
        now = [100]
        c = collector.Collector(CFG, clock=lambda: now[0])
        c.agent("ats")
        now[0] += collector.AGENT_GONE + 1
        self.assertEqual(json.loads(c.frame()[1])["widgets"][-1]["value"], "offline")


class HttpTest(unittest.TestCase):
    def serve(self, allow, agent_allow=(), token=None):
        c = collector.Collector(CFG)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), collector.make_handler(c, allow, agent_allow, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return c, "http://127.0.0.1:%d" % srv.server_address[1]

    def code(self, url, **headers):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers)) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_frame_etag(self):
        _, base = self.serve(LOCAL)
        with urllib.request.urlopen(base + "/frame") as r:
            etag = r.headers["ETag"]
        self.assertEqual(self.code(base + "/frame", **{"If-None-Match": etag}), 304)

    def test_device_allowlist(self):
        _, base = self.serve([ipaddress.ip_network("10.0.0.1/32")], LOCAL, "t")
        self.assertEqual(self.code(base + "/frame"), 403)
        self.assertEqual(self.code(base + "/tap/p-office"), 403)

    def test_tap(self):
        c, base = self.serve(LOCAL)
        self.assertEqual(self.code(base + "/tap/p-office"), 204)
        self.assertEqual(c.st["want"], "office")
        self.assertEqual(self.code(base + "/tap/p-nope"), 404)

    def test_agent_needs_token_and_address(self):
        _, base = self.serve(LOCAL, LOCAL, "secret")
        url = base + "/agent?have=ats"
        self.assertEqual(self.code(url), 403)
        self.assertEqual(self.code(url, **{"X-Token": "wrong"}), 403)
        self.assertEqual(self.code(url, **{"X-Token": "secret"}), 200)
        _, base = self.serve(LOCAL, [ipaddress.ip_network("10.0.0.1/32")], "secret")
        self.assertEqual(self.code(base + "/agent?have=ats", **{"X-Token": "secret"}), 403)
        _, base = self.serve(LOCAL, LOCAL, None)
        self.assertEqual(self.code(base + "/agent?have=ats", **{"X-Token": ""}), 403, "no token configured: closed")


if __name__ == "__main__":
    unittest.main()
