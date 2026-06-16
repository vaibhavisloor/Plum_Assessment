"""
Eval harness — runs all 12 fixtures through the pipeline and checks each
against its expected outcome. Produces deliverable #4 (the eval report).

Usage:
    python -m tests.run_eval            # human-readable report
    python -m tests.run_eval --json     # machine-readable, for the architecture doc
"""

from __future__ import annotations

import argparse
import json
import sys

from app.contracts import ClaimSubmission, Decision
from app.orchestrator import process_claim
from app.policy import load_policy, load_test_cases


def _expected_decision(expected: dict):
    d = expected.get("decision", "MISSING")
    if d is None:
        return None  # halts at gate, no decision
    return d


def _check_case(case: dict) -> dict:
    sub = ClaimSubmission.model_validate(case["input"])
    policy = load_policy(sub.policy_id)
    result = process_claim(sub, policy)

    expected = case["expected"]
    exp_decision = _expected_decision(expected)
    got_decision = result.decision.value if result.decision else None

    checks: list[tuple[str, bool]] = []

    # 1. decision matches
    decision_ok = (got_decision == exp_decision)
    checks.append((f"decision == {exp_decision}", decision_ok))

    # 2. approved amount (when specified)
    if "approved_amount" in expected:
        amt_ok = abs(result.approved_amount - expected["approved_amount"]) < 1.0
        checks.append((f"approved_amount == {expected['approved_amount']}", amt_ok))

    # 3. confidence band (when specified)
    if isinstance(expected.get("confidence_score"), str):
        band = expected["confidence_score"]
        thresh = float(band.replace("above", "").strip())
        conf_ok = result.confidence > thresh
        checks.append((f"confidence {band} (got {result.confidence:.2f})", conf_ok))

    # 4. rejection reasons (when specified)
    if "rejection_reasons" in expected:
        got_codes = {c.value for c in result.reason_codes}
        for rc in expected["rejection_reasons"]:
            checks.append((f"reason includes {rc}", rc in got_codes))

    # 5. gate-halt cases: a specific (non-empty, non-generic) message exists
    if exp_decision is None:
        checks.append(("halted at gate", result.halted_at_gate))
        checks.append(("specific member message present",
                       len(result.member_message) > 40))

    # 6. degradation case
    if "system_must" in expected and any("component" in s.lower() for s in expected["system_must"]):
        checks.append(("degraded flag set", result.degraded))
        checks.append(("manual review recommended", result.manual_review_recommended))

    passed = all(ok for _, ok in checks)
    return {
        "case_id": case["case_id"],
        "case_name": case["case_name"],
        "expected_decision": exp_decision,
        "got_decision": got_decision,
        "approved_amount": result.approved_amount,
        "confidence": round(result.confidence, 3),
        "member_message": result.member_message,
        "checks": checks,
        "passed": passed,
        "result": result,
    }


def main(as_json: bool = False) -> int:
    cases = load_test_cases()
    outcomes = [_check_case(c) for c in cases]
    n_pass = sum(1 for o in outcomes if o["passed"])

    if as_json:
        slim = []
        for o in outcomes:
            r = o["result"]
            slim.append({
                "case_id": o["case_id"], "passed": o["passed"],
                "expected_decision": o["expected_decision"], "got_decision": o["got_decision"],
                "approved_amount": o["approved_amount"], "confidence": o["confidence"],
                "member_message": o["member_message"],
                "trace": [t.model_dump(mode="json") for t in r.trace],
            })
        print(json.dumps({"summary": f"{n_pass}/{len(cases)} passed", "cases": slim}, indent=2))
        return 0 if n_pass == len(cases) else 1

    # human-readable
    for o in outcomes:
        mark = "PASS" if o["passed"] else "FAIL"
        print(f"\n{'='*78}\n[{mark}] {o['case_id']} — {o['case_name']}")
        print(f"  expected: {o['expected_decision']}   got: {o['got_decision']}"
              f"   amount: ₹{o['approved_amount']:.0f}   confidence: {o['confidence']}")
        for label, ok in o["checks"]:
            print(f"    {'✓' if ok else '✗'} {label}")
        print(f"  message: {o['member_message'][:200]}")
        print("  trace:")
        for t in o["result"].trace:
            print(f"    · [{t.stage.value:>22}] {t.status.value:<9} {t.summary}")

    print(f"\n{'='*78}\nSUMMARY: {n_pass}/{len(cases)} cases passed\n")
    return 0 if n_pass == len(cases) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    sys.exit(main(as_json=args.json))
