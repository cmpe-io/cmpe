SHELL := /bin/bash

# Single entry point for the cmpe k8s stack. All paths relative to repo root.

# ── Kubernetes (Helm) — step 2, on EKS ───────────────────────────────────────

K8S_NS         ?= cmpe
HELM_RELEASE   ?= cmpe
HELM_CHART     ?= deploy/k8s/charts/cmpe
DEV_VALUES     ?= deploy/k8s/envs/dev/values.yaml

# Image tag for k8s. Override per release:  make k8s-images IMAGE_TAG=v1.1
IMAGE_TAG      ?= v1.0
IMAGE_REGISTRY ?= ghcr.io/cmpe-io

# service-dir : image-name (all 8 build with services/<dir> as context; model-pull
# below is special-cased because it COPYs scripts/ and models/ from repo root).
K8S_IMAGES := orchestrator:cmpe-orchestrator \
              fusion:cmpe-fusion \
              policy-engine:cmpe-policy-engine \
              control-plane:cmpe-control-plane \
              text-analyzer:cmpe-text-analyzer \
              ocr-analyzer:cmpe-ocr-analyzer \
              image-nsfw-analyzer:cmpe-image-nsfw-analyzer \
              controller:cmpe-controller

.PHONY: k8s-ingress k8s-monitoring k8s-hpa-source k8s-images \
        k8s-install k8s-upgrade k8s-uninstall \
        k8s-status k8s-info k8s-pf k8s-lint \
        canary canary-set

# Install ingress-nginx as a LoadBalancer (EKS provisions an NLB).
k8s-ingress:
	helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx
	helm upgrade --install ingress-nginx ingress-nginx/ingress-nginx \
		-n ingress-nginx --create-namespace \
		--set controller.service.type=LoadBalancer

# metrics-server enables HPA (kubectl top, autoscaling/v2 CPU/RAM metrics).
# EKS doesn't install it by default; ship a pinned upstream release.
METRICS_SERVER_VERSION ?= v0.7.2
k8s-hpa-source:
	kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/download/$(METRICS_SERVER_VERSION)/components.yaml
	kubectl -n kube-system rollout status deploy/metrics-server --timeout=2m

# Install kube-prometheus-stack (Prometheus + Grafana + CRDs) and Headlamp.
# Both ride the existing NLB via subpaths: /grafana, /prometheus, /headlamp.
# Must run BEFORE `make k8s-install`, because the cmpe chart ships a
# ServiceMonitor that needs the CRD installed here.
k8s-monitoring:
	# Apply the default StorageClass first — Prometheus's PVC binds against it
	# (EBS CSI addon is installed by terraform; the default gp2 class EKS ships
	# uses the legacy in-tree provisioner that no longer works in 1.23+).
	kubectl apply -f deploy/k8s/storage/gp3-default.yaml
	helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
	helm repo add headlamp             https://kubernetes-sigs.github.io/headlamp/
	helm upgrade --install kube-prometheus-stack \
		prometheus-community/kube-prometheus-stack \
		-n monitoring --create-namespace \
		-f deploy/k8s/monitoring/kube-prometheus-stack.values.yaml \
		--timeout 10m
	helm upgrade --install headlamp headlamp/headlamp \
		-n monitoring \
		-f deploy/k8s/monitoring/headlamp.values.yaml
	# Separate Ingress: bare /headlamp -> /headlamp/ (snippet annotations are
	# disabled cluster-wide, so the redirect lives in its own Ingress with the
	# permanent-redirect annotation).
	kubectl apply -f deploy/k8s/monitoring/headlamp-redirect.yaml
	@echo ""
	@echo "NLB=\$$(kubectl -n ingress-nginx get svc ingress-nginx-controller -o jsonpath='{.status.loadBalancer.ingress[0].hostname}')"
	@echo "Grafana:    http://\$$NLB/grafana    (admin / admin)"
	@echo "Prometheus: http://\$$NLB/prometheus"
	@echo "Headlamp:   http://\$$NLB/headlamp   (token: kubectl -n monitoring create token headlamp)"

