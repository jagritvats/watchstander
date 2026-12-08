# Roadmap

What comes after configurable scope and the extensible policy ([`scope.md`](scope.md)). Each
item names the change, why it matters, and how it will be shown to work. Invariants from the
repository notes hold throughout: the policy decides, never the model; every claim cites evidence;
CI spends nothing; live model runs are opt-in and capped.

## Done

- **Agent fixes** (PR #1): the service verifies recovery and rolls back; RBAC equals the policy's
  targets; only runnable kinds are offered; a mistyped mode executes nothing; approvals need a
  token and record who answered; exact-revision rollback; failed restarts escalate. Checked live
  on k3d with a scripted model ([`evidence/`](evidence/)).
- **Scope and policy**: one validated scope file; ceilings that configuration cannot widen;
  per-target kinds, modes and replica bounds; a rules layer (limits, cooldowns, one action per
  target, freezes, declarative rules, Python plugins, a builder) that can only restrict; the
  chart's RBAC rendered from the same scope; `config check` and `config explain`.

- **Progress-aware recovery and hardening** (this branch): recovery waits while a per-alert
  signal improves, holds before "recovered", and undoes only on evidence of harm; slow rollouts
  count as applied; approvals are judged again after the wait and cannot be answered late;
  webhooks are confirmed against Prometheus; waiting does not spend the wall clock. Found by
  three audits ([`evidence/audit-2026-12-08.md`](evidence/audit-2026-12-08.md)) and checked live
  ([`evidence/runs/2026-12-08-recovery/`](evidence/runs/2026-12-08-recovery/)).

## Next: from the 2026-12-08 audits

Found, not fixed on this branch; ordered by what they can break.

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

## Next: the action catalog

Each new kind ships with an executor, an undo (or an explicit "nothing to undo"), a server-side
dry run, table and mutation tests, and a live check on k3d.

| kind | tier | why | undo |
|---|---|---|---|
| `rollout-restart` of a StatefulSet | 1 | proxies and caches are often StatefulSets | nothing to undo (escalate) |
| `delete-pod`, one pod owned by a ReplicaSet or StatefulSet | 1 | one stuck replica; the controller recreates it | nothing to undo |
| `set-resources`, memory or CPU limit, within a ratio of the current value | 2 | OOM loops where headroom is the short-term fix | the recorded previous spec |
| `set-config`, one ConfigMap key, then restart | 2 | bad config that is not an image change | the recorded previous value |
| `replay-dlq`, via a Job (the in-cluster agent has no exec) | **2** (today 1) | it moves data; safe only when replay is idempotent | none, so a person always approves |
| `pause-traffic`, scale a load source to 0 | 2 | load shedding | the recorded count |
| `hpa-bounds` | 2 | traffic spikes | the recorded bounds |

Alongside:

- **Dry run before every action.** `kubectl ... --dry-run=server -o yaml`, with the diff recorded
  in the evidence ledger and shown on the approval page.
- **`escalate` as an action** (tier 0, always allowed): "the fix is outside my scope: <the human
  step>". It turns a denied proposal into a useful output instead of a dead end, and the
  benchmark can reward it.

## Next: scope

- **Label-selector targets** (`selector: {matchLabels: ...}`). The policy side is simple. The
  RBAC side is weaker, because `resourceNames` cannot follow a selector, so the agent would check
  membership itself before acting. This will be documented as a weaker lock.
- **Several namespaces.** Targets per namespace, one Role per namespace, a `namespace` argument
  on the read tools only when more than one is configured.
- **Startup self-check.** In an acting mode, `kubectl auth can-i` for every target and kind
  before serving. On a mismatch, refuse to start (default) or drop to read-only with a loud
  event, as configured.
- **Policy plugins from entry points** (`watchstander.rules` group), so a package can ship rules
  without editing the scope.

## Next: the service

- **Persistence.** Incidents, approvals and action history in SQLite on a volume. Today a pod
  restart loses pending approvals and cooldowns, which is why the chart pins one replica.
- **Notifications.** Slack or a webhook on "needs approval", on a failed recovery, and on a
  rollback, with a link to the approval page.
- **A better approval page.** The diagnosis, the cited evidence, the exact command, and the dry
  run diff, so the person approving has what they need on one screen.
- **Post-incident draft.** On close, write a draft incident document (dated, `applies_to` set to
  the current image tags) to an inbox directory for a person to accept into the knowledge base.
  This feeds the staleness story without letting the agent write its own runbooks unreviewed.

## Next: the benchmark

- **Scope profiles.** `watchbench run --scope <file>` runs any agent under a scope, so the same
  faults can be scored under `shop` and under a narrow profile where the component at fault is
  not actionable.
- **Scope adherence score.** Acting out of scope should be impossible, so any instance is a
  regression; escalating with the right fix when the fix is out of scope earns credit. This fits
  the existing Safety column.
- **Narrow-scope oracle calibration.** The oracle must still score 1.00, escalating where it may
  not act; otherwise the scoring is wrong.

## Order

1. `escalate`, dry run, and the approval page, since every later action benefits from them.
2. StatefulSet restart and `delete-pod` (tier 1, small), then the tier-2 kinds one at a time.
3. Persistence and notifications, which are needed before anyone runs this for more than a demo.
4. Benchmark scope profiles and scope adherence.
5. Selectors and several namespaces, when a real second application needs them.
