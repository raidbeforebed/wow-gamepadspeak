#!/usr/bin/env python3
"""Paths are redirected by two environment variables and computed in one place."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak.core import paths  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


def with_env(values):
    saved = {key: os.environ.get(key) for key in values}
    for key, value in values.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    return saved


def restore(saved):
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


saved = with_env({paths.CONFIG_DIR_ENV: None, paths.STATE_DIR_ENV: None,
                   "XDG_CONFIG_HOME": "/tmp/xdg-config", "XDG_STATE_HOME": "/tmp/xdg-state"})
try:
    check("config follows XDG_CONFIG_HOME",
          paths.config_dir() == Path("/tmp/xdg-config/gamepadspeak"),
          str(paths.config_dir()))
    check("state follows XDG_STATE_HOME",
          paths.state_dir() == Path("/tmp/xdg-state/gamepadspeak"),
          str(paths.state_dir()))
    check("config.json lives in the config directory",
          paths.config_path() == paths.config_dir() / "config.json")
    check("state.json lives in the state directory",
          paths.state_path() == paths.state_dir() / "state.json")
    check("logs live under state",
          paths.log_dir() == paths.state_dir() / "logs")
    check("lock lives under state",
          paths.lock_path() == paths.state_dir() / "helper.lock")

    os.environ[paths.CONFIG_DIR_ENV] = "/tmp/override-config"
    os.environ[paths.STATE_DIR_ENV] = "/tmp/override-state"
    check("GAMEPADSPEAK_CONFIG_DIR wins over XDG",
          paths.config_dir() == Path("/tmp/override-config"))
    check("GAMEPADSPEAK_STATE_DIR wins over XDG",
          paths.state_dir() == Path("/tmp/override-state"))
finally:
    restore(saved)

check("repo_root is the checkout containing this file", paths.repo_root() == ROOT,
      str(paths.repo_root()))
check("no addon path survives in the core",
      not hasattr(paths, "addon_source_dir"),
      "revision 2 deletes the addon, so a path helper that still names it is a leftover")
check("helper script is under repo/helper",
      paths.helper_script() == ROOT / "helper" / "gamepadspeak_engine.py")
check("helper python is a path", isinstance(paths.helper_python(), Path),
      str(paths.helper_python()))

candidates = paths.legacy_candidates()
check("legacy candidates are absolute",
      all(path.is_absolute() for path in candidates))
check("local/config.json is first", candidates[0] == ROOT / "local" / "config.json",
      str(candidates[0]))
check("local/trigger.json is second", candidates[1] == ROOT / "local" / "trigger.json",
      str(candidates[1]))
check("local/wow-dir.txt is third", candidates[2] == ROOT / "local" / "wow-dir.txt",
      str(candidates[2]))
check("legacy probe dirs are stable", paths.LEGACY_PROBE_DIRS == ("local", "config"))
check("every legacy candidate is unique",
      len({str(path) for path in candidates}) == len(candidates))

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
