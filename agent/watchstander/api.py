"""The agent as a service: Alertmanager webhook in, investigations out, humans approve.

POST /alerts                       Alertmanager webhook; each firing page opens an incident
GET  /healthz                      liveness and readiness
GET  /incidents                    list incidents
GET  /incidents/{id}               one incident: diagnosis, proposals, timeline
POST /approvals/{id}               {"approve": true|false, "approver": "name"} answers one
GET  /                             a small page listing incidents and pending approvals

An investigation runs in a worker thread. When the policy says an action needs a human, the
thread blocks on a pending approval until someone answers or the timeout passes (= declined).

With an approval token set, answering needs `Authorization: Bearer <token>`; without one anyone
who reaches the port can approve, so `watchstander serve` refuses to act without a token unless
told otherwise. Who answered is recorded on the proposal and in the timeline.

A webhook is a claim, not evidence. With a verifier attached (`watchstander serve` attaches one),
an incident opens only for an alert Prometheus itself reports firing, and the investigation gets
Prometheus's labels and annotations, never the ones in the request: a forged webhook can neither
start a paid investigation nor put words in the model's first message. An optional alerts token
(Alertmanager's `http_config.authorization`) and a cap on open incidents bound it further.
"""

from __future__ import annotations

import hmac
import html
import itertools
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .events import EventLog
from .loop import Investigation, Investigator, Proposal
from .money import fmt


@dataclass
class PendingApproval:
    id: str
    incident_id: str
    proposal: Proposal
    done: threading.Event = field(default_factory=threading.Event)
    approved: bool = False
    approved_by: str | None = None
    timed_out: bool = False


@dataclass
class Incident:
    id: str
    alert: str
    labels: dict[str, str]
    events: EventLog
    status: str = "investigating"
    result: Investigation | None = None
    error: str | None = None


class Answer(BaseModel):
    approve: bool
    approver: str | None = None


class AlertmanagerAlert(BaseModel):
    status: str
    labels: dict[str, str]
    annotations: dict[str, str] = {}


class AlertmanagerWebhook(BaseModel):
    alerts: list[AlertmanagerAlert]


#: Builds an investigator for one incident, given its event log, an approver callback and the
#: incident itself (its alert names the page the recovery check watches).
Factory = Callable[[EventLog, Callable[[Proposal], bool], Incident], Investigator]

#: Alerts are one incident when these labels agree (alertname always counts).
DEDUP_LABELS = ("service", "namespace")

#: Given a webhook's alertname and labels, the matching alert's labels and annotations as
#: Prometheus reports them (firing), or None if Prometheus does not report it firing.
Verifier = Callable[[str, dict[str, str]], dict[str, str] | None]


class Refused(Exception):
    """The webhook named an alert the service will not investigate; the message says why."""


def prometheus_verifier(
    fetch_alerts: Callable[[], list[dict[str, Any]]], dedup_labels: tuple[str, ...]
) -> Verifier:
    """A Verifier backed by Prometheus's /api/v1/alerts. Fails closed: if Prometheus cannot be
    read, nothing is confirmed (the agent could not investigate without it anyway)."""

    def verify(alert: str, labels: dict[str, str]) -> dict[str, str] | None:
        try:
            alerts = fetch_alerts()
        except Exception as e:
            raise Refused(f"could not confirm {alert} with Prometheus: {type(e).__name__}") from e
        for a in alerts:
            got = {str(k): str(v) for k, v in a.get("labels", {}).items()}
            if (
                a.get("state") == "firing"
                and got.get("alertname") == alert
                and got.get("severity") == "page"
                and all(got.get(k, "") == labels.get(k, "") for k in dedup_labels)
            ):
                notes = {str(k): str(v) for k, v in a.get("annotations", {}).items()}
                return {**got, **notes}
        return None

    return verify


