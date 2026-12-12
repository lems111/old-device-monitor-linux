#!/usr/bin/env python3
"""Measure a device's idle RAM, CPU, and power over SSH and print a markdown block.

  scripts/measure_device.py oneplus-bacon --host <ip> [--seconds 60] [--label "..."]

- RAM: /proc/meminfo plus the top resident processes.
- CPU: share of non-idle time from /proc/stat over the window.
- Power: battery voltage x current. While USB is attached the battery is being
  charged, so the script puts the charger input in high-impedance mode
  (bq24190 `f_en_hiz`; the script runs as root via sudo) for the window and restores it afterwards;
  the system then runs from the battery and current_now is the real draw.
  Devices without that switch report power as "n/a (on external power)".

Output contains no site-specific values; paste it into docs/measurements/.
"""

import argparse
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

REMOTE = r"""
set -e
S=%(seconds)d
HIZ=$(ls /sys/class/power_supply/*/f_en_hiz 2>/dev/null | head -1)
BAT=$(for d in /sys/class/power_supply/*; do [ "$(cat $d/type 2>/dev/null)" = Battery ] && echo $d && break; done)
cpu() { awk '/^cpu /{print $2+$3+$4+$5+$6+$7+$8, $5+$6}' /proc/stat; }
if [ -n "$HIZ" ] && [ -n "$BAT" ]; then
  echo 1 > $HIZ; trap 'echo 0 > '$HIZ EXIT; sleep 3
fi
set -- $(cpu); t0=$1; i0=$2
n=0; sum=0
end=$(( $(date +%%s) + S ))
while [ $(date +%%s) -lt $end ]; do
  if [ -n "$HIZ" ] && [ -n "$BAT" ]; then
    u=$(cat $BAT/voltage_now); c=$(cat $BAT/current_now)
    sum=$(( sum + (u / 1000) * (${c#-} / 1000) )); n=$((n+1))
  fi
  sleep 2
done
set -- $(cpu); t1=$1; i1=$2
echo "CPU $(( 1000 * ((t1-t0)-(i1-i0)) / (t1-t0) ))"
[ $n -gt 0 ] && echo "MW $(( sum / n / 1000 )) $n" || echo "MW none"
[ -n "$BAT" ] && echo "STATUS $(cat $BAT/status) $(cat $BAT/capacity)"
grep -E '^(MemTotal|MemAvailable|MemFree|Buffers|Cached|SwapTotal|SwapFree|CmaTotal|CmaFree|AnonPages|Slab):' /proc/meminfo
for p in /proc/[0-9]*; do r=$(awk '/VmRSS/{print $2}' $p/status 2>/dev/null); [ -n "$r" ] && echo "RSS $r $(cat $p/comm)"; done
echo "UP $(cut -d. -f1 /proc/uptime)"
cat /sys/class/backlight/*/brightness 2>/dev/null | sed 's/^/BL /'
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("device")
    ap.add_argument("--host", required=True)
    ap.add_argument("--user", default="user")
    ap.add_argument("--seconds", type=int, default=60)
    ap.add_argument("--label", default="idle")
    args = ap.parse_args()
    password = (ROOT / "local" / (args.device + ".password")).read_text().strip()
    ssh = ["ssh", "-o", "UserKnownHostsFile=" + str(ROOT / "local" / "known_hosts"),
           "%s@%s" % (args.user, args.host), "sudo -S -p '' sh -s"]
    p = subprocess.run(ssh, input=password + "\n" + REMOTE % {"seconds": args.seconds},
                       capture_output=True, text=True, timeout=args.seconds + 60)
    if p.returncode:
        sys.exit(p.stderr)

    mem, rss, info = {}, [], {}
    for line in p.stdout.splitlines():
        k, _, v = line.partition(" ")
        if k.endswith(":"):
            mem[k[:-1]] = int(v.split()[0])
        elif k == "RSS":
            kb, comm = v.split(" ", 1)
            rss.append((int(kb), comm))
        else:
            info[k] = v
    rss.sort(reverse=True)
    # MemAvailable undercounts on kernels with large CMA pools and watermarks;
    # report what is actually allocated, and CMA (display/GPU/firmware) apart.
    used = mem["MemTotal"] - mem["MemFree"] - mem.get("Buffers", 0) - mem["Cached"]
    cma = mem.get("CmaTotal", 0) - mem.get("CmaFree", 0)
    cpu = int(info["CPU"]) / 10
    mw = info.get("MW", "none").split()
    power = "%s mW (mean of %s samples)" % (mw[0], mw[1]) if mw[0] != "none" else "n/a (on external power)"
    print("### %s\n" % args.label)
    print("| Metric | Value |\n|---|---|")
    print("| Uptime | %s s |" % info.get("UP"))
    print("| RAM used (total - free - buffers - cache) | %d MB of %d MB |" % (used // 1024, mem["MemTotal"] // 1024))
    print("| of which CMA in use (display, GPU, firmware) | %d MB |" % (cma // 1024))
    print("| User-space anonymous memory | %d MB |" % (mem.get("AnonPages", 0) // 1024))
    print("| Page cache | %d MB |" % (mem["Cached"] // 1024))
    print("| Swap used | %d MB |" % ((mem["SwapTotal"] - mem["SwapFree"]) // 1024))
    print("| CPU busy over %d s | %.1f %% |" % (args.seconds, cpu))
    print("| Power from battery | %s |" % power)
    print("| Backlight | %s |" % info.get("BL", "n/a"))
    print("| Processes | %d |" % len(rss))
    print("\nTop resident processes (KB): " + ", ".join("%s %d" % (c, k) for k, c in rss[:10]))


if __name__ == "__main__":
    main()
