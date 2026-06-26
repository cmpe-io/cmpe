"""
Policy Engine
-------------
Applies YAML rules to fused signals and returns a moderation action.
Rules support simple conditions and 'any' compound conditions.
Hot-reloads policy on SIGHUP or /reload endpoint.
"""
from __future__ import annotations
import logging, os, signal
from pathlib import Path

import yaml
from fastapi import FastAPI
from prometheus_client import Counter, make_asgi_app
from pydantic import BaseModel

log = logging.getLogger("policy-engine")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

POLICY_FILE = Path(os.getenv("POLICY_FILE", "/policy/rules/policy.yaml"))
ACTIONS     = ["allow", "limit", "age-gate", "human-review", "remove"]

_rules: list[dict] = []


def _load():
    global _rules
    raw    = yaml.safe_load(POLICY_FILE.read_text())
    _rules = raw.get("rules", [])
    log.info(f"Loaded {len(_rules)} rules from {POLICY_FILE}")


_load()
signal.signal(signal.SIGHUP, lambda *_: _load())


def _eval_condition(cond: dict, signals: dict[str, float]) -> bool:
    if "any" in cond:
        return any(_eval_condition(c, signals) for c in cond["any"])
    if "all" in cond:
        return all(_eval_condition(c, signals) for c in cond["all"])

    sig   = cond.get("signal", "")
    op    = cond.get("op", "gte")
    value = float(cond.get("value", 0.0))
    score = float(signals.get(sig, 0.0))

    if op == "gte": return score >= value
    if op == "gt":  return score >  value
    if op == "lte": return score <= value
    if op == "lt":  return score <  value
    if op == "eq":  return score == value
    return False


def evaluate(signals: dict[str, float]) -> dict:
    for rule in _rules:
        if _eval_condition(rule["condition"], signals):
            return {"action": rule["action"], "rule_id": rule["id"]}
    return {"action": "allow", "rule_id": "default"}


# ── Metrics ───────────────────────────────────────────────────────────────────

ACTION_TOTAL = Counter("cmpe_pe_action_total", "Policy actions", ["action"])

# ── API ───────────────────────────────────────────────────────────────────────

app = FastAPI(title="Policy Engine")
app.mount("/metrics", make_asgi_app())


class PolicyRequest(BaseModel):
    signals:    dict[str, float]
    request_id: str | None = None


class PolicyResponse(BaseModel):
    action:     str
    rule_id:    str
    request_id: str | None


@app.get("/health")
def health():
    return {"status": "ok", "service": "policy-engine", "rules": len(_rules)}


@app.post("/evaluate", response_model=PolicyResponse)
def evaluate_endpoint(req: PolicyRequest):
    result = evaluate(req.signals)
    ACTION_TOTAL.labels(action=result["action"]).inc()
    return PolicyResponse(
        action=result["action"],
        rule_id=result["rule_id"],
        request_id=req.request_id,
    )


@app.post("/reload")
def reload_policy():
    _load()
    return {"status": "ok", "rules": len(_rules)}
