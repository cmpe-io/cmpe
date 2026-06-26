from __future__ import annotations
import asyncio, hashlib, json, logging, os, time, uuid
from pathlib import Path
from threading import Lock
from concurrent.futures import ThreadPoolExecutor

import httpx
import yaml
from fastapi import UploadFile, File, Form

try:
    import psycopg2
    from psycopg2 import pool as psycopg2_pool
    _DB_AVAILABLE = True
except ImportError:
    _DB_AVAILABLE = False

_db_executor = ThreadPoolExecutor(max_workers=2)
_db_pool: "psycopg2_pool.ThreadedConnectionPool | None" = None
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from prometheus_client import Counter, Histogram, make_asgi_app
from pydantic import BaseModel, Field

log = logging.getLogger("orchestrator")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

STATE_FILE = Path(os.getenv("STATE_FILE", "/state/pipeline_state.yaml"))
FUSION_URL   = os.getenv("FUSION_URL",   "http://fusion:8000")
POLICY_URL   = os.getenv("POLICY_URL",   "http://policy-engine:8000")
DATABASE_URL = os.getenv("DATABASE_URL", "")

REQ_TOTAL      = Counter("cmpe_orch_requests_total",       "Requests",      ["action", "graph"])
REQ_LAT        = Histogram("cmpe_orch_request_dur_s",      "E2E latency")
NODE_LAT       = Histogram("cmpe_orch_node_dur_s",          "Node latency",  ["node", "order_id"])
NODE_SKIP      = Counter("cmpe_orch_node_skipped_total",   "Skipped",       ["node", "reason"])
ACTION_TOTAL   = Counter("cmpe_action_total",         "Action distribution",   ["action"])
MODALITY_TOTAL = Counter("cmpe_request_modality_total", "Modality distribution", ["modality"])
NODE_ACTIVE    = Counter("cmpe_node_activated_total", "Node activations",      ["node"])

# Per-pipeline metrics. Labels: pipeline name + slot (stable|canary). Slot
# label lets Grafana split a canary candidate from its stable counterpart.
PIPE_DECISION  = Counter("cmpe_pipeline_decisions_total", "Decisions per pipeline", ["pipeline", "slot", "action"])
PIPE_LAT       = Histogram("cmpe_pipeline_dur_s",         "Pipeline latency",        ["pipeline", "slot"])
PIPE_SIGNAL    = Histogram("cmpe_pipeline_signal",        "Signal score per pipeline", ["pipeline", "slot", "signal"],
              buckets=[0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0])

from signal_groups import SIGNAL_GROUPS, get_group

SIGNAL_ACTION  = Histogram("cmpe_signal_by_action", "Signal score by action", ["signal", "action", "group"],
              buckets=[0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0])

# Per-request orchestrator-level metrics. Labels capture the four values that
# identify a request in the response: modality, pipeline(s) it ran through,
# final action, and dominant signal. Together with the Counter rate, the two
# Histograms give heatmaps of confidence and end-to-end latency in Grafana,
# filterable by any combination of the four labels.
PREDICTIONS_TOTAL = Counter(
    "cmpe_predictions_total",
    "Predictions total per modality/pipeline/action/dominant_signal",
    ["modality", "pipeline", "action", "dominant_signal"],
)
PREDICTION_CONF = Histogram(
    "cmpe_prediction_confidence",
    "Prediction confidence per modality/pipeline/action/dominant_signal",
    ["modality", "pipeline", "action", "dominant_signal"],
    buckets=[0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0],
)
REQUEST_LATENCY = Histogram(
    "cmpe_request_latency_seconds",
    "End-to-end request latency per modality/pipeline/action/dominant_signal",
    ["modality", "pipeline", "action", "dominant_signal"],
    buckets=[0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0],
)


def _pipeline_label(active_graphs: list[str]) -> str:
    """Build the pipeline label value from active_graphs.

    active_graphs may contain '<name> (via ocr)' / '(via pdf)' suffixes from
    PDF / OCR fan-out — those are runtime annotations, not pipeline identities.
    Strip them, dedupe, sort, and join with comma so multimodal/pdf requests
    that pass through both pipelines get a stable, low-cardinality value like
    'image-pipeline-v1,text-pipeline-v1'.
    """
    names = set()
    for g in active_graphs:
        name = g.split(" (")[0]
        if name:
            names.add(name)
    return ",".join(sorted(names))

