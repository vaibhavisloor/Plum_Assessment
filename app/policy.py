"""
Policy loader.

Wraps policy_terms.json in a small typed accessor. The whole point: every rule
the engine applies is *read from the file*, never hardcoded. If Plum changes a
sub-limit or adds an exclusion, only the JSON changes.

Also builds a member index (including dependents) for O(1) lookup.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _parse_date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


class Member:
    def __init__(self, raw: dict[str, Any]):
        self.raw = raw
        self.member_id: str = raw["member_id"]
        self.name: str = raw["name"]
        self.relationship: str = raw.get("relationship", "SELF")
        self.primary_member_id: str = raw.get("primary_member_id", "")
        # Dependents inherit the primary's join_date; the fixtures only put
        # join_date on employees, so resolve it at lookup time in Policy.
        self._join_date_raw: str = raw.get("join_date", "")

    def join_date(self, fallback: str = "") -> date:
        raw = self._join_date_raw or fallback
        return _parse_date(raw) if raw else date.min


class Policy:
    """Typed, read-only view of one policy document."""

    def __init__(self, raw: dict[str, Any]):
        self._raw = raw
        self.policy_id: str = raw["policy_id"]
        self._members: dict[str, Member] = {
            m["member_id"]: Member(m) for m in raw.get("members", [])
        }

    # -- members ---------------------------------------------------------- #
    def member(self, member_id: str) -> Member | None:
        return self._members.get(member_id)

    def member_join_date(self, member_id: str) -> date:
        """Join date for a member; dependents fall back to their primary's."""
        m = self._members.get(member_id)
        if m is None:
            return date.min
        if m._join_date_raw:
            return _parse_date(m._join_date_raw)
        if m.primary_member_id:
            primary = self._members.get(m.primary_member_id)
            if primary and primary._join_date_raw:
                return _parse_date(primary._join_date_raw)
        return date.min

    # -- category config -------------------------------------------------- #
    def category_config(self, category: str) -> dict[str, Any]:
        """opd_categories entry for a claim category (case-insensitive)."""
        return self._raw.get("opd_categories", {}).get(category.lower(), {})

    def document_requirements(self, category: str) -> dict[str, list[str]]:
        return self._raw.get("document_requirements", {}).get(category.upper(), {})

    # -- limits & rules --------------------------------------------------- #
    @property
    def per_claim_limit(self) -> float:
        return float(self._raw["coverage"]["per_claim_limit"])

    @property
    def annual_opd_limit(self) -> float:
        return float(self._raw["coverage"]["annual_opd_limit"])

    @property
    def minimum_claim_amount(self) -> float:
        return float(self._raw["submission_rules"]["minimum_claim_amount"])

    @property
    def submission_deadline_days(self) -> int:
        return int(self._raw["submission_rules"]["deadline_days_from_treatment"])

    @property
    def initial_waiting_period_days(self) -> int:
        return int(self._raw["waiting_periods"]["initial_waiting_period_days"])

    @property
    def specific_waiting_periods(self) -> dict[str, int]:
        return self._raw["waiting_periods"]["specific_conditions"]

    @property
    def general_exclusions(self) -> list[str]:
        return self._raw["exclusions"]["conditions"]

    @property
    def network_hospitals(self) -> list[str]:
        return self._raw["network_hospitals"]

    @property
    def fraud_thresholds(self) -> dict[str, Any]:
        return self._raw["fraud_thresholds"]

    @property
    def pre_auth_validity_days(self) -> int:
        return int(self._raw["pre_authorization"]["validity_days"])

    def is_network_hospital(self, name: str) -> bool:
        if not name:
            return False
        n = name.strip().lower()
        return any(n == h.lower() or h.lower() in n for h in self.network_hospitals)


@lru_cache(maxsize=4)
def load_policy(policy_id: str = "PLUM_GHI_2024") -> Policy:
    path = _DATA_DIR / "policy_terms.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    return Policy(raw)


def load_test_cases() -> list[dict[str, Any]]:
    path = _DATA_DIR / "test_cases.json"
    return json.loads(path.read_text(encoding="utf-8"))["test_cases"]
