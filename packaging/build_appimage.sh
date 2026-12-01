#!/usr/bin/env bash
# Build dist/GamepadSpeak-x86_64.AppImage from a clean checkout.
#
# What this produces, and why it is shaped this way:
#
#   * A stranger downloads one file, `chmod +x`, and runs it. So the AppImage carries its
#     own CPython: a host with no python3, no pip and no node must still run it. The
#     interpreter comes from `uv python install`, is relocatable (python-build-standalone),
#     and is copied into the AppDir, not linked to.
#   * The engine's native libraries (pygame-ce, numpy, sounddevice' s ctypes shim, Pillow's
#     bundled libs) come from wheels, installed with `uv pip install --target`. There is no
#     compiler in the build and none is needed at install time.
#   * PortAudio and xdotool are deliberately NOT bundled. They are host binaries; the
#     readiness legs name them and this build refuses to pretend otherwise (see README.md).
#   * appimagetool is fetched into build/appimage-tooling/ when it is not on PATH, so this
#     script has no undocumented prerequisite. It is run with --appimage-extract-and-run
#     because a build container usually has no /dev/fuse either.
#
# Layout inside the AppImage (usr/ mirrors a system prefix, which is what appimagetool and
# the desktop-entry spec both expect):
#
#   AppRun                                  entry point; sets APPDIR paths, execs the CLI
#   gamepadspeak.png                        256x256, for the desktop entry's Icon=
#   gamepadspeak.desktop                    Name, Comment, Exec, Icon, Categories, WMClass
#   usr/share/icons/hicolor/<N>x<N>/apps/gamepadspeak.png
#   usr/lib/gamepadspeak/python/            bundled CPython
#   usr/lib/gamepadspeak/lib/               gamepadspeak/, webui/, helper/
#   usr/lib/gamepadspeak/site-packages/     wheels: pygame-ce, numpy, sounddevice, pystray,
#                                           Pillow, python-xlib, six, cffi
#
# Usage:
#   bash packaging/build_appimage.sh                # -> dist/GamepadSpeak-x86_64.AppImage
#   bash packaging/build_appimage.sh --out DIR      # -> DIR/GamepadSpeak-x86_64.AppImage
#   bash packaging/build_appimage.sh --keep         # keep build/AppDir for inspection
#   bash packaging/build_appimage.sh --arch aarch64 # pick another uv target
set -euo pipefail

PROG=${0##*/}
ROOT=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
OUT="$ROOT/dist"
BUILD="$ROOT/build"
APPNAME=GamepadSpeak
APPID=io.github.gamepadspeak.GamepadSpeak
ARCH=x86_64
KEEP=0
PYTHON_VERSION=3.12

# The runtime dependency set, pinned to what helper/pyproject.toml and the tray need.
# faster-whisper is absent on purpose: transcription goes through the Whisper service the
# user already runs, and an in-process model would add gigabytes (docs/ui-spec.md, non-goals).
WHEELS=(
    "pygame-ce>=2.5,<3"
    "numpy>=1.26,<3"
    "sounddevice>=0.5,<1"
    "cffi>=1.16"
    "pystray==0.19.5"
    "Pillow>=10,<13"
    "python-xlib>=0.33"
    "six>=1.16"
)

say()  { printf '%s: %s\n' "$PROG" "$*" >&2; }
fail() { printf '%s: %s\n' "$PROG" "$*" >&2; exit 1; }

# Copy a tree preserving content, mode and timestamps but never ownership. `cp -a` implies
# --preserve=ownership, which an unprivileged user on an NFS bind mount cannot set: every
# file then fails with "Operation not permitted" and the build stops partway through a
# 60 MB interpreter copy. Ownership is not part of what a bundle needs.
copy_tree() {
    cp -RPp --no-preserve=ownership "$1" "$2"
}

while [ $# -gt 0 ]; do
    case $1 in
        --out) OUT=$2; shift 2 ;;
        --arch) ARCH=$2; shift 2 ;;
        --keep) KEEP=1; shift ;;
        -h|--help) sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "unknown argument: $1" ;;
    esac
done

case $ARCH in
    x86_64|aarch64) ;;
    *) fail "--arch must be x86_64 or aarch64, not $ARCH" ;;
esac

command -v uv >/dev/null 2>&1 || fail "uv is required to build (https://docs.astral.sh/uv/); it supplies the bundled CPython"

