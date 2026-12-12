#!/usr/bin/env python3
"""AI-homelab collector: serves one frame document (see docs/frame-protocol.md).

Stdlib only. Samples lazily, on request, at most once per refresh interval, so
the process does no work while no device is polling.
"""

import argparse
import hashlib
import ipaddress
import json
import os
import threading
import time
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FRAME_VERSION = 1
HISTORY = 60  # sparkline points kept per series
FAULT_RETRY = 300  # seconds between sensor retries on a faulted GPU


def read(path):
    """Return a sysfs/proc file's stripped text, or None when unreadable."""
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def read_int(path):
    text = read(path)
    if text is None:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def state_for(value, warn, crit):
    if value is None:
        return "unknown"
    if value >= crit:
        return "crit"
    if value >= warn:
        return "warn"
    return "ok"


# --- sources -----------------------------------------------------------------

def find_card(sys_root, pci):
    """Map a PCI address such as 0000:0a:00.0 to its sysfs device directory."""
    drm = Path(sys_root, "class/drm")
    for card in sorted(drm.glob("card[0-9]*")):
        if "-" in card.name:
            continue
        dev = card / "device"
        if dev.exists() and os.path.basename(os.path.realpath(dev)) == pci:
            return dev
    return None


def hwmon_temp(hwmon, prefer=("junction", "edge")):
    labels = {}
    for label_file in hwmon.glob("temp*_label"):
        labels[(read(label_file) or "").lower()] = label_file.name[: -len("_label")]
    for name in prefer:
        if name in labels:
            milli = read_int(hwmon / (labels[name] + "_input"))
            return None if milli is None else milli / 1000
    milli = read_int(hwmon / "temp1_input")
    return None if milli is None else milli / 1000


def sample_gpu(sys_root, pci, skip_sensors=False):
    """Read one amdgpu card. `fault` means the SMU refused sensor reads.

    With skip_sensors, only VRAM counters are read: on a faulted card every
    SMU read fails and logs a kernel error, so callers back off.
    """
    dev = find_card(sys_root, pci)
    if dev is None:
        return {"present": False}
    # Reading counters on a runtime-suspended GPU would wake it; report sleep.
    if read(dev / "power/runtime_status") == "suspended":
        return {"present": True, "asleep": True}
    out = {
        "present": True,
        "asleep": False,
        "fault": skip_sensors,
        "busy": None,
        "vram_used": read_int(dev / "mem_info_vram_used"),
        "vram_total": read_int(dev / "mem_info_vram_total"),
        "temp": None,
        "power": None,
    }
    if skip_sensors:
        return out
    out["busy"] = read_int(dev / "gpu_busy_percent")
    if out["busy"] is None:
        out["fault"] = True
        return out
    for hwmon in sorted((dev / "hwmon").glob("hwmon*")):
        out["temp"] = hwmon_temp(hwmon)
        micro = read_int(hwmon / "power1_average")
        if micro is None:
            micro = read_int(hwmon / "power1_input")
        out["power"] = None if micro is None else micro / 1e6
        break
    return out


def sample_host(proc_root, disks):
    mem = {}
    for line in (read(Path(proc_root, "meminfo")) or "").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            # meminfo values are kB; keep bytes.
            mem[parts[0].rstrip(":")] = int(parts[1]) * 1024
    load = (read(Path(proc_root, "loadavg")) or "").split()
    out = {
        "load1": float(load[0]) if load else None,
        "cpus": os.cpu_count(),
        "mem_total": mem.get("MemTotal"),
        "mem_used": (mem["MemTotal"] - mem["MemAvailable"]) if "MemAvailable" in mem else None,
        "swap_total": mem.get("SwapTotal"),
        "swap_used": (mem["SwapTotal"] - mem["SwapFree"]) if "SwapFree" in mem else None,
        "disks": [],
    }
    for disk in disks:
        try:
            st = os.statvfs(disk["path"])
            total = st.f_blocks * st.f_frsize
            used = total - st.f_bavail * st.f_frsize
        except OSError:
            total = used = None
        out["disks"].append({"label": disk["label"], "used": used, "total": total})
    return out


