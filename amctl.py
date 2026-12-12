#!/usr/bin/env python3
"""
amctl - Android Mirror, from the command line.

Control an Android phone over adb from any OS (Linux, Windows, macOS), with or
without a desktop. Every command works headless except `mirror`, which opens the
scrcpy window and so needs a display.

The only phone setup is: enable USB debugging, plug in over USB, accept the
prompt. (`adb` and, for `mirror`, `scrcpy` must be installed and on your PATH.)

Examples:
  amctl status
  amctl unlock
  amctl lock
  amctl volume            # show current media volume
  amctl volume 7          # set media volume (index, usually 0-15)
  amctl push ./photo.jpg
  amctl pull /sdcard/Download/report.pdf .
  amctl mirror            # open the screen mirror (needs a display)
  amctl gui               # launch the desktop GUI (Linux: GTK4 + libadwaita)
"""
import argparse
import os
import subprocess
import sys

import core


def cmd_status(_a):
    s = core.get_status()
    conn, _, batt, verdict, _ = core.describe(s)
    print(conn)
    print(batt)
    print(verdict)
    if s.get("serial"):
        print(f"serial:  {s['serial']} ({s.get('link')})")
        v, top = s.get("volume"), s.get("volume_max")
        pct = core.volume_percent(v, top)
        if pct is not None:
            print(f"volume:  {pct}% ({v}/{top})")
        if s.get("awake") is not None:
            print(f"screen:  {'on' if s['awake'] else 'off'}"
                  + (" (locked)" if s.get("keyguard") else ""))
    return 0


def cmd_lock(_a):
    core.set_screen(core.resolve_target(), on=False)
    print("Screen off.")
    return 0


def cmd_unlock(_a):
    core.set_screen(core.resolve_target(), on=True)
    print("Screen on.")
    return 0


def cmd_volume(a):
    if a.level is None:
        s = core.get_status()
        pct = core.volume_percent(s.get("volume"), s.get("volume_max"))
        if pct is None:
            print("Media volume: unknown")
        else:
            print(f"Media volume: {pct}% ({s['volume']}/{s['volume_max']})")
        return 0
    core.set_volume(core.connected_serial(), a.level)
    print(f"Media volume set to index {a.level}.")
    return 0


def cmd_push(a):
    name = core.push_file(core.connected_serial(), a.file)
    print(f"Sent “{name}” to {core.PUSH_TARGET} on the phone.")
    return 0


def cmd_pull(a):
    dest = core.pull_file(core.connected_serial(), a.remote, a.dest)
    print(f"Saved to {dest}")
    return 0


def cmd_mirror(_a):
    serial = core.resolve_target()
    cmd = [core.SCRCPY, "-s", serial, "--no-audio",
           "--shortcut-mod=lctrl", "--legacy-paste",
           "--window-title=Android mirror"]
    try:
        return subprocess.call(cmd, cwd=core.SCRCPY_DIR,
                               env=dict(os.environ, ADB=core.ADB))
    except OSError:
        raise core.Fail("Couldn't start scrcpy — is it installed and on PATH?")


def cmd_gui(_a):
    try:
        import mirror
    except Exception as e:  # noqa: BLE001 - report any import/toolkit failure
        raise core.Fail(
            "The GUI needs GTK4 + libadwaita + PyGObject (Linux desktop). "
            f"Could not load it: {e}")
    return mirror.App().run([])


COMMANDS = {
    "status": cmd_status, "lock": cmd_lock, "unlock": cmd_unlock,
    "volume": cmd_volume, "push": cmd_push, "pull": cmd_pull,
    "mirror": cmd_mirror, "gui": cmd_gui,
}


def build_parser():
    p = argparse.ArgumentParser(
        prog="amctl", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", metavar="command")
    sub.add_parser("status", help="show connection, battery and readiness")
    sub.add_parser("lock", help="turn the screen off")
    sub.add_parser("unlock", help="wake the screen (won't bypass a PIN)")
    pv = sub.add_parser("volume", help="show or set the media volume")
    pv.add_argument("level", nargs="?", type=int,
                    help="volume index to set (omit to just show it)")
    pp = sub.add_parser("push", help=f"send a file (< {core.MAX_FILE_MB} MB) "
                                     "to the phone's Download folder")
    pp.add_argument("file")
    pl = sub.add_parser("pull", help="copy a file from the phone to this PC")
    pl.add_argument("remote", help="path on the phone, e.g. /sdcard/Download/x")
    pl.add_argument("dest", nargs="?", default=".",
                    help="local folder or file (default: current dir)")
    sub.add_parser("mirror", help="open the screen mirror (needs a display)")
    sub.add_parser("gui", help="launch the desktop GUI (Linux)")
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 2
    try:
        return COMMANDS[args.cmd](args) or 0
    except core.Fail as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
