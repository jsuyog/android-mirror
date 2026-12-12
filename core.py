#!/usr/bin/env python3
"""
Android Mirror - engine.

All the phone/adb/scrcpy logic, with no GUI and no OS-specific assumptions, so
it runs the same on Linux, Windows and macOS, with or without a desktop. The
GTK desktop app (mirror.py) and the command line (amctl.py) both import it.

Only `launch_mirror`/`mirror` need a display (scrcpy opens a window); status,
lock/unlock, volume and file transfer all work headless.
"""
import concurrent.futures
import ipaddress
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# Prefer a bundled scrcpy sitting next to this script (a verified official
# build); otherwise fall back to scrcpy / adb found on PATH (what a normal
# install has). shutil.which finds scrcpy.exe / adb.exe on Windows too.
_BUNDLED_DIR = os.path.join(HERE, "tools", "scrcpy-linux-x86_64-v5.0.1")
_BUNDLED_SCRCPY = os.path.join(_BUNDLED_DIR, "scrcpy")
if os.access(_BUNDLED_SCRCPY, os.X_OK):
    SCRCPY, SCRCPY_DIR = _BUNDLED_SCRCPY, _BUNDLED_DIR
else:
    SCRCPY, SCRCPY_DIR = (shutil.which("scrcpy") or "scrcpy"), HERE
ADB = shutil.which("adb") or "adb"
PORT = 5555
PUSH_TARGET = "/sdcard/Download/"               # where push drops files
MAX_FILE_MB = 5
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024      # a file must be smaller than this


def _state_dir():
    """Per-OS place to keep the last-known phone IP and the scrcpy log."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser(
            "~/.local/state")
    return os.path.join(base, "android-mirror")


STATE_DIR = _state_dir()
IP_FILE = os.path.join(STATE_DIR, "phone_ip")      # last-known phone Wi-Fi IP
LOG_FILE = os.path.join(STATE_DIR, "scrcpy.log")   # output of the last mirror run

# One lock at a time around "find the phone + act on it", so concurrent callers
# (the GUI's buttons and its background refresh) never fight over the adb server.
ADB_LOCK = threading.Lock()


class Fail(Exception):
    """A user-facing reason something could not be done."""


# ---------------------------------------------------------------- adb helpers
def adb(*args, timeout=8):
    """Run adb, return stdout ('' on any failure)."""
    try:
        r = subprocess.run([ADB, *args], capture_output=True, text=True,
                           timeout=timeout)
        return r.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def list_devices():
    """[(serial, state)] parsed from `adb devices`."""
    devs = []
    for ln in adb("devices").splitlines():
        parts = ln.split()
        if len(parts) < 2 or ln.startswith(("List of", "*")):
            continue
        devs.append((parts[0], parts[1]))
    return devs


def is_wifi(serial):
    """ip:port or mDNS-style serials are network transports; the rest are USB."""
    return bool(re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", serial)
                or serial.startswith("adb-"))


def ready(devs, wifi):
    """Serials in state 'device' that are (wifi=True) or are not (False) network."""
    return [s for s, st in devs if st == "device" and is_wifi(s) == wifi]


def android_adb_on_usb():
    """True if a device exposing the standard Android ADB interface (USB class
    ff / subclass 42 / protocol 01) is on the bus, whatever its vendor. Lets us
    tell "plugged in but the adb server is stale" from "nothing plugged in".
    Linux-only (reads sysfs); elsewhere returns False and we rely on adb alone."""
    if not sys.platform.startswith("linux"):
        return False
    base = "/sys/bus/usb/devices"
    try:
        entries = os.listdir(base)
    except OSError:
        return False
    for d in entries:
        try:
            with open(f"{base}/{d}/bInterfaceClass") as f:
                if f.read().strip() != "ff":
                    continue
            with open(f"{base}/{d}/bInterfaceSubClass") as f:
                if f.read().strip() != "42":
                    continue
            with open(f"{base}/{d}/bInterfaceProtocol") as f:
                if f.read().strip() != "01":
                    continue
            return True
        except OSError:
            continue
    return False


def wait_for_devices(seconds):
    """Poll `adb devices` until it lists something; True if it did."""
    end = time.time() + seconds
    while True:
        if list_devices():
            return True
        if time.time() >= end:
            return False
        time.sleep(0.5)


def ensure_server():
    """Start adb. If the phone is on the USB bus but adb lists nothing, the
    long-running server has gone stale (seen after a USB reset) -> restart it."""
    adb("start-server", timeout=15)
    if not android_adb_on_usb() or wait_for_devices(2):
        return
    adb("kill-server")
    adb("start-server", timeout=15)
    wait_for_devices(5)


# ------------------------------------------------------------- Wi-Fi support
def saved_ip():
    try:
        with open(IP_FILE) as f:
            ip = f.read().strip()
        ipaddress.IPv4Address(ip)
        return ip
    except (OSError, ValueError):
        return None


def save_ip(ip):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(IP_FILE, "w") as f:
            f.write(ip)
    except OSError:
        pass


def remember_phone_ip(serial):
    """Read the phone's current Wi-Fi IP over USB (it changes with DHCP). The
    `ip` command here runs on the phone via adb, so this is OS-independent."""
    out = adb("-s", serial, "shell", "ip", "-4", "-o", "addr", "show", "wlan0")
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", out)
    if m:
        save_ip(m.group(1))


def ensure_tcpip(serial):
    """Put the phone's adbd in TCP mode so Wi-Fi mirroring works after unplug.
    The setting is lost when the phone reboots; re-applying needs USB once."""
    if adb("-s", serial, "shell", "getprop",
           "service.adb.tcp.port").strip() == str(PORT):
        return
    adb("-s", serial, "tcpip", str(PORT))
    time.sleep(2)                                   # adbd restarts, USB drops
    adb("-s", serial, "wait-for-device", timeout=12)


def primary_ipv4():
    """This machine's main LAN IPv4 (the interface with a route out), or None.
    Uses a UDP socket with no traffic, so it needs no external command and works
    on Linux, Windows and macOS."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def port_open(ip, timeout=0.5):
    try:
        with socket.create_connection((ip, PORT), timeout=timeout):
            return True
    except OSError:
        return False