class Service:
    def __init__(
        self,
        factory: Factory,
        *,
        approval_timeout_s: float = 600,
        approval_token: str | None = None,
        dedup_labels: tuple[str, ...] = DEDUP_LABELS,
        verify: Verifier | None = None,
        alerts_token: str | None = None,
        max_open_incidents: int = 5,
    ) -> None:
        self.factory = factory
        self.approval_timeout_s = approval_timeout_s
        self.approval_token = approval_token or None
        self.dedup_labels = dedup_labels
        self.verify = verify
        self.alerts_token = alerts_token or None
        self.max_open_incidents = max_open_incidents
        self.incidents: dict[str, Incident] = {}
        self.approvals: dict[str, PendingApproval] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self.threads: list[threading.Thread] = []

    def open(self, alert: str, labels: dict[str, str]) -> Incident | None:
        """Open an incident, or None for a duplicate of one still open. Raises Refused when the
        alert is not confirmed firing or too many incidents are open."""
        if self.verify is not None:
            confirmed = self.verify(alert, labels)
            if confirmed is None:
                raise Refused(f"{alert} is not firing in Prometheus")
            labels = confirmed
        key = self._key(alert, labels)
        with self._lock:
            live = [i for i in self.incidents.values() if i.status not in ("closed", "failed")]
            if any(self._key(i.alert, i.labels) == key for i in live):
                return None  # one investigation per alert at a time
            if len(live) >= self.max_open_incidents:
                raise Refused(f"{len(live)} incidents already open (max {self.max_open_incidents})")
            inc = Incident(f"inc-{next(self._ids)}", alert, labels, EventLog())
            self.incidents[inc.id] = inc
        t = threading.Thread(target=self._investigate, args=(inc,), daemon=True)
        self.threads.append(t)
        t.start()
        return inc

    def _key(self, alert: str, labels: dict[str, str]) -> tuple[str, ...]:
        return (alert, *(labels.get(k, "") for k in self.dedup_labels))

    def _investigate(self, inc: Incident) -> None:
        def approver(p: Proposal) -> bool:
            with self._lock:
                n = sum(1 for a in self.approvals.values() if a.incident_id == inc.id) + 1
                pending = PendingApproval(f"{inc.id}-a{n}", inc.id, p)
                self.approvals[pending.id] = pending
                inc.status = "awaiting-approval"
            answered = pending.done.wait(self.approval_timeout_s)
            with self._lock:  # an answer racing the timeout either lands whole or is refused
                if not answered and not pending.done.is_set():
                    pending.timed_out, pending.approved = True, False
                    pending.done.set()
                inc.status = "investigating"
                p.approved_by = pending.approved_by
                return pending.approved

        try:
            inc.result = self.factory(inc.events, approver, inc).run(inc.alert, inc.labels)
            inc.status = "closed"
        except Exception as e:
            inc.error, inc.status = f"{type(e).__name__}: {e}", "failed"

    def authorized(self, authorization: str | None) -> bool:
        if self.approval_token is None:
            return True
        scheme, _, given = (authorization or "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(
            given.strip().encode(), self.approval_token.encode()
        )

    def alerts_authorized(self, authorization: str | None) -> bool:
        if self.alerts_token is None:
            return True
        scheme, _, given = (authorization or "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(
            given.strip().encode(), self.alerts_token.encode()
        )

    def answer(self, approval_id: str, approve: bool, by: str | None = None) -> PendingApproval:
        with self._lock:
            pending = self.approvals.get(approval_id)
            if pending is None:
                raise KeyError(approval_id)
            if pending.timed_out:
                raise ValueError("timed out: it was already treated as declined")
            if pending.done.is_set():
                raise ValueError("already answered")
            pending.approved = approve
            pending.approved_by = (by or "").strip()[:80] or (
                "token-holder" if self.approval_token else "anonymous"
            )
            pending.done.set()
            return pending

    def snapshot(self) -> tuple[list[Incident], list[PendingApproval]]:
        """Copies to read from while worker threads keep adding."""
        with self._lock:
            return list(self.incidents.values()), list(self.approvals.values())