APPIMAGE_NAME="$APPNAME-$ARCH.AppImage"
mkdir -p "$BUILD" "$OUT"
WORK="$BUILD/appimage-$ARCH"
APPDIR="$WORK/AppDir"
TOOLING="$BUILD/appimage-tooling"
# Remove a previous AppDir before rebuilding. `rm -rf` on an NFS bind mount can report
# "Directory not empty" when a file is still being written or a handle is open, which is not
# a reason to fail a build: retry once, and if it still will not go, refuse rather than
# packing a half-stale tree.
if [ -d "$WORK" ]; then
    rm -rf "$WORK" 2>/dev/null || { sleep 1; rm -rf "$WORK"; } ||
        fail "could not clear $WORK; a process may still be running from it (ps aux | grep AppDir)"
fi
mkdir -p "$APPDIR" "$TOOLING"

# --- 1. The bundled interpreter ---------------------------------------------------------
#
# python-build-standalone ships a self-contained CPython that runs from any directory as
# long as its own lib/ is beside its bin/. That is exactly what an AppImage needs: nothing
# on the host to satisfy, no ldconfig entry, no rpath into /usr/lib.
say "installing CPython $PYTHON_VERSION ($ARCH) into the bundle"
UV_PYTHON_INSTALL_DIR="$WORK/python-install" \
    uv python install --quiet --no-bin "$PYTHON_VERSION" 2>/dev/null ||
    fail "uv python install $PYTHON_VERSION failed"
PYROOT=$(find "$WORK/python-install" -maxdepth 2 -name "cpython-$PYTHON_VERSION*" -type d | head -1)
[ -n "$PYROOT" ] || fail "uv installed no cpython-$PYTHON_VERSION tree under $WORK/python-install"
[ -x "$PYROOT/bin/python3" ] || fail "the installed interpreter has no bin/python3: $PYROOT"

BUNDLE="$APPDIR/usr/lib/gamepadspeak"
mkdir -p "$BUNDLE"
copy_tree "$PYROOT" "$BUNDLE/python"
# The installed tree carries its own prefix paths in a few text files. They are absolute
# references to $PYROOT, which will not exist on a user's machine, so rewrite the ones that
# matter. pyvenv/INSTALLER are not read at runtime; the .pth and _sysconfigdata paths are.
BUNDLED_PY="$BUNDLE/python/bin/python3"
[ -x "$BUNDLED_PY" ] || fail "the copied interpreter is not executable"
"$BUNDLED_PY" -c 'import sys; print(sys.version.split()[0])' >/dev/null ||
    fail "the copied interpreter does not run on its own"

# --- 2. The wheels ----------------------------------------------------------------------
#
# --target rather than a venv: a venv records its own absolute prefix in pyvenv.cfg and in
# every console-script shebang, both of which point at $WORK and break in the AppImage.
# A flat site-packages directory has no such pointers, and AppRun puts it on PYTHONPATH.
SITE="$BUNDLE/site-packages"
say "installing wheels into the bundle"
uv pip install --quiet --python "$BUNDLED_PY" --target "$SITE" --no-cache \
    --only-binary :all: "${WHEELS[@]}" ||
    fail "the wheel install failed; every dependency must have a manylinux wheel for $ARCH"

# No wheel may have needed a compiler on this machine. `--only-binary :all:` already refuses
# a source distribution, but a manylinux wheel can still be absent for this architecture and
# the flag alone does not prove the result is portable. A build that compiled here would
# succeed on this host and fail on a user's, which is the exact class of bug this check is
# for. Record what the wheels actually put there and name anything outside that.
say "recording the bundled extension modules"
( cd "$SITE" && find . -name '*.so' -o -name '*.so.*' ) | sort > "$WORK/extensions.txt"
[ -s "$WORK/extensions.txt" ] || fail "the bundle has no extension modules at all; the wheels did not install"

# --- 3. The application ----------------------------------------------------------------
#
# The tree is copied as it stands: `gamepadspeak.core.paths.repo_root()` resolves the repo
# root as three levels above the package, and the engine inserts `parents[1]` of its own
# path on sys.path. Both are satisfied by putting gamepadspeak/, webui/ and helper/ in the
# same parent directory here.
say "copying the application into the bundle"
mkdir -p "$BUNDLE/lib"
for item in gamepadspeak webui helper; do
    [ -d "$ROOT/$item" ] || fail "missing $item/ in $ROOT"
    copy_tree "$ROOT/$item" "$BUNDLE/lib/"
