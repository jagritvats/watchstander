"""Capture evidence from the running stack: incident windows from Prometheus' alert history,
then headless-browser screenshots of Grafana, Alertmanager and a cross-service trace, framed on
those windows. Writes docs/evidence/img/*.png and docs/evidence/manifest.json.

    uv run python docs/evidence/capture.py --hours 6
    uv run python docs/evidence/capture.py --only incidents    # just print the windows

Nothing here writes to the cluster; it only reads Prometheus/Tempo and loads pages.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import httpx

HERE = Path(__file__).resolve().parent
IMG = HERE / "img"
PROM = os.environ.get("WATCHSTANDER_PROMETHEUS", "http://127.0.0.1:30900")
TEMPO = os.environ.get("WATCHSTANDER_TEMPO", "http://127.0.0.1:30200")
GRAFANA = os.environ.get("GRAFANA_URL", "http://127.0.0.1:30300")
ALERTMANAGER = os.environ.get("ALERTMANAGER_URL", "http://127.0.0.1:30930")
EDGE = os.environ.get("BROWSER", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
STEP = 15  # seconds, matches the scrape interval


@dataclass
class Incident:
    alert: str
    start: float  # unix seconds
    end: float

    @property
    def minutes(self) -> float:
        return round((self.end - self.start) / 60, 1)


@dataclass
class Shot:
    file: str
    what: str
    url: str
    window_utc: list[str] | None
    captured_utc: str


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def incidents(hours: float) -> list[Incident]:
    """Contiguous firing windows per alert name, from the ALERTS series."""
    end = time.time()
    r = httpx.get(
        f"{PROM}/api/v1/query_range",
        params={
            "query": 'max by (alertname) (ALERTS{alertstate="firing", severity="page"})',
            "start": end - hours * 3600,
            "end": end,
            "step": STEP,
        },
        timeout=30,
    )
    r.raise_for_status()
    found: list[Incident] = []
    for series in r.json()["data"]["result"]:
        name = series["metric"]["alertname"]
        times = [float(t) for t, _ in series["values"]]
        start = prev = times[0]
        for t in times[1:]:
            if t - prev > 2 * STEP:  # a gap: the previous window closed
                found.append(Incident(name, start, prev))
                start = t
            prev = t
        found.append(Incident(name, start, prev))
    return sorted(found, key=lambda i: i.start)


def screenshot(url: str, out: Path, width: int = 1800, height: int = 900) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    # The browser path comes from this machine's env; the arguments are fixed.
    subprocess.run(  # noqa: S603
        [
            EDGE,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            f"--window-size={width},{height}",
            "--virtual-time-budget=25000",
            f"--screenshot={out}",
            url,
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )


def grafana_dashboard(start: float, end: float) -> str:
    return (
        f"{GRAFANA}/d/shop-overview/shop-overview?orgId=1&kiosk&theme=dark"
        f"&from={int(start * 1000)}&to={int(end * 1000)}"
    )


def cross_service_trace() -> str | None:
    q = (
        '{ resource.service.name="ledger-service" } && '
        '{ resource.service.name="settlement-worker" } && '
        '{ resource.service.name="pricing-api" }'
    )
    r = httpx.get(f"{TEMPO}/api/search", params={"q": q, "limit": 1}, timeout=30)
    traces = r.json().get("traces", []) if r.status_code == 200 else []
    return traces[0]["traceID"] if traces else None


def grafana_trace(trace_id: str) -> str:
    panes = {
        "t": {
            "datasource": "tempo",
            "queries": [{"refId": "A", "queryType": "traceql", "query": trace_id}],
            "range": {"from": "now-1h", "to": "now"},
        }
    }
    query = quote(json.dumps(panes))
    return f"{GRAFANA}/explore?orgId=1&kiosk&theme=dark&schemaVersion=1&panes={query}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=6)
    ap.add_argument("--only", choices=["incidents", "all"], default="all")
    ap.add_argument("--pad-min", type=float, default=8, help="minutes shown around an incident")
    args = ap.parse_args()

    found = incidents(args.hours)
    for i in found:
        print(f"{iso(i.start)}  {i.minutes:>5} min  {i.alert}")
    if args.only == "incidents":
        return 0

    shots: list[Shot] = []
    now = lambda: iso(time.time())  # noqa: E731
    pad = args.pad_min * 60

    # One dashboard shot per alert name: its longest window, padded on both sides.
    longest: dict[str, Incident] = {}
    for i in found:
        if i.alert not in longest or i.minutes > longest[i.alert].minutes:
            longest[i.alert] = i
    for name, i in sorted(longest.items()):
        url = grafana_dashboard(i.start - pad, i.end + pad)
        out = IMG / f"grafana-{name}.png"
        screenshot(url, out)
        shots.append(
            Shot(out.name, f"Shop overview around {name}", url, [iso(i.start), iso(i.end)], now())
        )
        print("captured", out.name)

    if found:
        url = grafana_dashboard(found[0].start - pad, found[-1].end + pad)
        screenshot(url, IMG / "grafana-whole-run.png")
        shots.append(
            Shot(
                "grafana-whole-run.png",
                "Shop overview across every incident in the window",
                url,
                [iso(found[0].start), iso(found[-1].end)],
                now(),
            )
        )

    trace_id = cross_service_trace()
    if trace_id:
        url = grafana_trace(trace_id)
        screenshot(url, IMG / "trace-ledger-kafka-settlement-pricing.png", height=1000)
        shots.append(
            Shot(
                "trace-ledger-kafka-settlement-pricing.png",
                f"One order as one trace across ledger, Kafka, settlement and pricing ({trace_id})",
                url,
                None,
                now(),
            )
        )

    url = f"{ALERTMANAGER}/#/alerts"
    screenshot(url, IMG / "alertmanager.png", height=700)
    shots.append(Shot("alertmanager.png", "Alertmanager at capture time", url, None, now()))

    manifest = {
        "captured_utc": now(),
        "incidents": [
            asdict(i) | {"start_utc": iso(i.start), "end_utc": iso(i.end)} for i in found
        ],
        "shots": [asdict(s) for s in shots],
    }
    (HERE / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"{len(shots)} shots, manifest written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
