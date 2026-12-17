#!/usr/bin/env python3
"""Tests for the calculator collector."""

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

LOCAL = [ipaddress.ip_network("127.0.0.1/32")]
NAMES = {"+": "op-add", "-": "op-sub", "*": "op-mul", "/": "op-div", "=": "eq", ".": "dot",
         "C": "clr", "n": "neg", "%": "pct", "<": "back"}


def run(keys):
    """Press keys given as a string ("12+3=") and return what the display shows."""
    c = collector.Calc()
    for ch in keys:
        c.press(NAMES.get(ch) or "k-" + ch)
    return c.entry


class CalcTest(unittest.TestCase):
    def test_arithmetic(self):
        self.assertEqual(run("12+30="), "42")
        self.assertEqual(run("7-10="), "-3")
        self.assertEqual(run("6*7="), "42")
        self.assertEqual(run("1/4="), "0.25")
        self.assertEqual(run(".1+.2="), "0.3", "decimal, not binary floats")
        self.assertEqual(run("1/3="), "0.33333333333")
        self.assertEqual(run("2/3="), "0.66666666667")

    def test_chain_is_left_to_right(self):
        self.assertEqual(run("2+3*4="), "20")
        self.assertEqual(run("2+3*"), "5", "the running total shows when the next operator is pressed")

    def test_repeat_equals_and_operator_change(self):
        self.assertEqual(run("2+3==="), "11")
        self.assertEqual(run("9+-4="), "5", "a second operator replaces the first")

    def test_edit_keys(self):
        self.assertEqual(run("123<"), "12")
        self.assertEqual(run("5<<"), "0")
        self.assertEqual(run("5n"), "-5")
        self.assertEqual(run("1..5"), "1.5")
        self.assertEqual(run("50%"), "0.5")
        self.assertEqual(run("200+10%="), "220")
        self.assertEqual(run("12+3C"), "0")

    def test_limits_and_errors(self):
        self.assertEqual(run("9" * 20), "9" * collector.DIGITS)
        self.assertEqual(run("1/0="), "Error")
        self.assertEqual(run("1/0=5+"), "Error", "only C leaves an error")
        self.assertEqual(run("1/0=C7"), "7")
        self.assertEqual(run("999999999999*999999999999="), "1e24")
        self.assertEqual(run("123456789*1000000="), "1.234568e14")
        self.assertEqual(run("1/1000000=/1000000="), "1e-12")
        self.assertEqual(run("1/100000000="), "0.00000001")
        self.assertEqual(run("999999999999+.9="), "1e12", "rounding past 12 digits")

    def test_new_number_after_result(self):
        self.assertEqual(run("2+3=7"), "7")
        self.assertEqual(run("2+3=+1="), "6")


class FrameTest(unittest.TestCase):
    def test_shape(self):
        c = collector.Collector({}, clock=lambda: 1)
        f = json.loads(c.frame()[1])
        self.assertEqual((f["v"], f["cols"], f["title"]), (1, 12, "Calculator"))
        self.assertEqual(f["widgets"][0]["type"], "value")
        self.assertEqual(sum(w["span"] for w in f["widgets"]) % 12, 0, "widgets fill whole rows")
        taps = [w["tap"] for w in f["widgets"] if "tap" in w]
        self.assertEqual(len(taps), 20)
        for t in taps:
            self.assertRegex(t, r"^[a-z0-9-]{1,31}$")
        self.assertLess(len(json.dumps(f)), 4096)

    def test_tap_changes_frame(self):
        c = collector.Collector({}, clock=lambda: 1)
        etag = c.frame()[0]
        self.assertEqual(c.frame()[0], etag, "same content, same ETag")
        for t in ("k-1", "k-2", "op-add"):
            self.assertTrue(c.tap(t))
        f = json.loads(c.frame()[1])
        self.assertNotEqual(c.frame()[0], etag)
        self.assertEqual((f["widgets"][0]["label"], f["widgets"][0]["value"]), ("12 +", "12"))
        self.assertEqual([w["value"] for w in f["widgets"] if w.get("state") == "ok"], ["+"])
        self.assertFalse(c.tap("k-x"))
        self.assertFalse(c.tap("../etc"))

    def test_error_is_crit(self):
        c = collector.Collector({})
        for t in ("k-1", "op-div", "k-0", "eq"):
            c.tap(t)
        self.assertEqual(json.loads(c.frame()[1])["widgets"][0]["state"], "crit")

    def test_clear_after_idle(self):
        now = [100]
        c = collector.Collector({"clear_after": 60}, clock=lambda: now[0])
        c.tap("k-7")
        self.assertEqual(json.loads(c.frame()[1])["widgets"][0]["value"], "7")
        now[0] += 61
        self.assertEqual(json.loads(c.frame()[1])["widgets"][0]["value"], "0")


class HttpTest(unittest.TestCase):
    def serve(self, allow):
        c = collector.Collector({})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), collector.make_handler(c, allow))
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

    def test_tap(self):
        c, base = self.serve(LOCAL)
        self.assertEqual(self.code(base + "/tap/k-9"), 204)
        self.assertEqual(c.calc.entry, "9")
        self.assertEqual(self.code(base + "/tap/nope"), 404)
        self.assertEqual(self.code(base + "/other"), 404)

    def test_allowlist(self):
        _, base = self.serve([ipaddress.ip_network("10.0.0.1/32")])
        self.assertEqual(self.code(base + "/frame"), 403)
        self.assertEqual(self.code(base + "/tap/k-1"), 403)


if __name__ == "__main__":
    unittest.main()
