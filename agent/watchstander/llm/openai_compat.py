"""Any OpenAI-compatible chat endpoint over plain HTTP: local Ollama models, and the other
cloud providers in the comparison. Kept apart from the Claude client on purpose.

Cloud endpoints are refused unless the caller opts in (`allow_cloud=True`), so a typo in a base
URL fails loudly instead of spending money.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

import httpx

from .base import Stop, ToolCall, ToolSpec, Turn, Usage

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

_STOPS: dict[str, Stop] = {"stop": "end", "tool_calls": "tool", "length": "max_tokens"}


class CloudCallBlocked(RuntimeError):
    pass


class OpenAICompatModel:
    def __init__(
        self,
        model: str,
        base_url: str = "http://127.0.0.1:11434/v1",
        *,
        api_key: str | None = None,
        allow_cloud: bool = False,
        http: httpx.Client | None = None,
        request_model: str | None = None,
    ) -> None:
        self.name = model
        #: The id the endpoint expects, when it differs from our name for the model
        #: (OpenCode Go wants "glm-5.3"; we price and record it as "opencode-go/glm-5.3").
        self.request_model = request_model or model
        self.base_url = base_url.rstrip("/")
        self.local = (urlparse(self.base_url).hostname or "") in LOCAL_HOSTS
        if not self.local and not allow_cloud:
            raise CloudCallBlocked(f"{self.base_url} is not local; pass allow_cloud=True")
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.http = http or httpx.Client(timeout=300, headers=headers)

    def complete(
        self, system: str, transcript: list[dict[str, Any]], tools: list[ToolSpec], max_tokens: int
    ) -> Turn:
        body = {
            "model": self.request_model,
            "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, *to_messages(transcript)],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in tools
            ],
        }
        r = self.http.post(f"{self.base_url}/chat/completions", json=body)
        r.raise_for_status()
        data = r.json()
        choice = data["choices"][0]
        msg = choice["message"]
        calls = []
        for c in msg.get("tool_calls") or []:
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {"_unparseable": c["function"].get("arguments")}
            calls.append(ToolCall(c["id"], c["function"]["name"], args))
        u = data.get("usage") or {}
        return Turn(
            text=msg.get("content") or "",
            tool_calls=tuple(calls),
            stop="tool" if calls else _STOPS.get(choice.get("finish_reason") or "", "end"),
            usage=Usage(u.get("prompt_tokens", 0), u.get("completion_tokens", 0)),
            model=self._served_as(data.get("model")),
        )

    def _served_as(self, served: str | None) -> str:
        if not served or served == self.request_model:
            return self.name  # keep our (priced) name when the endpoint echoes its own id
        return served


def to_messages(transcript: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for e in transcript:
        if e["role"] == "user":
            out.append({"role": "user", "content": e["content"]})
        elif e["role"] == "assistant":
            m: dict[str, Any] = {"role": "assistant", "content": e["text"] or None}
            if e["tool_calls"]:
                m["tool_calls"] = [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.name, "arguments": json.dumps(c.input)},
                    }
                    for c in e["tool_calls"]
                ]
            out.append(m)
        elif e["role"] == "tool":
            out.extend(
                {"role": "tool", "tool_call_id": r["id"], "content": r["content"]}
                for r in e["results"]
            )
    return out
