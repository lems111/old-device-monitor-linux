#!/usr/bin/env python3
"""Install the renderer on a running device as an OpenRC service, over SSH.

  scripts/install_renderer.py oneplus-bacon --host <ip> [--url http://SERVER:PORT/frame ...]
                              [--brightness PCT|none] [--theme dark|light|epaper] [--tz Area/City]
  scripts/install_renderer.py oneplus-bacon --host <ip> --remove

The frame URLs, brightness, theme and time zone are saved to the git-ignored
local/<device>.renderer.json, so later runs need only --host. Repeat --url for
more frontends (up to 4): their cards follow each other in that order, and
passing --url replaces the saved list. Re-run with a
new --brightness or --theme to change them; the service restarts in about 1 s.
Without --theme, the device profile's "theme" is used (default dark).

Brightness and theme can also be changed on the device: a long press opens
the settings screen, which saves to /var/lib/odm-render/settings and wins over
the installer's values. Passing --brightness or --theme here deletes that
file, so the newest change wins either way.

The renderer runs as the unprivileged user "odm" (groups video, tty, input) with
one capability, CAP_SYS_TTY_CONFIG, to switch the console to graphics mode.
A udev rule makes the backlight writable by group video.

Brightness is a percent of the backlight's max_brightness. "backlight_power" in
devices/<device>/image.json, the measured device power at raw backlight levels
([[raw, mW], ...]), is passed to the renderer, which colors each level on the
settings screen by its cost. "panel" (size and viewing distance) sets the
smallest readable text size (--min-cap); see docs/theme.md.
Build first with scripts/build_renderer.py.
"""

import argparse
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from build_renderer import min_cap_px  # noqa: E402

UDEV = ('SUBSYSTEM=="backlight", ACTION=="add", '
        'RUN+="/bin/chgrp video /sys%p/brightness", RUN+="/bin/chmod g+w /sys%p/brightness"\n')
UDEV_PATH = "/etc/udev/rules.d/90-odm-backlight.rules"

