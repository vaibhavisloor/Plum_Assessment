"""
Core data contracts for the claims processing pipeline.

These models ARE the component contracts (deliverable #3). Every stage of the
pipeline accepts and produces instances of these types, so the schema here is
the single source of truth for what flows between components.

Design note on Gemini structured output:
    The Gemini 2.5 structured-output API does NOT support Union / Optional types
    in a response_schema. So the *extraction* schema (ExtractedDocument and its
    children) deliberately avoids Optional[...] — every field has a concrete type
    with a default. Internal models that never touch Gemini (Decision, Trace, etc.)
    use normal typing freely.
"""

from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


# --------------------------------------------------------------------------- #
# Enums — the closed vocabularies the system reasons over
# --------------------------------------------------------------------------- #

class ClaimCategory(str, Enum):
    CONSULTATION = "CONSULTATION"
    DIAGNOSTIC = "DIAGNOSTIC"
    PHARMACY = "PHARMACY"
    DENTAL = "DENTAL"
    VISION = "VISION"
    ALTERNATIVE_MEDICINE = "ALTERNATIVE_MEDICINE"


class DocumentType(str, Enum):
    PRESCRIPTION = "PRESCRIPTION"
    HOSPITAL_BILL = "HOSPITAL_BILL"
    PHARMACY_BILL = "PHARMACY_BILL"
    LAB_REPORT = "LAB_REPORT"
    DIAGNOSTIC_REPORT = "DIAGNOSTIC_REPORT"
    DENTAL_REPORT = "DENTAL_REPORT"
    DISCHARGE_SUMMARY = "DISCHARGE_SUMMARY"
    UNKNOWN = "UNKNOWN"


class Decision(str, Enum):
    APPROVED = "APPROVED"
    PARTIAL = "PARTIAL"
    REJECTED = "REJECTED"
    MANUAL_REVIEW = "MANUAL_REVIEW"


class StageStatus(str, Enum):
    PASSED = "PASSED"          # stage ran and the claim may proceed
    FAILED = "FAILED"          # stage ran and found a blocking problem (hard stop)
    DEGRADED = "DEGRADED"      # stage could not complete; pipeline continued without it
    FLAGGED = "FLAGGED"        # stage ran, surfaced a signal, did not block on its own


class StageName(str, Enum):
    INTAKE = "INTAKE"
    DOCUMENT_VERIFICATION = "DOCUMENT_VERIFICATION"
    EXTRACTION = "EXTRACTION"
    POLICY_DECISION = "POLICY_DECISION"
    FRAUD_CHECK = "FRAUD_CHECK"


# A stable, machine-readable reason vocabulary. The UI and the eval report both
# key off these; free-text explanations live alongside in the trace.
class ReasonCode(str, Enum):
    # Document gate
    WRONG_DOCUMENT_TYPE = "WRONG_DOCUMENT_TYPE"
    MISSING_REQUIRED_DOCUMENT = "MISSING_REQUIRED_DOCUMENT"
    DOCUMENT_UNREADABLE = "DOCUMENT_UNREADABLE"
    PATIENT_MISMATCH = "PATIENT_MISMATCH"
    # Policy
    WAITING_PERIOD = "WAITING_PERIOD"
    EXCLUDED_CONDITION = "EXCLUDED_CONDITION"
    EXCLUDED_LINE_ITEM = "EXCLUDED_LINE_ITEM"
    PRE_AUTH_MISSING = "PRE_AUTH_MISSING"
    PER_CLAIM_EXCEEDED = "PER_CLAIM_EXCEEDED"
    SUB_LIMIT_EXCEEDED = "SUB_LIMIT_EXCEEDED"
    SUBMISSION_LATE = "SUBMISSION_LATE"
    BELOW_MINIMUM = "BELOW_MINIMUM"
    CATEGORY_NOT_COVERED = "CATEGORY_NOT_COVERED"
    NETWORK_DISCOUNT_APPLIED = "NETWORK_DISCOUNT_APPLIED"
    COPAY_APPLIED = "COPAY_APPLIED"
    WITHIN_LIMITS = "WITHIN_LIMITS"
    # Fraud
    SAME_DAY_LIMIT = "SAME_DAY_LIMIT"
    MONTHLY_LIMIT = "MONTHLY_LIMIT"
    HIGH_VALUE_CLAIM = "HIGH_VALUE_CLAIM"
    # Degradation
    COMPONENT_FAILED = "COMPONENT_FAILED"


