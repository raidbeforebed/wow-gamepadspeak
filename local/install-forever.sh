#!/usr/bin/env bash
# Install GamepadSpeak for WoW Forever on this machine.
#
#   ./install-forever.sh                 install, then print a --check report
#   ./install-forever.sh --with-local-whisper
#                                        also install faster-whisper as the offline
#                                        fallback (about 300 MB of wheels)
#   ./install-forever.sh --check-only    change nothing, just report
#
# It never uses sudo and never touches anything outside this checkout and the staging
# directory: the game folder is read to find the client, never written. Re-running it is
# safe.
set -uo pipefail
cd "$(dirname "$0")" || exit 1
HERE=$(pwd)
ROOT=$(dirname "$HERE")                 # the gps checkout
VENV="$ROOT/helper/.venv"

WITH_LOCAL=0
CHECK_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --with-local-whisper) WITH_LOCAL=1 ;;
    --check-only)         CHECK_ONLY=1 ;;
    -h|--help)            sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

ok()   { printf '  \033[32mok\033[0m    %s\n' "$*"; }
warn() { printf '  \033[33mwarn\033[0m  %s\n' "$*"; }
bad()  { printf '  \033[31mfail\033[0m  %s\n' "$*"; }
step() { printf '\n== %s ==\n' "$*"; }

PROBLEMS=0
NEED_SUDO=()

# --------------------------------------------------------------------------
step "Session"
SESSION_TYPE=${XDG_SESSION_TYPE:-unknown}
if [ "$SESSION_TYPE" = "x11" ]; then
  ok "X11 (keystroke injection and the frontmost-window check both work)"
else
  warn "XDG_SESSION_TYPE=$SESSION_TYPE. Injection needs X11 or XWayland;"
  warn "on pure Wayland the helper can record and transcribe but cannot type."
fi
if command -v xdotool >/dev/null 2>&1; then
  ok "xdotool present ($(command -v xdotool))"
else
  bad "xdotool missing; it is what stops the helper typing into the wrong window"
  NEED_SUDO+=(xdotool)
  PROBLEMS=$((PROBLEMS + 1))
fi

# --------------------------------------------------------------------------
step "WoW Forever"
candidates=()
[ -n "${WOW_DIR:-}" ] && candidates+=("$WOW_DIR")
for base in "$HOME/Games/world-of-warcraft/drive_c/Program Files (x86)/World of Warcraft" \
            "$HOME/.wine/drive_c/Program Files (x86)/World of Warcraft" \
            "$HOME/.steam/steam/steamapps/common/World of Warcraft" \
            "$HOME/Games/World of Warcraft" \
            "$HOME/World of Warcraft"; do
  for flavor in _forever_ _classic_beta_ _retail_ _beta_; do
    candidates+=("$base/$flavor")
  done
done

FOUND=""
for c in "${candidates[@]}"; do
  if [ -d "$c/Interface/AddOns" ] || [ -d "$c/WTF" ]; then FOUND="$c"; break; fi
done

if [ -z "$FOUND" ]; then
  echo "  no install under the usual Lutris/Steam/Wine paths; searching the home directory"
  FOUND=$(find "$HOME" -maxdepth 7 -type d \( -name _forever_ -o -name _classic_beta_ \) \
            -exec test -d '{}/Interface' \; -print 2>/dev/null | head -1)
fi

if [ -z "$FOUND" ]; then
  bad "could not find the WoW Forever folder"
  echo "        Re-run with the path, for example:"
  echo "        WOW_DIR=\"\$HOME/Games/world-of-warcraft/drive_c/Program Files (x86)/World of Warcraft/_forever_\" $0"
  exit 1
fi

if [ -f "$FOUND/Interface/AddOns/CastErrorFilter/CastErrorFilter.toc" ]; then
  ok "found $FOUND (this is the install that already runs CastErrorFilter)"
else
  ok "found $FOUND"
