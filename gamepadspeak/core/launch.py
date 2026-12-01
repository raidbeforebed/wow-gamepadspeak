"""Turn a validated configuration into the helper's argv.

The UI holds the configuration (``gamepadspeak.core.config``); the helper takes flags.
Until this module existed nothing bridged the two, so ``config.json`` was written and
read by the page and by ``check`` while the process that does the work started from
defaults.

Every value is one argv element.  There is no shell anywhere in this path: the
supervisor hands the list straight to ``subprocess.Popen``, so a path with a space, a
quote or a ``$`` in it arrives intact and nothing needs escaping.

Two rules a reviewer will ask about:

* an absent value is *omitted*, never emitted as an empty string.  ``--stt-token ""``
  would point the helper at a file named "" and read as configured; leaving it out
  keeps the helper's own default, which is the behaviour every existing install has.
* keys this schema does not know are ignored, so a config written by a newer page
  cannot crash an older helper.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

# The one flag ``helper_argv`` emits that the helper does not itself define.  The helper
# reads the rest of the configuration (``audio.min_rms``) from the file this names, so
# the process and the page can never disagree about which config is in force.  Without
# it a helper started by a UI with ``--config`` elsewhere would read a different file,
# or none, and quietly use the schema default.
CONFIG_FLAG = "--config"

# (config path, flag, coercion) in the order the flags appear on the command line.
_MAPPING: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("game_dir",), "--wow-dir", "path"),
    (("speech", "url"), "--stt-url", "text"),
    (("speech", "token_file"), "--stt-token", "path"),
    (("speech", "stage_dir"), "--stt-stage", "path"),
    (("speech", "language"), "--language", "text"),
    (("trigger", "raw_button"), "--raw-button", "int"),
    (("modifier", "sdl_axis"), "--modifiers", "text"),
    (("audio", "device"), "--input-device", "text"),
    (("audio", "min_rms"), "--min-rms", "float"),
)

FLAGS = tuple(flag for _path, flag, _kind in _MAPPING)


def _lookup(cfg: Mapping, path: Sequence[str]) -> Any:
    node: Any = cfg
    for part in path:
        if not isinstance(node, Mapping):
            return None
        node = node.get(part)
    return node


def _format(value: Any, kind: str) -> str | None:
    if value is None:
        return None
    if kind == "int":
        # bool is an int in Python and "True" is not a valid button index.
        if isinstance(value, bool):
            return None
        try:
            return str(int(value))
        except (TypeError, ValueError):
            return None
    if kind == "float":
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        # %.6f keeps 0.008 as 0.008 rather than the noise of repr(0.008).
        return f"{number:.6f}".rstrip("0").rstrip(".") or "0"
    text = str(value)
    if not text.strip():
        return None
    return text


def helper_argv(cfg: Mapping | None, config_path: str | Path | None = None) -> list[str]:
    """The helper's arguments for *cfg*: ``["--wow-dir", "/x/_forever_", ...]``.

    Pure: no filesystem access, no environment, no side effects.  A value that is
    absent, null, or an empty string contributes nothing, and a value of the wrong type
    for its flag is skipped rather than guessed at.  ``config_path``, when given, is
    appended as ``--config`` so the helper reads exactly the file the page wrote.
    """
    argv: list[str] = []
    if isinstance(cfg, Mapping):
        for path, flag, kind in _MAPPING:
            text = _format(_lookup(cfg, path), kind)
            if text is None:
                continue
            argv.extend([flag, text])
    if config_path is not None and str(config_path).strip():
        argv.extend([CONFIG_FLAG, str(config_path)])
    return argv


def describe(argv: Sequence[str]) -> str:
    """A one-line, log-safe rendering of an argv for a human log.

    This is for logs only.  It is never parsed back and never passed to a shell.
    """
    return " ".join(argv)
