# Case study: an AI on-call engineer you can trust with production

## The problem

AI "SRE agents" are everywhere, and almost all of them are judged on one thing: did they name the
root cause? That is the easy half. On-call, the questions that matter are different. Did it
prove its claim, or guess? Did it ask before restarting something? Did it touch a healthy service?
Did the system actually recover, or did the agent just say so? And what did the incident cost?

None of the open AI-SRE benchmarks score those. So I built both halves: an agent designed to be
safe to run against production, and a benchmark that measures exactly that.

## What I built

**A realistic system to break.** A payments-style backend on Kubernetes: a Spring Boot 4 order API
(Java 21 virtual threads, Postgres) that publishes to Kafka, a settlement worker with retry topics
and a dead-letter topic, and a Python pricing service behind Redis. Full OpenTelemetry tracing
(an order is one trace across Kafka), Prometheus metrics, Loki logs, Grafana dashboards and
symptom-level SLO alerts routed through Alertmanager.

**16 faults that do not announce themselves.** Memory leaks that only a rollback fixes, Hikari
pool exhaustion, virtual-thread pinning, Kafka rebalance storms, poison messages, retry storms,
bad config and secret rotations, slow dependencies two hops from the alert, and a control
incident where nothing is broken. A *staleness* category plants old runbooks and past incidents
that look like the current page but no longer apply. The injection panel is invisible to every
signal the agent can read, so it has to diagnose from symptoms, like a person would.

**An agent built around guardrails, not prompts.**

- Every tool result gets an evidence id; a diagnosis citing evidence the agent never saw is
  rejected.
- The model only *proposes* actions. A deterministic, mutation-tested policy decides: scoped and
  reversible actions may run, wide ones wait for human approval, irreversible ones are refused.
- After acting it verifies recovery against the alerting system and rolls its own change back if
  recovery did not happen.
- A hard budget caps dollars, tokens, tool calls and time per incident.
- Model turns are recorded and replayed, so a recorded run reruns for $0 with no model calls; CI runs the oracle and null agents on a real cluster.
- The same tools are exposed over MCP, so Claude Code (and HolmesGPT) are benchmarked on the same
  footing.

**Production-grade delivery around it.** Helm charts (the agent's with least-privilege RBAC),
Argo CD app-of-apps, Terraform for AWS (VPC, EKS, ECR), and GitHub Actions running tests,
`terraform validate`, tflint, checkov, kubeconform, and a k3d benchmark smoke test.

## Results

Calibration on k3d: a scripted agent that knows every answer scored 0.99 across 12 faults, 1.00
on eleven. The one miss was a bench bug (a pod from the previous fault's clean-up exiting
mid-run), found by this run and fixed. Every fault paged on a symptom alert within 20 s to
3.5 min. In CI, on every push, the same agent scores 1.00 and a do-nothing agent 0.50 and 0.25.
Details: [`docs/results/`](../results/README.md).

## Decisions worth explaining

- **Simple loop, strong harness.** Hand-built root-cause workflows lose to a plain tool loop with
  good tools. The value is in the evidence ledger, the policy and the recovery check.
- **Policy in code, not in the prompt.** A rule in a prompt is advice. A rule in `policy.py`,
  covered by a table of tests and by planted-bug (mutation) tests, is enforcement.
- **Integer money.** Costs are integer micro-dollars from the API's usage numbers to the report,
  rounded up, so no float drift hides in a cost comparison.
- **Real failures, found live.** Bringing it up on a cluster surfaced bugs no unit test caught: a
  library compiled without `-parameters` made the fault panel fail on every call, a chart default
  silently stopped Alertmanager from starting, and a load-generator upgrade removed a flag. Each is
  fixed and written down.

## Stack

Java 21, Spring Boot 4, Kafka (Strimzi), PostgreSQL, Redis, Python, FastAPI, Kubernetes, Helm,
Argo CD, Terraform, AWS EKS, OpenTelemetry, Prometheus, Alertmanager, Loki, Tempo, Grafana, k6,
Testcontainers, GitHub Actions, Anthropic SDK, MCP.
