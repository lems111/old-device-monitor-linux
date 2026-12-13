#!/usr/bin/env python3
"""Keymap collector: a macropad layout as one frame, with a profile picker.

The card shows the pad as it is laid out: a grid of keys (one `key` widget
each), a row for the knobs, then the profiles. Tapping a profile on the
device (`GET /tap/p-<name>`) asks for it; an agent on the computer the pad is
plugged into long-polls `GET /agent`, writes the layer and reports back. The
collector never touches the pad itself. See README.md and
docs/frame-protocol.md. Stdlib only.

Profiles come from `profiles_dir` (one JSON file each, the same files the pad
loader reads) or, without it, from a single static sheet in the config.
"""

import argparse
import hashlib
import hmac
import ipaddress
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

COLS = 12          # grid units: keys span 3 (4 per row), knobs 4 (3 per row)
AGENT_GONE = 120   # seconds without an agent poll before the card says it is offline
ICONS = {"alert", "chat", "clock", "sliders", "power", "chip", "gpu", "memory", "disk", "server",
         "battery", "bolt", "gauge", "pulse"}


def check_profile(p):
    grid = p.get("grid") or []
    if not grid or not grid[0] or any(len(r) != len(grid[0]) for r in grid) or COLS % len(grid[0]):
        raise ValueError("%s: grid rows must all have the same length, dividing %d" % (p.get("name"), COLS))
    return p


def static_profile(cfg):
    """The single-sheet config (keys: rows of [key, action]) as a profile."""
    rows = cfg.get("keys") or []
    if not rows or not rows[0]:
        raise ValueError("keys: need at least one row of [key, action] pairs")
    if any(len(r) != len(rows[0]) for r in rows):
        raise ValueError("keys: every row needs %d keys" % len(rows[0]))
    knobs = [{"label": k[0], "does": " · ".join(x for x in k[1:] if x)} for k in cfg.get("knobs") or []]
    return check_profile({"name": "sheet", "title": cfg.get("title", "Keymap"),
                          "grid": [[[None, key, action] for key, action in r] for r in rows], "knobs": knobs})


def read_profiles(d):
    """Profiles in a directory, in their `order`. AppleDouble files (._*) are skipped."""
    out = []
    for f in sorted(Path(d).glob("*.json")):
        if f.name.startswith("._"):
            continue
        p = json.loads(f.read_text())
        p.setdefault("name", f.stem)
        out.append(check_profile(p))
    if not out:
        raise ValueError("no profiles in %s" % d)
    return sorted(out, key=lambda p: (p.get("order", 99), p["name"]))


def pad_widgets(p):
    span = COLS // len(p["grid"][0])
    w = [{"type": "key", "span": span, "label": str(cell[1] or ""), "value": str(cell[2])}
         for row in p["grid"] for cell in row]
    knobs = p.get("knobs") or []
    for k in knobs:
        w.append({"type": "key", "span": COLS // len(knobs) if COLS % len(knobs) == 0 else COLS,
                  "label": k["label"], "value": k["does"]})
    return w


