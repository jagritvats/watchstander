import json

import httpx
import pytest
from watchstander.budget import Budget
from watchstander.llm import build_model
from watchstander.llm.base import ToolCall, ToolSpec
from watchstander.llm.gemini_model import GeminiModel, to_contents
from watchstander.llm.replay import ReplayModel
from watchstander.loop import Investigator
from watchstander.money import PRICES, Price
from watchstander.tools.base import Tool, fence


def _mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_gemini_model_blocks_cloud_by_default(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(PermissionError, match="allow_cloud=True"):
        GeminiModel()
    # Even when a key is present in the environment, allow_cloud=False must refuse first.
    monkeypatch.setenv("GEMINI_API_KEY", "should-never-be-read")
    with pytest.raises(PermissionError, match="allow_cloud=True"):
        GeminiModel("gemini-2.5-pro")


def test_gemini_model_requires_api_key_for_live_client(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        GeminiModel("gemini-2.5-flash", allow_cloud=True)

    monkeypatch.setenv("GOOGLE_API_KEY", "google-fallback-key")
    m = GeminiModel("gemini-2.5-flash", allow_cloud=True)
    assert m.local is False
    assert m.name == "gemini-2.5-flash"


def test_build_model_blocks_gemini_by_default_and_allows_replay(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    with pytest.raises(PermissionError, match="allow_cloud=True"):
        build_model("gemini", "gemini-2.5-flash")

    replayer = build_model(
        "gemini",
        "gemini-2.5-flash",
        replay="replay",
        cache=tmp_path / "t.sqlite",
    )
    assert isinstance(replayer, ReplayModel)
    assert replayer.inner is None
    assert replayer.local is True
    assert replayer.name == "gemini-2.5-flash"

    with pytest.raises(ValueError, match=r"\(anthropic, gemini, openai-compat, opencode-go\)"):
        build_model("other", "x")


def test_gemini_pricing_entries():
    assert PRICES["gemini-2.5-pro"] == Price.of("1.25", "10", "0.3125")
    assert PRICES["gemini-2.5-flash"] == Price.of("0.30", "2.50", "0.075")
    assert PRICES["gemini-3.8-flash"] == Price.of("0.30", "2.50", "0.075")
    assert PRICES["gemini-4-argon"] == Price.of("0.50", "3.00", "0.125")


def test_gemini_sends_key_in_header_and_parses_tool_calls_and_usage():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "internal thought", "thought": True},
                                {"text": "Checking Prometheus lag."},
                                {
                                    "functionCall": {
                                        "name": "prom_query",
                                        "args": {"promql": "consumer_lag"},
                                    }
                                },
                                {
                                    "functionCall": {
                                        "id": "call-explicit",
                                        "name": "pod_logs",
                                        "args": {"target": "settlement-worker"},
                                    }
                                },
                            ],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 1500,
                    "candidatesTokenCount": 120,
                    "cachedContentTokenCount": 500,
                },
                "modelVersion": "gemini-2.5-flash",
            },
        )

    model = GeminiModel(
        "gemini-2.5-flash",
        api_key="super-secret-key",
        allow_cloud=True,
        http=_mock_client(handler),
    )
    tools = [
        ToolSpec(
            name="prom_query",
            description="Run PromQL",
            input_schema={
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {"promql": {"type": "string"}},
                "required": ["promql"],
                "additionalProperties": False,
            },
        )
    ]
    turn = model.complete(
        "Be concise.",
        [{"role": "user", "content": "PAGE: LagGrowing"}],
        tools,
        max_tokens=2048,
    )

    assert len(seen) == 1
    req = seen[0]
    assert req.url.path.endswith("/v1beta/models/gemini-2.5-flash:generateContent")
    assert "super-secret-key" not in str(req.url)
    assert req.url.params == httpx.QueryParams()
    assert req.headers["x-goog-api-key"] == "super-secret-key"

    payload = json.loads(req.content)
    assert payload["systemInstruction"] == {"parts": [{"text": "Be concise."}]}
    assert payload["generationConfig"] == {"maxOutputTokens": 2048}
    decl = payload["tools"][0]["functionDeclarations"][0]
    assert decl["name"] == "prom_query"
    assert "$schema" not in decl["parameters"]
    assert "additionalProperties" not in decl["parameters"]

    assert turn.text == "Checking Prometheus lag."
    assert turn.stop == "tool"
    assert turn.tool_calls == (
        ToolCall("g0", "prom_query", {"promql": "consumer_lag"}),
        ToolCall("call-explicit", "pod_logs", {"target": "settlement-worker"}),
    )
    assert turn.usage.input_tokens == 1000
    assert turn.usage.output_tokens == 120
    assert turn.usage.cache_read == 500
    assert turn.model == "gemini-2.5-flash"
    assert len(turn.raw) == 4  # preserves raw parts including thought block


