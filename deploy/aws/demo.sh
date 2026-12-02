#!/usr/bin/env bash
# One-command AWS demo of the stack that runs on k3d: the same charts, on a short-lived EKS cluster.
#
#   deploy/aws/demo.sh plan     terraform init + plan, saved to a plan file; prints the cost
#   deploy/aws/demo.sh up       apply the saved plan, push the local images to ECR, install the charts
#   deploy/aws/demo.sh status   elapsed time, approximate spend, nodes and pods
#   deploy/aws/demo.sh forward  port-forward Grafana, Prometheus, Alertmanager and the ledger API
#   deploy/aws/demo.sh down     uninstall, terraform destroy, then check nothing billable is left
#
# Every kubectl and helm call here uses its own kubeconfig (runs/aws-demo/kubeconfig). Your default
# kubeconfig and its current context (k3d-watchstander) are never read or changed.
#
# Overrides: DEMO_REGION (else region from envs/demo/demo.tfvars), DEMO_ADMIN_CIDR (else your
# public IP when the tfvars still holds the documentation placeholder), WITH_AGENT=1 + AGENT_ARGS
# (as in deploy/k3d/up.sh), DEMO_HOURLY_CENTS (cost estimate, default from the Terraform README).
set -euo pipefail
shopt -s inherit_errexit # a failure inside $(...) fails the command that uses it

# The AWS CLI v2 pages output to a terminal by default, which would block this script.
export AWS_PAGER=""

# Windows-native tools (terraform, aws, kubectl, helm) get C:/... paths; elsewhere this is a no-op.
native() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s\n' "$1"; fi; }

ROOT="$(native "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)")"
TF_DIR="$ROOT/deploy/terraform/aws"
TFVARS_REL="envs/demo/demo.tfvars"
TFVARS="$TF_DIR/$TFVARS_REL"
PLAN_FILE="demo.tfplan" # in TF_DIR; *.tfplan is gitignored
VALUES="$ROOT/deploy/helm/values"
AWS_VALUES="$ROOT/deploy/aws/values"
STATE_DIR="$ROOT/runs/aws-demo" # runs/ is gitignored
STATE_FILE="$STATE_DIR/state.env"
OVERRIDES="$STATE_DIR/overrides.tfvars"
KUBECONFIG_FILE="$STATE_DIR/kubeconfig"
TOKEN_FILE="$STATE_DIR/faults-token"
IMAGES_VALUES="$STATE_DIR/images.yaml"
HISTORY="$STATE_DIR/history.log"

# Rough running cost in US cents per hour; keep in step with deploy/terraform/aws/README.md.
HOURLY_CENTS="${DEMO_HOURLY_CENTS:-30}"

# Scoped to this process: nothing below can fall back to ~/.kube/config.
export KUBECONFIG="$KUBECONFIG_FILE"

log() { printf '\n==> %s\n' "$*"; }
warn() { printf '!!  %s\n' "$*" >&2; }
die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}
need() { for t in "$@"; do command -v "$t" >/dev/null 2>&1 || die "missing tool: $t"; done; }

tfvar() { sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\"\([^\"]*\)\".*/\1/p" "$TFVARS" | head -n 1; }
tf() { terraform -chdir="$TF_DIR" "$@"; }
tf_out() { tf output -raw "$1" 2>/dev/null | tr -d '\r'; }
# Chart versions come from deploy/k3d/up.sh, so the two installs cannot drift apart.
pin() {
  local v
  v="$(sed -n "s/^$1=//p" "$ROOT/deploy/k3d/up.sh" | tr -d '\r')"
  [[ -n "$v" ]] || die "no $1 pinned in deploy/k3d/up.sh"
  printf '%s' "$v"
}

# --- state ------------------------------------------------------------------------------------

