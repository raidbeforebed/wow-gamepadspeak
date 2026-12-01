"""Every filesystem location the core uses.

Per-machine settings live outside the install tree.  The XDG base directory
specification is followed for both configuration and state.  In particular the
state directory is ``$XDG_STATE_HOME/gamepadspeak`` (default
``~/.local/state/gamepadspeak``) rather than the ``~/.state/gamepadspeak`` prose in
``docs/ui-spec.md``: state is cache-like, the spec's prose is an informal sketch, and
XDG is the rule this project follows everywhere else.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

LEGACY_PROBE_DIRS = ("local", "config")
CONFIG_DIR_ENV = "GAMEPADSPEAK_CONFIG_DIR"
STATE_DIR_ENV = "GAMEPADSPEAK_STATE_DIR"
_LEGACY_NAMES = ("config.json", "trigger.json", "wow-dir.txt")


def _xdg(env_name: str, default: str) -> Path:
    value = os.environ.get(env_name)
    if value:
        return Path(value).expanduser()
    return Path.home() / default


def config_dir() -> Path:
    override = os.environ.get(CONFIG_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return _xdg("XDG_CONFIG_HOME", ".config") / "gamepadspeak"


def state_dir() -> Path:
    override = os.environ.get(STATE_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return _xdg("XDG_STATE_HOME", ".local/state") / "gamepadspeak"


def config_path() -> Path:
    return config_dir() / "config.json"


def state_path() -> Path:
    return state_dir() / "state.json"


def log_dir() -> Path:
    return state_dir() / "logs"


def lock_path() -> Path:
    return state_dir() / "helper.lock"


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def helper_script() -> Path:
    return repo_root() / "helper" / "gamepadspeak_engine.py"


def helper_python() -> Path:
    candidate = repo_root() / "helper" / ".venv" / "bin" / "python"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    return Path(sys.executable)


def legacy_candidates() -> list[Path]:
    root = repo_root()
    out: list[Path] = []
    for relative in LEGACY_PROBE_DIRS:
        base = root / relative
        for name in _LEGACY_NAMES:
            out.append(base / name)
    return out
