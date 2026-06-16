"""
Document verification agent — the early gate.

Runs BEFORE any extraction or decision. Three jobs, each producing a specific,
actionable member message when it fails (the assignment is emphatic that generic
errors are unacceptable):

    TC001  wrong / missing document type   -> name what was uploaded AND what's needed
    TC002  unreadable document             -> name the specific doc to re-upload
    TC003  patient mismatch across docs    -> name the conflicting names

In production the per-document `actual_type`, `quality`, and `patient_name`
would come from a vision-LLM classification pass. Here we read them from the
fixture fields (actual_type / quality / patient_name_on_doc) and, when a real
image + extraction is available, from the extracted fields. The verification
LOGIC is identical either way — only the source of the signals differs.
"""

from __future__ import annotations

import time
from collections import Counter

from ..contracts import (
    ClaimResult,
    ClaimSubmission,
    DocumentType,
    InputDocument,
    ReasonCode,
    StageName,
    StageStatus,
    TraceEntry,
)
from ..policy import Policy

# Human-readable doc names for member-facing messages.
_DOC_LABEL = {
    DocumentType.PRESCRIPTION: "a doctor's prescription",
    DocumentType.HOSPITAL_BILL: "a hospital bill",
    DocumentType.PHARMACY_BILL: "a pharmacy bill",
    DocumentType.LAB_REPORT: "a lab report",
    DocumentType.DIAGNOSTIC_REPORT: "a diagnostic report",
    DocumentType.DENTAL_REPORT: "a dental report",
    DocumentType.DISCHARGE_SUMMARY: "a discharge summary",
    DocumentType.UNKNOWN: "an unrecognised document",
}


def _label(dt: DocumentType) -> str:
    return _DOC_LABEL.get(dt, dt.value)


def _doc_patient_name(doc: InputDocument) -> str:
    """Best available patient name for a doc: fixture hint, else extracted content."""
    if doc.patient_name_on_doc:
        return doc.patient_name_on_doc.strip()
    return str(doc.content.get("patient_name", "")).strip()


def _names_conflict(a: str, b: str) -> bool:
    """Loose name comparison — case-insensitive, ignores extra whitespace.
    Conservative: only flags a conflict when both names are present and clearly
    different, to avoid false stops on blank fields."""
    a, b = a.lower().split(), b.lower().split()
    if not a or not b:
        return False
    # Treat as same person if first tokens match (handles 'Rajesh' vs 'Rajesh Kumar').
    return a[0] != b[0]


