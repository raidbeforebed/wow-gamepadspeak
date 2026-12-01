#!/usr/bin/env python3
"""Game-folder detection is ordered, bounded and never raises."""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak.core import gamefolder  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


tmp = Path(tempfile.mkdtemp(prefix="gps-detect-"))
try:
    direct = tmp / "direct"
    (direct / "Interface" / "AddOns").mkdir(parents=True)
    check("a direct flavour dir looks like a game",
          gamefolder.looks_like_game_dir(direct) is True)
    check("a plain dir does not", gamefolder.looks_like_game_dir(tmp / "plain") is False)
    check("a missing path does not raise",
          gamefolder.looks_like_game_dir(tmp / "missing") is False)

    from_env = tmp / "from-env"
    (from_env / "Interface" / "AddOns").mkdir(parents=True)
    configured = tmp / "configured"
    (configured / "Interface" / "AddOns").mkdir(parents=True)
    result = gamefolder.detect(str(configured),
                               env={"WOW_DIR": str(from_env)}, home=tmp / "home")
    check("WOW_DIR is consulted before the configured path", result.path == str(from_env),
          str(result.path))
    check("WOW_DIR is recorded in checked", str(from_env) in result.checked)

    result = gamefolder.detect(str(configured), env={}, home=tmp / "home")
    check("the configured path is used when WOW_DIR is absent",
          result.path == str(configured))

    home = tmp / "home"
    hidden = home / "Games" / "battlenet" / "drive_c" / "Program Files (x86)" / \
        "World of Warcraft" / "_retail_"
    (hidden / "Interface" / "AddOns").mkdir(parents=True)
    result = gamefolder.detect(None, env={}, home=home)
    check("the known Wine layout is found", result.path == str(hidden), str(result.path))
    check("the reason names the found path", str(hidden) in result.reason)

    empty_home = tmp / "empty-home"
    empty_home.mkdir()
    result = gamefolder.detect(None, env={}, home=empty_home)
    check("nothing found is a clean miss", result.path is None)
    check("a clean miss lists what was checked", len(result.checked) > 0)
    check("a clean miss has an actionable reason",
          "No game folder" in result.reason and "Interface/AddOns" in result.reason)

    deep = empty_home / "a" / "b" / "_forever_"
    (deep / "Interface").mkdir(parents=True)
    result = gamefolder.detect(None, env={}, home=empty_home)
    check("a bounded find below home still finds the flavour", result.path == str(deep))

    check("a broken env mapping cannot raise",
          gamefolder.detect(None, env=None, home=empty_home).path is None or
          isinstance(gamefolder.detect(None, env=None, home=empty_home).path, str))
    check("extra roots are accepted",
          gamefolder.detect(None, env={}, home=tmp / "nohome",
                            extra_roots=[str(configured)]).path == str(configured))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
