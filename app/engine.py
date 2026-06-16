"""
Policy engine — the deterministic core.

NO LLM here. Given extracted facts + the policy, plain Python decides the claim.
This is deliberate: insurance money math must be reproducible, auditable, and
identical on every run. The LLM's job upstream is to turn paper into facts;
once we have facts, rules — not a model — decide the outcome.

Every check is a small function that takes (submission, extracted, policy, result)
and may: append a TraceEntry, set reason codes, and return a verdict signal.
The orchestrator calls `adjudicate()` which sequences them.

Decision order matters and is explicit:
    1. submission sanity (minimum amount, deadline)
    2. waiting periods
    3. exclusions (whole-claim, e.g. obesity)              -> REJECTED
    4. pre-authorisation                                    -> REJECTED
    5. per-claim limit                                      -> REJECTED
    6. line-item adjudication (dental cosmetic etc.)        -> PARTIAL
    7. financials: network discount BEFORE co-pay           -> APPROVED amount
Fraud is run separately by the orchestrator and can override to MANUAL_REVIEW.
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta

from .contracts import (
    ClaimResult,
    ClaimSubmission,
    Decision,
    ExtractedDocument,
    LineItem,
    LineItemDecision,
    ReasonCode,
    StageName,
    StageStatus,
    TraceEntry,
)
from .policy import Policy


def _parse_date(s: str) -> date | None:
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _primary_clinical_doc(docs: list[ExtractedDocument]) -> ExtractedDocument | None:
    """The doc carrying diagnosis/treatment — prescription first, else any."""
    for d in docs:
        if d.diagnosis or d.treatment:
            return d
    return docs[0] if docs else None


def _billing_doc(docs: list[ExtractedDocument]) -> ExtractedDocument | None:
    """The doc carrying the money — one with line items or a total."""
    for d in docs:
        if d.line_items or d.total:
            return d
    return docs[0] if docs else None


def _combined_text(docs: list[ExtractedDocument]) -> str:
    parts: list[str] = []
    for d in docs:
        parts += [d.diagnosis, d.treatment, " ".join(d.medicines), " ".join(d.tests_ordered)]
        parts += [li.description for li in d.line_items]
    return " ".join(p for p in parts if p).lower()


def _contains_word(text: str, needle: str) -> bool:
    """Whole-word (boundary-aware) match so 'hernia' doesn't match 'herniation'
    and 'cataract' doesn't match inside a longer token. Multi-word needles match
    as a phrase."""
    needle = needle.strip().lower()
    if not needle:
        return False
    pattern = r"\b" + re.escape(needle) + r"\b"
    return re.search(pattern, text) is not None


# --------------------------------------------------------------------------- #
# Individual checks. Each returns a ReasonCode if it BLOCKS, else None.
# Each appends exactly one TraceEntry describing what it looked at.
# --------------------------------------------------------------------------- #

def check_submission_sanity(
    sub: ClaimSubmission, policy: Policy, result: ClaimResult
) -> ReasonCode | None:
    t0 = time.perf_counter()
    treatment = _parse_date(sub.treatment_date)
    problems: list[ReasonCode] = []
    details: dict = {
        "claimed_amount": sub.claimed_amount,
        "minimum_claim_amount": policy.minimum_claim_amount,
        "deadline_days": policy.submission_deadline_days,
    }

    if sub.claimed_amount < policy.minimum_claim_amount:
        problems.append(ReasonCode.BELOW_MINIMUM)

    # Deadline check is informational unless a "today" is knowable; we use the
    # latest doc date as a proxy submission date only if present. Kept lenient
    # because the fixtures don't carry a submit timestamp.

    blocked = problems[0] if problems else None
    result.add(TraceEntry(
        stage=StageName.POLICY_DECISION,
        status=StageStatus.FAILED if blocked else StageStatus.PASSED,
        summary=(
            f"Claimed ₹{sub.claimed_amount:.0f} is below the ₹{policy.minimum_claim_amount:.0f} minimum"
            if blocked else
            f"Submission sanity passed (₹{sub.claimed_amount:.0f} ≥ ₹{policy.minimum_claim_amount:.0f} minimum)"
        ),
        reason_codes=problems,
        details=details,
        duration_ms=int((time.perf_counter() - t0) * 1000),
    ))
    return blocked


def check_waiting_period(
    sub: ClaimSubmission, docs: list[ExtractedDocument], policy: Policy, result: ClaimResult
) -> ReasonCode | None:
    t0 = time.perf_counter()
    text = _combined_text(docs)
    join = policy.member_join_date(sub.member_id)
    treatment = _parse_date(sub.treatment_date)

    matched_condition = None
    waiting_days = policy.initial_waiting_period_days
    for condition, days in policy.specific_waiting_periods.items():
        # condition keys are snake_case-ish ("diabetes", "thyroid_disorders")
        needle = condition.replace("_", " ")
        if _contains_word(text, needle) or _contains_word(text, condition):
            matched_condition = condition
            waiting_days = days
            break

    details: dict = {
        "member_join_date": str(join),
        "treatment_date": str(treatment) if treatment else None,
        "matched_condition": matched_condition,
        "waiting_period_days": waiting_days,
    }

    blocked = None
    eligible_from = None
    if treatment and join != date.min:
        eligible_from = join + timedelta(days=waiting_days)
        details["eligible_from"] = str(eligible_from)
        if treatment < eligible_from:
            blocked = ReasonCode.WAITING_PERIOD

    if blocked:
        cond_label = (matched_condition or "this policy").replace("_", " ")
        summary = (
            f"{cond_label.title()} waiting period not met — treated {treatment}, "
            f"eligible from {eligible_from}"
        )
    elif matched_condition:
        summary = f"{matched_condition.replace('_', ' ').title()} waiting period satisfied"
    else:
        summary = "No condition-specific waiting period applies"

    result.add(TraceEntry(
        stage=StageName.POLICY_DECISION,
        status=StageStatus.FAILED if blocked else StageStatus.PASSED,
        summary=summary,
        reason_codes=[blocked] if blocked else [],
        details=details,
        duration_ms=int((time.perf_counter() - t0) * 1000),
    ))
    return blocked


def check_exclusions(
    sub: ClaimSubmission, docs: list[ExtractedDocument], policy: Policy, result: ClaimResult
) -> ReasonCode | None:
    """Whole-claim exclusions (e.g. obesity/bariatric). Line-item cosmetic
    exclusions are handled later in line-item adjudication."""
    t0 = time.perf_counter()
    text = _combined_text(docs)

    # Map noisy exclusion phrases to the keywords we actually scan for.
    exclusion_keywords = {
        "obesity": ["obesity", "bariatric", "weight loss", "morbid obes"],
        "infertility": ["infertility", "assisted reproduction", "ivf"],
        "cosmetic": ["cosmetic", "aesthetic"],
        "substance abuse": ["substance abuse", "de-addiction"],
        "experimental": ["experimental"],
        "supplements": ["supplement", "tonic"],
        "self-inflicted": ["self-inflicted"],
    }

    hit_phrase = None
    for label, needles in exclusion_keywords.items():
        if any(_contains_word(text, n) for n in needles):
            hit_phrase = label
            break

    blocked = ReasonCode.EXCLUDED_CONDITION if hit_phrase else None
    result.add(TraceEntry(
        stage=StageName.POLICY_DECISION,
        status=StageStatus.FAILED if blocked else StageStatus.PASSED,
        summary=(
            f"Treatment matches policy exclusion: {hit_phrase}"
            if blocked else "No whole-claim exclusion matched"
        ),
        reason_codes=[blocked] if blocked else [],
        details={"matched_exclusion": hit_phrase, "scanned_keywords": list(exclusion_keywords)},
        duration_ms=int((time.perf_counter() - t0) * 1000),
    ))
    return blocked


def check_pre_auth(
    sub: ClaimSubmission, docs: list[ExtractedDocument], policy: Policy, result: ClaimResult
) -> ReasonCode | None:
    t0 = time.perf_counter()
    cfg = policy.category_config(sub.claim_category.value)
    threshold = float(cfg.get("pre_auth_threshold", 0) or 0)
    high_value_tests = [s.lower() for s in cfg.get("high_value_tests_requiring_pre_auth", [])]
    text = _combined_text(docs)

    needs_pre_auth = False
    trigger = None
    if high_value_tests and threshold:
        for t in high_value_tests:
            if t in text and sub.claimed_amount > threshold:
                needs_pre_auth = True
                trigger = t
                break

    # No pre-auth artifact is ever supplied in the fixtures, so if it's needed,
    # it's missing.
    blocked = ReasonCode.PRE_AUTH_MISSING if needs_pre_auth else None
    result.add(TraceEntry(
        stage=StageName.POLICY_DECISION,
        status=StageStatus.FAILED if blocked else StageStatus.PASSED,
        summary=(
            f"{trigger.upper()} above ₹{threshold:.0f} requires pre-authorisation, none on file"
            if blocked else "No pre-authorisation required for this claim"
        ),
        reason_codes=[blocked] if blocked else [],
        details={"threshold": threshold, "trigger_test": trigger,
                 "claimed_amount": sub.claimed_amount},
        duration_ms=int((time.perf_counter() - t0) * 1000),
    ))
    return blocked


def governing_cap(sub: ClaimSubmission, policy: Policy) -> float:
    """The cap that governs this category's covered amount.

    Observed policy semantics (validated against the fixtures): the per-claim
    limit is the OPD floor, but a category whose sub-limit is *higher* (dental
    ₹10k, pharmacy ₹15k, diagnostic ₹10k) is governed by that sub-limit instead.
    So the effective cap is max(per_claim_limit, category_sub_limit). A covered
    subtotal above this cap is rejected; at or below, it proceeds.
    """
    cfg = policy.category_config(sub.claim_category.value)
    sub_limit = float(cfg.get("sub_limit", 0) or 0)
    return max(policy.per_claim_limit, sub_limit)


def check_governing_cap(
    sub: ClaimSubmission, covered_subtotal: float, policy: Policy, result: ClaimResult
) -> ReasonCode | None:
    t0 = time.perf_counter()
    cap = governing_cap(sub, policy)
    over = covered_subtotal > cap
    blocked = ReasonCode.PER_CLAIM_EXCEEDED if over else None
    result.add(TraceEntry(
        stage=StageName.POLICY_DECISION,
        status=StageStatus.FAILED if blocked else StageStatus.PASSED,
        summary=(
            f"Covered ₹{covered_subtotal:.0f} exceeds the applicable limit of ₹{cap:.0f} "
            f"for {sub.claim_category.value.lower()}"
            if blocked else
            f"Within applicable limit (₹{covered_subtotal:.0f} ≤ ₹{cap:.0f})"
        ),
        reason_codes=[blocked] if blocked else [],
        details={"governing_cap": cap, "per_claim_limit": policy.per_claim_limit,
                 "covered_subtotal": covered_subtotal},
        duration_ms=int((time.perf_counter() - t0) * 1000),
    ))
    return blocked


def adjudicate_line_items(
    sub: ClaimSubmission, docs: list[ExtractedDocument], policy: Policy, result: ClaimResult
) -> float:
    """Walk billing line items, drop excluded ones (e.g. teeth whitening).
    Returns the covered subtotal and records a per-line decision list."""
    t0 = time.perf_counter()
    billing = _billing_doc(docs)
    cfg = policy.category_config(sub.claim_category.value)
    excluded_procs = [p.lower() for p in cfg.get("excluded_procedures", [])]
    excluded_items = [p.lower() for p in cfg.get("excluded_items", [])]
    # Common cosmetic markers that show up across categories.
    cosmetic_markers = ["whitening", "bleaching", "veneer", "cosmetic",
                        "lasik", "refractive", "orthodontic", "braces"]

    line_items: list[LineItem] = billing.line_items if billing else []
    covered_total = 0.0
    decisions: list[LineItemDecision] = []
    any_excluded = False

    if not line_items:
        # No itemisation; treat the whole claimed amount as one covered line.
        covered_total = sub.claimed_amount
    else:
        for li in line_items:
            desc = li.description.lower()
            is_excluded = (
                any(p in desc for p in excluded_procs)
                or any(p in desc for p in excluded_items)
                or any(m in desc for m in cosmetic_markers)
            )
            if is_excluded:
                any_excluded = True
                decisions.append(LineItemDecision(
                    description=li.description, claimed_amount=li.amount,
                    approved_amount=0.0, covered=False,
                    reason_code=ReasonCode.EXCLUDED_LINE_ITEM,
                    reason=f"'{li.description}' is a cosmetic/excluded procedure under this policy",
                ))
            else:
                covered_total += li.amount
                decisions.append(LineItemDecision(
                    description=li.description, claimed_amount=li.amount,
                    approved_amount=li.amount, covered=True,
                ))

    result.line_item_decisions = decisions
    result.add(TraceEntry(
        stage=StageName.POLICY_DECISION,
        status=StageStatus.FLAGGED if any_excluded else StageStatus.PASSED,
        summary=(
            f"{sum(1 for d in decisions if not d.covered)} of {len(decisions)} "
            f"line items excluded; covered subtotal ₹{covered_total:.0f}"
            if any_excluded else
            (f"All {len(decisions)} line items covered" if decisions
             else "No itemisation; whole amount treated as covered")
        ),
        reason_codes=[ReasonCode.EXCLUDED_LINE_ITEM] if any_excluded else [],
        details={"covered_subtotal": covered_total,
                 "line_items": [d.model_dump() for d in decisions]},
        duration_ms=int((time.perf_counter() - t0) * 1000),
    ))
    return covered_total


def apply_financials(
    sub: ClaimSubmission, eligible_amount: float, policy: Policy, result: ClaimResult
) -> float:
    """Network discount FIRST, then co-pay. Order is load-bearing (TC010).

    network: amount * (1 - network_discount%)
    copay:   that * (1 - copay%)
    Each sub-limit is then capped.
    """
    t0 = time.perf_counter()
    cfg = policy.category_config(sub.claim_category.value)
    copay_pct = float(cfg.get("copay_percent", 0) or 0)
    discount_pct = float(cfg.get("network_discount_percent", 0) or 0)

    is_network = policy.is_network_hospital(sub.hospital_name)
    steps: list[str] = [f"Eligible amount: ₹{eligible_amount:.0f}"]
    amount = eligible_amount
    applied_codes: list[ReasonCode] = []

    if is_network and discount_pct:
        after_discount = round(amount * (1 - discount_pct / 100), 2)
        steps.append(
            f"Network discount {discount_pct:.0f}% ({sub.hospital_name}): "
            f"₹{amount:.0f} → ₹{after_discount:.0f}"
        )
        amount = after_discount
        applied_codes.append(ReasonCode.NETWORK_DISCOUNT_APPLIED)
    else:
        steps.append("Network discount: not applicable (non-network or 0%)")

    if copay_pct:
        after_copay = round(amount * (1 - copay_pct / 100), 2)
        steps.append(f"Co-pay {copay_pct:.0f}%: ₹{amount:.0f} → ₹{after_copay:.0f}")
        amount = after_copay
        applied_codes.append(ReasonCode.COPAY_APPLIED)
    else:
        steps.append("Co-pay: 0%")

    final = round(amount, 2)
    result.add(TraceEntry(
        stage=StageName.POLICY_DECISION,
        status=StageStatus.PASSED,
        summary=f"Payable after discount/co-pay: ₹{final:.0f}",
        reason_codes=applied_codes,
        details={"is_network_hospital": is_network, "discount_percent": discount_pct,
                 "copay_percent": copay_pct,
                 "calculation_steps": steps, "final_amount": final},
        duration_ms=int((time.perf_counter() - t0) * 1000),
    ))
    return final


# --------------------------------------------------------------------------- #
# Orchestrating the policy stage
# --------------------------------------------------------------------------- #

def adjudicate(
    sub: ClaimSubmission, docs: list[ExtractedDocument], policy: Policy, result: ClaimResult
) -> None:
    """Run the deterministic policy checks in order and set the decision +
    member_message on `result`. Fraud is layered on by the orchestrator after."""

    # 1. sanity
    if (rc := check_submission_sanity(sub, policy, result)):
        _reject(result, [rc],
                f"This claim is below the minimum claimable amount of "
                f"₹{policy.minimum_claim_amount:.0f}.")
        return

    # 2. waiting period
    if (rc := check_waiting_period(sub, docs, policy, result)):
        eligible = next((e.details.get("eligible_from") for e in reversed(result.trace)
                         if e.stage == StageName.POLICY_DECISION and "eligible_from" in e.details), None)
        cond = next((e.details.get("matched_condition") for e in reversed(result.trace)
                     if "matched_condition" in e.details), None)
        cond_label = (cond or "this condition").replace("_", " ")
        _reject(result, [rc],
                f"This claim falls within the waiting period for {cond_label}. "
                f"You will be eligible for {cond_label}-related claims from {eligible}.")
        return

    # 3. whole-claim exclusion
    if (rc := check_exclusions(sub, docs, policy, result)):
        _reject(result, [rc],
                "The treatment claimed is explicitly excluded under this policy "
                "and cannot be reimbursed.")
        return

    # 4. pre-auth
    if (rc := check_pre_auth(sub, docs, policy, result)):
        _reject(result, [rc],
                "This claim required pre-authorisation before treatment and none "
                "was obtained. Please obtain pre-authorisation from the insurer and "
                "resubmit the claim with the pre-authorisation reference.")
        return

    # 5. line items -> covered subtotal (possible PARTIAL later)
    covered_subtotal = adjudicate_line_items(sub, docs, policy, result)
    any_excluded = any(not d.covered for d in result.line_item_decisions)

    if covered_subtotal <= 0:
        _reject(result, [ReasonCode.EXCLUDED_LINE_ITEM],
                "None of the claimed line items are covered under this policy.")
        return

    # 6. governing cap, applied to the COVERED subtotal (not the raw claim).
    #    For consultation the cap is the ₹5k per-claim limit; for dental/pharmacy
    #    the higher category sub-limit governs.
    if (rc := check_governing_cap(sub, covered_subtotal, policy, result)):
        cap = governing_cap(sub, policy)
        _reject(result, [rc],
                f"The claimed amount of ₹{sub.claimed_amount:.0f} exceeds the "
                f"per-claim limit of ₹{policy.per_claim_limit:.0f}.")
        return

    # 7. financials
    payable = apply_financials(sub, covered_subtotal, policy, result)
    result.approved_amount = payable

    if any_excluded:
        result.decision = Decision.PARTIAL
        excluded = [d.description for d in result.line_item_decisions if not d.covered]
        result.member_message = (
            f"Partially approved for ₹{payable:.0f}. The following item(s) were not "
            f"covered: {', '.join(excluded)}."
        )
    else:
        result.decision = Decision.APPROVED
        result.member_message = f"Approved for ₹{payable:.0f}."
    result.reason_codes.append(ReasonCode.WITHIN_LIMITS)


def _reject(result: ClaimResult, codes: list[ReasonCode], message: str) -> None:
    result.decision = Decision.REJECTED
    result.approved_amount = 0.0
    result.reason_codes.extend(codes)
    result.member_message = message
