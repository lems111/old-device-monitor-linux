#!/usr/bin/env python3
"""Cap the battery charge voltage on a running device, over SSH.

  scripts/set_charge_limit.py oneplus-bacon --host <ip> [--uv 4000000]
  scripts/set_charge_limit.py oneplus-bacon --host <ip> --remove

A display that stays plugged in keeps a Li-ion battery near 100 % all the
time, which ages it fastest. Lowering the charger's constant-charge voltage
(the kernel power_supply attribute constant_charge_voltage) keeps it lower:
4.0 V is roughly 75-80 % on a 4.2-4.35 V cell. The device then runs from USB
and the battery only tops up when it drops below the cap.

The limit comes from --uv or the device profile's "charge_voltage_max_uv". It
is applied now and on every boot by /etc/local.d/odm-charge.start (the charger
driver resets its registers when it probes). The value found before the first
install is kept in /etc/odm-charge.default; --remove writes it back and
deletes the boot script, so no reboot is needed either way.

The renderer's battery screen shows the active limit and turns it yellow if it
is above 4.1 V, so a lost setting is visible.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
START = "/etc/local.d/odm-charge.start"
DEFAULT = "/etc/odm-charge.default"

# Runs on the device at boot. Waits for the charger driver, then writes the
# cap to every supply that has one.
BOOT = """#!/bin/sh
# Installed by scripts/set_charge_limit.py: cap the battery charge voltage.
UV=%d
for i in $(seq 30); do
    set -- /sys/class/power_supply/*/constant_charge_voltage
    [ -e "$1" ] && break
    sleep 1
done
for f in /sys/class/power_supply/*/constant_charge_voltage; do
    [ -e "$f" ] && echo $UV > "$f"
done
exit 0
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("device")
    ap.add_argument("--host", required=True)
    ap.add_argument("--user", default="user")
    ap.add_argument("--uv", type=int, help="charge voltage in microvolts (default: device profile)")
    ap.add_argument("--remove", action="store_true", help="restore the previous limit and remove the boot script")
    args = ap.parse_args()

    password = (ROOT / "local" / (args.device + ".password")).read_text().strip()
    ssh = ["ssh", "-o", "UserKnownHostsFile=" + str(ROOT / "local" / "known_hosts"),
           "%s@%s" % (args.user, args.host), "sudo -S -p '' sh -s"]
    read = "for f in /sys/class/power_supply/*/constant_charge_voltage; do echo \"$f $(cat $f)\"; done"

    if args.remove:
        script = "\n".join([
            "set -e",
            "rm -f " + START,
            "if [ -f %s ]; then UV=$(cat %s); "
            "for f in /sys/class/power_supply/*/constant_charge_voltage; do echo $UV > $f; done; "
            "rm %s; fi" % (DEFAULT, DEFAULT, DEFAULT),
            read,
        ])
    else:
        profile = json.loads((ROOT / "devices" / args.device / "image.json").read_text())
        uv = args.uv or profile.get("charge_voltage_max_uv")
        if not uv:
            sys.exit("no --uv and no \"charge_voltage_max_uv\" in the device profile")
        if not 3800000 <= uv <= 4200000:
            sys.exit("refusing %d uV: keep the cap between 3.8 and 4.2 V" % uv)
        script = "\n".join([
            "set -e",
            "set -- /sys/class/power_supply/*/constant_charge_voltage",
            "[ -e \"$1\" ] || { echo 'no charger exposes constant_charge_voltage' >&2; exit 1; }",
            "[ -f %s ] || cat \"$1\" > %s" % (DEFAULT, DEFAULT),
            "cat > %s <<'EOF'\n%sEOF" % (START, BOOT % uv),
            "chmod 755 " + START,
            "rc-update -q add local default 2>/dev/null || true",
            START,
            read,
        ])
    p = subprocess.run(ssh, input=password + "\n" + script + "\n", text=True)
    sys.exit(p.returncode)


if __name__ == "__main__":
    main()
