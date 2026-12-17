#!/usr/bin/env python3
"""Calculator collector: a common four-function calculator as one frame.

The card is a display and a keypad of tappable `key` widgets. Each tap
(`GET /tap/<id>`) updates the state here, because the device keeps none; the
device polls right after a tap, so the new display arrives in one round trip.
Decimal arithmetic, so 0.1 + 0.2 shows 0.3. See README.md and
docs/frame-protocol.md. Stdlib only.
"""

import argparse
import hashlib
import ipaddress
import json
import threading
import time
import urllib.parse
from decimal import Decimal, DivisionByZero, InvalidOperation, Overflow, localcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

COLS = 12   # grid units; the first row is the display beside 4 keys, the rest 4 keys each
DIGITS = 12  # most digits typed or shown
ICONS = {"alert", "chat", "clock", "sliders", "power", "chip", "gpu", "memory", "disk", "server",
         "battery", "bolt", "gauge", "pulse"}
OPS = {"add": "+", "sub": "−", "mul": "×", "div": "÷"}

# Keypad rows: (tap id, face). Taps follow the protocol's [a-z0-9-] rule.
PAD = [
    [("clr", "C"), ("back", "Del"), ("neg", "±"), ("pct", "%")],
    [("k-7", "7"), ("k-8", "8"), ("k-9", "9"), ("op-div", "÷")],
    [("k-4", "4"), ("k-5", "5"), ("k-6", "6"), ("op-mul", "×")],
    [("k-1", "1"), ("k-2", "2"), ("k-3", "3"), ("op-sub", "−")],
    [("k-0", "0"), ("dot", "."), ("eq", "="), ("op-add", "+")],
]
DISPLAY_SPAN = 4  # with the first row's keys at 2 each: a display plus 4 rows fits a landscape page
TAPS = {tid for row in PAD for tid, _ in row}


def fmt(d):
    """A Decimal as the display shows it: no exponent while it fits, trailing zeros dropped."""
    if not d.is_finite():
        return "Error"
    if d == 0:
        return "0"
    whole = d.adjusted() + 1  # digits before the point
    if whole <= DIGITS and d.adjusted() >= -(DIGITS - 4):
        r = d.quantize(Decimal(1).scaleb(-(DIGITS - max(whole, 1))))
        if r == 0:
            return "0"
        if r.adjusted() < DIGITS:  # rounding can add a digit: 999999999999.9
            return format(r.normalize(), "f")
    m, e = format(d, ".%dE" % (DIGITS - 6)).split("E")
    return "%se%d" % (m.rstrip("0").rstrip("."), int(e))


def apply(a, op, b):
    with localcontext() as ctx:
        ctx.prec = DIGITS + 4
        ctx.traps[DivisionByZero] = ctx.traps[InvalidOperation] = ctx.traps[Overflow] = True
        if op == "add":
            return a + b
        if op == "sub":
            return a - b
        if op == "mul":
            return a * b
        return a / b


