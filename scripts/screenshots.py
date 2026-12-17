#!/usr/bin/env python3
"""Render the README screenshots from the repository's fixtures.

  scripts/screenshots.py [--device oneplus-bacon] [--out docs/screenshots]

The host build of the renderer draws each card exactly as the device does
(same code, fonts, size, rotation and type floor) into a PPM, which is saved
as PNG. Only fixtures with made-up identifiers are used, so the images are
safe to publish, and the time is fixed so reruns give the same files.
"""

import argparse
import json
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_renderer as br  # noqa: E402
import check_theme  # noqa: E402

ROOT = br.ROOT
AI = ROOT / "renderer/fixtures/theme-sample.json"
WEATHER = ROOT / "frontends/weather/fixtures/frame.json"
KEYMAP = ROOT / "frontends/keymap/fixtures/frame.json"
CALC = ROOT / "frontends/calculator/fixtures/frame.json"
POWER = ROOT / "renderer/fixtures/power_supply"
CLOCK = 1797086880  # Sat 2026-12-12 2:48 PM; TZ is UTC below

# name: (theme, extra renderer arguments). Frontends: 0 AI homelab, 1 weather, 2 keymap, 3 calculator.
SHOTS = {
    "ai-homelab": ("cyberpunk", []),
    "ai-homelab-2": ("cyberpunk", ["--page", "1"]),
    "weather": ("cyberpunk", ["--src", "1"]),
    "weather-forecast": ("cyberpunk", ["--src", "1", "--page", "1"]),
    "keymap": ("cyberpunk", ["--src", "2"]),
    "calculator": ("cyberpunk", ["--src", "3"]),
    "battery": ("cyberpunk", ["--screen", "battery"]),
    "clock": ("cyberpunk", ["--screen", "clock"]),
    "overview": ("cyberpunk", ["--screen", "grid"]),
    "settings": ("cyberpunk", ["--screen", "settings", "--brightness", "60"]),
    "theme-dark": ("dark", []),
    "theme-light": ("light", []),
    "theme-epaper": ("epaper", ["--src", "1"]),
}


def ppm_to_png(ppm, png):
    data = ppm.read_bytes()
    parts = data.split(maxsplit=4)  # P6, width, height, maxval, pixels
    if parts[0] != b"P6" or parts[3] != b"255":
        raise ValueError("%s: not an 8-bit P6 PPM" % ppm)
    w, h, px = int(parts[1]), int(parts[2]), parts[4]
    rows = b"".join(b"\0" + px[y * w * 3:(y + 1) * w * 3] for y in range(h))

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    png.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                    + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def png_pixels(png):
    """Raw scanlines of a PNG written by ppm_to_png, for comparing images."""
    data, pos, idat = png.read_bytes(), 8, b""
    while pos < len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        if kind == b"IDAT":
            idat += data[pos + 8:pos + 8 + n]
        pos += 12 + n
    return data[16:24], zlib.decompress(idat)


def render(out, device="oneplus-bacon", quiet=False):
    """Render every screenshot into out; returns the PNG paths."""
    profile = json.loads((ROOT / "devices" / device / "image.json").read_text())
    panel = profile["panel"]
    power = ",".join("%d:%d" % (r, mw) for r, mw in profile.get("backlight_power", []))
    br.fetch("https://raw.githubusercontent.com/nothings/stb/%s/stb_truetype.h" % br.STB_COMMIT,
             br.TOOLS / "stb_truetype.h", br.STB_SHA256)
    tmp = Path(tempfile.mkdtemp())
    exe = tmp / "odm-render-host"
    subprocess.run(["cc", "-std=c11", "-Os", "-Wno-unused-function", "-I", str(br.TOOLS),
                    "-o", str(exe), str(br.SRC), "-lm"], check=True)

    base = [str(exe), "--in", str(AI), "--in", str(WEATHER), "--in", str(KEYMAP), "--in", str(CALC), "--font-dir", str(check_theme.fonts()),
            "--size", "%dx%d" % (panel["width"], panel["height"]), "--min-cap", str(br.min_cap_px(profile)),
            "--power-supply", str(POWER), "--clock", str(CLOCK)]
    if profile.get("rotate"):
        base += ["--rotate", str(profile["rotate"])]
    if power:
        base += ["--backlight-power", power]

    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, (theme, extra) in SHOTS.items():
        ppm, png = tmp / (name + ".ppm"), out / (name + ".png")
        subprocess.run(base + ["--theme", theme, "--out", str(ppm)] + extra, check=True,
                       env={"TZ": "UTC", "PATH": "/usr/bin:/bin"}, stderr=subprocess.DEVNULL)
        ppm_to_png(ppm, png)
        paths.append(png)
        if not quiet:
            print("%-18s %6.0f KB" % (name, png.stat().st_size / 1024))
    return paths


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", default="oneplus-bacon")
    ap.add_argument("--out", type=Path, default=ROOT / "docs/screenshots")
    args = ap.parse_args()
    render(args.out, args.device)


if __name__ == "__main__":
    main()
