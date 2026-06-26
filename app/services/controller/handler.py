"""
CMPE pipeline controller.

Watches ModerationGraph custom resources and keeps the cmpe-pipeline ConfigMap
in sync with them, filtered by the chart manifest. The orchestrator reads
that ConfigMap exactly as before — it knows nothing about CRs or the manifest.

Sources of truth:
  - manifest.yaml (mounted from the cmpe-manifest ConfigMap): topology — which
    graphs are active and which slot (stable/canary) they fill per modality.
  - ModerationGraph CRs: structural definitions only (nodes, modality).
  - Live weights: kept in the rendered pipeline_state ConfigMap and preserved
    across reconciles so canary changes are not wiped by CR edits. They are
    only initialized from manifest.splits on the very first render (when the
    pipeline_state ConfigMap does not yet exist).
"""
import os
import time

import kopf
import requests
import yaml
from kubernetes import client, config

NAMESPACE       = os.getenv("NAMESPACE", "cmpe")
CONFIGMAP_NAME  = os.getenv("CONFIGMAP_NAME", "cmpe-pipeline")
CONFIGMAP_KEY   = os.getenv("CONFIGMAP_KEY", "pipeline_state.yaml")
MANIFEST_CM     = os.getenv("MANIFEST_CONFIGMAP", "cmpe-manifest")
MANIFEST_KEY    = os.getenv("MANIFEST_KEY", "manifest.yaml")
ORCH_LABEL      = os.getenv("ORCH_LABEL", "app.kubernetes.io/name=orchestrator")
ORCH_PORT       = int(os.getenv("ORCH_PORT", "8000"))
RELOAD_TIMEOUT  = float(os.getenv("RELOAD_TIMEOUT_S", "30"))

GROUP, VERSION, PLURAL = "cmpe.io", "v1alpha1", "moderationgraphs"

try:
    config.load_incluster_config()
except config.ConfigException:
    config.load_kube_config()

core   = client.CoreV1Api()
custom = client.CustomObjectsApi()


# ── liveness probe (served by kopf's built-in HTTP server, see Dockerfile) ─────

@kopf.on.probe(id='alive')
def alive(**_):
    """Returned by kopf on /healthz when the operator loop is alive."""
    return {"status": "ok"}


# ── manifest + state loading ────────────────────────────────────────────────

def load_manifest() -> dict:
    """Read the chart manifest from the mounted ConfigMap."""
    cm = core.read_namespaced_config_map(MANIFEST_CM, NAMESPACE)
    raw = (cm.data or {}).get(MANIFEST_KEY)
    if not raw:
        raise RuntimeError(f"ConfigMap {MANIFEST_CM} has no key {MANIFEST_KEY}")
    return yaml.safe_load(raw)


def load_existing_state() -> dict | None:
    """Return the previously rendered pipeline_state if the ConfigMap exists, else None."""
    try:
        cm = core.read_namespaced_config_map(CONFIGMAP_NAME, NAMESPACE)
        raw = (cm.data or {}).get(CONFIGMAP_KEY)
        return yaml.safe_load(raw) if raw else None
    except client.ApiException as e:
        if e.status == 404:
            return None
        raise


# ── rendering ───────────────────────────────────────────────────────────────

def render_state() -> dict:
    """
    Build pipeline_state.yaml from CRs referenced by the manifest.
    Weights are preserved from the previous pipeline_state if it exists;
    otherwise they come from manifest.splits as the initial defaults.
    """
    manifest = load_manifest()
    active_names = {p["name"] for p in (manifest.get("pipelines") or [])}

    crs = custom.list_namespaced_custom_object(
        GROUP, VERSION, NAMESPACE, PLURAL).get("items", [])

    prev_state = load_existing_state() or {}
    prev_graphs = prev_state.get("graphs") or {}

    graphs, analyzers = {}, {}
    for cr in crs:
        name = cr["metadata"]["name"]
        if name not in active_names:
            continue
        spec = cr.get("spec", {}) or {}
        nodes_out = {}
        for node_name, n in (spec.get("nodes") or {}).items():
            analyzer = n["analyzer"]
            analyzers[analyzer] = {"url": f"http://{analyzer}:{ORCH_PORT}"}
            nodes_out[node_name] = {
                "order_id":   n["order"],
                "analyzer":   analyzer,
                "model":      n["model"],
                "version":    str(n["version"]),
                "enabled":    n.get("enabled", True),
                "depends_on": n.get("dependsOn", []) or [],
                "condition":  n.get("condition", None),
                "timeout_s":  float(n.get("timeoutSeconds", 10)),
                "required":   n.get("required", False),
            }
        graphs[name] = {
            "nodes":    nodes_out,
            "modality": spec.get("modality"),
            # weight is filled in below from prev state or manifest defaults.
        }

    # Fill in weights per the topology in manifest.splits.
    for modality, slots in (manifest.get("splits") or {}).items():
        for slot_name in ("stable", "canary"):
            slot = slots.get(slot_name)
            if not slot:
                continue
            pname = slot["pipeline"]
            if pname not in graphs:
                continue  # graph in manifest.splits but not in pipelines list — skip
            default_w = int(slot.get("weight", 0))
            prev_w = prev_graphs.get(pname, {}).get("weight")
            graphs[pname]["weight"] = int(prev_w) if prev_w is not None else default_w
            graphs[pname]["slot"]   = slot_name

    return {"analyzers": analyzers, "graphs": graphs}