def verify_documents(
    sub: ClaimSubmission, policy: Policy, result: ClaimResult,
    extracted: list | None = None,
) -> bool:
    """Run the gate. Returns True if the claim may proceed, False if halted.
    On halt, sets result.halted_at_gate and a specific member_message.

    Two modes, same logic:
      * `extracted` is None  -> fixture mode: read document type / readability /
        patient name from the fixture fields on each InputDocument.
      * `extracted` provided  -> real-upload mode: Gemini has already read each
        image, so read the same signals from the ExtractedDocument instead. The
        document the user uploaded is classified by the model, its readability is
        the model's `unreadable` flag, and the patient name is what the model read.

    The checks below are identical in both modes — only the *source* of the
    signal differs. This is the production/fixture parity the architecture relies on.
    """
    t0 = time.perf_counter()
    reqs = policy.document_requirements(sub.claim_category.value)
    required = [DocumentType(t) for t in reqs.get("required", [])]

    # Resolve per-document signals from extraction when available, else fixtures.
    using_extraction = extracted is not None
    if using_extraction:
        present = [e.document_type for e in extracted]
        readability = [(sub.documents[i].file_name, e.document_type, e.unreadable)
                       for i, e in enumerate(extracted)]
        doc_patient_names = [(sub.documents[i].file_name, e.document_type,
                              e.patient_name.strip())
                             for i, e in enumerate(extracted)]
    else:
        present = [d.actual_type for d in sub.documents]
        readability = [(d.file_name, d.actual_type,
                        d.quality.upper() == "UNREADABLE") for d in sub.documents]
        doc_patient_names = [(d.file_name, d.actual_type, _doc_patient_name(d))
                             for d in sub.documents]
    present_set = set(present)

    # ---- 1. required-type / wrong-type check ---------------------------- #
    missing = [r for r in required if r not in present_set]
    if missing:
        # Build a message that names what they sent and what's needed instead.
        sent_counts = Counter(_label(p) for p in present)
        sent_desc = ", ".join(
            f"{n}× {lbl}" if n > 1 else lbl for lbl, n in sent_counts.items()
        ) or "no documents"
        missing_desc = " and ".join(_label(m) for m in missing)

        msg = (
            f"For a {sub.claim_category.value.lower().replace('_', ' ')} claim we need "
            f"{', '.join(_label(r) for r in required)}. "
            f"You uploaded {sent_desc}. Please also upload {missing_desc}."
        )
        result.add(TraceEntry(
            stage=StageName.DOCUMENT_VERIFICATION, status=StageStatus.FAILED,
            summary=f"Missing required document(s): {missing_desc}",
            reason_codes=[ReasonCode.WRONG_DOCUMENT_TYPE, ReasonCode.MISSING_REQUIRED_DOCUMENT],
            details={"required": [r.value for r in required],
                     "uploaded": [p.value for p in present], "missing": [m.value for m in missing]},
            duration_ms=int((time.perf_counter() - t0) * 1000),
        ))
        _halt(result, msg)
        return False

    # ---- 2. readability check ------------------------------------------- #
    unreadable = [(fname, dtype) for (fname, dtype, bad) in readability if bad]
    if unreadable:
        names = ", ".join(fname or _label(dtype) for fname, dtype in unreadable)
        types = " and ".join(_label(dtype) for _, dtype in unreadable)
        msg = (
            f"We couldn't read your {types} ({names}). The image is too blurry or "
            f"low-quality to process. Please re-upload a clear photo or scan of that "
            f"document — the rest of your claim is fine."
        )
        result.add(TraceEntry(
            stage=StageName.DOCUMENT_VERIFICATION, status=StageStatus.FAILED,
            summary=f"Document unreadable: {types}",
            reason_codes=[ReasonCode.DOCUMENT_UNREADABLE],
            details={"unreadable_files": [fname for fname, _ in unreadable]},
            duration_ms=int((time.perf_counter() - t0) * 1000),
        ))
        _halt(result, msg)
        return False

    # ---- 3. patient match ---------------------------------------------- #
    # Strongest check first: every document must match the MEMBER on the claim
    # (roster lookup), not just match each other. Then a cross-document check
    # catches the case where two docs disagree but neither equals the member.
    named = [(fname, dtype, n) for (fname, dtype, n) in doc_patient_names if n]

    member = policy.member(sub.member_id)
    member_name = member.name if member else ""

    if member_name:
        for fname, dtype, n in named:
            if _names_conflict(n, member_name):
                msg = (
                    f"The name on your {_label(dtype)} ('{n}') doesn't match the "
                    f"member on this claim ({member_name}). All documents must be for "
                    f"the patient named on the policy. Please check and re-upload the "
                    f"correct document."
                )
                result.add(TraceEntry(
                    stage=StageName.DOCUMENT_VERIFICATION, status=StageStatus.FAILED,
                    summary=f"Patient '{n}' does not match member {member_name}",
                    reason_codes=[ReasonCode.PATIENT_MISMATCH],
                    details={"document_patient": n, "member_name": member_name,
                             "document": dtype.value},
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                ))
                _halt(result, msg)
                return False

    # cross-document check (covers docs disagreeing with each other)
    for i in range(len(named)):
        for j in range(i + 1, len(named)):
            (fa, da, na), (fb, db, nb) = named[i], named[j]
            if _names_conflict(na, nb):
                msg = (
                    f"The documents appear to belong to different people: "
                    f"'{na}' on {_label(da)} but '{nb}' on {_label(db)}. "
                    f"All documents in a claim must be for the same patient. "
                    f"Please check and re-upload the correct documents."
                )
                result.add(TraceEntry(
                    stage=StageName.DOCUMENT_VERIFICATION, status=StageStatus.FAILED,
                    summary=f"Patient name mismatch: '{na}' vs '{nb}'",
                    reason_codes=[ReasonCode.PATIENT_MISMATCH],
                    details={"name_a": na, "doc_a": da.value,
                             "name_b": nb, "doc_b": db.value},
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                ))
                _halt(result, msg)
                return False

    # ---- passed --------------------------------------------------------- #
    result.add(TraceEntry(
        stage=StageName.DOCUMENT_VERIFICATION, status=StageStatus.PASSED,
        summary=(
            f"All required documents present ({', '.join(_label(r) for r in required)}), "
            f"readable, and for the same patient"
        ),
        reason_codes=[],
        details={"required": [r.value for r in required],
                 "uploaded": [p.value for p in present]},
        confidence_delta=0.0,
        duration_ms=int((time.perf_counter() - t0) * 1000),
    ))
    return True


def _halt(result: ClaimResult, message: str) -> None:
    result.halted_at_gate = True
    result.decision = None
    result.member_message = message