def _init_db_pool():
    """Initialize connection pool. Called once on startup."""
    global _db_pool
    if not _DB_AVAILABLE or not DATABASE_URL:
        return
    try:
        _db_pool = psycopg2_pool.ThreadedConnectionPool(
            minconn=1,
            maxconn=4,
            dsn=DATABASE_URL,
        )
        log.info("DB connection pool initialized (min=1, max=4)")
    except Exception as e:
        log.warning(f"Could not initialize DB pool: {e}")


def _save_prediction_sync(request_id: str, modality: str, action: str,
                           signals: dict, latency_ms: float):
    """Sync DB write — runs in thread pool, never blocks the event loop."""
    if not _db_pool:
        return
    import json
    conn = None
    try:
        conn = _db_pool.getconn()
        cur  = conn.cursor()
        cur.execute("""
            INSERT INTO predictions
              (request_id, modality, action, signals, latency_ms)
            VALUES (%s,%s,%s,%s,%s)
        """, (
            request_id, modality, action,
            json.dumps(signals),
            latency_ms,
        ))
        conn.commit()
        cur.close()
    except Exception as e:
        log.warning(f"Could not save prediction: {e}")
        if conn:
            conn.rollback()
    finally:
        if conn:
            _db_pool.putconn(conn)


def _save_prediction(request_id: str, modality: str, action: str,
                     signals: dict, latency_ms: float):
    """Fire-and-forget DB write via thread pool."""
    loop = asyncio.get_running_loop()
    loop.run_in_executor(
        _db_executor,
        _save_prediction_sync,
        request_id, modality, action, signals, latency_ms
    )


app = FastAPI(title="Orchestrator")
app.mount("/metrics", make_asgi_app())

# ── Persistent HTTP client ────────────────────────────────────────────────────
# Reused across requests so TCP/keepalive amortize over many calls (each
# /moderate fans out 4 parallel analyzer calls + fusion + policy). Per-request
# AsyncClient adds ~50–100ms of TCP setup per call. Limits chosen so the pool
# can absorb a few hundred concurrent in-flight analyzer calls.

_http: httpx.AsyncClient | None = None


def _http_client() -> httpx.AsyncClient:
    assert _http is not None, "http client not initialized (startup hook didn't run)"
    return _http


# ── In-memory state ───────────────────────────────────────────────────────────

_state:      dict = {}
_state_lock: Lock = Lock()


def _load_state() -> dict:
    return yaml.safe_load(STATE_FILE.read_text())


def _reload_state():
    fresh = _load_state()
    with _state_lock:
        _state.clear()
        _state.update(fresh)
    log.info("State reloaded")


def _get_state() -> dict:
    with _state_lock:
        return dict(_state)


@app.on_event("startup")
async def startup():
    global _http
    _http = httpx.AsyncClient(
        limits=httpx.Limits(
            max_connections=200,
            max_keepalive_connections=100,
            keepalive_expiry=30.0,
        ),
        timeout=httpx.Timeout(30.0),
    )
    _reload_state()
    _init_db_pool()


@app.on_event("shutdown")
async def shutdown():
    global _http
    if _http is not None:
        await _http.aclose()
        _http = None


@app.post("/reload")
async def reload_state(request: Request):
    """
    Reload pipeline state. If a JSON body is supplied (controller push), load it
    directly into memory — no dependency on ConfigMap volume propagation. With no
    body, re-read the mounted file (manual trigger / control-plane).
    """
    raw = await request.body()
    if raw:
        try:
            data = json.loads(raw)
        except Exception as e:
            log.error(f"reload push parse: {e}")
            raise HTTPException(400, "invalid state body")
        with _state_lock:
            _state.clear()
            _state.update(data)
        log.info("State reloaded (push)")
        return {"status": "reloaded", "source": "push"}
    _reload_state()
    return {"status": "reloaded", "source": "file"}


# ── Condition evaluator ───────────────────────────────────────────────────────

_OPS = {
    "gte": lambda a, b: a is not None and a >= b,
    "gt":  lambda a, b: a is not None and a > b,
    "lte": lambda a, b: a is not None and a <= b,
    "lt":  lambda a, b: a is not None and a < b,
    "eq":  lambda a, b: a == b,
}

