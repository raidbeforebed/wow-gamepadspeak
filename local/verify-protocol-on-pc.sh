#!/usr/bin/env bash
# Prove, on a machine that has the engine's dependencies (pygame, PortAudio),
# that the real engine speaks the JSONL protocol the supervisor parses.
#
# It starts the engine with --events, sends a shutdown after three seconds, and prints
# every line the engine wrote on stdout. A healthy run has a "starting" line, a "ready"
# line, at least three "heartbeat" lines, and exit 0. Human log lines go to stderr and
# are printed after, separately.
#
#   cd /path/to/gps && ./local/verify-protocol-on-pc.sh [extra engine flags]
#
# A pad is not needed: the engine says "No controller found yet" and carries on. The
# microphone is not opened either, because --silent is passed.
set -uo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
cd "$here/helper" || exit 1

if [ -x .venv/bin/python ]; then PY=.venv/bin/python
else PY=python3; fi

echo "python:      $($PY -c 'import sys; print(sys.executable, sys.version.split()[0])' 2>&1 | tail -1)"
echo "pygame:      $($PY -c 'import pygame; print(pygame.version.ver)' 2>&1 | tail -1)"
echo "portaudio:   $($PY -c 'import sounddevice; print(sounddevice.query_devices(kind="input")["name"])' 2>&1 | tail -1)"
echo "wow dir:     ${WOW_DIR:-autodetect}"
echo
echo "== stdout: every line must parse as one JSON object =="
errlog=$(mktemp /tmp/gps-protocol-stderr.XXXXXX)
( sleep 3; printf '{"v":1,"cmd":"shutdown"}\n' ) | \
  "$PY" gamepadspeak_engine.py --events --silent \
  --heartbeat-interval 0.5 "$@" 2>"$errlog"
code=$?
echo "== exit code: $code (0 means the shutdown command was honoured) =="
echo "== human log went to stderr, in $errlog =="
tail -5 "$errlog"