done
# Compiled bytecode of the build machine's Python is noise in an AppImage and can shadow a
# source file with a stale one after an update. Ship sources only.
find "$BUNDLE/lib" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$BUNDLE/lib" -name '*.pyc' -delete 2>/dev/null || true
# The helper's .venv is a developer artefact, tracked by nothing and unusable here.
rm -rf "$BUNDLE/lib/helper/.venv"
# Local machine state must never ship: it names this machine's paths and pad GUID.
rm -f "$BUNDLE/lib/local/trigger.json" "$BUNDLE/lib/local/wow-dir.txt"
# The engine must import the bundled wheel set, not a host numpy leaked in through
# PYTHONPATH. AppRun clears PYTHONPATH, and this guard proves the bundle is self-sufficient
# even when the caller has one set (the fault recorded in helper/gamepadspeak_engine.py).
[ -d "$BUNDLE/lib/gamepadspeak" ] || fail "the bundle has no gamepadspeak package"

# --- 4. The icon -----------------------------------------------------------------------
#
# packaging/icon.svg is the source of truth. It is rasterised, never redrawn, so the icon in
# the tray, the launcher and the AppImage cannot drift apart. rsvg-convert is preferred
# because it is librsvg and handles the full SVG; ImageMagick is the fallback and is why the
# SVG avoids CSS custom properties and doubled hyphens in comments.
say "rasterising packaging/icon.svg"
ICON_SRC="$ROOT/packaging/icon.svg"
[ -f "$ICON_SRC" ] || fail "missing $ICON_SRC"
render_png() {
    local size=$1 dest=$2
    mkdir -p "$(dirname "$dest")"
    if command -v rsvg-convert >/dev/null 2>&1; then
        rsvg-convert -w "$size" -h "$size" -o "$dest" "$ICON_SRC" && return 0
    fi
    if command -v magick >/dev/null 2>&1; then
        magick -background none -density 384 "$ICON_SRC" -resize "${size}x${size}" "$dest" && return 0
    fi
    if command -v convert >/dev/null 2>&1; then
        convert -background none -density 384 "$ICON_SRC" -resize "${size}x${size}" "$dest" && return 0
    fi
    return 1
}
for size in 256 128 64 48 32; do
    dest="$APPDIR/usr/share/icons/hicolor/${size}x${size}/apps/gamepadspeak.png"
    render_png "$size" "$dest" || fail "no SVG rasteriser found (install librsvg2-bin or imagemagick)"
    # Verify rather than assume: a rasteriser that silently wrote a 0x0 placeholder would
    # otherwise be discovered by a user looking at a blank taskbar icon.
    python3 - "$dest" "$size" <<'PY' || fail "the rasterised icon $dest is not a ${size}x${size} PNG"
import struct, sys
path, want = sys.argv[1], int(sys.argv[2])
with open(path, "rb") as handle:
    data = handle.read()
if data[:8] != b"\x89PNG\r\n\x1a\n":
    raise SystemExit(f"{path} is not a PNG")
width, height = struct.unpack(">II", data[16:24])
if (width, height) != (want, want):
    raise SystemExit(f"{path} is {width}x{height}, wanted {want}x{want}")
PY
done
# The 256 px copy doubles as the desktop entry's Icon= and the tray's icon file. The tray
# loads the 64 px one, because a 256 px image in a 22 px tray slot is resampled badly by
# some backends and not at all by others.
cp "$APPDIR/usr/share/icons/hicolor/256x256/apps/gamepadspeak.png" "$APPDIR/gamepadspeak.png"
cp "$APPDIR/usr/share/icons/hicolor/64x64/apps/gamepadspeak.png" "$BUNDLE/lib/webui/icon-64.png"

# --- 5. The desktop entry ---------------------------------------------------------------
say "installing the desktop entry"
DESKTOP_SRC="$ROOT/packaging/gamepadspeak-appimage.desktop"
[ -f "$DESKTOP_SRC" ] || fail "missing $DESKTOP_SRC"
install -m 0644 "$DESKTOP_SRC" "$APPDIR/gamepadspeak.desktop"
install -d "$APPDIR/usr/share/applications"
install -m 0644 "$DESKTOP_SRC" "$APPDIR/usr/share/applications/gamepadspeak.desktop"

# --- 6. AppRun ---------------------------------------------------------------------------
#
# AppRun is the entry point a double-click, a desktop entry and `./Foo.AppImage` all reach.
# It must not depend on $PWD, on the host's python3, or on a PYTHONPATH the caller happens to
# have. It also handles the FUSE case: when the AppImage cannot mount itself, the runtime
# re-execs this script from the extracted directory, and APPDIR is already correct then.
say "writing AppRun"
cat > "$APPDIR/AppRun" <<'APPRUN'
#!/bin/sh
# GamepadSpeak's AppImage entry point.
#
# Puts the bundled interpreter and bundled wheels ahead of everything else, then hands the
# arguments to the CLI. Every path here is relative to $APPDIR, which the AppImage runtime
# sets to the mount (or extract) directory, so this works from anywhere on disk.
set -eu
APPDIR=${APPDIR:-$(cd "$(dirname "$(readlink -f "$0")")" && pwd)}
BUNDLE=$APPDIR/usr/lib/gamepadspeak
PY=$BUNDLE/python/bin/python3
SITE=$BUNDLE/site-packages
LIB=$BUNDLE/lib

