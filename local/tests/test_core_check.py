#!/usr/bin/env python3
"""`gamepadspeak check` is headless, stable and fast enough for a terminal."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak import check as check_module  # noqa: E402
from gamepadspeak.core import readiness  # noqa: E402
from gamepadspeak.core.results import FAIL, PASS, UNKNOWN  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


tmp = Path(tempfile.mkdtemp(prefix="gps-check-"))
try:
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps({
        "schema": 1,
        "game_dir": str(tmp / "no-game"),
        "speech": {"url": "http://127.0.0.1:1"},
    }))
    environment = dict(os.environ)
    environment.pop("DISPLAY", None)
    environment.pop("WAYLAND_DISPLAY", None)
    environment["GAMEPADSPEAK_CONFIG_DIR"] = str(tmp / "config")
    environment["GAMEPADSPEAK_STATE_DIR"] = str(tmp / "state")

    command = [sys.executable, "-m", "gamepadspeak.cli", "check", "--json",
               "--config", str(cfg_path)]
    started = time.monotonic()
    proc = subprocess.run(command, cwd=ROOT, env=environment, text=True,
                          capture_output=True, timeout=25)
    elapsed = time.monotonic() - started
    check("the headless check exits with a failure", proc.returncode == 1,
                 str(proc.returncode))
    check("the headless check is well under 30 s", elapsed < 30.0,
                 f"{elapsed:.2f}s")
    check("the check writes nothing to stderr", proc.stderr == "",
                 proc.stderr[:200])

    try:
        report = json.loads(proc.stdout)
    except ValueError:
        report = None
    check("stdout is one JSON report", isinstance(report, dict))
    if isinstance(report, dict):
        check("the report has schema 1", report.get("schema") == check_module.SCHEMA,
                     str(report.get("schema")))
        check("the report has exactly the contract keys",
                     set(report) == {"schema", "checked_at", "overall", "legs"},
                     str(sorted(report)))
        check("the report names both extremes",
                      report.get("overall") == FAIL and
                      isinstance(report.get("checked_at"), str) and
                      report["checked_at"].endswith("Z"))
        legs = report.get("legs")
        check("every leg is present", isinstance(legs, list) and
                     [leg.get("id") for leg in legs] == list(readiness.LEG_IDS))
        check("every leg carries exactly the contract keys",
                     all(set(leg) == {"id", "title", "status", "message", "detail", "fix"}
                         for leg in legs or []),
                     str([sorted(set(leg)) for leg in legs or []])[:200])
        shapes = all(
            isinstance(leg.get("title"), str) and leg.get("title") and
            leg.get("status") in (PASS, FAIL, UNKNOWN) and
            isinstance(leg.get("message"), str) and leg["message"].strip() and
            "\n" not in leg["message"] and
            isinstance(leg.get("detail"), dict) and
            (leg.get("fix") is None or isinstance(leg["fix"], str))
            for leg in legs or []
        )
        check("every leg has the stable shape", shapes)
        reserialised = all(json.loads(json.dumps(leg.get("detail"))) == leg.get("detail")
                           for leg in legs or [])
        check("every leg detail round-trips as JSON", reserialised)
        statuses = {leg.get("id"): leg.get("status") for leg in legs or []}
        check("no display fails the session leg", statuses.get("session") == FAIL)
        check("no game fails the game-folder leg",
                     statuses.get("game_folder") == FAIL)
        check("round trip is always unknown",
                     statuses.get("round_trip") == UNKNOWN)
        fixes = {leg.get("id"): leg.get("fix") for leg in legs or []}
        check("a failed session leg has a fix", bool(fixes.get("session")))
        check("a failed speech leg names its stage",
                     "stage" in (next((leg for leg in legs or []
                                       if leg.get("id") == "speech"), {})
                                 .get("detail") or {}))

    table = subprocess.run([sys.executable, "-m", "gamepadspeak.cli", "check",
                            "--no-json", "--only", "session,round_trip",
                            "--config", str(cfg_path)],
                           cwd=ROOT, env=environment, text=True,
                           capture_output=True, timeout=25)
    check("the table exits with a failure", table.returncode == 1,
                 str(table.returncode))
    check("the table has a header", "LEG" in table.stdout and
                 "STATUS" in table.stdout)
    check("the table names the legs", "Session" in table.stdout and
                 "Round trip" in table.stdout)
    check("the table prints the fix", "fix session:" in table.stdout)

    unknown = subprocess.run([sys.executable, "-m", "gamepadspeak.cli", "check",
                              "--json", "--only", "round_trip",
                              "--config", str(cfg_path)],
                             cwd=ROOT, env=environment, text=True,
                             capture_output=True, timeout=25)
    check("unknown alone exits 2", unknown.returncode == 2,
                 str(unknown.returncode))

    check("all-pass maps to exit 0",
                 check_module._code({"legs": [{"status": PASS}]}) == 0)
    check("one failure maps to exit 1",
                 check_module._code({"legs": [{"status": PASS}, {"status": FAIL}]}) == 1)
    check("unknown maps to exit 2",
                 check_module._code({"legs": [{"status": UNKNOWN}]}) == 2)
    check("failure outranks unknown",
                 check_module._code({"legs": [{"status": UNKNOWN}, {"status": FAIL}]}) == 1)
    check("an empty report is not a pass",
                 check_module._code({"legs": []}) == 2)

    empty = subprocess.run([sys.executable, "-m", "gamepadspeak.cli", "check", "--json",
                            "--skip", ",".join(readiness.LEG_IDS),
                            "--config", str(cfg_path)],
                           cwd=ROOT, env=environment, text=True,
                           capture_output=True, timeout=25)
    try:
        empty_report = json.loads(empty.stdout)
    except ValueError:
        empty_report = None
    check("skipping every leg exits 2", empty.returncode == 2, str(empty.returncode))
    check("skipping every leg reports overall unknown, not pass",
                 isinstance(empty_report, dict) and empty_report.get("overall") == UNKNOWN
                 and empty_report.get("legs") == [],
                 str(empty_report and empty_report.get("overall")))

    bad = subprocess.run([sys.executable, "-m", "gamepadspeak.cli", "check", "--json",
                          "--only", "bogus,also_bogus", "--config", str(cfg_path)],
                         cwd=ROOT, env=environment, text=True,
                         capture_output=True, timeout=25)
    check("an unknown leg id is rejected, never silently dropped",
                 bad.returncode == 2 and "unknown leg id" in bad.stderr,
                 f"rc={bad.returncode} stderr={bad.stderr.strip()[:120]}")
    check("an unknown leg id prints no report",
                 bad.stdout.strip() == "", bad.stdout[:80])

    launcher = ROOT / "gamepadspeak-cli"
    check("the launcher exists and is executable",
                 launcher.is_file() and os.access(launcher, os.X_OK), str(launcher))
    if launcher.is_file():
        launched = subprocess.run([str(launcher), "check", "--json", "--only", "round_trip",
                                   "--config", str(cfg_path)],
                                  cwd=str(tmp), env=environment, text=True,
                                  capture_output=True, timeout=25)
        try:
            launched_report = json.loads(launched.stdout)
        except ValueError:
            launched_report = None
        check("the launcher runs from another directory",
                     isinstance(launched_report, dict) and
                     [leg.get("id") for leg in launched_report.get("legs", [])] ==
                     ["round_trip"], launched.stderr[:120])
        check("the launcher keeps the exit code", launched.returncode == 2,
                     str(launched.returncode))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
