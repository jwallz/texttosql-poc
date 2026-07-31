"""Anthropic client wrapper.

Deliberately thin, and deliberately behind an interface. Swapping to Bedrock
later means implementing complete() with AnthropicBedrock -- the message and
tool formats are identical, so nothing above this file changes.

The system prompt is sent as a cache_control block. It is ~4k tokens of
semantic layer that never changes within a session, so caching it cuts both
cost and latency substantially once you start running evals in bulk.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import anthropic

from app.config import settings


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    calls: int = 0

    def add(self, resp: Any) -> None:
        u = getattr(resp, "usage", None)
        if not u:
            return
        self.input_tokens += getattr(u, "input_tokens", 0) or 0
        self.output_tokens += getattr(u, "output_tokens", 0) or 0
        self.cache_read_tokens += getattr(u, "cache_read_input_tokens", 0) or 0
        self.calls += 1


@dataclass
class LLMClient:
    model: str = settings.model
    max_tokens: int = 2048
    temperature: float = 0.0  # deterministic-ish; evals are noisy enough already
    usage: Usage = field(default_factory=Usage)

    def __post_init__(self) -> None:
        if not settings.anthropic_api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set - copy .env.example to .env")
        self._client = anthropic.Anthropic(api_key=settings.anthropic_api_key)

    def complete(self, system: str, messages: list[dict], tools: list[dict] | None = None):
        resp = self._client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=messages,
            tools=tools or [],
        )
        self.usage.add(resp)
        return resp


# ---------------------------------------------------------------------------
# Bedrock swap, for when the SaaS needs to run inside your AWS account.
# Uncomment, pip install "anthropic[bedrock]", and point MODEL at a Bedrock
# model id such as anthropic.claude-sonnet-4-5-20250929-v1:0.
#
# @dataclass
# class BedrockClient(LLMClient):
#     region: str = "us-east-1"
#
#     def __post_init__(self) -> None:
#         from anthropic import AnthropicBedrock
#         self._client = AnthropicBedrock(aws_region=self.region)
# ---------------------------------------------------------------------------
