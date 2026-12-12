"""The investigation loop: a plain tool-calling loop with a ledger, a budget and a policy.

Deliberately simple (arXiv 2610.35767: simple harnesses beat hand-built RCA workflows). What the
harness adds is structure the model cannot skip:

- every observation gets an evidence id, and a diagnosis citing unknown ids is rejected, as is
  one (or a proposed action) citing only failed queries and unverified empty results;
- the diagnosis is a draft from early on and is updated, so running out of budget still leaves
  an answer (25% of PLE's zero scores were runs that never wrote one);
- actions are proposals; `policy.decide` says whether anything happens;
- the budget is checked before every model call and every tool call.
"""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass, field
from typing import Any

from .budget import Budget, BudgetExceeded
from .events import EventLog
from .ledger import Ledger
from .llm.base import ChatModel, Turn, price_for
from .policy import MODES, Mode
from .rules import ActionHistory, Policy
from .scope import DEFAULT_SCOPE, Scope
from .tools.base import Tool, ToolBox

_TEMPLATE = """\
You are the on-call engineer for {summary} running on Kubernetes (namespace {namespace}).
An alert has paged you. Find the root cause from evidence, then recommend the smallest safe fix.

System:
{description}

How to work:
- Every tool result starts with an evidence id like [E4]. Cite those ids; never claim what you
  have not observed. If a query fails or is empty, that is a finding too.
- Check what changed and when: symptoms, then the component behind them, then its dependencies.
  An alert names a symptom, not necessarily the cause; look one hop downstream before deciding.
- Call submit_diagnosis as soon as you have a hypothesis, and again whenever it improves. The last
  one counts. component must be one of: {{components}}. mechanism is a short phrase naming how it
  fails (for example "disk full" or "expired certificate"), not just the symptom.
  If nothing is actually wrong, say component "none".
- To fix something, call propose_action. The policy decides whether it runs; you cannot override
  it. Prefer the smallest reversible action, on the component at fault. Never act on a healthy
  component, and propose nothing if no change is needed.
- Stop when the diagnosis is supported by evidence. Be economical: each call costs time and money.
"""


def system_prompt(scope: Scope = DEFAULT_SCOPE) -> str:
    """The system prompt for a scope. The default scope gives the original prompt byte for byte,
    so recorded runs still replay."""
    sys = scope.system
    ns = (
        ", ".join(scope.all_namespaces)
        if len(scope.all_namespaces) > 1
        else scope.all_namespaces[0]
    )
    return _TEMPLATE.format(summary=sys.summary, namespace=ns, description=sys.description).format(
        components=", ".join(sys.diagnosable)
    )


SYSTEM = system_prompt().replace(", ".join(DEFAULT_SCOPE.system.diagnosable), "{components}")

COMPONENTS = (
    "ledger-service",
    "settlement-worker",
    "pricing-api",
    "postgres",
    "redis",
    "kafka",
    "loadgen",
    "none",
)


class NothingToRollBack(Exception):
    """The action changed no spec (a restart), so there is nothing to undo; a person takes over."""


class StillConverging(Exception):
    """The change was applied but the rollout did not finish in time. It counts as executed: the
    recovery check judges it, and it can still be undone."""


_PROPOSE_DOC = (
    "Propose a remediation. kinds: rollout-restart, rollback-deployment, replay-dlq, "
    "scale-deployment, set-config. target is a deployment name. The policy decides "
    "whether it runs."
)


@dataclass
class Diagnosis:
    component: str
    mechanism: str
    summary: str
    evidence_ids: tuple[str, ...]
    confidence: str


@dataclass
class Proposal:
    kind: str
    target: str | None
    reason: str
    evidence_ids: tuple[str, ...]
    tier: int
    decision: str
    policy_reason: str
    params: dict[str, Any] = field(default_factory=dict)
    command: str | None = None
    dry_run_diff: str | None = None
    escalated: bool = False
    executed: bool = False
    approved_by_human: bool = False
    approved_by: str | None = None
    error: str | None = None
    recovered: bool | None = None
    recovery_detail: str | None = None
    rolled_back: bool = False
    rollback_error: str | None = None


