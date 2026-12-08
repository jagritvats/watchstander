import httpx
import pytest
from watchstander.llm.anthropic_model import to_messages
from watchstander.llm.base import ToolCall
from watchstander.tools import read_tools
from watchstander.tools.kube import Kube
from watchstander.tools.signals import Signals


class FakeKubectl:
    def __init__(self, outputs: dict[str, str]):
        self.outputs = outputs
        self.calls: list[list[str]] = []

    def __call__(self, args):
        self.calls.append(args)
        key = " ".join(args[5:])  # after: kubectl --context c -n ns
        for k, v in self.outputs.items():
            if key.startswith(k):
                return 0, v, ""
        return 1, "", f"unexpected {key}"


def test_kubectl_is_pinned_to_context_and_namespace_and_rejects_flag_smuggling():
    fake = FakeKubectl({"get pods": "NAME READY\nledger 1/1"})
    k = Kube(run=fake)
    assert "ledger" in k.get("pods")
    assert fake.calls[0][:5] == ["kubectl", "--context", "k3d-watchstander", "-n", "shop"]
    for bad in ("--all-namespaces", "a b", "../x", "-o=json"):
        with pytest.raises(ValueError):
            k.get("pods", bad)


def test_secrets_are_not_a_readable_kind():
    k = Kube(run=FakeKubectl({}))
    with pytest.raises(ValueError):
        k.get("secrets")
    with pytest.raises(ValueError):
        k.describe("secrets", "shop-ops")


def test_no_tool_can_reach_a_fault_panel_or_run_arbitrary_commands():
    names = {t.name for t in read_tools(Signals(), Kube(run=FakeKubectl({})))}
    assert not any("fault" in n or "exec" in n or "shell" in n for n in names)


def test_deploy_history_diffs_the_last_two_revisions():
    fake = FakeKubectl(
        {
            "rollout history deployment/settlement-worker --revision=1": "rev1\nPod Template:\n "
            " Env:\n    PRICING_URL: http://pricing-api:8000",
            "rollout history deployment/settlement-worker --revision=2": "rev2\nPod Template:\n "
            " Env:\n    PRICING_URL: http://pricing-ap:8000",
            "rollout history deployment/settlement-worker": "REVISION  CHANGE-CAUSE\n1         "
            "<none>\n2         <none>",
        }
    )
    out = Kube(run=fake).deploy_history("settlement-worker")
    assert "-    PRICING_URL: http://pricing-api:8000" in out
    assert "+    PRICING_URL: http://pricing-ap:8000" in out


def test_pod_logs_grep_filters_lines():
    fake = FakeKubectl({"logs deployment/settlement-worker": "ok\nERROR dead-lettered\nok"})
    out = Kube(run=fake).pod_logs("deployment/settlement-worker", grep="error")
    assert out == "ERROR dead-lettered"


def _signals(handler) -> Signals:
    return Signals(
        http=httpx.Client(transport=httpx.MockTransport(handler)), clock=lambda: 1_000_000.0
    )


def test_prom_query_sorts_and_drops_noise_labels():
    def handler(req):
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "resultType": "vector",
                    "result": [
                        {
                            "metric": {
                                "__name__": "lag",
                                "topic": "a",
                                "instance": "10.0.0.1:9308",
                            },
                            "value": [0, "3"],
                        },
                        {
                            "metric": {
                                "__name__": "lag",
                                "topic": "b",
                                "instance": "10.0.0.1:9308",
                            },
                            "value": [0, "950.5"],
                        },
                    ],
                },
            },
        )

    out = _signals(handler).prom_query("lag")
    assert out.splitlines() == ['lag{topic="b"} 950.5', 'lag{topic="a"} 3']


def test_prom_range_summarises_each_series():
    def handler(req):
        assert req.url.params["step"] == "60"
        return httpx.Response(
            200,
            json={
                "data": {
                    "resultType": "matrix",
                    "result": [
                        {
                            "metric": {"group": "settlement"},
                            "values": [[0, "10"], [60, "5"], [120, "400"]],
                        }
                    ],
                }
            },
        )

    out = _signals(handler).prom_range("lag", minutes=2)
    assert '{group="settlement"} 10 5 400 400 (3 points)' in out


def test_http_errors_surface_as_messages_not_crashes():
    out = _signals(lambda req: httpx.Response(400, text="parse error at char 3")).prom_query
    with pytest.raises(RuntimeError, match="HTTP 400: parse error"):
        out("rate(")


def test_trace_summary_orders_spans_and_marks_errors():
    def handler(req):
        return httpx.Response(
            200,
            json={
                "batches": [
                    {
                        "resource": {
                            "attributes": [
                                {"key": "service.name", "value": {"stringValue": "ledger-service"}}
                            ]
                        },
                        "scopeSpans": [
                            {
                                "spans": [
                                    {
                                        "name": "POST /orders",
                                        "startTimeUnixNano": "1000000000",
                                        "endTimeUnixNano": "1900000000",
                                        "status": {"code": "STATUS_CODE_ERROR"},
                                    },
                                    {
                                        "name": "orders.placed publish",
                                        "startTimeUnixNano": "1500000000",
                                        "endTimeUnixNano": "1510000000",
                                    },
                                ]
                            }
                        ],
                    }
                ]
            },
        )

    lines = _signals(handler).trace("0af7651916cd43dd8448eb211c80319c").splitlines()
    assert lines[0] == "+0ms ledger-service POST /orders 900.0ms ERROR"
    assert lines[1].startswith("+500ms ledger-service orders.placed publish")


def test_transcript_converts_to_claude_messages_with_raw_blocks_kept():
    raw = [
        {"type": "thinking", "thinking": "", "signature": "sig"},
        {"type": "tool_use", "id": "t1", "name": "x", "input": {}},
    ]
    msgs = to_messages(
        [
            {"role": "user", "content": "page"},
            {"role": "assistant", "text": "", "tool_calls": [ToolCall("t1", "x", {})], "raw": raw},
            {"role": "tool", "results": [{"id": "t1", "content": "[E1] ok", "is_error": False}]},
            {
                "role": "assistant",
                "text": "hi",
                "tool_calls": [ToolCall("t2", "y", {"a": 1})],
                "raw": None,
            },
        ]
    )
    assert msgs[1]["content"] is raw
    assert msgs[2]["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "t1",
        "content": "[E1] ok",
        "is_error": False,
    }
    assert msgs[3]["content"][1] == {"type": "tool_use", "id": "t2", "name": "y", "input": {"a": 1}}


def test_a_trace_id_cannot_steer_the_tempo_url():
    import pytest
    from watchstander.tools.signals import Signals

    s = Signals(tempo="http://tempo.test")
    for bad in ["../../status/config", "abc?limit=1", "0123456789abcdef/../x", "xyz"]:
        with pytest.raises(ValueError, match="not a trace id"):
            s.trace(bad)