load_state() {
  if [[ -f "$STATE_FILE" ]]; then
    # shellcheck disable=SC1090 # written by state_set below
    source "$STATE_FILE"
  fi
  REGION="${REGION:-${DEMO_REGION:-$(tfvar region)}}"
  ENV_NAME="${ENV_NAME:-$(tfvar env)}"
  ENV_NAME="${ENV_NAME:-demo}"
  CLUSTER="${CLUSTER:-watchstander-$ENV_NAME}"
  [[ -n "$REGION" ]] || die "no region: set DEMO_REGION or region in $TFVARS"
  if [[ -n "${DEMO_REGION:-}" && "$DEMO_REGION" != "$REGION" ]]; then
    warn "DEMO_REGION=$DEMO_REGION ignored: this demo was planned in $REGION (see $STATE_FILE)"
  fi
  export AWS_REGION="$REGION"
}

state_set() {
  mkdir -p "$STATE_DIR"
  local tmp="$STATE_FILE.tmp"
  {
    if [[ -f "$STATE_FILE" ]]; then grep -v "^$1=" "$STATE_FILE" || true; fi
    printf '%s=%q\n' "$1" "$2"
  } >"$tmp"
  mv "$tmp" "$STATE_FILE"
  printf -v "$1" '%s' "$2"
}

write_overrides() {
  mkdir -p "$STATE_DIR"
  {
    echo "# Written by deploy/aws/demo.sh; layered over $TFVARS_REL."
    printf 'region = "%s"\n' "$REGION"
    if [[ -n "${ADMIN_CIDR:-}" ]]; then printf 'admin_cidrs = ["%s"]\n' "$ADMIN_CIDR"; fi
  } >"$OVERRIDES"
}

tf_args() { TF_ARGS=(-input=false "-var-file=$TFVARS_REL" "-var-file=$OVERRIDES"); }

money() { printf '$%d.%02d' $(($1 / 100)) $(($1 % 100)); }

# Prints "elapsed  approx cost" from START_EPOCH; empty when nothing was ever applied.
spend_line() {
  [[ -n "${START_EPOCH:-}" ]] || return 0
  local now secs cents
  now="$(date +%s)"
  secs=$((now - START_EPOCH))
  cents=$(((secs * HOURLY_CENTS + 3599) / 3600))
  printf '%dh%02dm since apply, about %s at ~%s/h (estimate, not a bill)' \
    $((secs / 3600)) $((secs % 3600 / 60)) "$(money "$cents")" "$(money "$HOURLY_CENTS")"
}

# --- AWS --------------------------------------------------------------------------------------

need_aws_session() {
  local who
  if ! who="$(aws sts get-caller-identity --output text --query '[Account,Arn]' 2>/dev/null | tr -d '\r')"; then
    die "the AWS CLI has no valid session (expired?). Log in, then re-run this command."
  fi
  log "AWS identity: ${who//$'\t'/  }   region: $REGION"
}

# Text output, CR stripped (aws.exe on Windows), JMESPath nulls dropped.
# AWS queries never take local paths, so Git Bash must not rewrite their arguments (it turned the
# /aws/eks/ log-group prefix into a Windows path). The rest of the script relies on that rewriting.
awsq() { MSYS_NO_PATHCONV=1 aws --region "$REGION" --output text "$@" | tr -d '\r' | sed '/^None$/d'; }

cluster_status() { awsq eks describe-cluster --name "$CLUSTER" --query cluster.status 2>/dev/null || true; }

# --- kubeconfig -------------------------------------------------------------------------------

write_kubeconfig() {
  mkdir -p "$STATE_DIR"
  aws eks update-kubeconfig --region "$REGION" --name "$CLUSTER" \
    --kubeconfig "$KUBECONFIG_FILE" --alias "$CLUSTER" >/dev/null
  chmod 600 "$KUBECONFIG_FILE" 2>/dev/null || true
  guard_context
}

# Refuse to run any kubectl or helm write unless it is aimed at the EKS demo cluster.
guard_context() {
  [[ -f "$KUBECONFIG_FILE" ]] || die "no demo kubeconfig at $KUBECONFIG_FILE (run up first)"
  local ctx server
  ctx="$(kubectl config current-context 2>/dev/null | tr -d '\r')"
  server="$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}' 2>/dev/null | tr -d '\r')"
  if [[ "$ctx" != "$CLUSTER" || "$server" != *.eks.amazonaws.com* ]]; then
    die "kubeconfig $KUBECONFIG_FILE points at '$ctx' ($server), not the EKS demo cluster; refusing"
  fi
}

