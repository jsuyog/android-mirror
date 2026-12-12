# Android Mirror

Control an Android phone from your computer over USB (or Wi‑Fi): mirror the
screen, lock/unlock, read status, set volume, **two‑way clipboard**, and
**transfer files** — with a **cross‑platform command line** (Linux, Windows,
macOS; works headless) and an optional **Linux desktop GUI**.

It's a thin front end over [**scrcpy**](https://github.com/Genymobile/scrcpy)
and **adb** — nothing to install on the phone.

> **The only phone setup you need: enable USB debugging and plug in over USB.**
> That's it, on any Android phone.

---

## Two ways to use it

| | File | Platforms | Headless? |
| --- | --- | --- | --- |
| **Command line** | `amctl.py` | Linux · Windows · macOS | ✅ yes (except `mirror`) |
| **Desktop GUI** | `mirror.py` | Linux (GTK4 / libadwaita) | — needs a desktop |

Both share one engine, `core.py`. The **mirror** itself opens a scrcpy window, so
that one action needs a display on any OS — everything else (status, lock/unlock,
volume, file transfer) runs fine on a headless machine or over SSH.

## Features

- **Mirror & control** – the phone's screen on your computer, driven with mouse and keyboard.
- **Clipboard, both ways** – in the mirror window, **Ctrl+C** copies the phone's selection to the computer and **Ctrl+V** pastes the computer's clipboard into the phone.
- **Send & fetch files** – push a file (**under 5 MB**) to the phone's `Download` folder (and it shows up in the Files/Downloads app right away), or pull one back.
- **Lock / Unlock** – sleep or wake the screen (never bypasses a PIN/pattern — see Security).
- **Status** – connection (USB / Wi‑Fi), battery, screen state, media volume.
- **Media volume** – read or set it.
- **Wi‑Fi (optional)** – once connected over USB it can reconnect over your LAN.

## Requirements

- **Python 3.8+**
- **adb** (Android platform‑tools) on your `PATH` — needed by every command.
- **scrcpy** on your `PATH` — needed only for the `mirror` command / GUI mirror.
- **GUI only (Linux):** PyGObject + GTK 4 + libadwaita.

Install them:

| OS | Command |
| --- | --- |
| **Fedora** | `sudo dnf install python3 android-tools scrcpy` · GUI: `sudo dnf install python3-gobject gtk4 libadwaita` |
| **Debian / Ubuntu** | `sudo apt install python3 adb scrcpy` · GUI: `sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1` |
| **Arch** | `sudo pacman -S python android-tools scrcpy` · GUI: `sudo pacman -S python-gobject gtk4 libadwaita` |
| **macOS** | `brew install scrcpy` (pulls in `adb`); Python 3 from `brew install python` or python.org |
| **Windows** | `winget install Genymobile.scrcpy` (bundles `adb`) or `scoop install scrcpy adb`; Python from python.org |

## Set up the phone (once)

1. **Settings → About phone →** tap **Build number** 7 times to unlock *Developer options*.
2. **Settings → System → Developer options →** turn on **USB debugging**.
3. Plug the phone into the computer and tap **Allow** on the *"Allow USB debugging?"*
   prompt. (Tick *Always allow from this computer* to skip it next time.)

## Usage

### Command line — any OS, headless friendly

```bash
python3 amctl.py status                      # connection, battery, screen, volume
python3 amctl.py unlock                       # wake the screen
python3 amctl.py lock                         # turn the screen off
python3 amctl.py volume                       # show media volume
python3 amctl.py volume 7                      # set media volume (index, usually 0-15)
python3 amctl.py push ./photo.jpg             # send a file (< 5 MB) to Download
python3 amctl.py pull /sdcard/Download/x.pdf . # fetch a file to this folder
python3 amctl.py mirror                        # open the screen mirror (needs a display)
python3 amctl.py gui                           # launch the desktop GUI (Linux)
```

