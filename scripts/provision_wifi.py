#!/usr/bin/env python3
"""Install Wi-Fi profiles on a device over SSH, without printing credentials.

Reads local/<device>.wifi.json = {"country": "US",
                                  "networks": [{"ssid", "psk", "priority"}, ...]}
(higher priority is preferred; country is the ISO regulatory domain, without
which some chips, e.g. wcn36xx, never see 5 GHz channels 36-48) and the device login password from
local/<device>.password (used only for sudo). Writes one NetworkManager
keyfile per network with a fixed (non-random) MAC so the router sees one
stable client, then activates the highest-priority network.

  scripts/provision_wifi.py oneplus-bacon [--host 172.16.42.1]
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


def keyfile(net):
    return "\n".join([
        "[connection]",
        "id=%s" % net["ssid"],
        "uuid=%s" % uuid.uuid5(uuid.NAMESPACE_DNS, "odm-wifi-" + net["ssid"]),
        "type=wifi",
        "autoconnect=true",
        "autoconnect-priority=%d" % net["priority"],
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
    args = ap.parse_args()

    wifi = json.loads((ROOT / "local" / (args.device + ".wifi.json")).read_text())
    nets = wifi["networks"]
    country = wifi.get("country", "")
    if country and not (len(country) == 2 and country.isalpha()):
        sys.exit("country must be a two-letter code")
    password = (ROOT / "local" / (args.device + ".password")).read_text().strip()
    ssh = ["ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=" + args.known_hosts,
           "%s@%s" % (args.user, args.host)]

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
    remote = "sudo -S -p '' sh -c %s" % shlex.quote(install)
    p = subprocess.run(ssh + [remote], input=password + "\n", text=True)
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