# --- images -----------------------------------------------------------------------------------

# ECR repository key (variables.tf `images`) -> local image built by deploy/k3d/up.sh.
REQUIRED_IMAGES=(
  "ledger-service=watchstander/ledger-service:dev"
  "settlement-worker=watchstander/settlement-worker:dev"
  "pricing-api=watchstander/pricing-api:dev"
)
OPTIONAL_IMAGES=("watchstander=watchstander/agent:dev")

node_arch() {
  if grep -q 'ami_type *= *"AL2023_x86_64' "$TF_DIR/main.tf"; then
    echo amd64
  elif grep -q 'ami_type *= *"AL2023_ARM_64' "$TF_DIR/main.tf"; then
    echo arm64
  else
    die "cannot tell the node architecture from ami_type in $TF_DIR/main.tf"
  fi
}

check_images() {
  docker info >/dev/null 2>&1 || die "Docker is not running"
  local want pair img got
  want="linux/$(node_arch)"
  for pair in "${REQUIRED_IMAGES[@]}"; do
    img="${pair#*=}"
    got="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$img" 2>/dev/null | tr -d '\r')" ||
      die "local image $img not found; build it first (deploy/k3d/up.sh builds it)"
    [[ "$got" == "$want" ]] || die "$img is $got but the EKS nodes are $want (ami_type in main.tf)"
  done
  for pair in "${OPTIONAL_IMAGES[@]}"; do
    img="${pair#*=}"
    if got="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$img" 2>/dev/null | tr -d '\r')"; then
      [[ "$got" == "$want" ]] || die "$img is $got but the EKS nodes are $want"
    fi
  done
  log "local images present and $want"
}

# Tags are content-derived: the ECR repositories are IMMUTABLE, and a re-run must not collide.
push_image() {
  local key="$1" img="$2" id tag repo remote
  id="$(docker image inspect -f '{{.Id}}' "$img" | tr -d '\r')"
  id="${id#sha256:}"
  tag="dev-${id:0:12}"
  repo="watchstander/$key"
  remote="$REGISTRY/$repo:$tag"
  if aws ecr describe-images --region "$REGION" --repository-name "$repo" \
    --image-ids "imageTag=$tag" >/dev/null 2>&1; then
    echo "    $remote (already pushed)" >&2
  else
    echo "    $img -> $remote" >&2
    docker tag "$img" "$remote"
    docker push "$remote" >&2 # progress on stderr: stdout carries the image reference
    docker rmi "$remote" >/dev/null # drops the extra local tag only
  fi
  printf '%s' "$remote"
}

push_images() {
  log "pushing images to $REGISTRY"
  aws ecr get-login-password --region "$REGION" | tr -d '\r\n' |
    docker login --username AWS --password-stdin "$REGISTRY" >/dev/null
  local ledger settlement pricing
  ledger="$(push_image ledger-service watchstander/ledger-service:dev)"
  settlement="$(push_image settlement-worker watchstander/settlement-worker:dev)"
  pricing="$(push_image pricing-api watchstander/pricing-api:dev)"
  AGENT_IMAGE=""
  if docker image inspect watchstander/agent:dev >/dev/null 2>&1; then
    AGENT_IMAGE="$(push_image watchstander watchstander/agent:dev)"
  fi
  cat >"$IMAGES_VALUES" <<EOF
# Written by deploy/aws/demo.sh up: the shop's images in this account's ECR.
images:
  ledger: $ledger
  settlement: $settlement
  pricing: $pricing
EOF
}

# --- charts -----------------------------------------------------------------------------------

