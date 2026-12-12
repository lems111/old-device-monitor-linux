#!/usr/bin/env python3
"""Check that the repository is safe to publish (docs/public-release.md). Stdlib only.

  scripts/check_public.py            # working tree (what would be committed) and full git history

Fails on:
  - private IPv4 addresses (other than 127.x and 0.0.0.0) and MAC addresses
  - any string value or line found in local/ (hostnames, SSIDs, passwords, ...),
    reported by file and line only; the value itself is never printed. Values
    that also appear in a committed *.example.* file are public defaults and
    are skipped, as are loopback and wildcard addresses.
  - binary files and firmware-looking files (.mbn, .bin, .img, .b0x, .mdt, ...)
Exit 0 when clean.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRIVATE_IP = re.compile(r"\b(10\.\d{1,3}|192\.168|172\.(1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")
MAC = re.compile(r"\b[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}\b")
FIRMWARE = re.compile(r"\.(mbn|bin|img|mdt|b\d\d|elf|fw|hex)$", re.I)
SCREENSHOT = re.compile(r"^docs/screenshots/[a-z0-9-]+\.png$")
# Generic words that may legitimately appear in local/ values and in docs.
COMMON = {"http", "https", "true", "false", "none", "user", "root", "frame", "homelab",
          "epaper", "cyberpunk"}  # theme names: public renderer options
# Well-known, non-site addresses: postmarketOS USB networking, and test fixtures.
PUBLIC_IPS = {"172.16.42.1", "10.0.0.1"}
LOOPBACK = re.compile(r"^(127\.|0\.0\.0\.0)")


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT)] + list(args), capture_output=True, text=True,
                          errors="replace", check=True).stdout


def local_secrets():
    """Distinctive strings from local/: JSON string values and short text-file lines."""
    out = {}
    examples = "".join(f.read_text(errors="replace") for f in ROOT.rglob("*.example.*")
                       if "local" not in f.parts and "build" not in f.parts)
    for f in (ROOT / "local").rglob("*"):
        if not f.is_file() or f.name.startswith("._") or f.stat().st_size > 64 * 1024:
            continue
        try:
            text = f.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        values = []
        try:
            def walk(v):
                if isinstance(v, str):
                    values.append(v)
                elif isinstance(v, dict):
                    for k, x in v.items():
                        walk(x)
                elif isinstance(v, list):
                    for x in v:
                        walk(x)
            walk(json.loads(text))
        except ValueError:
            values = [line.strip() for line in text.splitlines() if 0 < len(line.strip()) < 200]
        for v in values:
            if (len(v) >= 6 and v.lower() not in COMMON and not v.startswith("/")
                    and not LOOPBACK.match(v) and v not in examples):
                out.setdefault(v, f.relative_to(ROOT).as_posix())
    return out


def scan_text(name, text, secrets, problems):
    for n, line in enumerate(text.splitlines(), 1):
        if any(m.group(0) not in PUBLIC_IPS for m in PRIVATE_IP.finditer(line)):
            problems.append("%s:%d: private IP" % (name, n))
        if MAC.search(line):
            problems.append("%s:%d: MAC address" % (name, n))
        for v, src in secrets.items():
            if v in line:
                problems.append("%s:%d: value from %s" % (name, n, src))

def check_screenshots(names, problems):
    """README images can't be scanned as text. Allow them only when their
    pixels match a fresh render from the fixtures (scripts/screenshots.py)."""
    if not names:
        return set()
    import tempfile
    sys.path.insert(0, str(ROOT / "scripts"))
    import screenshots
    fresh = {p.name: p for p in screenshots.render(Path(tempfile.mkdtemp()), quiet=True)}
    ok = set()
    for name in names:
        f = fresh.get(Path(name).name)
        if f and screenshots.png_pixels(ROOT / name) == screenshots.png_pixels(f):
            ok.add(name)
        else:
            problems.append("%s: not what scripts/screenshots.py renders from the fixtures; rerun it" % name)
    return ok


def main():
    secrets = local_secrets()
    problems = []

    tree = git("ls-files", "--cached", "--others", "--exclude-standard", "-z").split("\0")
    shots = check_screenshots([n for n in tree if SCREENSHOT.match(n) and (ROOT / n).is_file()], problems)
    for name in filter(None, tree):
        p = ROOT / name
        if not p.is_file() or SCREENSHOT.match(name):
            continue
        data = p.read_bytes()
        if FIRMWARE.search(name) or b"\0" in data[:8192]:
            problems.append("%s: binary or firmware file" % name)
            continue
        scan_text(name, data.decode("utf-8", "replace"), secrets, problems)

    # Every line ever added in history, plus every path ever committed.
    for commit in filter(None, git("rev-list", "--all").split()):
        for name in filter(None, git("show", "--pretty=", "--name-only", commit).splitlines()):
            if FIRMWARE.search(name) or name.startswith("local/"):
                problems.append("history %s: %s" % (commit[:8], name))
        added = "\n".join(l[1:] for l in git("show", "--pretty=", "-U0", commit).splitlines()
                          if l.startswith("+") and not l.startswith("+++"))
        scan_text("history " + commit[:8], added, secrets, problems)

    for p in sorted(set(problems)):
        print(p)
    print("%d problem(s); checked %d local values, %d files, history of %s" % (
        len(set(problems)), len(secrets), len(tree), git("rev-parse", "--short", "HEAD").strip()))
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