# ── ConfigMap write ────────────────────────────────────────────────────────

def write_configmap(state: dict):
    body = {
        "metadata": {"name": CONFIGMAP_NAME,
                     "labels": {"app.kubernetes.io/part-of": "cmpe",
                                "app.kubernetes.io/managed-by": "cmpe-controller"}},
        "data": {CONFIGMAP_KEY: yaml.safe_dump(state, sort_keys=False)},
    }
    try:
        core.replace_namespaced_config_map(CONFIGMAP_NAME, NAMESPACE, body)
    except client.ApiException as e:
        if e.status == 404:
            core.create_namespaced_config_map(NAMESPACE, body)
        else:
            raise


# ── reload fan-out (replica-safe, verified) ──────────────────────────────────

def _view_from_desired(state: dict) -> dict:
    """Comparable view from the full pipeline_state (graphs[gid].nodes[nid])."""
    out: dict = {}
    for gid, g in state.get("graphs", {}).items():
        for nid, c in (g.get("nodes") or {}).items():
            out.setdefault(gid, {})[nid] = {
                "order_id": c.get("order_id"), "enabled": c.get("enabled"),
                "model": c.get("model"), "version": c.get("version")}
    return out

def _view_from_state(resp: dict) -> dict:
    """Comparable view from orchestrator /state (graphs[gid][nid], already summarized)."""
    out: dict = {}
    for gid, nodes in (resp.get("graphs") or {}).items():
        for nid, c in nodes.items():
            out.setdefault(gid, {})[nid] = {
                "order_id": c.get("order_id"), "enabled": c.get("enabled"),
                "model": c.get("model"), "version": c.get("version")}
    return out

def reload_orchestrator(state: dict, logger):
    pods = core.list_namespaced_pod(NAMESPACE, label_selector=ORCH_LABEL).items
    targets = [p.status.pod_ip for p in pods
               if p.status.phase == "Running" and p.status.pod_ip]
    if not targets:
        logger.warning("no running orchestrator pods to reload yet")
        return

    want = _view_from_desired(state)
    deadline = time.time() + RELOAD_TIMEOUT
    pending = set(targets)
    while pending and time.time() < deadline:
        for ip in list(pending):
            base = f"http://{ip}:{ORCH_PORT}"
            try:
                # Push the rendered state directly — the orchestrator loads it into
                # memory synchronously, so this does not depend on the ConfigMap
                # volume having propagated to the pod yet.
                requests.post(f"{base}/reload", json=state, timeout=5).raise_for_status()
                got = requests.get(f"{base}/state", timeout=5).json()
                if _view_from_state(got) == want:
                    pending.discard(ip)
            except Exception as e:                       # noqa: BLE001
                logger.info(f"reload {ip} not ready yet: {e}")
        if pending:
            time.sleep(2)

    if pending:
        raise kopf.TemporaryError(
            f"reload not confirmed on pods: {sorted(pending)}", delay=10)
    logger.info(f"reloaded {len(targets)} orchestrator pod(s)")


# ── reconcile ────────────────────────────────────────────────────────────────

def reconcile(logger):
    state = render_state()
    write_configmap(state)
    reload_orchestrator(state, logger)
    return state


@kopf.on.startup()
def configure(settings: kopf.OperatorSettings, **_):
    settings.posting.level = 20  # INFO events
    settings.peering.standalone = True


@kopf.on.create(GROUP, VERSION, PLURAL)
@kopf.on.update(GROUP, VERSION, PLURAL)
@kopf.on.resume(GROUP, VERSION, PLURAL)
def on_change(spec, patch, logger, **_):
    state = reconcile(logger)
    node_count = len((spec.get("nodes") or {}))
    patch.status["nodeCount"] = node_count
    patch.status["conditions"] = [{
        "type": "Synced", "status": "True", "reason": "Reconciled",
        "message": f"ConfigMap {CONFIGMAP_NAME} updated and orchestrator reloaded",
    }]


@kopf.on.delete(GROUP, VERSION, PLURAL)
def on_delete(logger, **_):
    # A deleted graph just drops out of the rendered state.
    reconcile(logger)
