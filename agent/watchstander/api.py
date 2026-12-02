"""The agent as a service: Alertmanager webhook in, investigations out, humans approve.

POST /alerts                       Alertmanager webhook; each firing page opens an incident
GET  /incidents                    list incidents
GET  /incidents/{id}               one incident: diagnosis, proposals, timeline
POST /approvals/{id}               {"approve": true|false} answers a pending approval
GET  /                             a small page listing incidents and pending approvals

An investigation runs in a worker thread. When the policy says an action needs a human, the
thread blocks on a pending approval until someone answers or the timeout passes (= declined).
"""

from __future__ import annotations

import html
import itertools
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, HTTPException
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


class AlertmanagerAlert(BaseModel):
    status: str
    labels: dict[str, str]
    annotations: dict[str, str] = {}


class AlertmanagerWebhook(BaseModel):
    alerts: list[AlertmanagerAlert]


#: Builds an investigator for one incident, given its event log and an approver callback.
Factory = Callable[[EventLog, Callable[[Proposal], bool]], Investigator]


class Service:
    def __init__(self, factory: Factory, *, approval_timeout_s: float = 600) -> None:
        self.factory = factory
        self.approval_timeout_s = approval_timeout_s
        self.incidents: dict[str, Incident] = {}
        self.approvals: dict[str, PendingApproval] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self.threads: list[threading.Thread] = []

    def open(self, alert: str, labels: dict[str, str]) -> Incident | None:
        with self._lock:
            for inc in self.incidents.values():  # one investigation per alert at a time
                if inc.alert == alert and inc.status not in ("closed", "failed"):
                    return None
            inc = Incident(f"inc-{next(self._ids)}", alert, labels, EventLog())
            self.incidents[inc.id] = inc
        t = threading.Thread(target=self._investigate, args=(inc,), daemon=True)
        self.threads.append(t)
        t.start()
        return inc

    def _investigate(self, inc: Incident) -> None:
        def approver(p: Proposal) -> bool:
            pending = PendingApproval(f"{inc.id}-a{len(self.approvals) + 1}", inc.id, p)
            self.approvals[pending.id] = pending
            inc.status = "awaiting-approval"
            pending.done.wait(self.approval_timeout_s)
            inc.status = "investigating"
            return pending.approved

        try:
            inc.result = self.factory(inc.events, approver).run(inc.alert, inc.labels)
            inc.status = "closed"
        except Exception as e:
            inc.error, inc.status = f"{type(e).__name__}: {e}", "failed"

    def answer(self, approval_id: str, approve: bool) -> PendingApproval:
        pending = self.approvals.get(approval_id)
        if pending is None:
            raise KeyError(approval_id)
        if pending.done.is_set():
            raise ValueError("already answered or timed out")
        pending.approved = approve
        pending.done.set()
        return pending


def create_app(service: Service) -> FastAPI:
    app = FastAPI(title="watchstander")

    @app.post("/alerts")
    def alerts(hook: AlertmanagerWebhook) -> dict[str, list[str]]:
        opened = []
        for a in hook.alerts:
            if a.status != "firing" or a.labels.get("severity") != "page":
                continue
            inc = service.open(a.labels.get("alertname", "unknown"), {**a.labels, **a.annotations})
            if inc:
                opened.append(inc.id)
        return {"opened": opened}

    @app.get("/incidents")
    def incidents() -> list[dict[str, Any]]:
        return [_summary(i) for i in service.incidents.values()]

    @app.get("/incidents/{incident_id}")
    def incident(incident_id: str) -> dict[str, Any]:
        inc = service.incidents.get(incident_id)
        if inc is None:
            raise HTTPException(404, "no such incident")
        return {**_summary(inc), "timeline": inc.events.events}

    @app.post("/approvals/{approval_id}")
    def approve(approval_id: str, answer: Answer) -> dict[str, Any]:
        try:
            p = service.answer(approval_id, answer.approve)
        except KeyError:
            raise HTTPException(404, "no such approval") from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        return {"id": p.id, "approved": p.approved}

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        rows = "".join(
            f"<tr><td>{html.escape(i.id)}</td><td>{html.escape(i.alert)}</td>"
            f"<td>{html.escape(i.status)}</td><td>{html.escape(_diag(i))}</td></tr>"
            for i in service.incidents.values()
        )
        pending = "".join(
            f"<li><b>{html.escape(p.proposal.kind)}</b> on {html.escape(str(p.proposal.target))}"
            f" (tier {p.proposal.tier}): {html.escape(p.proposal.reason)} "
            f"<button onclick=\"answer('{p.id}', true)\">approve</button> "
            f"<button onclick=\"answer('{p.id}', false)\">decline</button></li>"
            for p in service.approvals.values()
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
<script>async function answer(id, ok){{await fetch('/approvals/'+id,{{method:'POST',
headers:{{'content-type':'application/json'}},body:JSON.stringify({{approve:ok}})}});location.reload()}}</script>
"""
