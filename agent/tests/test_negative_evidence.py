"""Negative evidence: an empty result only counts if its source was collecting.

"No errors in the last 15 minutes" from a target that is no longer scraped, or from log streams
that stopped arriving, looks exactly like a healthy system. These tests pin down that an empty
PromQL or LogQL result says which it was, that the ledger marks the unverified kind, and that a
diagnosis or a proposal cannot rest on such results (or on failed queries) alone."""

import httpx
from watchstander.ledger import Entry, Ledger
from watchstander.llm.base import ToolCall
from watchstander.tools.base import Observation, Tool, ToolBox
from watchstander.tools.kube import Kube
from watchstander.tools.signals import (
    Signals,
    check_query_namespaces,
    source_selectors,
    stream_selector,
)

ERRORS_5XX = (
    'sum(rate(http_server_requests_seconds_count{namespace="shop",'
    'application="ledger-service",uri="/orders",status=~"5.."}[2m]))'
)
LEDGER_SOURCE = 'http_server_requests_seconds_count{namespace="shop",application="ledger-service"}'


def vector(*values):
    return {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [{"metric": {}, "value": [0, str(v)]} for v in values],
        },
    }


class FakeProm:
    """Answers the original query empty, and coverage probes from `live` / `history`:
    how many series of a source exist now, and how many existed over the lookback."""

    def __init__(self, live=0, history=0, fail_probes=False):
        self.live, self.history, self.fail_probes = live, history, fail_probes
        self.queries: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        q = req.url.params.get("query", "")
        self.queries.append(q)
        if q.startswith("count(last_over_time("):
            return httpx.Response(200, json=vector(self.history) if self.history else vector())
        if q.startswith("count("):
            if self.fail_probes:
                return httpx.Response(503, text="prometheus overloaded")
            return httpx.Response(200, json=vector(self.live) if self.live else vector())
        if req.url.path.endswith("query_range"):
            return httpx.Response(200, json={"data": {"resultType": "matrix", "result": []}})
        return httpx.Response(200, json=vector())


def signals(handler, **kw) -> Signals:
    return Signals(
        prometheus="http://prom.test",
        loki="http://loki.test",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=lambda: 1_000_000.0,
        **kw,
    )


# ---- what to probe ------------------------------------------------------------------------


def test_the_probe_keeps_source_labels_and_drops_filters():
    assert source_selectors(ERRORS_5XX) == [LEDGER_SOURCE]
    assert source_selectors('sum(kafka_consumergroup_lag{topic="orders.placed"}) > 200') == [
        'kafka_consumergroup_lag{topic="orders.placed"}'
    ]
    assert source_selectors("sum(up) by (job)") == ["up"]
    a_over_b = "sum(rate(a_total{job='x'}[1m])) / sum(rate(b_total[1m]))"
    assert source_selectors(a_over_b) == ["a_total{job='x'}", "b_total"]
    # a regex namespace matcher is kept as it is: it is what the namespace guard checked
    assert source_selectors('up{namespace=~"shop|pay",job!="x"}') == ['up{namespace=~"shop|pay"}']


def test_the_stream_selector_is_the_first_braces_quotes_respected():
    assert stream_selector('{service_name="ledger-service"} |= "ERROR"') == (
        '{service_name="ledger-service"}'
    )
    assert stream_selector('{app="a}b", namespace="shop"} |= "x"') == (
        '{app="a}b", namespace="shop"}'
    )
    assert stream_selector('"no selector"') is None


# ---- PromQL ---------------------------------------------------------------------------------


def test_an_empty_result_from_a_source_that_is_scraping_is_a_finding():
    prom = FakeProm(live=6)
    out = signals(prom).prom_query(ERRORS_5XX)
    assert isinstance(out, Observation) and not out.unverified
    assert out.startswith("no series (empty result)")
    assert "being scraped" in out and f"{LEDGER_SOURCE}: 6 series now" in out
    assert prom.queries[1] == f"count({LEDGER_SOURCE})"


def test_an_empty_result_from_a_dropped_scrape_is_marked_unverified():
    out = signals(FakeProm(live=0, history=6)).prom_query(ERRORS_5XX)
    assert out.unverified
    assert "UNVERIFIED" in out and "had 6 in the last 60m" in out
    assert "no longer scraped" in out and "proves nothing" in out


def test_an_empty_result_for_a_metric_never_collected_is_unverified():
    out = signals(FakeProm()).prom_query('nope_total{namespace="shop"}')
    assert out.unverified and "no series in the last 60m" in out and "prom_metrics" in out


def test_a_range_query_probes_at_least_its_own_window():
    prom = FakeProm(history=3)
    out = signals(prom).prom_range(ERRORS_5XX, minutes=120)
    assert out.unverified and "in the last 120m" in out
    assert any("[120m]" in q for q in prom.queries)


