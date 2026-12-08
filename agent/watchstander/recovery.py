"""Did the action work? Progress-aware recovery verification.

A fixed wait judges every fault by the fastest one. Consumer lag after a correct rollback drains
at (consume rate - produce rate); the page can keep firing for minutes while the backlog falls
steadily, and a check that gives up at 120 s declares the fix failed. Undoing a rollback then
redeploys the known-bad revision. The opposite mistake is as real: an alert that clears for one
poll and comes back is not a recovery.

So the verdict has more than two outcomes, and only evidence of harm undoes an action:

- **recovered**: the page is clear, and the alert's recovery signal (when one is configured) has
  reached its target, and both have stayed that way for `hold_seconds`;
- **harm**: a new page fired that was not firing or pending just before the action ran, or the
  signal is clearly worse than it was then and has stopped recovering (a rollout's own churn in
  the first `settle_seconds` does not count). The action is undone (or, for a restart,
  escalated);
- **not recovered, no harm**: the floor deadline passed with no progress for `stall_seconds`, or
  the hard cap `max_seconds` passed while still improving. The action is left in place and a
  person takes over, told how far it got. Set `undo_on_timeout: true` for the old behaviour.

While the signal keeps moving toward its target the check keeps waiting, past the floor
(`recovery_timeout_seconds`) up to `max_seconds`, and it says how long the rest should take.

Signals are configured per alert in the scope:

    recovery:
      signals:
        SettlementLagGrowing:
          promql: 'sum(kafka_consumergroup_lag{topic="orders.placed"})'
          direction: down        # down: smaller is better; up: larger is better
          target: 200            # recovered once at or past this

An alert without a signal is judged on its state alone (clear, and held), and since nothing then
shows progress, it fails at the floor deadline, without undoing anything.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .scope import RecoverySettings, SignalSpec
from .tools.signals import Signals


@dataclass(frozen=True)
class RecoveryResult:
    recovered: bool
    #: Evidence that the action made things worse: a new page, or the signal clearly worse.
    harm: bool
    #: Whether the action should be undone. Harm always; a plain timeout only if configured.
    undo: bool
    reason: str
    seconds: float = 0.0
    signal_start: float | None = None
    signal_end: float | None = None

    def __bool__(self) -> bool:
        return self.recovered


@dataclass
class ProgressRecoveryChecker:
    signals: Signals
    alert: str
    settings: RecoverySettings
    #: Seconds before giving up when nothing shows progress (the scope's recovery_timeout_seconds).
    floor_seconds: float = 120.0
    #: Pages firing or pending when the incident opened (before_action adds those that started
    #: since): the same incident, not new harm.
    initial_firing: frozenset[str] = frozenset()
    poll_seconds: float = 5.0
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    #: (time, value) samples of the signal, for the timeline and for tests.
    samples: list[tuple[float, float]] = field(default_factory=list, repr=False)
    #: The signal just before the action ran (set by before_action), the fairest baseline.
    pre_action_value: float | None = None

    @property
    def spec(self) -> SignalSpec | None:
        return self.settings.signals.get(self.alert)

    def before_action(self, p: Any = None) -> None:
        """Called just before the action runs. Pages that started during the investigation or
        the approval wait belong to the incident, not to the action; and the signal's value now
        is the baseline the action is judged against."""
        del p
        self.pre_action_value = None
        alerts = self._read_alerts()
        if alerts is not None:
            self.initial_firing = self.initial_firing | alerts[2]
        self.pre_action_value = self._signal(self.spec)

    def __call__(self, p: Any = None) -> RecoveryResult:
        del p
        self.samples.clear()
        s = self.settings
        spec = self.spec
        start = self.clock()
        known = self.initial_firing | {self.alert}
        baseline = self.pre_action_value
        if baseline is None:
            baseline = self._signal(spec)
        best = baseline
        last_progress = start
        #: Once settled, the best value since then, and when it last improved. A rollout's own
        #: churn can push the signal up first; harm means worse than before AND not recovering.
        settled_best: float | None = None
        settled_progress = start
        clear_since: float | None = None
        value = baseline
        unreadable = 0

        def result(recovered: bool, harm: bool, reason: str) -> RecoveryResult:
            undo = harm or (not recovered and s.undo_on_timeout)
            return RecoveryResult(
                recovered, harm, undo, reason, round(self.clock() - start, 1), baseline, value
            )

        while True:
            now = self.clock()
            alerts = self._read_alerts()
            if alerts is None:  # Prometheus unreachable: no verdict from this poll
                unreadable += 1
                firing, firing_pages = {self.alert}, set()
            else:
                firing, firing_pages, _ = alerts
            new = sorted(n for n in firing_pages if n and n not in known)
            if new:
                return result(False, True, f"a new page fired after the action: {', '.join(new)}")

            value = self._signal(spec)
            if spec is not None and value is not None:
                self.samples.append((round(now - start, 1), value))
                if baseline is None:
                    baseline = best = value
                if best is not None and spec.better(value, best, s.min_progress):
                    best, last_progress = value, now
                settled = now - start >= s.settle_seconds  # a rollout's own churn is not harm
                if settled:
                    if settled_best is None:
                        settled_best, settled_progress = value, now
                    elif spec.better(value, settled_best, s.min_progress):
                        settled_best, settled_progress = value, now
                        last_progress = now  # recovering from the churn is progress too
                if (
                    settled
                    and baseline is not None
                    and spec.worse_by(value, baseline, s.worsen_margin)
                    and now - settled_progress >= s.settle_seconds
                ):
                    return result(
                        False,
                        True,
                        f"the recovery signal got worse after the action: {_n(baseline)} -> "
                        f"{_n(value)} ({spec.direction} is better)",
                    )

            alert_clear = self.alert not in firing
            signal_ok = spec is None or (value is not None and spec.reached(value))
            if alert_clear and signal_ok:
                clear_since = clear_since if clear_since is not None else now
                if now - clear_since >= s.hold_seconds:
                    detail = f"; signal {_n(value)}" if spec is not None else ""
                    return result(
                        True, False, f"{self.alert} clear for {s.hold_seconds:.0f}s{detail}"
                    )
            else:
                clear_since = None  # a flap starts the hold again

            elapsed = now - start
            holding = clear_since is not None
            # the signal at target while the alert's own windows catch up counts as progress
            improving = spec is not None and (
                now - last_progress < s.stall_seconds or (value is not None and spec.reached(value))
            )
            if elapsed >= s.max_seconds:
                eta = self._eta(spec, value)
                return result(
                    False,
                    False,
                    f"still not recovered after {s.max_seconds:.0f}s (the cap)"
                    + (f"; signal {_n(baseline)} -> {_n(value)}" if spec is not None else "")
                    + (f", about {eta:.0f}s more at the current rate" if eta else ""),
                )
            if elapsed >= self.floor_seconds and not holding and not improving:
                if unreadable and alerts is None:
                    why = f"Prometheus unreadable on {unreadable} polls"
                elif spec is not None:
                    why = (
                        f"no progress for {s.stall_seconds:.0f}s; "
                        f"signal {_n(baseline)} -> {_n(value)}"
                    )
                else:
                    why = "no recovery signal configured for this alert"
                return result(
                    False, False, f"{self.alert} still firing after {elapsed:.0f}s ({why})"
                )
            self.sleep(self.poll_seconds)

    # ---- reads -------------------------------------------------------------------------

    def _read_alerts(self) -> tuple[set[str], set[str], frozenset[str]] | None:
        """(firing alert names, firing pages, firing-or-pending pages), or None if unreadable."""
        try:
            alerts = self.signals._get(f"{self.signals.prometheus}/api/v1/alerts", {})["data"][
                "alerts"
            ]
        except Exception:
            return None

        def name(a: dict[str, Any]) -> str:
            return str(a.get("labels", {}).get("alertname", ""))

        def page(a: dict[str, Any]) -> bool:
            return a.get("labels", {}).get("severity") == "page"

        firing = [a for a in alerts if a.get("state") == "firing"]
        return (
            {name(a) for a in firing},
            {name(a) for a in firing if page(a)},
            frozenset(
                name(a) for a in alerts if a.get("state") in ("firing", "pending") and page(a)
            ),
        )

    def _signal(self, spec: SignalSpec | None) -> float | None:
        """The signal's value, or None if it cannot be read (no progress is then assumed)."""
        if spec is None:
            return None
        try:
            data = self.signals._get(
                f"{self.signals.prometheus}/api/v1/query", {"query": spec.promql}
            )["data"]
        except Exception:
            return None
        if data["resultType"] == "scalar":
            return _float(data["result"][1])
        values = [v for v in (_float(r["value"][1]) for r in data["result"]) if v is not None]
        if not values:
            return None
        # several series: judge by the worst one
        return max(values) if spec.direction == "down" else min(values)

    def _eta(self, spec: SignalSpec | None, value: float | None) -> float | None:
        """Seconds to reach the target at the rate of the last minute of samples, if improving."""
        if spec is None or value is None or len(self.samples) < 2:
            return None
        t_end = self.samples[-1][0]
        recent = [(t, v) for t, v in self.samples if t >= t_end - 60] or self.samples
        (t0, v0), (t1, v1) = recent[0], recent[-1]
        if t1 <= t0:
            return None
        rate = (v1 - v0) / (t1 - t0)
        gap = spec.target - value
        if rate == 0 or (gap > 0) != (rate > 0):
            return None
        return gap / rate


def _float(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None  # NaN is no reading


def _n(v: float | None) -> str:
    if v is None:
        return "?"
    return f"{v:.0f}" if abs(v) >= 10 else f"{v:.3g}"
