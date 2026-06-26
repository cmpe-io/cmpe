#!/usr/bin/env bash
# make k8s-info — at-a-glance status of the whole stack. Read-only, safe to run.
# Sections: cluster, NLB, pods per ns, storage, ModerationGraph CRs,
# Prometheus targets, end-to-end smoke test on /moderate.

set +e

G="\033[32m"; R="\033[31m"; Y="\033[33m"; N="\033[0m"
hdr() { echo; echo -e "${Y}── $1 ──${N}"; }

# ── Cluster ───────────────────────────────────────────────────────────────────
hdr "Cluster"
kubectl version -o json 2>/dev/null | python3 -c "
import json,sys
try: d=json.load(sys.stdin); print(f\"  k8s server: {d.get('serverVersion',{}).get('gitVersion','?')}\")
except: print('  (kubectl version failed)')"
kubectl get nodes -o custom-columns=NAME:.metadata.name,READY:.status.conditions[-1].type,VERSION:.status.nodeInfo.kubeletVersion --no-headers 2>/dev/null \
  | sed 's/^/  /'

# ── NLB ───────────────────────────────────────────────────────────────────────
hdr "Ingress (NLB)"
NLB=$(kubectl -n ingress-nginx get svc ingress-nginx-controller -o jsonpath='{.status.loadBalancer.ingress[0].hostname}' 2>/dev/null)
if [ -n "$NLB" ]; then
  echo "  http://$NLB/"
else
  echo -e "  ${R}(not provisioned)${N}"
fi

# ── Pods per namespace ────────────────────────────────────────────────────────
for ns in cmpe monitoring ingress-nginx kube-system; do
  hdr "$ns / pods"
  kubectl -n $ns get pods --no-headers 2>/dev/null \
    | awk -v G="$G" -v R="$R" -v Y="$Y" -v N="$N" '
        {
          name=$1; ready=$2; status=$3; restarts=$4;
          # parse ready ratio like 1/1 → ok if equal
          split(ready, a, "/"); ok = (a[1]==a[2]);
          if (status=="Running" && ok)             c=G;
          else if (status=="Completed")            c=G;
          else if (status=="Pending"||status~/Init|ContainerCreating|PodInitializing/) c=Y;
          else                                     c=R;
          printf "  %s%-58s%s  %-7s  %-10s  restarts=%s\n", c, name, N, ready, status, restarts
        }'
done

# ── StorageClass + PVCs ───────────────────────────────────────────────────────
hdr "StorageClass / PVC"
kubectl get storageclass -o custom-columns='NAME:.metadata.name,DEFAULT:.metadata.annotations.storageclass\.kubernetes\.io/is-default-class,PROVISIONER:.provisioner' --no-headers 2>/dev/null \
  | awk -v G="$G" -v N="$N" '
      {def=($2=="true")?"(default)":""; c=($2=="true")?G:""; printf "  %s%-14s  %-12s  %s%s\n", c, $1, def, $3, N}'
echo
kubectl get pvc -A --no-headers 2>/dev/null \
  | awk -v G="$G" -v R="$R" -v N="$N" '
      # columns: NAMESPACE NAME STATUS VOLUME CAPACITY ACCESSMODES STORAGECLASS AGE
      {c=($3=="Bound")?G:R; printf "  %s%-12s  %-60s  %-8s  %-6s  %s%s\n", c, $1, $2, $3, $5, $7, N}'
[ -z "$(kubectl get pvc -A --no-headers 2>/dev/null)" ] && echo "  (no PVCs)"

# ── ModerationGraph CRs ───────────────────────────────────────────────────────
hdr "ModerationGraph CRs"
kubectl -n cmpe get moderationgraph --no-headers 2>/dev/null \
  | awk -v G="$G" -v R="$R" -v N="$N" '{c=($4=="True")?G:R; printf "  %-30s  default=%-5s  nodes=%-3s  %ssynced=%s%s\n", $1, $2, $3, c, $4, N}'
[ -z "$(kubectl -n cmpe get moderationgraph --no-headers 2>/dev/null)" ] && echo "  (none — controller may not be running, or CRD missing)"

# ── Prometheus targets (CMPE namespace only) ──────────────────────────────────
hdr "Prometheus targets (cmpe namespace)"
if [ -n "$NLB" ]; then
  curl -s "http://$NLB/prometheus/api/v1/targets?state=active" 2>/dev/null \
    | python3 -c "
import json, sys
try:
    d = json.load(sys.stdin)
    tgts = d['data']['activeTargets']
    cmpe = sorted({(t['labels'].get('job',''), t['health']) for t in tgts if t['labels'].get('namespace') == 'cmpe'})
    if not cmpe:
        print('  (no targets — ServiceMonitor / scraping not yet active)')
    else:
        G='\033[32m'; R='\033[31m'; N='\033[0m'
        for job, h in cmpe:
            c = G if h=='up' else R
            print(f'  {c}{h:5s}{N}  {job}')
except Exception as e:
    print(f'  (prometheus not reachable: {e})')"
else
  echo "  (NLB not ready)"
fi

# ── End-to-end smoke test ─────────────────────────────────────────────────────
hdr "Smoke test (/moderate, text)"
if [ -n "$NLB" ]; then
  resp=$(curl -s --max-time 15 -X POST http://$NLB/moderate \
    -H "Content-Type: application/json" \
    -d '{"text":"hello world","modality":"text"}' 2>/dev/null)
  if [ -z "$resp" ]; then
    echo -e "  ${R}/moderate failed — no response${N}"
  else
    echo "$resp" | python3 -c "
import json, sys
try:
    d = json.loads(sys.stdin.read())
    nodes = d.get('active_nodes', [])
    G='\033[32m'; R='\033[31m'; N='\033[0m'
    c = G if nodes else R
    print(f'  action={d[\"action\"]}, latency_ms={d[\"latency_ms\"]:.0f}')
    print(f'  {c}active_nodes={len(nodes)}{N}: ' + (', '.join(nodes) if nodes else '(none)'))
except Exception as e:
    print(f'  /moderate returned malformed response: {e}')"
  fi
else
  echo "  (NLB not ready)"
fi

# ── Recent warnings ───────────────────────────────────────────────────────────
hdr "Recent warnings (last 5 minutes)"
kubectl get events -A -o json 2>/dev/null | python3 -c "
import json, sys, datetime
G='\033[31m'; N='\033[0m'
try:
    data = json.load(sys.stdin)
except Exception:
    print('  (no events)'); sys.exit(0)
cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)
hits = []
for ev in data.get('items', []):
    if ev.get('type') != 'Warning': continue
    ts = ev.get('lastTimestamp') or ev.get('eventTime') or ev.get('firstTimestamp')
    if not ts: continue
    when = datetime.datetime.fromisoformat(ts.replace('Z','+00:00'))
    if when < cutoff: continue
    obj = ev.get('involvedObject', {})
    hits.append((when, ev['metadata'].get('namespace','?'),
                       f\"{obj.get('kind','?')}/{obj.get('name','?')}\",
                       ev.get('message','').strip()))
if not hits:
    print('  (none)')
else:
    for when, ns, what, msg in sorted(hits)[-15:]:
        print(f'  {G}{ns:14s}{N}  {what:60s}  {msg[:120]}')"
echo
