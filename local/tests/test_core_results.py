#!/usr/bin/env python3
"""Leg/Report serialisation and the one overall-status rule."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak.core.results import FAIL, PASS, UNKNOWN, Leg, Report  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


def leg(leg_id, status):
    return Leg(leg_id, leg_id.title(), status, f"{leg_id} sentence.")


check("status constants are exact", (PASS, FAIL, UNKNOWN) == ("pass", "fail", "unknown"))
check("a leg serialises its stable fields",
      leg("session", PASS).to_dict() == {
          "id": "session", "title": "Session", "status": "pass",
          "message": "session sentence.", "detail": {}, "fix": None})
detail = {"nested": {"ok": True}, "items": [1, 2, 3]}
check("leg detail round-trips through JSON",
      json.loads(json.dumps(leg("pad", PASS).__class__(
          "pad", "Controller", PASS, "One sentence.", detail).to_dict()))["detail"] == detail)
check("detail defaults are not shared", leg("a", PASS).detail is not leg("b", PASS).detail)

all_pass = Report([leg("a", PASS), leg("b", PASS)], "2026-01-01T00:00:00Z")
check("all pass means pass", all_pass.overall == PASS)
any_fail = Report([leg("a", PASS), leg("b", FAIL), leg("c", UNKNOWN)],
                  "2026-01-01T00:00:00Z")
check("fail outranks unknown", any_fail.overall == FAIL)
any_unknown = Report([leg("a", PASS), leg("c", UNKNOWN)], "2026-01-01T00:00:00Z")
check("unknown with no fail means unknown", any_unknown.overall == UNKNOWN)
explicit = Report([leg("a", PASS)], "2026-01-01T00:00:00Z", overall=FAIL)
check("an explicit overall is preserved", explicit.overall == FAIL)

payload = any_fail.to_dict()
check("report schema is 1", payload["schema"] == 1)
check("report keeps checked_at", payload["checked_at"] == "2026-01-01T00:00:00Z")
check("report serialises every leg", len(payload["legs"]) == 3)
check("report can look a leg up by id", any_fail.leg("b").status == FAIL)
check("missing leg is None", any_fail.leg("nope") is None)
check("serialised report is JSON-safe", isinstance(json.dumps(payload), str))

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
