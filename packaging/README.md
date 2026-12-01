# Packaging: .deb, Arch, and the AppImage

Three packages, one tree. None has a build step in the usual sense: the CLI and core are
stdlib Python and the engine is two scripts. The `.deb` and AUR packagers copy files into a
root and stop there. The AppImage is the exception, because it carries its own interpreter;
it is documented in full at the end of this file.

```
packaging/
  build_deb.py        builds gamepadspeak_<version>_all.deb with dpkg-deb only
  gamepadspeak        the installed launcher (/usr/bin/gamepadspeak)
  debian/             metadata debhelper and lintian read
    control           name, dependencies, description
    changelog         the version, and why the package exists
    copyright         the honest licence statement (upstream ships none)
    postinst prerm postrm   do nothing, on purpose
    rules install README.Debian
  arch/
    PKGBUILD          metadata and package() layout for makepkg
    build_arch.sh     the same install without makepkg, writing .pkg.tar.zst
```

## Building

```
./packaging/build_deb.py --out dist          # dist/gamepadspeak_0.1.0-1_all.deb
./packaging/arch/build_arch.sh --out dist    # dist/gamepadspeak-0.1.0-1-any.pkg.tar.zst
```

`build_deb.py` needs `dpkg-deb`. `build_arch.sh` needs `bash`, `tar` and `zstd`.
Neither needs root, a package database, `debhelper`, `makepkg` or `fakeroot`.

`packaging/debian/` is the real metadata: a `dpkg-buildpackage` run uses the same
`control`, `changelog` and maintainer scripts, and `debian/rules` defers to
`dpkg-buildpackage` when debhelper is installed. `build_deb.py` exists because
debhelper is a build dependency the average laptop does not have, and this
package needs none of what debhelper does.

## The installed layout

| Path | What |
| --- | --- |
| `/usr/bin/gamepadspeak` | launcher, puts `/usr/share/gamepadspeak` on `sys.path` |
| `/usr/bin/gamepadspeak-cli` | the checkout's own launcher, still works after install |
| `/usr/lib/gamepadspeak/helper/` | `gamepadspeak_engine.py`, `desktop_x11.py`, `gpu_stt.py` |
| `/usr/share/gamepadspeak/gamepadspeak/` | the CLI and the core package, unmodified |
| `/usr/share/gamepadspeak/webui/` | the served UI: page, server, state |
| `/usr/share/applications/gamepadspeak.desktop` | menu entry that runs `gamepadspeak ui` |
| `/usr/share/doc/gamepadspeak/` | `ui-spec.md`, `check-json.md`, `copyright` |

`desktop_x11.py` is the only module in the package that knows what desktop it is
running on. A port to anything that is not X11 replaces that one file and nothing
else; see its docstring for the two calls it has to reimplement and why.

The Python tree goes to `/usr/share/gamepadspeak` instead of the system
site-packages because there is no build step and an unmodified copy of the
checkout is the point. `packaging/gamepadspeak` reads `GPS_LIBDIR` to find it,
and fails loudly if it is missing rather than falling back to something else
that happens to be importable.

The UI ships in both packages because a package that installs `check` and no way
to open the served page is not installable by the person this tool is for:

```
gamepadspeak ui        # serve the page on loopback, print the URL, open the browser
```

The desktop entry runs exactly that command with `Terminal=false`, so the tool
starts from a menu with no terminal involved. `test_packaging.py` unpacks the
`.deb`, runs the installed launcher's `ui` subcommand with no display and no
checkout on `sys.path`, and asserts the tokenized URL, the API answer and the
401 without a token.

## postinst never touches a game folder.

Nothing this package installs lands outside `/usr`, and that is what
`local/tests/test_packaging.py` enforces:

- No maintainer script writes into a game folder. `postinst`, `prerm` and
  `postrm` each validate their argument and exit 0. They install nothing and
  fetch nothing, because dependencies belong in `Depends` where apt resolves
  them before the script runs.
- There is no Arch `.install` hook. `post_install` would run as root and cannot
  know which game folder belongs to which user.
- There is nothing to copy into a game folder in the first place. Revision 2 of
  `docs/ui-spec.md` deleted the in-game component: the engine opens the chat
  box, types, sends and closes it with the client's own keys.

The test runs every maintainer script for real, under `sh`, with a fake `HOME`
that contains a populated game folder (`Interface/AddOns` with a leftover
directory and a `SavedVariables` file), a `WTF/Config.wtf`, a
`~/.config/gamepadspeak/config.json` naming that folder, and `WOW_DIR` set to
it. It then compares every byte under `HOME`, and the game folder separately.
Because that comparison would also pass if the script died before doing
anything, the suite also runs a deliberately destructive script as a positive
control and fails if that one is *not* caught.

The test itself was checked the other way round as well: with a line added to
`postinst` that writes a file into the game folder, the suite goes red, and
goes green again when the line is removed.