def scan_for_adb():
    """IPs on this machine's main /24 with the adb TCP port open."""
    ip = primary_ipv4()
    if not ip:
        return []
    try:
        net = ipaddress.IPv4Network(ip + "/24", strict=False)
        me = ipaddress.IPv4Address(ip)
    except ValueError:
        return []
    hosts = [str(h) for h in net.hosts() if h != me]
    with concurrent.futures.ThreadPoolExecutor(64) as ex:
        return [h for h, ok in zip(hosts, ex.map(port_open, hosts)) if ok]


def adb_connect(ip):
    adb("connect", f"{ip}:{PORT}", timeout=6)
    return f"{ip}:{PORT}" in ready(list_devices(), wifi=True)


def wifi_target():
    """An ip:port serial for the phone over the network, or None."""
    already = ready(list_devices(), wifi=True)
    if already:
        return already[0]
    tried = set()
    ip = saved_ip()
    if ip:
        tried.add(ip)
        if adb_connect(ip):
            return f"{ip}:{PORT}"
    for ip in scan_for_adb():                 # IP drifted (DHCP): look for it
        if ip in tried:
            continue
        if adb_connect(ip):
            save_ip(ip)
            return f"{ip}:{PORT}"
        adb("disconnect", f"{ip}:{PORT}")
    return None


def resolve_target():
    """Pick the adb serial to use: USB first, else Wi-Fi. Raises Fail."""
    ensure_server()
    devs = list_devices()
    usb = ready(devs, wifi=False)
    if usb:
        remember_phone_ip(usb[0])
        ensure_tcpip(usb[0])
        return (ready(list_devices(), wifi=False) or usb)[0]
    if any(st == "unauthorized" for _, st in devs):
        raise Fail("Allow USB debugging on the phone")
    target = wifi_target()
    if target:
        return target
    if android_adb_on_usb():
        raise Fail("Phone is on USB but ADB can't see it. "
                   "Unplug and re-plug, and accept the debugging prompt.")
    raise Fail("Phone not found. Plug in USB, or join the same Wi-Fi.")


def connected_serial():
    """A phone serial already in state 'device' (USB first), without changing
    the phone's adb mode. Raises Fail if none is usable."""
    ensure_server()
    devs = list_devices()
    usb, wifi = ready(devs, False), ready(devs, True)
    if usb or wifi:
        return (usb or wifi)[0]
    if any(st == "unauthorized" for _, st in devs):
        raise Fail("Allow USB debugging on the phone")
    ip = saved_ip()                               # try the last-known Wi-Fi IP
    if ip and port_open(ip, 0.5) and adb_connect(ip):
        return f"{ip}:{PORT}"
    raise Fail("Phone not found. Plug in USB, or join the same Wi-Fi.")