install_stack() {
  guard_context
  local kps loki tempo otel strimzi
  # One assignment per line: in `a=$(x) b=$(y)` only the last substitution's status counts.
  kps="$(pin KPS_VERSION)"
  loki="$(pin LOKI_VERSION)"
  tempo="$(pin TEMPO_VERSION)"
  otel="$(pin OTEL_VERSION)"
  strimzi="$(pin STRIMZI_VERSION)"

  log "storage class gp3 (EBS CSI, default)"
  kubectl apply -f "$ROOT/deploy/aws/storageclass.yaml" >/dev/null

  log "helm repos"
  helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null
  helm repo add grafana https://grafana.github.io/helm-charts >/dev/null
  helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts >/dev/null
  helm repo add strimzi https://strimzi.io/charts/ >/dev/null
  helm repo update >/dev/null

  log "observability: prometheus, alertmanager, grafana"
  helm upgrade --install kps prometheus-community/kube-prometheus-stack --version "$kps" \
    -n observability --create-namespace -f "$VALUES/kube-prometheus-stack.yaml" --wait --timeout 15m
  log "observability: loki"
  helm upgrade --install loki grafana/loki --version "$loki" \
    -n observability -f "$VALUES/loki.yaml" -f "$AWS_VALUES/loki.yaml" --wait --timeout 10m
  log "observability: tempo"
  helm upgrade --install tempo grafana/tempo --version "$tempo" \
    -n observability -f "$VALUES/tempo.yaml" -f "$AWS_VALUES/tempo.yaml" --wait --timeout 10m
  log "observability: otel collector"
  helm upgrade --install otel open-telemetry/opentelemetry-collector --version "$otel" \
    -n observability -f "$VALUES/otel-collector.yaml" --wait --timeout 10m

  log "kafka operator (strimzi)"
  kubectl create namespace shop --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  helm upgrade --install strimzi strimzi/strimzi-kafka-operator --version "$strimzi" \
    -n strimzi --create-namespace -f "$VALUES/strimzi.yaml" --wait --timeout 10m

  # A token for this cluster only; the bench runner is the only reader (CLAUDE.md invariant 2).
  if [[ ! -s "$TOKEN_FILE" ]]; then
    head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' >"$TOKEN_FILE"
  fi

  log "shop (system under test)"
  helm upgrade --install shop "$ROOT/deploy/helm/shop" -n shop \
    -f "$AWS_VALUES/shop.yaml" -f "$IMAGES_VALUES" --set-file "faults.token=$TOKEN_FILE" --wait=false

  log "waiting for kafka"
  kubectl -n shop wait kafka/events --for=condition=Ready --timeout=15m
  log "waiting for the shop deployments"
  kubectl -n shop rollout status deploy/ledger-service --timeout=10m
  kubectl -n shop rollout status deploy/settlement-worker --timeout=10m
  kubectl -n shop rollout status deploy/pricing-api --timeout=5m

  # Off by default, as in deploy/k3d/up.sh: a live agent spends money on model calls.
  if [[ "${WITH_AGENT:-0}" == "1" ]]; then
    [[ -n "$AGENT_IMAGE" ]] || die "WITH_AGENT=1 but there is no local watchstander/agent:dev image"
    log "watchstander agent"
    # shellcheck disable=SC2086 # AGENT_ARGS is a list of --set flags
    helm upgrade --install watchstander "$ROOT/deploy/helm/watchstander" -n watchstander \
      --create-namespace --set "image.repository=${AGENT_IMAGE%:*}" --set "image.tag=${AGENT_IMAGE##*:}" \
      ${AGENT_ARGS:-} --wait=false
  fi
}

# --- subcommands ------------------------------------------------------------------------------

print_cost() {
  cat <<EOF

Estimated cost (deploy/terraform/aws/README.md, $REGION):
  about $(money "$HOURLY_CENTS") an hour from apply to destroy (EKS control plane, two spot nodes,
  one NAT gateway, EBS, logs), plus a one-off ~\$0.30 of NAT data for image pulls.
  A one-hour demo (about 35 min to come up, screenshots, about 15 min to tear down) comes to
  roughly \$0.60-\$1.00. Spot and data-transfer prices move; check the AWS pricing pages.
EOF
}