## Dependencies

The engine needs them to start, so they are hard dependencies in both packages:

- `.deb`: `python3 (>= 3.10)`, `python3-numpy`, `python3-pygame`,
  `python3-sounddevice`, `python3-pynput`, `libportaudio2`, `xdotool`
- Arch: `python`, `python-numpy`, `python-pygame`, `python-sounddevice`,
  `python-pynput`, `portaudio`, `xdotool`

`python3-faster-whisper` / `python-faster-whisper` is only a `Recommends` /
`optdepends`: transcription goes through a Whisper service the user already
runs, and an in-process model is optional.

The UI side (`gamepadspeak/` and `gamepadspeak/core/`) imports only the
standard library, and the test asserts that by walking each module's AST and
comparing against `sys.stdlib_module_names`. No package dependency can change
that, because the UI has no package dependency of its own.

## Before publishing

Two fields say TODO and must be replaced: the `Maintainer` in
`packaging/debian/control` and `debian/changelog`, and the `packager` in
`build_arch.sh`. The licence is `custom` with a note in `debian/copyright`,
because upstream ships no licence file and inventing an identifier would be a
false statement.

## Testing

```
python3 local/tests/test_packaging.py     # 132 assertions, offline
local/tests/run.sh                        # everything, including this suite
```

The suite skips the `.deb` build when `dpkg-deb` is missing and the Arch build
when `bash`, `tar` or `zstd` is missing, and says so rather than reporting a
pass it did not earn.

# The AppImage

`dist/GamepadSpeak-x86_64.AppImage` is one file a stranger can download, `chmod +x` and run.
It carries its own Python 3.12 interpreter, the app, the web UI, the icon and the wheels the
engine and the tray need. Nothing has to be installed first except the two host binaries
below, which cannot be bundled and are not pretended to be.

```
bash packaging/build_appimage.sh                 # -> dist/GamepadSpeak-x86_64.AppImage
bash packaging/build_appimage.sh --out DIR       # elsewhere
bash packaging/build_appimage.sh --keep          # keep build/AppDir to inspect
bash packaging/build_appimage.sh --arch aarch64  # if the wheels exist for that arch
```

The only build prerequisite is `uv`, which supplies the relocatable CPython
(python-build-standalone) that goes into the image. `appimagetool` is downloaded into
`build/appimage-tooling/` when it is not on `PATH`, so it does not have to be installed
either. `rsvg-convert` rasterises `packaging/icon.svg` when present and ImageMagick is the
fallback.

**Nothing in the build needs node, npm or a compiler.** Every wheel is installed with
`uv pip install --only-binary :all: --target`, so a package that would have to be compiled
fails the build here instead of failing on a user's machine.

The build smoke-tests the AppDir before packing: it runs `AppRun check --json` and requires
the eight readiness legs, runs `AppRun ui` and requires a served URL, and imports every
bundled module under `-I` so a host `PYTHONPATH` cannot make the check pass. A bundle that
fails any of those never becomes an AppImage.

## Trap 1: AppImages need FUSE, and the package name changed

An AppImage is a squashfs image with a runtime that mounts it through FUSE. Without
libfuse2 it does not start, and the first thing a person sees is a FUSE error.

The package name is not stable across Ubuntu releases:

- Ubuntu 22.04 and earlier: **`libfuse2`**
- Ubuntu 24.04 and later: **`libfuse2t64`** (the 64-bit time_t transition renamed it)
- Debian 12 is `libfuse2`; Debian 13 is `libfuse2t64`

So a first-run message that hardcodes `libfuse2` is wrong on exactly the releases most people
will be on. Name the package for the detected release, and always offer the no-admin path as
well:

```
# no root needed, works with no FUSE at all:
./GamepadSpeak-x86_64.AppImage --appimage-extract-and-run
```

That path extracts to a temporary directory and runs from there. It is slower on each start
because the image is unpacked, and it is what this repository's own tests use: the build
container has no `/dev/fuse` either. It must be offered beside the install line, never
instead of it. A correct first-run message looks like:

```
This AppImage needs FUSE to start.
  Ubuntu 24.04+ / Debian 13:  sudo apt install libfuse2t64
  Ubuntu 22.04 / Debian 12:   sudo apt install libfuse2
  No admin rights, or no FUSE: ./GamepadSpeak-x86_64.AppImage --appimage-extract-and-run
```

What that person actually sees today, verbatim from a FUSE-less machine, is the generic
runtime text with no remedy in it:

```
fuse: device not found, try 'modprobe fuse' first
Cannot mount AppImage, please check your FUSE setup.
```

Recognise that in a bug report. It means the app never started, so nothing in the app's own
logs or readiness legs will exist for that run, and the answer is one of the two lines above.

The image itself cannot detect the release it is about to run on, because it has not started
yet: this message belongs to whatever downloads or launches the AppImage, and the
`--appimage-extract-and-run` fallback is the part that needs no detection at all.

