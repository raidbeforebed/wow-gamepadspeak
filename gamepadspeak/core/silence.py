"""The one place a recorded clip is allowed to reach the transcription service.

Whisper on near-silence does not return an empty string. Posting two seconds of
room tone to the live service with ``vad`` off returns "Thank you.", and that text
would be delivered into guild chat. So every capture is measured before it is
posted: a clip shorter than ``min_seconds`` or quieter than ``min_rms`` is
rejected here, with a user-facing line, and nothing is sent.

The decision itself is :func:`gamepadspeak.core.audio.silence_verdict`; this
module only measures a clip, applies the configured floor, and reports. Callers
pass a ``post`` callable rather than calling the service themselves, so the
sequence posted-then-typed exists in exactly one place.
"""
from __future__ import annotations

import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from .audio import SilenceVerdict, compute_rms, silence_verdict
from .audio import _floats as _audio_floats

DEFAULT_MIN_SECONDS = 0.25


@dataclass(frozen=True)
class GateResult:
    """What happened to one captured clip.

    ``accepted`` is False for every clip the guard stopped, and ``text`` is only
    ever non-empty when the clip was posted and the service returned something.
    A caller that types ``text`` unconditionally is therefore safe: a rejected
    clip leaves it empty.
    """

    accepted: bool
    reason: str
    message: str
    text: str = ""
    rms: float = 0.0
    seconds: float = 0.0
    detail: dict = field(default_factory=dict)

    @property
    def silent(self) -> bool:
        return not self.accepted

    def to_dict(self) -> dict:
        return {
            "accepted": self.accepted,
            "reason": self.reason,
            "message": self.message,
            "text": self.text,
            "rms": self.rms,
            "seconds": self.seconds,
            "detail": self.detail,
        }


def _audio_section(cfg) -> dict:
    if not isinstance(cfg, dict):
        return {}
    section = cfg.get("audio")
    return section if isinstance(section, dict) else {}


def _min_rms(cfg, fallback: float | None) -> float:
    if fallback is not None:
        return float(fallback)
    value = _audio_section(cfg).get("min_rms")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        # Never guess a floor from a bad config: an unreadable value must not
        # turn into "accept everything".
        return 0.008
    return float(value)


def _floats(audio) -> list[float]:
    """Flatten a clip to floats, reusing the one numeric coercion in audio.py.

    numpy scalars are not ``float`` subclasses, so the shared helper is what keeps
    a real recording from measuring as zero seconds of silence.
    """
    return _audio_floats(audio)


def measure(audio, sample_rate: int = 16000) -> tuple[float, float]:
    """Return ``(rms, seconds)`` for a captured clip."""
    values = _floats(audio)
    if not values:
        return 0.0, 0.0
    rate = float(sample_rate) if sample_rate else 16000.0
    return compute_rms(values), len(values) / rate


def measure_wav(path: str | Path) -> tuple[float, float]:
    """Return ``(rms, seconds)`` read back from a 16-bit PCM WAV file."""
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels() or 1
        width = handle.getsampwidth()
        rate = handle.getframerate() or 16000
        frames = handle.readframes(handle.getnframes())
    count = len(frames) // max(1, width)
    if width == 2:
        import struct
        samples = struct.unpack(f"<{count}h", frames[:count * 2])
        values = [sample / 32768.0 for sample in samples]
    elif width == 1:
        values = [(byte - 128) / 128.0 for byte in frames[:count]]
    elif width == 4:
        import struct
        samples = struct.unpack(f"<{count}i", frames[:count * 4])
        values = [sample / 2147483648.0 for sample in samples]
    else:
        values = []
    if channels > 1 and values:
        # Monophonic level: average the channels of each frame.
        values = [sum(values[i:i + channels]) / channels
                  for i in range(0, len(values) - channels + 1, channels)]
    if not values:
        return 0.0, 0.0
    return compute_rms(values), len(values) / float(rate)


def verdict(audio, cfg: dict | None = None, *, sample_rate: int = 16000,
            min_rms: float | None = None,
            min_seconds: float = DEFAULT_MIN_SECONDS) -> SilenceVerdict:
    """The guard's decision on a clip already in memory, without posting it."""
    rms, seconds = measure(audio, sample_rate)
    return silence_verdict(rms, seconds, _min_rms(cfg, min_rms), min_seconds)


def verdict_for_wav(path: str | Path, cfg: dict | None = None, *,
                    min_rms: float | None = None,
                    min_seconds: float = DEFAULT_MIN_SECONDS) -> SilenceVerdict:
    """The guard's decision on a clip on disk, without posting it."""
    rms, seconds = measure_wav(path)
    return silence_verdict(rms, seconds, _min_rms(cfg, min_rms), min_seconds)


def gate(cfg: dict | None, audio, post: Callable[[], str], *,
         sample_rate: int = 16000, min_rms: float | None = None,
         min_seconds: float = DEFAULT_MIN_SECONDS, log: Callable[[str], None] | None = None) -> GateResult:
    """Measure the clip, and post it only if it can be speech.

    ``post`` is called exactly once and only for an accepted clip; its return
    value is tidied into ``text``. For a rejected clip ``post`` is not called at
    all, which is the whole point: no request leaves the machine and no text can
    be typed.
    """
    rms, seconds = measure(audio, sample_rate)
    decided = silence_verdict(rms, seconds, _min_rms(cfg, min_rms), min_seconds)
    detail = {
        "rms": round(rms, 6),
        "seconds": round(seconds, 3),
        "min_rms": _min_rms(cfg, min_rms),
        "min_seconds": min_seconds,
        "posted": False,
    }
    if decided.silent:
        if log is not None:
            log(f"{decided.message} ({decided.reason}: rms {rms:.5f} over {seconds:.2f}s)")
        return GateResult(False, decided.reason, decided.message, "", rms, seconds, detail)

    text = post() or ""
    detail["posted"] = True
    return GateResult(True, "ok", "", text, rms, seconds, detail)


def gate_wav(cfg: dict | None, path: str | Path, post: Callable[[], str], *,
             min_rms: float | None = None,
             min_seconds: float = DEFAULT_MIN_SECONDS,
             log: Callable[[str], None] | None = None) -> GateResult:
    """Same as :func:`gate`, for a clip that only exists as a file on disk."""
    rms, seconds = measure_wav(path)
    decided = silence_verdict(rms, seconds, _min_rms(cfg, min_rms), min_seconds)
    detail = {
        "rms": round(rms, 6),
        "seconds": round(seconds, 3),
        "min_rms": _min_rms(cfg, min_rms),
        "min_seconds": min_seconds,
        "posted": False,
        "path": str(path),
    }
    if decided.silent:
        if log is not None:
            log(f"{decided.message} ({decided.reason}: rms {rms:.5f} over {seconds:.2f}s)")
        return GateResult(False, decided.reason, decided.message, "", rms, seconds, detail)

    text = post() or ""
    detail["posted"] = True
    return GateResult(True, "ok", "", text, rms, seconds, detail)


def sequence_ok(result: Sequence[GateResult]) -> bool:
    """True when every clip in a session was accepted."""
    return all(item.accepted for item in result)
