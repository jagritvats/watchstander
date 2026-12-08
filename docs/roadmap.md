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

## Remaining / Future

- Live k3d end-to-end scripted checks covering the new tier-1/tier-2 actions (`delete-pod`,
  `set-resources`, `set-config`, `hpa-bounds`, `replay-dlq`) and startup `can-i` self-check.
- Opt-in live model benchmark comparison on `bench/profiles/shop-narrow.yaml` vs `shop-full.yaml`
  (budget-capped, owner approval required).
