#!/usr/bin/env python3
"""Flash a built image onto a device over fastboot, with no buttons pressed.

Prerequisite: the device is in fastboot mode (stock bootloader or lk2nd) and
its bootloader is unlocked. Images come from scripts/build_image.py.

Steps (lk2nd devices):
  1. stock fastboot: flash lk2nd.img to boot, reboot
  2. lk2nd finds no OS and stays in its own fastboot
  3. lk2nd fastboot: flash rootfs to userdata, boot.img to boot (lk2nd places
     it after itself), reboot
  4. wait for the USB network gadget and SSH
"""

import argparse
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
USB_NET_HOST = "172.16.42.1"   # postmarketOS USB network default


def fb(*args, check=True):
    p = subprocess.run(["fastboot", *args], capture_output=True, text=True)
    out = p.stdout + p.stderr
    if check and p.returncode:
        sys.exit("fastboot %s failed:\n%s" % (" ".join(args), out))
    return out


def wait_fastboot(timeout):
    end = time.time() + timeout
    while time.time() < end:
        if subprocess.run(["fastboot", "devices"], capture_output=True, text=True).stdout.strip():
            return True
        time.sleep(1)
    return False


def is_lk2nd():
    return "lk2nd" in fb("getvar", "all", check=False).lower()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("device")
    ap.add_argument("--wait", type=int, default=600, help="seconds to wait for fastboot")
    args = ap.parse_args()
    out = ROOT / "build" / args.device
    rootfs, boot, lk2nd = out / (args.device + ".img"), out / "boot.img", out / "lk2nd.img"

    print("waiting for fastboot...")
    if not wait_fastboot(args.wait):
        sys.exit("no fastboot device")
    info = fb("oem", "device-info", check=False)
    if "unlocked: false" in info.lower():
        sys.exit("bootloader is still locked:\n" + info)

    if lk2nd.exists() and not is_lk2nd():
        print("flashing lk2nd to boot")
        fb("flash", "boot", str(lk2nd))
        fb("reboot")
        time.sleep(5)
        if not wait_fastboot(90) or not is_lk2nd():
            sys.exit("lk2nd fastboot did not come up")

    print("flashing rootfs to userdata (takes a few minutes)")
    fb("-S", "256M", "flash", "userdata", str(rootfs))
    print("flashing boot.img")
    fb("flash", "boot", str(boot))
    fb("reboot")

    print("waiting for SSH on %s..." % USB_NET_HOST)
    end = time.time() + 300
    while time.time() < end:
        if subprocess.run(["nc", "-z", "-w", "2", USB_NET_HOST, "22"]).returncode == 0:
            print("up: ssh user@%s" % USB_NET_HOST)
            return
        time.sleep(3)
    sys.exit("device did not come up on USB network")


if __name__ == "__main__":
    main()