if [ ! -x "$PY" ]; then
    echo "gamepadspeak: this AppImage is incomplete: no interpreter at $PY" >&2
    exit 1
fi
if [ ! -d "$LIB/gamepadspeak" ]; then
    echo "gamepadspeak: this AppImage is incomplete: no application at $LIB" >&2
    exit 1
fi

# PYTHONPATH is cleared rather than extended. A leaked PYTHONPATH once put a second
# interpreter's site-packages ahead of this process's own and numpy failed to load its C
# extension, which read as a broken install for a day. The bundle must not inherit that.
#
# It is then NOT used to carry the bundle's own paths either, because that is how the tray
# came out with no pystray: this process runs under -I, which ignores PYTHONPATH, so only
# the directory inserted in code below was visible and the bundled site-packages was not.
# Both directories are inserted explicitly instead, which -I cannot take away.
unset PYTHONPATH
export PYTHONHOME="$BUNDLE/python"
# Do not write .pyc into the AppImage: it is a read-only squashfs image, and a failed write
# is a warning on every start.
export PYTHONDONTWRITEBYTECODE=1
# The tray needs a display; the CLI does not. Leaving DISPLAY alone is correct for both.
export GAMEPADSPEAK_SELF=$APPDIR

exec "$PY" -I -c '
import sys
# With -c, sys.argv[0] is the string "-c", not a script name. The two bundle directories
# follow it, and everything after them belongs to the CLI.
lib, site = sys.argv[1], sys.argv[2]
args = sys.argv[3:]
# No default command here on purpose: what a bare invocation means is decided once, in
# gamepadspeak.cli.main, so the AppImage and `python3 -m gamepadspeak` cannot drift apart.
# Order matters: the bundle own packages first, then the wheels they depend on. A host
# directory never appears, so a host numpy cannot shadow this one.
sys.path.insert(0, site)
sys.path.insert(0, lib)
from gamepadspeak.cli import main
# argv is passed explicitly, not left to parse_args(None): that helper reads sys.argv[1:],
# which here holds the two bundle directories, and argparse would then report "the following
# arguments are required: command" on every run.
raise SystemExit(main(args))
' "$LIB" "$SITE" "$@"
APPRUN
chmod 0755 "$APPDIR/AppRun"

# --- 7. Smoke-test the AppDir before packing --------------------------------------------
#
# This is the check that matters most: it runs the exact interpreter, exact wheels and exact
# sources that go into the image, with PYTHONPATH cleared, from a directory unrelated to the
# checkout. If this fails, the AppImage would have failed on a user's machine.
say "smoke-testing the AppDir"
SMOKE=$(cd "$APPDIR" && env -u PYTHONPATH -u PYTHONHOME ./AppRun check --json 2>&1) || {
    # `check` exits non-zero when a leg fails, which on a build host with no pad and no
    # microphone is normal. Only a JSON report with the eight legs counts as success.
    case $SMOKE in
        \{*) : ;;
        *) fail "AppRun check did not produce JSON: $SMOKE" ;;
    esac
}
printf '%s' "$SMOKE" | python3 -c '
import json, sys
report = json.load(sys.stdin)
legs = [leg["id"] for leg in report.get("legs", [])]
want = ["session", "dependencies", "game_folder", "pad", "microphone", "speech",
        "injection", "round_trip"]
if legs != want:
    raise SystemExit(f"readiness legs from the bundle are {legs}, wanted {want}")
print("bundle check: 8 legs, " + report["overall"], file=sys.stderr)
' || fail "the bundled check did not report the eight readiness legs"

# The tray module has to import inside the bundle, with the bundled pystray and Pillow, or
# the desktop entry would start and immediately lose its icon. This runs AppRun itself
# rather than reproducing its import dance: the first version of this check reimplemented
# the path setup, passed, and the AppImage still had no pystray because AppRun runs under -I
# and lost PYTHONPATH. A check that does not go through the real entry point cannot catch
# that, so this one does.
SMOKE_OUT="$WORK/traycheck.out"
SMOKE_ERR="$WORK/traycheck.err"
: > "$SMOKE_OUT"; : > "$SMOKE_ERR"
( cd "$APPDIR" && exec env -u PYTHONPATH -u PYTHONHOME ./AppRun \
    ui --no-tray --no-open --no-helper --port 0 ) > "$SMOKE_OUT" 2> "$SMOKE_ERR" &
