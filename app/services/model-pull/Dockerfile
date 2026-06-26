FROM python:3.11-slim

# ── Non-root runtime user ──────────────────────────────────────────────────────
# Same UID:GID as other CMPE images. Pod securityContext at the Job level
# (model-seed-job.yaml) enforces runAsUser=1000 / fsGroup=1000.
RUN groupadd -r app -g 1000 && \
    useradd  -r -u 1000 -g app -m -d /home/app -s /sbin/nologin app
ENV HOME=/home/app

WORKDIR /workspace
RUN chown -R app:app /workspace
# MODEL_ROOT defaults to /models (see scripts/download_model.py). Create it
# upfront with the right owner so the non-root user can write downloads here.
RUN mkdir -p /models && chown app:app /models

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# torch-cpu is fat (~200 MB) but needed for transformers' AutoConfig / save_pretrained.
# This image runs only as a pre-install Helm hook, so size is tolerable.
RUN pip install --no-cache-dir \
        "numpy<2" \
        boto3==1.34.0 \
        huggingface_hub==0.24.0 \
        pillow==10.3.0 \
        pyyaml==6.0.1 \
        transformers==4.40.0 \
        --extra-index-url https://download.pytorch.org/whl/cpu \
        torch==2.2.2

# Build context = REPO ROOT (build with: docker build -f services/model-pull/Dockerfile .)
COPY --chown=app:app scripts/ /workspace/scripts/
COPY --chown=app:app models/  /workspace/models/

# HuggingFace cache and any temp model files land under /home/app, which exists
# from useradd -m above. No extra mkdir needed.

ENV PYTHONUNBUFFERED=1
USER app
# The cmpe-model-seed Job overrides this with `sh -c` to iterate models, but
# the default entrypoint lets you run the image standalone for local testing:
#   docker run --rm -e S3_BUCKET=mybucket cmpe-model-pull \
#     --s3-upload --model text-toxicity --version 1
ENTRYPOINT ["python", "-m", "scripts.download_model"]
