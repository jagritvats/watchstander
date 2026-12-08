# The agent as a service (Alertmanager webhook + approval page), with the runbooks baked in.
# Build from the repo root, so the workspace lock and the runbooks are in the context:
#   docker build -f agent/Dockerfile -t watchstander/agent:dev .
FROM python:3.12-slim

ARG KUBECTL_VERSION=v1.35.0
ARG UV_VERSION=0.10.12

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/* \
 && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
 && curl -fsSLo /tmp/kubectl.sha256 "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl.sha256" \
 && echo "$(cat /tmp/kubectl.sha256)  /usr/local/bin/kubectl" | sha256sum -c - \
 && rm -f /tmp/kubectl.sha256 \
 && chmod 0755 /usr/local/bin/kubectl \
 && pip install --no-cache-dir "uv==${UV_VERSION}" \
 && groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home /app app

WORKDIR /app
# Workspace metadata first (every member's pyproject is needed to resolve the lock), then code.
COPY pyproject.toml uv.lock ./
COPY bench/pyproject.toml bench/pyproject.toml
COPY apps/pricing-api/pyproject.toml apps/pricing-api/pyproject.toml
COPY agent agent
RUN uv sync --frozen --no-dev --package watchstander --no-install-project \
 && uv sync --frozen --no-dev --package watchstander
COPY runbooks runbooks

# numeric, so a pod with runAsNonRoot can verify it is not root
USER 10001:10001
ENV PATH="/app/.venv/bin:${PATH}" \
    WATCHSTANDER_KUBE_CONTEXT="" \
    WATCHSTANDER_KAFKA_TOOLS="0" \
    WATCHSTANDER_PROMETHEUS="http://kps-prometheus.observability:9090" \
    WATCHSTANDER_LOKI="http://loki.observability:3100" \
    WATCHSTANDER_TEMPO="http://tempo.observability:3200"
EXPOSE 8090
ENTRYPOINT ["watchstander", "serve", "--host", "0.0.0.0", "--port", "8090", "--knowledge", "/app/runbooks", "--cache", "/tmp/turns.sqlite"]
