#!/usr/bin/env python3
"""Build a minimal postmarketOS image for a device, inside a throwaway container.

Runs on the build host (needs Docker). The device profile is public
(devices/<device>/image.json); site values come from a git-ignored file:

  local/<device>.image.json = {"hostname": "...", "ssh_pubkey": "ssh-ed25519 ...",
                               "password_file": "local/<device>.password"}

Output: build/<device>/{<device>.img, boot.img, lk2nd.img (if the device uses it)}
"""

import argparse
import json
import os
import secrets
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CONTAINER_SCRIPT = r"""
set -eu
apk add --no-cache pmbootstrap git sudo openssl coreutils >/dev/null
adduser -D -u "$HOST_UID" build 2>/dev/null || true
echo 'build ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/build
mkdir -p /home/build/.config /home/build/.ssh
printf '%s\n' "$SSH_PUBKEY" > /home/build/.ssh/id_ed25519.pub
cat > /home/build/.config/pmbootstrap_v3.cfg <<EOF
[pmbootstrap]
work = /work
aports = /work/cache_git/pmaports
device = $DEVICE
ui = console
user = user
hostname = $HOSTNAME_
ssh_keys = True
ssh_key_glob = ~/.ssh/id_*.pub
extra_packages = $PACKAGES
kernel = $KERNEL
timezone = UTC
locale = C.UTF-8
boot_size = 512
service_manager = openrc
EOF
chown -R build /home/build /work
[ -f /work/version ] || su build -c 'echo 8 > /work/version'
su build -c "
  set -eu
  [ -d /work/cache_git/pmaports ] || git clone -q --depth 1 https://gitlab.postmarketos.org/postmarketOS/pmaports.git /work/cache_git/pmaports
  git -C /work/cache_git/pmaports pull -q --ff-only || true
  pmbootstrap -q shutdown || true
  pmbootstrap -y zap -p -hc -m >/dev/null 2>&1 || true
  pmbootstrap -y install --password \"\$(cat /run/pw)\" --no-sparse
"
boot=/work/chroot_rootfs_$DEVICE/boot
cp /work/chroot_native/home/pmos/rootfs/$DEVICE.img $boot/boot.img /result/
[ ! -f $boot/lk2nd.img ] || cp $boot/lk2nd.img /result/
chown "$HOST_UID" /result/*
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("device")
    ap.add_argument("--work", default="/srv/fast/scratch/pmbootstrap",
                    help="pmbootstrap work dir; must be a local (non-NFS) filesystem")
    args = ap.parse_args()

    profile = json.loads((ROOT / "devices" / args.device / "image.json").read_text())
    site = json.loads((ROOT / "local" / (args.device + ".image.json")).read_text())
    pw_file = ROOT / site["password_file"]
    if not pw_file.exists():
        pw_file.write_text(secrets.token_urlsafe(18) + "\n")
        pw_file.chmod(0o600)
    out = ROOT / "build" / args.device
    out.mkdir(parents=True, exist_ok=True)
    os.makedirs(args.work, exist_ok=True)

    env = {
        "HOST_UID": str(os.getuid()),
        "DEVICE": args.device,
        "HOSTNAME_": site["hostname"],
        "SSH_PUBKEY": site["ssh_pubkey"],
        "PACKAGES": ",".join(profile["packages"]),
        "KERNEL": profile.get("kernel", ""),
    }
    cmd = ["docker", "run", "--rm", "--privileged",
           "-v", "/dev:/dev",  # loop partition nodes must appear in the container
           "-v", args.work + ":/work",
           "-v", str(out) + ":/result",
           "-v", str(pw_file) + ":/run/pw:ro",
           ]
    for k, v in env.items():
        cmd += ["-e", "%s=%s" % (k, v)]
    cmd += ["alpine:" + profile.get("alpine", "edge"), "sh", "-c", CONTAINER_SCRIPT]
    print("+", " ".join(shlex.quote(c) for c in cmd[:6]), "...", file=sys.stderr)
    rc = subprocess.run(cmd).returncode
    if rc:
        sys.exit("image build failed (exit %d); see %s/log.txt" % (rc, args.work))

    for f in sorted(out.iterdir()):
        print("%10d %s" % (f.stat().st_size, f))


if __name__ == "__main__":
    main()
