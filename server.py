"""
Flask application.

Two responsibilities:
  * serve the single-page UI (static/index.html)
  * expose a small JSON API the UI calls

Endpoints:
    GET  /                     -> the UI
    GET  /api/test-cases       -> list the 12 fixtures (for the dropdown)
    POST /api/claims           -> run a claim through the pipeline, return ClaimResult JSON
    POST /api/claims/run-case  -> run a named fixture by case_id (convenience for the demo)
    GET  /api/health           -> liveness + whether a Gemini key is configured
"""

from __future__ import annotations

import os

from flask import Flask, jsonify, request, send_from_directory

from app.contracts import ClaimSubmission
from app.orchestrator import process_claim
from app.policy import load_test_cases

app = Flask(__name__, static_folder="static", static_url_path="")


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/health")
def health():
    return jsonify({
        "status": "ok",
        "gemini_configured": bool(os.environ.get("GEMINI_API")),
        "model": "gemini-2.5-flash",
    })


@app.get("/api/test-cases")
def test_cases():
    """Slim list for the UI dropdown — id, name, and the raw input to replay."""
    cases = load_test_cases()
    return jsonify([
        {"case_id": c["case_id"], "case_name": c["case_name"],
         "description": c.get("description", ""), "input": c["input"]}
        for c in cases
    ])


@app.post("/api/claims")
def submit_claim():
    """Run an arbitrary claim submission. Body = ClaimSubmission JSON.
    Never 500s on bad pipeline behaviour — only on a malformed request body."""
    payload = request.get_json(force=True, silent=True)
    if payload is None:
        return jsonify({"error": "invalid or missing JSON body"}), 400
    try:
        submission = ClaimSubmission.model_validate(payload)
    except Exception as exc:  # validation error -> 422 with detail
        return jsonify({"error": "validation failed", "detail": str(exc)}), 422

    result = process_claim(submission)
    return jsonify(result.model_dump(mode="json"))


@app.post("/api/claims/run-case")
def run_case():
    """Convenience: run one fixture by case_id (used by the 'load test case' UI)."""
    payload = request.get_json(force=True, silent=True) or {}
    case_id = payload.get("case_id")
    cases = {c["case_id"]: c for c in load_test_cases()}
    case = cases.get(case_id)
    if case is None:
        return jsonify({"error": f"unknown case_id {case_id!r}"}), 404

    submission = ClaimSubmission.model_validate(case["input"])
    result = process_claim(submission)
    out = result.model_dump(mode="json")
    out["_expected"] = case.get("expected", {})
    return jsonify(out)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
