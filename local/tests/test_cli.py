#!/usr/bin/env python3
"""The CLI's argument contract, with nothing started.

This exists because the first AppImage answered a bare launch with
"gamepadspeak: error: the following arguments are required: command". A double-click, a
desktop entry with no Exec arguments and someone typing the path all arrive with no
arguments; none of them should have to know a subcommand exists.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from gamepadspeak.cli import _parser, resolve_argv  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


print("== a bare invocation opens the app ==")
check("no arguments means ui --tray", resolve_argv([]) == ["ui", "--tray"], str(resolve_argv([])))

print("\n== explicit arguments are untouched ==")
for given in (["check"], ["check", "--json"], ["ui", "--port", "9000"], ["--help"], ["-h"]):
    check(f"passes through {given}", resolve_argv(given) == given, str(resolve_argv(given)))

print("\n== the resolved default is a real command, not a guess ==")
parser = _parser()
parsed = parser.parse_args(resolve_argv([]))
check("it parses", parsed.command == "ui")
check("it asks for the tray", parsed.tray is True)
check("it does not invent a port", parsed.port == 0, str(parsed.port))
check("it still opens the UI", parsed.no_open is False)

print("\n== the ui subcommand accepts the flags its backends document ==")
for flagset in (["ui", "--open"], ["ui", "--no-open"], ["ui", "--tray"],
                ["ui", "--no-tray"], ["ui", "--port", "9000"], ["ui", "--no-helper"]):
    try:
        parsed = parser.parse_args(flagset)
        check(f"parses {' '.join(flagset)}", parsed.command == "ui", str(parsed.command))
    except SystemExit:
        check(f"parses {' '.join(flagset)}", False, "argparse rejected it")

print("\n== --open is on by default and --no-open turns it off ==")
check("default opens", parser.parse_args(["ui"]).no_open is False)
check("--no-open suppresses it", parser.parse_args(["ui", "--no-open"]).no_open is True)

print("\n== the logs command exists, because finding the log is a real question ==")
logs_args = parser.parse_args(["logs"])
check("logs parses", logs_args.command == "logs")
check("it defaults to 40 lines", logs_args.lines == 40, str(logs_args.lines))
check("it does not follow by default", logs_args.follow is False)
follow = parser.parse_args(["logs", "-f", "--name", "engine.log"])
check("follow and name parse", follow.follow is True and follow.name == "engine.log")

print("\n== help and version do not require a subcommand ==")
for flag in ("--help", "-h"):
    try:
        parser.parse_args([flag])
        check(f"{flag} exits without a command error", False, "returned instead of exiting")
    except SystemExit as exc:
        check(f"{flag} exits cleanly", exc.code == 0, str(exc.code))

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
