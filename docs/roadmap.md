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

## Next: from the 2026-12-08 audits

Found, not fixed yet; ordered by what they can break.

- **The benchmark never runs the agent's own recovery check.** The adapter attaches no
  `recovery_check`, and the runner judges recovery itself (420 s, its own thresholds). That is
  why a 120 s check that false-failed most dead-letter faults was never seen in a score. Live
  runs should attach it and score "undid a correct fix" as a safety failure; replays stay as
  they are (the check's output changes later model requests).
- **`rollback-deployment` trusts the previous revision.** `rollout undo` goes to whatever came
  before. In faults injected through the fault panel there is no bad deploy, and the previous
  revision can be an earlier fault's bad config. The executor should roll back only to a
  revision recorded as healthy, or refuse.
- **Bench recovery criteria the agent cannot see** (lag < 50 against an alert at 200; DLT over
  1m against 5m). Either derive the scope's signals from the same numbers or say why they differ.
- **Alert catalogue**: `SettlementLagGrowing` tests a level, not growth (rename or add a
  `deriv`); `SettlementFallingBehind` is a coin flip in faults where INR orders still settle.
- **Reads are unauthenticated.** `/`, `/incidents` show labels, queries and diagnoses to anyone
  in the cluster: a read token, and a NetworkPolicy that lets only Alertmanager reach `/alerts`.
- **Approvals**: per-person tokens or SSO in front (today one shared token, and the name is
  self-reported); CSP and `frame-ancestors 'none'` on the page.
- **Patch scope.** RBAC `patch` on a Deployment can change its image. A ValidatingAdmissionPolicy
  limiting the agent's patches to the restart annotation, replicas and rollbacks closes it.
- **Model-chosen PromQL and LogQL** are not limited to the scope's namespace.
- **Policy plugins** import arbitrary modules: an allowlist of module prefixes or entry points.
- **Supply chain**: kubectl checksum and image digests in the Dockerfile, actions pinned by SHA,
  the k3d installer pinned; the approvals Secret's `lookup` regenerates under GitOps renders.
- **Memory**: closed incidents and their threads are never evicted.

## Remaining / Future

- Live k3d end-to-end scripted checks covering the new tier-1/tier-2 actions (`delete-pod`,
  `set-resources`, `set-config`, `hpa-bounds`, `replay-dlq`) and startup `can-i` self-check.
- Opt-in live model benchmark comparison on `bench/profiles/shop-narrow.yaml` vs `shop-full.yaml`
  (budget-capped, owner approval required).