# --------------------------------------------------------------------------- #
# Inbound claim — what the API/UI accepts
# --------------------------------------------------------------------------- #

class InputDocument(BaseModel):
    """A single uploaded document as it arrives at the system.

    Two mutually-supported shapes:
      * `image_b64` set  -> a real file to be read by the extraction agent.
      * `content` set     -> pre-extracted fields (the test-case fixtures use this).
    `actual_type` is ground truth supplied by the fixture; in production the
    verification agent infers the type from the image instead.
    """
    file_id: str
    file_name: str = ""
    actual_type: DocumentType = DocumentType.UNKNOWN
    quality: str = "GOOD"                      # GOOD | UNREADABLE (fixture hint)
    patient_name_on_doc: str = ""              # fixture hint for the mismatch case
    image_b64: str = ""                        # real image payload, if any
    mime_type: str = "image/jpeg"
    content: dict[str, Any] = Field(default_factory=dict)  # pre-extracted fields


class ClaimsHistoryEntry(BaseModel):
    claim_id: str
    date: str
    amount: float
    provider: str = ""


class ClaimSubmission(BaseModel):
    """The complete inbound claim. This is the input contract for the pipeline."""
    member_id: str
    policy_id: str
    claim_category: ClaimCategory
    treatment_date: str
    claimed_amount: float
    hospital_name: str = ""
    ytd_claims_amount: float = 0.0
    claims_history: list[ClaimsHistoryEntry] = Field(default_factory=list)
    documents: list[InputDocument] = Field(default_factory=list)
    simulate_component_failure: bool = False   # TC011 hook


# --------------------------------------------------------------------------- #
# Extraction output — the ONLY models Gemini fills. No Optional/Union here.
# --------------------------------------------------------------------------- #

class LineItem(BaseModel):
    description: str = ""
    amount: float = 0.0


class ExtractedDocument(BaseModel):
    """Structured fields pulled from one document.

    Every field defaulted so a partial / degraded extraction still validates.
    `field_confidence` is 0..1 per the whole doc; `unreadable` lets the vision
    agent signal a doc it could not parse without raising.
    """
    document_type: DocumentType = DocumentType.UNKNOWN
    patient_name: str = ""
    doctor_name: str = ""
    doctor_registration: str = ""
    hospital_name: str = ""
    date: str = ""
    diagnosis: str = ""
    treatment: str = ""
    medicines: list[str] = Field(default_factory=list)
    tests_ordered: list[str] = Field(default_factory=list)
    line_items: list[LineItem] = Field(default_factory=list)
    total: float = 0.0
    field_confidence: float = 1.0
    unreadable: bool = False
    notes: str = ""


# --------------------------------------------------------------------------- #
# Trace — the observability backbone. Every stage appends one TraceEntry.
# --------------------------------------------------------------------------- #

class TraceEntry(BaseModel):
    """One recorded checkpoint. The full trace is a list of these, in order.

    The promise: given only the list of TraceEntry, an ops person can
    reconstruct exactly what was checked, what the inputs were, what the result
    was, and how each step moved the confidence.
    """
    stage: StageName
    status: StageStatus
    summary: str                                # one-line human readable
    reason_codes: list[ReasonCode] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)  # inputs/outputs of the check
    confidence_delta: float = 0.0               # how this step changed confidence
    duration_ms: int = 0


# --------------------------------------------------------------------------- #
# Final result — the output contract for the pipeline
# --------------------------------------------------------------------------- #

class LineItemDecision(BaseModel):
    description: str
    claimed_amount: float
    approved_amount: float
    covered: bool
    reason_code: ReasonCode | None = None
    reason: str = ""


class ClaimResult(BaseModel):
    """What the pipeline returns. Serialised straight to JSON for API + UI + eval."""
    claim_id: str = ""
    decision: Decision | None = None            # None == halted at the document gate
    approved_amount: float = 0.0
    claimed_amount: float = 0.0
    confidence: float = 0.0
    member_message: str = ""                    # the specific, user-facing explanation
    reason_codes: list[ReasonCode] = Field(default_factory=list)
    line_item_decisions: list[LineItemDecision] = Field(default_factory=list)
    halted_at_gate: bool = False
    degraded: bool = False
    manual_review_recommended: bool = False
    trace: list[TraceEntry] = Field(default_factory=list)

    def add(self, entry: TraceEntry) -> None:
        """Append a trace entry and fold its confidence delta in."""
        self.trace.append(entry)
        self.confidence = max(0.0, min(1.0, self.confidence + entry.confidence_delta))