Run `python3 amctl.py -h` for the full list. (Tip: `chmod +x amctl.py` and run it
directly, or add an `amctl` alias.)

### Desktop GUI — Linux

```bash
python3 mirror.py
```

Click **Mirror** for the screen, **Lock / Unlock** to toggle it, **Send file to
phone…** to copy a file across.

#### Optional: add the GUI to your app menu

Copy `android-mirror.desktop` to `~/.local/share/applications/`, editing its
`Exec=` line to the full path of `mirror.py`.

## Platform support

- **Linux** (any distro): CLI and GUI; works with or without a desktop (headless
  gets the CLI, minus the live `mirror` window).
- **Windows / macOS**: the **CLI** works (`adb`/`scrcpy` are cross‑platform; the
  engine uses only the Python standard library). The **GTK GUI** is Linux‑only —
  use `amctl.py`, or run `amctl.py mirror` for the scrcpy window.
- **`mirror` needs a display on every OS** — scrcpy draws a window, so it can't
  show a mirror on a truly headless box (everything else there still works).

A few internals adapt per platform automatically: USB "plugged‑in but adb‑blind"
detection uses Linux `sysfs` and simply no‑ops elsewhere (falling back to `adb`);
the LAN scan for Wi‑Fi uses a standard socket (no external tools); and state is
kept in the OS‑appropriate folder (`~/.local/state`, `%LOCALAPPDATA%`, or
`~/Library/Application Support`).

## Using the clipboard

Inside the **mirror window**:

- **Ctrl+C** — copy the selected text on the phone to the computer clipboard.
- **Ctrl+V** — paste the computer clipboard into the phone.

The mirror runs scrcpy with `--shortcut-mod=lctrl` (so Ctrl is the clipboard key)
and `--legacy-paste` (types the text in as key events, so paste works even on ROMs
that ignore a programmatically‑set clipboard).

> **Note:** with `--legacy-paste`, a newline in pasted text becomes **Enter** —
> fine for single lines, but in a chat app it may send the message. Remove
> `--legacy-paste` in `core.py`'s `launch_mirror()` to use scrcpy's normal paste.

## Sending files

- Files land in `/sdcard/Download/` (internal storage → **Download**).
- The limit is **under 5 MB** (change `MAX_FILE_MB` in `core.py`).
- After each push the app asks Android to re‑scan, so the file appears in the
  Files/Downloads app and Gallery without a reboot.

## Security

- **adb over TCP (Wi‑Fi):** to mirror after you unplug, the phone's adb can be put
  into TCP mode on port **5555**. Classic adb‑over‑TCP is **unauthenticated on the
  local network** — anyone on the same Wi‑Fi could connect while it's in this mode.
  Only use Wi‑Fi on trusted networks; rebooting the phone (or `adb usb`) turns it
  back off.
- **No PIN/pattern bypass:** *unlock* only wakes the screen and dismisses a
  non‑secure keyguard. A real lock stays locked and the app says so.
- **No secrets, no telemetry:** it talks only to local `adb`/`scrcpy`. State is just
  the last‑seen phone Wi‑Fi IP and the scrcpy log, under your user state folder.
- **Safe by construction:** every `adb`/`scrcpy` call uses an argument list (no
  shell string building), so file names and paths can't inject shell commands.

## Project layout

- `core.py` — the engine: all adb/scrcpy logic, pure standard library, cross‑platform.
- `amctl.py` — the command line (imports `core`).
- `mirror.py` — the GTK4 desktop GUI (imports `core`; Linux).

## Credits & License

- [scrcpy](https://github.com/Genymobile/scrcpy) by Genymobile — Apache‑2.0
- [Android Debug Bridge (adb)](https://developer.android.com/tools/adb) — Android SDK Platform Tools

Released under the **MIT License** — see [LICENSE](LICENSE). Not affiliated with
Google, scrcpy, or any phone maker.
