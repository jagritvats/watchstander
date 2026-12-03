"""Screenshot incidents while they happen, alongside a bench run. For every alert that starts
firing it takes Alertmanager at once (the alert is only visible there while it fires) and the
Grafana dashboard a little later, when the graphs show the symptom. Stops when STOP_FILE appears
or after --minutes.

    uv run python docs/evidence/capture_live.py --minutes 60 &
    uv run watchbench run --agent oracle --faults ...
    touch runs/capture.stop

Read-only: it queries Prometheus and loads pages, nothing else.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import httpx
from capture import ALERTMANAGER, IMG, PROM, grafana_dashboard, screenshot

OUT = IMG / "live"
STOP_FILE = Path(__file__).resolve().parents[2] / "runs" / "capture.stop"
DASHBOARD_DELAY = 75  # seconds after the page, so the graphs show the symptom


def firing() -> set[str]:
    query = 'ALERTS{alertstate="firing"}'
    r = httpx.get(f"{PROM}/api/v1/query", params={"query": query}, timeout=15)
    return {s["metric"]["alertname"] for s in r.json()["data"]["result"]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=60)
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    STOP_FILE.unlink(missing_ok=True)
    seen: dict[str, float] = {}  # alert -> first seen firing (unix s)
    dashboard_done: set[str] = set()
    log: list[dict] = []
    deadline = time.time() + args.minutes * 60
    while time.time() < deadline and not STOP_FILE.exists():
        try:
            now_firing = firing()
        except httpx.HTTPError as e:
            print(f"prometheus unreachable: {e}", flush=True)
            time.sleep(15)
            continue
        now = time.time()
        stamp = time.strftime("%H%M%S", time.localtime(now))
        for alert in sorted(now_firing - seen.keys()):
            seen[alert] = now
            out = OUT / f"{stamp}-alertmanager-{alert}.png"
            screenshot(ALERTMANAGER, out, height=700)
            log.append({"file": out.name, "alert": alert, "at": now})
            print(f"{alert} firing: {out.name}", flush=True)
        for alert, first in seen.items():
            if alert not in dashboard_done and now - first >= DASHBOARD_DELAY:
                dashboard_done.add(alert)
                out = OUT / f"{stamp}-grafana-{alert}.png"
                screenshot(grafana_dashboard(first - 600, now + 60), out)
                log.append({"file": out.name, "alert": alert, "at": now})
                print(f"{alert} dashboard: {out.name}", flush=True)
        # An alert that stops firing may page again in a later fault: let it be shot again.
        for alert in list(seen):
            if alert not in now_firing and alert in dashboard_done:
                del seen[alert]
                dashboard_done.discard(alert)
        time.sleep(15)
    (OUT / "log.json").write_text(json.dumps(log, indent=2) + "\n", encoding="utf-8")
    print(f"stopped; {len(log)} screenshots", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
