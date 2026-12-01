"""Configuration schema, validation, atomic writes and one-shot legacy migration."""
from __future__ import annotations

import copy
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from . import paths

SCHEMA = 1

DEFAULT_CONFIG: dict = {
    "schema": SCHEMA,
    "game_dir": None,
    "trigger": {"sdl_button": None, "pad_guid": None, "captured_at": None, "raw_button": None},
    "modifier": {"sdl_axis": None},
    "speech": {
        "url": "http://127.0.0.1:9130",
        "token_file": None,
        "stage_dir": None,
        "language": "en",
    },
    "audio": {"device": None, "min_rms": 0.008},
    "chat": {"close": "escape", "channel": None},
}


class ConfigError(Exception):
    """The configuration is not usable."""


@dataclass(frozen=True)
class MigrationResult:
    migrated: bool
    source: str | None
    dropped: list[str]
    wrote: str | None


def _fail(message: str) -> None:
    raise ConfigError(message)


def _deep_merge(base: dict, extra: Mapping) -> dict:
    out = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _optional_str(value, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _fail(f"{name} must be a string or null")
    return value


def _dict(value, name: str) -> dict:
    if not isinstance(value, Mapping):
        _fail(f"{name} must be an object")
    return dict(value)


def validate(raw: dict) -> dict:
    """Return a complete normalised copy of *raw*, or raise ConfigError."""
    if not isinstance(raw, Mapping):
        _fail("configuration must be a JSON object")
    schema = raw.get("schema")
    if schema != SCHEMA:
        _fail(f"unsupported schema {schema!r}; expected {SCHEMA}")

    cfg = _deep_merge(DEFAULT_CONFIG, raw)
    cfg["schema"] = SCHEMA

    cfg["game_dir"] = _optional_str(cfg.get("game_dir"), "game_dir")

    trigger = _dict(cfg.get("trigger"), "trigger")
    trigger["sdl_button"] = _optional_str(trigger.get("sdl_button"), "trigger.sdl_button")
    trigger["pad_guid"] = _optional_str(trigger.get("pad_guid"), "trigger.pad_guid")
    trigger["captured_at"] = _optional_str(trigger.get("captured_at"), "trigger.captured_at")
    raw_button = trigger.get("raw_button")
    if raw_button is not None:
        if isinstance(raw_button, bool) or not isinstance(raw_button, int):
            _fail("trigger.raw_button must be an integer or null")
        if raw_button < 0:
            _fail("trigger.raw_button must not be negative")
    trigger["raw_button"] = raw_button
    cfg["trigger"] = trigger

    modifier = _dict(cfg.get("modifier"), "modifier")
    modifier["sdl_axis"] = _optional_str(modifier.get("sdl_axis"), "modifier.sdl_axis")
    cfg["modifier"] = modifier

    speech = _dict(cfg.get("speech"), "speech")
    url = speech.get("url")
    if not isinstance(url, str) or not url.strip():
        _fail("speech.url must be a non-empty string")
    speech["url"] = url.strip().rstrip("/")
    speech["token_file"] = _optional_str(speech.get("token_file"), "speech.token_file")
    speech["stage_dir"] = _optional_str(speech.get("stage_dir"), "speech.stage_dir")
    speech["language"] = _optional_str(speech.get("language"), "speech.language")
    cfg["speech"] = speech

    audio = _dict(cfg.get("audio"), "audio")
    audio["device"] = _optional_str(audio.get("device"), "audio.device")
    min_rms = audio.get("min_rms")
    if isinstance(min_rms, bool) or not isinstance(min_rms, (int, float)):
        _fail("audio.min_rms must be a number")
    if float(min_rms) < 0:
        _fail("audio.min_rms must not be negative")
    audio["min_rms"] = float(min_rms)
    cfg["audio"] = audio

    chat = _dict(cfg.get("chat"), "chat")
    chat["close"] = _optional_str(chat.get("close"), "chat.close")
    chat["channel"] = _optional_str(chat.get("channel"), "chat.channel")
    cfg["chat"] = chat

    return cfg


def load(path=None) -> dict:
    target = Path(path) if path is not None else paths.config_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return validate(dict(DEFAULT_CONFIG))
    except OSError as exc:
        raise ConfigError(f"cannot read {target}: {exc}") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"{target} is not valid JSON: {exc}") from exc
    return validate(raw)