# ------------------------------------------------------------------- scrcpy
def launch_mirror(serial):
    """Start scrcpy mirroring `serial`; returns the Popen. Needs a display.

    Shares the clipboard both ways with the familiar keys: Ctrl+C copies the
    phone's selection to this PC, Ctrl+V pastes this PC's clipboard into the
    phone. scrcpy's default shortcut key is Alt/Super (why a plain Ctrl+V never
    pasted); lctrl moves it to Ctrl. --legacy-paste injects the text as key
    events, so paste works even on ROMs that ignore a programmatically-set
    device clipboard."""
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        # Own process group so stop_mirror can take scrcpy and its adb child down
        # together, on POSIX and on Windows.
        group = ({"start_new_session": True} if os.name == "posix" else
                 {"creationflags": getattr(subprocess,
                                           "CREATE_NEW_PROCESS_GROUP", 0)})
        with open(LOG_FILE, "wb") as log:
            return subprocess.Popen(
                [SCRCPY, "-s", serial, "--no-audio",
                 "--shortcut-mod=lctrl", "--legacy-paste",
                 "--window-title=Android mirror"],
                cwd=SCRCPY_DIR, env=dict(os.environ, ADB=ADB),
                stdout=log, stderr=subprocess.STDOUT, **group)
    except OSError:
        raise Fail("Couldn't start scrcpy")


def stop_mirror(proc):
    """Terminate scrcpy and everything it spawned."""
    if not proc or proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(pgid, signal.SIGKILL)
                proc.wait()
        else:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    except (ProcessLookupError, PermissionError, OSError):
        pass


