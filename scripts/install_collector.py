#!/usr/bin/env python3
"""Install a frontend collector as a systemd *user* service on the server.

Run this on the server, from the repository checkout. No root needed; the
user must have lingering enabled (loginctl enable-linger) so the service runs
without a login session.

  scripts/install_collector.py ai-homelab            # install, enable, start
  scripts/install_collector.py ai-homelab --remove   # stop, disable, delete

The service reads local/<frontend>.json and is capped at 64 MB of RAM and 10%
of one CPU, so a runaway collector cannot hurt the server.
"""

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UNIT_DIR = Path.home() / ".config/systemd/user"

UNIT = """[Unit]
Description=Old-Device Monitor collector: {frontend}
After=network-online.target

[Service]
ExecStart={python} {root}/frontends/{frontend}/collector.py --config {root}/local/{frontend}.json
Restart=on-failure
RestartSec=10
MemoryMax=64M
CPUQuota=10%
Nice=10
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=default.target
"""


def systemctl(*args):
    subprocess.run(["systemctl", "--user", *args], check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("frontend")
    ap.add_argument("--remove", action="store_true")
    args = ap.parse_args()
    name = "odm-collector-%s.service" % args.frontend
    unit = UNIT_DIR / name

    if args.remove:
        subprocess.run(["systemctl", "--user", "disable", "--now", name])
        unit.unlink(missing_ok=True)
        systemctl("daemon-reload")
        return

    if not (ROOT / "frontends" / args.frontend / "collector.py").exists():
        sys.exit("unknown frontend: " + args.frontend)
    if not (ROOT / "local" / (args.frontend + ".json")).exists():
        sys.exit("missing local/%s.json (copy config.example.json)" % args.frontend)
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    unit.write_text(UNIT.format(frontend=args.frontend, root=ROOT, python=sys.executable))
    systemctl("daemon-reload")
    systemctl("enable", name)
    systemctl("restart", name)
    systemctl("--no-pager", "status", name)


if __name__ == "__main__":
    main()
