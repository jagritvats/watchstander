"""Google Gemini over the REST API (`generateContent`) using plain `httpx`.

Opt-in and budget-safe by default: constructing `GeminiModel` without `allow_cloud=True` raises
`PermissionError` before reading environment variables or opening any HTTP client. The API key is
sent in the `x-goog-api-key` request header, never in the URL query string.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from .base import Stop, ToolCall, ToolSpec, Turn, Usage

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

_STOPS: dict[str, Stop] = {
    "STOP": "end",
    "MAX_TOKENS": "max_tokens",
}

_REFUSAL_REASONS = frozenset({"SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST"})

_UNSUPPORTED_SCHEMA_KEYS = frozenset({"$schema", "$id", "$defs", "additionalProperties"})


class GeminiModel:
    local = False

    def __init__(
        self,
        model: str = "gemini-2.5-flash",
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        allow_cloud: bool = False,
        http: httpx.Client | None = None,
    ) -> None:
        if not allow_cloud:
            raise PermissionError("Gemini calls cost money; pass allow_cloud=True (--allow-cloud)")
        self.name = model
        self.base_url = base_url.rstrip("/")
        key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if http is None and not key:
            raise ValueError("GEMINI_API_KEY (or GOOGLE_API_KEY) is required for live Gemini calls")
        self._api_key = key
        self.http = http or httpx.Client(timeout=300)

    def complete(
        self, system: str, transcript: list[dict[str, Any]], tools: list[ToolSpec], max_tokens: int
    ) -> Turn:
        body: dict[str, Any] = {
            "contents": to_contents(transcript),
            "generationConfig": {"maxOutputTokens": max_tokens},
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": _clean_schema(t.input_schema),
                        }
                        for t in tools
                    ]
                }
            ]
        headers = {"x-goog-api-key": self._api_key} if self._api_key else {}
        model_id = self.name.removeprefix("models/")
        r = self.http.post(
            f"{self.base_url}/models/{model_id}:generateContent",
            json=body,
            headers=headers,
        )
        r.raise_for_status()
        return _parse_response(r.json(), default_model=self.name)


def _clean_schema(obj: Any) -> Any:
    """Drop JSON Schema keywords rejected by Gemini's OpenAPI subset without touching prop names."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k in _UNSUPPORTED_SCHEMA_KEYS:
                continue
            if k == "properties" and isinstance(v, dict):
                out[k] = {prop: _clean_schema(schema) for prop, schema in v.items()}
            else:
                out[k] = _clean_schema(v)
        return out
    if isinstance(obj, list):
        return [_clean_schema(v) for v in obj]
    return obj


def _parse_response(data: dict[str, Any], *, default_model: str) -> Turn:
    u = data.get("usageMetadata") or {}
    cached = int(u.get("cachedContentTokenCount") or 0)
    prompt_tokens = int(u.get("promptTokenCount") or 0)
    usage = Usage(
        input_tokens=max(0, prompt_tokens - cached),
        output_tokens=int(u.get("candidatesTokenCount") or 0),
        cache_read=cached,
    )
    model = data.get("modelVersion") or default_model
    candidates = data.get("candidates") or []
    if not candidates:
        block = (data.get("promptFeedback") or {}).get("blockReason")
        if block:
            return Turn("", (), "refusal", usage, model, raw=[], detail=f"refusal: {block}")
        return Turn("", (), "error", usage, model, raw=[], detail="empty candidates")

    candidate = candidates[0]
    parts: list[dict[str, Any]] = list((candidate.get("content") or {}).get("parts") or [])
    text_chunks: list[str] = []
    calls: list[ToolCall] = []
    for part in parts:
        if "text" in part and not part.get("thought"):
            text_chunks.append(str(part["text"]))
        elif "functionCall" in part:
            fc = part["functionCall"]
            call_id = fc.get("id") or f"g{len(calls)}"
            args = dict(fc.get("args") or {})
            calls.append(ToolCall(call_id, fc["name"], args))

    finish_reason = candidate.get("finishReason") or ""
    detail = ""
    if finish_reason in _REFUSAL_REASONS:
        stop: Stop = "refusal"
        detail = f"refusal: {finish_reason}"
    elif calls:
        stop = "tool"
    else:
        stop = _STOPS.get(finish_reason, "end")

    return Turn(
        text="".join(text_chunks),
        tool_calls=tuple(calls),
        stop=stop,
        usage=usage,
        model=model,
        raw=parts,
        detail=detail,
    )


def to_contents(transcript: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Translate the provider-neutral transcript into Gemini `contents`."""
    out: list[dict[str, Any]] = []
    call_names: dict[str, str] = {}
    for e in transcript:
        role = e["role"]
        if role == "user":
            out.append({"role": "user", "parts": [{"text": e["content"]}]})
        elif role == "assistant":
            for c in e.get("tool_calls") or ():
                call_names[c.id] = c.name
            parts = e.get("raw")
            if not parts:
                parts = []
                if e.get("text"):
                    parts.append({"text": e["text"]})
                for c in e.get("tool_calls") or ():
                    parts.append({"functionCall": {"name": c.name, "args": c.input}})
                if not parts:
                    parts = [{"text": ""}]
            out.append({"role": "model", "parts": parts})
        elif role == "tool":
            parts = [
                {
                    "functionResponse": {
                        "name": call_names.get(r["id"], r.get("name") or r["id"]),
                        "response": {
                            "content": r["content"],
                            "is_error": bool(r.get("is_error", False)),
                        },
                    }
                }
                for r in e["results"]
            ]
            out.append({"role": "user", "parts": parts})
    return out