fi
if [ -d "$FOUND/WTF" ]; then
  ok "WTF present"
else
  warn "no WTF directory yet: it appears after the first launch of the client"
fi

# --------------------------------------------------------------------------
step "Python"
PY=""
for c in python3.13 python3.12 python3.11 python3.10; do
  command -v "$c" >/dev/null 2>&1 && { PY="$c"; break; }
done
if [ -z "$PY" ]; then
  bad "no Python 3.10-3.13 found; the engine needs one of those"
  exit 1
fi
ok "$PY ($($PY -V 2>&1))"

# --------------------------------------------------------------------------
step "Whisper service"
# Both locations are machine facts, so they come from local/trigger.json when it exists
# rather than from the source.
cfg() { python3 -c 'import json,pathlib,sys
p = pathlib.Path(sys.argv[1])
d = json.loads(p.read_text()) if p.is_file() else {}
print(d.get(sys.argv[2], ""))' "$HERE/trigger.json" "$1"; }
TOKEN=$(cfg token_file); TOKEN=${TOKEN:-$HOME/.config/gamepadspeak/whisper-token.txt}
STAGE=$(cfg stage_dir); STAGE=${STAGE:-$HOME/.cache/gamepadspeak/stt-stage}
if curl -sf --max-time 5 http://127.0.0.1:9130/health >/dev/null 2>&1; then
  ok "127.0.0.1:9130 answering ($(curl -s --max-time 5 http://127.0.0.1:9130/health \
        | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("model"), "on", d.get("device"))' 2>/dev/null))"
else
  bad "127.0.0.1:9130 is not answering: transcription will fail"
  echo "        python3 ~/.hermes/scripts/local_models.py restart whisper   (from the Hermes host)"
  PROBLEMS=$((PROBLEMS + 1))
fi
if [ -s "$TOKEN" ]; then ok "token readable"; else bad "token missing or empty: $TOKEN"; PROBLEMS=$((PROBLEMS + 1)); fi
mkdir -p "$STAGE" && ok "staging directory $STAGE"

if [ "$CHECK_ONLY" = 1 ]; then
  echo
  echo "check-only: nothing was changed."
  exit 0
fi

# --------------------------------------------------------------------------
step "Game folder"
# There is no addon step any more, and this script must not write into the game folder
# at all. Revision 2 of docs/ui-spec.md deleted the in-game component: the engine opens
# the chat box, types, sends and closes it with the client's own keys. A GamepadSpeak
# folder left behind by an older install stays where it is, because it is the user's
# file and the engine never reads it.
ok "nothing to install into $FOUND; the engine types into the chat box itself"

# --------------------------------------------------------------------------
step "Helper environment"
cat > "$HERE/requirements-forever.txt" <<'REQ'
# GamepadSpeak engine, minus faster-whisper: transcription runs on the PC's GPU
# Whisper service, so the in-process model is not needed. Re-run the installer with
# --with-local-whisper to add it back as an offline fallback.
pygame-ce>=2.5
sounddevice>=0.5
numpy>=1.26
REQ
[ "$WITH_LOCAL" = 1 ] && echo "faster-whisper>=1.1" >> "$HERE/requirements-forever.txt"

# Never let uv build this venv. On this machine `uv venv` picks CPython 3.14.7 out of
# uv's own managed store, and uv also rewrites the interpreter of an existing venv: 3.14
# is outside the engine's supported range (3.10-3.13), and a stale 3.12 symlink left in
# the venv is what makes the launcher die with "No such file or directory".
unset UV_PYTHON VIRTUAL_ENV
# A functional probe, not a file test: a venv whose bin/python is a dangling symlink
# passes "test -x" false but still exists on disk, and "python -m venv" over an existing
# directory then leaves the broken link in place. Anything that cannot run is wiped.
venv_works() { [ -x "$VENV/bin/python" ] && "$VENV/bin/python" -c "pass" >/dev/null 2>&1; }
if [ -d "$VENV" ] && ! venv_works; then
  warn "the existing venv is not usable; rebuilding it from scratch"
  rm -rf "$VENV"
fi
if ! venv_works; then
  "$PY" -m venv "$VENV" || { bad "venv creation failed"; exit 1; }
fi
VENV_VERSION=$("$VENV/bin/python" -V 2>&1)
VENV_MM=$(echo "$VENV_VERSION" | awk '{print $2}' | cut -d. -f1,2)
if [ "$VENV_MM" != "${PY#python}" ]; then
  bad "the venv is running $VENV_VERSION but $PY was expected; rebuild it with:"
  echo "        rm -rf $VENV && $PY -m venv $VENV"
  exit 1
fi
ok "venv interpreter $VENV_VERSION"
"$VENV/bin/pip" install --quiet --upgrade pip
if "$VENV/bin/pip" install --quiet -r "$HERE/requirements-forever.txt"; then
  ok "dependencies installed in helper/.venv"
else
  bad "dependency install failed (see the pip output above)"; exit 1
fi

# sounddevice loads the system PortAudio library, which its Linux wheels do not
# bundle, so a clean venv is not enough on a stock system.
if "$VENV/bin/python" -c "import sounddevice" >/dev/null 2>&1; then
  ok "sounddevice loads PortAudio"
else
  bad "sounddevice cannot load PortAudio (libportaudio2 is not installed)"
  NEED_SUDO+=(libportaudio2)
  PROBLEMS=$((PROBLEMS + 1))
fi
if [ "$WITH_LOCAL" = 1 ]; then
  if "$VENV/bin/python" -c "import faster_whisper" >/dev/null 2>&1; then
    ok "faster-whisper present (offline fallback)"
  else
    bad "faster-whisper did not install"; PROBLEMS=$((PROBLEMS + 1))
  fi
fi

# --------------------------------------------------------------------------
step "Launcher"
# run-forever.sh ships with the checkout rather than being generated here. A generated
# launcher goes stale the moment its template changes, and a stale launcher silently
# ignores fixes to how the helper is started, which is exactly the failure this whole
# project kept hitting. Only machine state belongs here.
printf '%s\n' "$FOUND" > "$HERE/wow-dir.txt"
ok "recorded the WoW folder in local/wow-dir.txt"
if [ -f "$HERE/run-forever.sh" ]; then
  chmod +x "$HERE/run-forever.sh"
  ok "run-forever.sh present and executable (it ships with the checkout)"
else
  bad "local/run-forever.sh is missing from the checkout"
  PROBLEMS=$((PROBLEMS + 1))
fi

mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/gamepadspeak.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=GamepadSpeak (WoW Forever)
Comment=Controller-triggered speech to WoW chat via the local GPU Whisper
Exec=$HERE/run-forever.sh
Path=$HERE
Terminal=true
Icon=audio-input-microphone
Categories=Game;Utility;
DESK
ok "menu entry gamepadspeak.desktop"

# --------------------------------------------------------------------------
if [ "${#NEED_SUDO[@]}" -gt 0 ]; then
  echo
  echo "Install the missing system packages, then run this script again:"
  echo
  echo "    sudo apt install -y ${NEED_SUDO[*]}"
  echo
  echo "The self-check is skipped until they are present."
  exit 1
fi

step "Self-check"
"$HERE/run-forever.sh" --check

cat <<DONE

$( [ "$PROBLEMS" -eq 0 ] && echo "Ready." || echo "$PROBLEMS problem(s) listed above still need fixing." )

In game: bind the controller button you want as the trigger to a key the engine can
send, or leave the trigger on a face button and let the engine open the chat box itself.

On the desktop:
  $HERE/run-forever.sh           leave it running while you play
  $HERE/run-forever.sh --check   diagnose at any time

To remove it:
  rm -rf "$VENV" "$HOME/.local/share/applications/gamepadspeak.desktop"
DONE
