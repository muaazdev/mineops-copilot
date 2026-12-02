"""Provider adapters: the only place provider differences live (ADR-0008).

All three providers speak OpenAI Chat Completions, but differ in small, load-bearing ways:

* **Ollama** (local CPU). Qwen3.x models "think" (emit a long reasoning trace) unless told not
  to; Ollama's OpenAI-compatible endpoint takes ``reasoning_effort: "none"`` for that. Some
  model/version combinations still leak ``<think>...</think>`` into ``content``; we strip it.
* **vLLM** (GPU server). Tool calls are only returned as structured ``tool_calls`` if the server
  runs with ``--enable-auto-tool-choice --tool-call-parser <parser>`` matching the model's chat
  template (``hermes`` for Qwen). With a wrong or missing parser, the model's raw
  ``<tool_call>{...}</tool_call>`` text ends up in ``content``; we recover it so a config slip
  degrades instead of silently dropping the call. Thinking is disabled through the chat template
  (``chat_template_kwargs.enable_thinking``), which vLLM forwards to the tokenizer template.
* **Hosted** (OpenAI-compatible SaaS). Needs a real API key; no extras. Token-billed: only used
  with the owner's approval (CLAUDE.md cost gate).
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

from mineops_core.llm.types import ToolCall

_THINK = re.compile(r"<think>.*?</think>\s*", re.DOTALL)
_TOOL_CALL_TEXT = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)


@dataclass(frozen=True)
class ProviderAdapter:
    name: str
    default_base_url: str
    requires_api_key: bool

    def extra_body(self, *, thinking: bool) -> dict[str, Any]:
        return {}

    def postprocess(self, content: str | None) -> tuple[str | None, list[ToolCall]]:
        """Clean ``content``; return any tool calls recovered from it."""
        if content is None:
            return None, []
        return _THINK.sub("", content).strip() or None, []


@dataclass(frozen=True)
class OllamaAdapter(ProviderAdapter):
    def extra_body(self, *, thinking: bool) -> dict[str, Any]:
        return {} if thinking else {"reasoning_effort": "none"}


@dataclass(frozen=True)
class VLLMAdapter(ProviderAdapter):
    def extra_body(self, *, thinking: bool) -> dict[str, Any]:
        return {"chat_template_kwargs": {"enable_thinking": thinking}}

    def postprocess(self, content: str | None) -> tuple[str | None, list[ToolCall]]:
        text, _ = super().postprocess(content)
        if text is None:
            return None, []
        recovered: list[ToolCall] = []
        for raw in _TOOL_CALL_TEXT.findall(text):
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("name"), str):
                recovered.append(
                    ToolCall(
                        id=f"call_{uuid.uuid4().hex[:12]}",
                        name=obj["name"],
                        arguments=obj.get("arguments") or {},
                    )
                )
        if recovered:
            text = _TOOL_CALL_TEXT.sub("", text).strip() or None
        return text, recovered


ADAPTERS: dict[str, ProviderAdapter] = {
    "ollama": OllamaAdapter("ollama", "http://localhost:11434/v1", requires_api_key=False),
    "vllm": VLLMAdapter("vllm", "http://localhost:8000/v1", requires_api_key=False),
    "hosted": ProviderAdapter("hosted", "https://api.openai.com/v1", requires_api_key=True),
}
