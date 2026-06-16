# Claims Adjudication Engine

An automated health-insurance OPD claims processor. It takes a claim and its
documents, verifies the documents, extracts structured data from them, applies
the policy deterministically, screens for fraud, and returns an
**explainable decision** — approved / partial / rejected / manual-review — with
an amount, a member-facing reason, a confidence score, and a full step-by-step
trace.

**Design in one line:** *LLMs at the edges, a deterministic core, and the trace
as a first-class object.* The LLM reads messy documents; plain Python decides the
claim. See [`ARCHITECTURE.md`](ARCHITECTURE.md).

- **12/12** test cases pass (`python -m tests.run_eval`)
- **Backend:** Flask · **Frontend:** vanilla HTML/CSS/JS · **Vision:** Gemini 2.5 Flash
- Runs **fully offline** against the fixtures; real document extraction lights up
  the moment a Gemini key is set, with no code change.

---

## Quick start

```bash
# 1. install
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 2. (optional) enable real document extraction
cp .env.example .env
#   edit .env and set GEMINI_API=<your Google AI Studio key>
#   without a key the system runs in "stub" mode using pre-extracted fixture content

# 3. run the server
python server.py
#   open http://localhost:5000
```

The `GEMINI_API` key is read from the environment. **Never commit `.env`** — it's
gitignored.

---

## Verify it works

```bash
# end-to-end eval over all 12 cases, with the full trace per case
python -m tests.run_eval

# machine-readable version (used to build the eval report)
python -m tests.run_eval --json

# unit tests for the engine's individual rules
python -m pytest tests/ -q
```

Expected: `SUMMARY: 12/12 cases passed` and `6 passed`.

---

## Using the console

Open `http://localhost:5000`. Two modes:

- **File a claim** — the real flow. Enter the member, category, amount and date,
  then drag in document photos (prescription, bill, lab report). On submit, the
  images are base64-encoded in the browser and sent to `/api/claims`; **Gemini
  reads each document**, the gate verifies them (right type, readable, patient
  matches the member on the claim), and the claim is adjudicated. The trace shows
  what Gemini extracted from each document.
- **Replay test case** — pick TC001–TC012 to replay a built-in scenario with
  pre-extracted documents. Useful for the demo and for exercising every decision
  path without uploading files or spending API calls.

Real uploads need `GEMINI_API` set on the server — the header shows
`Gemini: connected` when it is. Without a key, use the replay tab.

Each result shows the verdict, the approved amount, the confidence, the
member-facing message, and the **decision trace** — every check the system ran,
in order, with the discount/co-pay arithmetic and per-line-item verdicts inline.

For real uploads, generate test documents with `python -m tools.make_mocks`
(see below) — `rx_clean.png` + `bill_clean.png` make a clean approvable claim;
`bill_other.png` triggers the patient-mismatch halt; `bill_blurry.png` triggers
the unreadable-document halt.

---

## Generate demo documents

For the demo video (and to exercise the real Gemini path), generate mock
medical documents — no real patient data:

```bash
python -m tools.make_mocks      # writes ./mock_documents/*.png
```

Produces a clean prescription + matching bill, a blurry bill (unreadable-doc
demo), and a bill for a different patient (mismatch demo).

---

## API

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/` | the console UI |
| GET | `/api/health` | liveness + whether a Gemini key is configured |
| GET | `/api/test-cases` | list the 12 fixtures (for the dropdown) |
| POST | `/api/claims` | run an arbitrary `ClaimSubmission` (JSON body) |
| POST | `/api/claims/run-case` | replay a fixture by `{"case_id": "TC010"}` |

```bash
curl -X POST localhost:5000/api/claims/run-case \
  -H 'Content-Type: application/json' -d '{"case_id":"TC010"}'
```

---

## Repo map

```
app/
  contracts.py        Pydantic models — the contract between every component
  policy.py           typed read-only accessor over data/policy_terms.json
  engine.py           deterministic policy engine (no LLM)
  orchestrator.py     sequences stages; owns graceful degradation
  agents/
    verification.py   the document gate (type / readability / patient match)
    extraction.py     stub + Gemini vision behind one interface
    fraud.py          rule-based fraud signals → MANUAL_REVIEW
data/
  policy_terms.json   the rulebook + member roster (nothing hardcoded in code)
  test_cases.json     the 12 fixtures
tests/
  run_eval.py         end-to-end eval harness (deliverable #4)
  test_engine.py      unit tests for the engine's individual rules
tools/
  make_mocks.py       generates mock document images for the demo
static/
  index.html          the single-page console (vanilla HTML/CSS/JS)
server.py             Flask app
ARCHITECTURE.md       design, rationale, rejected alternatives, scaling
COMPONENT_CONTRACTS.md the typed interface, documented
```

---

## Deploy

The app is a standard WSGI Flask app; `gunicorn` is in requirements.

```bash
gunicorn server:app --bind 0.0.0.0:$PORT
```

On **Railway / Render**: set the start command to the line above and add
`GEMINI_API` as an environment variable in the dashboard. Both detect the
`requirements.txt` and Python runtime automatically.

---

## Notes for the reviewer

- The **stub vs Gemini** split (dependency inversion in `agents/extraction.py`)
  is what makes the system testable offline against all 12 cases while keeping a
  real vision path one env-var away.
- The **decision order** in `engine.py` is deliberate and was refined against the
  eval — in particular, the governing cap is applied to the *covered subtotal
  after* line-item adjudication, and is `max(per_claim_limit, category_sub_limit)`.
  `ARCHITECTURE.md §5` explains why.
- The **trace** drives the API response, the UI, and the eval report from one
  object. Observability is the spine, not an add-on.
