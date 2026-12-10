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
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .events import EventLog
from .loop import Diagnosis, Investigation, Investigator, Proposal
from .money import fmt
from .writeup import write_draft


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
    alerts: list[AlertmanagerAlert] = Field(max_length=100)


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
    fetch_alerts: Callable[[], list[dict[str, Any]]],
    dedup_labels: tuple[str, ...],
    *,
    allowed_namespaces: tuple[str, ...] | None = None,
) -> Verifier:
    """A Verifier backed by Prometheus's /api/v1/alerts. Fails closed: if Prometheus cannot be
    read, nothing is confirmed (the agent could not investigate without it anyway)."""
    ns_set = set(allowed_namespaces) if allowed_namespaces else None

    def verify(alert: str, labels: dict[str, str]) -> dict[str, str] | None:
        try:
            alerts = fetch_alerts()
        except Exception as e:
            raise Refused(f"could not confirm {alert} with Prometheus: {type(e).__name__}") from e
        for a in alerts:
            got = {str(k): str(v) for k, v in a.get("labels", {}).items()}
            if ns_set is not None and got.get("namespace") and got["namespace"] not in ns_set:
                continue
            if (
                a.get("state") == "firing"
                and got.get("alertname") == alert
                and got.get("severity") == "page"
                and all(got.get(k, "") == labels.get(k, "") for k in dedup_labels)
            ):
                notes = {str(k): str(v) for k, v in a.get("annotations", {}).items()}
                # Verified labels take precedence over annotations so notes cannot spoof dedup keys.
                return {**notes, **got}
        return None

    return verify


_PROPOSAL_FIELDS = frozenset(f.name for f in fields(Proposal))


def _load_proposal(raw: dict[str, Any]) -> Proposal:
    clean = {k: v for k, v in raw.items() if k in _PROPOSAL_FIELDS}
    clean["evidence_ids"] = tuple(clean.get("evidence_ids") or ())
    return Proposal(**clean)


def _clean_identity(raw: str | None) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", (raw or "")).strip()[:80]


#: Statuses that mean no worker thread is running for this incident.
_TERMINAL_STATUSES = ("closed", "failed", "interrupted")


