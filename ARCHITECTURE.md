# Architecture — Claims Adjudication Engine

## 1. The problem, restated

A health-insurance OPD claim arrives as a member ID, a category, a claimed
amount, and a stack of photographed documents (prescriptions, bills, lab
reports). A human adjudicator today opens each document, checks the policy,
does the discount/co-pay arithmetic, watches for fraud, and writes a decision
with a reason. We are automating that job.

The hard parts are not the arithmetic. They are:

- **Trust.** The documents are messy phone photos; the money math must be exact
  and identical on every run; and every rupee of every decision has to be
  defensible to a member, an auditor, and a regulator.
- **Failure.** This sits in a pipeline with an LLM and external calls. It must
  degrade, not crash, and it must say so when it does.

The architecture is shaped almost entirely by those two constraints.

## 2. The one decision everything follows from

> **LLMs at the edges. A deterministic core. The trace is a first-class object.**

An LLM reads documents — that is what it is good at, and there is no
alternative for turning a blurry handwritten prescription into structured
fields. But an LLM does **not** decide claims. The moment we have structured
facts, plain Python rules decide the outcome, because:

- the same claim must always produce the same decision (an LLM will not
  guarantee that);
- "why was this rejected?" must resolve to a specific policy clause, not "the
  model thought so";
- the rules are knowable and finite — waiting periods, exclusions, limits,
  discount-then-co-pay — so encoding them is both possible and correct.

This is the answer to "how did you use AI thoughtfully?": the LLM is scoped to
the one task only it can do, and kept away from the one task it must not.

## 3. Components and the contract between them

The pipeline is four agents plus an orchestrator. Every agent speaks the same
typed language — the Pydantic models in `app/contracts.py` — so each is a black
box to the others. That shared schema *is* the component contract
(see `COMPONENT_CONTRACTS.md`).

```
ClaimSubmission
      │
      ▼
┌──────────────┐   hard-stop on failure
│ 1. Document  │ ─────────────────────────►  ClaimResult(halted_at_gate=True)
│  Verification│                              + specific member message
└──────┬───────┘
       │ docs OK
       ▼
┌──────────────┐   (guarded: failure → DEGRADED, continue)
│ 2. Extraction│   stub OR Gemini vision, same interface
└──────┬───────┘
       │ list[ExtractedDocument]
       ▼
┌──────────────┐   PURE PYTHON — no LLM
│ 3. Policy    │   waiting periods · exclusions · pre-auth ·
│    Engine    │   line-items · governing cap · discount→co-pay
└──────┬───────┘
       │ decision + amount + reason codes
       ▼
┌──────────────┐   rule signals; routes to MANUAL_REVIEW,
│ 4. Fraud     │   never auto-rejects
└──────┬───────┘
       ▼
   ClaimResult  (decision, amount, confidence, member_message, full trace)
```

**1. Document Verification Agent** (`app/agents/verification.py`) — the gate.
Runs before anything expensive. Three checks, each with a specific, actionable
member message: required/wrong document type, readability, and cross-document
patient match. A failure here hard-stops the pipeline — we never adjudicate a
claim we can't trust the inputs of.

**2. Extraction Agent** (`app/agents/extraction.py`) — messy document → validated
`ExtractedDocument`. One interface, two implementations behind it (dependency
inversion):
- *Stub*: documents that arrive with pre-extracted `content` (the test
  fixtures) return their fields directly, no network.
- *Gemini*: a real image is sent to `gemini-2.5-flash` with a Pydantic
  `response_schema`, validated on the way back.

The orchestrator never knows which ran. This is why the whole system is testable
offline against all 12 cases, while real vision lights up the instant `GEMINI_API`
is set — no other code changes.

**3. Policy Engine** (`app/engine.py`) — the deterministic core. A sequence of
small pure functions, each of which appends a trace entry and may return a
blocking reason code. Order is explicit and load-bearing (§5).

**4. Fraud Agent** (`app/agents/fraud.py`) — rule-based signals only (same-day
count, monthly count, high-value), all thresholds read from the policy file. It
*upgrades* a decision to `MANUAL_REVIEW`; it never auto-rejects, because a fraud
signal is a reason for a human to look, not for a machine to deny.

