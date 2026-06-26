# ─────────────────────────────────────────────────────────────────────────────
# CMPE monorepo — top-level orchestrator
# ─────────────────────────────────────────────────────────────────────────────
# Coordinates the two parts of the system:
#   infra/  — AWS EKS cluster, S3 bucket, IRSA roles (Terraform)
#   app/    — Docker images + Helm chart for the moderation pipeline
#
# Common commands:
#   make up        Bring everything up from scratch (~10 min, idempotent)
#   make down      Tear everything down (~3 min, frees all AWS resources)
#   make upgrade   Roll a new IMAGE_TAG into the existing cluster
#   make info      Show cluster + workload status
#
# Per-part commands are still available via:
#   make -C app   <target>
#   make -C infra <target>
# ─────────────────────────────────────────────────────────────────────────────

IMAGE_TAG        ?= v2.8
AWS_REGION       ?= us-west-2
EKS_CLUSTER_NAME ?= cmpe-eks

TF_DIR := infra/terraform_k8s_eks

.PHONY: up down upgrade info endpoint kubeconfig \
        infra-up infra-down \
        app-deploy app-upgrade app-uninstall

# ── Top-level workflows ──────────────────────────────────────────────────────

up: infra-up kubeconfig app-deploy
	@echo ""
	@echo "✓ CMPE stack is up."
	@NLB=$$(kubectl -n ingress-nginx get svc ingress-nginx-controller \
	    -o jsonpath='{.status.loadBalancer.ingress[0].hostname}' 2>/dev/null); \
	if [ -n "$$NLB" ]; then \
	  echo "  Endpoint:  http://$$NLB"; \
	  echo "  Grafana:   http://$$NLB/grafana   (admin / admin)"; \
	  echo ""; \
	  echo "  Quick test:"; \
	  echo "    curl -s -X POST http://$$NLB/moderate \\"; \
	  echo "      -H 'Content-Type: application/json' \\"; \
	  echo "      -d '{\"text\":\"hello\",\"modality\":\"text\"}'"; \
	  echo ""; \
	  echo "  Cluster status:  make info"; \
	else \
	  echo "  NLB not yet provisioned (may take a minute) — try: make endpoint"; \
	fi

down: app-uninstall infra-down
	@echo "✓ CMPE stack is down. All AWS resources released."

upgrade: app-upgrade
	@echo "✓ App upgraded to IMAGE_TAG=$(IMAGE_TAG)."

info:
	@$(MAKE) -C app k8s-info

endpoint:
	@NLB=$$(kubectl -n ingress-nginx get svc ingress-nginx-controller \
	    -o jsonpath='{.status.loadBalancer.ingress[0].hostname}' 2>/dev/null); \
	if [ -n "$$NLB" ]; then \
	  echo "http://$$NLB"; \
	else \
	  echo "NLB not provisioned yet" >&2; exit 1; \
	fi

# ── Infra (Terraform) ────────────────────────────────────────────────────────

infra-up:
	cd $(TF_DIR) && terraform init -upgrade && terraform apply -auto-approve

infra-down:
	cd $(TF_DIR) && terraform destroy -auto-approve

kubeconfig:
	aws eks update-kubeconfig --name $(EKS_CLUSTER_NAME) --region $(AWS_REGION)

# ── App (Helm chart + images) ────────────────────────────────────────────────
# Reads the two IRSA role ARNs from terraform outputs and passes them to the
# chart so the seed Job and analyzer initContainers can assume the right roles.

app-deploy:
	$(MAKE) -C app k8s-ingress
	@echo "Waiting 60s for the NLB to come up..."
	@sleep 60
	$(MAKE) -C app k8s-monitoring
	$(MAKE) -C app k8s-hpa-source
	$(MAKE) -C app k8s-images IMAGE_TAG=$(IMAGE_TAG)
	@ROLE_SEED=$$(cd $(TF_DIR) && terraform output -raw s3_seed_irsa_role_arn) && \
	 ROLE_READER=$$(cd $(TF_DIR) && terraform output -raw s3_reader_irsa_role_arn) && \
	 $(MAKE) -C app k8s-install IMAGE_TAG=$(IMAGE_TAG) \
	   IRSA_ROLE_ARN_SEED=$$ROLE_SEED \
	   IRSA_ROLE_ARN_READER=$$ROLE_READER

app-upgrade:
	@ROLE_SEED=$$(cd $(TF_DIR) && terraform output -raw s3_seed_irsa_role_arn) && \
	 ROLE_READER=$$(cd $(TF_DIR) && terraform output -raw s3_reader_irsa_role_arn) && \
	 $(MAKE) -C app k8s-upgrade IMAGE_TAG=$(IMAGE_TAG) \
	   IRSA_ROLE_ARN_SEED=$$ROLE_SEED \
	   IRSA_ROLE_ARN_READER=$$ROLE_READER

app-uninstall:
	-$(MAKE) -C app k8s-uninstall
