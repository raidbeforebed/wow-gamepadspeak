"""Verify the transcription endpoint through the real spoken-clip route."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:9130"
DEFAULT_PHRASE = "inc, two mobs on the left, wait for me to drink"
_WORD = re.compile(r"[a-z0-9]+")
_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class SpeechResult:
    stage: str
    ok: bool
    message: str
    detail: dict


class SpeechError(RuntimeError):
    """A transcription request could not be made or answered.

    ``verify`` and ``health`` return a ``SpeechResult`` because the check screen wants to
    show a red leg rather than an exception. A caller that must not type anything on
    failure, which the engine is, wants an exception: it can then say "nothing was sent"
    without inspecting a string. Both shapes exist for that reason, and neither is
    guessing at the other's job.
    """


def _speech(cfg: dict) -> dict:
    section = cfg.get("speech") if isinstance(cfg, dict) else None
    return section if isinstance(section, dict) else {}


def endpoint(cfg: dict) -> str:
    return (str(_speech(cfg).get("url") or DEFAULT_URL)).strip().rstrip("/")


def _token(cfg: dict) -> tuple[str | None, bool]:
    token_file = _speech(cfg).get("token_file")
    if not token_file:
        return None, False
    try:
        token = Path(token_file).read_text(encoding="utf-8").strip()
    except OSError:
        return None, False
    return (token or None), bool(token)


def _detail(cfg: dict, stage: str, http_status: int | None = None,
            error_body: str | None = None, transcript: str | None = None,
            expected: str | None = None, token_present: bool | None = None) -> dict:
    if token_present is None:
        token_present = _token(cfg)[1]
    return {
        "stage": stage,
        "http_status": http_status,
        "error_body": error_body[:500] if isinstance(error_body, str) else None,
        "transcript": transcript,
        "expected": expected,
        "endpoint": endpoint(cfg),
        "token_present": bool(token_present),
    }


def _read_error(exc) -> str:
    try:
        return exc.read().decode("utf-8", "replace")
    except Exception:
        return ""


def _request(cfg: dict, path: str, body: dict | None = None,
             timeout: float = 10.0, method: str = "POST") -> tuple[int, str, dict | None]:
    url = endpoint(cfg) + path
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    token, _present = _token(cfg)
    if token:
        request.add_header("X-Auth-Token", token)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = None
        return int(getattr(response, "status", 200)), raw, parsed


def health(cfg: dict, timeout: float = 10.0) -> SpeechResult:
    stage = "reachable"
    try:
        status, raw, parsed = _request(cfg, "/health", timeout=timeout, method="GET")
    except urllib.error.HTTPError as exc:
        body = _read_error(exc)
        return SpeechResult(stage, True, "The speech service answered with an error; "
                            "it is reachable but not healthy.",
                            _detail(cfg, stage, int(exc.code), body))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return SpeechResult("unreachable", False,
                            f"Cannot reach the speech service at {endpoint(cfg)}.",
                            _detail(cfg, "unreachable", None, str(exc)))
    model = ""
    if isinstance(parsed, dict):
        model = str(parsed.get("model") or "")
    message = "The speech service is answering."
    if model:
        message = f"The speech service is answering ({model})."
    return SpeechResult(stage, True, message,
                        _detail(cfg, stage, status, None, expected=None))


def warm(cfg: dict, timeout: float = 60.0) -> SpeechResult:
    stage = "warming"
    try:
        status, raw, parsed = _request(cfg, "/load", body=None, timeout=timeout)
    except urllib.error.HTTPError as exc:
        body = _read_error(exc)
        return SpeechResult(stage, False,
                            "The speech service could not load the model.",
                            _detail(cfg, stage, int(exc.code), body))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return SpeechResult("unreachable", False,
                            f"Cannot reach the speech service at {endpoint(cfg)}.",
                            _detail(cfg, "unreachable", None, str(exc)))
    loaded = bool(parsed.get("loaded")) if isinstance(parsed, dict) else False
    if not loaded:
        # /load starts the load and answers immediately, so the first reply is usually
        # {"loaded": false} with no error while the model is still coming up. Reporting that
        # as a failure is how a healthy service read as broken: the model takes a few seconds
        # and the check gave it none. Poll instead, within the caller's own deadline.
        deadline = time.monotonic() + max(1.0, timeout)
        while not loaded and time.monotonic() < deadline:
            time.sleep(0.5)
            try:
                status, raw, parsed = _request(cfg, "/health", timeout=5.0, method="GET")
            except (urllib.error.URLError, OSError, ValueError):
                continue
            loaded = bool(parsed.get("loaded")) if isinstance(parsed, dict) else False
            if isinstance(parsed, dict) and parsed.get("load_error"):
                break
    if loaded:
        return SpeechResult(stage, True, "The speech model is loaded and ready.",
                            _detail(cfg, stage, status))

    # The service reports its own reason. Quoting it matters most when the card is busy: on
    # this machine the same 8 GB card runs the game, and loading large-v3-turbo while World of
    # Warcraft holds VRAM fails with a CUDA out-of-memory - a sentence the person can act on,
    # unlike "the model did not load".
    reason = ""
    if isinstance(parsed, dict):
        reason = str(parsed.get("load_error") or "").strip()
    message = (f"The speech service did not finish loading its model within "
               f"{timeout:.0f}s.")
    if reason:
        message = f"The speech service could not load its model: {reason[:180]}"
    return SpeechResult(stage, False, message, _detail(cfg, stage, status, raw, ))


def _tidy(text: str) -> str:
    return _WS.sub(" ", (text or "")).strip()


def _post_transcribe(cfg: dict, service_path: str, timeout: float) -> SpeechResult:
    language = _speech(cfg).get("language") or "en"
    body = {"path": service_path, "vad": True, "beam_size": 1, "language": language}
    try:
        status, raw, parsed = _request(cfg, "/transcribe", body=body, timeout=timeout)
    except urllib.error.HTTPError as exc:
        error_body = _read_error(exc)
        return SpeechResult("failed", False,
                            "The speech service rejected the transcription request.",
                            _detail(cfg, "failed", int(exc.code), error_body))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return SpeechResult("unreachable", False,
                            f"Cannot reach the speech service at {endpoint(cfg)}.",
                            _detail(cfg, "unreachable", None, str(exc)))
    if not isinstance(parsed, dict):
        return SpeechResult("failed", False,
                            "The speech service returned a response that is not JSON.",
                            _detail(cfg, "failed", status, raw))
    text = _tidy(" ".join(str(segment.get("text") or "")
                          for segment in parsed.get("segments", [])))
    return SpeechResult("verified", True,
                        "The speech service returned a transcript.",
                        _detail(cfg, "verified", status, None, transcript=text))


def transcribe_clip(wav_path: str | Path, cfg: dict,
                    timeout: float = 120.0) -> SpeechResult:
    return _post_transcribe(cfg, str(Path(wav_path)), timeout)


CHECK_PHRASE = Path(__file__).resolve().parent.parent / "assets" / "check-phrase.wav"


def _make_clip() -> Path:
    """A phrase to transcribe, shipped with the app.

    This used to be synthesised at check time with espeak-ng and ffmpeg, neither of which a
    player is expected to have, so on a normal machine the speech leg said "the test clip could
    not be prepared" and the check could never pass. The clip is now a 1.3 s, 16 kHz file in the
    package: verification depends on the service, not on the tools of whoever runs it.
    """
    if CHECK_PHRASE.is_file():
        return CHECK_PHRASE
    espeak = shutil.which("espeak-ng") or shutil.which("espeak")
    ffmpeg = shutil.which("ffmpeg")
    if not espeak or not ffmpeg:
        raise RuntimeError("the bundled test clip is missing and neither espeak-ng nor ffmpeg "
                           "is installed to make one")
    directory = Path(tempfile.mkdtemp(prefix="gps-speech-"))
    raw = directory / "phrase.wav"
    pcm = directory / "phrase-16k.wav"
    subprocess.run([espeak, "-v", "en-us", "-s", "140", "-w", str(raw), DEFAULT_PHRASE],
                   check=True, capture_output=True, timeout=30)
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw),
                    "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(pcm)],
                   check=True, capture_output=True, timeout=30)
    return pcm


def _words(text: str) -> list[str]:
    return _WORD.findall((text or "").lower())


def _matches(expected: str, transcript: str) -> bool:
    wanted = _words(expected)
    if not wanted:
        return False
    given = _words(transcript)
    previous = [0] * (len(given) + 1)
    for word in wanted:
        current = [0]
        for index, candidate in enumerate(given, start=1):
            if candidate == word:
                current.append(previous[index - 1] + 1)
            else:
                current.append(max(previous[index], current[-1]))
        previous = current
    return previous[-1] / len(wanted) >= 0.60


def _take_clip(clip_factory, cfg: dict) -> tuple[Path, str]:
    if clip_factory is None:
        return _make_clip(), DEFAULT_PHRASE
    try:
        produced = clip_factory(cfg)
    except TypeError:
        produced = clip_factory()
    if isinstance(produced, dict):
        return Path(produced["path"]), str(produced.get("expected") or DEFAULT_PHRASE)
    if isinstance(produced, (tuple, list)) and len(produced) >= 1:
        expected = str(produced[1]) if len(produced) > 1 else DEFAULT_PHRASE
        return Path(produced[0]), expected
    return Path(produced), DEFAULT_PHRASE


def verify(cfg: dict, *, clip_factory=None, timeout: float = 120.0) -> SpeechResult:
    reached = health(cfg, timeout=min(timeout, 10.0))
    if not reached.ok:
        return reached
    warmed = warm(cfg, timeout=min(timeout, 60.0))
    if not warmed.ok:
        return warmed

    local_clip: Path | None = None
    staged: Path | None = None
    try:
        local_clip, expected = _take_clip(clip_factory, cfg)
        section = _speech(cfg)
        stage_dir = section.get("stage_dir")
        write_dir = section.get("write_dir") or stage_dir
        stamp = f"gps-verify-{os.getpid()}-{int(time.time() * 1000)}.wav"
        if write_dir:
            write_root = Path(write_dir)
            write_root.mkdir(parents=True, exist_ok=True)
            staged = write_root / stamp
            if Path(local_clip).resolve() != staged.resolve():
                shutil.copyfile(local_clip, staged)
            service_path = str((Path(stage_dir) if stage_dir else write_root) / stamp)
        else:
            service_path = str(Path(local_clip))
            staged = None

        result = _post_transcribe(cfg, service_path, timeout)
        detail = dict(result.detail)
        detail["expected"] = expected
        detail["token_present"] = _token(cfg)[1]
        if not result.ok:
            message = result.message
            if result.stage == "unreachable":
                message = f"Cannot reach the speech service at {endpoint(cfg)}."
            elif result.stage == "failed":
                message = ("The speech service could not transcribe the test phrase"
                            + (f" (HTTP {detail.get('http_status')})"
                               if detail.get("http_status") else "") + ".")
            return SpeechResult(result.stage, False, message, detail)

        transcript = detail.get("transcript") or ""
        if _matches(expected, transcript):
            return SpeechResult("verified", True,
                                "A spoken test phrase was transcribed correctly.",
                                detail)
        return SpeechResult("failed", False,
                            "The speech service returned a different sentence; "
                            "it may be hallucinating.",
                            _detail(cfg, "failed", detail.get("http_status"), None,
                                    transcript=transcript, expected=expected))
    except Exception as exc:
        return SpeechResult("failed", False,
                            "The test clip could not be prepared or sent.",
                            _detail(cfg, "failed", None, f"{type(exc).__name__}: {exc}"))
    finally:
        if staged is not None:
            try:
                staged.unlink()
            except OSError:
                pass
        if local_clip is not None and local_clip.parent.name.startswith("gps-speech-"):
            shutil.rmtree(local_clip.parent, ignore_errors=True)