def _get(data: dict, path: str):
    cur = data
    for p in path.split("."):
        cur = cur.get(p) if isinstance(cur, dict) else None
    return cur

def _condition_met(cond: dict | None, ctx: dict) -> bool:
    if not cond:
        return True
    if "modality" in cond:
        return ctx.get("modality") == cond["modality"]
    if "signal" in cond:
        return _OPS.get(cond["op"], lambda *_: False)(
            _get(ctx, cond["signal"]), cond["value"]
        )
    return True


# ── Graph executor ────────────────────────────────────────────────────────────

async def _run_node(nid: str, cfg: dict, payload: dict,
                    results: dict, http: httpx.AsyncClient,
                    analyzers: dict,
                    pipeline_name: str, req_type: str) -> None:
    order_id = str(cfg.get("order_id", 0))

    if not cfg.get("enabled", False):
        log.info(f"[{nid}] skipped (disabled)")
        NODE_SKIP.labels(node=nid, reason="disabled").inc()
        results[nid] = None
        return

    if not _condition_met(cfg.get("condition"), results):
        log.info(f"[{nid}] skipped (condition)")
        NODE_SKIP.labels(node=nid, reason="condition").inc()
        results[nid] = None
        return

    analyzer_url = analyzers[cfg["analyzer"]]["url"]

    # Build request — support input_from to take text from previous node
    text = payload.get("text")
    if cfg.get("input_from"):
        extracted = _get(results, cfg["input_from"])
        if extracted:
            # Combine original text with extracted (e.g. from OCR)
            text = " ".join(filter(None, [text, extracted]))

    req_body: dict = {"request_id": payload.get("request_id")}
    if text is not None:
        req_body["text"] = text
    if payload.get("image") is not None:
        req_body["image"] = payload["image"]
    if payload.get("pdf") is not None:
        req_body["pdf"] = payload["pdf"]

    # Propagate the original request type and the pipeline name so analyzers
    # can tag their metrics. req_type stays the user-facing modality across
    # PDF preprocessing (pdf-extracted text still carries type=pdf).
    headers = {
        "X-Cmpe-Type":     req_type,
        "X-Cmpe-Pipeline": pipeline_name,
    }

    t0 = time.perf_counter()
    try:
        r = await http.post(
            f"{analyzer_url}/analyze",
            json=req_body,
            headers=headers,
            timeout=cfg.get("timeout_s", 10.0),
        )
        r.raise_for_status()
        results[nid] = r.json()
    except Exception as e:
        log.error(f"[{nid}] {e}")
        if cfg.get("required", False):
            raise
        results[nid] = None

    elapsed = time.perf_counter() - t0
    NODE_LAT.labels(node=nid, order_id=order_id).observe(elapsed)
    log.info(f"[{nid}] order={order_id} done in {elapsed*1000:.0f}ms")


async def execute_graph(nodes: dict, analyzers: dict, payload: dict,
                        http: httpx.AsyncClient,
                        pipeline_name: str, req_type: str) -> dict:
    ordered = sorted(nodes.items(), key=lambda x: x[1].get("order_id", 99))
    results = {"modality": payload.get("modality", "text")}
    done: set[str] = set()
    pending = [nid for nid, _ in ordered]

    while pending:
        ready = [n for n in pending
                 if all(d in done for d in nodes[n].get("depends_on", []))]
        if not ready:
            break
        await asyncio.gather(*[
            _run_node(n, nodes[n], payload, results, http, analyzers,
                      pipeline_name, req_type)
            for n in ready
        ])
        for n in ready:
            done.add(n)
            pending.remove(n)

    return results


def _select_primary(state: dict, modality: str, request_id: str) -> tuple[str, dict]:
    """
    Pick the pipeline serving `modality`. With both a stable and a canary slot,
    route deterministically by sha1(request_id) % (stable_w + canary_w) so the
    same request always lands on the same version. If only one slot is filled
    (or canary weight is 0), that one wins. Returns (graph_name, nodes).
    """
    candidates = sorted(
        [(name, g) for name, g in state.get("graphs", {}).items()
         if g.get("modality") == modality and g.get("slot") in ("stable", "canary")],
        key=lambda x: x[0],
    )
    if not candidates:
        return modality, {}
    if len(candidates) == 1:
        name, g = candidates[0]
        return name, g.get("nodes", {})

    total = sum(max(0, int(g.get("weight", 0))) for _, g in candidates)
    if total <= 0:
        name, g = candidates[0]
        return name, g.get("nodes", {})

    bucket = int(hashlib.sha1((request_id or "").encode()).hexdigest(), 16) % total
    acc = 0
    for name, g in candidates:
        acc += max(0, int(g.get("weight", 0)))
        if bucket < acc:
            return name, g.get("nodes", {})
    name, g = candidates[-1]
    return name, g.get("nodes", {})


