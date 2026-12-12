#!/usr/bin/env python3
"""Check that the renderer follows the theme in docs/theme.md.

  scripts/check_theme.py [--device oneplus-bacon] [--frame FILE] [--distance-mm N]
                         [--theme NAME] [--keep DIR]

Builds a host copy of the renderer with -DODM_TRACE, which logs every text run
(font, pixel size, color, background under it). For every theme (or just
--theme) it renders every dashboard page (fresh, and stale), the battery and
clock cards and the settings screen from renderer/fixtures/theme-sample.json, with the same --min-cap the
installer passes for this device and distance, then checks each text run:

  color     text and background are colors of that theme in odm-render.c
            (the clock card: of clock_face, its fixed white-on-black face)
  contrast  active text is at least 4.5:1 (disabled text is exempt;
            text on the dimmed stale screen is reported, not failed)
  size      capital letters are at least 16 arcminutes tall at the device's
            viewing distance (fail), and 20 arcminutes is preferred (warn)

Panel size and viewing distance come from devices/<device>/image.json "panel".
Fonts are fetched once, pinned by checksum, into $ODM_TOOLS. Exit 1 on failure.
"""
import argparse
import math
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_renderer as br  # noqa: E402

ROOT = br.ROOT
FIXTURE = ROOT / "renderer" / "fixtures" / "theme-sample.json"
AOSP = "https://android.googlesource.com/platform/frameworks/base/+/refs/tags/android-4.4_r1/data/fonts/%s?format=TEXT"
FONTS = {  # same files as Alpine's font-droid package on the device
    "DroidSans.ttf": "f51b88945f4c1b236f44b8d55a2d304316869127e95248c435c23f1e4142a7db",
    "DroidSans-Bold.ttf": "2f529a3e60c007979d95d29794c3660694217fb882429fb33919d2245fe969e9",
}
MIN_ARCMIN, PREFERRED_ARCMIN, MIN_CONTRAST = 16, 20, 4.5
MIN_ICON_CONTRAST = 3  # WCAG 1.4.11, non-text contrast


def fonts():
    import base64
    import hashlib
    import urllib.request
    d = br.TOOLS / "fonts"
    for name, sha in FONTS.items():
        p = d / name
        if p.exists() and hashlib.sha256(p.read_bytes()).hexdigest() == sha:
            continue
        print("downloading", name, file=sys.stderr)
        data = base64.b64decode(urllib.request.urlopen(AOSP % name, timeout=60).read())
        if hashlib.sha256(data).hexdigest() != sha:
            sys.exit("checksum mismatch for " + name)
        d.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return d


def cap_ratio(path):
    """Capital-letter height as a fraction of stb_truetype's pixel height (ascent - descent)."""
    b = path.read_bytes()
    t = {}
    for i in range(struct.unpack(">H", b[4:6])[0]):
        tag, _, off, ln = struct.unpack(">4sIII", b[12 + 16 * i:28 + 16 * i])
        t[tag] = b[off:off + ln]
    asc, desc = struct.unpack(">hh", t[b"hhea"][4:8])
    cap = struct.unpack(">h", t[b"OS/2"][88:90])[0]
    return cap / (asc - desc)


def themes():
    """{name: {color: token}} from the themes[] table in odm-render.c."""
    out = {}
    for name, body in re.findall(r'\{\.name = "(\w+)",(.*?)\}', br.SRC.read_text(), re.S):
        cols = re.findall(r"\.(\w+) = 0x([0-9a-fA-F]{6})", body)
        out[name] = {}
        for k, v in reversed(cols):  # first token wins when two share a color
            out[name][int(v, 16)] = "C_" + k.upper()
    return out


def make_shade(bg):
    """Same as shade() in odm-render.c: a quarter of the way from bg to c."""
    def shade(c):
        o = 0
        for s in (0, 8, 16):
            b, x = (bg >> s) & 255, (c >> s) & 255
            o |= (b + int((x - b) / 4)) << s
        return o
    return shade


def luminance(c):
    ch = [((c >> s) & 255) / 255 for s in (16, 8, 0)]
    ch = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in ch]
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]


