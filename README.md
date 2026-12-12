# Android Mirror

A tiny one‑window Linux desktop app to **mirror and control any Android phone
from your PC**, with two‑way clipboard and quick file transfer built in.

It's a friendly [GTK4 / libadwaita](https://gnome.pages.gitlab.gnome.org/libadwaita/)
front end over the excellent [**scrcpy**](https://github.com/Genymobile/scrcpy)
and **adb** — no app to install on the phone.

> **The only phone setup you need: plug in over USB and turn on USB debugging.**
> Everything else works from there, on any Android phone.

---

## Features

- **Mirror & control** – the phone's screen on your PC, driven with mouse and keyboard (scrcpy).
- **Clipboard, both ways** – inside the mirror window, **Ctrl+C** copies the phone's selection to the PC and **Ctrl+V** pastes the PC's clipboard into the phone.
- **Send files to the phone** – a file picker pushes a file (**under 5 MB**) into the phone's `Download` folder and makes it show up immediately in the Files/Downloads app.
- **Lock / Unlock** – sleep the screen or wake it (never bypasses a PIN/pattern — see Security).
- **Status at a glance** – connection (USB / Wi‑Fi), battery level and charging state, readiness.
- **Media volume** – a slider for the phone's media volume.
- **Wi‑Fi (optional bonus)** – once connected over USB it can reconnect over your LAN, so you can unplug and keep mirroring.

## Requirements

- Linux with a desktop session (developed on Wayland; X11 works too)
- **Python 3**, **PyGObject**, **GTK 4**, **libadwaita**
- **scrcpy** (v2+; v5 recommended) and **adb** on your `PATH`

Install the dependencies for your distro:

| Distro | Command |
| --- | --- |
| **Fedora** | `sudo dnf install python3-gobject gtk4 libadwaita scrcpy android-tools` |
| **Debian / Ubuntu** | `sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 scrcpy adb` |
| **Arch** | `sudo pacman -S python-gobject gtk4 libadwaita scrcpy android-tools` |

## Platform support

**Linux only (with a graphical desktop session).** The app is a GTK4/libadwaita
window and clicking *Mirror* opens a scrcpy window, so it needs a display server
(**Wayland or X11**) — it won't run on a headless server or over plain SSH. Any
desktop environment works (GNOME, KDE, XFCE, …); it isn't tied to GNOME, it just
needs the GTK4 + libadwaita libraries present.

**Windows and macOS are not supported out of the box.** The underlying tools
(`scrcpy`, `adb`) are cross-platform, but this front end relies on three
Linux-specific things:

- the GUI uses **GTK4 + libadwaita** (native on Linux; awkward to install on
  Windows/macOS);
- USB detection reads Linux **sysfs** at `/sys/bus/usb/devices` (that path exists
  only on Linux — on other systems `android_adb_on_usb()` simply returns `False`,
  so the app falls back to `adb devices` and shows a less specific "not visible"
  hint, but does not crash);
- state is stored under the Linux/XDG path `~/.local/state/android-mirror/`.

A port is feasible for anyone who wants it — install GTK4 for Python (e.g. via
MSYS2 on Windows or Homebrew on macOS), put `scrcpy`/`adb` on `PATH`, and the only
code change needed is the sysfs USB check (which already degrades gracefully). PRs
welcome.

## Set up the phone (once)

1. **Settings → About phone →** tap **Build number** 7 times to unlock *Developer options*.
2. **Settings → System → Developer options →** turn on **USB debugging**.
3. Plug the phone into the PC with a USB cable and tap **Allow** on the
   *"Allow USB debugging?"* prompt. (Tick *Always allow from this computer* to skip it next time.)

That's the whole setup.

## Run

```bash
python3 mirror.py
```

Click **Mirror** to open the phone's screen. Click **Lock / Unlock** to toggle the
screen. Use **Send file to phone…** to copy a file across.

### Optional: add it to your app menu

Copy `android-mirror.desktop` to `~/.local/share/applications/`, edit its `Exec=`
line to the full path of `mirror.py`, then it appears in your launcher:

```bash
install -Dm644 android-mirror.desktop ~/.local/share/applications/io.github.jsuyog.AndroidMirror.desktop
# then edit the Exec= line to point at your mirror.py
```

## Using the clipboard

Inside the **mirror window**:

- **Ctrl+C** — copy the selected text on the phone to the PC clipboard.
- **Ctrl+V** — paste the PC clipboard into the phone.

The app runs scrcpy with `--shortcut-mod=lctrl` (so Ctrl is the clipboard key)
and `--legacy-paste` (types the text in as key events, which makes paste work
even on ROMs that ignore a programmatically‑set clipboard).

> **Note:** with `--legacy-paste`, a newline in pasted text becomes **Enter** —
> handy for single lines, but in a chat app it may send the message. If you paste
> multi‑line text a lot, remove `--legacy-paste` from `launch_mirror()` in
> `mirror.py` to use scrcpy's normal clipboard paste instead.

## Sending files

- Files land in `/sdcard/Download/` (internal storage → **Download**).
- The limit is **under 5 MB** (change `MAX_FILE_MB` in `mirror.py` to adjust).
- After each push the app asks Android to re‑scan, so the file appears in the
  Files/Downloads app and Gallery without a reboot.

## Security

- **adb over TCP (Wi‑Fi mirroring):** to allow mirroring after you unplug, the app
  can put the phone's adb into TCP mode on port **5555**. Classic adb‑over‑TCP is
  **unauthenticated on the local network** — anyone on the same Wi‑Fi could connect
  to the phone while it's in this mode. Only enable Wi‑Fi use on networks you trust;
  rebooting the phone (or `adb usb`) turns TCP mode back off.
- **No PIN/pattern bypass:** *Unlock* only wakes the screen and dismisses a
  non‑secure keyguard. If the phone has a PIN/pattern, it stays locked and the app
  says so — it never tries to guess or defeat a lock.
- **No secrets, no telemetry:** the app talks only to `adb`/`scrcpy` on your
  machine. It stores just the last‑seen phone Wi‑Fi IP and the scrcpy log under
  `~/.local/state/android-mirror/`.
- **Commands are safe by construction:** every `adb`/`scrcpy` call uses an argument
  list (no shell string interpolation), so file names and paths can't inject shell
  commands.

## Credits & License

- [scrcpy](https://github.com/Genymobile/scrcpy) by Genymobile — Apache‑2.0
- [Android Debug Bridge (adb)](https://developer.android.com/tools/adb) — part of the Android SDK Platform Tools

This project is released under the **MIT License** — see [LICENSE](LICENSE).
It is not affiliated with Google, scrcpy, or any phone maker.