async def run_pipelines(state: dict, payload: dict,
                        http: httpx.AsyncClient) -> tuple[dict, list[str]]:
    """
    Select and run the correct pipeline(s) based on modality.
    Returns merged node_results and list of active graph ids.
    """
    modality  = payload.get("modality", "text")
    # req_type is the user-facing request type and is preserved across PDF
    # preprocessing — extracted text/images still report type=pdf in metrics.
    req_type  = modality
    request_id = payload.get("request_id", "")
    analyzers = state["analyzers"]
    merged    = {}
    active_graphs = []

    # Resolve the primary graph per modality once per request (deterministic
    # under split). Reused below so pdf/image composition stays consistent.
    text_name,  text_nodes_all  = _select_primary(state, "text",  request_id)
    image_name, image_nodes_all = _select_primary(state, "image", request_id)

    if modality == "text":
        # Run text-pipeline only
        result = await execute_graph(text_nodes_all, analyzers, payload, http,
                                     text_name, req_type)
        merged.update(result)
        active_graphs.append(text_name)

    elif modality == "pdf":
        # Step 1: Run OCR to extract text and images from PDF
        ocr_nodes = {k: v for k, v in image_nodes_all.items()
                     if v.get("model") == "ocr"}
        ocr_result = await execute_graph(ocr_nodes, analyzers, payload, http,
                                         image_name, req_type)
        merged.update(ocr_result)
        active_graphs.append(image_name)

        # Get OCR output
        ocr_text       = None
        extracted_images = []
        for nid, result in ocr_result.items():
            if isinstance(result, dict):
                if result.get("extracted_text"):
                    ocr_text = result["extracted_text"]
                extracted_images = result.get("extracted_images", [])

        # Step 2: Run text-pipeline on extracted text
        if ocr_text:
            log.info(f"PDF: OCR found text ({len(ocr_text)} chars), running text-pipeline")
            text_payload = {**payload, "text": ocr_text, "modality": "text"}
            text_result  = await execute_graph(text_nodes_all, analyzers, text_payload, http,
                                               text_name, req_type)
            for k, v in text_result.items():
                merged[k] = v
            active_graphs.append(f"{text_name} (via ocr)")

        # Step 3: Run full image-pipeline on each extracted image
        if extracted_images:
            log.info(f"PDF: {len(extracted_images)} images found, running image-pipeline on each")
            image_nodes = {k: v for k, v in image_nodes_all.items()
                          if v.get("model") != "ocr"}
            for i, img_b64 in enumerate(extracted_images):
                img_payload   = {**payload, "image": img_b64, "modality": "image", "pdf": None}
                image_result  = await execute_graph(image_nodes, analyzers, img_payload, http,
                                                    image_name, req_type)
                for k, v in image_result.items():
                    if isinstance(v, dict) and "signals" in v:
                        if k in merged and isinstance(merged[k], dict) and "signals" in merged[k]:
                            # Merge via MAX
                            for sig, score in v["signals"].items():
                                merged[k]["signals"][sig] = max(merged[k]["signals"].get(sig, 0.0), score)
                        else:
                            merged[k] = v
            tag = f"{image_name} (via pdf)"
            if tag not in active_graphs:
                active_graphs.append(tag)

    elif modality == "image":
        # Run image-pipeline
        # If OCR finds text — also run text-pipeline with that text
        image_result = await execute_graph(image_nodes_all, analyzers, payload, http,
                                           image_name, req_type)
        merged.update(image_result)
        active_graphs.append(image_name)

        # Check if OCR found text
        ocr_text = None
        for nid, result in image_result.items():
            if isinstance(result, dict) and result.get("extracted_text"):
                ocr_text = result["extracted_text"]
                break

        if ocr_text:
            log.info(f"OCR found text, running text-pipeline on extracted text")
            text_payload = {**payload, "text": ocr_text, "modality": "text"}
            text_result = await execute_graph(text_nodes_all, analyzers, text_payload, http,
                                              text_name, req_type)
            for k, v in text_result.items():
                if k != "modality":
                    merged[k] = v
            active_graphs.append(f"{text_name} (via ocr)")

    elif modality == "multimodal":
        # Run both pipelines in parallel
        text_result, image_result = await asyncio.gather(
            execute_graph(text_nodes_all,  analyzers, payload, http,
                          text_name,  req_type),
            execute_graph(image_nodes_all, analyzers, payload, http,
                          image_name, req_type),
        )
        merged.update(text_result)
        merged.update(image_result)
        active_graphs.extend([text_name, image_name])

        # Check if OCR found additional text
        ocr_text = None
        for nid, result in image_result.items():
            if isinstance(result, dict) and result.get("extracted_text"):
                ocr_text = result["extracted_text"]
                break

        if ocr_text:
            # Combine with existing request text
            combined_text = " ".join(filter(None, [payload.get("text"), ocr_text]))
            log.info(f"OCR found additional text in multimodal request")
            text_payload = {**payload, "text": combined_text, "modality": "text"}
            ocr_text_result = await execute_graph(text_nodes_all, analyzers, text_payload, http,
                                                  text_name, req_type)
            for k, v in ocr_text_result.items():
                if k != "modality":
                    merged[k] = v

    merged["modality"] = modality
    return merged, active_graphs