class Calc:
    """Immediate-execution calculator, like a pocket one: 2 + 3 × 4 = 20."""

    def __init__(self):
        self.clear()

    def clear(self):
        self.entry = "0"     # what the display shows / is being typed
        self.acc = None      # left operand
        self.op = None       # pending operator
        self.typing = False  # entry is being typed (vs. a result shown)
        self.last = None     # (op, operand) for repeating "="
        self.error = False

    def value(self):
        return Decimal(self.entry)

    def press(self, tid):
        if tid == "clr":
            return self.clear()
        if self.error:
            return  # only C leaves the error
        try:
            self._press(tid)
        except ArithmeticError:
            self.clear()
            self.entry, self.error = "Error", True

    def _press(self, tid):
        if tid.startswith("k-") or tid == "dot":
            ch = "." if tid == "dot" else tid[2:]
            if not self.typing:
                self.entry, self.typing = "0", True
                if self.op is None:
                    self.last = None
            if ch == "." and "." in self.entry:
                return
            if len(self.entry.replace("-", "").replace(".", "")) >= DIGITS and ch != ".":
                return
            self.entry = ch if self.entry in ("0", "-0") and ch != "." else self.entry + ch
        elif tid == "back":
            if self.typing:
                self.entry = self.entry[:-1]
                if self.entry in ("", "-"):
                    self.entry = "0"
        elif tid == "neg":
            if self.entry != "0":
                self.entry = self.entry[1:] if self.entry.startswith("-") else "-" + self.entry
        elif tid == "pct":
            v = self.value() / 100
            if self.acc is not None and self.op in ("add", "sub"):
                v = self.acc * v  # 200 + 10 % = 220
            self.entry, self.typing = fmt(v), False
        elif tid.startswith("op-"):
            if self.op and self.typing:
                self.acc = apply(self.acc, self.op, self.value())
                self.entry = fmt(self.acc)
            elif self.op is None:
                self.acc = self.value()
            self.op, self.typing, self.last = tid[3:], False, None
        elif tid == "eq":
            if self.op is not None:
                b = self.value()
                self.last = (self.op, b)
                r = apply(self.acc, self.op, b)
            elif self.last:
                r = apply(self.value(), *self.last)
            else:
                return
            self.entry = fmt(r)
            if self.entry == "Error":
                raise InvalidOperation
            self.acc, self.op, self.typing = None, None, False

    def pending(self):
        """The left side of the sum as a line above the display, e.g. "12 +"."""
        if self.op is None:
            return ""
        return "%s %s" % (fmt(self.acc), OPS[self.op])


def build_frame(cfg, calc, now):
    disp = {"type": "value", "span": DISPLAY_SPAN, "label": calc.pending(), "value": calc.entry}
    if calc.error:
        disp["state"] = "crit"
    keys = []
    for i, row in enumerate(PAD):
        span = (COLS - (DISPLAY_SPAN if i == 0 else 0)) // len(row)
        for tid, face in row:
            k = {"type": "key", "span": span, "label": "", "value": face, "tap": tid}
            if tid.startswith("op-") and tid[3:] == calc.op and not calc.typing:
                k["state"] = "ok"  # the operator waiting for its right side
            keys.append(k)
    frame = {"v": 1, "seq": 1, "ts": int(now), "refresh": int(cfg.get("refresh", 3600)),
             "stale_after": int(cfg.get("stale_after", 7 * 86400)), "title": cfg.get("title", "Calculator"),
             "cols": COLS, "widgets": [disp] + keys}
    if cfg.get("icon") in ICONS:
        frame["icon"] = cfg["icon"]
    return frame


class Collector:
    def __init__(self, cfg, clock=time.time):
        self.cfg, self.clock = cfg, clock
        self.lock = threading.Lock()
        self.calc = Calc()
        self.touched = clock()

    def frame(self):
        with self.lock:
            idle = int(self.cfg.get("clear_after", 0))
            if idle and self.clock() - self.touched > idle:
                self.calc.clear()  # an old sum does not greet the next person
            f = build_frame(self.cfg, self.calc, self.clock())
        # The ETag covers content only, so the device gets 304 until something changes.
        content = json.dumps({k: v for k, v in f.items() if k != "ts"}, sort_keys=True).encode()
        etag = '"%s"' % hashlib.sha1(content).hexdigest()[:16]
        return etag, json.dumps(f, separators=(",", ":"), ensure_ascii=False).encode()

    def tap(self, tid):
        """A tap from the device. Returns False for an unknown id."""
        if tid not in TAPS:
            return False
        with self.lock:
            self.calc.press(tid)
            self.touched = self.clock()
        return True


def make_handler(collector, allow):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002 - base-class signature
            pass

        def do_GET(self):
            ip = ipaddress.ip_address(self.client_address[0])
            if allow and not any(ip in n for n in allow):
                return self._send(403, b"")
            path = urllib.parse.urlsplit(self.path).path
            if path.startswith("/tap/"):
                return self._send(204 if collector.tap(path[5:]) else 404, b"")
            if path != "/frame":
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
    allow = [ipaddress.ip_network(a) for a in cfg.get("allow", [])]
    server = ThreadingHTTPServer((cfg.get("bind", "127.0.0.1"), int(cfg.get("port", 8795))),
                                 make_handler(collector, allow))
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
