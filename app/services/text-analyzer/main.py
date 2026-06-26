"""
Text Analyzer
-------------
Single-model inference service. Returns raw model labels as signals —
no mapping to generic categories. Fusion layer handles aggregation.
"""
from __future__ import annotations
import asyncio, logging, os, time, warnings
from pathlib import Path

import yaml
import torch
from fastapi import FastAPI, Request
from prometheus_client import Counter, Histogram, make_asgi_app
from pydantic import BaseModel
from transformers import AutoModelForSequenceClassification, AutoTokenizer

warnings.filterwarnings("ignore", category=FutureWarning, module="huggingface_hub")

log = logging.getLogger("text-analyzer")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

MODEL_ROOT    = Path(os.getenv("MODEL_ROOT",    "/models"))
MODEL_NAME    = os.getenv("MODEL_NAME")
MODEL_VERSION = os.getenv("MODEL_VERSION")
DEVICE        = "cuda" if torch.cuda.is_available() else "cpu"

if not MODEL_NAME or not MODEL_VERSION:
    raise RuntimeError("MODEL_NAME and MODEL_VERSION env vars are required")

# ── Load model ────────────────────────────────────────────────────────────────

model_dir  = MODEL_ROOT / MODEL_NAME / MODEL_VERSION
meta_path  = model_dir / "metadata.yaml"

if not meta_path.exists():
    raise RuntimeError(f"metadata.yaml not found. Run: make model-pull MODEL={MODEL_NAME}")

meta       = yaml.safe_load(meta_path.read_text())
model_path = model_dir / meta["model_file"]

if not model_path.exists():
    raise RuntimeError(f"Model weights not found. Run: make model-pull MODEL={MODEL_NAME}")

log.info(f"Loading {MODEL_NAME} v{MODEL_VERSION} from {model_path} on {DEVICE}")
_tokenizer = AutoTokenizer.from_pretrained(str(model_path), local_files_only=True)
_model     = AutoModelForSequenceClassification.from_pretrained(
    str(model_path), local_files_only=True
).to(DEVICE)
_model.eval()
log.info(f"Model {MODEL_NAME} v{MODEL_VERSION} ready")


# ── Inference ─────────────────────────────────────────────────────────────────

# label_map from metadata: raw model label -> normalized signal (or None to drop)
_label_map: dict[str, str | None] = meta.get("label_map", {})


def infer_batch(texts: list[str]) -> list[dict[str, float]]:
    """Run inference on a batch of texts and return one signals dict per input.

    Tokenization is done in one shot for the whole batch — that's where most
    of the speedup over per-request calls comes from. Each per-input signals
    dict is post-processed exactly as the previous single-item infer() did.
    """
    raw_labels = meta.get("raw_labels", {})
    max_length = meta.get("input", {}).get("max_length", 512)

    inp = _tokenizer(
        texts, return_tensors="pt", truncation=True,
        max_length=max_length, padding=True,
    ).to(DEVICE)

    with torch.no_grad():
        logits = _model(**inp).logits                  # [batch, num_labels]
        probs_batch = torch.sigmoid(logits).cpu().tolist()

    out: list[dict[str, float]] = []
    for probs in probs_batch:
        if isinstance(probs, float):                    # single-label model
            probs = [probs]

        signals: dict[str, float] = {}
        for i, prob in enumerate(probs):
            raw_label = raw_labels.get(str(i), _model.config.id2label.get(i, f"label_{i}"))
            if raw_label in _label_map:
                mapped = _label_map[raw_label]
                if mapped is None:
                    continue
                signals[mapped] = max(signals.get(mapped, 0.0), round(float(prob), 4))
            else:
                signals[raw_label] = round(float(prob), 4)
        out.append(signals)
    return out


# ── Metrics ───────────────────────────────────────────────────────────────────

REQ_TOTAL   = Counter("cmpe_text_analyzer_requests_total", "Requests",
                      ["model", "version", "type", "pipeline"])
REQ_LAT     = Histogram("cmpe_text_analyzer_request_dur_s",  "Latency",
                      ["model", "type", "pipeline"])

from signal_groups import SIGNAL_GROUPS, get_group

SIGNAL_HIST = Histogram("cmpe_signal_score", "Signal score distribution",
                      ["model", "version", "signal", "group", "type", "pipeline"],
                      buckets=[0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0])

BATCH_SIZE  = Histogram("cmpe_analyzer_batch_size", "Inference batch size",
                      ["model", "version"],
                      buckets=(1, 2, 4, 8, 16, 32))