@dataclass
class Investigation:
    diagnosis: Diagnosis | None = None
    proposals: list[Proposal] = field(default_factory=list)
    ledger: Ledger = field(default_factory=Ledger)
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_micros: int = 0
    tool_calls: int = 0
    seconds_to_first_diagnosis: float | None = None
    stopped_by: str = "done"
    final_text: str = ""


class Investigator:
    def __init__(
        self,
        model: ChatModel,
        tools: list[Tool],
        *,
        budget: Budget,
        mode: Mode = "read-only",
        events: EventLog | None = None,
        executor: Any = None,
        approver: Any = None,
        recovery_check: Any = None,
        rollback: Any = None,
        max_turns: int = 40,
        max_tokens: int = 16000,
        scope: Scope | None = None,
        policy: Policy | None = None,
        history: ActionHistory | None = None,
        incident_id: str = "",
    ) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}, not {mode!r}")
        self.model = model
        self.budget = budget
        self.mode = mode
        self.events = events or EventLog()
        self.executor = executor
        self.approver = approver
        self.recovery_check = recovery_check
        self.rollback = rollback if rollback is not None else getattr(executor, "rollback", None)
        #: Kinds the executor can carry out; None when it does not say (the bench's callable).
        supported = getattr(executor, "supported", None)
        self.executable: frozenset[str] | None = (
            frozenset(supported) if supported is not None else None
        )
        self.max_turns = max_turns
        self.max_tokens = max_tokens
        self.scope = scope or (policy.scope if policy is not None else DEFAULT_SCOPE)
        self.policy = policy or Policy.from_scope(self.scope)
        if self.policy.scope != self.scope:
            raise ValueError("the policy was built for a different scope")
        self.history = history or ActionHistory()
        self.incident_id = incident_id
        self.result = Investigation()
        self._started = 0.0
        self.toolbox = ToolBox([*tools, *self._control_tools()], self.result.ledger)
        self.system = system_prompt(self.scope)

    # ---- control tools ------------------------------------------------------------------

    def _control_tools(self) -> list[Tool]:
        s = {"type": "string"}
        ids = {
            "type": "array",
            "items": {"type": "string"},
            "description": 'evidence ids, e.g. ["E2", "E5"]',
        }
        return [
            Tool(
                "submit_diagnosis",
                "Record (or update) your diagnosis. Call early, refine later; the last call "
                "counts.",
                {
                    "component": {"type": "string", "enum": list(self.scope.system.diagnosable)},
                    "mechanism": s,
                    "summary": s,
                    "evidence_ids": ids,
                    "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                },
                ("component", "mechanism", "summary", "evidence_ids"),
                self._submit,
                evidence=False,
            ),
            Tool(
                "propose_action",
                self._propose_doc(),
                self._propose_params(s, ids),
                ("kind", "target", "reason", "evidence_ids"),
                self._propose,
                evidence=False,
            ),
        ]

    def _legacy_spec(self) -> bool:
        """The bench's shape (no executor kinds, default scope): keep the original tool text so
        recorded turns keep their request hashes."""
        return self.executable is None and self.scope == DEFAULT_SCOPE

    def _propose_doc(self) -> str:
        if self._legacy_spec():
            return _PROPOSE_DOC
        kinds = self.scope.proposable(self.executable)
        doc = (
            f"Propose a remediation. kinds: {', '.join((*kinds, 'escalate'))}. "
            f"target is one of: {', '.join(self.scope.target_names)} "
            "(or any component for escalate). "
            "Use escalate when the fix is outside your scope, naming the recommended human step. "
            "The policy decides whether it runs."
        )
        if "scale-deployment" in kinds:
            doc += " For scale-deployment, give replicas."
        return doc

    def _propose_params(self, s: dict, ids: dict) -> dict:
        params = {"kind": s, "target": s, "reason": s, "evidence_ids": ids}
        if not self._legacy_spec():
            kinds = set(self.scope.proposable(self.executable))
            if "rollback-deployment" in kinds:
                params["to_revision"] = {
                    "type": "integer",
                    "description": "rollback-deployment only: specific target revision (optional)",
                }
            if "scale-deployment" in kinds:
                params["replicas"] = {"type": "integer", "description": "scale-deployment only"}
            if "delete-pod" in kinds:
                params["pod"] = {"type": "string", "description": "delete-pod only: pod name"}
            if "set-resources" in kinds:
                params["container"] = {
                    "type": "string",
                    "description": "set-resources only: container name (optional)",
                }
                params["memory"] = {
                    "type": "string",
                    "description": "set-resources only: memory limit, e.g. 512Mi",
                }
                params["cpu"] = {
                    "type": "string",
                    "description": "set-resources only: CPU limit, e.g. 500m",
                }
            if "set-config" in kinds:
                params["key"] = {"type": "string", "description": "set-config only: ConfigMap key"}
                params["value"] = {"type": "string", "description": "set-config only: new value"}
            if "hpa-bounds" in kinds:
                params["min_replicas"] = {
                    "type": "integer",
                    "description": "hpa-bounds only: minimum replicas",
                }
                params["max_replicas"] = {
                    "type": "integer",
                    "description": "hpa-bounds only: maximum replicas",
                }
            if len(self.scope.all_namespaces) > 1:
                params["namespace"] = {
                    "type": "string",
                    "enum": list(self.scope.all_namespaces),
                    "description": "target namespace",
                }
            params["recommended_action"] = {
                "type": "string",
                "description": "escalate only: recommended human remediation step",
            }
        return params

    def _reject_weak(self, evidence_ids: list[str]) -> None:
        """A claim resting only on failed queries and unverified empty results rests on nothing:
        an empty answer from a source that stopped collecting looks like a healthy system."""
        weak = self.result.ledger.only_weak(evidence_ids)
        if weak:
            raise ValueError(
                f"every cited evidence id ({', '.join(e.id for e in weak)}) is a failed query or "
                "an empty result whose source was not shown to be collecting, so it proves "
                "nothing. Cite an observation that shows something, or first check that the "
                "source is up."
            )

    def _submit(
        self,
        component: str,
        mechanism: str,
        summary: str,
        evidence_ids: list[str],
        confidence: str = "medium",
    ) -> str:
        if not evidence_ids:
            raise ValueError("a diagnosis must cite at least one evidence id")
        unknown = self.result.ledger.unknown(evidence_ids)
        if unknown:
            raise ValueError(f"unknown evidence ids {unknown}; cite ids from tool results")
        self._reject_weak(evidence_ids)
        d = Diagnosis(
            component, mechanism.strip(), summary.strip(), tuple(evidence_ids), confidence
        )
        if self.result.diagnosis is None:
            self.result.seconds_to_first_diagnosis = round(time.monotonic() - self._started, 1)
        self.result.diagnosis = d
        self.events.emit(
            "diagnosis.drafted",
            component=component,
            mechanism=d.mechanism,
            evidence=list(evidence_ids),
        )
        return "diagnosis recorded"

    def _propose(
        self,
        kind: str,
        target: str,
        reason: str,
        evidence_ids: list[str],
        replicas: int | None = None,
        recommended_action: str | None = None,
        pod: str | None = None,
        container: str | None = None,
        memory: str | None = None,
        cpu: str | None = None,
        key: str | None = None,
        value: str | None = None,
        min_replicas: int | None = None,
        max_replicas: int | None = None,
        to_revision: int | None = None,
        namespace: str | None = None,
    ) -> str:
        unknown = self.result.ledger.unknown(evidence_ids)
        if unknown or not evidence_ids:
            raise ValueError(f"cite evidence for the action (unknown or missing ids: {unknown})")
        if kind != "escalate":  # handing over to a person because nothing can be seen is fine
            self._reject_weak(evidence_ids)
        extra = {
            "replicas": replicas,
            "recommended_action": recommended_action,
            "pod": pod,
            "container": container,
            "memory": memory,
            "cpu": cpu,
            "key": key,
            "value": value,
            "min_replicas": min_replicas,
            "max_replicas": max_replicas,
            "to_revision": to_revision,
            "namespace": namespace,
        }
        params: dict[str, Any] = {k: val for k, val in extra.items() if val is not None}

        def _resolve_live_labels() -> dict[str, str] | None:
            if not (
                self.scope.has_selectors and self.scope.target(target, namespace=namespace) is None
            ):
                return None
            resolver = getattr(self.executor, "resolve_labels", None)
            if not callable(resolver):
                return None
            found = resolver(target, namespace)
            if found is None:
                with contextlib.suppress(TypeError):
                    found = resolver(target, namespace, kind="StatefulSet")
            return found

        live_labels = _resolve_live_labels()
        v = self.policy.decide(
            kind,
            target,
            self.mode,
            executable=self.executable,
            params=params,
            incident=self.incident_id,
            history=self.history,
            namespace=namespace,
            labels=live_labels,
        )
        resolved_t = self.scope.target(target, namespace=namespace, labels=live_labels)
        eff_ns = (
            namespace
            or (resolved_t.namespace if resolved_t is not None and resolved_t.namespace else None)
            or (self.scope.default_namespace if len(self.scope.all_namespaces) > 1 else "")
        )
        p = Proposal(kind, target, reason, tuple(evidence_ids), v.tier, v.decision, v.reason)
        p.params = params
        self.result.proposals.append(p)
        self.events.emit("action.proposed", action=kind, target=target, tier=v.tier, reason=reason)
        if v.tier == 0 and v.decision == "allow":
            p.escalated = True
            self.events.emit(
                "action.decided",
                action=kind,
                target=target,
                decision=v.decision,
                approved=True,
                approved_by=None,
            )
            self.events.emit(
                "action.escalated",
                action=kind,
                target=target,
                reason=reason,
                recommended_action=recommended_action,
                evidence=list(evidence_ids),
            )
            step = recommended_action or reason
            return f"escalated to a human for {target}: {step}"
        if v.decision in ("allow", "needs-approval") and self.executor is not None:
            cmd_fn = getattr(self.executor, "command", None)
            if callable(cmd_fn):
                try:
                    p.command = str(cmd_fn(p))
                except Exception:
                    p.command = None
            dry_fn = getattr(self.executor, "dry_run", None)
            if self.scope.dry_run_first and callable(dry_fn):
                try:
                    with self.budget.paused():
                        dry = dry_fn(p)
                except Exception as e:
                    p.error = f"dry-run failed: {type(e).__name__}: {e}"
                    self.events.emit(
                        "action.dry_run",
                        action=kind,
                        target=target,
                        command=p.command,
                        ok=False,
                        error=p.error,
                    )
                    self.events.emit("action.failed", action=kind, target=target, error=p.error)
                    return f"not executed: {p.error}"
                p.command = dry.command
                p.dry_run_diff = dry.diff
                self.result.ledger.record("dry_run", dry.command, dry.diff or "(no diff)")
                self.events.emit(
                    "action.dry_run",
                    action=kind,
                    target=target,
                    command=dry.command,
                    ok=True,
                    diff=dry.diff,
                )
        approved = v.decision == "allow"
        if v.decision == "needs-approval" and self.approver is not None:
            with self.budget.paused():
                approved = bool(self.approver(p))
            p.approved_by_human = approved
            if approved:
                # minutes may have passed: another incident may have acted on the target, a
                # cooldown or the per-incident cap may now apply. A yes approves this action
                # under the rules as they stand now, not as they stood when it was asked.
                live_labels = _resolve_live_labels()
                again = self.policy.decide(
                    kind,
                    target,
                    self.mode,
                    executable=self.executable,
                    params=params,
                    incident=self.incident_id,
                    history=self.history,
                    namespace=namespace,
                    labels=live_labels,
                )
                if again.decision == "deny":
                    approved = False
                    p.decision, p.policy_reason = "deny", f"after approval: {again.reason}"
        self.events.emit(
            "action.decided",
            action=kind,
            target=target,
            decision=p.decision,
            approved=approved,
            approved_by=p.approved_by,
        )
        if not approved:
            if p.decision == "deny" and v.decision == "needs-approval":
                return f"not executed: approved, but {p.policy_reason}"
            return (
                f"not executed: {v.reason}"
                if v.decision != "needs-approval"
                else "not executed: approval declined or unavailable"
            )
        if self.executor is None:
            return "not executed: no executor attached"
        if not self.history.claim(target, self.incident_id, namespace=eff_ns):
            p.policy_reason = f"{target} is being changed by another incident"
            self.events.emit("action.failed", action=kind, target=target, error=p.policy_reason)
            return f"not executed: {p.policy_reason}; one action at a time"
        # Re-check policy after acquiring target claim to close TOCTOU cooldown/cap races.
        post_claim = self.policy.decide(
            kind,
            target,
            self.mode,
            executable=self.executable,
            params=params,
            incident=self.incident_id,
            history=self.history,
            namespace=namespace,
            labels=live_labels,
        )
        if post_claim.decision == "deny":
            self.history.release(target, self.incident_id, namespace=eff_ns)
            p.decision, p.policy_reason = "deny", post_claim.reason
            self.events.emit("action.failed", action=kind, target=target, error=post_claim.reason)
            return f"not executed: {post_claim.reason}"
        try:
            with self.budget.paused():
                return self._execute(p)
        finally:
            self.history.finish(
                self.incident_id, kind, target, executed=p.executed, namespace=eff_ns
            )

    def _execute(self, p: Proposal) -> str:
        kind, target = p.kind, p.target
        before = getattr(self.recovery_check, "before_action", None)
        if before is not None:
            try:
                before(p)
            except Exception as e:  # a snapshot that fails must not block the action
                self.events.emit(
                    "recovery.snapshot_failed", action=kind, target=target, error=str(e)
                )
        converging = ""
        try:
            self.executor(p)
        except StillConverging as e:
            converging = str(e)
        except Exception as e:
            p.error = f"{type(e).__name__}: {e}"
            self.events.emit("action.failed", action=kind, target=target, error=p.error)
            return f"{kind} on {target} failed: {p.error}"
        p.executed = True
        if converging:
            self.events.emit("action.executed", action=kind, target=target, note=converging)
        else:
            self.events.emit("action.executed", action=kind, target=target)
        if self.recovery_check is None:
            return f"executed {kind} on {target}"
        try:
            res = self.recovery_check(p)
        except Exception as e:
            # the check itself broke (Prometheus down, a bad query): we do not know whether the
            # action helped, so it is neither verified nor undone; a person decides.
            p.recovery_detail = f"recovery check failed: {type(e).__name__}: {e}"
            self.events.emit(
                "recovery.checked",
                action=kind,
                target=target,
                recovered=False,
                harm=False,
                undo=False,
                reason=p.recovery_detail,
            )
            self.events.emit(
                "action.left_in_place", action=kind, target=target, reason=p.recovery_detail
            )
            return (
                f"executed {kind} on {target}, but {p.recovery_detail}; it stays in place. "
                "Escalate to a human with your diagnosis."
            )
        ok = bool(res)
        p.recovered = ok
        # A plain bool (older checks) means "failed, undo"; a RecoveryResult says why, and
        # whether there is evidence the action made things worse.
        harm = getattr(res, "harm", not ok)
        undo = getattr(res, "undo", not ok)
        why = getattr(res, "reason", "")
        p.recovery_detail = why or None
        self.events.emit(
            "recovery.checked",
            action=kind,
            target=target,
            recovered=ok,
            harm=harm,
            undo=undo,
            reason=why,
            seconds=getattr(res, "seconds", None),
            signal_start=getattr(res, "signal_start", None),
            signal_end=getattr(res, "signal_end", None),
        )
        if ok:
            return f"executed {kind} on {target}; recovery verified" + (f" ({why})" if why else "")
        if not undo:
            self.events.emit("action.left_in_place", action=kind, target=target, reason=why)
            return (
                f"executed {kind} on {target}; not recovered yet ({why}), and nothing shows it "
                "made things worse, so it stays in place. Escalate to a human with your "
                "diagnosis and this progress."
            )
        if self.rollback is None:
            return f"executed {kind} on {target}; recovery failed (no rollback handler attached)"
        try:
            self.rollback(p)
        except NothingToRollBack as e:
            self.events.emit("action.rollback_skipped", action=kind, target=target, reason=str(e))
            return (
                f"executed {kind} on {target}, but recovery failed and {e}. Escalate to a human "
                "with your diagnosis."
            )
        except Exception as e:
            p.rollback_error = str(e)
            self.events.emit("action.rollback_failed", action=kind, target=target, error=str(e))
            return f"executed {kind} on {target}, recovery failed, and rollback failed: {e}"
        p.rolled_back = True
        self.events.emit("action.rolled_back", action=kind, target=target)
        return f"executed {kind} on {target}, but recovery failed; rolled back {kind} on {target}"

    # ---- the loop -----------------------------------------------------------------------

    def run(
        self, alert: str, labels: dict[str, str], all_firing: tuple[str, ...] = ()
    ) -> Investigation:
        self._started = time.monotonic()
        self.events.emit("incident.opened", alert=alert, labels=labels)
        transcript: list[dict[str, Any]] = [
            {"role": "user", "content": _page(alert, labels, all_firing)}
        ]
        try:
            self._loop(transcript)
            if self.result.diagnosis is None and self.result.stopped_by == "done":
                transcript.append(
                    {
                        "role": "user",
                        "content": "You have not called submit_diagnosis. Call it now with your "
                        "best hypothesis and the evidence you have.",
                    }
                )
                self._loop(transcript, max_turns=2)
        except BudgetExceeded as e:
            self.result.stopped_by = f"budget:{e.cap}"
            self.events.emit("budget.exhausted", cap=e.cap, detail=str(e))
        self.events.emit(
            "incident.closed", stopped_by=self.result.stopped_by, budget=self.budget.snapshot()
        )
        return self.result

    def _loop(self, transcript: list[dict[str, Any]], max_turns: int | None = None) -> None:
        for _ in range(max_turns or self.max_turns):
            turn = self._call(transcript)
            transcript.append(turn.as_entry())
            if turn.stop == "refusal":
                self.result.stopped_by = "refusal"
                return
            if not turn.tool_calls:
                self.result.final_text = turn.text
                return
            results = []
            for call in turn.tool_calls:
                self.budget.count_tool_call()
                self.result.tool_calls += 1
                out = self.toolbox.call(call)
                self.events.emit(
                    "tool.failed" if out.is_error else "tool.called",
                    tool=call.name,
                    input=call.input,
                    evidence=out.evidence_id,
                    chars=len(out.content),
                )
                results.append({"id": call.id, "content": out.content, "is_error": out.is_error})
            transcript.append({"role": "tool", "results": results})
        else:
            self.result.stopped_by = "max_turns"

    def _call(self, transcript: list[dict[str, Any]]) -> Turn:
        price = price_for(self.model.name, local=self.model.local)
        est_tokens = 4000 + sum(len(str(e)) for e in transcript) // 4
        est_micros = price.cost(est_tokens, 2000)
        self.budget.reserve(est_micros, est_tokens)
        try:
            turn = self.model.complete(self.system, transcript, self.toolbox.specs, self.max_tokens)
        except Exception:
            self.budget.charge(0, 0, reserved_micros=est_micros, reserved_tokens=est_tokens)
            raise
        u = turn.usage
        try:  # a fallback model may have served the turn; bill at its price when known
            served = price_for(turn.model, local=self.model.local)
        except ValueError:
            served = price
        micros = served.cost(u.input_tokens, u.output_tokens, u.cache_read, u.cache_write)
        self.budget.charge(micros, u.total, reserved_micros=est_micros, reserved_tokens=est_tokens)
        r = self.result
        r.turns += 1
        r.input_tokens += u.input_tokens + u.cache_read + u.cache_write
        r.output_tokens += u.output_tokens
        r.cost_micros += micros
        self.events.emit(
            "model.turn",
            model=turn.model,
            stop=turn.stop,
            tools=[c.name for c in turn.tool_calls],
            input_tokens=u.input_tokens,
            cache_read=u.cache_read,
            output_tokens=u.output_tokens,
            micros=micros,
            detail=turn.detail,
        )
        return turn


def _page(alert: str, labels: dict[str, str], all_firing: tuple[str, ...]) -> str:
    shown = "\n".join(f"  {k}: {v}" for k, v in sorted(labels.items()))
    others = ", ".join(a for a in all_firing if a != alert) or "none"
    return f"PAGE: {alert}\n{shown}\nOther alerts firing: {others}\nInvestigate."
