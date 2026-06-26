"""
Fusion Service
--------------
Aggregates signals from multiple analyzers.
Strategy: MAX per unique signal label across all models.
"""
from __future__ import annotations
import logging, os

from fastapi import FastAPI
from prometheus_client import make_asgi_app
from pydantic import BaseModel

log = logging.getLogger("fusion")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

app = FastAPI(title="Fusion")
app.mount("/metrics", make_asgi_app())


class FusionRequest(BaseModel):
    node_results: dict[str, dict | str | None]  # {node_id: {signals: {...}}}
    request_id:   str | None = None


class FusionResponse(BaseModel):
    signals:          dict[str, float]
    dominant_signal:  str
    confidence:       float


@app.get("/health")
def health():
    return {"status": "ok", "service": "fusion"}


@app.post("/fuse", response_model=FusionResponse)
def fuse(req: FusionRequest):
    merged: dict[str, float] = {}

    for node_id, result in req.node_results.items():
        if not isinstance(result, dict):
            continue
        signals = result.get("signals", {})
        for label, score in signals.items():
            if isinstance(score, (int, float)):
                merged[label] = max(merged.get(label, 0.0), float(score))

    if not merged:
        return FusionResponse(signals={}, dominant_signal="none", confidence=0.0)

    # Find dominant signal (exclude uninformative labels)
    exclude = {"extracted_text", "non-toxic", "non-offensive", "not_hate", "normal", "neither"}
    candidate = {k: v for k, v in merged.items() if k not in exclude}

    # Prefer a specific hate_* subcategory as dominant when one is meaningfully
    # active. Generic targeted_abuse / hate scores tend to dominate by margin,
    # but the specific subcategory (hate_religion, hate_age, ...) is more
    # informative for downstream UI / Grafana breakdowns. Policy thresholds
    # are unaffected since the policy engine reads the full signals dict.
    hate_subcats = {k: v for k, v in candidate.items()
                    if k.startswith("hate_") and v >= 0.5}

    if hate_subcats:
        dominant   = max(hate_subcats, key=lambda k: hate_subcats[k])
        confidence = round(hate_subcats[dominant], 4)
    elif candidate:
        dominant = max(candidate, key=lambda k: candidate[k])
        confidence = round(candidate[dominant], 4)
    else:
        dominant   = max(merged, key=lambda k: merged[k])
        confidence = round(merged[dominant], 4)

    return FusionResponse(
        signals={k: round(v, 4) for k, v in merged.items()},
        dominant_signal=dominant,
        confidence=confidence,
    )
