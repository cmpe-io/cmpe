#!/usr/bin/env bash
# Canary control wrapper. Port-forwards the control-plane Service and curls
# the /canary endpoints.
#
#   make canary                                     # show current weights
#   make canary-set MODALITY=text PERCENT=10        # canary <- 10, stable <- 90
#
# Direct CLI:
#   scripts/canary.sh list
#   scripts/canary.sh set text 10

set -euo pipefail

NS="${K8S_NS:-cmpe}"
LOCAL_PORT="${LOCAL_PORT:-18000}"
ADMIN_TOKEN="${ADMIN_TOKEN:-changeme}"

PF_PID=""
cleanup() { [[ -n "$PF_PID" ]] && kill "$PF_PID" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

start_pf() {
  kubectl -n "$NS" port-forward svc/control-plane "$LOCAL_PORT:8000" \
    >/dev/null 2>&1 &
  PF_PID=$!
  for _ in $(seq 1 25); do
    if curl -sf "http://localhost:$LOCAL_PORT/health" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.2
  done
  echo "ERROR: port-forward to svc/control-plane in ns/$NS did not come up" >&2
  exit 1
}

# Show non-200 response body so users see the actual API error.
_post() {
  local path="$1" body="$2"
  local resp http_code
  resp=$(curl -s -w "\n%{http_code}" -X POST "http://localhost:$LOCAL_PORT$path" \
    -H "Content-Type: application/json" \
    -H "X-Admin-Token: $ADMIN_TOKEN" \
    -d "$body")
  http_code=$(echo "$resp" | tail -n1)
  body=$(echo "$resp" | sed '$d')
  if [[ "$http_code" != "200" ]]; then
    echo "Error ($http_code):" >&2
    echo "$body" | python3 -m json.tool >&2 2>/dev/null || echo "$body" >&2
    exit 1
  fi
  echo "$body" | python3 -m json.tool
}

cmd_list() {
  start_pf
  # /dev/fd/3 + 3<<'PY' keeps stdin clear for the curl pipe; using `python3 -` or
  # heredoc-on-stdin would make Python consume its own source from stdin and
  # leave json.load with EOF.
  curl -sf "http://localhost:$LOCAL_PORT/canary" | python3 /dev/fd/3 3<<'PY'
import json, sys
d = json.load(sys.stdin)
rows = d.get("items", [])
if not rows:
    print("(no modalities configured in manifest.yaml)")
    sys.exit(0)
print(f"{'MODALITY':<12} {'SLOT':<8} {'PIPELINE':<28} {'WEIGHT':>6}")
print("-" * 60)
for r in rows:
    mod = r.get("modality", "?")
    for slot in ("stable", "canary"):
        s = r.get(slot)
        if not s:
            print(f"{mod:<12} {slot:<8} {'(none)':<28} {'—':>6}")
        else:
            print(f"{mod:<12} {slot:<8} {s.get('pipeline','?'):<28} {s.get('weight','?'):>6}")
PY
}

cmd_set() {
  local modality="${1:?usage: set MODALITY PERCENT}"
  local percent="${2:?usage: set MODALITY PERCENT}"
  start_pf
  _post "/canary" "{\"modality\":\"$modality\",\"percent\":$percent}"
}

case "${1:-list}" in
  list)  cmd_list ;;
  set)   shift; cmd_set "$@" ;;
  *) echo "usage: $0 {list|set MODALITY PERCENT}" >&2; exit 2 ;;
esac
