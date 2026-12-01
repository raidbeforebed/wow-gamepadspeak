"""Local GPU Whisper client for the GamepadSpeak helper.

Why this exists
---------------
The main PC already runs a warm Whisper service on the GTX 1070 Ti
(``whisper_server.py``, ``large-v3-turbo``, ``int8_float32``) and it is kept up by
the SENTINEL service manager. The upstream helper instead loads its own
``faster-whisper`` model in-process, which means a second copy of a model, a
cold start on the CPU, and continuous CPU load while the game is trying to
render. Posting the recorded clip to the service that is already running is
strictly better here: better model, no duplicate weights, no CPU contention.

The service is path-based, not multipart: it takes a JSON body naming a file
**that exists on the machine running the service** and only accepts paths under the
directories it was started with ``--allow-root``. So the clip is written into one of
those directories and the service-facing path is sent, which is the same trick other
STT backends use.

``stage_dir`` is the path the *service* must see; ``write_dir`` is where this
process actually writes. They are the same directory when the helper runs on the
PC. They differ only when the caller is on another machine and the share is
mounted at a different point, which is what the test harness does.

No third-party dependencies beyond numpy: the WAV is written with the standard
library ``wave`` module.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

import numpy as np

# Deliberately generic: the real locations belong to one machine and are supplied
# there through local/trigger.json or the environment, never baked into the source.
DEFAULT_URL = os.environ.get("GAMEPADSPEAK_STT_URL", "http://127.0.0.1:9130")
DEFAULT_TOKEN_FILE = os.environ.get(
    "GAMEPADSPEAK_STT_TOKEN", str(Path.home() / ".config" / "gamepadspeak" / "whisper-token.txt"))
DEFAULT_STAGE_DIR = os.environ.get(
    "GAMEPADSPEAK_STT_STAGE", str(Path.home() / ".cache" / "gamepadspeak" / "stt-stage"))

# A WoW chat message is capped at 255 characters by the client; anything longer
# is silently discarded on send, which would look like the helper had failed.
CHAT_LIMIT = 240

_WS = re.compile(r"\s+")
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([,.!?;:])")


class GpuSttError(RuntimeError):
    """The GPU service could not be used. Callers fall back to the local model."""


# Characters a chat box neither needs nor renders well, and which a keymap may not
# contain at all: xdotool type cannot synthesise a character missing from the keymap.
_UNICODE_FIXES = {
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-", "\u2026": "...", "\u00a0": " ",
}


def tidy(text: str) -> str:
    """Collapse whitespace and the leading space Whisper puts on every segment."""
    text = text or ""
    for bad, good in _UNICODE_FIXES.items():
        text = text.replace(bad, good)
    text = _WS.sub(" ", text).strip()
    text = _SPACE_BEFORE_PUNCT.sub(r"\1", text)
    # A trailing slash with no other slash in the sentence is recording noise, usually
    # the click of releasing the trigger, not something anyone dictated.
    if text.endswith("/") and text.count("/") == 1:
        text = text[:-1].rstrip()
    return text


def clip_for_chat(text: str, limit: int = CHAT_LIMIT) -> str:
    """Trim to a chat-safe length at a word boundary, and say when it was trimmed."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:")


def _write_wav(path: Path, audio: np.ndarray, sample_rate: int) -> float:
    """Write float32 mono audio as 16-bit PCM. Returns the duration in seconds."""
    flat = np.asarray(audio, dtype=np.float32).reshape(-1)
    pcm = (np.clip(flat, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sample_rate))
        w.writeframes(pcm.tobytes())
    return flat.size / float(sample_rate)


class GpuStt:
    """Thin client for the whisper_server /transcribe endpoint."""

    def __init__(self, url: str = DEFAULT_URL, token_file: str = DEFAULT_TOKEN_FILE,
                 stage_dir: str = DEFAULT_STAGE_DIR, write_dir: str | None = None,
                 language: str | None = "en", vad: bool = True,
                 beam_size: int = 1, timeout: float = 120.0, log=print):
        self.url = url.rstrip("/")
        self.token_file = token_file
        self.stage_dir = stage_dir.rstrip("/")
        self.write_dir = (write_dir or stage_dir).rstrip("/")
        self.language = language
        self.vad = vad
        self.beam_size = beam_size
        self.timeout = timeout
        self.log = log

    # -- plumbing ---------------------------------------------------------
    def _token(self) -> str:
        try:
            token = Path(self.token_file).read_text(encoding="utf-8").strip()
        except OSError as e:
            raise GpuSttError(f"token file unreadable ({self.token_file}): {e}") from e
        if not token:
            raise GpuSttError(f"token file is empty: {self.token_file}")
        return token

    def _post(self, path: str, body: dict | None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, method="POST")
        req.add_header("X-Auth-Token", self._token())
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:200]
            except OSError:
                pass
            raise GpuSttError(f"HTTP {e.code} from {path}: {detail}") from e
        except (urllib.error.URLError, OSError) as e:
            raise GpuSttError(f"cannot reach {self.url}{path}: {e}") from e

    # -- public -----------------------------------------------------------
    def health(self) -> dict:
        try:
            with urllib.request.urlopen(self.url + "/health", timeout=10) as resp:
                return json.loads(resp.read() or b"{}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise GpuSttError(f"health check failed: {e}") from e

    def warm(self) -> bool:
        """Ask the service to load the model now, so the first press is not slow.

        The service unloads after an idle timeout (600 s by default); a cold load
        measured 4.6 s, which a player would feel as a dead pause before their
        text appears. Best effort: a failure here is not fatal.
        """
        try:
            out = self._post("/load", None)
        except GpuSttError as e:
            self.log(f"STT warm-up skipped: {e}")
            return False
        ok = bool(out.get("loaded"))
        self.log(f"STT warm-up: {'loaded' if ok else 'not loaded'} "
                 f"({out.get('device') or 'no device'})")
        return ok

    def describe(self) -> str:
        try:
            h = self.health()
        except GpuSttError as e:
            return f"unreachable ({e})"
        return (f"{h.get('model')} on {h.get('device')} "
                f"({'loaded' if h.get('model_loaded') else 'idle'}), "
                f"served {h.get('requests_served')} requests")

    def transcribe(self, audio: np.ndarray, sample_rate: int) -> str:
        """Transcribe a float32 mono clip through the GPU service."""
        os.makedirs(self.write_dir, exist_ok=True)
        stamp = f"{os.getpid()}-{int(time.time() * 1000)}"
        local_path = os.path.join(self.write_dir, f"gps-{stamp}.wav")
        service_path = f"{self.stage_dir}/gps-{stamp}.wav"
        try:
            seconds = _write_wav(Path(local_path), audio, sample_rate)
            if seconds < 0.25:
                return ""
            body = {"path": service_path, "vad": self.vad, "beam_size": self.beam_size}
            if self.language:
                body["language"] = self.language
            out = self._post("/transcribe", body)
            text = " ".join((s.get("text") or "").strip()
                            for s in out.get("segments", []))
            stats = out.get("stats") or {}
            self.log(f"STT gpu: {seconds:.2f}s audio -> {len(text)} chars "
                     f"in {stats.get('wall_s', '?')}s ({stats.get('model', '?')})")
            clean = tidy(text)
            if clean != text:
                # Shows which character was changed, so a stray mark from the
                # recording is visible rather than silently repaired.
                self.log(f"STT tidy: {text[-16:]!r} -> {clean[-16:]!r}")
            return clean
        finally:
            try:
                os.unlink(local_path)
            except OSError:
                pass
