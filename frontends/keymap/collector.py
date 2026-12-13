#!/usr/bin/env python3
"""Keymap collector: serves a macropad layer cheat sheet as one frame document.

The sheet is static: it is built once from the config (see config.example.json)
and served with a fixed ETag, so a device polling it gets 304s and never
redraws. Stdlib only. See docs/frame-protocol.md.
"""

import argparse
import hashlib
import ipaddress
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ICONS = {"alert", "chat", "clock", "sliders", "power", "chip", "gpu", "memory", "disk", "server",
         "battery", "bolt", "gauge", "pulse"}


def build_frame(cfg, now=None):
    """Turn the config into a version 1 frame. Raises ValueError on a bad sheet."""
    rows = cfg.get("keys") or []
    cols = max((len(r) for r in rows), default=0)
    if not cols:
        raise ValueError("keys: need at least one row of [key, action] pairs")
    widgets = []
    if cfg.get("subtitle"):
        widgets.append({"type": "status", "span": cols, "label": cfg["subtitle"], "value": cfg.get("subtitle_value", ""),
                        "state": "idle"})
    for r in rows:
        if len(r) != cols:
            raise ValueError("keys: every row needs %d keys" % cols)
        for key, action in r:
            widgets.append({"type": "text", "label": str(key), "value": str(action)})
    knobs = cfg.get("knobs") or []
    if knobs:
        widgets.append({"type": "status", "span": cols, "label": "Knobs", "value": cfg.get("knobs_note", ""),
                        "state": "idle", "icon": "sliders"})
        span = cols // len(knobs) if cols % len(knobs) == 0 else cols
        for name, turn, press in knobs:
            widgets.append({"type": "text", "span": span, "label": "%s · turn: %s" % (name, turn),
                            "value": "Press: %s" % press})
    frame = {"v": 1, "seq": 1, "ts": int(now if now is not None else time.time()),
             "refresh": int(cfg.get("refresh", 3600)), "stale_after": int(cfg.get("stale_after", 4 * 3600)),
             "title": cfg.get("title", "Keymap"), "cols": cols, "widgets": widgets}
    if cfg.get("icon") in ICONS:
        frame["icon"] = cfg["icon"]
    return frame


class Collector:
    def __init__(self, cfg, clock=time.time):
        frame = build_frame(cfg, clock())
        # The ETag covers content only, so restarts don't force a redraw.
        content = json.dumps({k: v for k, v in frame.items() if k != "ts"}, sort_keys=True).encode()
        self.etag = '"%s"' % hashlib.sha1(content).hexdigest()[:16]
        self.clock = clock
        self.frame_doc = frame

    def frame(self):
        # ts is refreshed so the device's staleness check sees a live collector.
        self.frame_doc["ts"] = int(self.clock())
        return self.etag, json.dumps(self.frame_doc, separators=(",", ":"), ensure_ascii=False).encode()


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
            if self.headers.get("If-None-Match") == collector.etag:
                return self._send(304, b"", collector.etag)
            etag, body = collector.frame()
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
    ap.add_argument("--once", action="store_true", help="print one frame and exit")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    collector = Collector(cfg)
    if args.once:
        print(collector.frame()[1].decode())
        return
    allow = [ipaddress.ip_network(a) for a in cfg.get("allow", [])]
    server = ThreadingHTTPServer((cfg.get("bind", "127.0.0.1"), int(cfg.get("port", 8794))),
                                 make_handler(collector, allow))
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()