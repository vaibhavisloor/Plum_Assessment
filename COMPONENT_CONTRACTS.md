# Component Contracts

Every component in the pipeline accepts and returns the typed models defined in
`app/contracts.py`. Those models are the contract — this document explains them.
Because the schema is enforced by Pydantic at runtime, the contract is not just
documentation; a violation raises before it can corrupt a decision.

The flow:

```
ClaimSubmission ─► [Verification] ─► [Extraction] ─► [Policy] ─► [Fraud] ─► ClaimResult
                        │                 │              │           │
                        └───────── every stage appends TraceEntry ───┘
```

---

## Enums — the closed vocabularies

| Enum | Values | Meaning |
|------|--------|---------|
| `ClaimCategory` | CONSULTATION, DIAGNOSTIC, PHARMACY, DENTAL, VISION, ALTERNATIVE_MEDICINE | the six OPD categories the policy defines |
| `DocumentType` | PRESCRIPTION, HOSPITAL_BILL, PHARMACY_BILL, LAB_REPORT, DIAGNOSTIC_REPORT, DENTAL_REPORT, DISCHARGE_SUMMARY, UNKNOWN | document classes |
| `Decision` | APPROVED, PARTIAL, REJECTED, MANUAL_REVIEW | terminal outcomes; `None` means halted at the gate |
| `StageStatus` | PASSED, FAILED, DEGRADED, FLAGGED | how one stage ended |
| `StageName` | INTAKE, DOCUMENT_VERIFICATION, EXTRACTION, POLICY_DECISION, FRAUD_CHECK | which stage produced a trace entry |
| `ReasonCode` | WAITING_PERIOD, EXCLUDED_CONDITION, PRE_AUTH_MISSING, PER_CLAIM_EXCEEDED, … | machine-readable reason vocabulary, shared by UI + eval |

`StageStatus` distinguishes four outcomes deliberately: `FAILED` blocks the claim,
`FLAGGED` surfaces a signal without blocking on its own, `DEGRADED` means the
stage could not complete and the pipeline continued without it.

---

## Input contract

### `ClaimSubmission`
The complete inbound claim — the input to the whole pipeline.

| Field | Type | Notes |
|-------|------|-------|
| `member_id` | str | required |
| `policy_id` | str | required |
| `claim_category` | ClaimCategory | required |
| `treatment_date` | str | `YYYY-MM-DD` |
| `claimed_amount` | float | required |
| `hospital_name` | str | optional; drives the network-discount check |
| `ytd_claims_amount` | float | optional |
| `claims_history` | list[ClaimsHistoryEntry] | optional; drives fraud frequency checks |
| `documents` | list[InputDocument] | the uploaded documents |
| `simulate_component_failure` | bool | test hook for graceful-degradation (TC011) |

### `InputDocument`
One uploaded document. Supports two shapes:
- `image_b64` set → a real image to be read by the extraction agent.
- `content` set → pre-extracted fields (the fixtures use this).

| Field | Type | Notes |
|-------|------|-------|
| `file_id` | str | required |
| `file_name` | str | for member-facing messages |
| `actual_type` | DocumentType | ground-truth type (fixtures) or inferred type |
| `quality` | str | `GOOD` / `UNREADABLE` (fixture hint) |
| `patient_name_on_doc` | str | fixture hint for the mismatch check |
| `image_b64` | str | real image payload |
| `mime_type` | str | default `image/jpeg` |
| `content` | dict | pre-extracted fields |

---

## Extraction contract — the only models Gemini fills

> No `Optional`/`Union` anywhere here: Gemini structured output rejects them.
> Every field has a concrete type and a default, so a partial extraction still
> validates rather than throwing.

### `ExtractedDocument`
| Field | Type | Notes |
|-------|------|-------|
| `document_type` | DocumentType | classified from content |
| `patient_name` | str | |
| `doctor_name`, `doctor_registration` | str | |
| `hospital_name` | str | |
| `date` | str | |
| `diagnosis`, `treatment` | str | drive waiting-period & exclusion checks |
| `medicines`, `tests_ordered` | list[str] | |
| `line_items` | list[LineItem] | drive line-item adjudication |
| `total` | float | |
| `field_confidence` | float | 0–1, overall legibility |
| `unreadable` | bool | vision agent signals an unreadable doc without raising |
| `notes` | str | |

### `LineItem`
`description: str`, `amount: float` — one row of a bill.

---

## Observability contract

### `TraceEntry`
One recorded checkpoint. The full trace is an ordered list of these.

| Field | Type | Notes |
|-------|------|-------|
| `stage` | StageName | who recorded it |
| `status` | StageStatus | how it ended |
| `summary` | str | one-line human-readable |
| `reason_codes` | list[ReasonCode] | machine-readable |
| `details` | dict | the actual inputs/outputs of the check (e.g. `calculation_steps`, `line_items`) |
| `confidence_delta` | float | how this step moved confidence |
| `duration_ms` | int | per-stage timing |

---

## Output contract

### `ClaimResult`
What the pipeline returns; serialised straight to JSON for the API, UI, and eval.

| Field | Type | Notes |
|-------|------|-------|
| `claim_id` | str | generated per run |
| `decision` | Decision \| None | `None` ⇒ halted at the document gate |
| `approved_amount` | float | |
| `claimed_amount` | float | |
| `confidence` | float | 0–1, explainable from the trace |
| `member_message` | str | the specific, user-facing explanation |
| `reason_codes` | list[ReasonCode] | |
| `line_item_decisions` | list[LineItemDecision] | per-line approve/reject + reason |
| `halted_at_gate` | bool | document verification stopped the claim |
| `degraded` | bool | a component failed and was skipped |
| `manual_review_recommended` | bool | |
| `trace` | list[TraceEntry] | the full decision trace |

`.add(entry)` appends a trace entry and folds its `confidence_delta` into the
running confidence (clamped 0–1) — the single place confidence changes.

### `LineItemDecision`
`description`, `claimed_amount`, `approved_amount`, `covered: bool`,
`reason_code`, `reason` — the itemised verdict that makes a PARTIAL explainable.

---

## The agent interfaces

| Component | Signature | Returns |
|-----------|-----------|---------|
| Verification | `verify_documents(sub, policy, result) -> bool` | `True` to proceed, `False` if halted (sets `halted_at_gate` + message) |
| Extraction | `extract_document(doc) -> ExtractedDocument` | resolves stub vs Gemini per document |
| | `run_extraction(docs, result) -> list[ExtractedDocument]` | batch + one trace entry |
| Policy | `adjudicate(sub, docs, policy, result) -> None` | sets decision, amount, message on `result` |
| Fraud | `run_fraud_check(sub, policy, result) -> None` | may upgrade decision to MANUAL_REVIEW |
| Orchestrator | `process_claim(sub, policy=None) -> ClaimResult` | top-level entry; never raises |

Each agent depends only on these models, not on each other — so any one can be
swapped (e.g. stub extractor → Gemini, threshold fraud → ML model) without
touching the rest.
