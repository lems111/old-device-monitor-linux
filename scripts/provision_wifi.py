#!/usr/bin/env python3
"""Install Wi-Fi profiles on a device over SSH, without printing credentials.

Reads local/<device>.wifi.json = {"country": "US",
                                  "networks": [{"ssid", "psk", "priority"}, ...]}
(higher priority is preferred; country is the ISO regulatory domain, without
which some chips, e.g. wcn36xx, never see 5 GHz channels 36-48) and the device login password from
local/<device>.password (used only for sudo). Writes one NetworkManager
keyfile per network with a fixed (non-random) MAC so the router sees one
stable client, then activates the highest-priority network. Profiles retry
forever (autoconnect-retries=0), so the device rejoins however long the
access point is down.

Also installs odm-wifi-watchdog, a supervised OpenRC service that reboots the
device when wlan0 has been missing for 5 minutes, at most once an hour. On
wcn36xx a Wi-Fi firmware crash (e.g. while the router restarts) restarts the
chip, but the driver cannot map its interrupt again and wlan0 stays gone until
a reboot, so NetworkManager has nothing to retry on.

  scripts/provision_wifi.py oneplus-bacon [--host 172.16.42.1]
  scripts/provision_wifi.py oneplus-bacon --remove-watchdog
"""

import argparse
import json
import shlex
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NM_DIR = "/etc/NetworkManager/system-connections"

WATCHDOG = """#!/bin/sh
# Installed by scripts/provision_wifi.py: reboot when wlan0 has been gone for
# 5 minutes (a wcn36xx firmware crash leaves it gone until a reboot), at most
# once an hour so a device whose Wi-Fi never comes up does not boot-loop.
stamp=/var/lib/odm-wifi-watchdog.last
miss=0
while sleep 60; do
    if [ -e /sys/class/net/wlan0 ]; then miss=0; continue; fi
    miss=$((miss + 1))
    [ "$miss" -lt 5 ] && continue
    now=$(date +%s); last=$(cat "$stamp" 2>/dev/null || echo 0)
    [ $((now - last)) -lt 3600 ] && continue
    echo "$now" > "$stamp"
    logger -t odm-wifi-watchdog "wlan0 missing for $miss min; rebooting"
    reboot
done
"""

WATCHDOG_INIT = """#!/sbin/openrc-run
# Installed by scripts/provision_wifi.py
description="Reboot when the Wi-Fi interface disappears"
supervisor=supervise-daemon
command=/usr/local/sbin/odm-wifi-watchdog
respawn_delay=5
respawn_max=0

depend() {
    need localmount
}
"""


def keyfile(net):
    return "\n".join([
        "[connection]",
        "id=%s" % net["ssid"],
        "uuid=%s" % uuid.uuid5(uuid.NAMESPACE_DNS, "odm-wifi-" + net["ssid"]),
        "type=wifi",
        "autoconnect=true",
        "autoconnect-priority=%d" % net["priority"],
        "autoconnect-retries=0",
        "",
        "[wifi]",
        "mode=infrastructure",
        "ssid=%s" % net["ssid"],
        "cloned-mac-address=permanent",
        "powersave=3",
        "",
        "[wifi-security]",
        "key-mgmt=wpa-psk",
        "psk=%s" % net["psk"],
        "",
        "[ipv4]",
        "method=auto",
        "",
        "[ipv6]",
        "method=ignore",
        "",
    ])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("device")
    ap.add_argument("--host", default="172.16.42.1")
    ap.add_argument("--user", default="user")
    ap.add_argument("--known-hosts", default=str(ROOT / "local" / "known_hosts"))
    ap.add_argument("--remove-watchdog", action="store_true")
    args = ap.parse_args()

    password = (ROOT / "local" / (args.device + ".password")).read_text().strip()
    ssh = ["ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=" + args.known_hosts,
           "%s@%s" % (args.user, args.host)]
    if args.remove_watchdog:
        script = ("rc-service -q odm-wifi-watchdog stop; rc-update -q del odm-wifi-watchdog default; "
                  "rm -f /etc/init.d/odm-wifi-watchdog /usr/local/sbin/odm-wifi-watchdog "
                  "/var/lib/odm-wifi-watchdog.last; true")
        sys.exit(subprocess.run(ssh + ["sudo -S -p '' sh -s"], input=password + "\n" + script + "\n",
                                text=True).returncode)

    wifi = json.loads((ROOT / "local" / (args.device + ".wifi.json")).read_text())
    nets = wifi["networks"]
    country = wifi.get("country", "")
    if country and not (len(country) == 2 and country.isalpha()):
        sys.exit("country must be a two-letter code")

    with tempfile.TemporaryDirectory() as tmp:
        names = []
        for net in nets:
            name = "odm-" + "".join(c if c.isalnum() else "_" for c in net["ssid"]) + ".nmconnection"
            p = Path(tmp) / name
            p.write_text(keyfile(net))
            p.chmod(0o600)
            names.append(name)
        stage = "/tmp/odm-wifi"
        subprocess.run(ssh + ["rm -rf %s && mkdir -m 700 %s" % (stage, stage)], check=True)
        subprocess.run(["scp", "-q", "-o", "UserKnownHostsFile=" + args.known_hosts,
                        *[str(Path(tmp) / n) for n in names], "%s@%s:%s/" % (args.user, args.host, stage)],
                       check=True)

    best = max(nets, key=lambda n: n["priority"])["ssid"]
    install = ("install -m 600 -o root -g root %s/*.nmconnection %s/ && rm -rf %s && nmcli connection reload"
               % (stage, NM_DIR, stage))
    if country:  # takes effect when cfg80211 loads, i.e. from the next boot
        install += (" && echo 'options cfg80211 ieee80211_regdom=%s' > /etc/modprobe.d/odm-wifi-country.conf"
                    % country.upper())
    watchdog = "\n".join([
        "set -e",
        "mkdir -p /usr/local/sbin",
        "cat > /usr/local/sbin/odm-wifi-watchdog <<'EOF'\n%sEOF" % WATCHDOG,
        "cat > /etc/init.d/odm-wifi-watchdog <<'EOF'\n%sEOF" % WATCHDOG_INIT,
        "chmod 755 /usr/local/sbin/odm-wifi-watchdog /etc/init.d/odm-wifi-watchdog",
        "rc-update -q add odm-wifi-watchdog default",
        "rc-service -q odm-wifi-watchdog restart",
    ])
    p = subprocess.run(ssh + ["sudo -S -p '' sh -s"],
                       input=password + "\n" + install + "\n" + watchdog + "\n", text=True)
    if p.returncode:
        sys.exit("installing profiles failed")
    p = subprocess.run(ssh + ["sudo -S -p '' nmcli --wait 45 connection up id %s" % shlex.quote(best)],
                       input=password + "\n", text=True, capture_output=True)
    print(p.stdout.strip() or p.stderr.strip())
    subprocess.run(ssh + ["nmcli -t -f DEVICE,STATE,CONNECTION dev; ip -4 -br addr show wlan0; "
                          "cat /sys/class/net/wlan0/address"])
    sys.exit(p.returncode)


if __name__ == "__main__":
    main()
