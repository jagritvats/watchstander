"""Model construction. Imports are lazy so replay-only runs (CI) need no provider SDK or key."""

from __future__ import annotations

from pathlib import Path

from .base import ChatModel
from .replay import Mode, ReplayModel, TurnCache

#: OpenCode Go's OpenAI-compatible (chat-completions) endpoint and the variable holding its key,
#: as listed for the `opencode-go` provider in the opencode CLI's bundled model catalog.
OPENCODE_GO_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
OPENCODE_GO_KEY_ENV = "OPENCODE_API_KEY"
OPENCODE_GO_PREFIX = "opencode-go/"


def build_model(
    provider: str,
    model: str,
    *,
    replay: Mode = "auto",
    cache: Path | None = None,
    base_url: str | None = None,
    effort: str = "medium",
    allow_cloud: bool = False,
) -> ChatModel:
    inner: ChatModel | None = None
    if provider == "opencode-go":
        # One name for pricing, records and the replay cache: "opencode-go/<id>".
        model = OPENCODE_GO_PREFIX + model.removeprefix(OPENCODE_GO_PREFIX)
    if replay != "replay":
        if provider == "anthropic":
            if not allow_cloud:
                raise PermissionError(
                    "Claude calls cost money; pass allow_cloud=True (--allow-cloud)"
                )
            from .anthropic_model import AnthropicModel

            inner = AnthropicModel(model, effort=effort)
        elif provider == "gemini":
            if not allow_cloud:
                raise PermissionError(
                    "Gemini calls cost money; pass allow_cloud=True (--allow-cloud)"
                )
            from .gemini_model import GeminiModel

            if base_url is not None:
                inner = GeminiModel(model, base_url=base_url, allow_cloud=True)
            else:
                inner = GeminiModel(model, allow_cloud=True)
        elif provider == "openai-compat":
            import os

            from .openai_compat import OpenAICompatModel

            inner = OpenAICompatModel(
                model,
                base_url or "http://127.0.0.1:11434/v1",
                api_key=os.environ.get("OPENAI_COMPAT_API_KEY"),
                allow_cloud=allow_cloud,
            )
        elif provider == "opencode-go":
            if not allow_cloud:
                raise PermissionError(
                    "OpenCode Go calls use your subscription; pass allow_cloud=True (--allow-cloud)"
                )
            import os

            from .openai_compat import OpenAICompatModel

            key = os.environ.get(OPENCODE_GO_KEY_ENV)
            if not key:
                raise PermissionError(f"OpenCode Go needs an API key in ${OPENCODE_GO_KEY_ENV}")
            inner = OpenAICompatModel(
                model,
                base_url or OPENCODE_GO_BASE_URL,
                api_key=key,
                allow_cloud=True,
                request_model=model.removeprefix(OPENCODE_GO_PREFIX),
            )
        else:
            raise ValueError(
                f"unknown provider {provider!r} (anthropic, gemini, openai-compat, opencode-go)"
            )
    if cache is None:
        if inner is None:
            raise ValueError("replay mode needs a cache file")
        return inner
    return ReplayModel(inner, TurnCache(cache), replay, name=model)
