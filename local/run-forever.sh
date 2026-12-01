#!/usr/bin/env bash
# Start the GamepadSpeak engine.
#
# This file is committed, not generated: every behaviour fix reaches the PC with the
# checkout instead of waiting for the installer to be re-run. Only machine state lives
# outside it (the venv, and local/wow-dir.txt).
#
#   ./run-forever.sh            normal run
#   ./run-forever.sh --check    diagnose and exit
#   ./run-forever.sh --probe    show what the pad actually sends
#
# Anything given here is appended after the defaults below, so a later flag wins.
set -uo pipefail
cd "$(dirname "$0")" || exit 1
LOCAL=$(pwd)
ROOT=$(dirname "$LOCAL")
VENV="$ROOT/helper/.venv"

die() { printf '%s\n' "$*" >&2; exit 2; }

[ -n "${DISPLAY:-}" ] || die "DISPLAY is empty: start this from a terminal inside your desktop session."

# Where WoW lives: $WOW_DIR, then the path the installer recorded, then a bounded search.
WOW="${WOW_DIR:-}"
if [ -z "$WOW" ] && [ -s "$LOCAL/wow-dir.txt" ]; then
  WOW=$(head -1 "$LOCAL/wow-dir.txt")
fi
if [ -z "$WOW" ] || [ ! -d "$WOW" ]; then
  WOW=""
  for base in "$HOME/Games/battlenet/drive_c/Program Files (x86)/World of Warcraft" \
              "$HOME/Games/world-of-warcraft/drive_c/Program Files (x86)/World of Warcraft" \
              "$HOME/.wine/drive_c/Program Files (x86)/World of Warcraft" \
              "$HOME/.steam/steam/steamapps/common/World of Warcraft" \
              "$HOME/Games/World of Warcraft" \
              "$HOME/World of Warcraft"; do
    for flavor in _forever_ _classic_beta_ _retail_; do
      if [ -d "$base/$flavor/Interface" ]; then WOW="$base/$flavor"; break 2; fi
    done
  done
fi
if [ -z "$WOW" ]; then
  WOW=$(find "$HOME" -maxdepth 7 -type d \( -name _forever_ -o -name _classic_beta_ \) \
          -exec test -d '{}/Interface' \; -print 2>/dev/null | head -1)
fi
[ -n "$WOW" ] || die "Could not find the WoW Forever folder.
  Set it for this run:        WOW_DIR=\"\$HOME/Games/.../_forever_\" $0
  Or record it permanently:   local/install-forever.sh"

# There is no addon to keep in step. Revision 2 of docs/ui-spec.md deleted the in-game
# component, so the engine types into the chat box with the client's own keys and this
# script has nothing to copy. A stale GamepadSpeak folder left in Interface/AddOns by an
# older install is harmless and stays where it is: it is the user's file, and the engine
# never looks at it.

[ -x "$VENV/bin/python" ] || die "No helper environment at $VENV yet.
  Run local/install-forever.sh once to build it."

# The engine closes the chat box by sending Escape. The typed "/click" that upstream
# used was accepted and then truncated by this client, so the box stayed focused and
# every later keystroke of the session went into chat. Escape is the keyboard twin of
# the controller's B press, which is what closes the box by hand.
exec "$VENV/bin/python" "$ROOT/helper/gamepadspeak_engine.py" \
  --wow-dir "$WOW" --language en "$@"