class Service:
    def __init__(
        self,
        factory: Factory,
        *,
        approval_timeout_s: float = 600,
        approval_token: str | None = None,
        read_token: str | None = None,
        require_auth_for_reads: bool = False,
        identity_header: str | None = None,
        dedup_labels: tuple[str, ...] = DEDUP_LABELS,
        store: Any = None,
        notifier: Any = None,
        draft_inbox_dir: str | None = None,
        image_tags_fn: Callable[[], dict[str, str]] | None = None,
        verify: Verifier | None = None,
        alerts_token: str | None = None,
        max_open_incidents: int = 5,
        max_retained_incidents: int = 200,
    ) -> None:
        self.factory = factory
        self.approval_timeout_s = approval_timeout_s
        self.approval_token = approval_token or None
        # Never conflate read_token with approval_token: fail closed if require_auth_for_reads
        # is enabled without its own read_token.
        self.read_token = read_token or None
        self.require_auth_for_reads = require_auth_for_reads or bool(read_token)
        self.identity_header = (identity_header or "").strip() or None
        self.dedup_labels = dedup_labels
        self.store = store
        self.notifier = notifier
        self.draft_inbox_dir = draft_inbox_dir
        self.image_tags_fn = image_tags_fn
        self.verify = verify
        self.alerts_token = alerts_token or None
        self.max_open_incidents = max_open_incidents
        self.max_retained_incidents = max_retained_incidents
        self.incidents: dict[str, Incident] = {}
        self.approvals: dict[str, PendingApproval] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self.threads: list[threading.Thread] = []
        if self.store is not None:
            self._restore()

    def _restore(self) -> None:
        max_id = 0
        for row in self.store.load_incidents():
            ev = EventLog()
            ev.events = list(row["events"])
            inv_res = Investigation(cost_micros=row["cost_micros"])
            if row["diagnosis"]:
                d = row["diagnosis"]
                inv_res.diagnosis = Diagnosis(
                    d["component"],
                    d["mechanism"],
                    d["summary"],
                    tuple(d.get("evidence_ids") or ()),
                    d.get("confidence", "medium"),
                )
            for pr in row["proposals"]:
                try:
                    inv_res.proposals.append(_load_proposal(pr))
                except Exception:
                    logging.getLogger(__name__).warning("skipping unreadable stored proposal")
            status = row["status"]
            err = row["error"]
            interrupted = status not in _TERMINAL_STATUSES
            if interrupted:
                status = "interrupted"
                err = err or "service restarted while investigation was in progress"
                ev.emit("incident.interrupted", reason=err)
            inc = Incident(
                row["id"],
                row["alert"],
                row["labels"],
                ev,
                status=status,
                result=inv_res,
                error=err,
            )
            self.incidents[inc.id] = inc
            if interrupted:
                self.store.save_incident(inc)
            if inc.id.startswith("inc-") and inc.id[4:].isdigit():
                max_id = max(max_id, int(inc.id[4:]))
        self._ids = itertools.count(max_id + 1)
        for row in self.store.load_approvals():
            try:
                prop = _load_proposal(row["proposal"])
            except Exception:
                logging.getLogger(__name__).warning("skipping unreadable stored approval")
                continue
            orphaned = not row["answered"]
            pending = PendingApproval(
                row["id"],
                row["incident_id"],
                prop,
                approved=False if orphaned else row["approved"],
                approved_by="service-restart" if orphaned else row["approved_by"],
                timed_out=orphaned,
            )
            # No worker thread exists after a restart: close orphaned approvals so answering
            # returns 409 instead of silently claiming 200 without executing anything.
            pending.done.set()
            self.approvals[pending.id] = pending
            if orphaned:
                self.store.save_approval(pending)
        with self._lock:
            self._evict_locked()

    def _evict_locked(self) -> None:
        terminal = [i.id for i in self.incidents.values() if i.status in _TERMINAL_STATUSES]
        excess = len(terminal) - self.max_retained_incidents
        if excess <= 0:
            return
        drop = set(terminal[:excess])
        for iid in drop:
            self.incidents.pop(iid, None)
        stale_approvals = [
            aid for aid, a in self.approvals.items() if a.incident_id in drop and a.done.is_set()
        ]
        for aid in stale_approvals:
            self.approvals.pop(aid, None)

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
            self.threads = [t for t in self.threads if t.is_alive()]
            self._evict_locked()
            live = [i for i in self.incidents.values() if i.status not in _TERMINAL_STATUSES]
            if any(self._key(i.alert, i.labels) == key for i in live):
                return None  # one investigation per alert at a time
            if len(live) >= self.max_open_incidents:
                raise Refused(f"{len(live)} incidents already open (max {self.max_open_incidents})")
            inc_id = f"inc-{next(self._ids)}"
            on_ev = (
                (lambda ev, iid=inc_id, al=alert: self.notifier.notify_event(iid, al, ev))
                if self.notifier is not None
                else None
            )
            inc = Incident(inc_id, alert, labels, EventLog(on_event=on_ev))
            self.incidents[inc.id] = inc
        if self.store is not None:
            try:
                self.store.save_incident(inc)
            except Exception:
                with self._lock:
                    self.incidents.pop(inc.id, None)
                raise
        t = threading.Thread(target=self._investigate, args=(inc,), daemon=True)
        with self._lock:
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
            try:
                if self.store is not None:
                    self.store.save_approval(pending)
                    self.store.save_incident(inc)
                if self.notifier is not None:
                    self.notifier.notify_approval(pending.id, inc.id, inc.alert, p)
                pending.done.wait(self.approval_timeout_s)
            finally:
                with self._lock:  # an answer racing the timeout either lands whole or is refused
                    if not pending.done.is_set():
                        pending.timed_out, pending.approved = True, False
                        pending.done.set()
                    inc.status = "investigating"
                    p.approved_by = pending.approved_by
                    result = pending.approved
            if self.store is not None:
                self.store.save_approval(pending)
                self.store.save_incident(inc)
            return result

        try:
            inv = self.factory(inc.events, approver, inc)
            with self._lock:
                inc.result = inv.result
            res = inv.run(inc.alert, inc.labels)
            with self._lock:
                inc.result = res
            if self.draft_inbox_dir is not None:
                try:
                    tags = self.image_tags_fn() if self.image_tags_fn is not None else {}
                    write_draft(self.draft_inbox_dir, inc, applies_to=tags)
                except Exception:
                    logging.getLogger(__name__).warning(
                        "failed to write post-incident draft for %s", inc.id, exc_info=True
                    )
            with self._lock:
                inc.status = "closed"
        except Exception as e:
            with self._lock:
                inc.error, inc.status = f"{type(e).__name__}: {e}", "failed"
        finally:
            if self.store is not None:
                self.store.save_incident(inc)
            with self._lock:
                self._evict_locked()

    def authorized(self, authorization: str | None) -> bool:
        if self.approval_token is None:
            return True
        scheme, _, given = (authorization or "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(
            given.strip().encode(), self.approval_token.encode()
        )

    def read_authorized(self, authorization: str | None) -> bool:
        if not self.require_auth_for_reads:
            return True
        if self.read_token is None:
            return False  # fail closed when read auth is enabled without a token
        scheme, _, given = (authorization or "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(
            given.strip().encode(), self.read_token.encode()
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
            pending.approved_by = _clean_identity(by) or (
                "token-holder" if self.approval_token else "anonymous"
            )
            pending.done.set()
        if self.store is not None:
            self.store.save_approval(pending)
        return pending

    def snapshot(self) -> tuple[list[Incident], list[PendingApproval]]:
        """Copies to read from while worker threads keep adding."""
        with self._lock:
            return list(self.incidents.values()), list(self.approvals.values())


def create_app(service: Service) -> FastAPI:
    app = FastAPI(title="watchstander")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "frame-ancestors 'none'",
        )
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp

    def _require_read(authorization: str | None) -> None:
        if not service.read_authorized(authorization):
            raise HTTPException(401, "read token missing or wrong")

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
                inc = service.open(name, {**a.annotations, **a.labels})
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
    def incidents(authorization: str | None = Header(None)) -> list[dict[str, Any]]:
        _require_read(authorization)
        return [_summary(i) for i in service.snapshot()[0]]

    @app.get("/incidents/{incident_id}")
    def incident(incident_id: str, authorization: str | None = Header(None)) -> dict[str, Any]:
        _require_read(authorization)
        inc = service.incidents.get(incident_id)
        if inc is None:
            raise HTTPException(404, "no such incident")
        return {**_summary(inc), "timeline": inc.events.events}

    @app.get("/approvals/{approval_id}")
    def get_approval(approval_id: str, authorization: str | None = Header(None)) -> dict[str, Any]:
        _require_read(authorization)
        p = service.approvals.get(approval_id)
        if p is None:
            raise HTTPException(404, "no such approval")
        return _approval_detail(p, service.incidents.get(p.incident_id))

    @app.post("/approvals/{approval_id}")
    def approve(
        approval_id: str,
        answer: Answer,
        request: Request,
        authorization: str | None = Header(None),
    ) -> dict[str, Any]:
        if not service.authorized(authorization):
            raise HTTPException(401, "approval token missing or wrong")
        approver_name = answer.approver
        if service.identity_header is not None:
            proxy_id = _clean_identity(request.headers.get(service.identity_header))
            if not proxy_id:
                raise HTTPException(
                    403, f"missing required identity header {service.identity_header}"
                )
            approver_name = proxy_id
        try:
            p = service.answer(approval_id, answer.approve, approver_name)
        except KeyError:
            raise HTTPException(404, "no such approval") from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        return {"id": p.id, "approved": p.approved, "approved_by": p.approved_by}

    @app.get("/", response_class=HTMLResponse)
    def page(authorization: str | None = Header(None)) -> str:
        _require_read(authorization)
        all_incidents, all_approvals = service.snapshot()
        rows = "".join(
            f"<tr><td>{html.escape(i.id)}</td><td>{html.escape(i.alert)}</td>"
            f"<td>{html.escape(i.status)}</td><td>{html.escape(_diag(i))}</td></tr>"
            for i in all_incidents
        )
        pending = "".join(
            _render_pending(p, service.incidents.get(p.incident_id))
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
    aid = html.escape(p.id, quote=True)
    parts = [
        f"<li id='{aid}'><b>{html.escape(prop.kind)}</b> on {html.escape(str(prop.target))}{params}"
        f" (tier {prop.tier}): {html.escape(prop.reason)} "
        f"<small>incident {html.escape(p.incident_id)}</small> "
        f"<button data-approval-id='{aid}' data-approve='true'>approve</button> "
        f"<button data-approval-id='{aid}' data-approve='false'>decline</button>"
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
const send = () => fetch('/approvals/'+encodeURIComponent(id),{{method:'POST',
headers:{{'content-type':'application/json',authorization:'Bearer '+token()}},
body:JSON.stringify({{approve:ok,approver:sessionStorage.getItem('ws-name')||null}})}});
let r = await send();
if (r.status === 401) {{
  sessionStorage.setItem('ws-token', prompt('Approval token') || '');
  sessionStorage.setItem('ws-name', prompt('Your name (recorded with the answer)') || '');
  r = await send();
}}
if (!r.ok) alert('not recorded: ' + r.status);
location.reload()}}
document.addEventListener('click', (e) => {{
  const b = e.target.closest('button[data-approval-id]');
  if (b) answer(b.dataset.approvalId, b.dataset.approve === 'true');
}});</script>
"""