def contrast(a, b):
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", default="oneplus-bacon")
    ap.add_argument("--frame", type=Path, default=FIXTURE)
    ap.add_argument("--distance-mm", type=int, help="override the profile's viewing distance")
    ap.add_argument("--theme", help="check only this theme")
    ap.add_argument("--keep", type=Path, help="save the rendered screens (PPM) here")
    args = ap.parse_args()

    import json
    profile = json.loads((ROOT / "devices" / args.device / "image.json").read_text())
    panel = profile["panel"]
    dist = args.distance_mm or panel["viewing_distance_mm"]
    px_mm = 25.4 * panel["diagonal_in"] / math.hypot(panel["width"], panel["height"])
    power = ",".join("%d:%d" % (r, mw) for r, mw in profile.get("backlight_power", []))

    fdir = fonts()
    ratio = {"regular": cap_ratio(fdir / "DroidSans.ttf"), "bold": cap_ratio(fdir / "DroidSans-Bold.ttf")}
    all_themes = themes()
    clock = all_themes.pop("clock")
    if args.theme and args.theme not in all_themes:
        sys.exit("unknown theme %s; have %s" % (args.theme, ", ".join(all_themes)))
    out = args.keep or Path(tempfile.mkdtemp())
    out.mkdir(parents=True, exist_ok=True)
    br.fetch("https://raw.githubusercontent.com/nothings/stb/%s/stb_truetype.h" % br.STB_COMMIT,
             br.TOOLS / "stb_truetype.h", br.STB_SHA256)
    exe = out / "odm-render-trace"
    subprocess.run(["cc", "-std=c11", "-Os", "-Wall", "-Wextra", "-Wno-unused-function", "-DODM_TRACE",
                    "-I", str(br.TOOLS), "-o", str(exe), str(br.SRC), "-lm"], check=True)

    base = ["--in", str(args.frame), "--font-dir", str(fdir), "--size", "%dx%d" % (panel["width"], panel["height"]),
            "--min-cap", str(br.min_cap_px(profile, dist))]
    if profile.get("rotate"):
        base += ["--rotate", str(profile["rotate"])]
    def need_px(font, arcmin):
        return math.ceil(dist * math.tan(math.radians(arcmin / 60)) / (ratio[font] * px_mm))

    print("Viewing distance %d mm (%.3f mm per pixel). Size needs %d' (%s px regular, %s px bold); %d' preferred."
          % (dist, px_mm, MIN_ARCMIN, need_px("regular", MIN_ARCMIN), need_px("bold", MIN_ARCMIN), PREFERRED_ARCMIN))
    fails = 0
    for name, theme in all_themes.items():
        if not args.theme or name == args.theme:
            fails += check(name, theme, exe, base, power, out, ratio, px_mm, dist, clock)
    if args.keep:
        print("\nScreens saved in", out)
    print("\n%d failing style(s)" % fails)
    sys.exit(1 if fails else 0)


