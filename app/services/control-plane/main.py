from __future__ import annotations
import logging, os
from pathlib import Path
from threading import Lock

import httpx
import yaml
from fastapi import FastAPI, Depends, Header, HTTPException
from prometheus_client import Counter, Gauge, make_asgi_app
from pydantic import BaseModel, Field

log = logging.getLogger("control-plane")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

STATE_FILE       = Path(os.getenv("STATE_FILE",       "/state/pipeline_state.yaml"))
MANIFEST_FILE    = Path(os.getenv("MANIFEST_FILE",    "/manifest/manifest.yaml"))
ADMIN_TOKEN      = os.getenv("ADMIN_TOKEN",            "changeme")
ORCHESTRATOR_URL = os.getenv("ORCHESTRATOR_URL",       "http://orchestrator:8000")
NAMESPACE        = os.getenv("NAMESPACE",              "cmpe")

PIPELINE_CM   = os.getenv("PIPELINE_CONFIGMAP", "cmpe-pipeline")
PIPELINE_KEY  = os.getenv("PIPELINE_KEY",       "pipeline_state.yaml")

_lock = Lock()
OPS            = Counter("cmpe_cp_ops_total",       "Admin ops",                     ["op"])
CANARY_WEIGHT  = Gauge(  "cmpe_canary_weight",      "Current weight by modality/slot", ["modality", "slot"])
CANARY_CHANGES = Counter("cmpe_canary_changes_total", "Canary weight changes",       ["modality"])


# ── Kubernetes client (lazy) ─────────────────────────────────────────────────
_k8s_core_cli = None
def _k8s_core():
    global _k8s_core_cli
    if _k8s_core_cli is None:
        from kubernetes import client, config
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        _k8s_core_cli = client.CoreV1Api()
    return _k8s_core_cli


def _read_pipeline_state() -> dict:
    """Read the pipeline_state YAML from the rendered ConfigMap."""
    cm = _k8s_core().read_namespaced_config_map(PIPELINE_CM, NAMESPACE)
    raw = (cm.data or {}).get(PIPELINE_KEY)
    if not raw:
        raise HTTPException(503, f"ConfigMap {PIPELINE_CM} has no key {PIPELINE_KEY} yet")
    return yaml.safe_load(raw)


def _write_pipeline_state(state: dict):
    """Patch only the pipeline_state.yaml key in the ConfigMap."""
    from kubernetes import client as kclient
    body = {"data": {PIPELINE_KEY: yaml.safe_dump(state, sort_keys=False)}}
    try:
        _k8s_core().patch_namespaced_config_map(PIPELINE_CM, NAMESPACE, body)
    except kclient.ApiException as e:
        raise HTTPException(500, f"failed to patch {PIPELINE_CM}: {e.reason}")


def _load_manifest() -> dict:
    """Read the chart manifest from the mounted ConfigMap volume."""
    if not MANIFEST_FILE.exists():
        raise HTTPException(503, f"manifest not mounted at {MANIFEST_FILE}")
    return yaml.safe_load(MANIFEST_FILE.read_text())


# ── /state and /reload (orchestrator state hot-reload) ────────────────

def _read()    -> dict: return yaml.safe_load(STATE_FILE.read_text())
def _write(s): STATE_FILE.write_text(yaml.dump(s, default_flow_style=False, sort_keys=False))

def _auth(x_admin_token: str = Header(...)):
    if x_admin_token != ADMIN_TOKEN:
        raise HTTPException(403, "forbidden")

def _notify_orchestrator(payload: dict | None = None):
    """POST /reload to orchestrator. Optionally include the full state to push directly."""
    try:
        r = httpx.post(f"{ORCHESTRATOR_URL}/reload", json=payload, timeout=5.0)
        if r.status_code == 200:
            log.info("Orchestrator reloaded")
        else:
            log.warning(f"Orchestrator reload returned {r.status_code}")
    except Exception as e:
        log.warning(f"Could not notify orchestrator: {e}")


app = FastAPI(title="Control Plane")
app.mount("/metrics", make_asgi_app())


