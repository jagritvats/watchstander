# Task runner. `just` works the same on Windows (Git Bash) and Linux CI.
set shell := ["bash", "-cu"]
set windows-shell := ["bash", "-cu"]

# The JVM on the dev machine cannot reach the network over IPv6; curl can. Harmless elsewhere.
export GRADLE_OPTS := "-Djava.net.preferIPv4Stack=true"

default: test

# Everything that runs without a cluster.
test: test-jvm test-py

test-jvm:
    cd apps && ./gradlew build

test-py:
    uv run pytest -q

lint:
    uv run ruff check .
    cd apps && ./gradlew compileJava compileTestJava -q

fmt:
    uv run ruff check . --fix
    uv run ruff format .

sync:
    uv sync --all-packages

# Local cluster with observability, Kafka and the shop. SKIP_BUILD=1 reuses images.
up:
    bash deploy/k3d/up.sh

down:
    bash deploy/k3d/down.sh

# Short-lived EKS demo (spends money): plan | up | status | forward | down. See deploy/terraform/aws/README.md.
aws-demo cmd:
    bash deploy/aws/demo.sh {{cmd}}

# Render and schema-check the shop chart without a cluster.
chart-check:
    helm lint deploy/helm/shop --set faults.token=ci
    helm template shop deploy/helm/shop --set faults.token=ci | kubeconform -strict -ignore-missing-schemas -summary
    helm lint deploy/helm/watchstander
    helm template ws deploy/helm/watchstander | kubeconform -strict -ignore-missing-schemas -summary