def check(tname, theme_, exe, base, power, out, ratio, px_mm, dist, clock):
    base = base + ["--theme", tname]
    theme = theme_
    shade = make_shade(next(k for k, v in theme.items() if v == "C_BG"))
    settings = ["--screen", "settings", "--brightness", "31"] + (["--backlight-power", power] if power else [])
    screens = {
        "dashboard": [],
        "dashboard-stale": ["--age", "300"],
        "settings": settings,
        "battery": ["--screen", "battery", "--power-supply", str(FIXTURE.parent / "power_supply")],
        "grid": ["--screen", "grid", "--power-supply", str(FIXTURE.parent / "power_supply")],
        "clock": ["--screen", "clock", "--clock", "1797101880"],  # 12:58 PM in most zones: widest time
    }

    c_line = next(k for k, v in theme.items() if v == "C_LINE")
    shaded = {shade(k): v for k, v in theme.items()}
    bad_colors, stale_cr, rows, icons = [], [], {}, {}
    pages = scale = None
    while screens:
        name, extra = next(iter(screens.items()))
        del screens[name]
        r = subprocess.run([str(exe)] + base + extra + ["--out", str(out / ("%s-%s.ppm" % (tname, name)))],
                           capture_output=True, text=True)
        if r.returncode:
            sys.exit("%s: renderer failed: %s" % (name, r.stderr.strip()))
        dimmed = False
        theme = clock if name == "clock" else theme_
        for line in r.stderr.splitlines():
            if line == "dim":
                dimmed = True
                continue
            if line.startswith("pages\t") and pages is None:
                _, n, _, scale = line.split("\t")
                pages = int(n)
                for p in range(1, pages):
                    screens["dashboard-page%d" % (p + 1)] = ["--page", str(p)]
            if line.startswith("pages\t") and name == "battery":
                for p in range(1, int(line.split("\t")[1])):
                    screens["battery-page%d" % (p + 1)] = extra + ["--page", str(p)]
            if line.startswith("icon\t"):
                _, iname, size, fg, bg = line.split("\t")
                fg, bg = int(fg, 16), int(bg, 16)
                allowed = set(theme) | ({shade(c) for c in theme} if dimmed else set())
                for what, c in (("icon", fg), ("icon background", bg)):
                    if c not in allowed:
                        bad_colors.append("%s: %s %s color #%06x is not a theme color" % (name, iname, what, c))
                if not name.endswith("stale"):
                    key = (theme.get(fg, "#%06x" % fg), theme.get(bg, "#%06x" % bg))
                    icons.setdefault(key, [contrast(fg, bg), set(), set(), set()])
                    icons[key][1].add(name.split("-")[0]), icons[key][2].add(iname), icons[key][3].add(int(size))
                continue
            if not line.startswith("text\t"):
                continue
            _, font, px, fg, bg, s = line.split("\t", 5)
            px, fg, bg = int(px), int(fg, 16), int(bg, 16)
            allowed = set(theme) | ({shade(c) for c in theme} if dimmed else set())
            for what, c in (("text", fg), ("background", bg)):
                if c not in allowed:
                    bad_colors.append("%s: %r %s color #%06x is not a theme color" % (name, s, what, c))
            if name.endswith("stale"):
                if not dimmed and fg != c_line:  # drawn before dim() quarters the whole screen
                    stale_cr.append(contrast(shade(fg), shade(bg)))
                elif dimmed:
                    key = (font, px, theme.get(fg, "#%06x" % fg), theme.get(bg, "SHADE(%s)" % shaded.get(bg, "#%06x" % bg)))
                    rows.setdefault(key, [fg == c_line, contrast(fg, bg), set(), []])
                    rows[key][2].add(name), rows[key][3].append(s)
                continue
            key = (font, px, theme.get(fg, "#%06x" % fg), theme.get(bg, "#%06x" % bg))
            rows.setdefault(key, [fg == c_line, contrast(fg, bg), set(), []])
            rows[key][2].add(name.split("-")[0]), rows[key][3].append(s)

    fails = len(bad_colors)
    print("\n## Theme %s\n\nDashboard: %s page(s), text at %s %% of the minimum size.\n" % (tname, pages, scale))
    print("| Result | Font | px | Arcmin | Color on background | Contrast | Screen | Examples |")
    print("|---|---|---|---|---|---|---|---|")
    for (font, px, fg, bg), (disabled, cr, where, ex) in sorted(rows.items(), key=lambda kv: (-kv[0][1], kv[0])):
        arcmin = math.degrees(math.atan(px * ratio[font] * px_mm / dist)) * 60
        if disabled:
            res = "exempt"
        elif cr < MIN_CONTRAST or arcmin < MIN_ARCMIN:
            res, fails = "FAIL", fails + 1
        else:
            res = "pass" if arcmin >= PREFERRED_ARCMIN else "pass (small)"
        uniq = list(dict.fromkeys(ex))
        print("| %s | %s | %d | %.1f' | %s on %s | %s | %s | %s |" % (
            res, font, px, arcmin, fg, bg, "disabled" if disabled else "%.1f:1" % cr, ", ".join(sorted(where)),
            ", ".join(uniq[:3]) + (" …" if len(uniq) > 3 else "")))
    if icons:
        print("\nIcons (shapes; each sits beside its text, so they need %.0f:1 like other graphics):\n" % MIN_ICON_CONTRAST)
        print("| Result | Color on background | Contrast | px | Screen | Icons |")
        print("|---|---|---|---|---|---|")
        for (fg, bg), (cr, where, names, sizes) in sorted(icons.items(), key=lambda kv: kv[1][0]):
            res = "pass" if cr >= MIN_ICON_CONTRAST else "FAIL"
            fails += res == "FAIL"
            print("| %s | %s on %s | %.1f:1 | %d-%d | %s | %s |" % (
                res, fg, bg, cr, min(sizes), max(sizes), ", ".join(sorted(where)), ", ".join(sorted(names))))
    for b in dict.fromkeys(bad_colors):
        print("FAIL", b)
    if stale_cr:
        print("\nStale screen: the dimmed data underneath has %.1f-%.1f:1 contrast (reported, not failed)."
              % (min(stale_cr), max(stale_cr)))
    return fails


if __name__ == "__main__":
    main()