## Trap 2: xdotool and PortAudio are host binaries and stay host dependencies

These two are **not** bundled, on purpose. They stay declared host dependencies, and the
readiness legs already name them with the exact install line, so an unconfigured machine is
told what to install the moment `gamepadspeak check` runs:

```
apt install xdotool libportaudio2
```

Why each stays on the host:

- **`xdotool`** is the typing mechanism. The engine drives the game's chat box with synthetic
  X11 keystrokes through XTest, and `xdotool` is the executable that does it. A copy inside
  the image would be talking to the same X server with none of the benefit, and the injection
  leg could no longer report the host's real state.
- **PortAudio** (`libportaudio2`) is the audio backend. `sounddevice` binds to it with
  `ctypes` at import, and it loads the host's ALSA or PipeWire plugin set. Bundling a copy
  would load the wrong plugin set for the machine, which is the "bundled native library
  fights the host" failure this project's notes name. Its absence is visible rather than
  silent: `sounddevice` raises `OSError: PortAudio library not found` at import, and the
  `dependencies` leg reports `portaudio: null` with the install line.

A missing library is reported as one fatal protocol error naming what is missing, not a
restart loop. The build still succeeds on a machine without PortAudio, because that is a
property of the build host, not of the image; the check inside the image reports it on the
machine that matters.

## What the image contains

```
AppRun                                    entry point; sets the bundled interpreter and paths
gamepadspeak.png                          256x256, for the desktop entry's Icon=
gamepadspeak.desktop                      the menu entry
usr/share/applications/gamepadspeak.desktop
usr/share/icons/hicolor/<N>x<N>/apps/gamepadspeak.png    256, 128, 64, 48, 32
usr/lib/gamepadspeak/python/             bundled CPython 3.12
usr/lib/gamepadspeak/lib/                gamepadspeak/, webui/, helper/
usr/lib/gamepadspeak/site-packages/      pygame-ce, numpy, sounddevice, cffi, pystray,
                                         Pillow, python-xlib, six
```

`packaging/icon.svg` is the single source of truth for the icon: the hicolor sizes, the
desktop entry's `Icon=`, the AppImage root icon and the tray icon are all rasterised from
it. Nothing redraws the mark.

The desktop entry runs `AppRun --tray`, so a menu launch gives a tray icon and the page with
no terminal involved. It sets `Name`, `Comment`, `Exec`, `Icon`, `Categories=Game;Utility;`
and `StartupWMClass`.

## The tray, and why the icon is not pystray's

`pystray` and Pillow are bundled as the card requires, but the icon is drawn by
`webui/x11_tray.py` and the menu by tkinter. That was measured, not preferred:

- pystray 0.19.5's X11 backend has `HAS_MENU = False` ("Menus are not supported on X") and
  creates its icon window with `event_mask = ExposureMask | StructureNotifyMask`, never
  `ButtonPressMask`, so its click handler is unreachable. A real XTest click on a docked icon
  produced no callback.
- Its GTK and AppIndicator backends need `gi` (PyGObject) plus an AppIndicator typelib. Those
  are compiled against one interpreter's ABI, and the bundled CPython 3.12 cannot import the
  host's `gi`, which belongs to Python 3.13.

`webui/x11_tray.py` owns the icon window with python-xlib, which is pure Python and already
in the bundle, and receives clicks.

**There is no popup menu, on purpose.** It was a tkinter toplevel until it was measured: the
Tk inside python-build-standalone has no Xft, so asking it for "Noto Sans", "DejaVu Sans" or
"Sans" all returned `fixed`, and only 65 core X bitmap families were visible. The menu
therefore rendered in a 1998 bitmap font on every machine, which is the one surface a modern
app cannot afford. Tk is no longer bundled.

A left click, and a right click, open the UI. Everything the menu offered is in the page,
including **Quit GamepadSpeak** in the rail, which stops the server, the engine and the icon
and exits 0 with no children left behind. Closing the browser tab leaves the engine running.

**The tray is never the only way in.** With no systray host (GNOME without an extension, a
bare window manager, no `DISPLAY` at all), the app logs exactly one line:

```
gamepadspeak: tray unavailable (...); the app is running, open http://127.0.0.1:PORT/?t=...
```

and keeps serving. That URL is the app. `gamepadspeak ui --no-tray` is the explicit form, and
`gamepadspeak check --json` needs neither a display nor a tray.

## Host requirements, in full

| Need | Why | Install |
| --- | --- | --- |
| `libfuse2` or `libfuse2t64` | to mount the AppImage itself | see Trap 1 |
| `xdotool` | synthetic typing into the game | `apt install xdotool` |
| `libportaudio2` | microphone capture | `apt install libportaudio2` |

Nothing else. No Python, no pip, no node, no compiler.
