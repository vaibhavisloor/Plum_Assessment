"""
Unit tests for the deterministic policy engine.

The eval harness (tests/run_eval.py) proves end-to-end behaviour against the 12
fixtures. These tests pin the *individual rules* that are easy to regress and
that caused real bugs during development:

  * discount-before-copay ordering (TC010)
  * the governing-cap = max(per_claim, category sub_limit) rule (TC006 vs TC008)
  * word-boundary matching so 'hernia' != 'herniation' (TC007)
  * line-item cosmetic exclusion producing a covered subtotal (TC006)

Run:  python -m pytest tests/ -q     (or just `pytest`)
"""

from __future__ import annotations

from app.contracts import (
    ClaimResult,
    ClaimSubmission,
    ExtractedDocument,
    LineItem,
)
from app.engine import (
    _contains_word,
    apply_financials,
    adjudicate_line_items,
    governing_cap,
)
from app.policy import load_policy

POLICY = load_policy()


def _sub(category: str, amount: float, hospital: str = "") -> ClaimSubmission:
    return ClaimSubmission(
        member_id="EMP001", policy_id="PLUM_GHI_2024",
        claim_category=category, treatment_date="2024-11-01",
        claimed_amount=amount, hospital_name=hospital,
    )


# --- word boundary --------------------------------------------------------- #

def test_contains_word_respects_boundaries():
    assert _contains_word("suspected lumbar disc herniation", "hernia") is False
    assert _contains_word("inguinal hernia repair", "hernia") is True
    assert _contains_word("type 2 diabetes mellitus", "diabetes") is True


# --- discount before copay (TC010) ---------------------------------------- #

def test_network_discount_applied_before_copay():
    sub = _sub("CONSULTATION", 4500, hospital="Apollo Hospitals")
    result = ClaimResult(confidence=0.95)
    payable = apply_financials(sub, 4500, POLICY, result)
    # 4500 -20% = 3600, then -10% copay = 3240
    assert payable == 3240.0


def test_no_discount_for_non_network():
    sub = _sub("CONSULTATION", 1500, hospital="Random Clinic")
    result = ClaimResult(confidence=0.95)
    payable = apply_financials(sub, 1500, POLICY, result)
    # no discount, only 10% copay: 1500 -> 1350
    assert payable == 1350.0


# --- governing cap (TC006 dental vs TC008 consultation) -------------------- #

def test_governing_cap_consultation_is_per_claim_limit():
    # consultation sub_limit 2000 < per_claim 5000 -> cap is 5000
    assert governing_cap(_sub("CONSULTATION", 0), POLICY) == 5000.0


def test_governing_cap_dental_is_category_sublimit():
    # dental sub_limit 10000 > per_claim 5000 -> cap is 10000
    assert governing_cap(_sub("DENTAL", 0), POLICY) == 10000.0


# --- line-item exclusion (TC006) ------------------------------------------- #

def test_cosmetic_line_item_excluded_from_subtotal():
    sub = _sub("DENTAL", 12000)
    docs = [ExtractedDocument(line_items=[
        LineItem(description="Root Canal Treatment", amount=8000),
        LineItem(description="Teeth Whitening", amount=4000),
    ])]
    result = ClaimResult(confidence=0.95)
    covered = adjudicate_line_items(sub, docs, POLICY, result)
    assert covered == 8000.0
    excluded = [d for d in result.line_item_decisions if not d.covered]
    assert len(excluded) == 1
    assert "whitening" in excluded[0].description.lower()