def picker_widgets(profiles, st, now):
    """One tappable key per profile, then the agent's status."""
    if len(profiles) < 2:
        return []
    span = max(COLS // (len(profiles) + 1), 1)
    online = st["seen"] and now - st["seen"] <= AGENT_GONE
    out = []
    for p in profiles:
        n, short = p["name"], p.get("short", p["name"])
        w = {"type": "key", "span": span, "label": "", "value": short, "tap": "p-" + n}
        if n == st["have"]:
            w["state"] = "ok"
        elif n == st["want"]:
            w["state"] = "crit" if st["error"] else "warn"
        out.append(w)
    if not online:
        word, state = "offline", "unknown"
    elif st["have"] == "":
        word, state = "no pad", "warn"
    elif st["error"]:
        word, state = "failed", "crit"
    elif st["want"] and st["want"] != st["have"]:
        word, state = "loading", "warn"
    else:
        word, state = "ready", "idle"
    out.append({"type": "key", "span": span, "label": "Mac", "value": word, "state": state})
    return out


def build_frame(cfg, profiles, st, now):
    """Frame for the profile on the pad, or the one asked for before the agent reports."""
    by = {p["name"]: p for p in profiles}
    shown = by.get(st["have"]) or by.get(st["want"]) or profiles[0]
    loading = st["want"] and st["want"] != st["have"] and not st["error"]
    frame = {"v": 1, "seq": 1, "ts": int(now), "refresh": 2 if loading else int(cfg.get("refresh", 60)),
             "stale_after": int(cfg.get("stale_after", 4 * 3600)), "title": shown.get("title", "Keymap"),
             "cols": COLS, "widgets": pad_widgets(shown) + picker_widgets(profiles, st, now)}
    if cfg.get("icon") in ICONS:
        frame["icon"] = cfg["icon"]
    return frame


def new_state():
    return {"want": None, "have": None, "seen": 0, "error": ""}


class Collector:
    def __init__(self, cfg, clock=time.time):
        self.cfg, self.clock = cfg, clock
        self.dir = cfg.get("profiles_dir")
        self.cond = threading.Condition()
        self.st = new_state()
        self._stamp = None
        self.profiles = []
        self._load()

    def _load(self):
        if not self.dir:
            self.profiles = [static_profile(self.cfg)]
            return
        stamp = [(f.name, f.stat().st_mtime) for f in sorted(Path(self.dir).glob("*.json"))]
        if stamp != self._stamp:
            self.profiles, self._stamp = read_profiles(self.dir), stamp

    def frame(self):
        with self.cond:
            try:
                self._load()
            except (OSError, ValueError):
                pass  # keep the last good profiles (e.g. the share is briefly away)
            f = build_frame(self.cfg, self.profiles, self.st, self.clock())
        # The ETag covers content only, so the device gets 304 until something changes.
        content = json.dumps({k: v for k, v in f.items() if k != "ts"}, sort_keys=True).encode()
        etag = '"%s"' % hashlib.sha1(content).hexdigest()[:16]
        return etag, json.dumps(f, separators=(",", ":"), ensure_ascii=False).encode()

    def tap(self, tid):
        """A tap from the device. Returns False for an unknown id."""
        name = tid[2:] if tid.startswith("p-") else None
        with self.cond:
            if name not in {p["name"] for p in self.profiles}:
                return False
            self.st["want"], self.st["error"] = name, ""
            self.cond.notify_all()
        return True

    def agent(self, have, result=None, wait=0.0):
        """The agent reports what the pad holds ("" = no pad, "custom" = no profile)
        and how its last load went, then waits up to `wait` s for a different
        profile to be asked for. Returns that name (or None) and the profiles."""
        with self.cond:
            self.st["have"], self.st["seen"] = have, self.clock()
            if result == "fail":
                self.st["error"] = "load failed"
            elif result == "ok" or have == self.st["want"]:
                self.st["error"] = ""
            if self.st["want"] is None and have in {p["name"] for p in self.profiles}:
                self.st["want"] = have

            def pending():
                return bool(self.st["want"] and self.st["want"] != self.st["have"] and not self.st["error"])
            end = time.monotonic() + wait
            while not pending() and time.monotonic() < end:
                self.cond.wait(end - time.monotonic())
            # The profiles themselves go along, so the agent needs no copy of them.
            return {"want": self.st["want"] if pending() else None,
                    "profiles": {p["name"]: p for p in self.profiles if "layer" in p}}


def make_handler(collector, allow, agent_allow=(), token=None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002 - base-class signature
            pass

        def _from(self, nets):
            ip = ipaddress.ip_address(self.client_address[0])
            return not nets or any(ip in n for n in nets)

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/agent":  # the computer with the pad: its own allowlist and a token
                given = self.headers.get("X-Token", "")
                if not token or not agent_allow or not self._from(agent_allow) \
                        or not hmac.compare_digest(given.encode(), token.encode()):
                    return self._send(403, b"")
                q = urllib.parse.parse_qs(url.query)
                try:
                    wait = min(max(float(q.get("wait", ["0"])[0]), 0.0), 55.0)
                except ValueError:
                    return self._send(400, b"")
                body = json.dumps(collector.agent(q.get("have", [""])[0], q.get("result", [None])[0], wait)).encode()
                return self._send(200, body)
            if not self._from(allow):  # everything else: the device only
                return self._send(403, b"")
            if url.path.startswith("/tap/"):
                return self._send(204 if collector.tap(url.path[5:]) else 404, b"")
            if url.path != "/frame":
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
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="JSON config (see config.example.json)")
    ap.add_argument("--once", action="store_true", help="print one frame and exit")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    collector = Collector(cfg)
    if args.once:
        print(collector.frame()[1].decode())
        return
    nets = lambda key: [ipaddress.ip_network(a) for a in cfg.get(key, [])]  # noqa: E731
    server = ThreadingHTTPServer((cfg.get("bind", "127.0.0.1"), int(cfg.get("port", 8794))),
                                 make_handler(collector, nets("allow"), nets("agent_allow"), cfg.get("agent_token")))
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
