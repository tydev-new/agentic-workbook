"""Amazon Bedrock Converse client for the multi-provider catalog.

One converse call works for Haiku 5.5, Sonnet 5, GPT-6 Luna, Amazon Ergo 1.0,
and Grok 4.7. Reasoning models count reasoning tokens toward maxTokens and
return reasoningContent blocks beside text blocks.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable

MIN_MAX_TOKENS = 2048

CATALOG = (
    "global.anthropic.claude-haiku-5-5",
    "global.anthropic.claude-sonnet-5",
    "global.openai.gpt-6-luna",
    "global.amazon.ergo-1.0",
    "global.xai.grok-4.7",
    "us.anthropic.claude-haiku-5-5",
    "us.anthropic.claude-sonnet-5",
)

REASONING_MODELS = (
    "amazon.ergo-1.0",
    "xai.grok-4.7",
)

# Ergo rejects temperature and reasoning_effort=none. Other catalog models
# also plan without temperature, matching the existing planner.
NO_TEMPERATURE = REASONING_MODELS + (
    "claude-haiku-5-5",
    "claude-sonnet-5",
    "gpt-6-luna",
)


def is_reasoning_model(model_id: str | None) -> bool:
    text = (model_id or "").lower()
    return any(token in text for token in REASONING_MODELS)


def rejects_temperature(model_id: str | None) -> bool:
    text = (model_id or "").lower()
    return any(token in text for token in NO_TEMPERATURE) or is_reasoning_model(model_id)


def planner_max_tokens(requested: int | None = None) -> int:
    raw = requested
    if raw is None:
        env = os.environ.get("PLANNER_MAX_TOKENS", str(MIN_MAX_TOKENS)).strip()
        try:
            raw = int(env)
        except ValueError:
            raw = MIN_MAX_TOKENS
    if raw < MIN_MAX_TOKENS:
        return MIN_MAX_TOKENS
    return raw


def converse_request(
    model_id: str,
    prompt: str,
    system: str,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Build a converse payload. Unsupported fields are left out."""
    payload: dict[str, Any] = {
        "modelId": model_id,
        "messages": [{"role": "user", "content": [{"text": prompt}]}],
        "system": [{"text": system}],
        "inferenceConfig": {"maxTokens": planner_max_tokens(max_tokens)},
    }
    if not rejects_temperature(model_id):
        payload["inferenceConfig"]["temperature"] = 0
    # Never send reasoning_effort, including reasoning_effort=none.
    return payload


def extract_text(response: dict[str, Any] | None) -> str:
    """Keep text blocks only. reasoningContent is ignored."""
    if not isinstance(response, dict):
        return ""
    output = response.get("output") or {}
    message = output.get("message") or {}
    chunks = []
    for block in message.get("content") or []:
        if not isinstance(block, dict):
            continue
        if "text" in block and isinstance(block.get("text"), str):
            chunks.append(block["text"])
    return "\n".join(chunks).strip()


def extract_usage(response: dict[str, Any] | None) -> dict[str, int]:
    usage = (response or {}).get("usage") or {}
    cached = usage.get("cacheReadInputTokens")
    if cached is None:
        cached = usage.get("cache_read_input_tokens") or 0
    return {
        "input_tokens": int(usage.get("inputTokens") or usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("outputTokens") or usage.get("output_tokens") or 0),
        "cached_tokens": int(cached or 0),
    }


def parse_json_object(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


class BedrockConverseClient:
    """Thin converse wrapper. Tests inject `converse_fn` and never call AWS."""

    def __init__(self, converse_fn: Callable[..., dict] | None = None, region: str | None = None):
        self._converse_fn = converse_fn
        self._region = region or os.environ.get("AWS_REGION", "us-east-1")
        self._client = None

    def converse(self, **payload) -> dict:
        if self._converse_fn is not None:
            return self._converse_fn(**payload)
        if self._client is None:
            import boto3

            self._client = boto3.client("bedrock-runtime", region_name=self._region)
        return self._client.converse(**payload)

    def complete_json(
        self,
        model_id: str,
        prompt: str,
        system: str,
        max_tokens: int | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, int], str]:
        request = converse_request(model_id, prompt, system, max_tokens)
        response = self.converse(**request)
        text = extract_text(response)
        return parse_json_object(text), extract_usage(response), text
