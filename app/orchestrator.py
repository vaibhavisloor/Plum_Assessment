"""
Orchestrator — the supervisor.

Sequences the pipeline and guarantees it never crashes:

    gate  ->  extract  ->  adjudicate  ->  fraud

Rules it enforces:
  * The document gate can hard-stop the whole pipeline (TC001-003): if it halts,
    no decision is made and the specific member message is returned as-is.
  * Every downstream stage runs inside a guarded call. If a stage raises (LLM
    timeout, parse error, bad input) OR the TC011 failure flag targets it, the
    stage is recorded DEGRADED, confidence is reduced, and the pipeline CONTINUES
    with whatever it has — it does not 500.
  * Final confidence starts at a baseline and is moved only by trace entries, so
    the number is always explainable from the trace.
  * If anything degraded, manual review is recommended and the note is surfaced.
"""

from __future__ import annotations

import time
import uuid

from .agents.extraction import run_extraction
from .agents.fraud import run_fraud_check
from .agents.verification import verify_documents
from .contracts import (
    ClaimResult,
    ClaimSubmission,
    Decision,
    ExtractedDocument,
    ReasonCode,
    StageName,
    StageStatus,
    TraceEntry,
)
from .engine import adjudicate
from .policy import Policy, load_policy

BASELINE_CONFIDENCE = 0.95


class _StageFailure(Exception):
    """Raised by the failure-injection hook to simulate a component crash."""


def _guard(stage: StageName, fn, result: ClaimResult, *, inject_fail: bool):
    """Run a stage callable; on failure record DEGRADED and keep going.
    Returns (ok, value). value is None on failure."""
    t0 = time.perf_counter()
    try:
        if inject_fail:
            raise _StageFailure(f"injected failure in {stage.value}")
        return True, fn()
    except Exception as exc:  # noqa: BLE001 — degradation is the whole point
        result.degraded = True
        result.manual_review_recommended = True
        result.add(TraceEntry(
            stage=stage,
            status=StageStatus.DEGRADED,
            summary=f"{stage.value} failed and was skipped: {exc}",
            reason_codes=[ReasonCode.COMPONENT_FAILED],
            details={"error": str(exc), "error_type": type(exc).__name__},
            confidence_delta=-0.25,   # explicit, fixed penalty per degraded stage
            duration_ms=int((time.perf_counter() - t0) * 1000),
        ))
        return False, None


def process_claim(sub: ClaimSubmission, policy: Policy | None = None) -> ClaimResult:
    """Top-level entry point. Always returns a ClaimResult, never raises."""
    policy = policy or load_policy(sub.policy_id)
    result = ClaimResult(
        claim_id=f"CLM_{uuid.uuid4().hex[:8].upper()}",
        claimed_amount=sub.claimed_amount,
        confidence=BASELINE_CONFIDENCE,
    )

    # TC011 hook: which stage to fail. We target EXTRACTION since it's the
    # natural "LLM timeout" point, but the mechanism is stage-agnostic.
    fail_stage = StageName.EXTRACTION if sub.simulate_component_failure else None

    # ---- intake trace -------------------------------------------------- #
    result.add(TraceEntry(
        stage=StageName.INTAKE, status=StageStatus.PASSED,
        summary=(
            f"Received {sub.claim_category.value} claim for member {sub.member_id}, "
            f"₹{sub.claimed_amount:.0f}, {len(sub.documents)} document(s)"
        ),
        details={"member_id": sub.member_id, "category": sub.claim_category.value,
                 "claimed_amount": sub.claimed_amount,
                 "documents": [d.file_id for d in sub.documents]},
    ))

    # ---- decide flow: real uploads need extraction BEFORE the gate ----- #
    # The gate checks document type, readability, and patient name. For real
    # uploaded images those signals come from Gemini, so we must extract first.
    # For fixtures (pre-extracted `content`, or fixture type/quality fields) the
    # gate can run directly. We detect "real uploads" as any document carrying an
    # image but no pre-extracted content.
    has_images = any(d.image_b64 and not d.content for d in sub.documents)

    extracted = None
    if has_images:
        ok, extracted = _guard(
            StageName.EXTRACTION,
            lambda: run_extraction(sub.documents, result),
            result,
            inject_fail=(fail_stage == StageName.EXTRACTION),
        )
        if not ok or extracted is None:
            extracted = _fallback_extraction(sub)

    # ---- 1. document gate (can hard-stop) ------------------------------ #
    if not verify_documents(sub, policy, result, extracted=extracted):
        # Halt: no decision, specific message already set by the gate.
        return result

    # ---- 2. extraction (guarded) — only if not already done above ------ #
    if extracted is None:
        ok, extracted = _guard(
            StageName.EXTRACTION,
            lambda: run_extraction(sub.documents, result),
            result,
            inject_fail=(fail_stage == StageName.EXTRACTION),
        )
        if not ok or extracted is None:
            # Degraded: fall back to whatever pre-extracted content exists so the
            # policy stage still has something to work with.
            extracted = _fallback_extraction(sub)

    # ---- 3. policy adjudication (guarded) ------------------------------ #
    ok, _ = _guard(
        StageName.POLICY_DECISION,
        lambda: adjudicate(sub, extracted, policy, result),
        result,
        inject_fail=(fail_stage == StageName.POLICY_DECISION),
    )
    if not ok:
        # If the core engine itself degraded, we can't price the claim; send to review.
        result.decision = Decision.MANUAL_REVIEW
        result.member_message = (
            "We couldn't complete automated adjudication for this claim. "
            "It has been routed to a specialist for manual review."
        )

    # ---- 4. fraud (guarded; can upgrade to MANUAL_REVIEW) -------------- #
    _guard(
        StageName.FRAUD_CHECK,
        lambda: run_fraud_check(sub, policy, result),
        result,
        inject_fail=(fail_stage == StageName.FRAUD_CHECK),
    )

    # ---- finalise degraded note --------------------------------------- #
    if result.degraded and result.member_message and result.decision is not None:
        result.member_message += (
            " Note: part of the automated pipeline did not complete, so this "
            "decision is provisional and manual review is recommended."
        )

    return result


def _fallback_extraction(sub: ClaimSubmission) -> list[ExtractedDocument]:
    """When extraction degrades, salvage any pre-extracted content directly so
    the deterministic engine can still attempt a decision."""
    from .agents.extraction import _content_to_extracted

    out: list[ExtractedDocument] = []
    for d in sub.documents:
        if d.content:
            out.append(_content_to_extracted(d))
        else:
            out.append(ExtractedDocument(
                document_type=d.actual_type, unreadable=True, field_confidence=0.0
            ))
    return out
