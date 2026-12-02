"""``LLMClient``: the single entry point for every model call (ADR-0008).

* Speaks OpenAI Chat Completions through the official ``openai`` SDK, so ``ollama``, ``vllm``
  and ``hosted`` differ only in base URL, key and the adapter in ``providers.py``.
* Retries: the SDK retries connection errors, 408/409/429 and 5xx with exponential backoff and
  jitter (``max_retries``); streams are retried only until the first byte arrives.
* Usage: token counts captured on every call (streams request ``include_usage``).
* Logging: model, latency and token counts at DEBUG. Prompts and completions are never logged.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any, TypeVar

import openai
from pydantic import BaseModel, ValidationError

from mineops_core.errors import (
    LLMBadResponseError,
    LLMError,
    LLMRateLimitedError,
    LLMTimeoutError,
    LLMUnavailableError,
)
from mineops_core.errors import (
    ValidationError as MineOpsValidationError,
)
from mineops_core.llm.providers import ADAPTERS, ProviderAdapter
from mineops_core.llm.types import ChatResult, Message, StreamEvent, ToolCall, ToolSpec, Usage
from mineops_core.settings import LLMSettings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)
MessageLike = Message | dict[str, Any]


def _to_messages(messages: Sequence[MessageLike]) -> list[dict[str, Any]]:
    return [
        (m if isinstance(m, Message) else Message.model_validate(m)).to_openai() for m in messages
    ]


def _parse_tool_calls(raw: Sequence[Any] | None) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for tc in raw or []:
        args_json = tc.function.arguments or "{}"
        try:
            args = json.loads(args_json)
        except json.JSONDecodeError as e:
            raise LLMBadResponseError(
                f"tool call {tc.function.name!r} has invalid JSON arguments",
                details={"tool": tc.function.name},
            ) from e
        if not isinstance(args, dict):
            raise LLMBadResponseError("tool call arguments must be a JSON object")
        calls.append(ToolCall(id=tc.id or "", name=tc.function.name, arguments=args))
    return calls


def _map_error(e: Exception) -> LLMError:
    if isinstance(e, openai.APITimeoutError):
        return LLMTimeoutError("LLM request timed out")
    if isinstance(e, openai.APIConnectionError):
        return LLMUnavailableError("LLM endpoint unreachable")
    if isinstance(e, openai.RateLimitError):
        return LLMRateLimitedError("LLM provider rate limit")
    if isinstance(e, openai.APIStatusError):
        return LLMError(
            f"LLM provider returned HTTP {e.status_code}", details={"status": e.status_code}
        )
    return LLMError(str(e))


class _Base:
    def __init__(self, settings: LLMSettings | None = None) -> None:
        self.settings = s = settings or LLMSettings()
        self.adapter: ProviderAdapter = ADAPTERS[s.provider]
        self.base_url = s.base_url or self.adapter.default_base_url
        key = s.api_key.get_secret_value()
        if self.adapter.requires_api_key and not key:
            raise MineOpsValidationError(f"provider {s.provider!r} needs MINEOPS_LLM_API_KEY")
        # Local servers ignore the key, but the SDK refuses to start without one.
        self._api_key = key or "not-needed"

    def _request(
        self,
        messages: Sequence[MessageLike],
        tools: Sequence[ToolSpec] | None,
        tool_choice: str | None,
        temperature: float | None,
        max_tokens: int | None,
        thinking: bool | None,
        response_format: dict[str, Any] | None,
        stream: bool,
    ) -> dict[str, Any]:
        s = self.settings
        req: dict[str, Any] = {
            "model": s.model,
            "messages": _to_messages(messages),
            "temperature": s.temperature if temperature is None else temperature,
            "max_tokens": max_tokens or s.max_tokens,
            "extra_body": self.adapter.extra_body(
                thinking=s.thinking if thinking is None else thinking
            ),
        }
        if tools:
            req["tools"] = [t.to_openai() for t in tools]
            req["tool_choice"] = tool_choice or "auto"
        if response_format:
            req["response_format"] = response_format
        if stream:
            req["stream"] = True
            req["stream_options"] = {"include_usage": True}
        return req

    def _result(self, resp: Any, started: float) -> ChatResult:
        choice = resp.choices[0]
        content, recovered = self.adapter.postprocess(choice.message.content)
        calls = _parse_tool_calls(choice.message.tool_calls) or recovered
        usage = resp.usage
        result = ChatResult(
            content=content,
            tool_calls=calls,
            finish_reason="tool_calls" if calls else choice.finish_reason,
            usage=Usage(
                prompt_tokens=usage.prompt_tokens if usage else 0,
                completion_tokens=usage.completion_tokens if usage else 0,
            ),
            model=resp.model or self.settings.model,
            provider=self.adapter.name,
            latency_ms=(time.perf_counter() - started) * 1000,
        )
        self._log(result)
        return result

    def _log(self, r: ChatResult) -> None:
        log.debug(
            "llm call",
            extra={
                "provider": r.provider,
                "model": r.model,
                "latency_ms": round(r.latency_ms, 1),
                "prompt_tokens": r.usage.prompt_tokens,
                "completion_tokens": r.usage.completion_tokens,
                "tool_calls": len(r.tool_calls),
            },
        )

    @staticmethod
    def _json_schema_format(schema: type[BaseModel]) -> dict[str, Any]:
        return {
            "type": "json_schema",
            "json_schema": {"name": schema.__name__, "schema": schema.model_json_schema()},
        }

    @staticmethod
    def _repair_message(raw: str | None, err: Exception) -> list[Message]:
        return [
            Message(role="assistant", content=raw or ""),
            Message.user(
                "That was not valid JSON for the required schema "
                f"({type(err).__name__}: {str(err)[:300]}). Reply with only the corrected JSON."
            ),
        ]


class _StreamState:
    """Accumulates streamed deltas into a final ChatResult."""

    def __init__(self) -> None:
        self.text: list[str] = []
        self.calls: dict[int, dict[str, Any]] = {}
        self.finish: str | None = None
        self.usage = Usage()
        self.model: str | None = None
        self.ttft: float | None = None

    def feed(self, chunk: Any, started: float) -> str:
        self.model = self.model or chunk.model
        if chunk.usage:
            self.usage = Usage(
                prompt_tokens=chunk.usage.prompt_tokens or 0,
                completion_tokens=chunk.usage.completion_tokens or 0,
            )
        if not chunk.choices:
            return ""
        choice = chunk.choices[0]
        self.finish = choice.finish_reason or self.finish
        delta = choice.delta
        for tc in delta.tool_calls or []:
            slot = self.calls.setdefault(tc.index, {"id": "", "name": "", "args": ""})
            slot["id"] = tc.id or slot["id"]
            if tc.function:
                slot["name"] += tc.function.name or ""
                slot["args"] += tc.function.arguments or ""
        text = delta.content or ""
        if (text or delta.tool_calls) and self.ttft is None:
            self.ttft = (time.perf_counter() - started) * 1000
        if text:
            self.text.append(text)
        return text

    def tool_calls(self) -> list[ToolCall]:
        out: list[ToolCall] = []
        for i in sorted(self.calls):
            c = self.calls[i]
            try:
                args = json.loads(c["args"] or "{}")
            except json.JSONDecodeError as e:
                raise LLMBadResponseError(
                    f"streamed tool call {c['name']!r} has invalid JSON"
                ) from e
            out.append(ToolCall(id=c["id"], name=c["name"], arguments=args))
        return out


class LLMClient(_Base):
    """Synchronous client."""

    def __init__(self, settings: LLMSettings | None = None) -> None:
        super().__init__(settings)
        s = self.settings
        self._client = openai.OpenAI(
            base_url=self.base_url, api_key=self._api_key, timeout=s.timeout_s,
            max_retries=s.max_retries,
        )  # fmt: skip

    def chat(
        self,
        messages: Sequence[MessageLike],
        *,
        tools: Sequence[ToolSpec] | None = None,
        tool_choice: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking: bool | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> ChatResult:
        req = self._request(messages, tools, tool_choice, temperature, max_tokens, thinking,
                            response_format, stream=False)  # fmt: skip
        started = time.perf_counter()
        try:
            resp = self._client.chat.completions.create(**req)
        except openai.OpenAIError as e:
            raise _map_error(e) from e
        return self._result(resp, started)

    def stream(
        self,
        messages: Sequence[MessageLike],
        *,
        tools: Sequence[ToolSpec] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking: bool | None = None,
    ) -> Iterator[StreamEvent]:
        req = self._request(messages, tools, None, temperature, max_tokens, thinking, None,
                            stream=True)  # fmt: skip
        started = time.perf_counter()
        state = _StreamState()
        try:
            for chunk in self._client.chat.completions.create(**req):
                text = state.feed(chunk, started)
                if text:
                    yield StreamEvent(type="text", text=text)
        except openai.OpenAIError as e:
            raise _map_error(e) from e
        yield from _finish_stream(self, state, started)

    def structured(
        self,
        messages: Sequence[MessageLike],
        schema: type[T],
        *,
        temperature: float | None = 0.0,
        max_tokens: int | None = None,
    ) -> tuple[T, ChatResult]:
        """JSON constrained to ``schema`` (server-side JSON-schema decoding where the provider
        supports it), validated with Pydantic; one repair round-trip on invalid output."""
        msgs = list(messages)
        fmt = self._json_schema_format(schema)
        for attempt in range(2):
            result = self.chat(msgs, temperature=temperature, max_tokens=max_tokens,
                               response_format=fmt)  # fmt: skip
            try:
                return schema.model_validate_json(result.content or ""), result
            except ValidationError as e:
                if attempt == 1:
                    raise LLMBadResponseError(
                        f"model output does not match {schema.__name__}",
                        details={"errors": e.error_count()},
                    ) from e
                msgs += self._repair_message(result.content, e)
        raise AssertionError("unreachable")


class AsyncLLMClient(_Base):
    """Async client with the same surface (used by the FastAPI agent-service)."""

    def __init__(self, settings: LLMSettings | None = None) -> None:
        super().__init__(settings)
        s = self.settings
        self._client = openai.AsyncOpenAI(
            base_url=self.base_url, api_key=self._api_key, timeout=s.timeout_s,
            max_retries=s.max_retries,
        )  # fmt: skip

    async def chat(
        self,
        messages: Sequence[MessageLike],
        *,
        tools: Sequence[ToolSpec] | None = None,
        tool_choice: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking: bool | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> ChatResult:
        req = self._request(messages, tools, tool_choice, temperature, max_tokens, thinking,
                            response_format, stream=False)  # fmt: skip
        started = time.perf_counter()
        try:
            resp = await self._client.chat.completions.create(**req)
        except openai.OpenAIError as e:
            raise _map_error(e) from e
        return self._result(resp, started)

    async def stream(
        self,
        messages: Sequence[MessageLike],
        *,
        tools: Sequence[ToolSpec] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking: bool | None = None,
    ) -> AsyncIterator[StreamEvent]:
        req = self._request(messages, tools, None, temperature, max_tokens, thinking, None,
                            stream=True)  # fmt: skip
        started = time.perf_counter()
        state = _StreamState()
        try:
            async for chunk in await self._client.chat.completions.create(**req):
                text = state.feed(chunk, started)
                if text:
                    yield StreamEvent(type="text", text=text)
        except openai.OpenAIError as e:
            raise _map_error(e) from e
        for event in _finish_stream(self, state, started):
            yield event

    async def structured(
        self,
        messages: Sequence[MessageLike],
        schema: type[T],
        *,
        temperature: float | None = 0.0,
        max_tokens: int | None = None,
    ) -> tuple[T, ChatResult]:
        msgs = list(messages)
        fmt = self._json_schema_format(schema)
        for attempt in range(2):
            result = await self.chat(msgs, temperature=temperature, max_tokens=max_tokens,
                                     response_format=fmt)  # fmt: skip
            try:
                return schema.model_validate_json(result.content or ""), result
            except ValidationError as e:
                if attempt == 1:
                    raise LLMBadResponseError(
                        f"model output does not match {schema.__name__}",
                        details={"errors": e.error_count()},
                    ) from e
                msgs += self._repair_message(result.content, e)
        raise AssertionError("unreachable")


def _finish_stream(client: _Base, state: _StreamState, started: float) -> Iterator[StreamEvent]:
    content, recovered = client.adapter.postprocess("".join(state.text) or None)
    calls = state.tool_calls() or recovered
    for call in calls:
        yield StreamEvent(type="tool_call", tool_call=call)
    result = ChatResult(
        content=content,
        tool_calls=calls,
        finish_reason="tool_calls" if calls else state.finish,
        usage=state.usage,
        model=state.model or client.settings.model,
        provider=client.adapter.name,
        latency_ms=(time.perf_counter() - started) * 1000,
    )
    client._log(result)
    yield StreamEvent(type="done", result=result, ttft_ms=state.ttft)
