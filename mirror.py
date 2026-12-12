#!/usr/bin/env python3
"""
Android Mirror - one button.

Mirrors the phone's screen to this PC (over USB, or over Wi-Fi / USB tethering)
with scrcpy, so the phone can be used from the PC with mouse and keyboard.

While the mirror window is open the clipboard is shared both ways: Ctrl+C copies
the phone's selection to this PC and Ctrl+V pastes this PC's clipboard into the
phone. A "Send file to phone" button copies a file (< 5 MB) into the phone's
Download folder.

Run:  python3 mirror.py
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
import threading
import time
import traceback

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
# Prefer a bundled scrcpy sitting next to this script (a verified official
# build); otherwise fall back to scrcpy / adb found on PATH, which is what a
# normal install has. This keeps the repo free of large third-party binaries.
_BUNDLED_DIR = os.path.join(HERE, "tools", "scrcpy-linux-x86_64-v5.0.1")
_BUNDLED_SCRCPY = os.path.join(_BUNDLED_DIR, "scrcpy")
if os.access(_BUNDLED_SCRCPY, os.X_OK):
    SCRCPY, SCRCPY_DIR = _BUNDLED_SCRCPY, _BUNDLED_DIR
else:
    SCRCPY, SCRCPY_DIR = (shutil.which("scrcpy") or "scrcpy"), HERE
ADB = shutil.which("adb") or "adb"
PORT = 5555
PUSH_TARGET = "/sdcard/Download/"               # where "Send file" drops files
MAX_FILE_MB = 5
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024      # a file must be smaller than this
STATE_DIR = os.path.join(
    os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")),
    "android-mirror")
IP_FILE = os.path.join(STATE_DIR, "phone_ip")      # last-known phone Wi-Fi IP
LOG_FILE = os.path.join(STATE_DIR, "scrcpy.log")   # output of the last mirror run
# Interfaces never worth scanning for the phone (containers / virtual bridges).
SKIP_IFACES = ("lo", "docker", "br-", "veth", "virbr", "tun", "tap")


class Fail(Exception):
    """A user-facing reason the mirror could not start (shown on the button)."""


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
    tell "plugged in but the adb server is stale" from "nothing plugged in"
    without a per-vendor list, so it works for any Android phone."""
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
    """Read the phone's current Wi-Fi IP over USB (it changes with DHCP)."""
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


def local_subnets():
    """[(network, own_ip)] for real interfaces only, capped at /24."""
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    nets = []
    for m in re.finditer(r"^\d+:\s+(\S+)\s+inet (\d+\.\d+\.\d+\.\d+)/(\d+)",
                         out, re.M):
        name, ip, plen = m.group(1), m.group(2), int(m.group(3))
        if name.startswith(SKIP_IFACES):
            continue
        iface = ipaddress.IPv4Interface(f"{ip}/{plen}")
        if not iface.ip.is_private:
            continue
        net = (iface.network if plen >= 24
               else ipaddress.IPv4Network(f"{ip}/24", strict=False))
        nets.append((net, iface.ip))
    return nets


def port_open(ip, timeout=0.5):
    try:
        with socket.create_connection((ip, PORT), timeout=timeout):
            return True
    except OSError:
        return False


def scan_for_adb():
    """IPs on the local network(s) with the adb TCP port open."""
    hosts = [str(h) for net, me in local_subnets()
             for h in net.hosts() if h != me]
    with concurrent.futures.ThreadPoolExecutor(64) as ex:
        return [ip for ip, ok in zip(hosts, ex.map(port_open, hosts)) if ok]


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
    """Pick the adb serial to mirror: USB first, else Wi-Fi. Raises Fail."""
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