def test_to_contents_translates_multi_turn_transcript_and_tool_results():
    raw_parts = [
        {"text": "Let me inspect.", "thought": False},
        {"functionCall": {"name": "prom_query", "args": {"promql": "lag"}}},
    ]
    transcript = [
        {"role": "user", "content": "Investigate alert"},
        {
            "role": "assistant",
            "text": "Let me inspect.",
            "tool_calls": [ToolCall("g0", "prom_query", {"promql": "lag"})],
            "raw": raw_parts,
        },
        {
            "role": "tool",
            "results": [{"id": "g0", "content": "[E1] lag=900", "is_error": False}],
        },
        # Rebuilt assistant turn (no raw parts, e.g. from another provider)
        {
            "role": "assistant",
            "text": "Checking logs.",
            "tool_calls": [ToolCall("c1", "pod_logs", {"target": "worker"})],
            "raw": None,
        },
        {
            "role": "tool",
            "results": [{"id": "c1", "content": "[E2] timeout", "is_error": True}],
        },
    ]

    contents = to_contents(transcript)
    assert contents == [
        {"role": "user", "parts": [{"text": "Investigate alert"}]},
        {"role": "model", "parts": raw_parts},
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "name": "prom_query",
                        "response": {"content": "[E1] lag=900", "is_error": False},
                    }
                }
            ],
        },
        {
            "role": "model",
            "parts": [
                {"text": "Checking logs."},
                {"functionCall": {"name": "pod_logs", "args": {"target": "worker"}}},
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "name": "pod_logs",
                        "response": {"content": "[E2] timeout", "is_error": True},
                    }
                }
            ],
        },
    ]


@pytest.mark.parametrize(
    "finish_reason,expected_stop,expect_detail",
    [
        ("STOP", "end", ""),
        ("MAX_TOKENS", "max_tokens", ""),
        ("SAFETY", "refusal", "refusal: SAFETY"),
        ("RECITATION", "refusal", "refusal: RECITATION"),
        ("PROHIBITED_CONTENT", "refusal", "refusal: PROHIBITED_CONTENT"),
        ("BLOCKLIST", "refusal", "refusal: BLOCKLIST"),
    ],
)
def test_gemini_finish_reason_mapping(finish_reason, expected_stop, expect_detail):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": "partial"}]},
                        "finishReason": finish_reason,
                    }
                ],
                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 10},
            },
        )

    model = GeminiModel("gemini-2.5-flash", allow_cloud=True, http=_mock_client(handler))
    turn = model.complete("", [{"role": "user", "content": "hi"}], [], 256)
    assert turn.stop == expected_stop
    assert turn.detail == expect_detail


def test_gemini_integrates_with_investigator_and_budget():
    responses = [
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {"functionCall": {"name": "prom_query", "args": {"promql": "lag"}}}
                        ],
                    },
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 2000,
                "candidatesTokenCount": 100,
                "cachedContentTokenCount": 1000,
            },
        },
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {
                                "functionCall": {
                                    "name": "submit_diagnosis",
                                    "args": {
                                        "component": "settlement-worker",
                                        "mechanism": "poison pill",
                                        "summary": "DLT messages piling up",
                                        "evidence_ids": ["E1"],
                                    },
                                }
                            }
                        ],
                    },
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 3000,
                "candidatesTokenCount": 100,
                "cachedContentTokenCount": 2000,
            },
        },
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [{"text": "Root cause identified."}],
                    },
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 3200,
                "candidatesTokenCount": 50,
                "cachedContentTokenCount": 2000,
            },
        },
    ]
    captured_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(request.content))
        return httpx.Response(200, json=responses.pop(0))

    model = GeminiModel(
        "gemini-2.5-flash",
        api_key="test-key",
        allow_cloud=True,
        http=_mock_client(handler),
    )
    tools = [
        Tool(
            "prom_query",
            "query metrics",
            {"promql": {"type": "string"}},
            ("promql",),
            lambda promql: "lag 900",
        )
    ]
    budget = Budget(max_micros=10**9)
    res = Investigator(model, tools, budget=budget).run("SettlementLagGrowing", {"topic": "orders"})

    assert res.diagnosis is not None
    assert res.diagnosis.component == "settlement-worker"
    assert res.diagnosis.evidence_ids == ("E1",)
    assert res.turns == 3
    assert res.stopped_by == "done"
    assert res.cost_micros > 0
    assert budget.spent_micros == res.cost_micros
    # Verify exact micro-dollar billing for gemini-2.5-flash ($0.30 in / $2.50 out / $0.075 cache):
    # Turn 1: 1000 in (300) + 100 out (250) + 1000 cache (75) = 625
    # Turn 2: 1000 in (300) + 100 out (250) + 2000 cache (150) = 700
    # Turn 3: 1200 in (360) + 50 out (125) + 2000 cache (150) = 635
    assert res.cost_micros == 625 + 700 + 635

    # Verify second request included functionResponse mapped to prom_query
    second_contents = captured_bodies[1]["contents"]
    assert second_contents[2] == {
        "role": "user",
        "parts": [
            {
                "functionResponse": {
                    "name": "prom_query",
                    "response": {
                        "content": fence("E1", "prom_query", "lag 900"),
                        "is_error": False,
                    },
                }
            }
        ],
    }
