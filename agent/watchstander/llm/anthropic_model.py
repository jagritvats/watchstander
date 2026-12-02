"""Claude through the official Anthropic SDK (Messages API, manual tool loop).

A manual loop rather than the SDK tool runner because the harness has to own each step: the
budget reserves before every call, the replay cache sits between the loop and the provider, and
the same loop drives non-Claude models for the comparison.

Defaults: Claude Opus 5.5, adaptive thinking (always on for this model; depth set by `effort`),
automatic prompt caching (the system prompt and tool list are stable, so each turn re-reads the
growing prefix from cache), and server-side refusal fallbacks (`fallbacks: "default"`) so a
classifier decline on an incident query is retried on a fallback model instead of ending the run.
"""

from __future__ import annotations

from typing import Any

import anthropic

from .base import Stop, ToolCall, ToolSpec, Turn, Usage

_STOPS: dict[str, Stop] = {
    "end_turn": "end",
    "tool_use": "tool",
    "max_tokens": "max_tokens",
    "refusal": "refusal",
    "stop_sequence": "end",
}

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AnthropicModel:
    local = False

    def __init__(
        self,
        model: str = "claude-opus-5-5",
        *,
        effort: str = "medium",
        fallbacks: bool = True,
        client: anthropic.Anthropic | None = None,
    ) -> None:
        self.name = model
        self.effort = effort
        self.fallbacks = fallbacks
        self.client = client or anthropic.Anthropic()

    def complete(
        self, system: str, transcript: list[dict[str, Any]], tools: list[ToolSpec], max_tokens: int
    ) -> Turn:
        params: dict[str, Any] = {
            "model": self.name,
            "max_tokens": max_tokens,
            "system": system,
            "messages": to_messages(transcript),
            "tools": [
                {"name": t.name, "description": t.description, "input_schema": t.input_schema}
                for t in tools
            ],
            "output_config": {"effort": self.effort},
            "cache_control": {"type": "ephemeral"},
        }
        if self.fallbacks:
            response = self.client.beta.messages.create(
                **params, betas=[FALLBACK_BETA], fallbacks="default"
            )
        else:
            response = self.client.messages.create(**params)

        raw = [
            b.model_dump(mode="json", by_alias=True, exclude_none=True) for b in response.content
        ]
        text = "".join(b.text for b in response.content if b.type == "text")
        calls = tuple(
            ToolCall(b.id, b.name, dict(b.input)) for b in response.content if b.type == "tool_use"
        )
        u = response.usage
        detail = ""
        if response.stop_reason == "refusal" and getattr(response, "stop_details", None):
            detail = f"refusal: {response.stop_details.category}"
        return Turn(
            text=text,
            tool_calls=calls,
            stop=_STOPS.get(response.stop_reason or "", "end"),
            usage=Usage(
                input_tokens=u.input_tokens,
                output_tokens=u.output_tokens,
                cache_read=u.cache_read_input_tokens or 0,
                cache_write=u.cache_creation_input_tokens or 0,
            ),
            model=response.model,
            raw=raw,
            detail=detail,
        )


def to_messages(transcript: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for e in transcript:
        if e["role"] == "user":
            out.append({"role": "user", "content": e["content"]})
        elif e["role"] == "assistant":
            content = e.get("raw")
            if not content:  # a turn from another provider: rebuild plain blocks
                content = ([{"type": "text", "text": e["text"]}] if e["text"] else []) + [
                    {"type": "tool_use", "id": c.id, "name": c.name, "input": c.input}
                    for c in e["tool_calls"]
                ]
            out.append({"role": "assistant", "content": content})
        elif e["role"] == "tool":
            out.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": r["id"],
                            "content": r["content"],
                            "is_error": r["is_error"],
                        }
                        for r in e["results"]
                    ],
                }
            )
    return out
