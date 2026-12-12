#!/usr/bin/env python3
"""
Android Mirror - GTK4 / libadwaita desktop GUI (Linux).

One window to mirror and control an Android phone over adb + scrcpy: a Mirror
button, Lock/Unlock, live status, a media-volume slider, and a "Send file to
phone" button. Inside the mirror window the clipboard is shared both ways
(Ctrl+C / Ctrl+V).

This is the Linux desktop front-end. For a cross-platform, headless-friendly
command line (Linux / Windows / macOS), use amctl.py instead; both share core.py.

Run:  python3 mirror.py
"""
import threading
import time
import traceback

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from core import (  # noqa: E402
    ADB_LOCK, Fail, MAX_FILE_MB, connected_serial, describe, get_status,
    launch_mirror, push_file, resolve_target, set_volume, stop_mirror,
    toggle_lock, volume_icon, volume_percent)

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