# ── API ───────────────────────────────────────────────────────────────────────

class ModRequest(BaseModel):
    text:       str | None = None
    image:      str | None = None   # base64 encoded image
    pdf:        str | None = None   # base64 encoded PDF
    modality:   str = "text"
    request_id: str = Field(default_factory=lambda: str(uuid.uuid4()))

class ModResponse(BaseModel):
    request_id:      str
    action:          str
    signals:         dict[str, float]   # all raw labels merged via MAX
    confidence:      float
    dominant_signal: str
    active_nodes:    list[str]
    active_graphs:   list[str]
    model_outputs:   dict[str, dict] = {}
    latency_ms:      float


@app.get("/health")
def health():
    return {"status": "ok", "service": "orchestrator"}


@app.get("/state")
def get_state():
    state = _get_state()
    result = {}
    for gid, graph in state.get("graphs", {}).items():
        nodes = graph.get("nodes", {})
        result[gid] = {
            nid: {
                "order_id": cfg.get("order_id"),
                "enabled":  cfg.get("enabled"),
                "model":    cfg.get("model"),
                "version":  cfg.get("version"),
            }
            for nid, cfg in sorted(nodes.items(), key=lambda x: x[1].get("order_id", 99))
        }
    return {"active_graph": state.get("active_graph"), "graphs": result}


async def _decide(node_results: dict, request_id: str,
                  http: httpx.AsyncClient) -> tuple[dict, dict]:
    """node_results -> fusion -> policy. Returns (profile, decision). Raises on error."""
    fr = await http.post(f"{FUSION_URL}/fuse",
                         json={"node_results": node_results, "request_id": request_id},
                         timeout=5.0)
    fr.raise_for_status()
    profile = fr.json()
    profile["active_nodes"] = [nid for nid, r in node_results.items()
                               if isinstance(r, dict) and "signals" in r]
    pr = await http.post(f"{POLICY_URL}/evaluate",
                         json={"signals": profile["signals"], "request_id": request_id},
                         timeout=3.0)
    pr.raise_for_status()
    return profile, pr.json()