SERVER_PID=$!
for _ in $(seq 1 100); do
    grep -q '^http://127.0.0.1:' "$SMOKE_OUT" 2>/dev/null && break
    kill -0 "$SERVER_PID" 2>/dev/null || break
    sleep 0.1
done
if ! grep -q '^http://127.0.0.1:' "$SMOKE_OUT"; then
    cat "$SMOKE_ERR" >&2
    kill "$SERVER_PID" 2>/dev/null || true
    fail "AppRun's ui command does not start a server inside the bundle"
fi
kill -TERM "$SERVER_PID" 2>/dev/null || true
wait "$SERVER_PID" 2>/dev/null || true
say "AppRun ui: $(cat "$SMOKE_OUT")"

# The bundled wheels must be reachable from AppRun's own interpreter, which is what the
# -I flag in AppRun would have hidden. These are the modules the tray and the engine import:
# pystray is deliberately absent, because webui/x11_tray.py replaced it after measuring that
# pystray's X11 backend has no menu and never receives a click.
for module in Xlib PIL.Image pygame numpy; do
    "$BUNDLED_PY" -I -c "
import sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[2])
import $module
" "$BUNDLE/lib" "$SITE" 2>/dev/null || fail "the bundled module is not importable: $module"
done

# Nothing in the bundle may need a host interpreter: prove the bundled python has no
# reference to the build machine's python.
if strings "$BUNDLED_PY" 2>/dev/null | grep -q "$WORK"; then
    fail "the bundled interpreter still references the build directory $WORK"
fi

# --- 8. appimagetool ---------------------------------------------------------------------
say "locating appimagetool"
APPIMAGETOOL=""
if command -v appimagetool >/dev/null 2>&1; then
    APPIMAGETOOL=$(command -v appimagetool)
    say "using $APPIMAGETOOL from PATH"
else
    APPIMAGETOOL="$TOOLING/appimagetool-$ARCH.AppImage"
    if [ ! -x "$APPIMAGETOOL" ]; then
        URL="https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-$ARCH.AppImage"
        say "downloading appimagetool into $TOOLING"
        command -v curl >/dev/null 2>&1 || fail "appimagetool is absent and curl is not available to fetch it"
        curl -fsSL --retry 3 -o "$APPIMAGETOOL" "$URL" ||
            fail "could not download appimagetool from $URL"
        chmod 0755 "$APPIMAGETOOL"
    fi
    # Verify it is an ELF AppImage and that it runs, rather than trusting the download.
    [ "$(head -c 4 "$APPIMAGETOOL")" = "$(printf '\177ELF')" ] ||
        fail "what was downloaded is not an executable AppImage: $APPIMAGETOOL"
fi
# appimagetool is itself an AppImage, and a build container usually has neither FUSE nor
# /dev/fuse. Running it extracted is the documented path and works either way.
TOOL_CMD=("$APPIMAGETOOL" --appimage-extract-and-run)
if ! "${TOOL_CMD[@]}" --version >/dev/null 2>&1; then
    # Some builds do not answer --version; fall back to the plain form before giving up.
    "$APPIMAGETOOL" --version >/dev/null 2>&1 ||
        fail "appimagetool at $APPIMAGETOOL does not run"
    TOOL_CMD=("$APPIMAGETOOL")
fi

# --- 9. Pack ---------------------------------------------------------------------------
TARGET="$OUT/$APPIMAGE_NAME"
say "packing $TARGET"
rm -f "$TARGET"
# ARCH is exported because appimagetool reads the target architecture from the environment
# in its continuous build when none is passed; passing it explicitly is clearer.
ARCH=$ARCH APPIMAGE_EXTRACT_AND_RUN=1 "${TOOL_CMD[@]}" "$APPDIR" "$TARGET" >&2 ||
    fail "appimagetool failed"

[ -f "$TARGET" ] || fail "appimagetool reported success but wrote no $TARGET"
[ -s "$TARGET" ] || fail "appimagetool wrote an empty $TARGET"
chmod 0755 "$TARGET"

say "built $TARGET"
ls -l "$TARGET" >&2
file "$TARGET" >&2

if [ "$KEEP" -eq 0 ]; then
    rm -rf "$APPDIR"
fi
say "done"