# Build & push all k8s images with $(IMAGE_TAG). Idempotent — re-running with
# the same tag rebuilds (Docker cache makes that cheap) and re-pushes.
k8s-images:
	@set -e; \
	for pair in $(K8S_IMAGES); do \
	  svc=$${pair%:*}; img=$${pair#*:}; \
	  echo "==> $(IMAGE_REGISTRY)/$$img:$(IMAGE_TAG)"; \
	  docker build --platform linux/amd64 \
	    -t $(IMAGE_REGISTRY)/$$img:$(IMAGE_TAG) services/$$svc; \
	  docker push $(IMAGE_REGISTRY)/$$img:$(IMAGE_TAG); \
	done
	# model-pull: build context is repo root (Dockerfile COPYs scripts/, models/).
	@echo "==> $(IMAGE_REGISTRY)/cmpe-model-pull:$(IMAGE_TAG)"
	docker build --platform linux/amd64 \
	  -f services/model-pull/Dockerfile \
	  -t $(IMAGE_REGISTRY)/cmpe-model-pull:$(IMAGE_TAG) .
	docker push $(IMAGE_REGISTRY)/cmpe-model-pull:$(IMAGE_TAG)

k8s-lint:
	helm lint $(HELM_CHART) -f $(DEV_VALUES)
	helm template $(HELM_RELEASE) $(HELM_CHART) -n $(K8S_NS) -f $(DEV_VALUES) > /dev/null && echo "template renders OK"

# Install / upgrade the cmpe release. Models are seeded from HuggingFace into S3
# by the chart's pre-install/pre-upgrade hook (cmpe-model-seed Job); access to
# S3 uses two IRSA roles (seed = write+read, reader = read-only). Pass both ARNs:
#   ROLE_SEED=$(cd ../terraform_k8s_eks && terraform output -raw s3_seed_irsa_role_arn)
#   ROLE_READER=$(cd ../terraform_k8s_eks && terraform output -raw s3_reader_irsa_role_arn)
#   make k8s-install IRSA_ROLE_ARN_SEED=$ROLE_SEED IRSA_ROLE_ARN_READER=$ROLE_READER
# To ship a new code version: bump IMAGE_TAG, `make k8s-images IMAGE_TAG=v1.1`,
# then `make k8s-upgrade IMAGE_TAG=v1.1` — k8s does a rolling update automatically.
k8s-install k8s-upgrade:
	# Helm installs CRDs from crds/ only on FIRST install — it never upgrades them.
	# Applying explicitly here makes both targets idempotent w.r.t. schema changes.
	kubectl apply -f $(HELM_CHART)/crds/
	helm upgrade --install $(HELM_RELEASE) $(HELM_CHART) \
		-n $(K8S_NS) --create-namespace \
		-f $(DEV_VALUES) \
		--set image.tag=$(IMAGE_TAG) \
		--set aws.irsa.seed.roleArn=$(IRSA_ROLE_ARN_SEED) \
		--set aws.irsa.reader.roleArn=$(IRSA_ROLE_ARN_READER) \
		--timeout 20m
	@echo ""
	@echo "Watch rollout:   make k8s-status"
	@echo "External entry:  kubectl -n ingress-nginx get svc ingress-nginx-controller"

k8s-status:
	@echo "=== pods ==="; kubectl -n $(K8S_NS) get pods -o wide
	@echo ""; echo "=== services ==="; kubectl -n $(K8S_NS) get svc
	@echo ""; echo "=== ingress ==="; kubectl -n $(K8S_NS) get ingress

# At-a-glance status of the whole stack: nodes, NLB, pods per namespace,
# storage, CRs, Prometheus targets, /moderate smoke test, recent warnings.
k8s-info:
	@bash scripts/k8s-info.sh

# Port-forward orchestrator for local debugging only (real entry is the NLB).
k8s-pf:
	kubectl -n $(K8S_NS) port-forward svc/orchestrator 8000:8000

# Teardown. Order matters:
#   1. Delete ModerationGraph CRs FIRST so the still-running controller can
#      process @kopf.on.delete and strip its finalizer. Otherwise the CRs hang
#      in Terminating forever and block namespace deletion.
#   2. Then helm uninstall everything that owns LoadBalancers / Ingresses
#      BEFORE `terraform destroy`, else NLB / VPC delete stalls.
k8s-uninstall:
	-kubectl -n $(K8S_NS) delete moderationgraph --all --timeout=60s --ignore-not-found
	helm uninstall $(HELM_RELEASE) -n $(K8S_NS) || true
	helm uninstall headlamp -n monitoring || true
	kubectl -n monitoring delete ingress headlamp-slash-redirect --ignore-not-found
	helm uninstall kube-prometheus-stack -n monitoring || true
	helm uninstall ingress-nginx -n ingress-nginx || true
	kubectl delete namespace $(K8S_NS) --ignore-not-found
	kubectl delete namespace monitoring --ignore-not-found

# ── Canary control ──────────────────────────────────────────────────────────
# Manage canary weights through the control-plane API. Topology (which pipeline
# is stable / canary per modality) lives in deploy/k8s/charts/cmpe/manifest.yaml.
# This command only changes the canary weight; stable is set to (100 - PERCENT).
#   make canary
#   make canary-set MODALITY=text PERCENT=10
canary:
	@bash scripts/canary.sh list

canary-set:
	@test -n "$(MODALITY)" || (echo 'Usage: make canary-set MODALITY=<text|image|pdf> PERCENT=<0..100>'; exit 1)
	@test -n "$(PERCENT)"  || (echo 'Usage: make canary-set MODALITY=<text|image|pdf> PERCENT=<0..100>'; exit 1)
	@bash scripts/canary.sh set "$(MODALITY)" "$(PERCENT)"
