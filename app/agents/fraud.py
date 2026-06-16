"""
Fraud agent.

Rule-based signals only — all thresholds read from policy.fraud_thresholds:
    * same-day claim count over limit
    * monthly claim count over limit
    * high-value claim over threshold

Important behaviour (TC009): a fraud signal routes to MANUAL_REVIEW, it does
NOT auto-reject. The output must name the specific signals that fired. Fraud is
computed as a separate stage and applied by the orchestrator *after* the policy
decision, so it can upgrade an APPROVED/PARTIAL to MANUAL_REVIEW without losing
the underlying adjudication in the trace.
"""

from __future__ import annotations

import time
from datetime import datetime

from ..contracts import (
    ClaimResult,
    ClaimSubmission,
    Decision,
    ReasonCode,
    StageName,
    StageStatus,
    TraceEntry,
)
from .. policy import Policy


def _same_month(a: str, b: str) -> bool:
    try:
        da, db = datetime.strptime(a, "%Y-%m-%d"), datetime.strptime(b, "%Y-%m-%d")
        return (da.year, da.month) == (db.year, db.month)
    except ValueError:
        return False


def run_fraud_check(
    sub: ClaimSubmission, policy: Policy, result: ClaimResult
) -> None:
    """Compute fraud signals, record a trace entry, and upgrade the decision to
    MANUAL_REVIEW if any blocking signal fired."""
    t0 = time.perf_counter()
    th = policy.fraud_thresholds
    same_day_limit = int(th.get("same_day_claims_limit", 99))
    monthly_limit = int(th.get("monthly_claims_limit", 99))
    high_value = float(th.get("high_value_claim_threshold", 1e12))

    history = sub.claims_history
    same_day = [h for h in history if h.date == sub.treatment_date]
    same_month = [h for h in history if _same_month(h.date, sub.treatment_date)]

    # +1 for the current claim being adjudicated.
    same_day_count = len(same_day) + 1
    monthly_count = len(same_month) + 1

    signals: list[str] = []
    codes: list[ReasonCode] = []

    if same_day_count > same_day_limit:
        signals.append(
            f"{same_day_count} claims on {sub.treatment_date} "
            f"(limit {same_day_limit}) — providers: "
            f"{', '.join(h.provider for h in same_day) or 'n/a'}"
        )
        codes.append(ReasonCode.SAME_DAY_LIMIT)

    if monthly_count > monthly_limit:
        signals.append(f"{monthly_count} claims this month (limit {monthly_limit})")
        codes.append(ReasonCode.MONTHLY_LIMIT)

    if sub.claimed_amount > high_value:
        signals.append(
            f"claimed ₹{sub.claimed_amount:.0f} exceeds high-value threshold ₹{high_value:.0f}"
        )
        codes.append(ReasonCode.HIGH_VALUE_CLAIM)

    fired = bool(signals)
    result.add(TraceEntry(
        stage=StageName.FRAUD_CHECK,
        status=StageStatus.FLAGGED if fired else StageStatus.PASSED,
        summary=(
            "Fraud signals detected: " + "; ".join(signals)
            if fired else "No fraud signals; within all claim-frequency and value thresholds"
        ),
        reason_codes=codes,
        details={
            "same_day_count": same_day_count, "same_day_limit": same_day_limit,
            "monthly_count": monthly_count, "monthly_limit": monthly_limit,
            "claimed_amount": sub.claimed_amount, "high_value_threshold": high_value,
            "signals": signals,
        },
        confidence_delta=0.0,
        duration_ms=int((time.perf_counter() - t0) * 1000),
    ))

    if fired:
        # Preserve any computed approved_amount in the trace, but route to review.
        result.decision = Decision.MANUAL_REVIEW
        result.reason_codes.extend(codes)
        result.manual_review_recommended = True
        result.member_message = (
            "This claim has been routed for manual review due to an unusual pattern: "
            + "; ".join(signals) + ". A claims specialist will review it shortly."
        )
