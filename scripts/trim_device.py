#!/usr/bin/env python3
"""Trim a running device down to what the display needs, over SSH. Idempotent.

Reads devices/<device>/image.json:
  "disable_services": OpenRC services to stop and remove from all runlevels.
  "disable_gettys": true removes the console logins from /etc/inittab. A
      display has no keyboard, and getty on tty1 would reset tty1 to root:root,
      which stops the unprivileged renderer from switching it to graphics mode.
and installs /etc/local.d/odm.start, which ends the boot splash (plymouthd
otherwise keeps polling, holds the display, and uses CPU forever).

  scripts/trim_device.py oneplus-bacon --host <ip>
  scripts/trim_device.py oneplus-bacon --host <ip> --undo   # re-enable them
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

LOCAL_START = """#!/bin/sh
# Installed by scripts/trim_device.py: end the boot splash so it stops using
# CPU and releases the display for the renderer.
command -v plymouth >/dev/null && plymouth quit 2>/dev/null
exit 0
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("device")
    ap.add_argument("--host", required=True)
    ap.add_argument("--user", default="user")
    ap.add_argument("--undo", action="store_true")
    args = ap.parse_args()

    profile = json.loads((ROOT / "devices" / args.device / "image.json").read_text())
    services = profile.get("disable_services", [])
    password = (ROOT / "local" / (args.device + ".password")).read_text().strip()

    lines = ["set -e"]
    for s in services:
        if args.undo:
            lines.append("rc-update add %s default >/dev/null; rc-service %s start >/dev/null || true" % (s, s))
        else:
            lines.append("for l in $(rc-update show -v | awk '$1==\"%s\"{for(i=3;i<=NF;i++)print $i}'); do "
                         "rc-update del %s $l >/dev/null; done; rc-service -q %s stop || true" % (s, s, s))
    if profile.get("disable_gettys"):
        if args.undo:
            lines.append("[ -f /etc/inittab.odm-orig ] && mv /etc/inittab.odm-orig /etc/inittab && kill -HUP 1")
        else:
            lines.append("[ -f /etc/inittab.odm-orig ] || cp /etc/inittab /etc/inittab.odm-orig")
            lines.append("sed -i -E 's/^(tty[0-9]+::respawn:.*getty.*)/#odm# \\1/' /etc/inittab")
            lines.append("kill -HUP 1; sleep 1; pkill -x getty || true; sleep 1")
            lines.append("chgrp tty /dev/tty[0-9]* && chmod 620 /dev/tty[0-9]*")
    if args.undo:
        lines.append("rm -f /etc/local.d/odm.start")
    else:
        lines.append("cat > /etc/local.d/odm.start <<'EOF'\n%sEOF" % LOCAL_START)
        lines.append("chmod 755 /etc/local.d/odm.start && /etc/local.d/odm.start")
    lines.append("rc-status default | grep -v '^Runlevel'")

    ssh = ["ssh", "-o", "UserKnownHostsFile=" + str(ROOT / "local" / "known_hosts"),
           "%s@%s" % (args.user, args.host), "sudo -S -p '' sh -s"]
    p = subprocess.run(ssh, input=password + "\n" + "\n".join(lines) + "\n", text=True)
    sys.exit(p.returncode)


if __name__ == "__main__":
    main()
