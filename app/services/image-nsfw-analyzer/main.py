"""
Image NSFW Analyzer
-------------------
Analyzes images for NSFW content using a ViT-based classifier.
Supported formats: JPEG, PNG, WebP, AVIF, HEIC
"""
from __future__ import annotations
import asyncio, logging, os, time, warnings
from pathlib import Path

import yaml
import torch
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Histogram, make_asgi_app
from pydantic import BaseModel
from transformers import AutoImageProcessor, AutoModelForImageClassification

from image_utils import decode_image, ImageError, SUPPORTED_FORMATS

warnings.filterwarnings("ignore", category=FutureWarning, module="huggingface_hub")

log = logging.getLogger("image-nsfw-analyzer")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

MODEL_ROOT    = Path(os.getenv("MODEL_ROOT",    "/models"))
MODEL_NAME    = os.getenv("MODEL_NAME",         "image-nsfw")
MODEL_VERSION = os.getenv("MODEL_VERSION",      "1")
DEVICE        = "cuda" if torch.cuda.is_available() else "cpu"
ANALYZER_ID   = "image-nsfw-analyzer"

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

log.info(f"Loading {MODEL_NAME} v{MODEL_VERSION} on {DEVICE}")
_extractor = AutoImageProcessor.from_pretrained(str(model_path), local_files_only=True)
_model     = AutoModelForImageClassification.from_pretrained(
    str(model_path), local_files_only=True
).to(DEVICE)
_model.eval()
log.info(f"Model {MODEL_NAME} v{MODEL_VERSION} ready")

# ── Inference ─────────────────────────────────────────────────────────────────

LABEL_MAP = {
    "nsfw":     "sexual_content",
    "sfw":      None,
    "normal":   None,
    "nude":     "nudity",
    "sexy":     "sexual_content",
    "porn":     "sexual_content",
    "hentai":   "sexual_content",
    "neutral":  None,
    "drawings": None,
}

def infer_batch(imgs: list) -> list[dict[str, float]]:
    """Run inference on a batch of images and return one signals dict per input.

    The HF image processor accepts a list of PIL images and returns one
    pre-padded tensor; one forward gives [batch, num_labels] logits which we
    split back per input.
    """
    inputs = _extractor(images=imgs, return_tensors="pt").to(DEVICE)
    with torch.no_grad():
        logits = _model(**inputs).logits                # [batch, num_labels]
        probs_batch = torch.softmax(logits, dim=-1).cpu().tolist()

    id2label = _model.config.id2label
    out: list[dict[str, float]] = []
    for probs in probs_batch:
        if isinstance(probs, float):
            probs = [probs]
        signals = {s: 0.0 for s in meta["signals"]}
        for i, prob in enumerate(probs):
            label  = id2label[i].lower()
            signal = LABEL_MAP.get(label)
            if signal and signal in signals:
                signals[signal] = max(signals[signal], float(prob))
        out.append({k: round(v, 4) for k, v in signals.items()})
    return out

# ── Metrics ───────────────────────────────────────────────────────────────────

REQ_TOTAL   = Counter("cmpe_image_nsfw_requests_total", "Requests",
                      ["model", "version", "type", "pipeline"])
REQ_LAT     = Histogram("cmpe_image_nsfw_request_dur_s",  "Latency",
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
# /analyze decodes the image, then enqueues (pil_image, fmt, future). The
# worker batches up to BATCH_MAX_SIZE within BATCH_MAX_WAIT_MS, runs
# infer_batch() in a thread, and resolves each future with its signals.
# Image decoding stays in the request handler because it's per-input work
# and benefits from FastAPI's request-level error handling.

BATCH_MAX_SIZE    = int(os.getenv("BATCH_MAX_SIZE", "16"))
BATCH_MAX_WAIT_S  = float(os.getenv("BATCH_MAX_WAIT_MS", "10")) / 1000.0

_queue: asyncio.Queue | None = None


class _QueueItem:
    __slots__ = ("img", "fmt", "future")
    def __init__(self, img, fmt: str, future: asyncio.Future) -> None:
        self.img    = img
        self.fmt    = fmt
        self.future = future


async def _batch_worker() -> None:
    assert _queue is not None
    loop = asyncio.get_running_loop()
    while True:
        first = await _queue.get()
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
            imgs    = [item.img for item in batch]
            results = await loop.run_in_executor(None, infer_batch, imgs)
            for item, signals in zip(batch, results):
                if not item.future.done():
                    item.future.set_result(signals)
        except Exception as e:
            log.exception(f"batch worker failed (size={len(batch)}): {e}")
            for item in batch:
                if not item.future.done():
                    item.future.set_exception(e)

# ── API ───────────────────────────────────────────────────────────────────────

app = FastAPI(title=f"Image NSFW Analyzer [{MODEL_NAME} v{MODEL_VERSION}]")
app.mount("/metrics", make_asgi_app())


class AnalyzeRequest(BaseModel):
    image:      str
    request_id: str | None = None


class AnalyzeResponse(BaseModel):
    request_id: str | None
    model:      str
    version:    str
    signals:    dict[str, float]
    latency_ms: float


@app.get("/health")
def health():
    return {
        "status":            "ok",
        "service":           "image-nsfw-analyzer",
        "model":             MODEL_NAME,
        "version":           MODEL_VERSION,
        "device":            DEVICE,
        "supported_formats": sorted(SUPPORTED_FORMATS),
    }


@app.on_event("startup")
async def _startup() -> None:
    global _queue
    _queue = asyncio.Queue()
    asyncio.create_task(_batch_worker())
    log.info(
        f"Batch worker started (max_size={BATCH_MAX_SIZE}, "
        f"max_wait_ms={BATCH_MAX_WAIT_S * 1000:.0f})"
    )


@app.post("/analyze")
async def analyze(req: AnalyzeRequest, request: Request):
    req_type = request.headers.get("X-Cmpe-Type",     "unknown")
    pipeline = request.headers.get("X-Cmpe-Pipeline", "unknown")

    t0 = time.perf_counter()
    REQ_TOTAL.labels(model=MODEL_NAME, version=MODEL_VERSION,
                     type=req_type, pipeline=pipeline).inc()

    try:
        img, fmt = decode_image(req.image, ANALYZER_ID)
    except ImageError as e:
        log.warning(f"[{req.request_id}] {e.error_code}: {e.message}")
        return JSONResponse(status_code=422, content={
            "error":      e.error_code,
            "message":    e.message,
            "request_id": req.request_id,
        })

    assert _queue is not None, "batch worker not initialized"
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    await _queue.put(_QueueItem(img, fmt, future))
    signals = await future

    lat = (time.perf_counter() - t0) * 1000
    REQ_LAT.labels(model=MODEL_NAME, type=req_type, pipeline=pipeline).observe(lat / 1000)
    for signal, score in signals.items():
        SIGNAL_HIST.labels(model=MODEL_NAME, version=MODEL_VERSION,
                           signal=signal, group=get_group(signal),
                           type=req_type, pipeline=pipeline).observe(score)
    log.info(f"[{req.request_id}] {MODEL_NAME} v{MODEL_VERSION} fmt={fmt} {lat:.0f}ms")

    return AnalyzeResponse(
        request_id=req.request_id,
        model=MODEL_NAME,
        version=MODEL_VERSION,
        signals=signals,
        latency_ms=round(lat, 2),
    )
