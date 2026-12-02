import json

import httpx
import pytest
from watchstander.budget import Budget
from watchstander.llm import OPENCODE_GO_BASE_URL, build_model
from watchstander.llm.base import ScriptedModel, Turn, Usage, price_for
from watchstander.llm.openai_compat import OpenAICompatModel
from watchstander.llm.replay import ReplayModel
from watchstander.loop import Investigator
from watchstander.money import FREE, is_subscription

FAKE_KEY = "test-not-a-real-key"


def _reply(model: str = "glm-5.3") -> dict:
    return {
        "model": model,
        "choices": [
            {"message": {"content": "all clear", "tool_calls": None}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 80},
    }


def test_opencode_go_is_refused_without_allow_cloud(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", FAKE_KEY)
    with pytest.raises(PermissionError, match="allow_cloud=True"):
        build_model("opencode-go", "glm-5.3", replay="auto", cache=tmp_path / "t.sqlite")


def test_opencode_go_needs_the_key_in_the_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    with pytest.raises(PermissionError, match="OPENCODE_API_KEY"):
        build_model("opencode-go", "glm-5.3", cache=tmp_path / "t.sqlite", allow_cloud=True)


def test_opencode_go_builds_the_right_client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", FAKE_KEY)
    for given in ("glm-5.3", "opencode-go/glm-5.3"):
        m = build_model("opencode-go", given, cache=tmp_path / "t.sqlite", allow_cloud=True)
        assert isinstance(m, ReplayModel) and m.name == "opencode-go/glm-5.3"
        inner = m.inner
        assert isinstance(inner, OpenAICompatModel)
        assert inner.base_url == OPENCODE_GO_BASE_URL
        assert inner.request_model == "glm-5.3"
        assert inner.local is False
        assert inner.http.headers["Authorization"] == f"Bearer {FAKE_KEY}"


def test_opencode_go_replay_needs_no_key_and_no_cloud_flag(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    m = build_model("opencode-go", "kimi-k3", replay="replay", cache=tmp_path / "t.sqlite")
    assert isinstance(m, ReplayModel) and m.inner is None
    assert m.name == "opencode-go/kimi-k3"


def test_request_uses_the_endpoint_model_id_and_reports_our_name():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_reply())

    m = OpenAICompatModel(
        "opencode-go/glm-5.3",
        OPENCODE_GO_BASE_URL,
        allow_cloud=True,
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        request_model="glm-5.3",
    )
    turn = m.complete("sys", [{"role": "user", "content": "page"}], [], 256)
    assert str(seen[0].url) == f"{OPENCODE_GO_BASE_URL}/chat/completions"
    assert json.loads(seen[0].content)["model"] == "glm-5.3"
    assert turn.model == "opencode-go/glm-5.3"  # priced as a subscription model
    assert turn.usage.input_tokens == 1200 and turn.usage.output_tokens == 80


def test_a_different_served_model_is_reported_as_served():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_reply(model="glm-5.3-fallback"))

    m = OpenAICompatModel(
        "opencode-go/glm-5.3",
        OPENCODE_GO_BASE_URL,
        allow_cloud=True,
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        request_model="glm-5.3",
    )
    assert m.complete("s", [{"role": "user", "content": "p"}], [], 64).model == "glm-5.3-fallback"


def test_subscription_models_price_at_zero_but_other_unpriced_cloud_models_are_refused():
    assert is_subscription("opencode-go/deepseek-v4-pro")
    assert not is_subscription("deepseek-v4-pro")
    assert price_for("opencode-go/deepseek-v4-pro", local=False) == FREE
    with pytest.raises(ValueError, match="no price known"):
        price_for("deepseek-v4-pro", local=False)


def test_investigation_on_opencode_go_spends_zero_but_counts_tokens():
    model = ScriptedModel(
        [
            Turn("x", (), "end", Usage(1000, 100), "opencode-go/glm-5.3"),
            Turn("", (), "end", Usage(10, 1), "opencode-go/glm-5.3"),
        ],
        name="opencode-go/glm-5.3",
        local=False,
    )
    r = Investigator(model, [], budget=Budget(max_micros=1)).run("A", {})
    assert r.cost_micros == 0
    assert r.input_tokens >= 1000 and r.output_tokens >= 100
