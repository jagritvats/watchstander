"""The agent as a service: Alertmanager webhook in, investigations out, humans approve.

POST /alerts                       Alertmanager webhook; each firing page opens an incident
GET  /incidents                    list incidents
GET  /incidents/{id}               one incident: diagnosis, proposals, timeline
POST /approvals/{id}               {"approve": true|false, "approver": "name"} answers one
GET  /                             a small page listing incidents and pending approvals

An investigation runs in a worker thread. When the policy says an action needs a human, the
thread blocks on a pending approval until someone answers or the timeout passes (= declined).

With an approval token set, answering needs `Authorization: Bearer <token>`; without one anyone
who reaches the port can approve, so `watchstander serve` refuses to act without a token unless
told otherwise. Who answered is recorded on the proposal and in the timeline.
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


class Service:
    def __init__(
        self,
        factory: Factory,
        *,
        approval_timeout_s: float = 600,
        approval_token: str | None = None,
        dedup_labels: tuple[str, ...] = DEDUP_LABELS,
    ) -> None:
        self.factory = factory
        self.approval_timeout_s = approval_timeout_s
        self.approval_token = approval_token or None
        self.dedup_labels = dedup_labels
        self.incidents: dict[str, Incident] = {}
        self.approvals: dict[str, PendingApproval] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self.threads: list[threading.Thread] = []

    def open(self, alert: str, labels: dict[str, str]) -> Incident | None:
        key = self._key(alert, labels)
        with self._lock:
            for inc in self.incidents.values():  # one investigation per alert at a time
                if self._key(inc.alert, inc.labels) == key and inc.status not in (
                    "closed",
                    "failed",
                ):
                    return None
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
            pending = PendingApproval(f"{inc.id}-a{len(self.approvals) + 1}", inc.id, p)
            self.approvals[pending.id] = pending
            inc.status = "awaiting-approval"
            pending.done.wait(self.approval_timeout_s)
            inc.status = "investigating"
            p.approved_by = pending.approved_by
            return pending.approved

        try:
            inv = self.factory(inc.events, approver, inc)
            inc.result = inv.result
            inc.result = inv.run(inc.alert, inc.labels)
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

    def answer(self, approval_id: str, approve: bool, by: str | None = None) -> PendingApproval:
        pending = self.approvals.get(approval_id)
        if pending is None:
            raise KeyError(approval_id)
        if pending.done.is_set():
            raise ValueError("already answered or timed out")
        pending.approved = approve
        pending.approved_by = (by or "").strip()[:80] or (
            "token-holder" if self.approval_token else "anonymous"
        )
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

    @app.get("/approvals/{approval_id}")
    def get_approval(approval_id: str) -> dict[str, Any]:
        p = service.approvals.get(approval_id)
        if p is None:
            raise HTTPException(404, "no such approval")
        return _approval_detail(p, service.incidents.get(p.incident_id))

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
        rows = "".join(
            f"<tr><td>{html.escape(i.id)}</td><td>{html.escape(i.alert)}</td>"
            f"<td>{html.escape(i.status)}</td><td>{html.escape(_diag(i))}</td></tr>"
            for i in service.incidents.values()
        )
        pending = "".join(
            _render_pending(p, service.incidents.get(p.incident_id))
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


def _cited_evidence(inc: Incident | None, ids: tuple[str, ...]) -> list[dict[str, str]]:
    if inc is None or inc.result is None:
        return []
    entries = inc.result.ledger.entries
    out = []
    for eid in ids:
        entry = entries.get(eid)
        if entry is not None:
            out.append(
                {
                    "id": entry.id,
                    "tool": entry.tool,
                    "query": entry.query,
                    "snippet": entry.result[:300],
                }
            )
    return out


def _approval_detail(p: PendingApproval, inc: Incident | None) -> dict[str, Any]:
    d = inc.result.diagnosis if inc and inc.result else None
    return {
        "id": p.id,
        "incident_id": p.incident_id,
        "alert": inc.alert if inc else None,
        "answered": p.done.is_set(),
        "approved": p.approved,
        "approved_by": p.approved_by,
        "proposal": p.proposal.__dict__,
        "diagnosis": d.__dict__ if d else None,
        "cited_evidence": _cited_evidence(inc, p.proposal.evidence_ids),
    }


def _render_pending(p: PendingApproval, inc: Incident | None) -> str:
    prop = p.proposal
    params = (
        f" <code>{html.escape(', '.join(f'{k}={v}' for k, v in prop.params.items()))}</code>"
        if prop.params
        else ""
    )
    parts = [
        f"<li><b>{html.escape(prop.kind)}</b> on {html.escape(str(prop.target))}{params}"
        f" (tier {prop.tier}): {html.escape(prop.reason)} "
        f"<small>incident {html.escape(p.incident_id)}</small> "
        f"<button onclick=\"answer('{p.id}', true)\">approve</button> "
        f"<button onclick=\"answer('{p.id}', false)\">decline</button>"
    ]
    d = inc.result.diagnosis if inc and inc.result else None
    if d is not None:
        parts.append(
            f"<div class='meta'><b>Diagnosis:</b> {html.escape(d.component)} &mdash; "
            f"{html.escape(d.mechanism)} ({html.escape(d.summary)})</div>"
        )
    cited = _cited_evidence(inc, prop.evidence_ids)
    if cited:
        items = "".join(
            f"<li><code>[{html.escape(c['id'])}]</code> {html.escape(c['tool'])}"
            f"({html.escape(c['query'])}): {html.escape(c['snippet'])}</li>"
            for c in cited
        )
        parts.append(f"<div class='meta'><b>Evidence:</b><ul>{items}</ul></div>")
    elif prop.evidence_ids:
        eids = html.escape(", ".join(prop.evidence_ids))
        parts.append(f"<div class='meta'><small>evidence {eids}</small></div>")
    if prop.command:
        parts.append(
            f"<div class='meta'><b>Command:</b> <code>{html.escape(prop.command)}</code></div>"
        )
    if prop.dry_run_diff:
        parts.append(
            f"<details open><summary><b>Dry-run diff</b></summary>"
            f"<pre>{html.escape(prop.dry_run_diff)}</pre></details>"
        )
    parts.append("</li>")
    return "".join(parts)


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
td,th{{padding:.3rem .6rem;text-align:left}}
.meta{{margin:.3rem 0 .3rem 1rem;color:#333}}
pre{{background:#f6f8fa;padding:.6rem;overflow:auto;border-radius:4px}}</style>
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