**Orchestrator** (`app/orchestrator.py`) — sequences the stages and owns
failure. Every downstream stage runs inside a guard; on exception it records a
`DEGRADED` trace entry, drops confidence, recommends manual review, and
continues. The pipeline never raises.

## 4. The trace is the product

Every stage appends a `TraceEntry`: stage, status (`PASSED`/`FAILED`/`DEGRADED`/
`FLAGGED`), a one-line human summary, machine-readable reason codes, the actual
inputs/outputs it looked at, and how it moved the confidence score.

The promise: **given only the list of trace entries, you can reconstruct exactly
what happened and why.** The same object drives three things — the API response,
the UI timeline, and the eval report. Observability is not bolted on; it is the
spine the rest hangs off.

Confidence is computed the same way: it starts at a baseline (0.95) and is moved
only by trace entries (a blurry extraction lowers it; a degraded stage drops it
0.25). So the number is never a vibe — it is always explainable from the trace.

## 5. Decision order (and why it matters)

```
1. submission sanity      (below minimum?)
2. waiting period         (condition-specific, word-boundary matched)
3. whole-claim exclusion  (obesity, cosmetic, …)        → REJECTED
4. pre-authorisation      (MRI/CT/PET above threshold)  → REJECTED
5. line-item adjudication (drop cosmetic lines)         → covered subtotal
6. governing cap          (on the covered subtotal)     → REJECTED if over
7. financials             (network discount → co-pay)   → APPROVED / PARTIAL
```

Two ordering facts were found the hard way, by the eval:

- **The cap is checked on the *covered subtotal*, after line-item adjudication —
  not on the raw claimed amount.** A ₹12,000 dental claim with a ₹4,000 cosmetic
  line is not rejected for being over a limit; the cosmetic line is dropped, and
  the remaining ₹8,000 is judged against the dental cap.
- **The governing cap is `max(per_claim_limit, category_sub_limit)`.** The
  ₹5,000 per-claim limit governs consultation, but dental (₹10k) and pharmacy
  (₹15k) carry higher category sub-limits that supersede it. The category
  sub-limit is a ceiling, *not* a reducer applied to every payable.
- **Network discount is applied before co-pay**, never after. ₹4,500 → −20% →
  ₹3,600 → −10% → ₹3,240. The other order gives ₹3,260 and is wrong.

## 6. What I rejected

- **One big LLM prompt that reads the docs and returns the decision.** Fastest
  to write, impossible to trust, audit, or reproduce. Rejected on the core
  principle.
- **FastAPI.** Fine choice, but Flask is simpler for a synchronous request/
  response service this size and one less moving part to explain. (Chosen
  deliberately for this brief.)
- **A real database / queue.** Over-engineering for a take-home. The policy and
  members load from JSON; there is no persistence because the task doesn't need
  it. §8 covers what changes at scale.
- **Optional/Union fields in the extraction schema.** Gemini's structured-output
  API rejects them. Every extracted field is concrete-typed with a default, so a
  partial extraction still validates instead of throwing.
- **A heavyweight agent framework.** The "agents" are plain modules behind a
  typed contract. A framework would add ceremony and hide the control flow that
  is the whole point of the design.

## 7. Limitations (honest)

- Document **type and patient name** in the fixtures come from fixture fields; in
  production they'd come from the vision pass. The verification *logic* is
  identical — only the source of the signal differs — but the Gemini path for
  classification is less exercised than the stub path.
- The **deadline check is lenient** because the fixtures carry no submission
  timestamp.
- **YTD / annual-limit accumulation** is modelled but not enforced across claims,
  since there's no claim store.
- The fraud rules are **threshold heuristics**, not a model — deliberately, for
  explainability, but they won't catch sophisticated patterns.

## 8. What I'd change with more time

**Proud of:** the deterministic core with the trace as a first-class object. It
makes every decision reproducible and explainable, which is the thing that
actually matters for claims.

**Would change first:** the pipeline is synchronous — one claim per request,
extraction blocking on the LLM. At volume that's the bottleneck. I'd split it
into an intake endpoint that enqueues the claim and a pool of async workers
running the pipeline, with the trace persisted to a store and the UI polling or
subscribing for the result. The component boundaries are already drawn for this
— each agent is an isolated, typed unit — so the change is in the orchestration
and transport, not the logic. I'd also move policy/members into a real datastore
with versioning, so a decision can be replayed against the exact policy version
that was in force on the treatment date.
