# Scope and policy

What watchstander may look at and change comes from one file, the **scope**. The **policy** decides
each action the model proposes, and you can extend it with your own rules. This page covers both.

- [The rule that does not bend](#the-rule-that-does-not-bend)
- [Quick start](#quick-start)
- [Scope file reference](#scope-file-reference)
- [How a proposed action is decided](#how-a-proposed-action-is-decided)
- [Extending the policy](#extending-the-policy)
- [Recipes](#recipes)
- [What the model sees](#what-the-model-sees)
- [Deploying with Helm](#deploying-with-helm)
- [How this is tested](#how-this-is-tested)

## The rule that does not bend

**Configuration may narrow what the code allows, never widen it.** The ceilings live in code. A
scope that tries to pass one fails to load, and the error names the setting:

| ceiling (in code) | what a scope may do | refused |
|---|---|---|
| action kinds: `policy.CATALOG` | switch a kind off, allow it on some targets only | unknown kinds (`kubectl-exec`) |
| tiers: 0 escalate (no cluster write), 1 scoped and reversible, 2 wide, 3 irreversible | raise a tier (restart becomes tier 2 and needs approval) | lowering a tier; restricting tier-0 `escalate`; enabling or allowing any tier-3 kind (purge, delete) |
| modes: `read-only` < `approve-all` < `auto-tier1` | a stricter mode for one target | a looser one (a target mode never loosens the global mode) |
| readable kinds: `tools.kube.KINDS` | read fewer kinds | `secrets`, or any kind not in the list |
| replicas: at most 50 | set per-target bounds | bounds above 50, or min above max |
| resource limit ratio: at most 4.0x | set per-target `resources.max_ratio` | ratio above 4.0x or ≤ 1.0x |
| policy rules | add restrictions | rules that allow: they cannot (see below) |

Unknown keys are errors too, so a typo such as `mod: auto-tier1` cannot silently do nothing.

With no scope file, the built-in default reproduces the original behaviour exactly: the shop demo's
seven deployments, `approve-all`, no limits. Recorded benchmark runs still replay.

## Quick start

```bash
uv run watchstander config check --config examples/scope/shop.yaml
uv run watchstander config explain rollout-restart ledger-service --config examples/scope/strict.yaml
uv run watchstander config explain scale-deployment pricing-api --replicas 9 --mode auto-tier1
uv run watchstander serve --config my-scope.yaml          # or WATCHSTANDER_CONFIG=my-scope.yaml
```

`config check` validates the file, loads the plugins, and prints per target what the agent may do
and in which mode. `config explain` prints the verdict for one action, the core's verdict, and the
rules that were consulted. Every command (`serve`, `investigate`, `tools`, `mcp`) takes `--config`.
Flags given on the command line (`--mode`, `--namespace`, `--knowledge`, `--max-usd`,
`--recovery-timeout`) override the file, and the result is validated again.

Examples: [`examples/scope/shop.yaml`](../examples/scope/shop.yaml) (the demo, as the chart deploys
it), [`generic.yaml`](../examples/scope/generic.yaml) (a starting point for your own app),
[`strict.yaml`](../examples/scope/strict.yaml) (per-target modes, freezes, declarative rules, a plugin).

## Scope file reference

```yaml
version: 1                       # required to be 1 when given
namespace: shop                  # primary namespace
namespaces: [shop, payments]     # optional: when set (>1), read tools gain a namespace arg
mode: approve-all                # read-only | approve-all | auto-tier1
dry_run_first: true              # run server-side dry-run and diff before acting
gitops_safe_only: false          # deny spec-mutating actions that conflict with ArgoCD/Flux self-heal
rbac_check_on_startup: true      # run `kubectl auth can-i` for every writable target at startup
on_rbac_mismatch: refuse         # refuse | read-only
require_auth_for_reads: false    # require WATCHSTANDER_READ_TOKEN on /, /incidents, /approvals/{id}
approvals_identity_header: null  # e.g. X-Forwarded-Email; when set, overrides self-reported approver
max_retained_incidents: 200      # cap in-memory terminal incidents and answered approvals

kinds:                           # per action kind; only narrowing settings
  set-config: {enabled: false}   # off everywhere
  rollback-deployment: {tier: 2} # raise a tier: now it needs a human

targets:                         # Deployments or StatefulSets by name or label selector
  - name: ledger-service
    mode: read-only              # stricter than the global mode, for this target only
  - name: pricing-api
    kind: Deployment             # Deployment (default) | StatefulSet
    actions: [rollout-restart, rollback-deployment, delete-pod, set-resources, hpa-bounds]
    replicas: {min: 2, max: 8}   # bounds for scale-deployment and hpa-bounds (ceiling 50)
    resources: {min_ratio: 0.5, max_ratio: 2.0}  # bounds for set-resources (max ceiling 4.0)
    hpa: pricing-api             # optional HPA name (defaults to target name)
  - name: settlement-worker
    configmap: {name: settlement-cfg, allowed_keys: [BATCH_SIZE]}   # never Secrets
    dlq_job: {image: watchstander/dlq-replayer:v1}                  # tier-2 Job, no exec
  - namespace: payments
    selector: {matchLabels: {watchstander.io/actionable: "true"}}   # weaker RBAC lock (no resourceNames)
    actions: [rollout-restart]

policy:
  limits:
    max_actions_per_incident: 3  # default: no cap
    cooldown_seconds: 600        # per target, across incidents (default 0: off)
  freeze:                        # change windows; during one, actions are denied (or need approval)
    - days: [sat, sun]           # default: every day
      start: "00:00"             # HH:MM, default 00:00
      end: "24:00"               # default 24:00; a window may cross midnight (22:00-06:00)
      timezone: UTC              # IANA name
      then: deny                 # deny | needs-approval
      reason: weekend freeze
  rules:                         # declarative rules, see below
    - name: payment-restarts-ask
      kinds: [rollout-restart]
      targets: [settlement-worker]
      min_tier: 1                # match only kinds at this tier or above
      then: needs-approval       # deny | needs-approval
      reason: a human's call
  plugins:                       # Python rules, "module:attr"; govern with WATCHSTANDER_ALLOWED_PLUGIN_PREFIXES
    - watchstander.contrib.rules:business_hours_only_for_wide_actions
  load_entry_points: false       # opt-in discovery of `watchstander.rules` package entry points

read:
  kinds: [pods, deployments, replicasets, services, endpoints, events, configmaps]
  kafka: false                   # Kafka admin tools (exec into the broker); default: the env var
  knowledge: [runbooks]          # runbook and past-incident directories
  enforce_namespace_queries: false  # require every PromQL/LogQL selector to filter to scoped namespaces

system:                          # what the model is told about the system it guards
  summary: a small payments system
  description: |-
    - ledger-service (Java): ...
  components: [ledger-service, postgres, ...]   # what a diagnosis may name; "none" is added

budget: {max_usd: "1.00", max_tool_calls: 60, max_wall_seconds: 900}
state_db: /var/lib/watchstander/state.sqlite   # optional SQLite persistence across restarts
draft_inbox_dir: /var/lib/watchstander/inbox   # optional post-incident draft write-ups
notifications:
  webhook_url_env: WATCHSTANDER_WEBHOOK_URL
  slack_webhook_env: WATCHSTANDER_SLACK_WEBHOOK
  public_url: https://watchstander.internal
recovery_timeout_seconds: 120    # the floor: how long to wait when nothing shows progress
recovery:                        # see "Verifying recovery" below
  max_seconds: 900               # wait up to this long while the signal improves
  hold_seconds: 60               # the page must stay clear this long (a flap restarts it)
  signals:
    SettlementLagGrowing: {promql: 'sum(kafka_consumergroup_lag{topic="orders.placed"})', direction: down, target: 200}
  coverage:                      # data that must still be there before "recovered"
    PodRestarting: 'count(kube_pod_info{namespace="shop"})'
approval_timeout_seconds: 600    # an unanswered approval counts as declined
dedup_labels: [service, namespace]   # one incident per alertname + these labels
```

## How a proposed action is decided

```
model proposes ──> core policy (policy.decide) ──deny──> recorded as a recommendation
                         │ allow / needs-approval
                         v
                   rules, in order ──> the strictest answer wins ──> needs-approval: a human
                                                                ──> allow: the executor runs it
```

1. **The core** (`agent/watchstander/policy.py`): is the kind known and below tier 3, enabled in
   this scope, the target in scope, the kind allowed on that target, the effective mode (the
   stricter of the global and the target's) able to run it, and the executor able to perform it?
   A deny here is final, and no rule runs.
2. **The rules** (`agent/watchstander/rules.py`): each rule sees a `Request` and answers nothing,
   `needs-approval` or `deny`. The strictest answer wins, and the first deny stops the chain.

The built-in rules, configured by the scope's `policy:` block:

| rule | what it does |
|---|---|
| `max-actions-per-incident` | denies once this incident has taken N actions |
| `cooldown` | denies an action on a target that was changed less than N seconds ago, by any incident |
| `one-action-per-target` | denies while another incident is acting on the same target |
| `replica-bounds` | denies a scale outside the target's `replicas` bounds, or a count that is not a whole number |
| `gitops-safe-only` | when enabled, denies spec-mutating actions (`scale-deployment`, `rollback-deployment`, `set-resources`, `set-config`, `pause-traffic`, `hpa-bounds`) |
| `freeze:<reason>` | denies (or asks a human) inside a freeze window |
| declarative `policy.rules` | restricts when every given condition matches |

**Guarantees.** Rules can only restrict:

- a rule cannot allow anything; one that answers `allow` is treated as a bug and *denies*;
- a rule that raises denies, and the reason names it (fail closed);
- adding any rule never makes a decision more permissive than it was without it.

## Verifying recovery

After an action runs, the agent decides whether it worked. A fixed wait gets this wrong in both
directions: consumer lag after a correct rollback drains at (consume rate - produce rate), so the
page can keep firing for minutes while the backlog falls steadily, and undoing that rollback would
redeploy the known-bad revision; and an alert that clears for one poll and comes back is not a
recovery. So the check has three outcomes, and only evidence of harm undoes anything:

| Outcome | When | What happens |
|---|---|---|
| **recovered** | the page is clear, its signal (if any) is at target, the data behind it is still there (coverage, below), and all three stay so for `hold_seconds` | done |
| **harm** | a page fires that was not firing or pending just before the action; or the signal is clearly worse than just before the action (`worsen_margin`) and has stopped recovering, after `settle_seconds` | undo: exact-revision rollback, previous replica count; a restart is escalated |
| **not recovered, no harm** | past the floor (`recovery_timeout_seconds`) with no progress for `stall_seconds`; or still improving at `max_seconds`; or the page looks clear but its data is missing | left in place; the agent escalates with the signal's start and end values and, if improving, an estimate of the time left, or with what data is missing. `undo_on_timeout: true` restores the old undo-on-timeout behaviour |

A **signal** is one PromQL value per alert and the side that is better:

```yaml
recovery:
  max_seconds: 900        # the cap, only reached while the signal keeps improving
  hold_seconds: 60
  stall_seconds: 120      # past the floor, give up once no progress for this long
  settle_seconds: 60      # a rollout's own churn (lag rising while pods restart) is not harm
  min_progress: 0.02      # progress closes at least 2% of the remaining distance
  worsen_margin: 0.5      # harm: further from target than before the action by 50% of the distance
  undo_on_timeout: false
  signals:
    SettlementLagGrowing:
      promql: 'sum(kafka_consumergroup_lag{topic="orders.placed"})'
      direction: down     # down: smaller is better; up: larger is better
      target: 200         # the alert's threshold is a good default
```

Notes:

- Use a shorter window in the signal than the alert uses (`rate(...[1m])` against an alert on
  `[2m]` with `for: 2m`): the signal then shows progress, or harm, before the alert can.
- The signal at target while the alert is still firing counts as progress: the alert's own
  windows and `for:` are catching up, so the check keeps waiting rather than failing.
- Several series: the worst one is judged (the largest for `down`, the smallest for `up`).
- The "already firing" snapshot and the signal's baseline are taken just before the action runs,
  so a second symptom that began during the investigation or an approval wait is not blamed on it.
- An alert with no signal is judged on its state alone (clear, then held). Nothing then shows
  progress, so it fails at the floor, and since that is no evidence of harm it is left in place.
- Prometheus unreachable, or a check that crashes, is no verdict: left in place, escalated.

**Coverage.** A clear page is only good news if the data behind it is still there. An alert whose
scrape was dropped, or whose target went down, resolves for lack of data, which looks exactly
like a recovery; and a `sum(...)` signal that lost one of its targets looks like progress. So
"recovered" also needs:

```yaml
recovery:
  check_scrape_targets: true   # the default
  coverage:
    PodRestarting: 'count(kube_pod_info{namespace="shop"})'
    DeploymentUnavailable: 'count(kube_deployment_spec_replicas{namespace="shop"})'
```

- `check_scrape_targets`: just before the action the check counts the scrape targets up per job
  in the scope's namespaces (`count by (job) (up{namespace=~"..."} == 1)`); "recovered" needs no
  job below its count. A restart that takes its target down for a few seconds only restarts the
  hold. A target already down before the action is not required back. More targets is fine.
- `coverage`: per alert, a PromQL query that must return data, every value non-zero. Use it for
  pages whose data comes from outside the scope's namespaces: kube-state-metrics runs in the
  monitoring namespace, so `up` in `shop` does not see its scrape go.
- Missing coverage is treated like an unreadable Prometheus: no "recovered", and the signal
  moving does not count as progress; nothing is undone; at the floor the action is left in place
  and the reason names what is missing.
- The check cannot tell a deliberate scale-down of a scraped workload from lost scrapes: after
  one it gives no "recovered", the action stays in place and a person confirms. If that is common
  in your scope, set `check_scrape_targets: false` and rely on `coverage` queries.

`watchstander config check` prints the window, which alerts have signals and which have
coverage queries. The shop example
(`examples/scope/shop.yaml`) and the Helm chart configure signals for every settlement and order
page.

## Extending the policy

### Declarative rules (no code)

Put them under `policy.rules`. All conditions that are given must match: `kinds`, `targets`,
`min_tier` (1 or 2). `then` is `needs-approval` (the default) or `deny`.

### Python rules

A rule is a function decorated with `@rule(name)`. It takes a `Request` and returns `None` (no
opinion) or `(decision, reason)` with decision `"deny"` or `"needs-approval"`:

```python
# acme/watchstander_rules.py
from watchstander.rules import Request, rule

@rule("no-restarts-during-peak")
def no_restarts_during_peak(req: Request):
    if req.kind == "rollout-restart" and 17 <= req.now.hour < 20:   # req.now is UTC
        return "needs-approval", "peak hours: a person decides"
    return None
```

A `Request` carries `kind`, `target`, `tier` (effective), `mode`, `incident`, `params` (for
example `{"replicas": 4}`), `scope`, `history` (every past action, from all incidents: incident,
kind, target, time, whether it ran), `busy` (target → the incident acting on it now) and `now`.

A plugin entry can also be a **factory** that builds rules from the scope:

```python
def factory(scope):
    protected = {t.name for t in scope.targets if t.name.endswith("-db-proxy")}

    @rule("db-proxies-need-a-person")
    def check(req):
        if req.target in protected:
            return "needs-approval", f"{req.target} fronts a database"
    return [check]
```

Load either from the scope file:

```yaml
policy:
  plugins:
    - acme.watchstander_rules:no_restarts_during_peak
    - acme.watchstander_rules:factory
```

The module must be importable by the agent (installed in its image, or on `PYTHONPATH`).
`config check` imports every plugin, so a typo fails there, not during an incident. Plugins run
inside the agent with its permissions: list only code you trust. Examples to copy are in
[`agent/watchstander/contrib/rules.py`](../agent/watchstander/contrib/rules.py).

### Building a policy in code

```python
from watchstander.rules import Policy
from watchstander.scope import load_scope

policy = (
    Policy.builder(load_scope("my-scope.yaml"))      # built-in, declarative and plugin rules
    .require_approval_when("ask-for-api", targets=("api",))
    .deny_when("no-scaling", kinds=("scale-deployment",))
    .add(no_restarts_during_peak)
    .build()
)
policy.decide("rollout-restart", "api", "auto-tier1", incident="inc-1", history=history)
```

Pass it to the `Investigator` (`policy=...`) or to `build_service`. The investigator checks that
the policy was built for the same scope it was given.

## Recipes

**Watch, do not touch, one service.** `targets: [{name: ledger-service, mode: read-only}]`. The
agent still diagnoses it and records what it would do.

**Let tier 1 run alone, except on the payment path.** Global `mode: auto-tier1`, and either
`mode: approve-all` on those targets or a declarative rule with `then: needs-approval`.

**No changes at the weekend.** A `freeze` with `days: [sat, sun]`.

**Business hours for wide actions.** The plugin
`watchstander.contrib.rules:business_hours_only_for_wide_actions`.

**Recommend only, everywhere.** `mode: read-only`. The chart then grants no write verbs at all.

## What the model sees

The scope shapes the prompt and the tools, so the model is not offered what the policy will refuse:

- the system prompt is built from `system.summary`, `system.description` and `namespace`;
- `submit_diagnosis` accepts only `system.components` (plus `none`);
- `propose_action` lists the kinds that are enabled, allowed on some target, and runnable by the
  attached executor, and names the targets. When scaling is possible it takes `replicas`;
- `k8s_get` and `k8s_describe` accept only `read.kinds`.

With the default scope and no executor (the benchmark's setup) the prompt and tools are byte for
byte what they were before scopes existed, so recorded runs replay unchanged.

## Deploying with Helm

The chart's `scope:` value *is* the scope file. It is rendered into a ConfigMap, passed with
`--config`, and the same `targets` become the RBAC Role's `resourceNames`, so the policy and the
cluster cannot disagree. In `read-only` mode the Role grants no write verbs. Changing the scope
rolls the pod (checksum annotation).

Put your scope under a top-level `scope:` key in a values file. Helm merges it over the chart's:
keys you leave out keep the chart's values (the shop demo's), and lists such as `targets` are
replaced whole. To see exactly what the agent will get, render it:
`helm template watchstander deploy/helm/watchstander -f my-values.yaml --show-only templates/scope-configmap.yaml`.
Check the file first:

```bash
uv run watchstander config check --config my-scope.yaml
# my-values.yaml:  scope: <the contents of my-scope.yaml, indented>
helm upgrade --install watchstander deploy/helm/watchstander -n watchstander -f my-values.yaml
```

Inside the image the runbooks are at `/app/runbooks`, so use that in `read.knowledge`.

Optional chart hardening values in `deploy/helm/watchstander/values.yaml`:

- `readAuth.tokenSecret`: mount `WATCHSTANDER_READ_TOKEN` for read endpoints (`/`, `/incidents`, `/approvals/{id}`).
- `admissionPolicy.enabled: true`: render a Kubernetes `ValidatingAdmissionPolicy` + binding restricting the `watchstander` ServiceAccount from modifying container images, commands, args, env, `initContainers`, `volumes`, probes, or pod security fields on Deployments/StatefulSets.
- `networkPolicy.enabled: true`: render a `NetworkPolicy` restricting ingress (deny-all by default when `allowedIngressNamespaces` is empty) and blocking egress to cloud IMDS (`169.254.169.254/32`).

## How this is tested

- `agent/tests/test_policy_mutations.py`: the core is checked exhaustively against an independent
  restatement of the rules, over the default scope and a custom one, and 19 planted one-token bugs
  (a flipped tier, a dropped scope check, a looser mode) must each fail it.
- `agent/tests/test_rules.py`: every built-in rule; the fail-closed guarantees; a property test
  that 300 random rule chains never loosen a decision; plugins; and a mutation suite for the
  engine itself.
- `agent/tests/test_scope.py`: every ceiling is refused with the setting named; the default scope
  equals the built-in behaviour; every file in `examples/scope/` loads.
- `agent/tests/test_serve.py`: the chart's `scope:` is valid and its targets are the RBAC targets.
