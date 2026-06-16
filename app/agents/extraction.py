"""
Extraction agent.

ONE interface, two implementations behind it:

    StubExtractor    — for documents that already carry `content` (the test
                       fixtures). Returns the structured fields directly, no LLM.
    GeminiExtractor  — calls Gemini 2.5 Flash vision on a real image with a
                       Pydantic response_schema, validates, returns ExtractedDocument.

The orchestrator calls `extract_document(doc)` via a resolver that picks the
right implementation per document: if `content` is present -> stub; else if an
image is present and a key is configured -> Gemini; else -> a degraded empty
extraction flagged unreadable.

This is dependency inversion on purpose: it lets the entire pipeline be tested
deterministically against the 12 fixtures with no network, while real image
extraction lights up the moment GEMINI_API is set — no other code changes.
"""

from __future__ import annotations

import json
import os
import time

from ..contracts import (
    ClaimResult,
    DocumentType,
    ExtractedDocument,
    InputDocument,
    LineItem,
    StageName,
    StageStatus,
    TraceEntry,
)

MODEL = "gemini-2.5-flash"

_EXTRACTION_PROMPT = """You are a medical document extraction engine for an Indian health-insurance claims system.
Extract the fields defined by the response schema from the attached document image.

Rules:
- Indian medical documents are messy: handwritten prescriptions, rubber stamps over
  text, phone photos, regional-language words mixed with English. Extract every English
  field you can read.
- Expand medical shorthand where confident (HTN -> Hypertension, T2DM -> Type 2 Diabetes).
- For bills, extract every line item as {description, amount} and the grand total.
- Doctor registration numbers follow state formats like KA/45678/2015 or AYUR/KL/2345/2019.
- Set `field_confidence` between 0 and 1 reflecting how legible the document was overall.
- If the document is too blurry/low-quality to read at all, set `unreadable` true and
  `field_confidence` low — do NOT invent values.
- Classify `document_type` from the visible content.
Return ONLY the structured object; no commentary."""


def _content_to_extracted(doc: InputDocument) -> ExtractedDocument:
    """Map a fixture's pre-extracted `content` dict onto ExtractedDocument."""
    c = doc.content
    line_items = [
        LineItem(description=li.get("description", ""), amount=float(li.get("amount", 0) or 0))
        for li in c.get("line_items", [])
    ]
    return ExtractedDocument(
        document_type=doc.actual_type if doc.actual_type != DocumentType.UNKNOWN else DocumentType.UNKNOWN,
        patient_name=str(c.get("patient_name", "")),
        doctor_name=str(c.get("doctor_name", "")),
        doctor_registration=str(c.get("doctor_registration", "")),
        hospital_name=str(c.get("hospital_name", "")),
        date=str(c.get("date", "")),
        diagnosis=str(c.get("diagnosis", "")),
        treatment=str(c.get("treatment", "")),
        medicines=[str(m) for m in c.get("medicines", [])],
        tests_ordered=[str(t) for t in c.get("tests_ordered", [])],
        line_items=line_items,
        total=float(c.get("total", 0) or 0),
        field_confidence=1.0,
        unreadable=False,
        notes="extracted from pre-supplied content (stub)",
    )


def _gemini_extract(doc: InputDocument) -> ExtractedDocument:
    """Real vision extraction. Imported lazily so the package runs without the
    SDK installed when only the stub path is exercised."""
    import base64

    from google import genai
    from google.genai import types

    api_key = os.environ.get("GEMINI_API")
    if not api_key:
        raise RuntimeError("GEMINI_API not set")

    client = genai.Client(api_key=api_key)
    image_bytes = base64.b64decode(doc.image_b64)

    response = client.models.generate_content(
        model=MODEL,
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type=doc.mime_type),
            _EXTRACTION_PROMPT,
        ],
        config={
            "response_mime_type": "application/json",
            "response_schema": ExtractedDocument,
            "temperature": 0.0,
        },
    )
    # google-genai returns the validated object on .parsed when a Pydantic
    # schema is used; fall back to manual parse if needed.
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, ExtractedDocument):
        return parsed
    return ExtractedDocument.model_validate(json.loads(response.text))


def extract_document(doc: InputDocument) -> ExtractedDocument:
    """Resolve and run the right extractor for a single document."""
    if doc.content:
        return _content_to_extracted(doc)
    if doc.image_b64 and os.environ.get("GEMINI_API"):
        return _gemini_extract(doc)
    # Nothing to read and no key: degraded empty extraction.
    return ExtractedDocument(
        document_type=doc.actual_type, unreadable=True, field_confidence=0.0,
        notes="no content and no readable image available",
    )


def run_extraction(
    documents: list[InputDocument], result: ClaimResult
) -> list[ExtractedDocument]:
    """Extract all docs, recording one trace entry summarising the pass.
    Lowers confidence for any low-confidence / unreadable document."""
    t0 = time.perf_counter()
    extracted: list[ExtractedDocument] = []
    used_llm = False
    min_conf = 1.0

    for doc in documents:
        used_llm = used_llm or bool(doc.image_b64 and os.environ.get("GEMINI_API"))
        ex = extract_document(doc)
        extracted.append(ex)
        min_conf = min(min_conf, ex.field_confidence)

    # Confidence impact: start from the worst per-doc confidence.
    delta = -(1.0 - min_conf) * 0.3  # legibility penalty, capped at -0.3
    source = "Gemini vision" if used_llm else "pre-extracted content"
    result.add(TraceEntry(
        stage=StageName.EXTRACTION,
        status=StageStatus.PASSED if min_conf > 0 else StageStatus.DEGRADED,
        summary=(
            f"Extracted {len(extracted)} document(s) via {source}; "
            f"lowest field confidence {min_conf:.2f}"
        ),
        details={
            "source": source,
            "documents": [
                {"type": e.document_type.value, "patient": e.patient_name,
                 "total": e.total, "confidence": e.field_confidence,
                 "unreadable": e.unreadable}
                for e in extracted
            ],
        },
        confidence_delta=delta,
        duration_ms=int((time.perf_counter() - t0) * 1000),
    ))
    return extracted
