"""One interface over Gemini, Ollama or any LiteLLM model, with retry and automatic fallback.

Switching models is a config change:  LLM_MODEL=gemini/...  or  LLM_MODEL=ollama/...
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from oncall.retry import call_with_retry


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMReply:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0


# backend(messages, tools, model, timeout) -> LLMReply   (tests inject a scripted one)
Backend = Callable[[list, "list | None", str, float], LLMReply]


def litellm_backend(messages: list, tools: list | None, model: str, timeout: float) -> LLMReply:
    import litellm  # imported lazily so the rest of the system works without it installed

    kwargs: dict[str, Any] = {"model": model, "messages": messages, "timeout": timeout, "temperature": 0.1}
    if tools:
        kwargs["tools"] = tools
    resp = litellm.completion(**kwargs)
    msg = resp.choices[0].message
    calls = []
    for i, tc in enumerate(getattr(msg, "tool_calls", None) or []):
        raw = tc.function.arguments
        try:
            args = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        except (json.JSONDecodeError, TypeError, ValueError):
            args = {}
        calls.append(ToolCall(getattr(tc, "id", None) or f"call_{i}", tc.function.name,
                              args if isinstance(args, dict) else {}))
    usage = getattr(resp, "usage", None)
    return LLMReply(
        content=msg.content,
        tool_calls=calls,
        model=model,
        prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
        completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
    )


def assistant_message(reply: LLMReply) -> dict:
    msg: dict[str, Any] = {"role": "assistant", "content": reply.content or ""}
    if reply.tool_calls:
        msg["tool_calls"] = [
            {"id": tc.id, "type": "function",
             "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
            for tc in reply.tool_calls
        ]
    return msg


class LLMClient:
    def __init__(self, model: str, fallback_model: str = "", backend: Backend | None = None,
                 attempts: int = 3, timeout: float = 90.0, sleep: Callable[[float], None] = time.sleep):
        self.model, self.fallback_model = model, fallback_model
        self.backend = backend or litellm_backend
        self.attempts, self.timeout, self.sleep = attempts, timeout, sleep
        # counters for the eval harness (cost per incident)
        self.calls = self.prompt_tokens = self.completion_tokens = self.fallbacks_used = 0

    def chat(self, messages: list, tools: list | None = None) -> LLMReply:
        models = [self.model] + ([self.fallback_model] if self.fallback_model else [])
        last: BaseException | None = None
        for idx, model in enumerate(models):
            try:
                reply = call_with_retry(
                    lambda m=model: self.backend(messages, tools, m, self.timeout),
                    attempts=self.attempts,
                    sleep=self.sleep,
                )
            except Exception as exc:  # noqa: BLE001 - provider errors vary widely
                last = exc
                continue
            self.calls += 1
            self.prompt_tokens += reply.prompt_tokens
            self.completion_tokens += reply.completion_tokens
            self.fallbacks_used += idx > 0
            return reply
        raise RuntimeError(f"all models failed (last error: {last!r})") from last