def http_json(url, key=None, timeout=2):
    req = urllib.request.Request(url)
    if key:
        req.add_header("Authorization", "Bearer " + key)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def sample_llm(cfg, key):
    """Query the shared-pool front proxy. Never wakes a sleeping model."""
    base = cfg["url"].rstrip("/")
    out = {"up": False, "sleeping": None, "active": None, "queued": None, "model": None}
    try:
        out["up"] = http_json(base + "/health").get("status") == "ok"
    except Exception:
        return out
    if not key:
        return out
    try:
        status = http_json(base + cfg.get("status_path", "/threadline/status"), key)
        out["active"] = status.get("active_requests")
        out["queued"] = status.get("queued_requests")
        children = status.get("children") or []
        if children:
            out["sleeping"] = all(c.get("is_sleeping") is True for c in children)
    except Exception:
        pass
    try:
        models = http_json(base + "/v1/models", key).get("data") or []
        out["model"] = models[0]["id"] if models else None
    except Exception:
        pass
    return out


# --- frame -------------------------------------------------------------------

def gb(n):
    return None if n is None else round(n / 1e9, 1)


def gpu_widgets(name, owner, g, history, per):
    """One GPU as rows of widgets that together span per columns."""
    if not g["present"]:
        head = {"type": "status", "label": name, "value": "missing", "state": "crit"}
        g, off = {}, "unknown"
    elif g["asleep"]:
        head = {"type": "status", "label": name, "value": "asleep", "state": "idle"}
        g, off = {}, "idle"  # reading its sensors would wake it
    elif g["fault"]:
        head = {"type": "status", "label": name, "value": "sensor fault", "state": "crit"}
        off = None
    else:
        head = {"type": "status", "label": name, "value": owner or "gpu", "state": state_for(g["temp"], 90, 100)}
        off = None
    head["icon"] = "gpu"
    if owner and head["value"] != owner:
        head["detail"] = owner
    used, total, temp, power = (g.get(k) for k in ("vram_used", "vram_total", "temp", "power"))
    vram_pct = 100 * used / total if used and total else None
    vram = {"type": "bar", "label": "VRAM", "icon": "memory", "value": gb(used), "max": gb(total), "unit": "GB",
            "state": off or state_for(vram_pct, 90, 97)}
    busy = {"type": "sparkline", "label": "Busy", "icon": "pulse", "values": list(history[name]), "max": 100, "unit": "%",
            "state": off or ("ok" if g.get("busy") is not None else "unknown")}
    tval = {"type": "value", "label": "Temp", "icon": "thermo", "value": None if temp is None else round(temp), "unit": "°C",
            "state": off or state_for(temp, 90, 100)}
    pval = {"type": "value", "label": "Power", "icon": "bolt", "value": None if power is None else round(power), "unit": "W",
            "state": off or ("unknown" if power is None else "ok")}
    if per >= 3:
        rows = [[(head, per)], [(busy, per - 1), (tval, 1)], [(vram, per - 1), (pval, 1)]]
    else:
        rows = [[(head, per)], [(busy, per)], [(vram, per)], [(tval, per // 2), (pval, per - per // 2)]]
    return [[dict(w, span=s) for w, s in row] for row in rows]


def build_widgets(cfg, gpus, host, llm, history, cols=6):
    """Widgets for a grid of cols columns, GPUs first so they share one card.
    GPUs sit side by side, sharing rows (status, busy and temperature, VRAM
    and power), as many abreast as get at least 3 columns each; the rest wrap
    to further bands below. The LLM and the host follow."""
    w = []
    abreast = max(1, min(len(gpus), cols // 3))
    for i in range(0, len(gpus), abreast):
        n = min(abreast, len(gpus) - i)
        band = [gpu_widgets(c["label"], c.get("owner", ""), g, history, cols // n + (k < cols % n))
                for k, (c, g) in enumerate(zip(cfg["gpus"][i:i + n], gpus[i:i + n]))]
        for r in range(len(band[0])):
            for rows in band:
                w.extend(rows[r])

    if not llm["up"]:
        llm_state, llm_text = "crit", "down"
    elif llm["active"]:
        llm_state, llm_text = "ok", "busy"
    elif llm["sleeping"]:
        llm_state, llm_text = "idle", "asleep"
    else:
        llm_state, llm_text = "ok", "ready"
    half = cols // 2 if cols >= 4 else cols
    w.append({"type": "status", "label": "LLM", "icon": "chat", "value": llm_text, "state": llm_state,
              "detail": llm["model"] or "-", "span": half})
    w.append({"type": "value", "label": "Requests",
              "value": "-" if llm["active"] is None else "%d / %d" % (llm["active"], llm["queued"] or 0),
              "unit": "active / queued", "span": cols - half if cols >= 4 else cols})

    load_pct = 100 * host["load1"] / host["cpus"] if host["load1"] is not None and host["cpus"] else None
    w.append({"type": "value", "label": "Load", "icon": "gauge", "value": host["load1"], "state": state_for(load_pct, 80, 100)})
    for label, icon, used, total, warn in (("RAM", "memory", host["mem_used"], host["mem_total"], 85),
                                           ("Swap", "disk", host["swap_used"], host["swap_total"], 75)):
        pct = 100 * used / total if used is not None and total else None
        w.append({"type": "bar", "label": label, "icon": icon, "value": gb(used), "max": gb(total), "unit": "GB",
                  "state": state_for(pct, warn, 95)})
    for d in host["disks"]:
        pct = 100 * d["used"] / d["total"] if d["used"] is not None and d["total"] else None
        w.append({"type": "bar", "label": d["label"], "icon": "disk", "value": gb(d["used"]), "max": gb(d["total"]),
                  "unit": "GB", "state": state_for(pct, 85, 95)})
    if cols >= 6:  # Load, RAM and Swap share a row; disks two to a row
        nd = len(host["disks"])
        for x in w[len(w) - nd - 3:len(w) - nd]:
            x["span"] = cols // 3
        for k, x in enumerate(w[len(w) - nd:]):
            x["span"] = cols if k == nd - 1 and nd % 2 else cols // 2
    return w


class Collector:
    def __init__(self, cfg, sys_root="/sys", proc_root="/proc"):
        self.cfg = cfg
        self.sys_root = sys_root
        self.proc_root = proc_root
        self.refresh = int(cfg.get("refresh", 5))
        self.lock = threading.Lock()
        self.history = {g["label"]: deque(maxlen=HISTORY) for g in cfg["gpus"]}
        self.fault_until = {}
        self.sampled_at = 0.0
        self.body = b""
        self.etag = ""
        self.seq = 0
        key_file = cfg.get("llm", {}).get("key_file")
        self.key = read(key_file) if key_file else None

    def frame(self):
        """Return (etag, body); resample only if the cached frame is due."""
        with self.lock:
            now = time.time()
            if now - self.sampled_at >= self.refresh or not self.body:
                self._sample(now)
            return self.etag, self.body

    def _sample(self, now):
        gpus = []
        for g_cfg in self.cfg["gpus"]:
            pci = g_cfg["pci"]
            g = sample_gpu(self.sys_root, pci, skip_sensors=now < self.fault_until.get(pci, 0))
            if g.get("fault") and now >= self.fault_until.get(pci, 0):
                self.fault_until[pci] = now + FAULT_RETRY
            gpus.append(g)
        for g_cfg, g in zip(self.cfg["gpus"], gpus):
            busy = g.get("busy")
            self.history[g_cfg["label"]].append(0 if g.get("asleep") else busy)
        host = sample_host(self.proc_root, self.cfg.get("disks", []))
        llm = sample_llm(self.cfg["llm"], self.key) if "llm" in self.cfg else {
            "up": False, "sleeping": None, "active": None, "queued": None, "model": None}
        cols = int(self.cfg.get("cols", 6))
        widgets = build_widgets(self.cfg, gpus, host, llm, self.history, cols)
        content = json.dumps(widgets, separators=(",", ":"), ensure_ascii=False)
        etag = '"%s"' % hashlib.sha1(content.encode()).hexdigest()[:16]
        if etag != self.etag:
            self.seq += 1
        frame = {
            "v": FRAME_VERSION,
            "seq": self.seq,
            "ts": int(now),
            "refresh": self.refresh,
            "stale_after": self.refresh * 3,
            "title": self.cfg.get("title", "AI homelab"),
            "icon": "server",
            "cols": cols,
            "widgets": widgets,
        }
        self.body = json.dumps(frame, separators=(",", ":"), ensure_ascii=False).encode()
        self.etag = etag
        self.sampled_at = now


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
    ap.add_argument("--once", action="store_true", help="print one frame and exit")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    collector = Collector(cfg)
    if args.once:
        print(collector.frame()[1].decode())
        return
    allow = [ipaddress.ip_network(a) for a in cfg.get("allow", [])]
    server = ThreadingHTTPServer((cfg.get("bind", "127.0.0.1"), int(cfg.get("port", 8792))),
                                 make_handler(collector, allow))
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
