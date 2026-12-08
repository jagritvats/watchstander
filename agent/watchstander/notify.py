"""Outbound notifications: Slack or generic JSON webhooks for approvals, failed recovery, and
rollbacks.

Delivery errors never crash an investigation; notifications are best-effort signals for humans.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import httpx

from .loop import Proposal


@dataclass
class Notifier:
    webhook_url: str | None = None
    slack_url: str | None = None
    public_url: str = ""
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=10.0))

    @classmethod
    def from_env(
        cls,
        *,
        webhook_url_env: str | None = None,
        slack_webhook_env: str | None = None,
        public_url: str = "",
        http: httpx.Client | None = None,
    ) -> Notifier | None:
        webhook = os.environ.get(webhook_url_env, "").strip() if webhook_url_env else ""
        slack = os.environ.get(slack_webhook_env, "").strip() if slack_webhook_env else ""
        if not webhook and not slack:
            return None
        return cls(
            webhook_url=webhook or None,
            slack_url=slack or None,
            public_url=public_url.rstrip("/"),
            http=http or httpx.Client(timeout=10.0),
        )

    def _link(self, approval_id: str | None = None) -> str:
        if not self.public_url:
            return ""
        return f"{self.public_url}/" if approval_id is None else f"{self.public_url}/#{approval_id}"

    def _send(self, event: str, text: str, payload: dict[str, Any]) -> bool:
        ok = True
        if self.webhook_url:
            try:
                r = self.http.post(self.webhook_url, json={"event": event, "text": text, **payload})
                ok = ok and r.is_success
            except Exception:
                ok = False
        if self.slack_url:
            try:
                r = self.http.post(self.slack_url, json={"text": text})
                ok = ok and r.is_success
            except Exception:
                ok = False
        return ok

    def notify_approval(
        self, approval_id: str, incident_id: str, alert: str, proposal: Proposal
    ) -> bool:
        link = self._link(approval_id)
        suffix = f" — review at {link}" if link else ""
        text = (
            f"[watchstander] Approval needed ({approval_id}, {incident_id} / {alert}): "
            f"{proposal.kind} on {proposal.target} (tier {proposal.tier}) — {proposal.reason}"
            f"{suffix}"
        )
        return self._send(
            "approval.requested",
            text,
            {
                "approval_id": approval_id,
                "incident_id": incident_id,
                "alert": alert,
                "action": proposal.kind,
                "target": proposal.target,
                "tier": proposal.tier,
                "reason": proposal.reason,
                "command": proposal.command,
                "url": link or None,
            },
        )

    def notify_event(self, incident_id: str, alert: str, event: dict[str, Any]) -> bool:
        kind = event.get("kind")
        action = event.get("action")
        target = event.get("target")
        if kind == "recovery.checked" and event.get("recovered") is False:
            text = (
                f"[watchstander] Recovery failed ({incident_id} / {alert}): "
                f"{action} on {target} did not clear the alert"
            )
            return self._send(
                "recovery.failed",
                text,
                {"incident_id": incident_id, "alert": alert, "action": action, "target": target},
            )
        if kind == "action.rolled_back":
            text = (
                f"[watchstander] Rolled back ({incident_id} / {alert}): undid {action} on {target}"
            )
            return self._send(
                "action.rolled_back",
                text,
                {"incident_id": incident_id, "alert": alert, "action": action, "target": target},
            )
        if kind == "action.rollback_failed":
            err = event.get("error", "")
            text = (
                f"[watchstander] Rollback FAILED ({incident_id} / {alert}): "
                f"{action} on {target} — {err}"
            )
            return self._send(
                "action.rollback_failed",
                text,
                {
                    "incident_id": incident_id,
                    "alert": alert,
                    "action": action,
                    "target": target,
                    "error": err,
                },
            )
        return True
