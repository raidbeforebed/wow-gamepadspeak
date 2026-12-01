#!/usr/bin/env python3
"""Schema, validation, atomic writes and one-shot legacy migration."""
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak.core import config  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


def raised(fn, exc_type):
    try:
        fn()
        return False
    except exc_type:
        return True
    except Exception:
        return False


tmp = Path(tempfile.mkdtemp(prefix="gps-config-"))
try:
    default = config.validate(dict(config.DEFAULT_CONFIG))
    check("default config validates", default["schema"] == 1)
    check("default has every required section",
          {"game_dir", "trigger", "modifier", "speech", "audio", "chat"} <= set(default))
    check("default trigger includes raw_button",
          "raw_button" in default["trigger"])
    check("default is a copy, not the module constant", default is not config.DEFAULT_CONFIG)

    missing = tmp / "missing" / "config.json"
    loaded = config.load(missing)
    check("a missing config loads defaults", loaded["schema"] == 1)
    check("loading does not create the file", not missing.exists())

    check("wrong schema is rejected",
          raised(lambda: config.validate({"schema": 2}), config.ConfigError))
    check("non-object is rejected", raised(lambda: config.validate([]), config.ConfigError))
    check("boolean raw_button is rejected",
          raised(lambda: config.validate({**config.DEFAULT_CONFIG,
                                          "trigger": {"raw_button": True}}),
                 config.ConfigError))
    check("negative raw_button is rejected",
          raised(lambda: config.validate({**config.DEFAULT_CONFIG,
                                          "trigger": {"raw_button": -1}}),
                 config.ConfigError))
    check("raw_button accepts an integer",
          config.validate({**config.DEFAULT_CONFIG,
                           "trigger": {"raw_button": 12}})["trigger"]["raw_button"] == 12)
    check("empty speech url is rejected",
          raised(lambda: config.validate({**config.DEFAULT_CONFIG,
                                          "speech": {"url": "  "}}),
                 config.ConfigError))

    target = tmp / "nested" / "config.json"
    returned = config.save({"schema": 1, "game_dir": str(tmp)}, target)
    check("save returns the written path", returned == target)
    check("save creates its parent", target.is_file())
    check("config is mode 0600", stat.S_IMODE(target.stat().st_mode) == 0o600,
          oct(stat.S_IMODE(target.stat().st_mode)))
    written = json.loads(target.read_text())
    check("save writes normalised defaults", written["speech"]["url"].startswith("http"))
    check("no temp file is left behind",
          not list(target.parent.glob(f".{target.name}.*")))

    atomic_target = tmp / "atomic" / "config.json"
    real_replace = config.os.replace
    observed = {}

    def inspect_replace(source, destination):
        observed["source"] = Path(source)
        observed["destination"] = Path(destination)
        observed["whole"] = isinstance(json.loads(Path(source).read_text()), dict)
        return real_replace(source, destination)

    config.os.replace = inspect_replace
    try:
        config.save({"schema": 1, "game_dir": str(tmp)}, atomic_target)
    finally:
        config.os.replace = real_replace
    check("the atomic write renames a sibling temp file",
          observed.get("source") != observed.get("destination")
          and observed.get("source", Path("/a")).parent
          == observed.get("destination", Path("/b")).parent)
    check("the temp file is already whole before the rename", observed.get("whole") is True)
    check("the final file is the whole document",
          isinstance(json.loads(atomic_target.read_text()), dict))

    before = target.read_bytes()
    check("existing config is not overwritten by migrate",
          config.migrate([tmp / "trigger.json"], path=target).migrated is False)
    check("the existing bytes are unchanged", target.read_bytes() == before)

    game = tmp / "game" / "_forever_"
    (game / "Interface" / "AddOns").mkdir(parents=True)
    legacy = tmp / "legacy"
    legacy.mkdir()
    trigger = legacy / "trigger.json"
    trigger.write_text(json.dumps({
        "raw_button": 9,
        "modifiers": "PADLTRIGGER",
        "token_file": "/tmp/token",
        "stage_dir": "/tmp/stage",
        "_comment": "old notes",
    }))
    wow = legacy / "wow-dir.txt"
    wow.write_text(f"  {game}\n")
    migrated_path = tmp / "migrated" / "config.json"
    result = config.migrate([trigger, wow], path=migrated_path)
    data = json.loads(migrated_path.read_text())
    check("migration reports success", result.migrated is True)
    check("migration names the source", result.source and str(trigger) in result.source,
          str(result.source))
    check("migration writes the target", result.wrote == str(migrated_path))
    check("raw_button becomes trigger.raw_button", data["trigger"]["raw_button"] == 9)
    check("modifiers become modifier.sdl_axis",
          data["modifier"]["sdl_axis"] == "PADLTRIGGER")
    check("token_file becomes speech.token_file",
          data["speech"]["token_file"] == "/tmp/token")
    check("stage_dir becomes speech.stage_dir", data["speech"]["stage_dir"] == "/tmp/stage")
    check("wow-dir becomes game_dir", data["game_dir"] == str(game))
    check("_comment is dropped with a reason",
          any(item.startswith("_comment:") for item in result.dropped))
    check("migrated config is mode 0600",
          stat.S_IMODE(migrated_path.stat().st_mode) == 0o600)
    check("migration is idempotent",
          config.migrate([trigger, wow], path=migrated_path).migrated is False)

    first = legacy / "config.json"
    first.write_text(json.dumps({"schema": 1, "trigger": {"raw_button": 7}}))
    conflict_path = tmp / "conflict" / "config.json"
    conflicted = config.migrate([first, trigger], path=conflict_path)
    conflict_data = json.loads(conflict_path.read_text())
    check("first legacy source wins a conflict",
          conflict_data["trigger"]["raw_button"] == 7)
    check("the conflicting source is named in dropped",
          any("trigger.raw_button" in item and str(trigger) in item
              for item in conflicted.dropped), str(conflicted.dropped))

    first_speech = tmp / "first-speech" / "config.json"
    first_speech.parent.mkdir()
    first_speech.write_text(json.dumps({"schema": 1,
                                        "speech": {"token_file": "/tmp/tok"}}))
    second = tmp / "second-legacy" / "config.json"
    second.parent.mkdir()
    second.write_text(json.dumps({"schema": 1, "speech": {"language": "fr"}}))
    merged_path = tmp / "merged" / "config.json"
    config.migrate([first_speech, second], path=merged_path)
    merged_data = json.loads(merged_path.read_text())
    check("nested keys from two legacy files merge without nesting",
          merged_data["speech"]["token_file"] == "/tmp/tok"
          and merged_data["speech"]["language"] == "fr",
          json.dumps(merged_data))
    check("the merged speech section has no nested speech key",
          "speech" not in merged_data["speech"])

    corrupt = legacy / "corrupt.json"
    corrupt.write_text("{not json")
    corrupt_path = tmp / "corrupt" / "config.json"
    corrupt_result = config.migrate([corrupt, trigger], path=corrupt_path)
    check("a corrupt legacy file is skipped, not fatal", corrupt_path.is_file())
    check("the corrupt source is recorded",
          any(str(corrupt) in item for item in corrupt_result.dropped))
    check("the other source still migrates",
          json.loads(corrupt_path.read_text())["trigger"]["raw_button"] == 9)

    absent_legacy = tmp / "absent-legacy"
    absent_legacy.mkdir()
    absent_wow = absent_legacy / "wow-dir.txt"
    absent_wow.write_text(str(tmp / "does-not-exist"))
    absent_path = tmp / "absent" / "config.json"
    absent_result = config.migrate([absent_wow], path=absent_path)
    check("a nonexistent wow-dir is not written", not absent_path.exists())
    check("a nonexistent wow-dir is explained",
          any("does not exist" in item for item in absent_result.dropped))

    trigger_only = tmp / "trigger-only" / "config.json"
    config.migrate([trigger], path=trigger_only)
    check("trigger.json migrates on its own",
          json.loads(trigger_only.read_text())["trigger"]["raw_button"] == 9)
    wow_only = tmp / "wow-only" / "config.json"
    config.migrate([wow], path=wow_only)
    check("wow-dir.txt migrates on its own",
          json.loads(wow_only.read_text())["game_dir"] == str(game))
    padded = legacy / "padded-wow-dir.txt"
    padded.write_text(f"\n\n   {game}   \n\n")
    padded_out = tmp / "padded" / "config.json"
    result = config.migrate([padded], path=padded_out)
    check("a wow-dir with blank lines above it still migrates",
          padded_out.exists() and json.loads(padded_out.read_text())["game_dir"] == str(game))
    check("and it is not reported as dropped", not any("padded" in d for d in result.dropped))
    config_only_legacy = tmp / "config-only" / "legacy.json"
    config_only_legacy.parent.mkdir()
    config_only_legacy.write_text(json.dumps({"schema": 1, "audio": {"min_rms": 0.02}}))
    config_only = tmp / "config-only" / "out" / "config.json"
    config.migrate([config_only_legacy], path=config_only)
    check("config.json migrates on its own",
          json.loads(config_only.read_text())["audio"]["min_rms"] == 0.02)
finally:
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
