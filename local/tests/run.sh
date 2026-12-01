#!/usr/bin/env bash
# Run the local test suites. On the PC the GPU service is on loopback, so no setup
# is needed; from another machine pass the service URL and the two staging paths:
#
#   GPS_TEST_STT_URL=http://<whisper-host>:9130 \
#   GPS_TEST_STAGE_SERVICE=<path the service can read> \
#   GPS_TEST_STAGE_LOCAL=<the same directory as this machine sees it> ./run.sh
set -uo pipefail
cd "$(dirname "$0")" || exit 1
PY=${PY:-python3}
status=0

# The core suites are offline: no display, no pad, no microphone, no speech service.
# They must always run, because `gamepadspeak check` is what CI and the installer read.
# There is no Lua suite any more: revision 2 of docs/ui-spec.md deleted the in-game
# component, so nothing here speaks the WoW API.
printf '\n### core suites (offline)\n'
for t in test_core_*.py; do
  printf -- '--- %s\n' "$t"
  "$PY" "$t" || status=1
done
printf -- '--- test_webui.py\n'
"$PY" test_webui.py || status=1

# The engine suites below drive the real engine with the desktop libraries stubbed,
# so they run anywhere. test_helper_protocol.py in particular runs the real main()
# and reads the JSONL stream, which is the only check on the contract a supervisor
# depends on that can be made without a pad, a microphone and a display.
printf '\n### engine suites (offline)\n'
for t in test_helper_protocol.py; do
  printf -- '--- %s\n' "$t"
  "$PY" "$t" || status=1
done

# The packaging suite builds both packages and runs every maintainer script
# against a fake HOME and a fake game folder. Offline, no root, no dpkg database.
printf '\n### packaging\n'
printf -- '--- test_packaging.py\n'
"$PY" test_packaging.py || status=1

# These two need the live GPU Whisper service and a readable token. Off the PC, or any
# time the service is down, they cannot pass, so probe for it first and skip loudly
# rather than reporting a fault the user cannot fix from here.
STT_URL=${GPS_TEST_STT_URL:-http://127.0.0.1:9130}
if "$PY" - "$STT_URL" <<'PROBE'
import sys, urllib.request
url = sys.argv[1].rstrip("/") + "/health"
try:
    urllib.request.urlopen(url, timeout=3).read(1)
except Exception as exc:
    print(f"speech service not reachable at {url}: {exc}")
    sys.exit(1)
PROBE
then
  for t in test_cli.py test_gpu_stt.py test_helper_patch.py test_combination.py \
           test_delivery.py test_silence_guard.py; do
    printf '\n### %s\n' "$t"
    "$PY" "$t" || status=1
  done
else
  printf '\n### live-service suites SKIPPED (no speech service)\n'
  echo "Set GPS_TEST_STT_URL, GPS_TEST_STAGE_SERVICE, GPS_TEST_STAGE_LOCAL and" \
       "GPS_TEST_TOKEN to run test_gpu_stt.py and test_helper_patch.py."
  # These three gate, type and match without posting anything, so they pass with no
  # service; only test_gpu_stt.py and the live section inside test_helper_patch.py
  # need one, and those skip themselves and say so.
  for t in test_combination.py test_delivery.py test_silence_guard.py; do
    printf '\n### %s\n' "$t"
    "$PY" "$t" || status=1
  done
fi

printf '\n'
[ "$status" -eq 0 ] && echo "all suites passed" || echo "one or more suites failed"
exit "$status"