@app.on_event("startup")
def init_metrics():
    """Initialize CANARY_WEIGHT gauges from the current pipeline_state, if any."""
    try:
        state = _read_pipeline_state()
        for name, g in (state.get("graphs") or {}).items():
            modality = g.get("modality")
            slot     = g.get("slot")
            weight   = g.get("weight")
            if modality and slot and weight is not None:
                CANARY_WEIGHT.labels(modality=modality, slot=slot).set(int(weight))
    except Exception as e:
        log.info(f"startup: could not seed canary gauges yet: {e}")


@app.get("/health")
def health():
    return {"status": "ok", "service": "control-plane"}


@app.get("/state")
def get_state():
    return _read()


@app.post("/reload")
def trigger_reload(_=Depends(_auth)):
    _notify_orchestrator()
    OPS.labels(op="reload").inc()
    return {"status": "reload triggered"}


# ── Canary control ──────────────────────────────────────────────────────────
# Manifest defines topology: which pipelines are stable/canary per modality.
# Runtime weights live in the cmpe-pipeline ConfigMap (rendered by the
# controller, patched here). POST /canary updates the canary weight and the
# stable weight is set to (100 - percent) atomically.

class CanarySet(BaseModel):
    modality: str = Field(..., description="text|image|pdf|multimodal")
    percent:  int = Field(..., ge=0, le=100, description="Canary weight 0..100. Stable gets 100-percent.")


def _projection(state: dict, manifest: dict) -> list[dict]:
    """Project the current pipeline_state through the manifest's split topology."""
    graphs = state.get("graphs") or {}
    out = []
    for modality, slots in (manifest.get("splits") or {}).items():
        row: dict = {"modality": modality, "stable": None, "canary": None}
        for slot_name in ("stable", "canary"):
            slot = slots.get(slot_name)
            if not slot:
                continue
            pname = slot["pipeline"]
            row[slot_name] = {
                "pipeline": pname,
                "weight":   int(graphs.get(pname, {}).get("weight", slot.get("weight", 0))),
            }
        out.append(row)
    return out


@app.get("/canary")
def canary_list():
    """Return current weights for every modality, projected through manifest topology."""
    manifest = _load_manifest()
    state    = _read_pipeline_state()
    OPS.labels(op="canary_list").inc()
    return {"items": _projection(state, manifest)}


@app.post("/canary")
def canary_set(req: CanarySet, _=Depends(_auth)):
    """Set canary weight for a modality. Stable weight is set to 100-percent."""
    manifest = _load_manifest()
    splits   = manifest.get("splits") or {}
    slots    = splits.get(req.modality)
    if not slots:
        raise HTTPException(404, f"modality '{req.modality}' not in manifest.splits")

    stable_slot = slots.get("stable")
    canary_slot = slots.get("canary")
    if not stable_slot or not canary_slot:
        raise HTTPException(
            400,
            f"modality '{req.modality}' has no canary defined in manifest "
            f"(stable={bool(stable_slot)}, canary={bool(canary_slot)})"
        )

    stable_name = stable_slot["pipeline"]
    canary_name = canary_slot["pipeline"]
    stable_w    = 100 - req.percent
    canary_w    = req.percent

    with _lock:
        state  = _read_pipeline_state()
        graphs = state.setdefault("graphs", {})
        if stable_name not in graphs or canary_name not in graphs:
            raise HTTPException(
                503,
                f"pipeline_state not ready: missing {stable_name!r} or {canary_name!r}"
            )
        graphs[stable_name]["weight"] = stable_w
        graphs[stable_name]["slot"]   = "stable"
        graphs[canary_name]["weight"] = canary_w
        graphs[canary_name]["slot"]   = "canary"
        _write_pipeline_state(state)

    # Push the new state to orchestrator pods so they don't wait on the mount
    # to propagate. _notify_orchestrator silently logs failures — best effort.
    _notify_orchestrator(state)

    CANARY_WEIGHT.labels(modality=req.modality, slot="stable").set(stable_w)
    CANARY_WEIGHT.labels(modality=req.modality, slot="canary").set(canary_w)
    CANARY_CHANGES.labels(modality=req.modality).inc()
    OPS.labels(op="canary_set").inc()
    log.info(f"canary {req.modality}: stable={stable_w}, canary={canary_w}")

    return {
        "modality": req.modality,
        "stable":   {"pipeline": stable_name, "weight": stable_w},
        "canary":   {"pipeline": canary_name, "weight": canary_w},
    }