# ------------------------------------------------------------------- scrcpy
def launch_mirror(serial):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(LOG_FILE, "wb") as log:
            return subprocess.Popen(
                [SCRCPY, "-s", serial, "--no-audio",
                 # Share the clipboard both ways with the familiar keys:
                 # Ctrl+C copies the phone's selection to this PC, Ctrl+V pastes
                 # this PC's clipboard into the phone. scrcpy's default shortcut
                 # key is Alt/Super (why a plain Ctrl+V never pasted before);
                 # lctrl moves it to Ctrl. --legacy-paste injects the text as key
                 # events, so paste works even on ROMs that do not paste a
                 # programmatically-set device clipboard.
                 "--shortcut-mod=lctrl", "--legacy-paste",
                 "--window-title=Android mirror"],
                cwd=SCRCPY_DIR, env=dict(os.environ, ADB=ADB),
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    except OSError:
        raise Fail("Couldn't start scrcpy")


def stop_mirror(proc):
    """Terminate scrcpy and everything it spawned (its whole process group)."""
    if not proc or proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(pgid, signal.SIGKILL)
            proc.wait()
    except (ProcessLookupError, PermissionError):
        pass


# ------------------------------------------------------------- file transfer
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


# ------------------------------------------------------------- lock / unlock
# One lock at a time around "find the phone + act on it", so the two buttons
# (and the background label refresh) never fight over the adb server.
ADB_LOCK = threading.Lock()


# One adb round-trip for everything the panel needs (screen + battery).
PHONE_QUERY = ("dumpsys power | grep -m1 mWakefulness=; "
               "dumpsys window | grep -o -m1 'isKeyguardShowing=[a-z]*'; "
               "dumpsys battery | grep -E 'level:|status:'; "
               # media volume (stream 3). `cmd media_session volume --get`
               # prints nothing on this ROM, and this grep drops context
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
    The phone has no PIN; if one is ever set, unlock reports it, never guesses."""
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
    raise Fail("Still locked. Does the phone have a PIN?" if on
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


# ------------------------------------------------------------- status panel
def get_status():
    """Snapshot for the status panel. Light: never scans or restarts adb. It
    only re-attaches Wi-Fi when the last-known IP answers on the adb port."""
    devs = list_devices()
    if not ready(devs, False) and not ready(devs, True):
        ip = saved_ip()
        if ip and port_open(ip, 0.4):
            adb_connect(ip)
            devs = list_devices()
    usb, wifi = ready(devs, False), ready(devs, True)
    serial = (usb or wifi or [None])[0]
    status = {"scrcpy_ok": os.access(SCRCPY, os.X_OK), "serial": serial}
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
    """(connection, conn_style, battery, verdict, verdict_style) for the panel."""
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
                   "none": "Not ready: plug in USB, or press Mirror "
                           "to try Wi-Fi"}[st]
        verdict_style = "error" if st == "none" else "warning"
    return conn, conn_style, battery, verdict, verdict_style


# ----------------------------------------------------------------------- GUI
BUTTON_WIDTH = 250
CSS = """
.mirror-btn { font-size: 1.2rem; font-weight: 700; padding: 18px 40px; }
"""


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Android Mirror",
                         default_width=380, default_height=660,
                         resizable=False)
        self.proc = None
        self.lock_busy = False
        self.lock_hold_until = 0.0     # keep an error message visible until then
        self.vol_serial = None         # phone the slider talks to (from status)
        self.vol_latest = None         # newest slider index; older sends are skipped
        self.vol_timer = 0             # debounce timer id
        self.vol_hold_until = 0.0      # while the user is moving it, don't overwrite
        self.vol_syncing = False       # True while WE move the slider (no echo)
        self.vol_send_lock = threading.Lock()
        self.label = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                               max_width_chars=22)
        self.button = Gtk.Button(child=self.label, halign=Gtk.Align.CENTER,
                                 width_request=BUTTON_WIDTH)
        self.button.add_css_class("pill")
        self.button.add_css_class("mirror-btn")
        self.button.connect("clicked", self.on_click)

        self.lock_label = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                                    max_width_chars=22)
        self.lock_button = Gtk.Button(child=self.lock_label,
                                      halign=Gtk.Align.CENTER,
                                      width_request=BUTTON_WIDTH)
        self.lock_button.add_css_class("pill")
        self.lock_button.add_css_class("mirror-btn")
        self.lock_button.connect("clicked", self.on_lock_click)

        def info_label(css):
            lbl = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                            max_width_chars=32)
            lbl.add_css_class(css)
            return lbl

        self.st_conn = info_label("title-4")
        self.st_batt = info_label("body")
        self.st_ready = info_label("body")
        self.st_conn.set_text("Checking phone…")
        status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                         halign=Gtk.Align.CENTER, margin_bottom=10)
        for lbl in (self.st_conn, self.st_batt, self.st_ready):
            status.append(lbl)

        self.vol_icon = Gtk.Image.new_from_icon_name(volume_icon(None))
        self.vol_icon.set_pixel_size(22)
        self.volume = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL,
                                               0, 15, 1)
        self.volume.set_hexpand(True)
        self.volume.set_draw_value(False)
        self.volume.set_round_digits(0)
        self.volume.set_sensitive(False)          # until a phone reports it
        self.volume.connect("value-changed", self.on_volume_changed)
        self.vol_label = Gtk.Label(label="—", width_chars=4, xalign=1)
        volume_row = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER,
                             width_request=BUTTON_WIDTH + 30, margin_top=6)
        for widget in (self.vol_icon, self.volume, self.vol_label):
            volume_row.append(widget)

        self.send_btn = Gtk.Button(label="Send file to phone…",
                                   halign=Gtk.Align.CENTER,
                                   width_request=BUTTON_WIDTH)
        self.send_btn.add_css_class("pill")
        self.send_btn.set_tooltip_text(
            f"Copy a file under {MAX_FILE_MB} MB to the phone's Download folder")
        self.send_btn.connect("clicked", self.on_send_file)

        hint = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                         max_width_chars=34)
        hint.add_css_class("dim-label")
        hint.add_css_class("caption")
        hint.set_text("In the mirror window, Ctrl+C and Ctrl+V copy and paste "
                      "text between the phone and this PC.")

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                      halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        box.append(status)                 # phone status
        box.append(self.lock_button)       # 1) lock / unlock
        box.append(self.button)            # 2) mirror
        box.append(volume_row)             # 3) media volume
        box.append(self.send_btn)          # 4) send a file to the phone
        box.append(hint)                   # clipboard how-to

        self.toasts = Adw.ToastOverlay()
        self.toasts.set_child(box)
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        view.set_content(self.toasts)
        self.set_content(view)
        self.connect("close-request", self.on_close)
        self.set_state("Mirror phone")
        self.show_lock_label(None)
        threading.Thread(target=self.poll_status, daemon=True).start()

    # -- state --
    def set_state(self, text, busy=False, live=False):
        self.label.set_text(text)
        self.button.set_sensitive(not busy)
        self.button.remove_css_class("suggested-action")
        self.button.remove_css_class("destructive-action")
        self.button.add_css_class("destructive-action" if live
                                  else "suggested-action")

    def flash_error(self, msg):
        self.set_state(msg)

        def back():
            if self.proc is None and self.label.get_text() == msg:
                self.set_state("Mirror phone")
            return False

        GLib.timeout_add_seconds(6, back)

    # -- actions --
    def on_click(self, _button):
        proc = self.proc
        if proc and proc.poll() is None:                    # live -> stop
            self.set_state("Stopping…", busy=True)
            threading.Thread(target=stop_mirror, args=(proc,),
                             daemon=True).start()
            return
        self.set_state("Connecting…", busy=True)
        threading.Thread(target=self.start_worker, daemon=True).start()

    def start_worker(self):
        try:
            with ADB_LOCK:
                proc = launch_mirror(resolve_target())
        except Fail as e:
            GLib.idle_add(self.flash_error, str(e))
            return
        except Exception:                                   # never hang on "Connecting…"
            traceback.print_exc()
            GLib.idle_add(self.flash_error, "Unexpected error")
            return
        self.proc = proc
        GLib.idle_add(self.set_state, "Stop mirroring", False, True)
        threading.Thread(target=self.watch, args=(proc, time.time()),
                         daemon=True).start()

    def watch(self, proc, started):
        """When scrcpy ends (window closed, Stop, or crash) reset the button."""
        proc.wait()
        crashed = time.time() - started < 4 and proc.returncode > 0
        GLib.idle_add(self.ended, crashed)

    def ended(self, crashed):
        self.proc = None
        if crashed:
            self.flash_error("Mirror failed to start. See scrcpy.log")
        else:
            self.set_state("Mirror phone")

    # -- media volume --
    def show_volume(self, index, top):
        percent = volume_percent(index, top)
        self.vol_label.set_text("—" if percent is None else f"{percent}%")
        self.vol_icon.set_from_icon_name(volume_icon(percent))

    def apply_volume(self, s):
        """Follow the phone's real volume (e.g. changed with its own keys)."""
        index, top = s.get("volume"), s.get("volume_max")
        known = index is not None and bool(top)
        self.volume.set_sensitive(known)
        self.vol_serial = s.get("serial")
        if not known:
            self.show_volume(None, None)
            return
        if time.time() < self.vol_hold_until:     # user is mid-drag: don't fight
            return
        self.show_volume(index, top)
        self.vol_syncing = True                   # our own move must not be sent
        self.volume.set_range(0, top)
        self.volume.set_value(index)
        self.vol_syncing = False

    def on_volume_changed(self, scale):
        if self.vol_syncing:
            return
        index = int(round(scale.get_value()))
        self.show_volume(index, int(scale.get_adjustment().get_upper()))
        self.vol_latest = index
        self.vol_hold_until = time.time() + 3
        if self.vol_timer:                        # debounce a drag: send the last
            GLib.source_remove(self.vol_timer)
        self.vol_timer = GLib.timeout_add(150, self.send_volume)

    def send_volume(self):
        self.vol_timer = 0
        if self.vol_serial is not None and self.vol_latest is not None:
            threading.Thread(target=self.volume_worker,
                             args=(self.vol_serial, self.vol_latest),
                             daemon=True).start()
        return False

    def volume_worker(self, serial, index):
        with self.vol_send_lock:
            if index == self.vol_latest:          # skip values the slider left
                set_volume(serial, index)

    # -- lock / unlock --
    def show_lock_label(self, awake):
        """Label follows the phone's real screen state (None = unknown)."""
        if self.lock_busy or time.time() < self.lock_hold_until:
            return
        self.lock_label.set_text("Lock phone" if awake else
                                 "Unlock phone" if awake is False
                                 else "Lock / Unlock")

    def poll_status(self):
        """Every few seconds: refresh the status panel and the lock label
        (e.g. after the phone is unplugged, or auto-sleeps)."""
        while True:
            if not self.lock_busy and ADB_LOCK.acquire(blocking=False):
                status = None
                try:
                    status = get_status()
                except Exception:
                    traceback.print_exc()
                finally:
                    ADB_LOCK.release()
                if status:
                    GLib.idle_add(self.apply_status, status)
            time.sleep(3)

    def apply_status(self, s):
        conn, conn_style, battery, verdict, verdict_style = describe(s)
        self.st_batt.set_text(battery)
        for lbl, text, style in ((self.st_conn, "● " + conn, conn_style),
                                 (self.st_ready, verdict, verdict_style)):
            lbl.set_text(text)
            for cls in ("success", "warning", "error"):
                lbl.remove_css_class(cls)
            lbl.add_css_class(style)
        self.show_lock_label(s["awake"])
        self.apply_volume(s)

    def on_lock_click(self, _button):
        self.lock_busy = True
        self.lock_button.set_sensitive(False)
        self.lock_label.set_text("Working…")
        threading.Thread(target=self.lock_worker, daemon=True).start()

    def lock_worker(self):
        try:
            with ADB_LOCK:
                unlocked = toggle_lock()
        except Fail as e:
            GLib.idle_add(self.lock_done, None, str(e))
            return
        except Exception:
            traceback.print_exc()
            GLib.idle_add(self.lock_done, None, "Unexpected error")
            return
        GLib.idle_add(self.lock_done, unlocked, None)

    def lock_done(self, unlocked, error):
        self.lock_busy = False
        self.lock_button.set_sensitive(True)
        if error:
            self.lock_label.set_text(error)
            self.lock_hold_until = time.time() + 6
        else:
            self.show_lock_label(unlocked)

    # -- file transfer --
    def toast(self, text):
        self.toasts.add_toast(Adw.Toast.new(text))

    def on_send_file(self, _button):
        dialog = Gtk.FileDialog(title="Send a file to the phone", modal=True)
        dialog.open(self, None, self.on_file_chosen)

    def on_file_chosen(self, dialog, result):
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error:
            return                              # cancelled, or could not open
        path = gfile.get_path() if gfile else None
        if not path:
            self.toast("That file has no local path to send")
            return
        self.send_btn.set_sensitive(False)
        self.send_btn.set_label("Sending…")
        threading.Thread(target=self.send_worker, args=(path,),
                         daemon=True).start()

    def send_worker(self, path):
        try:
            with ADB_LOCK:
                name = push_file(connected_serial(), path)
        except Fail as e:
            GLib.idle_add(self.send_done, None, str(e))
            return
        except Exception:
            traceback.print_exc()
            GLib.idle_add(self.send_done, None, "Unexpected error")
            return
        GLib.idle_add(self.send_done, name, None)

    def send_done(self, name, error):
        self.send_btn.set_sensitive(True)
        self.send_btn.set_label("Send file to phone…")
        self.toast(f"Sent “{name}” to the phone’s Download folder"
                   if name else error)

    def on_close(self, _win):
        stop_mirror(self.proc)
        return False


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id="io.github.jsuyog.AndroidMirror")

    def do_startup(self):
        Adw.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self):
        win = self.get_active_window() or Window(self)
        win.present()

    def do_shutdown(self):
        # however the app ends (window closed, quit, ...), never orphan scrcpy
        win = self.get_active_window()
        if win:
            stop_mirror(win.proc)
        Adw.Application.do_shutdown(self)


if __name__ == "__main__":
    App().run()