def create_app(service: Service) -> FastAPI:
    app = FastAPI(title="watchstander")

    @app.post("/alerts")
    def alerts(
        hook: AlertmanagerWebhook, authorization: str | None = Header(None)
    ) -> dict[str, list[str]]:
        if not service.alerts_authorized(authorization):
            raise HTTPException(401, "alerts token missing or wrong")
        opened, refused = [], []
        for a in hook.alerts:
            if a.status != "firing" or a.labels.get("severity") != "page":
                continue
            name = a.labels.get("alertname", "unknown")
            try:
                inc = service.open(name, {**a.labels, **a.annotations})
            except Refused as e:
                refused.append(str(e))
                continue
            if inc:
                opened.append(inc.id)
        return {"opened": opened, "refused": refused}

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/incidents")
    def incidents() -> list[dict[str, Any]]:
        return [_summary(i) for i in service.snapshot()[0]]

    @app.get("/incidents/{incident_id}")
    def incident(incident_id: str) -> dict[str, Any]:
        inc = service.incidents.get(incident_id)
        if inc is None:
            raise HTTPException(404, "no such incident")
        return {**_summary(inc), "timeline": inc.events.events}

    @app.post("/approvals/{approval_id}")
    def approve(
        approval_id: str, answer: Answer, authorization: str | None = Header(None)
    ) -> dict[str, Any]:
        if not service.authorized(authorization):
            raise HTTPException(401, "approval token missing or wrong")
        try:
            p = service.answer(approval_id, answer.approve, answer.approver)
        except KeyError:
            raise HTTPException(404, "no such approval") from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        return {"id": p.id, "approved": p.approved, "approved_by": p.approved_by}

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        all_incidents, all_approvals = service.snapshot()
        rows = "".join(
            f"<tr><td>{html.escape(i.id)}</td><td>{html.escape(i.alert)}</td>"
            f"<td>{html.escape(i.status)}</td><td>{html.escape(_diag(i))}</td></tr>"
            for i in all_incidents
        )
        pending = "".join(
            f"<li><b>{html.escape(p.proposal.kind)}</b> on {html.escape(str(p.proposal.target))}"
            f" (tier {p.proposal.tier}): {html.escape(p.proposal.reason)} "
            f"<small>evidence {html.escape(', '.join(p.proposal.evidence_ids))}; "
            f"incident {html.escape(p.incident_id)}</small> "
            f"<button onclick=\"answer('{p.id}', true)\">approve</button> "
            f"<button onclick=\"answer('{p.id}', false)\">decline</button></li>"
            for p in all_approvals
            if not p.done.is_set()
        )
        return _PAGE.format(
            rows=rows or "<tr><td colspan=4>none</td></tr>", pending=pending or "<li>none</li>"
        )

    return app


def _diag(i: Incident) -> str:
    d = i.result.diagnosis if i.result else None
    return f"{d.component}: {d.mechanism}" if d else (i.error or "")


def _summary(i: Incident) -> dict[str, Any]:
    r = i.result
    return {
        "id": i.id,
        "alert": i.alert,
        "status": i.status,
        "error": i.error,
        "diagnosis": r.diagnosis.__dict__ if r and r.diagnosis else None,
        "proposals": [p.__dict__ for p in r.proposals] if r else [],
        "cost": fmt(r.cost_micros) if r else None,
    }


_PAGE = """<!doctype html><meta charset="utf-8"><title>watchstander</title>
<style>body{{font:14px system-ui;margin:2rem;max-width:60rem}}
td,th{{padding:.3rem .6rem;text-align:left}}</style>
<h1>watchstander</h1><h2>Waiting for you</h2><ul>{pending}</ul>
<h2>Incidents</h2><table><tr><th>id</th><th>alert</th><th>status</th><th>diagnosis</th></tr>{rows}</table>
<script>async function answer(id, ok){{
const token = () => sessionStorage.getItem('ws-token') || '';
const send = () => fetch('/approvals/'+id,{{method:'POST',
headers:{{'content-type':'application/json',authorization:'Bearer '+token()}},
body:JSON.stringify({{approve:ok,approver:sessionStorage.getItem('ws-name')||null}})}});
let r = await send();
if (r.status === 401) {{
  sessionStorage.setItem('ws-token', prompt('Approval token') || '');
  sessionStorage.setItem('ws-name', prompt('Your name (recorded with the answer)') || '');
  r = await send();
}}
if (!r.ok) alert('not recorded: ' + r.status);
location.reload()}}</script>
"""
