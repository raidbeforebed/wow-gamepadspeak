#!/usr/bin/env python3
"""The configuration becomes the helper's command line, one argv element per value.

Three properties matter and each is checked here: every key in the schema has a flag,
an absent key is left out rather than passed as an empty string, and nothing is
shell-quoted because the supervisor hands the list to exec, never to a shell.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak.core import config, launch  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


def pairs(argv):
    """argv as a dict, so an assertion reads as 'this flag carries that value'."""
    out = {}
    index = 0
    while index < len(argv):
        out[argv[index]] = argv[index + 1]
        index += 2
    return out


full = {
    "schema": 1,
    "game_dir": "/games/World of Warcraft/_forever_",
    "trigger": {"sdl_button": "START", "pad_guid": "0300", "captured_at": "2026-11-23T00:00:00Z",
                "raw_button": 6},
    "modifier": {"sdl_axis": "TRIGGER_RIGHT"},
    "speech": {"url": "http://127.0.0.1:9130", "token_file": "/run/user/1000/stt-token.txt",
               "stage_dir": "/var/tmp/stt-stage", "language": "en"},
    "audio": {"device": "Rode NT-USB", "min_rms": 0.012},
    "chat": {"close": "escape", "channel": None},
}
cfg = config.validate(full)
argv = launch.helper_argv(cfg)
flags = pairs(argv)

print("== every schema key that the helper can use has a flag ==")
expected = {
    "--wow-dir": "/games/World of Warcraft/_forever_",
    "--stt-url": "http://127.0.0.1:9130",
    "--stt-token": "/run/user/1000/stt-token.txt",
    "--stt-stage": "/var/tmp/stt-stage",
    "--language": "en",
    "--raw-button": "6",
    "--modifiers": "TRIGGER_RIGHT",
    "--input-device": "Rode NT-USB",
    "--min-rms": "0.012",
}
for flag, value in expected.items():
    check(f"{flag} carries its value", flags.get(flag) == value, repr(flags.get(flag)))
check("all nine config mappings are present", set(expected) <= set(flags),
      str(sorted(flags)))
check("no flag is invented", set(flags) == set(expected), str(sorted(set(flags) ^ set(expected))))
check("the flag order is the documented one",
      [item for index, item in enumerate(argv) if index % 2 == 0] == list(expected),
      str([item for index, item in enumerate(argv) if index % 2 == 0]))
check("every flag has exactly one value", len(argv) % 2 == 0, str(len(argv)))

print("\n== an absent key is omitted, not passed empty ==")
sparse = config.validate({"schema": 1, "game_dir": None,
                          "speech": {"url": "http://127.0.0.1:9130", "token_file": None,
                                     "stage_dir": None, "language": None},
                          "trigger": {"raw_button": None}, "modifier": {"sdl_axis": None},
                          "audio": {"device": None, "min_rms": 0.008}})
sparse_argv = launch.helper_argv(sparse)
sparse_flags = pairs(sparse_argv)
check("a null game_dir is omitted", "--wow-dir" not in sparse_flags, str(sparse_argv))
check("a null token file is omitted", "--stt-token" not in sparse_flags, str(sparse_argv))
check("a null stage dir is omitted", "--stt-stage" not in sparse_flags, str(sparse_argv))
check("a null language is omitted", "--language" not in sparse_flags, str(sparse_argv))
check("a null raw button is omitted", "--raw-button" not in sparse_flags, str(sparse_argv))
check("a null modifier is omitted", "--modifiers" not in sparse_flags, str(sparse_argv))
check("a null device is omitted", "--input-device" not in sparse_flags, str(sparse_argv))
check("the values that are set still arrive",
      sparse_flags.get("--stt-url") == "http://127.0.0.1:9130" and
      sparse_flags.get("--min-rms") == "0.008", str(sparse_argv))
check("no empty string is ever a value", all(value != "" for value in sparse_flags.values()),
      str(sparse_argv))

print("\n== an empty or wrong-typed value is skipped, never guessed ==")
odd = json.loads(json.dumps(full))
odd["game_dir"] = "   "
odd["speech"]["language"] = ""
odd["audio"]["device"] = ""
odd["trigger"]["raw_button"] = "not a number"
odd_flags = pairs(launch.helper_argv(odd))
check("a whitespace-only path is omitted", "--wow-dir" not in odd_flags, str(odd_flags))
check("an empty language is omitted", "--language" not in odd_flags, str(odd_flags))
check("an empty device is omitted", "--input-device" not in odd_flags, str(odd_flags))
check("a non-numeric raw button is omitted", "--raw-button" not in odd_flags, str(odd_flags))
check("a broken config still yields the good flags",
      odd_flags.get("--stt-url") == "http://127.0.0.1:9130", str(odd_flags))
check("None produces no arguments at all", launch.helper_argv(None) == [])
check("a non-mapping produces no arguments", launch.helper_argv(["not", "a", "config"]) == [])

print("\n== a path that would need quoting arrives intact ==")
nasty = json.loads(json.dumps(full))
nasty["game_dir"] = "/games/World of Warcraft (copy 2)/_forever_"
nasty["audio"]["device"] = "Mic; rm -rf ~"
nasty["speech"]["token_file"] = "/tmp/a b'c\"d$e.txt"
nasty_argv = launch.helper_argv(nasty)
nasty_flags = pairs(nasty_argv)
check("a path with spaces is one element", nasty_flags["--wow-dir"] == nasty["game_dir"],
      repr(nasty_flags.get("--wow-dir")))
check("shell metacharacters are not escaped or stripped",
      nasty_flags["--input-device"] == "Mic; rm -rf ~", repr(nasty_flags.get("--input-device")))
check("quotes and a dollar sign survive",
      nasty_flags["--stt-token"] == "/tmp/a b'c\"d$e.txt", repr(nasty_flags.get("--stt-token")))
check("every element is a plain string",
      all(isinstance(part, str) for part in nasty_argv))

# The real test of "no quoting needed": exec the list, without a shell, and let the
# helper's own parser read it back.  This is exactly what the supervisor does.
print("\n== exec without a shell gives the helper back the same values ==")
probe = (
    "import argparse, json, sys\n"
    "ap = argparse.ArgumentParser()\n"
    "ap.add_argument('--wow-dir'); ap.add_argument('--stt-url'); ap.add_argument('--stt-token')\n"
    "ap.add_argument('--stt-stage'); ap.add_argument('--language'); ap.add_argument('--raw-button', type=int)\n"
    "ap.add_argument('--modifiers'); ap.add_argument('--input-device'); ap.add_argument('--min-rms', type=float)\n"
    "print(json.dumps(vars(ap.parse_args())))\n"
)
finished = subprocess.run([sys.executable, "-c", probe, *nasty_argv],
                          capture_output=True, text=True)
check("the exec'd parser exits 0", finished.returncode == 0, finished.stderr[-200:])
parsed = json.loads(finished.stdout) if finished.returncode == 0 else {}
check("the helper sees the game dir unchanged", parsed.get("wow_dir") == nasty["game_dir"],
      repr(parsed.get("wow_dir")))
check("the helper sees the device unchanged", parsed.get("input_device") == nasty["audio"]["device"],
      repr(parsed.get("input_device")))
check("the helper sees the token path unchanged", parsed.get("stt_token") == nasty["speech"]["token_file"],
      repr(parsed.get("stt_token")))
check("the helper sees the numbers as numbers", parsed.get("raw_button") == 6 and
      abs(parsed.get("min_rms", 0) - 0.012) < 1e-9, str(parsed))

print("\n== the config file the UI shows is the one the helper reads ==")
with_path = launch.helper_argv(cfg, config_path="/home/someone/.config/gamepadspeak/config.json")
check("--config is appended when a path is given",
      with_path[-2:] == ["--config", "/home/someone/.config/gamepadspeak/config.json"],
      str(with_path[-2:]))
check("--config comes after every mapping", len(with_path) == len(argv) + 2, str(len(with_path)))
check("a Path is accepted too",
      launch.helper_argv(cfg, config_path=Path("/tmp/c.json"))[-1] == "/tmp/c.json")
check("an empty config path adds nothing",
      "--config" not in launch.helper_argv(cfg, config_path=""), str(launch.helper_argv(cfg, "")))

print("\n== the mapper is pure ==")
before = json.dumps(cfg, sort_keys=True)
launch.helper_argv(cfg)
launch.helper_argv(cfg, config_path="/tmp/x")
check("the config is not mutated", json.dumps(cfg, sort_keys=True) == before)

print("\n== the UI starts the installed helper with --events and this config ==")
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="gps-launch-home-")
try:
    from webui.state import Session

    tmp_config = Path(os.environ["XDG_CONFIG_HOME"]) / "gamepadspeak" / "config.json"
    config.save(cfg, tmp_config)
    session = Session(config_path=tmp_config, use_helper=True)
    session_argv = session.supervisor.argv
    check("the UI starts the helper in protocol mode", session_argv[0] == "--events",
          str(session_argv[:2]))
    check("the UI passes the config file it writes",
          session.helper_argv()[-2:] == ["--config", str(tmp_config)], str(session.helper_argv()[-2:]))
    check("the UI passes the mapped settings",
          pairs(session_argv[1:]).get("--stt-url") == "http://127.0.0.1:9130",
          str(session_argv))
    check("the UI still defaults to the installed engine",
          session.supervisor.script.name == "gamepadspeak_engine.py",
          session.supervisor.script.name)
    session.shutdown()
finally:
    os.environ.pop("XDG_CONFIG_HOME", None)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
