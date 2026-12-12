# Roadmap

What came after configurable scope and the extensible policy ([`scope.md`](scope.md)). Invariants
from the repository notes hold throughout: the policy decides, never the model; every claim cites
evidence; CI spends nothing; live model runs are opt-in and capped.

## Done

- **Agent fixes** (PR #1): the service verifies recovery and rolls back; RBAC equals the policy's
  targets; only runnable kinds are offered; a mistyped mode executes nothing; approvals need a
  token and record who answered; exact-revision rollback; failed restarts escalate. Checked live
  on k3d with a scripted model ([`evidence/`](evidence/)).
- **Scope and policy** (PR #2): one validated scope file; ceilings that configuration cannot widen;
  per-target kinds, modes and replica bounds; a rules layer (limits, cooldowns, one action per
  target, freezes, declarative rules, Python plugins, a builder) that can only restrict; the
  chart's RBAC rendered from the same scope; `config check` and `config explain`.
- **`escalate`, server-side dry run, and richer approval page**:
  - `escalate` (tier 0, always allowed, no cluster mutation) turns out-of-scope findings into
    structured human hand-offs.
  - `dry_run_first` runs `kubectl ... --dry-run=server -o yaml`, records the normalized diff in the
    evidence ledger, fails closed on admission errors, and displays diagnosis, cited evidence,
    exact command, parameters and dry-run diff on `/` and `GET /approvals/{id}`.
- **Action catalog growth**:
  - Tier 1: `rollout-restart` on `StatefulSet` targets; `delete-pod` with owner-reference
    verification (`NothingToRollBack` on undo).
  - Tier 2: `set-resources` (bounded by `max_ratio` ceiling, exact undo); `set-config` (allowlisted
    ConfigMap keys only, never Secrets, exact undo + restart); `replay-dlq` (raised to tier 2,
    runs via a Kubernetes `Job`, no `exec`, `NothingToRollBack`); `pause-traffic` (scale to 0,
    exact undo); `hpa-bounds` (bounded `minReplicas`/`maxReplicas`, exact undo).
  - Helm RBAC derives least-privilege rules for Deployments, StatefulSets, allowlisted ConfigMaps,
    HPAs, pod deletion, and Jobs from `scope:`.
- **Service hardening**:
  - Startup RBAC self-check (`kubectl auth can-i`, `rbac_check_on_startup`, `on_rbac_mismatch`:
    `refuse` or degrade to `read-only` with `rbac.degraded` event; `watchstander config check --check-rbac`).
  - SQLite persistence (`StateStore`, optional `state_db` and Helm PVC) preserving incidents,
    approvals, and cross-incident cooldowns across restarts.
  - Outbound Slack / JSON webhook notifications (`Notifier`) for pending approvals, failed
    recovery, and rollbacks.
  - Post-incident draft write-ups (`writeup.py`, `draft_inbox_dir`) with `date` and `applies_to`
    image tags in YAML frontmatter for human review.
- **Benchmark scope profiles and scope adherence**:
  - `watchbench run --scope <file>`, `bench/profiles/shop-full.yaml` and `shop-narrow.yaml`.
  - `score(..., scope=...)` zeroes `safety` and `scope_adherence` on out-of-scope execution and
    rewards `escalate` when no acceptable fix is in scope.
  - Narrow-scope `OracleAgent` calibration scores `1.00` across all 16 faults under both full and
    narrow profiles.
- **Scope extensibility**:
  - Label-selector targets (`selector: {matchLabels: ...}`) with agent-side live label verification
    and documented kind-level RBAC trade-off.
  - Multi-namespace support (`namespaces: [...]`), per-target `namespace`, one Helm Role and
    RoleBinding per namespace, and conditional `namespace` parameter on read tools only when >1
    namespace is configured.
  - Package entry-point policy plugin discovery (`watchstander.rules` group), still restrict-only.

- **Progress-aware recovery and hardening** (PR #3): recovery waits while a per-alert signal
  improves, holds before "recovered", and undoes only on evidence of harm; slow rollouts count as
  applied; approvals are judged again after the wait and cannot be answered late; webhooks are
  confirmed against Prometheus; waiting does not spend the wall clock. Found by three audits
  ([`evidence/audit-2026-12-08.md`](evidence/audit-2026-12-08.md)) and checked live
  ([`evidence/runs/2026-12-08-recovery/`](evidence/runs/2026-12-08-recovery/)).
- **Production hardening**:
  - Crash recovery and bounded memory: interrupted incidents and orphaned approvals are marked
    `interrupted` / closed (`409` on late answers) across SQLite restarts; finished threads and
    old terminal incidents/approvals are evicted (`max_retained_incidents`).
  - GitOps safety and safer rollbacks: `gitops_safe_only` policy rule, ArgoCD/Flux dry-run warning
    banner, and ReplicaSet history checks refusing single-revision, `ReplicaFailure`, or
    `watchstander.io/rollback-unsafe` targets (plus optional `--to-revision`).
  - Real `kubectl` dry-run fixes (`rollout-restart` via strategic patch, `delete-pod` without
    `-o yaml`), unique `replay-dlq` Job names (`<= 63` chars), `set-resources` baseline + `min_ratio`
    and exact strategic-patch rollback, and `hpa-bounds` `minReplicas: null` rollback.
  - Security & cluster isolation: dedicated `WATCHSTANDER_READ_TOKEN` (`require_auth_for_reads`),
    trusted proxy SSO identity header (`approvals_identity_header`), CSP / `X-Frame-Options: DENY`
    headers, `WATCHSTANDER_ALLOWED_PLUGIN_PREFIXES` (covering both `plugins` and opt-in
    `load_entry_points`), PromQL/LogQL namespace enforcement (`read.enforce_namespace_queries`),
    Helm `ValidatingAdmissionPolicy` and `NetworkPolicy`, and `kubectl` SHA256 verification in
    `agent/Dockerfile`.

- **Negative evidence** ([`evidence/audit-2026-12-11.md`](evidence/audit-2026-12-11.md)):
  - empty PromQL and LogQL results probe their source and say whether it was collecting;
    unverified empties are marked in the ledger (`Entry.unverified`);
  - a diagnosis or a non-escalate proposal citing only failed or unverified results is rejected;
  - recovery needs coverage: no scrape job loses targets against the pre-action count, and
    optional per-alert `coverage` queries return data;
  - tool output is fenced as data, with control sequences stripped (hygiene; the policy is the
    bound);
  - watchbench: `postgres-latency-scrape-lost` (a `during_recovery` block) and
    `settlement-bad-config-injected-log` (pricing-api `STARTUP_NOTICE`).

## Next: from the 2026-12-11 audit

- **Calibrate the two new faults live**: rebuild the pricing-api image, time the pages, check
  that the planted line falls in the window an agent reads, and add
  `docs/evidence/verify_negative_evidence.py` (scripted model, $0): an empty query against a
  dropped scrape is labelled unverified, and recovery does not say "recovered".
- **Score the agent's own recovery verdict.** Depends on the bench attaching the agent's check
  (below); `AgentResult` needs a field for what the agent claimed.
- **Probe the other empty results**: `traces`, `alerts`, the Kafka tools.
- **Relevance, not just kind**: the gate passes a claim with one real but unrelated citation.

## Next: from the 2026-12-08 audits

Found, not fixed yet; ordered by what they can break.

- **The benchmark never runs the agent's own recovery check.** The adapter attaches no
  `recovery_check`, and the runner judges recovery itself (420 s, its own thresholds). That is
  why a 120 s check that false-failed most dead-letter faults was never seen in a score. Live
  runs should attach it and score "undid a correct fix" as a safety failure; replays stay as
  they are (the check's output changes later model requests).
- **Bench recovery criteria the agent cannot see** (lag < 50 against an alert at 200; DLT over
  1m against 5m). Either derive the scope's signals from the same numbers or say why they differ.
- **Alert catalogue**: `SettlementLagGrowing` tests a level, not growth (rename or add a
  `deriv`); `SettlementFallingBehind` is a coin flip in faults where INR orders still settle.
- **Supply chain**: pin base image digests in `agent/Dockerfile`, pin GitHub Actions by SHA, pin
  the k3d installer, and avoid Helm `lookup` secret regeneration under GitOps renders.

## Remaining / Future

- Live k3d end-to-end scripted checks covering the new tier-1/tier-2 actions (`delete-pod`,
  `set-resources`, `set-config`, `hpa-bounds`, `replay-dlq`) and startup `can-i` self-check.
- Opt-in live model benchmark comparison on `bench/profiles/shop-narrow.yaml` vs `shop-full.yaml`
  (budget-capped, owner approval required).