@app.post("/moderate", response_model=ModResponse)
async def moderate(req: ModRequest, background_tasks: BackgroundTasks):
    t0    = time.perf_counter()
    state = _get_state()
    pl    = req.model_dump()

    http = _http_client()
    node_results, active_graphs = await run_pipelines(state, pl, http)

    try:
        profile, decision = await _decide(node_results, req.request_id, http)
    except Exception as e:
        log.error(f"decide (fusion/policy): {e}")
        raise HTTPException(502, "fusion/policy unavailable")

    lat = (time.perf_counter() - t0) * 1000
    REQ_TOTAL.labels(action=decision["action"], graph=req.modality).inc()
    REQ_LAT.observe(lat / 1000)
    ACTION_TOTAL.labels(action=decision["action"]).inc()
    MODALITY_TOTAL.labels(modality=req.modality).inc()
    for node in profile.get("active_nodes", []):
        NODE_ACTIVE.labels(node=node).inc()
    # Record signal scores labeled with final action
    for signal, score in profile.get("signals", {}).items():
        SIGNAL_ACTION.labels(signal=signal, action=decision["action"], group=get_group(signal)).observe(score)
    _save_prediction(req.request_id, req.modality, decision["action"], profile["signals"], round(lat, 2))

    # Per-pipeline metrics for the served pipeline. Under split this is the
    # slot (stable or canary) the request was routed to.
    primary_pipeline = _select_primary(state, req.modality, req.request_id)[0]
    served_slot = state.get("graphs", {}).get(primary_pipeline, {}).get("slot", "stable")
    PIPE_DECISION.labels(pipeline=primary_pipeline, slot=served_slot, action=decision["action"]).inc()
    PIPE_LAT.labels(pipeline=primary_pipeline, slot=served_slot).observe(lat / 1000)
    for signal, score in profile.get("signals", {}).items():
        PIPE_SIGNAL.labels(pipeline=primary_pipeline, slot=served_slot, signal=signal).observe(score)

    # Per-request orchestrator-level metrics — confidence + latency + count
    # labeled with the four values that identify a moderation decision in the
    # response. Same labels across all three so Grafana panels can be joined.
    pipeline_label = _pipeline_label(active_graphs)
    confidence     = float(profile.get("confidence", 0.0))
    dominant       = profile.get("dominant_signal", "none")
    labels = {
        "modality":        req.modality,
        "pipeline":        pipeline_label,
        "action":          decision["action"],
        "dominant_signal": dominant,
    }
    PREDICTIONS_TOTAL.labels(**labels).inc()
    PREDICTION_CONF.labels(**labels).observe(confidence)
    REQUEST_LATENCY.labels(**labels).observe(lat / 1000)

    # Collect raw model outputs (use raw_outputs if available)
    model_outputs = {}
    for nid, result in node_results.items():
        if isinstance(result, dict) and "signals" in result:
            model_outputs[nid] = result.get("raw_outputs") or result["signals"]

    return ModResponse(
        request_id=req.request_id,
        action=decision["action"],
        signals=profile["signals"],
        confidence=profile.get("confidence", 0.0),
        dominant_signal=profile.get("dominant_signal", "none"),
        active_nodes=profile.get("active_nodes", []),
        active_graphs=active_graphs,
        model_outputs=model_outputs,
        latency_ms=round(lat, 2),
    )

@app.post("/moderate/file", response_model=ModResponse)
async def moderate_file(
    background_tasks: BackgroundTasks,
    file:     UploadFile = File(...),
    modality: str | None = Form(default=None),
):
    """
    Accept file upload and route to appropriate pipeline.
    Supported: .txt, .pdf, .jpg, .jpeg, .png, .webp, .avif, .heic
    """
    import base64
    file_bytes = await file.read()
    filename   = (file.filename or "").lower()

    # Auto-detect modality from filename if not provided
    if modality is None:
        if filename.endswith(".txt"):
            modality = "text"
        elif filename.endswith(".pdf"):
            modality = "pdf"
        elif any(filename.endswith(ext) for ext in [".jpg", ".jpeg", ".png", ".webp", ".avif", ".heic"]):
            modality = "image"
        else:
            # Try detect from content
            if file_bytes[:4] == b'%PDF':
                modality = "pdf"
            elif file_bytes[:3] in [b'\xff\xd8\xff', b'\x89PN']:
                modality = "image"
            else:
                modality = "text"

    # Build request based on modality
    import uuid
    request_id = str(uuid.uuid4())

    if modality == "text":
        req = ModRequest(
            text=file_bytes.decode("utf-8", errors="replace"),
            modality="text",
            request_id=request_id,
        )
    elif modality == "pdf":
        req = ModRequest(
            pdf=base64.b64encode(file_bytes).decode(),
            modality="pdf",
            request_id=request_id,
        )
    elif modality == "image":
        req = ModRequest(
            image=base64.b64encode(file_bytes).decode(),
            modality="image",
            request_id=request_id,
        )
    else:
        from fastapi import HTTPException
        raise HTTPException(400, f"Unsupported modality: {modality}")

    return await moderate(req, background_tasks)

