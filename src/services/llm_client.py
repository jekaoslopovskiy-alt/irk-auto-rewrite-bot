"""Shared helpers for OpenAI-compatible LLM clients."""

from __future__ import annotations

from typing import Any, Optional

from openai import AsyncOpenAI


def build_async_openai_client(
    *,
    api_key: str,
    base_url: str,
    reasoning_effort: Optional[str] = None,
    **client_kwargs: Any,
) -> AsyncOpenAI:
    """Create an AsyncOpenAI client with an optional default ``reasoning_effort``.

    Some OpenAI-compatible gateways (for example etage.one) enable model reasoning
    by default, which consumes ``max_tokens`` before any visible content is emitted.
    When ``reasoning_effort`` is configured (e.g. ``"off"``), it is injected into the
    JSON body of every ``chat.completions.create`` call unless the caller sets it
    explicitly. When empty, the client behaves exactly like a regular AsyncOpenAI.
    """
    client = AsyncOpenAI(api_key=api_key, base_url=base_url, **client_kwargs)
    effort = (reasoning_effort or "").strip()
    if not effort:
        return client

    original_create = client.chat.completions.create

    async def create_with_reasoning_effort(*args: Any, **kwargs: Any) -> Any:
        if not args:
            extra_body = dict(kwargs.get("extra_body") or {})
            extra_body.setdefault("reasoning_effort", effort)
            kwargs["extra_body"] = extra_body
        return await original_create(*args, **kwargs)

    client.chat.completions.create = create_with_reasoning_effort  # type: ignore[method-assign]
    return client
