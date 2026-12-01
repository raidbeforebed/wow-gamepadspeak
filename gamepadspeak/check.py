"""`gamepadspeak check`: emit the eight readiness legs without mutating anything.

The JSON this module prints is a public contract: the UI, the installer and CI all read
it. `docs/check-json.md` documents the shape and `local/tests/test_core_check.py` pins it,
so a shape change here is a shape change for every consumer and must be versioned.

Exit code is 0 only when every leg is `pass`. A `fail` gives 1, an `unknown` with no
`fail` gives 2, and an empty report (for example `--only` naming no known leg) gives 2 as
well: reporting `pass` for a check that never ran is the failure mode this command exists
to prevent.
"""
from __future__ import annotations

import json
from typing import Sequence

from .core import config, readiness
from .core.results import FAIL, PASS, REPORT_SCHEMA

#: The shape version of the printed report. Bump only with a documented migration.
SCHEMA = REPORT_SCHEMA


def _ids(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return list(value)


def unknown_ids(values) -> list:
    """Every requested id that is not one of `readiness.LEG_IDS`, in order, deduplicated."""
    seen = set()
    result = []
    for item in values:
        if item not in readiness.LEG_IDS and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def run_check(cfg=None, only=(), skip=()) -> dict:
    if cfg is None:
        try:
            cfg = config.load()
        except config.ConfigError:
            cfg = None
    report = readiness.run(cfg, only=_ids(only) or None, skip=_ids(skip))
    return report.to_dict()


def _table(report: dict) -> str:
    rows = [("LEG", "STATUS", "MESSAGE")]
    for leg in report.get("legs", []):
        rows.append((leg.get("title") or leg.get("id", ""),
                     leg.get("status", ""), leg.get("message", "")))
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    lines = []
    for index, row in enumerate(rows):
        line = "  ".join(str(value).ljust(widths[i]) for i, value in enumerate(row))
        lines.append(line.rstrip())
        if index == 0:
            lines.append("  ".join("-" * width for width in widths))
    for leg in report.get("legs", []):
        if leg.get("fix") and leg.get("status") != PASS:
            lines.append(f"  fix {leg.get('id')}: {leg.get('fix')}")
    return "\n".join(lines)


def exit_code(report: dict) -> int:
    """0 when every leg passed, 1 when any leg failed, 2 otherwise.

    2 covers both "something is unknown" and "nothing was checked", because an empty
    report is not a pass: CI must never read `legs: []` as green.
    """
    legs = report.get("legs") or []
    if not legs:
        return 2
    statuses = {leg.get("status") for leg in legs}
    if FAIL in statuses:
        return 1
    if statuses - {PASS}:
        return 2
    return 0


# Retained under the old name so existing callers keep working.
_code = exit_code


def main(argv: Sequence[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="gamepadspeak check")
    parser.add_argument("--json", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--only", default="", help="comma-separated leg ids")
    parser.add_argument("--skip", default="", help="comma-separated leg ids")
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)

    only = _ids(args.only)
    skip = _ids(args.skip)
    bad = unknown_ids(only) + unknown_ids(skip)
    if bad:
        parser.error("unknown leg id(s): " + ", ".join(sorted(set(bad)))
                     + "; known ids are " + ", ".join(readiness.LEG_IDS))

    cfg = None
    if args.config:
        try:
            cfg = config.load(args.config)
        except config.ConfigError:
            cfg = None
    report = run_check(cfg, only=only, skip=skip)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(_table(report))
    return exit_code(report)


if __name__ == "__main__":
    raise SystemExit(main())
