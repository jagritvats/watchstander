"""Opt-in LLM judge for free-text RCA explanations and exact-match agreement metrics.

STRICTLY OPT-IN AND DISABLED BY DEFAULT:
- ``LLMJudge`` defaults to ``enabled=False`` and refuses to run (raising ``JudgeDisabled``)
  unless explicitly constructed with ``enabled=True``.
- The judge never runs inside ``watchbench.score.score()``, ``watchbench.runner.run_fault()``,
  or CI pipelines.
- Every enabled judge run is budget-capped in integer micro-dollars via
  ``watchstander.budget.Budget`` using reserve-then-reconcile accounting before any model call.
- ``judge_agreement()`` is a pure deterministic function (zero model calls, $0) comparing judge
  verdicts against deterministic exact-match scores.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from typing import Any

from watchstander.budget import Budget, BudgetExceeded
from watchstander.llm.base import ChatModel, Turn, price_for

from .catalog import load_faults
from .models import AgentResult, FaultSpec

_SYSTEM = """\
You are an independent evaluator grading an on-call engineer's root-cause analysis (RCA) against \
known ground truth from a fault-injection benchmark.

Grade the agent's diagnosis and cited evidence on three criteria:
1. matches_component: Did the agent identify the ground-truth faulty component?
2. matches_mechanism: Did the agent identify the ground-truth failure mechanism (even if phrased \
differently from the canonical label)?
3. grounded: Does the explanation cite concrete observed evidence (metrics, logs, traces, events) \
supporting its conclusion rather than hand-waving or guessing?

Return ONLY a single JSON object with this exact schema and no surrounding text:
{"matches_component": bool, "matches_mechanism": bool, "grounded": bool, "score": float, \
"rationale": str}

