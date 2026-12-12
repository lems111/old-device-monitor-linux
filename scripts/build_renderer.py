#!/usr/bin/env python3
"""Build renderer/odm-render.c into a static binary for a device. Stdlib only.

  scripts/build_renderer.py [--target arm-linux-musleabihf] [--host]

Downloads, once, into $ODM_TOOLS (default ~/.cache/odm-tools, kept off network
filesystems because zig unpacks thousands of files) and verifies by SHA-256:
  - zig, used as a self-contained C cross compiler (bundles musl and Linux UAPI headers)
  - stb_truetype.h (public domain), the only third-party code in the binary
Output: build/renderer/odm-render-<target>   (or odm-render-host with --host,
which uses the system cc and supports only the --in/--out screenshot mode).
"""

import argparse
import hashlib
import os
import platform
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(os.environ.get("ODM_TOOLS", Path.home() / ".cache" / "odm-tools"))
OUT = ROOT / "build" / "renderer"
SRC = ROOT / "renderer" / "odm-render.c"

ZIG_VERSION = "0.14.1"
ZIG = {  # from https://ziglang.org/download/index.json
    ("Darwin", "arm64"): ("aarch64-macos", "39f3dc5e79c22088ce878edc821dedb4ca5a1cd9f5ef915e9b3cc3053e8faefa"),
    ("Linux", "x86_64"): ("x86_64-linux", "24aeeec8af16c381934a6cd7d95c807a8cb2cf7df9fa40d359aa884195c4716c"),
}
STB_COMMIT = "6b5799bae8a1fe3792691ef4b72ae26434c3e799"
STB_SHA256 = "428cfe93520f2aed5e413a220b0db5bba5b17e2ebe5a64e4a8efa9eeeb67ec5f"
CFLAGS = ["-std=c11", "-Os", "-Wall", "-Wextra", "-Wno-unused-function", "-ffunction-sections",
          "-fdata-sections", "-Wl,--gc-sections", "-s"]


def fetch(url, dest, sha256):
    if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() == sha256:
        return dest
    print("downloading", url, file=sys.stderr)
    data = urllib.request.urlopen(url, timeout=120).read()
    got = hashlib.sha256(data).hexdigest()
    if got != sha256:
        sys.exit("checksum mismatch for %s: %s" % (url, got))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return dest


MIN_ARCMIN = 16  # smallest readable cap height (ISO 9241-303 / ANSI HFES 100); see docs/theme.md


def min_cap_px(profile, distance_mm=None):
    """Smallest readable capital-letter height in pixels for a device profile's
    "panel" (width, height, diagonal_in, viewing_distance_mm), or None."""
    import math
    panel = profile.get("panel")
    if not panel:
        return None
    mm_px = 25.4 * panel["diagonal_in"] / math.hypot(panel["width"], panel["height"])
    dist = distance_mm or panel["viewing_distance_mm"]
    return math.ceil(dist * math.tan(math.radians(MIN_ARCMIN / 60)) / mm_px)


def zig():
    key = (platform.system(), platform.machine())
    if key not in ZIG:
        sys.exit("no pinned zig for %s/%s; add it to ZIG" % key)
    name, sha = ZIG[key]
    base = "zig-%s-%s" % (name, ZIG_VERSION)
    exe = TOOLS / base / "zig"
    if not exe.exists():
        tar = fetch("https://ziglang.org/download/%s/%s.tar.xz" % (ZIG_VERSION, base),
                    TOOLS / (base + ".tar.xz"), sha)
        with tarfile.open(tar) as t:
            if hasattr(tarfile, "data_filter"):
                t.extractall(TOOLS, filter="data")
            else:  # Python < 3.12; the archive is checksum-verified above
                t.extractall(TOOLS)
        tar.unlink()
    return exe


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", default="arm-linux-musleabihf")
    ap.add_argument("--host", action="store_true", help="build for this machine (screenshot mode only)")
    args = ap.parse_args()

    fetch("https://raw.githubusercontent.com/nothings/stb/%s/stb_truetype.h" % STB_COMMIT,
          TOOLS / "stb_truetype.h", STB_SHA256)
    OUT.mkdir(parents=True, exist_ok=True)
    if args.host:
        out = OUT / "odm-render-host"
        cmd = ["cc"] + [f for f in CFLAGS if not f.startswith("-Wl") and f != "-s"]
    else:
        out = OUT / ("odm-render-" + args.target)
        cmd = [str(zig()), "cc", "-target", args.target, "-static"] + CFLAGS
    cmd += ["-I", str(TOOLS), "-o", str(out), str(SRC), "-lm"]
    subprocess.run(cmd, check=True)
    print(out, out.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