def test_a_probe_that_fails_leaves_the_result_unverified():
    out = signals(FakeProm(fail_probes=True)).prom_query(ERRORS_5XX)
    assert out.unverified and "could not check" in out


def test_an_expression_with_no_series_is_unverified():
    out = signals(FakeProm()).prom_query("vector(1) > 2")
    assert out.unverified and "names no series" in out


def test_probes_stay_inside_the_namespace_guard():
    prom = FakeProm(history=2)
    sig = signals(prom, allowed_namespaces=("shop",))
    out = sig.prom_query(ERRORS_5XX)
    assert out.unverified
    assert len(prom.queries) == 3
    for q in prom.queries:
        check_query_namespaces(q, ("shop",))  # raises if a probe left the namespace


def test_a_non_empty_result_is_not_probed():
    seen = []

    def handler(req):
        seen.append(req.url.params["query"])
        return httpx.Response(200, json=vector(3))

    out = signals(handler).prom_query(ERRORS_5XX)
    assert not getattr(out, "unverified", False) and seen == [ERRORS_5XX]


# ---- LogQL ----------------------------------------------------------------------------------


class FakeLoki:
    def __init__(self, counts: dict[int, int]):
        self.counts = counts  # minutes -> lines ingested in that window
        self.probes: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("query_range"):
            return httpx.Response(200, json={"data": {"resultType": "streams", "result": []}})
        q = req.url.params["query"]
        self.probes.append(q)
        minutes = int(q.rsplit("[", 1)[1].split("m]")[0])
        n = self.counts.get(minutes, 0)
        return httpx.Response(200, json=vector(n) if n else vector())


LOGQL = '{service_name="ledger-service", namespace="shop"} |= "ERROR"'


def test_no_matching_lines_from_streams_that_are_ingesting_is_a_finding():
    loki = FakeLoki({15: 420})
    out = signals(loki).logs(LOGQL)
    assert not out.unverified and "ingested 420 lines in the last 15m" in out
    assert loki.probes == [
        'sum(count_over_time({service_name="ledger-service", namespace="shop"}[15m]))'
    ]


def test_no_lines_from_streams_that_went_silent_is_unverified():
    out = signals(FakeLoki({15: 0, 60: 900})).logs(LOGQL)
    assert out.unverified and "900 in the last 60m" in out and "stopped arriving" in out


def test_no_lines_from_streams_that_never_arrived_is_unverified():
    out = signals(FakeLoki({})).logs(LOGQL, minutes=90)
    assert out.unverified and "no lines in the last 90m" in out and "log_labels" in out


def test_a_loki_probe_that_fails_is_unverified():
    def handler(req):
        if req.url.path.endswith("query_range"):
            return httpx.Response(200, json={"data": {"result": []}})
        return httpx.Response(500, text="ingester down")

    out = signals(handler).logs(LOGQL)
    assert out.unverified and "could not check" in out


def test_an_empty_grep_over_no_pod_output_is_unverified():
    empty = Kube(run=lambda cmd: (0, "", "")).pod_logs("deployment/ledger-service", grep="error")
    assert empty.unverified and "no log lines at all" in empty
    quiet = Kube(run=lambda cmd: (0, "ok\nok", "")).pod_logs(
        "deployment/ledger-service", grep="error"
    )
    assert not getattr(quiet, "unverified", False) and "2 lines read" in quiet


# ---- the ledger -----------------------------------------------------------------------------


def test_the_ledger_marks_unverified_entries_and_old_consumers_still_work():
    box = ToolBox(
        [
            Tool(
                "prom_query",
                "",
                {"promql": {"type": "string"}},
                ("promql",),
                signals(FakeProm(history=4)).prom_query,
            )
        ],
        Ledger(),
    )
    out = box.call(ToolCall("1", "prom_query", {"promql": ERRORS_5XX}))
    e = box.ledger.entries[out.evidence_id]
    assert e.unverified and not e.error and e.proves_nothing
    assert "UNVERIFIED" in e.result
    # positional construction, as older code does, still works and defaults to verified
    assert not Entry("E1", "t", "q", "r", False).unverified


def test_only_weak_is_empty_when_any_cited_entry_shows_something():
    led = Ledger()
    led.record("prom_query", "a", "x", error=True)
    led.record("logs", "b", "no log lines matched", unverified=True)
    led.record("prom_query", "c", "lag 900")
    assert [e.id for e in led.only_weak(["E1", "E2"])] == ["E1", "E2"]
    assert led.only_weak(["E1", "E3"]) == []
    assert led.only_weak([]) == []
