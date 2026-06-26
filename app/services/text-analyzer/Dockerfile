FROM python:3.11-slim

# ── Non-root runtime user ──────────────────────────────────────────────────────
# UID:GID 1000:1000 matches the pod securityContext set by the chart, and aligns
# of pods that mount EmptyDir/PVC volumes.
RUN groupadd -r app -g 1000 && \
    useradd  -r -u 1000 -g app -m -d /home/app -s /sbin/nologin app
ENV HOME=/home/app
WORKDIR /app
RUN chown -R app:app /app

RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
# CPU-only torch (~200MB). For GPU: change requirements.txt torch line to torch==2.2.2+cu121
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=app:app main.py .
COPY --chown=app:app signal_groups.py .

USER app
CMD ["gunicorn", "-k", "uvicorn.workers.UvicornWorker", "main:app", "-b", "0.0.0.0:8000", "--workers", "1", "--timeout", "120"]
