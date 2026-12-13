#!/usr/bin/env python3
"""Tests for the keymap collector."""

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

CFG = json.loads((HERE / "config.example.json").read_text())


class KeymapTest(unittest.TestCase):
    def test_frame_shape(self):
        f = collector.build_frame(CFG, now=1)
        self.assertEqual((f["v"], f["cols"]), (1, 4))
        keys = [w for w in f["widgets"] if w["type"] == "text" and w.get("span", 1) == 1]
        self.assertEqual(len(keys), 16, "one widget per key, in pad order")
        self.assertEqual(keys[0]["value"], "Pause")
        self.assertEqual(sum(w.get("span", 1) for w in f["widgets"]) % 4, 0, "widgets fill whole rows")
        for w in f["widgets"]:
            self.assertNotIn(w.get("state"), {"ok", "warn", "crit"}, "a cheat sheet carries no health state")
        self.assertLess(len(json.dumps(f)), 4096)

    def test_short_values_fit_a_column(self):
        # Longer values push a key card to full width on a 1920 px landscape phone.
        for w in collector.build_frame(CFG)["widgets"]:
            if w["type"] == "text" and w.get("span", 1) == 1:
                self.assertLessEqual(len(w["value"]), 9, w)

    def test_bad_sheets(self):
        with self.assertRaises(ValueError):
            collector.build_frame({"keys": []})
        with self.assertRaises(ValueError):
            collector.build_frame({"keys": [[["A", "a"], ["B", "b"]], [["C", "c"]]]})

    def test_etag_ignores_time(self):
        a = collector.Collector(CFG, clock=lambda: 1)
        b = collector.Collector(CFG, clock=lambda: 999)
        self.assertEqual(a.etag, b.etag)

    def test_http(self):
        c = collector.Collector(CFG)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), collector.make_handler(c, [ipaddress.ip_network("127.0.0.1/32")]))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d/frame" % srv.server_address[1]
        try:
            with urllib.request.urlopen(url) as r:
                etag = r.headers["ETag"]
                self.assertEqual(json.loads(r.read())["title"], CFG["title"])
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(urllib.request.Request(url, headers={"If-None-Match": etag}))
            self.assertEqual(e.exception.code, 304)
        finally:
            srv.shutdown()

    def test_allowlist(self):
        c = collector.Collector(CFG)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), collector.make_handler(c, [ipaddress.ip_network("10.0.0.1/32")]))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen("http://127.0.0.1:%d/frame" % srv.server_address[1])
            self.assertEqual(e.exception.code, 403)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