# ── Batch queue + worker ──────────────────────────────────────────────────────
#
# /analyze enqueues (text, future); a single asyncio worker pulls items, builds
# a batch up to BATCH_MAX_SIZE within BATCH_MAX_WAIT_MS, runs infer_batch() in
# a thread (the model call would otherwise block the event loop), and resolves
# each future with its own signals dict. Single worker keeps the GPU/CPU model
# serial — for more throughput, scale pod replicas.

BATCH_MAX_SIZE    = int(os.getenv("BATCH_MAX_SIZE", "16"))
BATCH_MAX_WAIT_S  = float(os.getenv("BATCH_MAX_WAIT_MS", "10")) / 1000.0

_queue: asyncio.Queue | None = None


class _QueueItem:
    __slots__ = ("text", "future")
    def __init__(self, text: str, future: asyncio.Future) -> None:
        self.text   = text
        self.future = future


async def _batch_worker() -> None:
    """Consume the queue, batch by size/time, run inference, fulfill futures."""
    assert _queue is not None
    loop = asyncio.get_running_loop()
    while True:
        first = await _queue.get()                      # block until first item
        batch: list[_QueueItem] = [first]

        deadline = loop.time() + BATCH_MAX_WAIT_S
        while len(batch) < BATCH_MAX_SIZE:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                batch.append(await asyncio.wait_for(_queue.get(), timeout=remaining))
            except asyncio.TimeoutError:
                break

        BATCH_SIZE.labels(model=MODEL_NAME, version=MODEL_VERSION).observe(len(batch))

        try:
            texts   = [item.text for item in batch]
            results = await loop.run_in_executor(None, infer_batch, texts)
            for item, signals in zip(batch, results):
                if not item.future.done():
                    item.future.set_result(signals)
        except Exception as e:
            log.exception(f"batch worker failed (size={len(batch)}): {e}")
            for item in batch:
                if not item.future.done():
                    item.future.set_exception(e)


# ── API ───────────────────────────────────────────────────────────────────────

app = FastAPI(title=f"Text Analyzer [{MODEL_NAME} v{MODEL_VERSION}]")
app.mount("/metrics", make_asgi_app())


@app.on_event("startup")
async def _startup() -> None:
    global _queue
    _queue = asyncio.Queue()
    asyncio.create_task(_batch_worker())
    log.info(
        f"Batch worker started (max_size={BATCH_MAX_SIZE}, "
        f"max_wait_ms={BATCH_MAX_WAIT_S * 1000:.0f})"
    )


class AnalyzeRequest(BaseModel):
    text:       str
    request_id: str | None = None


class AnalyzeResponse(BaseModel):
    request_id:  str | None
    model:       str
    version:     str
    signals:     dict[str, float]
    raw_outputs: dict[str, float] = {}
    latency_ms:  float


@app.get("/health")
def health():
    return {
        "status":  "ok",
        "service": "text-analyzer",
        "model":   MODEL_NAME,
        "version": MODEL_VERSION,
        "device":  DEVICE,
    }


@app.post("/analyze", response_model=AnalyzeResponse)
async def analyze(req: AnalyzeRequest, request: Request):
    # Labels propagated from the orchestrator. Defaults cover health probes
    # and direct curls — they shouldn't pollute the main {type, pipeline} cells.
    req_type = request.headers.get("X-Cmpe-Type",     "unknown")
    pipeline = request.headers.get("X-Cmpe-Pipeline", "unknown")

    t0 = time.perf_counter()
    REQ_TOTAL.labels(model=MODEL_NAME, version=MODEL_VERSION,
                     type=req_type, pipeline=pipeline).inc()

    assert _queue is not None, "batch worker not initialized"
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    await _queue.put(_QueueItem(req.text, future))
    signals = await future

    lat = (time.perf_counter() - t0) * 1000
    REQ_LAT.labels(model=MODEL_NAME, type=req_type, pipeline=pipeline).observe(lat / 1000)
    for signal, score in signals.items():
        SIGNAL_HIST.labels(model=MODEL_NAME, version=MODEL_VERSION,
                           signal=signal, group=get_group(signal),
                           type=req_type, pipeline=pipeline).observe(score)
    log.info(f"[{req.request_id}] {MODEL_NAME} v{MODEL_VERSION} {lat:.0f}ms")

    return AnalyzeResponse(
        request_id=req.request_id,
        model=MODEL_NAME,
        version=MODEL_VERSION,
        signals=signals,
        raw_outputs=signals,
        latency_ms=round(lat, 2),
    )
