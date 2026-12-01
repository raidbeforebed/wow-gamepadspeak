"""Find the World of Warcraft flavour directory that owns Interface/AddOns."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

_FLAVOURS = ("_forever_", "_classic_beta_", "_retail_")
_KNOWN_BASES = (
    "Games/battlenet/drive_c/Program Files (x86)/World of Warcraft",
    "Games/world-of-warcraft/drive_c/Program Files (x86)/World of Warcraft",
    ".wine/drive_c/Program Files (x86)/World of Warcraft",
    ".steam/steam/steamapps/common/World of Warcraft",
    "Games/World of Warcraft",
    "World of Warcraft",
)


@dataclass(frozen=True)
class Detection:
    path: str | None
    checked: list[str]
    reason: str


def looks_like_game_dir(p: Path | str) -> bool:
    try:
        return (Path(p) / "Interface" / "AddOns").is_dir()
    except OSError:
        return False


def _search_below(root: Path, checked: list[str]) -> Path | None:
    checked.append(f"find {root} (depth 7)")
    if not root.is_dir():
        return None
    found: list[str] = []
    root_depth = len(root.parts)
    for dirpath, dirnames, _filenames in os.walk(root, topdown=True, onerror=lambda e: None):
        current = Path(dirpath)
        depth = len(current.parts) - root_depth
        if depth >= 7:
            dirnames[:] = []
            continue
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in dirnames:
            candidate = current / name
            if name in _FLAVOURS and (candidate / "Interface").is_dir():
                found.append(str(candidate))
    return Path(sorted(found)[0]) if found else None


def detect(configured: str | None = None, env: Mapping[str, str] | None = None,
           home: Path | None = None, extra_roots: Sequence[str] | None = None) -> Detection:
    try:
        environment = os.environ if env is None else env
        home_dir = Path(home) if home is not None else Path.home()
        checked: list[str] = []

        candidates: list[Path] = []
        wow_env = environment.get("WOW_DIR")
        if wow_env:
            candidates.append(Path(wow_env).expanduser())
        if configured:
            candidates.append(Path(configured).expanduser())
        for extra in extra_roots or ():
            candidates.append(Path(extra).expanduser())
        for base in _KNOWN_BASES:
            for flavour in _FLAVOURS:
                candidates.append(home_dir / base / flavour)

        seen: set[str] = set()
        for candidate in candidates:
            key = str(candidate)
            if key in seen:
                continue
            seen.add(key)
            checked.append(key)
            if looks_like_game_dir(candidate):
                return Detection(key, checked,
                                 f"Found World of Warcraft at {candidate}")

        found = _search_below(home_dir, checked)
        if found is not None:
            return Detection(str(found), checked,
                             f"Found World of Warcraft at {found}")

        return Detection(None, checked,
                         "No game folder with Interface/AddOns was found; "
                         "choose the folder that contains _forever_")
    except Exception as exc:  # detection must never take the caller down
        return Detection(None, [], f"Game folder detection could not run: {exc}")