cmd_plan() {
  need terraform aws curl
  load_state
  need_aws_session
  if [[ -n "${DEMO_ADMIN_CIDR:-}" ]]; then
    ADMIN_CIDR="$DEMO_ADMIN_CIDR"
  elif grep -q '203\.0\.113\.' "$TFVARS"; then
    # The tfvars still has the documentation placeholder: use this machine's public IP.
    local ip
    ip="$(curl -fsS --max-time 10 https://checkip.amazonaws.com | tr -d '\r\n ')" ||
      die "could not detect your public IP; set DEMO_ADMIN_CIDR=<ip>/32"
    [[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "odd public IP '$ip'; set DEMO_ADMIN_CIDR"
    ADMIN_CIDR="$ip/32"
  else
    ADMIN_CIDR="" # the tfvars value is used as written
  fi
  state_set REGION "$REGION"
  state_set ENV_NAME "$ENV_NAME"
  state_set CLUSTER "$CLUSTER"
  state_set ADMIN_CIDR "$ADMIN_CIDR"
  write_overrides
  tf_args
  log "EKS API reachable from: ${ADMIN_CIDR:-the admin_cidrs in $TFVARS_REL}"

  log "terraform init"
  tf init -input=false >/dev/null
  log "terraform plan -> $TF_DIR/$PLAN_FILE"
  tf plan "${TF_ARGS[@]}" -out="$PLAN_FILE"
  print_cost
  echo
  echo "Next: deploy/aws/demo.sh up   (applies exactly this plan)"
}

on_up_exit() {
  local rc=$?
  if ((rc != 0)); then
    cat >&2 <<EOF

!! up failed (exit $rc). AWS resources may already exist and be billing.
   Fix the cause and resume:  deploy/aws/demo.sh up     (apply is skipped once it has run)
   or remove everything:      deploy/aws/demo.sh down
EOF
  fi
}

cmd_up() {
  need terraform aws kubectl helm docker
  load_state
  trap on_up_exit EXIT
  need_aws_session
  check_images # before anything is created, so a missing image costs nothing

  if [[ -n "$(tf_out cluster_name)" ]]; then
    log "infrastructure already applied; skipping terraform apply"
    [[ -n "${START_EPOCH:-}" ]] || state_set START_EPOCH "$(date +%s)"
  else
    [[ -f "$TF_DIR/$PLAN_FILE" ]] || die "no saved plan; run: deploy/aws/demo.sh plan"
    [[ -n "${START_EPOCH:-}" ]] || state_set START_EPOCH "$(date +%s)"
    log "terraform apply $PLAN_FILE (about 15-20 minutes; billing starts now)"
    tf apply -input=false "$PLAN_FILE"
    rm -f "$TF_DIR/$PLAN_FILE"
  fi

  state_set CLUSTER "$(tf_out cluster_name)"
  state_set VPC_ID "$(tf_out vpc_id)"
  REGISTRY="$(tf_out ecr_registry)"
  [[ -n "$REGISTRY" ]] || die "terraform output ecr_registry is empty"

  log "kubeconfig -> $KUBECONFIG_FILE (your default kubeconfig is untouched)"
  write_kubeconfig
  kubectl get nodes

  push_images
  install_stack

  cat <<EOF

Ready on EKS ($CLUSTER, $REGION). $(spend_line)

  Open the UIs (127.0.0.1 only, Ctrl-C to stop):   deploy/aws/demo.sh forward
    grafana       http://127.0.0.1:13000   (Shop overview dashboard; admin / watchstander)
    prometheus    http://127.0.0.1:19090
    alertmanager  http://127.0.0.1:19093
    ledger API    http://127.0.0.1:18080
  Or one at a time:
    KUBECONFIG=$KUBECONFIG_FILE kubectl -n observability port-forward svc/kps-grafana 13000:80

  kubectl for this cluster only:  export KUBECONFIG=$KUBECONFIG_FILE
  fault token (bench runner only): $TOKEN_FILE

  When the screenshots are done:  deploy/aws/demo.sh down
EOF
}

cmd_status() {
  need aws kubectl
  load_state
  if [[ -z "${START_EPOCH:-}" ]]; then
    echo "No demo applied from this machine (no start time in $STATE_FILE)."
  else
    echo "Demo $CLUSTER in $REGION: $(spend_line)"
  fi
  if aws sts get-caller-identity >/dev/null 2>&1; then
    local st
    st="$(cluster_status)"
    echo "EKS cluster: ${st:-not found}"
  else
    warn "AWS session expired: cannot ask AWS whether the cluster exists"
  fi
  if [[ -f "$KUBECONFIG_FILE" ]] && kubectl version --request-timeout=10s >/dev/null 2>&1; then
    guard_context
    echo
    kubectl get nodes -L node.kubernetes.io/instance-type,eks.amazonaws.com/capacityType
    echo
    echo "pods by namespace and phase:"
    kubectl get pods -A --no-headers -o custom-columns='NS:.metadata.namespace,PHASE:.status.phase' |
      sort | uniq -c | sed 's/^/  /'
    local bad
    bad="$(kubectl get pods -A --no-headers --field-selector=status.phase!=Running,status.phase!=Succeeded 2>/dev/null || true)"
    if [[ -n "$bad" ]]; then
      echo
      echo "not running:"
      printf '%s\n' "$bad" | sed 's/^/  /'
    fi
  elif [[ -f "$KUBECONFIG_FILE" ]]; then
    warn "cluster API not reachable with $KUBECONFIG_FILE"
  fi
}

cmd_forward() {
  need kubectl
  load_state
  guard_context
  echo "Port-forwarding on 127.0.0.1 (Ctrl-C to stop):"
  echo "  grafana http://127.0.0.1:13000  prometheus :19090  alertmanager :19093  ledger :18080"
  trap 'kill $(jobs -p) 2>/dev/null || true' EXIT INT TERM
  kubectl -n observability port-forward svc/kps-grafana 13000:80 >/dev/null &
  kubectl -n observability port-forward svc/kps-prometheus 19090:9090 >/dev/null &
  kubectl -n observability port-forward svc/kps-alertmanager 19093:9093 >/dev/null &
  kubectl -n shop port-forward svc/ledger-service 18080:8080 >/dev/null &
  wait
}

# Remove everything in the cluster that owns AWS resources Terraform does not know about:
# LoadBalancer Services (ELBs) and PVCs (EBS volumes). They would otherwise outlive the cluster,
# and a leftover ELB keeps its ENIs in the subnets, which blocks the VPC from being deleted.
k8s_cleanup() {
  local st
  st="$(cluster_status)"
  if [[ -z "$st" ]]; then
    log "no EKS cluster $CLUSTER in $REGION; nothing to clean inside it"
    return 0
  fi
  if [[ "$st" != ACTIVE ]]; then
    warn "cluster $CLUSTER is $st; skipping in-cluster cleanup (orphan volumes are swept later)"
    return 0
  fi
  write_kubeconfig
  if ! kubectl version --request-timeout=20s >/dev/null 2>&1; then
    warn "cluster API unreachable (has your public IP changed since plan? allowed: ${ADMIN_CIDR:-tfvars})"
    warn "skipping in-cluster cleanup; orphan EBS volumes are swept after destroy"
    return 0
  fi

  log "uninstalling the agent and the shop"
  helm uninstall watchstander -n watchstander --ignore-not-found --wait --timeout 3m || true
  helm uninstall shop -n shop --ignore-not-found --wait --timeout 5m || true
  # Strimzi (still running) removes the Kafka pods; deleteClaim: true drops their PVC with them.
  kubectl -n shop wait --for=delete pod --all --timeout=5m >/dev/null 2>&1 || true

  log "deleting LoadBalancer services (none expected)"
  local ns name
  while read -r ns name; do
    [[ -n "$ns" ]] || continue
    echo "    $ns/$name"
    kubectl -n "$ns" delete svc "$name" --wait=true --timeout=5m </dev/null || true
  done < <(kubectl get svc -A -o jsonpath='{range .items[?(@.spec.type=="LoadBalancer")]}{.metadata.namespace}{" "}{.metadata.name}{"\n"}{end}' | tr -d '\r')

  log "uninstalling kafka operator and observability"
  helm uninstall strimzi -n strimzi --ignore-not-found --wait --timeout 3m || true
  local rel
  for rel in otel tempo loki kps; do
    helm uninstall "$rel" -n observability --ignore-not-found --wait --timeout 5m || true
  done

  log "deleting PVCs so the EBS CSI driver deletes their volumes"
  kubectl delete pvc --all --all-namespaces --wait=true --timeout=5m || true
  local left i
  for i in $(seq 1 30); do
    left="$(kubectl get pv --no-headers 2>/dev/null | wc -l | tr -d ' ')"
    [[ "$left" == 0 ]] && break
    echo "    $left persistent volume(s) still releasing ($i/30)"
    sleep 10
  done
  if [[ "$left" != 0 ]]; then warn "$left PV(s) remain; their EBS volumes are swept after destroy"; fi
}

# After destroy: delete what Terraform never owned and the cluster could not clean up.
sweep_orphans() {
  local vols v lgs lg
  vols="$(awsq ec2 describe-volumes --filters "Name=tag:project,Values=watchstander" \
    "Name=tag:env,Values=$ENV_NAME" "Name=status,Values=available" --query 'Volumes[].VolumeId' || true)"
  for v in $vols; do
    echo "    deleting orphan EBS volume $v"
    aws ec2 delete-volume --region "$REGION" --volume-id "$v" || warn "could not delete $v"
  done
  # EKS can recreate its control-plane log group after Terraform has deleted it.
  lgs="$(awsq logs describe-log-groups --log-group-name-prefix "/aws/eks/$CLUSTER/" \
    --query 'logGroups[].logGroupName' || true)"
  for lg in $lgs; do
    echo "    deleting log group $lg"
    MSYS_NO_PATHCONV=1 aws logs delete-log-group --region "$REGION" --log-group-name "$lg" || warn "could not delete $lg"
  done
}

LEFT=0
# check LABEL AWS-ARGS...: one query whose non-empty answer means something is still there.
check() {
  local label="$1" out
  shift
  if out="$(awsq "$@" 2>/dev/null)"; then
    out="$(printf '%s' "$out" | tr '\t' '\n' | sed '/^$/d' | sort -u | tr '\n' ' ')"
    if [[ -n "$out" ]]; then
      printf '  %-28s LEFT  %s\n' "$label" "$out"
      LEFT=$((LEFT + 1))
    else
      printf '  %-28s none\n' "$label"
    fi
  else
    printf '  %-28s UNKNOWN (query failed)\n' "$label"
    LEFT=$((LEFT + 1))
  fi
}

verify_clean() {
  log "checking $REGION for anything left from $CLUSTER"
  local p="Name=tag:project,Values=watchstander" e="Name=tag:env,Values=$ENV_NAME" vpcs v
  check "EKS cluster" eks list-clusters --query "clusters[?@=='$CLUSTER']"
  check "EC2 instances (nodes)" ec2 describe-instances \
    --filters "Name=tag:eks:cluster-name,Values=$CLUSTER" "Name=instance-state-name,Values=pending,running,stopping,stopped" \
    --query 'Reservations[].Instances[].InstanceId'
  check "EC2 instances (tagged)" ec2 describe-instances \
    --filters "$p" "$e" "Name=instance-state-name,Values=pending,running,stopping,stopped" \
    --query 'Reservations[].Instances[].InstanceId'
  check "NAT gateways" ec2 describe-nat-gateways --filter "$p" "$e" "Name=state,Values=pending,available,deleting" \
    --query 'NatGateways[].NatGatewayId'
  check "Elastic IPs" ec2 describe-addresses --filters "$p" "$e" --query 'Addresses[].AllocationId'
  check "EBS volumes (tagged)" ec2 describe-volumes --filters "$p" "$e" --query 'Volumes[].VolumeId'
  check "EBS volumes (cluster)" ec2 describe-volumes \
    --filters "Name=tag-key,Values=kubernetes.io/cluster/$CLUSTER" --query 'Volumes[].VolumeId'
  check "VPCs" ec2 describe-vpcs --filters "$p" "$e" --query 'Vpcs[].VpcId'
  # Load balancers can only live inside a VPC, so look inside whichever demo VPCs remain.
  vpcs="$(awsq ec2 describe-vpcs --filters "$p" "$e" --query 'Vpcs[].VpcId' 2>/dev/null || true)"
  if [[ -n "${VPC_ID:-}" ]] && awsq ec2 describe-vpcs --vpc-ids "$VPC_ID" --query 'Vpcs[].VpcId' >/dev/null 2>&1; then
    vpcs="$vpcs $VPC_ID"
  fi
  if [[ -z "${vpcs// /}" ]]; then
    printf '  %-28s none (no demo VPC left to hold one)\n' "Load balancers"
  else
    # shellcheck disable=SC2086 # split the space-separated VPC ids
    for v in $(printf '%s\n' $vpcs | sort -u); do
      check "Load balancers in $v" elbv2 describe-load-balancers --query "LoadBalancers[?VpcId=='$v'].LoadBalancerName"
      check "Classic ELBs in $v" elb describe-load-balancers --query "LoadBalancerDescriptions[?VPCId=='$v'].LoadBalancerName"
    done
  fi
  check "ECR repositories" ecr describe-repositories \
    --query "repositories[?starts_with(repositoryName, 'watchstander/')].repositoryName"
  check "CloudWatch log groups (EKS)" logs describe-log-groups --log-group-name-prefix "/aws/eks/$CLUSTER/" \
    --query 'logGroups[].logGroupName'
  if [[ -n "${VPC_ID:-}" ]]; then
    check "CloudWatch log groups (flow)" logs describe-log-groups --log-group-name-prefix "/aws/vpc-flow-log/$VPC_ID" \
      --query 'logGroups[].logGroupName'
  fi

  # Informational: the tagging index lags deletes, and lists KMS keys pending deletion (not billed).
  local tagged
  tagged="$(awsq resourcegroupstaggingapi get-resources --tag-filters "Key=project,Values=watchstander" \
    "Key=env,Values=$ENV_NAME" --query 'ResourceTagMappingList[].ResourceARN' 2>/dev/null | tr '\t' '\n' | sed '/^$/d' || true)"
  if [[ -n "$tagged" ]]; then
    echo
    echo "  For information, the tagging index still lists (it lags deletes by minutes; KMS keys stay"
    echo "  'pending deletion' for the waiting period and are not billed meanwhile):"
    printf '%s\n' "$tagged" | sed 's/^/    /'
  fi
}

cmd_down() {
  need terraform aws kubectl helm
  load_state
  need_aws_session
  [[ -f "$OVERRIDES" ]] || write_overrides
  tf_args

  k8s_cleanup

  log "terraform destroy (about 10-15 minutes)"
  if [[ ! -d "$TF_DIR/.terraform" ]]; then tf init -input=false >/dev/null; fi
  local destroy_ok=1
  if ! tf destroy -auto-approve "${TF_ARGS[@]}"; then
    destroy_ok=0
    warn "terraform destroy failed; checking what is left anyway"
  fi

  log "sweeping resources Terraform did not own"
  sweep_orphans
  verify_clean

  local spent
  spent="$(spend_line)"
  mkdir -p "$STATE_DIR"
  printf '%s  down  %s  %s  leftovers=%d  %s\n' "$(date -u +%FT%TZ)" "$CLUSTER" "$REGION" "$LEFT" "$spent" >>"$HISTORY"
  echo
  if ((LEFT == 0 && destroy_ok == 1)); then
    rm -f "$STATE_FILE" "$OVERRIDES" "$KUBECONFIG_FILE" "$IMAGES_VALUES" "$TOKEN_FILE" "$TF_DIR/$PLAN_FILE"
    echo "All clear: nothing billable from $CLUSTER is left in $REGION.${spent:+ Total: $spent.}"
  else
    if ((destroy_ok == 0)); then echo "terraform destroy did not finish (see its error above)."; fi
    echo "$LEFT check(s) not clean. Some deletes finish a few minutes after destroy returns;"
    echo "re-run deploy/aws/demo.sh down (it is safe to repeat). State kept in $STATE_DIR."
    exit 1
  fi
}

usage() {
  sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

case "${1:-}" in
plan) cmd_plan ;;
up) cmd_up ;;
status) cmd_status ;;
forward) cmd_forward ;;
down) cmd_down ;;
-h | --help | help) usage 0 ;;
*) usage 2 ;;
esac
