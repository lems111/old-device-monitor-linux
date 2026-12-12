"""Offline tests for the collector against a fake sysfs/proc tree."""

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import collector

PCI_AWAKE = "0000:0a:00.0"
PCI_ASLEEP = "0000:0b:00.0"


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def fake_card(sys_root, card, pci, suspended=False):
    dev = sys_root / "devices" / pci
    write(dev / "power/runtime_status", "suspended" if suspended else "active")
    write(dev / "gpu_busy_percent", "42")
    write(dev / "mem_info_vram_used", str(8 * 10**9))
    write(dev / "mem_info_vram_total", str(32 * 10**9))
    hw = dev / "hwmon/hwmon3"
    write(hw / "temp1_label", "edge")
    write(hw / "temp1_input", "40000")
    write(hw / "temp2_label", "junction")
    write(hw / "temp2_input", "55000")
    write(hw / "power1_average", "120000000")
    drm = sys_root / "class/drm" / card
    drm.mkdir(parents=True)
    os.symlink(dev, drm / "device")


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.sys = root / "sys"
        self.proc = root / "proc"
        fake_card(self.sys, "card1", PCI_AWAKE)
        fake_card(self.sys, "card0", PCI_ASLEEP, suspended=True)
        write(self.proc / "meminfo", "MemTotal: 1000 kB\nMemAvailable: 250 kB\n"
              "SwapTotal: 100 kB\nSwapFree: 10 kB\n")
        write(self.proc / "loadavg", "3.50 3.00 2.00 1/100 1\n")
        self.cfg = {
            "refresh": 5,
            "gpus": [{"pci": PCI_AWAKE, "label": "GPU0", "owner": "llama.cpp"},
                     {"pci": PCI_ASLEEP, "label": "GPU1"},
                     {"pci": "0000:99:00.0", "label": "GPU2"}],
            "disks": [{"path": str(root), "label": "Models"}],
        }

    def tearDown(self):
        self.tmp.cleanup()

    def frame(self):
        c = collector.Collector(self.cfg, str(self.sys), str(self.proc))
        return c, json.loads(c.frame()[1])

    def test_gpu_values(self):
        g = collector.sample_gpu(str(self.sys), PCI_AWAKE)
        self.assertEqual(g["busy"], 42)
        self.assertEqual(g["temp"], 55.0)  # junction preferred over edge
        self.assertEqual(g["power"], 120.0)

    def test_suspended_gpu_is_not_read(self):
        g = collector.sample_gpu(str(self.sys), PCI_ASLEEP)
        self.assertEqual(g, {"present": True, "asleep": True})

    def test_frame_shape(self):
        _, f = self.frame()
        self.assertEqual(f["v"], 1)
        self.assertEqual(f["stale_after"], 15)
        by_label = {}
        for w in f["widgets"]:
            by_label.setdefault(w["label"], w)
            self.assertIn(w["type"], {"text", "value", "bar", "sparkline", "status"})
        self.assertEqual(by_label["LLM"]["state"], "crit")  # no llm configured
        self.assertEqual(by_label["GPU1"]["value"], "asleep")
        self.assertEqual(by_label["GPU2"]["value"], "missing")
        self.assertEqual(by_label["RAM"]["state"], "ok")    # 75 %
        self.assertEqual(by_label["Swap"]["state"], "warn")  # 90 %

    def test_gpus_share_rows(self):
        _, f = self.frame()
        cols, ws = f["cols"], f["widgets"]
        # GPU0 and GPU1 abreast, half the grid each; GPU2 wraps below.
        self.assertEqual([w["label"] for w in ws[:2]], ["GPU0", "GPU1"])
        self.assertEqual([w["span"] for w in ws[:2]], [cols // 2, cols // 2])
        row, used = [], 0
        for w in ws:  # every row is filled exactly, so the GPUs stay aligned
            used += w["span"]
            self.assertLessEqual(used, cols)
            if used == cols:
                used = 0
        self.assertEqual(used, 0)
        # An asleep GPU keeps its rows, without values its sensors would wake for.
        temps = [w for w in ws if w["label"] == "Temp"]
        self.assertEqual(temps[1]["state"], "idle")
        self.assertIsNone(temps[1]["value"])

    def test_cached_within_refresh_and_seq_stable(self):
        c, f1 = self.frame()
        etag1, body1 = c.frame()
        etag2, body2 = c.frame()
        self.assertIs(body1, body2)  # no resample inside the interval
        c.sampled_at = 0
        etag3, _ = c.frame()
        f3 = json.loads(c.body)
        # Sparkline history grew, so content and seq changed.
        self.assertNotEqual(etag1, etag3)
        self.assertEqual(f3["seq"], f1["seq"] + 1)

    def test_faulted_gpu_backs_off(self):
        busy = self.sys / "devices" / PCI_AWAKE / "gpu_busy_percent"
        busy.unlink()  # a faulted SMU fails this read
        c = collector.Collector(self.cfg, str(self.sys), str(self.proc))
        f = json.loads(c.frame()[1])
        gpu0 = next(w for w in f["widgets"] if w["label"] == "GPU0")
        self.assertEqual(gpu0["value"], "sensor fault")
        self.assertGreater(c.fault_until[PCI_AWAKE], c.sampled_at)
        write(busy, "7")
        c.sampled_at = 0  # next sample is due, but the retry window is not over
        c.frame()
        self.assertIn("sensor fault", c.body.decode())
        c.fault_until[PCI_AWAKE] = 0
        c.sampled_at = 0
        c.frame()
        self.assertNotIn("sensor fault", c.body.decode())

    def test_http_etag_and_allow(self):
        c = collector.Collector(self.cfg, str(self.sys), str(self.proc))
        allow = [collector.ipaddress.ip_network("127.0.0.1/32")]
        server = ThreadingHTTPServer(("127.0.0.1", 0), collector.make_handler(c, allow))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d/frame" % server.server_port
        try:
            with urllib.request.urlopen(url) as r:
                etag = r.headers["ETag"]
                self.assertEqual(json.load(r)["v"], 1)
            req = urllib.request.Request(url, headers={"If-None-Match": etag})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req)
            self.assertEqual(cm.exception.code, 304)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(url.replace("/frame", "/x"))
            self.assertEqual(cm.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_denied_client(self):
        c = collector.Collector(self.cfg, str(self.sys), str(self.proc))
        allow = [collector.ipaddress.ip_network("10.0.0.1/32")]
        server = ThreadingHTTPServer(("127.0.0.1", 0), collector.make_handler(c, allow))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen("http://127.0.0.1:%d/frame" % server.server_port)
            self.assertEqual(cm.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