def atomic_write_json(path: Path, data: dict) -> None:
    """Write *data* beside *path*, fsync it, then rename it into place at mode 0600."""
    path = Path(path)
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(parent))
    temp = Path(temp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        try:
            dir_fd = os.open(str(parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def save(cfg: dict, path=None) -> Path:
    target = Path(path) if path is not None else paths.config_path()
    normalised = validate(cfg)
    atomic_write_json(target, normalised)
    return target


def _leaf_set(cfg: dict, dotted: str, value) -> None:
    parts = dotted.split(".")
    node = cfg
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


def _merge(root: dict, incoming: Mapping, source: str, origins: dict, dropped: list[str],
           prefix: str = "") -> None:
    for key, value in incoming.items():
        dotted = f"{prefix}{key}"
        if isinstance(value, Mapping):
            if isinstance(root.get(key), Mapping):
                _merge(root, value, source, origins, dropped, dotted + ".")
                continue
            if value and all(not isinstance(v, Mapping) for v in value.values()):
                for child_key, child_value in value.items():
                    child = f"{dotted}.{child_key}"
                    _merge_leaf(root, child, child_value, source, origins, dropped)
                continue
            # Nested objects with no matching destination are not part of schema 1.
            dropped.append(f"{dotted}: no home in schema {SCHEMA} (from {source})")
            continue
        _merge_leaf(root, dotted, value, source, origins, dropped)


def _merge_leaf(root: dict, dotted: str, value, source: str, origins: dict,
                dropped: list[str]) -> None:
    if value is None:
        return
    if dotted in origins:
        if _lookup(root, dotted) == value:
            return
        dropped.append(f"{dotted}: kept the value from {origins[dotted]}, "
                       f"ignored the one from {source}")
        return
    _leaf_set(root, dotted, value)
    origins[dotted] = source


def _lookup(cfg: dict, dotted: str):
    node = cfg
    for part in dotted.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return object()
        node = node[part]
    return node


def _map_trigger(data: Mapping, source: str, cfg: dict, origins: dict,
                 dropped: list[str]) -> None:
    mapping = {
        "token_file": "speech.token_file",
        "stage_dir": "speech.stage_dir",
        "modifiers": "modifier.sdl_axis",
        "raw_button": "trigger.raw_button",
    }
    for key, value in data.items():
        if key == "_comment":
            dropped.append(f"_comment: documentation only (from {source})")
            continue
        target = mapping.get(key)
        if target is None:
            dropped.append(f"{key}: no home in schema {SCHEMA} (from {source})")
            continue
        if key == "raw_button" and value is not None:
            if isinstance(value, bool):
                dropped.append(f"raw_button: expected an integer (from {source})")
                continue
            try:
                value = int(value)
            except (TypeError, ValueError):
                dropped.append(f"raw_button: expected an integer (from {source})")
                continue
        _merge_leaf(cfg, target, value, source, origins, dropped)


def _first_line(source: Path, dropped: list[str]) -> str:
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        dropped.append(f"{source}: cannot read ({exc.__class__.__name__})")
        return ""
    # The installer writes the path on one line, but a hand edit can leave blank
    # lines above it; the old reader crashed on those (IndexError) instead of
    # finding the second line.
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def migrate(legacy: Sequence[Path] | None = None, path=None) -> MigrationResult:
    target = Path(path) if path is not None else paths.config_path()
    if target.exists():
        return MigrationResult(False, None, [], None)

    sources = [Path(p) for p in (legacy if legacy is not None else paths.legacy_candidates())]
    cfg: dict = {}
    origins: dict[str, str] = {}
    dropped: list[str] = []
    read: list[str] = []

    for source in sources:
        if not source.is_file():
            continue
        name = source.name
        # The installer names it wow-dir.txt; a caller merging a hand-made file may not,
        # so the line format is recognised by content as well as by name.
        if name == "wow-dir.txt" or source.suffix == ".txt":
            directory = _first_line(source, dropped)
            if not directory:
                dropped.append(f"game_dir: {source} holds no path")
                continue
            if not Path(directory).is_dir():
                dropped.append(f"game_dir: {directory} does not exist (from {source})")
                continue
            _merge_leaf(cfg, "game_dir", directory, str(source), origins, dropped)
            read.append(str(source))
            continue

        try:
            data = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            dropped.append(f"{source}: skipped, unreadable legacy JSON "
                           f"({exc.__class__.__name__})")
            continue
        if not isinstance(data, Mapping):
            dropped.append(f"{source}: skipped, expected a JSON object")
            continue
        if name == "trigger.json":
            _map_trigger(data, str(source), cfg, origins, dropped)
        else:
            _merge(cfg, data, str(source), origins, dropped)
        read.append(str(source))

    if not cfg:
        return MigrationResult(False, None, dropped, None)

    cfg.setdefault("schema", SCHEMA)
    normalised = validate(cfg)
    atomic_write_json(target, normalised)
    return MigrationResult(True, ", ".join(read) or None, dropped, str(target))