INIT = """#!/sbin/openrc-run
# Installed by scripts/install_renderer.py
description="Old-Device Monitor renderer"
supervisor=supervise-daemon
command=/usr/local/bin/odm-render
command_args="${ODM_URLS} ${ODM_ARGS}"
command_user=odm:video
capabilities="^cap_sys_tty_config"
respawn_delay=5
respawn_max=0
output_log=/var/log/odm-render.log
error_log=/var/log/odm-render.log

depend() {
    need localmount
    after net
}

start_pre() {
    # A boot splash holds the display (DRM master) until told to quit.
    command -v plymouth >/dev/null && plymouth quit 2>/dev/null
    return 0
}
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("device")
    ap.add_argument("--host", required=True)
    ap.add_argument("--user", default="user")
    ap.add_argument("--url", action="append", help="a frontend's frame URL; repeat for more")
    ap.add_argument("--brightness", help="percent 0-100 of the backlight's max_brightness, or none")
    ap.add_argument("--theme", choices=["dark", "light", "epaper", "cyberpunk"])
    ap.add_argument("--rotate", type=int, choices=[0, 90, 180, 270],
                    help="degrees the picture turns clockwise on the panel (default: the profile's)")
    ap.add_argument("--tz", help="device time zone (sets /etc/localtime), e.g. Europe/Lisbon")
    ap.add_argument("--target", default="arm-linux-musleabihf")
    ap.add_argument("--remove", action="store_true")
    args = ap.parse_args()

    conf = ROOT / "local" / (args.device + ".renderer.json")
    password = (ROOT / "local" / (args.device + ".password")).read_text().strip()
    ssh_base = ["-o", "UserKnownHostsFile=" + str(ROOT / "local" / "known_hosts")]
    dest = "%s@%s" % (args.user, args.host)

    if args.remove:
        script = ("rc-service -q odm-render stop; rc-update -q del odm-render default; "
                  "rm -f /etc/init.d/odm-render /etc/conf.d/odm-render /usr/local/bin/odm-render "
                  + UDEV_PATH + "; deluser odm 2>/dev/null; true")
    else:
        cfg = json.loads(conf.read_text()) if conf.exists() else {}
        if "url" in cfg:  # one URL, from before frontends could be combined
            cfg["urls"] = [cfg.pop("url")]
        if args.url:
            cfg["urls"] = args.url
        if args.brightness is not None:
            cfg["brightness"] = None if args.brightness == "none" else int(args.brightness)
        if args.theme:
            cfg["theme"] = args.theme
        if args.tz:
            cfg["tz"] = args.tz
        if args.rotate is not None:
            cfg["rotate"] = args.rotate
        cfg.pop("off", None)  # the screen-off schedule was removed
        if not cfg.get("urls"):
            sys.exit("pass --url once; it is saved to %s" % conf.relative_to(ROOT))
        urls, brightness = cfg["urls"], cfg.get("brightness")
        if len(urls) > 4:
            sys.exit("at most 4 --url")
        for url in urls:
            if not url.startswith("http://") or any(c in url for c in " \"'$`\\"):
                sys.exit("url must be a plain http:// URL: " + url)
        if brightness is not None and not 0 <= brightness <= 100:
            sys.exit("brightness must be 0-100")
        tz = cfg.get("tz")
        if tz is not None and not re.fullmatch(r"[A-Za-z_]+(/[A-Za-z0-9_+-]+)*", tz):
            sys.exit("tz must be a zoneinfo name like Europe/Lisbon")
        conf.write_text(json.dumps(cfg, indent=1) + "\n")
        profile = json.loads((ROOT / "devices" / args.device / "image.json").read_text())
        theme = cfg.get("theme") or profile.get("theme", "dark")
        power = ",".join("%d:%d" % (int(r), int(mw)) for r, mw in profile.get("backlight_power", []))
        cap = min_cap_px(profile)
        rotate = cfg.get("rotate", profile.get("rotate", 0))
        extra = ("--brightness %d " % brightness if brightness is not None else "") + \
                ("--backlight-power %s " % power if power else "") + \
                ("--min-cap %d " % cap if cap else "") + \
                ("--rotate %d " % rotate if rotate else "") + \
                "--theme %s" % theme
        binary = ROOT / "build" / "renderer" / ("odm-render-" + args.target)
        if not binary.exists():
            sys.exit("build first: scripts/build_renderer.py --target " + args.target)
        subprocess.run(["scp", "-q"] + ssh_base + [str(binary), dest + ":/tmp/odm-render.new"], check=True)
        script = "\n".join([
            "set -e",
            "install -m 755 /tmp/odm-render.new /usr/local/bin/odm-render && rm /tmp/odm-render.new",
            ("[ -f /usr/share/zoneinfo/%s ] && ln -sf /usr/share/zoneinfo/%s /etc/localtime" % (tz, tz))
            if tz else "true",
            "id odm >/dev/null 2>&1 || adduser -S -D -H -h /var/empty -s /sbin/nologin -G video odm",
            "addgroup odm tty 2>/dev/null || true",
            "addgroup odm input 2>/dev/null || true",
            "install -d -o odm -m 755 /var/lib/odm-render",
            "rm -f /var/lib/odm-render/settings" if (args.brightness is not None or args.theme)
            else "true",
            "printf '%%s' %s > %s" % (shlex.quote(UDEV), UDEV_PATH),
            "for b in /sys/class/backlight/*/brightness; do chgrp video $b; chmod g+w $b; done",
            "touch /var/log/odm-render.log && chown odm /var/log/odm-render.log",
            "cat > /etc/init.d/odm-render <<'EOF'\n%sEOF" % INIT,
            "chmod 755 /etc/init.d/odm-render",
            "printf '%%s\\n' %s %s > /etc/conf.d/odm-render" % (
                shlex.quote('ODM_URLS="%s"' % " ".join("--url " + u for u in urls)), shlex.quote('ODM_ARGS="%s"' % extra.strip())),
            "rc-update -q add odm-render default",
            "rc-service -q odm-render restart",
            "sleep 3; rc-service odm-render status; tail -3 /var/log/odm-render.log",
        ])
    p = subprocess.run(["ssh"] + ssh_base + [dest, "sudo -S -p '' sh -s"],
                       input=password + "\n" + script + "\n", text=True)
    sys.exit(p.returncode)


if __name__ == "__main__":
    main()
