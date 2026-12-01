"""The structured result type every readiness leg returns."""
from __future__ import annotations

from dataclasses import dataclass, field

PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"
STATUSES = (PASS, FAIL, UNKNOWN)

#: Version of the printed report shape. Documented in docs/check-json.md; bump only with
#: a migration for every consumer (the UI, the installer, CI).
REPORT_SCHEMA = 1


@dataclass(frozen=True)
class Leg:
    id: str
    title: str
    status: str
    message: str
    detail: dict = field(default_factory=dict)
    fix: str | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "message": self.message,
            "detail": self.detail,
            "fix": self.fix,
        }


@dataclass(frozen=True)
class Report:
    legs: list[Leg]
    checked_at: str
    overall: str = ""

    def __post_init__(self) -> None:
        if self.overall not in STATUSES:
            statuses = {leg.status for leg in self.legs}
            if FAIL in statuses:
                overall = FAIL
            elif UNKNOWN in statuses:
                overall = UNKNOWN
            else:
                # An empty report means nothing was checked, which is not a pass:
                # CI must never read `legs: []` as green.
                overall = PASS if self.legs else UNKNOWN
            object.__setattr__(self, "overall", overall)

    def to_dict(self) -> dict:
        return {
            "schema": REPORT_SCHEMA,
            "checked_at": self.checked_at,
            "overall": self.overall,
            "legs": [leg.to_dict() for leg in self.legs],
        }

    def leg(self, id: str) -> Leg | None:
        for leg in self.legs:
            if leg.id == id:
                return leg
        return None
