#!/usr/bin/env python3
"""Exercise gpu_stt.GpuStt against the live GPU Whisper service.

Run from another machine: the clip is written into a directory that is shared with the
machine running the service, and the service-facing path is passed separately, so every
request here goes over the same wire the deployed helper uses.
"""
import os
import subprocess
import sys
import wave
from pathlib import Path

HELPER = str(Path(__file__).resolve().parents[2] / "helper")
sys.path.insert(0, HELPER)
import json as _json  # noqa: E402

import numpy as np  # noqa: E402
import gpu_stt  # noqa: E402

HERE = Path.home() / "Agent_Fast" / "staging" / "stt-stage"
SERVICE_PATH = os.environ.get("GPS_TEST_STAGE_SERVICE", str(HERE))
LOCAL_PATH = os.environ.get("GPS_TEST_STAGE_LOCAL", str(HERE))
# On the PC (where this normally runs) the service is on loopback. Set
# GPS_TEST_STT_URL when running from another machine over the LAN.
LAN_URL = os.environ.get("GPS_TEST_STT_URL", "http://127.0.0.1:9130")
PHRASE = "inc, two mobs on the left, wait for me to drink"

def token_path() -> str:
    """Where this machine keeps the service token: env, then local/trigger.json."""
    env = os.environ.get("GPS_TEST_TOKEN")
    if env:
        return env
    cfg = Path(__file__).resolve().parents[2] / "local" / "trigger.json"
    try:
        return _json.loads(cfg.read_text(encoding="utf-8")).get("token_file") \
            or gpu_stt.DEFAULT_TOKEN_FILE
    except (OSError, ValueError):
        return gpu_stt.DEFAULT_TOKEN_FILE


failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


def say(text, path="/tmp/gpu_stt_probe.wav"):
    subprocess.run(["espeak-ng", "-v", "en-us", "-s", "140", "-w", path, text], check=True)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", path,
                    "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", path + ".16k.wav"],
                   check=True)
    with wave.open(path + ".16k.wav") as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


print("== health ==")
stt = gpu_stt.GpuStt(url=LAN_URL, token_file=token_path(), stage_dir=SERVICE_PATH,
                     write_dir=LOCAL_PATH, log=print)
try:
    h = stt.health()
    check("service answers /health", h.get("auth_required") is True, str(h)[:120])
    check("allow-root covers the stage dir",
          any(SERVICE_PATH.startswith(r) for r in h.get("allow_roots", [])),
          str(h.get("allow_roots")))
except gpu_stt.GpuSttError as e:
    check("service answers /health", False, str(e))

print("\n== warm-up ==")
check("warm() loads the model", stt.warm() is True or stt.health().get("model_loaded") is True)

print("\n== transcription of real speech ==")
audio = say(PHRASE)
print(f"  clip: {audio.size / 16000:.2f}s of float32 at 16 kHz")
for attempt in (1, 2):
    t0 = __import__("time").monotonic()
    try:
        text = stt.transcribe(audio, 16000)
    except gpu_stt.GpuSttError as e:
        check(f"transcribe (attempt {attempt})", False, str(e))
        continue
    dt = __import__("time").monotonic() - t0
    print(f"  round trip {dt:.2f}s -> {text!r}")
    lowered = text.lower()
    hits = sum(word in lowered for word in ("two", "mobs", "left", "drink", "wait"))
    check(f"transcript resembles the spoken phrase (attempt {attempt})", hits >= 3,
          f"{hits}/5 keywords")
    break

print("\n== empty and tiny clips ==")
check("silence-only clip returns empty", stt.transcribe(np.zeros(8000, dtype=np.float32), 16000) == "")
check("too-short clip returns empty", stt.transcribe(np.zeros(100, dtype=np.float32), 16000) == "")

print("\n== auth and reachability failures are surfaced, not swallowed ==")
bad = gpu_stt.GpuStt(url=LAN_URL, stage_dir=SERVICE_PATH, write_dir=LOCAL_PATH,
                     token_file="/dev/null", log=print)
try:
    bad.transcribe(audio, 16000)
    check("empty token raises GpuSttError", False, "no exception")
except gpu_stt.GpuSttError as e:
    check("empty token raises GpuSttError", "empty" in str(e), str(e)[:80])
dead = gpu_stt.GpuStt(url=LAN_URL.replace("9130", "9"), token_file=token_path(),
                      stage_dir=SERVICE_PATH, write_dir=LOCAL_PATH, log=print)
try:
    dead.transcribe(audio, 16000)
    check("dead endpoint raises GpuSttError", False, "no exception")
except gpu_stt.GpuSttError as e:
    check("dead endpoint raises GpuSttError", "cannot reach" in str(e), str(e)[:80])

print("\n== tidy: unicode the keymap cannot type, and a stray trailing mark ==")
check("smart quotes become ASCII", gpu_stt.tidy("it\u2019s \u201cfine\u201d") == "it's \"fine\"",
      repr(gpu_stt.tidy("it\u2019s \u201cfine\u201d")))
check("an em dash becomes a hyphen", gpu_stt.tidy("wait\u2014no") == "wait-no")
check("an ellipsis becomes three dots", gpu_stt.tidy("hang on\u2026") == "hang on...")
check("a stray trailing slash is dropped", gpu_stt.tidy("working now/") == "working now")
check("a slash that belongs is kept", gpu_stt.tidy("type /dance now") == "type /dance now")

print("\n== chat clipping ==")
long = " ".join(["word"] * 100)
clipped = gpu_stt.clip_for_chat(long)
check("clips to <= 240 chars at a word boundary", len(clipped) <= 240 and clipped.endswith("word"),
      f"{len(clipped)} chars")
check("short text is untouched", gpu_stt.clip_for_chat("pull the pack") == "pull the pack")
check("whitespace is tidied", gpu_stt.tidy("  Pull  the  pack ,  please . ") == "Pull the pack, please.")

print("\n== leftover files ==")
import pathlib
left = list(pathlib.Path(LOCAL_PATH).glob("gps-*.wav"))
check("no staged clips left behind", not left, f"{len(left)} found")

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
