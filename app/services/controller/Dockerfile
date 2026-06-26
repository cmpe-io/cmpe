FROM python:3.11-slim

# ── Non-root runtime user ──────────────────────────────────────────────────────
# UID:GID 1000:1000 matches the pod securityContext set by the chart, and aligns
# of pods that mount EmptyDir/PVC volumes.
RUN groupadd -r app -g 1000 && \
    useradd  -r -u 1000 -g app -m -d /home/app -s /sbin/nologin app
ENV HOME=/home/app
WORKDIR /app
RUN chown -R app:app /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=app:app handler.py .

ENV PYTHONUNBUFFERED=1
ENV NAMESPACE=cmpe
# --standalone: no peering CRDs. Watch only the app namespace (matches NAMESPACE,
# which handler.py also uses for its API calls).
# --liveness: built-in HTTP probe endpoint, used by the Deployment's probes.
USER app
ENTRYPOINT ["sh", "-c", "exec kopf run --standalone --namespace \"$NAMESPACE\" --liveness=http://0.0.0.0:8080/healthz /app/handler.py"]
