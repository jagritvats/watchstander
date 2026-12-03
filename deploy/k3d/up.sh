#!/usr/bin/env bash
# Bring up the whole local environment: k3d cluster, observability, Kafka, and the shop.
# Idempotent: re-running upgrades what is there. Steps run one at a time on purpose.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CLUSTER=watchstander
VALUES="$ROOT/deploy/helm/values"
TOKEN_FILE="$ROOT/runs/faults-token"

# Chart versions, pinned. Bump deliberately.
KPS_VERSION=93.6.1
LOKI_VERSION=7.7.0
TEMPO_VERSION=1.24.4
OTEL_VERSION=0.182.0
STRIMZI_VERSION=1.3.1

log() { printf '\n==> %s\n' "$*"; }

# k3d's default import goes through a helper node and can lose its tarball while still printing
# "Successfully imported" (seen in CI: every app pod then sat in ImagePullBackOff). Import
# straight into the node, then check containerd really has each image, and retry.
import_images() {
  local node="k3d-$CLUSTER-server-0" attempt img missing=()
  for attempt in 1 2 3; do
    k3d image import -c "$CLUSTER" --mode direct "$@"
    missing=()
    for img in "$@"; do
      docker exec "$node" crictl inspecti "docker.io/$img" >/dev/null 2>&1 || missing+=("$img")
    done
    [[ ${#missing[@]} -eq 0 ]] && return 0
    log "not in the cluster after import attempt $attempt: ${missing[*]}"
  done
  echo "images did not reach the cluster: ${missing[*]}" >&2
  return 1
}

for tool in k3d kubectl helm docker; do
  command -v "$tool" >/dev/null || { echo "missing tool: $tool" >&2; exit 1; }
done

# Build first, before the cluster takes its memory: on a laptop the two together do not fit.
if [[ "${SKIP_BUILD:-0}" != "1" ]]; then
  log "building service jars"
  (cd "$ROOT/apps" && ./gradlew -q bootJar)
  log "building images"
  docker build -q -f "$ROOT/apps/Dockerfile.jvm" --build-arg SERVICE=ledger-service \
    -t watchstander/ledger-service:dev "$ROOT/apps"
  docker build -q -f "$ROOT/apps/Dockerfile.jvm" --build-arg SERVICE=settlement-worker \
    -t watchstander/settlement-worker:dev "$ROOT/apps"
  docker build -q -t watchstander/pricing-api:dev "$ROOT/apps/pricing-api"
fi

if ! k3d cluster list -o json | grep -q "\"name\":\"$CLUSTER\""; then
  log "creating k3d cluster $CLUSTER"
  k3d cluster create --config "$ROOT/deploy/k3d/cluster.yaml"
else
  log "starting k3d cluster $CLUSTER (no-op if running)"
  k3d cluster start "$CLUSTER" >/dev/null
fi
kubectl config use-context "k3d-$CLUSTER" >/dev/null

if [[ "${SKIP_BUILD:-0}" != "1" ]]; then
  log "importing images into the cluster"
  import_images \
    watchstander/ledger-service:dev watchstander/settlement-worker:dev watchstander/pricing-api:dev
fi

log "helm repos"
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null
helm repo add grafana https://grafana.github.io/helm-charts >/dev/null
helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts >/dev/null
helm repo add strimzi https://strimzi.io/charts/ >/dev/null
helm repo update >/dev/null

log "observability: prometheus, alertmanager, grafana"
helm upgrade --install kps prometheus-community/kube-prometheus-stack --version "$KPS_VERSION" \
  -n observability --create-namespace -f "$VALUES/kube-prometheus-stack.yaml" --wait --timeout 10m
log "observability: loki"
helm upgrade --install loki grafana/loki --version "$LOKI_VERSION" \
  -n observability -f "$VALUES/loki.yaml" --wait --timeout 10m
log "observability: tempo"
helm upgrade --install tempo grafana/tempo --version "$TEMPO_VERSION" \
  -n observability -f "$VALUES/tempo.yaml" --wait --timeout 10m
log "observability: otel collector"
helm upgrade --install otel open-telemetry/opentelemetry-collector --version "$OTEL_VERSION" \
  -n observability -f "$VALUES/otel-collector.yaml" --wait --timeout 10m
kubectl apply -f "$ROOT/deploy/k3d/nodeports.yaml" >/dev/null

log "kafka operator (strimzi)"
kubectl create namespace shop --dry-run=client -o yaml | kubectl apply -f - >/dev/null
helm upgrade --install strimzi strimzi/strimzi-kafka-operator --version "$STRIMZI_VERSION" \
  -n strimzi --create-namespace -f "$VALUES/strimzi.yaml" --wait --timeout 10m

mkdir -p "$ROOT/runs"
if [[ ! -s "$TOKEN_FILE" ]]; then
  head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$TOKEN_FILE"
fi

log "shop (system under test)"
helm upgrade --install shop "$ROOT/deploy/helm/shop" -n shop \
  --set-file faults.token="$TOKEN_FILE" --wait=false

if [[ "${SKIP_BUILD:-0}" != "1" ]]; then
  # Same :dev tag, new image: running pods only pick it up on a restart.
  for d in ledger-service settlement-worker pricing-api; do
    kubectl -n shop rollout restart "deploy/$d" >/dev/null 2>&1 || true
  done
fi

log "waiting for kafka"
kubectl -n shop wait kafka/events --for=condition=Ready --timeout=10m
log "waiting for the shop deployments"
kubectl -n shop rollout status deploy/ledger-service --timeout=10m
kubectl -n shop rollout status deploy/settlement-worker --timeout=10m
kubectl -n shop rollout status deploy/pricing-api --timeout=5m

# Optional: the agent in the cluster, receiving Alertmanager's webhook. Off by default because a
# live agent spends money on model calls; the bench runs the agent from the host instead.
#   WITH_AGENT=1 AGENT_ARGS="--set model.allowCloud=true --set model.apiKeySecret=anthropic" just up
if [[ "${WITH_AGENT:-0}" == "1" ]]; then
  log "watchstander agent"
  docker build -q -f "$ROOT/agent/Dockerfile" -t watchstander/agent:dev "$ROOT"
  import_images watchstander/agent:dev
  # shellcheck disable=SC2086 # AGENT_ARGS is a list of --set flags
  helm upgrade --install watchstander "$ROOT/deploy/helm/watchstander" -n watchstander \
    --create-namespace ${AGENT_ARGS:-} --wait=false
fi

cat <<EOF

Ready.
  grafana       http://127.0.0.1:30300   (Shop overview dashboard; admin / watchstander)
  prometheus    http://127.0.0.1:30900
  alertmanager  http://127.0.0.1:30930
  ledger API    http://127.0.0.1:30080
  fault token   $TOKEN_FILE   (bench runner only)
EOF
