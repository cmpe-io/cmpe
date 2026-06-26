# Content Moderation Policy Engine (CMPE)

An extensible architecture skeleton for ML-powered content moderation on Kubernetes. Text, image, and PDF content is routed through configurable analyzer graphs (BERT-family classifiers, ViT NSFW detection, OCR), per-signal policy rules map fused signals to actions (`allow` / `limit` / `age-gate` / `human-review` / `remove`), and rollout of new model versions is managed through canary slots on a per-modality basis.

The project is designed as a foundation that can be adapted to different model families, taxonomies, policies, and operational environments. Pipelines, policies, and routing are declarative — extending the system typically means editing a few resource definitions rather than touching the orchestration core.

## Table of Contents

- [Moderation Workflow](#moderation-workflow)
- [Request Routing and Pipeline Composition](#request-routing-and-pipeline-composition)
- [Project Layout](#project-layout)
- [Architecture Overview](#architecture-overview)
- [Operational Model](#operational-model)
- [Quick Start](#quick-start)
- [Operations Reference](#operations-reference)
- [Observability](#observability)
- [Scope and Boundaries](#scope-and-boundaries)
- [Extending the Skeleton](#extending-the-skeleton)
- [Further Documentation](#further-documentation)
- [License](#license)

---

## Moderation Workflow

A moderation request arrives at the orchestrator carrying a payload (text, image, PDF, or a combination) and an explicit modality. The orchestrator consults the active pipeline state for that modality, dispatches the request through the corresponding analyzer graph, and assembles the per-analyzer signals into a unified profile. A fusion stage aggregates raw model labels into canonical signals, and a policy stage maps that signal profile to a final action.

Pipelines are not hardcoded into the orchestrator. Each pipeline is a `ModerationGraph` custom resource describing which analyzers participate, in which order, and which of them are required. A separate controller watches these resources and renders the active routing state into a ConfigMap that the orchestrator hot-reloads, so the graph can change at runtime without rebuilding or redeploying anything.

Rollout of a new model version is treated as an explicit operational decision rather than a deployment side effect. Each modality has a stable slot and an optional canary slot. The control plane exposes administrative endpoints to adjust the weight between them, so new analyzer or policy combinations can be exercised against a controlled share of real traffic before becoming the default.

---

## Request Routing and Pipeline Composition

### Pipelines as graphs

A pipeline is defined as a `ModerationGraph` resource. Each node in the graph names an analyzer, the model and version it serves, and an order field that determines when the node runs relative to others. Nodes without dependencies execute in parallel; nodes with `order` greater than upstream nodes wait for their inputs.

For example, the default text pipeline runs four classifiers in parallel — there are no inter-node dependencies, only an ordering hint used by the orchestrator to surface results consistently:

```yaml
apiVersion: cmpe.io/v1alpha1
kind: ModerationGraph
metadata:
  name: text-pipeline-v1
spec:
  modality: text
  nodes:
    moderation-bert-v1:
      analyzer: moderation-bert-v1-analyzer
      model: moderation-bert
      version: "1"
      order: 1
      required: false
    text-toxicity-v1:
      analyzer: text-toxicity-v1-analyzer
      model: text-toxicity
      version: "1"
      order: 2
      required: true
    roberta-hate-v1:
      analyzer: roberta-hate-v1-analyzer
      model: roberta-hate
      version: "1"
      order: 3
      required: false
    roberta-offensive-v1:
      analyzer: roberta-offensive-v1-analyzer
      model: roberta-offensive
      version: "1"
      order: 4
      required: false
```

The other shipped graphs (`text-pipeline-v2`, `image-pipeline-v1`) follow the same shape and live alongside this one under `app/deploy/k8s/charts/cmpe/pipelines/`.

### Modality-based routing

Every incoming request declares its modality (`text`, `image`, `pdf`, or `multimodal`). The orchestrator selects the active graph for that modality from the rendered pipeline state. Each modality has at least a stable slot; an optional canary slot can be added at runtime with a configurable weight. Routing between slots is deterministic per request, so the same client identifier always lands in the same slot during a rollout window.

### Multi-modal request handling

Image and PDF requests are pre-processed: OCR extracts text, the extracted text is then fed back into the text pipeline so it benefits from the same classifiers as plain text. PDF requests fan out into the OCR pre-processor and from there into the text graph; image requests run OCR and the NSFW classifier in parallel, then text from OCR is run through the text pipeline as well. The orchestrator merges signals from all participating graphs before fusion.

### Adding a new analyzer

The skeleton is structured so that adding a new model is a configuration change, not a code change:

1. Drop the model card under `app/models/<model-name>/config.yaml` (HuggingFace repo, version, label mapping).
2. Add a service definition under `analyzers:` in `app/deploy/k8s/charts/cmpe/values.yaml`.
3. Reference the analyzer in the relevant `ModerationGraph` under `app/deploy/k8s/charts/cmpe/pipelines/`.
4. Update `app/policy/rules/policy.yaml` with thresholds for any new signals the model exposes.

The next `make upgrade` runs the model-seed Job (which downloads the model into S3) and rolls out the new analyzer Deployment. The controller reconciles the updated graph into the orchestrator state, no rebuild of core services required.

---

## Project Layout

```text
cmpe/
├── Makefile                                  # top-level orchestrator: make up / make down / make upgrade
├── README.md                                 # this file
├── infra/
│   └── terraform_k8s_eks/                    # AWS EKS cluster, S3 bucket, IRSA roles
└── app/
    ├── Makefile                              # lower-level k8s/helm/image targets
    ├── services/                             # one directory per buildable container
    │   ├── orchestrator/                     # request entry point, runs the moderation graph
    │   ├── fusion/                           # aggregates raw model labels into canonical signals
    │   ├── policy-engine/                    # maps fused signals to a moderation action
    │   ├── control-plane/                    # canary management and rollout API
    │   ├── controller/                       # kopf operator reconciling ModerationGraph CRDs
    │   ├── text-analyzer/                    # one image, four model instances behind it
    │   ├── ocr-analyzer/                     # EasyOCR for PDFs and image text extraction
    │   ├── image-nsfw-analyzer/              # ViT-based image classifier
    │   ├── model-pull/                       # init container syncing models from S3
    │   └── shared/                           # shared serialisers, metrics, logging helpers
    ├── deploy/
    │   └── k8s/
    │       ├── charts/cmpe/                  # Helm chart for the application
    │       │   ├── pipelines/                # shipped ModerationGraph definitions
    │       │   ├── dashboards/               # Grafana dashboard JSON (loaded as ConfigMap)
    │       │   └── files/                    # policy.yaml mounted into policy-engine
    │       ├── monitoring/                   # kube-prometheus-stack and Headlamp values
    │       └── envs/dev/                     # environment overlay
    ├── docs/
    │   └── images/                           # screenshots referenced from this README
    ├── models/                               # per-model HuggingFace config (used by seed Job)
    ├── policy/rules/                         # policy.yaml — signal thresholds to actions
    └── scripts/                              # download_model.py, helper utilities
```

---

## Architecture Overview

- **Gateway / NLB.** Public AWS Network Load Balancer terminating at an `ingress-nginx` controller. All external traffic — moderation requests, Grafana, Headlamp — rides the same NLB through subpath routing.

- **Orchestrator.** Stateless entry point for moderation requests. Reads the active pipeline state from a ConfigMap, dispatches parallel analyzer calls, and forwards the result set to fusion and policy. Horizontally scaled via HPA.

- **Analyzers.** Independent serving containers, one Deployment per model version. Text analyzers (BERT-family, RoBERTa) share a single container image and differ only by the model bound at init time. OCR and image-NSFW each have their own image.

- **Fusion.** Stateless service that merges raw analyzer labels into a canonical signal map using a MAX aggregation. Emits `dominant_signal` and `confidence` alongside the full envelope.

- **Policy engine.** Evaluates `policy.yaml` rules against the fused signal map and returns the final action. Rules are reloaded from a mounted ConfigMap on SIGHUP, so policy changes do not require a redeploy.

- **Control plane.** Exposes the canary management API. Reading and updating weights between stable and canary slots flows through here, isolated from the prediction path.

- **Controller.** A kopf-based operator that watches `ModerationGraph` resources and renders the active routing state into the orchestrator ConfigMap. Hot-reload is triggered through an HTTP signal to orchestrator pods.

- **Observability stack.** Prometheus scrapes every CMPE service through a ServiceMonitor; Grafana renders the shipped dashboards; Headlamp provides a Kubernetes UI view of the cluster. All three are exposed through the same NLB.

```text
                                              +-------------------------+
                                              |     control plane       |
                                              |                         |
                                              |  control-plane          |
                                              |  - /canary/info         |
                                              |  - /canary/set          |
                                              |                         |
                                              |  controller (kopf)      |
                                              |  - watches CRDs         |
                                              |  - renders ConfigMap    |
                                              +------------+------------+
                                                           |
                                                           | reconciles
                                                           v
                                             +---------------------------+
                                             | pipeline-state ConfigMap  |
                                             +-------------+-------------+
                                                           |
                                                           | hot-reload signal
                                                           v
         +--------+                          +-------------+--------------+
         |        | - /moderate ----------> | NLB + ingress-nginx         |
         | Client |                         | + subpath routing           |
         |        | <- moderation response  | /moderate, /grafana, ...    |
         +--------+                         +------+--------------+-------+
                                                   |
                                                   v
                                          +--------+----------+
                                          | orchestrator       |
                                          | runs the graph     |
                                          +--+----+----+----+--+
                                             |    |    |    |
                                             v    v    v    v
                                  +-------------+ +-------------+ +-------------+
                                  | text        | | ocr         | | image-nsfw  |
                                  | analyzers   | | analyzer    | | analyzer    |
                                  | (4 models)  | |             | |             |
                                  +------+------+ +------+------+ +------+------+
                                         |               |               |
                                         |   signals     |               |
                                         +---------------+---------------+
                                                         |
                                                         v
                                                +----------------+
                                                | fusion         |
                                                | MAX aggregate  |
                                                | → signal map   |
                                                +-------+--------+
                                                        |
                                                        v
                                                +----------------+
                                                | policy-engine  |
                                                | → action       |
                                                +-------+--------+
                                                        |
                              +-------------------------+-------------------------+
                              |                         |                         |
                              v                         v                         v
                       +--------------+          +---------------+          +--------------+
                       | Prometheus   | -------> | Grafana       |          | Headlamp     |
                       | scrapes      |          | dashboards    |          | cluster UI   |
                       +--------------+          +---------------+          +--------------+
```

---

## Operational Model

CMPE is built around two operational primitives: declarative pipelines and per-modality canary slots. Both are exposed as Kubernetes-native resources so that runtime changes do not require code deployments.

`ModerationGraph` resources describe the active pipelines. Editing or adding a graph is a `kubectl apply` away; the controller picks up the change, renders the orchestrator state, and pods reload it within seconds. The orchestrator never reads the CRDs directly — it reads the rendered ConfigMap, which makes the routing state inspectable as a single artefact.

Each modality has a stable slot (always present) and an optional canary slot. The control plane API adjusts the weight between them; the orchestrator routes deterministically based on a stable hash, so the same request identifier always lands in the same slot during a rollout window. Cutover is a weight change, rollback is the inverse weight change — both are visible runtime operations rather than redeployments.

Horizontal scaling is driven by HPA on CPU utilisation. Each analyzer has a tuned replica ceiling chosen to keep the worker pool from over-provisioning on synthetic load while leaving headroom for spikes; the exact bounds live in `app/deploy/k8s/charts/cmpe/values.yaml` under `hpa.overrides`. The underlying node group is fixed-size by default — pods scale, but the cluster itself does not grow or shrink. Adding a cluster autoscaler is a clean extension point.

---

## Quick Start

Prerequisites: AWS credentials, `terraform` ≥ 1.5, `kubectl`, `helm`, `docker`, `aws` CLI.

> [!NOTE]
> CMPE runs on AWS EKS. `make up` provisions real cloud resources (an EKS cluster, a Network Load Balancer, an S3 bucket, IAM roles, EBS volumes). The defaults are sized for experimentation rather than production, but the cluster still costs money while it runs — see `infra/terraform_k8s_eks/variables.tf` for the parameters that control the footprint. Run `make down` after experimenting.

```bash
git clone <this-repo>
cd cmpe

make up          # ~10 min: provisions EKS, builds and pushes images, deploys the chart
```

The output of `make up` ends with the public endpoint and a sample request:

```text
✓ CMPE stack is up.
  Endpoint:  http://a51128...elb.amazonaws.com
  Grafana:   http://a51128...elb.amazonaws.com/grafana   (admin / admin)

  Quick test:
    curl -s -X POST http://a51128...elb.amazonaws.com/moderate \
      -H 'Content-Type: application/json' \
      -d '{"text":"hello","modality":"text"}'
```

When finished:

```bash
make down        # ~3 min: uninstalls the chart, destroys the infra
```

---

## Operations Reference

### Lifecycle

| Command                          | Effect                                                       |
|----------------------------------|--------------------------------------------------------------|
| `make up`                        | Provision infra + deploy app from scratch (~10 min)          |
| `make down`                      | Uninstall app + destroy infra (~3 min)                       |
| `make upgrade IMAGE_TAG=v2.9`    | Roll a new image tag into the running cluster                |
| `make info`                      | Cluster, pod, ingress, and ModerationGraph status overview   |
| `make endpoint`                  | Print the public moderation NLB URL                          |

### Per-part targets

The top-level commands above wrap individual targets in `app/Makefile` and `infra/`. They are also available directly:

| Command                                 | Effect                                                 |
|-----------------------------------------|--------------------------------------------------------|
| `make -C infra infra-up`                | Run `terraform apply` only                             |
| `make -C infra infra-down`              | Run `terraform destroy` only                           |
| `make -C app k8s-ingress`               | Install the ingress-nginx controller                   |
| `make -C app k8s-monitoring`            | Install Prometheus, Grafana, Headlamp                  |
| `make -C app k8s-images IMAGE_TAG=...`  | Build and push all service images                      |
| `make -C app k8s-install IMAGE_TAG=...` | Helm install with IRSA roles auto-injected             |
| `make -C app k8s-uninstall`             | Helm uninstall (keeps cluster alive)                   |
| `make -C app k8s-lint`                  | `helm lint` and template render of the chart           |
| `make -C app k8s-info`                  | Detailed cluster + workload status                     |

### Canary operations

```bash
make -C app canary                                # show current weights
make -C app canary-set MODALITY=text PERCENT=10   # send 10% of text traffic to canary
make -C app canary-set MODALITY=text PERCENT=0    # rollback
```

These call the control-plane API directly; no Helm or pod restarts are involved. The orchestrator picks up the new weight on its next state refresh (within seconds).

### Debugging

```bash
kubectl -n cmpe get pods
kubectl -n cmpe logs deploy/orchestrator
kubectl -n cmpe describe moderationgraph text-pipeline-v1
kubectl -n cmpe get cm pipeline-state -o yaml         # rendered pipeline state
```

---

## Observability

### Grafana

The repository ships a dedicated dashboard (`CMPE Stats`) for the moderation pipeline, plus the default `kube-prometheus-stack` dashboards for cluster-level metrics. Both are reachable behind the existing NLB at `/grafana` with default credentials `admin / admin`.

- **CMPE Stats** — moderation decisions over time, decision distribution by action and content type, per-modality confidence, requests by type, traffic split between stable and canary, response classes by signal category, and a model-health row showing analyzer availability. The main view for understanding how the pipeline behaves under live traffic.
- **Kubernetes / Compute Resources by Workload** — shipped by `kube-prometheus-stack`. CPU and memory usage per pod, network bandwidth, HPA-driven scaling activity. Useful when tuning analyzer resource requests or investigating throughput issues.

<img src="app/docs/images/grafana-cmpe-stats.png" alt="CMPE Stats dashboard" width="100%">

<img src="app/docs/images/grafana-k8s-resources.png" alt="Kubernetes resources by workload" width="100%">

### Headlamp

Headlamp is a Kubernetes UI shipped with the monitoring stack and exposed at `/headlamp`. It provides a visual overview of the cluster topology — nodes, deployments, services, custom resources (including `ModerationGraph`), and live pod logs — without leaving the browser.

Generate a short-lived admin token:

```bash
kubectl -n monitoring create token headlamp --duration=24h
```

<img src="app/docs/images/headlamp-cluster-map.png" alt="Headlamp cluster map view" width="100%">

---

## Scope and Boundaries

This repository covers a focused slice of an ML moderation system: declarative pipeline composition, per-modality canary rollout, multi-model serving on Kubernetes, and observability around the moderation flow. It is designed to support transparent and controlled rollout of model and policy changes against real traffic, with runtime inspection of how decisions are produced.

The repository is structured as an architecture skeleton that can be extended toward different models, taxonomies, policies, modalities, and deployment environments. Its separation between routing, fusion, policy, and control plane provides a stable base for further adaptation.

Several deliberate simplifications keep the scope tight:

- **Model quality.** The shipped analyzers are pre-trained off-the-shelf models. They are useful for demonstrating the routing and policy machinery but would be fine-tuned for production deployment.
- **Authentication.** The control-plane API is protected by a static admin token; the moderation endpoint is open. Production deployments would integrate IAM/OIDC and per-tenant authorisation.
- **L7 traffic balancing.** The orchestrator uses a persistent HTTP client with TCP keepalive, which reduces text-pipeline latency by roughly 60% but causes load to concentrate on a subset of analyzer replicas. A service mesh (Envoy or Linkerd) would balance per request rather than per TCP connection — outside this skeleton's scope.
- **GPU inference.** All analyzers run on CPU for portability and cost. Adding GPU-backed serving is straightforward (new node group, runtimeClassName, model loading code) but not shipped.
- **Multi-region and DR.** Single-region deployment with no cross-region replication. The infrastructure module is parameterised on region but not designed for active/active topologies.
- **Cluster autoscaling.** The node group is fixed-size. HPA scales pods, but the cluster itself does not grow or shrink — adding the Cluster Autoscaler or Karpenter is a clean extension point.

---

## Extending the Skeleton

CMPE is structured around a few extension points. Adapting it to a different domain typically involves changing these alone, without touching the orchestration core.

### Add a new model

1. Add `app/models/<model-name>/config.yaml` (HuggingFace repo, version, label mapping).
2. Add an analyzer block under `analyzers:` in `app/deploy/k8s/charts/cmpe/values.yaml`.
3. Reference the analyzer in one or more `ModerationGraph` files under `app/deploy/k8s/charts/cmpe/pipelines/`.
4. Add thresholds for any new signals in `app/policy/rules/policy.yaml`.

The next `make upgrade` will seed the model into S3 and roll out the new Deployment.

### Change the policy

The policy engine reads `policy.yaml` from a mounted ConfigMap. Edit `app/policy/rules/policy.yaml`, run `make upgrade`, and the policy engine picks up the new rules without rebuilding any image. No analyzer restarts required.

### Add a new pipeline or change topology

1. Add a `ModerationGraph` YAML under `app/deploy/k8s/charts/cmpe/pipelines/`.
2. Register it in `app/deploy/k8s/charts/cmpe/manifest.yaml`.
3. `make upgrade` — the controller picks up the new graph and renders it into the orchestrator state automatically.

For canary use, register the new graph as a `canary` slot in the manifest, then use `make canary-set` to ramp weight.

### Add a new modality

A new modality (for example, audio) requires:

1. Pre-processing handling in the orchestrator (`services/orchestrator/main.py`), parallel to the existing image/PDF handling.
2. One or more `ModerationGraph` definitions with `modality: <new>`.
3. Policy rules for any new signals the analyzers expose.

The fusion, policy, and control plane are modality-agnostic and do not need changes.

### Adapt to a different cloud

The infrastructure module under `infra/terraform_k8s_eks/` is the only AWS-specific component. To move to GKE or AKS, replace this module with a Terraform module for the target platform that produces the same outputs: a kubeconfig, an object-storage bucket, and identity bindings (Workload Identity on GCP, Managed Identity on Azure). The Helm chart references storage and identity through values that the orchestrator Makefile passes in — no chart changes are required.

---

## Further Documentation

Component-level details live next to the code:

- `app/Makefile` — the canonical list of lower-level operational targets
- `app/deploy/k8s/charts/cmpe/pipelines/` — shipped `ModerationGraph` examples
- `app/deploy/k8s/charts/cmpe/values.yaml` — analyzer definitions, resource budgets, HPA bounds
- `app/policy/rules/policy.yaml` — current policy rules and thresholds
- `infra/terraform_k8s_eks/variables.tf` — infrastructure parameters (instance type, node count, region)

---

## License

This repository is distributed under the MIT License. See [LICENSE](LICENSE) for details.
