"""Post-incident draft write-up written to a separate inbox directory for human review.

Never modifies active runbooks automatically: a human reviews and promotes the draft into the
knowledge base. Frontmatter records `date` and `applies_to` (current workload image tags) so
future runs can spot stale knowledge.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from .tools.kube import Runner, _default_context, _run, kubectl_base

if TYPE_CHECKING:
    from .api import Incident


def workload_image_tags(
    namespace: str,
    *,
    context: str | None = None,
    run: Runner = _run,
) -> dict[str, str]:
    """Current deployment/statefulset container images in the namespace (best effort)."""
    ctx = _default_context() if context is None else context
    tags: dict[str, str] = {}
    for kind in ("deployments", "statefulsets"):
        rc, out, _ = run([*kubectl_base(ctx, namespace), "get", kind, "-o", "json"])
        if rc != 0 or not out.strip():
            continue
        try:
            items = json.loads(out).get("items") or []
        except json.JSONDecodeError:
            continue
        for item in items:
            name = item.get("metadata", {}).get("name")
            containers = (
                item.get("spec", {}).get("template", {}).get("spec", {}).get("containers") or []
            )
            if name and containers and containers[0].get("image"):
                tags[name] = str(containers[0]["image"])
    return tags


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "incident"


def render_draft(
    inc: Incident,
    *,
    applies_to: dict[str, str] | None = None,
    today: dt.date | None = None,
) -> str:
    day = (today or dt.datetime.now(dt.UTC).date()).isoformat()
    r = inc.result
    d = r.diagnosis if r else None
    frontmatter = {
        "date": day,
        "incident_id": inc.id,
        "alert": inc.alert,
        "component": d.component if d else "unknown",
        "mechanism": d.mechanism if d else "unknown",
        "status": "draft",
        "applies_to": applies_to or {},
    }
    fm = yaml.safe_dump(frontmatter, sort_keys=False).strip()
    lines = [
        "---",
        fm,
        "---",
        "",
        f"# {inc.alert} ({inc.id})",
        "",
        "## Diagnosis",
        "",
    ]
    if d is not None:
        lines += [
            f"- **Component:** `{d.component}`",
            f"- **Mechanism:** {d.mechanism}",
            f"- **Confidence:** {d.confidence}",
            f"- **Summary:** {d.summary}",
            "",
        ]
    else:
        lines += [inc.error or "No diagnosis was recorded.", ""]

    if r and d and d.evidence_ids:
        lines += ["## Cited Evidence", ""]
        for eid in d.evidence_ids:
            entry = r.ledger.entries.get(eid)
            if entry is not None:
                snippet = entry.result.replace("\n", " ")[:240]
                lines.append(f"- **[{eid}]** `{entry.tool}` (`{entry.query}`): {snippet}")
            else:
                lines.append(f"- **[{eid}]**")
        lines.append("")

    if r and r.proposals:
        lines += ["## Actions", ""]
        for p in r.proposals:
            outcome = (
                "escalated"
                if p.escalated
                else (
                    "rolled back" if p.rolled_back else ("executed" if p.executed else p.decision)
                )
            )
            lines.append(
                f"- `{p.kind}` on `{p.target}` (tier {p.tier}): **{outcome}** — {p.reason}"
            )
            if p.command:
                lines.append(f"  - Command: `{p.command}`")
            if p.error:
                lines.append(f"  - Error: {p.error}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_draft(
    inbox_dir: str | Path,
    inc: Incident,
    *,
    applies_to: dict[str, str] | None = None,
    today: dt.date | None = None,
) -> Path:
    day = (today or dt.datetime.now(dt.UTC).date()).isoformat()
    inbox = Path(inbox_dir)
    inbox.mkdir(parents=True, exist_ok=True)
    path = inbox / f"{day}-{_slug(inc.id)}-{_slug(inc.alert)}.md"
    path.write_text(render_draft(inc, applies_to=applies_to, today=today), encoding="utf-8")
    return path