# ------------------------------------------------------------- file transfer
def push_file(serial, path):
    """Copy one PC file (< 5 MB) to the phone's Download folder with `adb push`.
    Returns the file's name on success; raises Fail with a user-facing reason."""
    try:
        size = os.path.getsize(path)
    except OSError:
        raise Fail("Can't read that file")
    if size == 0:
        raise Fail("That file is empty")
    if size >= MAX_FILE_BYTES:
        raise Fail(f"Too big: {size / 1024 / 1024:.1f} MB "
                   f"(limit {MAX_FILE_MB} MB)")
    try:
        r = subprocess.run([ADB, "-s", serial, "push", path, PUSH_TARGET],
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        raise Fail("Transfer failed")
    if r.returncode != 0 or "1 file pushed" not in (r.stdout + r.stderr):
        raise Fail("Transfer failed")
    # `adb push` writes the file but never tells Android's MediaStore about it,
    # so it stays invisible to the Downloads app / Gallery until something scans
    # it. Nudge a scan two ways for broad version coverage; both best effort (the
    # file is already safely on disk even if they fail):
    name = os.path.basename(path)
    remote = PUSH_TARGET.rstrip("/") + "/" + name
    adb("-s", serial, "shell",                        # Android 10+: scan volume
        "content call --uri content://media --method scan_volume "
        "--arg external_primary", timeout=25)
    adb("-s", serial, "shell",                        # older Android: scan file
        "am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE "
        "-d " + shlex.quote("file://" + remote), timeout=15)
    return name


def pull_file(serial, remote, dest="."):
    """Copy a file from the phone to the PC with `adb pull`. Returns the local
    path written; raises Fail with a user-facing reason."""
    try:
        r = subprocess.run([ADB, "-s", serial, "pull", remote, dest],
                           capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        raise Fail("Pull failed")
    if r.returncode != 0 or "pulled" not in (r.stdout + r.stderr):
        raise Fail("Pull failed: " + (r.stderr.strip() or "file not found"))
    return (os.path.join(dest, os.path.basename(remote))
            if os.path.isdir(dest) else dest)


# ------------------------------------------------------------- lock / unlock
# One adb round-trip for everything the panel needs (screen + battery + volume).
PHONE_QUERY = ("dumpsys power | grep -m1 mWakefulness=; "
               "dumpsys window | grep -o -m1 'isKeyguardShowing=[a-z]*'; "
               "dumpsys battery | grep -E 'level:|status:'; "
               # media volume (stream 3). `cmd media_session volume --get`
               # prints nothing on some ROMs, and this grep drops context
               # after -m1, so: no -m1, cut the output with head instead.
               "dumpsys audio | grep -A10 -- '- STREAM_MUSIC:' | head -11")
VOLUME_STREAM = "3"                     # STREAM_MUSIC = the media volume
CHARGE_TEXT = {2: "Charging", 3: "On battery", 4: "Not charging", 5: "Full"}


def parse_phone(out):
    """Screen + battery facts from PHONE_QUERY output; None where unreadable."""
    def num(pattern):
        found = re.search(pattern, out, re.M)
        return int(found.group(1)) if found else None

    w = re.search(r"mWakefulness=(\w+)", out)
    k = re.search(r"isKeyguardShowing=(\w+)", out)
    return {"awake": (w.group(1) == "Awake") if w else None,
            "keyguard": (k.group(1) == "true") if k else None,
            "level": num(r"^\s*level: (\d+)"),
            "charge": CHARGE_TEXT.get(num(r"^\s*status: (\d+)")),
            "volume": num(r"^\s*streamVolume:(\d+)"),
            "volume_max": num(r"^\s*Max: (\d+)")}


def read_phone(serial):
    return parse_phone(adb("-s", serial, "shell", PHONE_QUERY))


def screen_state(serial):
    """(awake, keyguard_showing); an item is None if it can't be read."""
    d = read_phone(serial)
    return d["awake"], d["keyguard"]


def set_screen(serial, on):
    """Unlock (wake + dismiss keyguard) or lock (sleep), then verify it took.
    A secure lock is never bypassed: if the phone has a PIN/pattern, unlock only
    wakes the screen and reports it is still locked, it never guesses."""
    if on:
        adb("-s", serial, "shell", "input keyevent 224; wm dismiss-keyguard")
    else:
        adb("-s", serial, "shell", "input keyevent 223")
    end = time.time() + 4
    while True:
        awake, keyguard = screen_state(serial)
        if on and awake and not keyguard:
            return
        if not on and awake is False:
            return
        if time.time() >= end:
            break
        time.sleep(0.4)
    raise Fail("Still locked — does the phone have a PIN/pattern?" if on
               else "Couldn't lock the phone")


def toggle_lock():
    """Lock if the screen is on, else unlock. Returns True if now unlocked."""
    serial = resolve_target()
    awake, _ = screen_state(serial)
    set_screen(serial, on=not awake)
    return not awake


# ------------------------------------------------------------ media volume
def set_volume(serial, index):
    """Set the phone's media volume (applies to whatever output is active)."""
    adb("-s", serial, "shell", "cmd", "media_session", "volume",
        "--stream", VOLUME_STREAM, "--set", str(index))


def volume_percent(index, top):
    return round(100 * index / top) if index is not None and top else None


def volume_icon(percent):
    """Speaker icon that follows the level (None = unknown -> neutral)."""
    name = ("medium" if percent is None else "muted" if percent == 0 else
            "low" if percent <= 33 else "medium" if percent <= 66 else "high")
    return f"audio-volume-{name}-symbolic"


# ------------------------------------------------------------- status
def get_status():
    """Snapshot for callers. Light: never scans or restarts adb. It only
    re-attaches Wi-Fi when the last-known IP answers on the adb port."""
    devs = list_devices()
    if not ready(devs, False) and not ready(devs, True):
        ip = saved_ip()
        if ip and port_open(ip, 0.4):
            adb_connect(ip)
            devs = list_devices()
    usb, wifi = ready(devs, False), ready(devs, True)
    serial = (usb or wifi or [None])[0]
    status = {"scrcpy_ok": bool(shutil.which(SCRCPY) or os.access(SCRCPY, os.X_OK)),
              "serial": serial}
    if serial:
        status.update(state="connected", link="USB" if usb else "Wi-Fi",
                      **read_phone(serial))
        return status
    states = {st for _, st in devs}
    state = ("unauthorized" if "unauthorized" in states
             else "offline" if states
             else "blind" if android_adb_on_usb() else "none")
    status.update(state=state, link=None, awake=None, keyguard=None,
                  level=None, charge=None, volume=None, volume_max=None)
    return status


def describe(s):
    """(connection, conn_style, battery, verdict, verdict_style) for display."""
    st = s["state"]
    conn = ("Connected · " + str(s["link"]) if st == "connected" else
            {"unauthorized": "Needs permission", "offline": "Phone offline",
             "blind": "On USB, not visible to ADB",
             "none": "Not connected"}[st])
    conn_style = ("success" if st == "connected"
                  else "error" if st == "none" else "warning")
    if s["level"] is None:
        battery = "Battery unknown"
    else:
        battery = f"Battery {s['level']}%"
        if s["charge"]:
            battery += f" · {s['charge']}"
    if st == "connected" and s["scrcpy_ok"]:
        verdict, verdict_style = "Ready to mirror, control & send files", "success"
    elif st == "connected":
        verdict, verdict_style = "Not ready: scrcpy is missing", "error"
    else:
        verdict = {"unauthorized": "Not ready: allow USB debugging on the phone",
                   "offline": "Not ready: unplug and re-plug the cable",
                   "blind": "Not ready: unplug and re-plug the USB cable",
                   "none": "Not ready: plug in USB, or try Wi-Fi"}[st]
        verdict_style = "error" if st == "none" else "warning"
    return conn, conn_style, battery, verdict, verdict_style