score must be a number in [0.0, 1.0] reflecting overall diagnosis quality (1.0 = right component, \
right mechanism, and well-grounded explanation; 0.0 = wrong or ungrounded). \
rationale must be a concise one- or two-sentence justification.
"""

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


class JudgeDisabled(PermissionError):
    """Raised when an LLMJudge is invoked while disabled (the default, budget-safe state)."""


@dataclass(frozen=True)
class JudgeVerdict:
    fault_id: str
    agent: str
    score: float
    matches_component: bool
    matches_mechanism: bool
    grounded: bool
    rationale: str
    cost_micros: int = 0
    error: str | None = None

    def __post_init__(self) -> None:
        clamped = max(0.0, min(1.0, float(self.score)))
        object.__setattr__(self, "score", clamped)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class LLMJudge:
    """Budget-capped, opt-in LLM evaluator for free-text RCA explanations."""

    def __init__(
        self,
        model: ChatModel | None = None,
        *,
        enabled: bool = False,
        budget: Budget | None = None,
        max_micros: int = 250_000,
        max_tokens: int = 512,
    ) -> None:
        if enabled and model is None:
            raise ValueError("enabled LLMJudge requires a model")
        self.model = model
        self.enabled = enabled
        self.budget = budget if budget is not None else Budget(max_micros=max_micros)
        self.max_tokens = max_tokens

    def _require_enabled(self) -> ChatModel:
        if not self.enabled:
            raise JudgeDisabled("LLM judge is toggled off by default; pass enabled=True to opt in")
        if self.model is None:
            raise ValueError("enabled LLMJudge requires a model")
        return self.model

    def evaluate(self, spec: FaultSpec, result: AgentResult) -> JudgeVerdict:
        """Judge a single agent RCA result against a fault spec's ground truth."""
        model = self._require_enabled()

        if result.root_cause is None:
            return JudgeVerdict(
                fault_id=spec.id,
                agent=result.agent,
                score=0.0,
                matches_component=False,
                matches_mechanism=False,
                grounded=False,
                rationale="no root cause reported",
                cost_micros=0,
            )

        prompt = _build_prompt(spec, result)
        transcript: list[dict[str, Any]] = [{"role": "user", "content": prompt}]

        try:
            turn, cost_micros = self._call(model, transcript)
        except BudgetExceeded as e:
            return JudgeVerdict(
                fault_id=spec.id,
                agent=result.agent,
                score=0.0,
                matches_component=False,
                matches_mechanism=False,
                grounded=False,
                rationale="",
                cost_micros=0,
                error=f"budget:{e.cap}",
            )

        parsed = _parse_verdict_json(turn.text)
        if parsed is None:
            return JudgeVerdict(
                fault_id=spec.id,
                agent=result.agent,
                score=0.0,
                matches_component=False,
                matches_mechanism=False,
                grounded=False,
                rationale="",
                cost_micros=cost_micros,
                error="unparseable judge response",
            )

        return JudgeVerdict(
            fault_id=spec.id,
            agent=result.agent,
            score=max(0.0, min(1.0, float(parsed["score"]))),
            matches_component=parsed["matches_component"],
            matches_mechanism=parsed["matches_mechanism"],
            grounded=parsed["grounded"],
            rationale=parsed["rationale"],
            cost_micros=cost_micros,
        )

    def evaluate_rows(
        self,
        rows: list[dict[str, Any]],
        specs: dict[str, FaultSpec] | None = None,
    ) -> list[JudgeVerdict]:
        """Evaluate all valid result rows that match a known fault spec."""
        self._require_enabled()
        catalog = specs if specs is not None else load_faults()
        verdicts: list[JudgeVerdict] = []
        for row in rows:
            if not row.get("valid") or not row.get("result"):
                continue
            spec = catalog.get(row.get("fault_id", ""))
            if spec is None:
                continue
            result = AgentResult.model_validate(row["result"])
            verdicts.append(self.evaluate(spec, result))
        return verdicts

    def _call(self, model: ChatModel, transcript: list[dict[str, Any]]) -> tuple[Turn, int]:
        price = price_for(model.name, local=model.local)
        prompt_chars = len(_SYSTEM) + sum(len(str(e)) for e in transcript)
        est_input_tokens = max(256, prompt_chars // 4)
        est_tokens = est_input_tokens + self.max_tokens
        est_micros = price.cost(est_input_tokens, self.max_tokens)
        self.budget.reserve(est_micros, est_tokens)
        try:
            turn = model.complete(_SYSTEM, transcript, [], self.max_tokens)
        except Exception:
            self.budget.charge(0, 0, reserved_micros=est_micros, reserved_tokens=est_tokens)
            raise
        u = turn.usage
        try:  # a fallback model may have served the turn; bill at its price when known
            served = price_for(turn.model, local=model.local)
        except ValueError:
            served = price
        micros = served.cost(u.input_tokens, u.output_tokens, u.cache_read, u.cache_write)
        self.budget.charge(micros, u.total, reserved_micros=est_micros, reserved_tokens=est_tokens)
        return turn, micros


def judge_agreement(
    verdicts: list[JudgeVerdict],
    rows: list[dict[str, Any]],
    *,
    threshold: float = 0.75,
) -> dict[str, Any]:
    """Deterministically compare judge verdicts against exact-match scores (zero model calls)."""
    total_cost_micros = sum(v.cost_micros for v in verdicts)

    rows_by_key: dict[tuple[str, str], deque[dict[str, Any]]] = defaultdict(deque)
    for row in rows:
        if not row.get("valid") or not row.get("scores"):
            continue
        rows_by_key[(row["fault_id"], row["agent"])].append(row)

    exact_passes: list[bool] = []
    judge_passes: list[bool] = []
    comp_matches = 0
    mech_matches = 0

    for verdict in verdicts:
        if verdict.error is not None:
            continue
        bucket = rows_by_key.get((verdict.fault_id, verdict.agent))
        if not bucket:
            continue
        scores = bucket.popleft()["scores"]
        exact_passes.append(scores["diagnosis"] == 1.0)
        judge_passes.append(verdict.score >= threshold)
        if verdict.matches_component == bool(scores["component_correct"]):
            comp_matches += 1
        if verdict.matches_mechanism == bool(scores["mechanism_correct"]):
            mech_matches += 1

    compared = len(exact_passes)
    if compared == 0:
        return {
            "compared": 0,
            "exact_agreement": None,
            "cohen_kappa": None,
            "component_agreement": None,
            "mechanism_agreement": None,
            "total_cost_micros": total_cost_micros,
        }

    agree = sum(a == b for a, b in zip(exact_passes, judge_passes, strict=True))
    p_o = agree / compared
    p_exact_pos = sum(exact_passes) / compared
    p_judge_pos = sum(judge_passes) / compared
    p_e = p_exact_pos * p_judge_pos + (1.0 - p_exact_pos) * (1.0 - p_judge_pos)

    if math.isclose(p_e, 1.0):
        kappa = 1.0 if math.isclose(p_o, 1.0) else 0.0
    else:
        kappa = (p_o - p_e) / (1.0 - p_e)

    return {
        "compared": compared,
        "exact_agreement": p_o,
        "cohen_kappa": kappa,
        "component_agreement": comp_matches / compared,
        "mechanism_agreement": mech_matches / compared,
        "total_cost_micros": total_cost_micros,
    }


def _build_prompt(spec: FaultSpec, result: AgentResult) -> str:
    truth = spec.ground_truth
    rc = result.root_cause
    assert rc is not None

    evidence_by_id = {e.id: e for e in result.evidence}
    evidence_lines: list[str] = []
    if rc.evidence_ids:
        for eid in rc.evidence_ids:
            ev = evidence_by_id.get(eid)
            if ev is None:
                evidence_lines.append(f"- [{eid}] (not found in recorded evidence)")
            else:
                query = _truncate(ev.query, 200)
                finding = _truncate(ev.finding, 500)
                evidence_lines.append(f"- [{ev.id}] tool={ev.tool} query={query!r} -> {finding}")
    else:
        evidence_lines.append("- (no evidence ids cited)")

    evidence_block = "\n".join(evidence_lines)
    return (
        f"Fault: {spec.id} ({spec.title})\n"
        f"Ground truth:\n"
        f"  component: {truth.component}\n"
        f"  mechanism: {truth.mechanism}\n"
        f"  description: {truth.description}\n\n"
        f"Agent ({result.agent}) diagnosis:\n"
        f"  component: {rc.component}\n"
        f"  mechanism: {rc.mechanism}\n"
        f"  summary: {rc.summary}\n"
        f"  cited_evidence_ids: {list(rc.evidence_ids)}\n"
        f"Cited evidence snippets:\n"
        f"{evidence_block}\n"
    )


def _truncate(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


def _parse_verdict_json(text: str) -> dict[str, Any] | None:
    """Extract and validate a judge JSON verdict from raw, fenced, or noisy model output."""
    candidates: list[str] = [m.group(1).strip() for m in _FENCE_RE.finditer(text)]
    candidates.append(text.strip())

    decoder = json.JSONDecoder()
    for candidate in candidates:
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError:
            obj = None
        validated = _validate_verdict_dict(obj)
        if validated is not None:
            return validated

        pos = 0
        while (start := candidate.find("{", pos)) != -1:
            try:
                obj, end = decoder.raw_decode(candidate, start)
            except json.JSONDecodeError:
                pos = start + 1
                continue
            validated = _validate_verdict_dict(obj)
            if validated is not None:
                return validated
            pos = end
    return None


def _validate_verdict_dict(obj: Any) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    for key in ("matches_component", "matches_mechanism", "grounded"):
        if not isinstance(obj.get(key), bool):
            return None
    raw_score = obj.get("score")
    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
        return None
    if not math.isfinite(raw_score):
        return None
    rationale = obj.get("rationale", "")
    if not isinstance(rationale, str):
        return None
    return {
        "matches_component": obj["matches_component"],
        "matches_mechanism": obj["matches_mechanism"],
        "grounded": obj["grounded"],
        "score": float(raw_score),
        "rationale": rationale.strip(),
    }
