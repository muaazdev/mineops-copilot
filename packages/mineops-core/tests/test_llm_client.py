"""LLMClient against the fake OpenAI-compatible server (real HTTP + SSE, real openai SDK)."""

from __future__ import annotations

import asyncio
import logging
import os
import pathlib
import socket
from collections.abc import Iterator

import pytest
from pydantic import BaseModel

from mineops_core.errors import (
    LLMBadResponseError,
    LLMError,
    LLMTimeoutError,
    LLMUnavailableError,
    ValidationError,
)
from mineops_core.llm import AsyncLLMClient, LLMClient, Message, ToolSpec
from mineops_core.llm.testing import FakeLLMServer, FakeReply
from mineops_core.settings import LLMSettings


class KpiArgs(BaseModel):
    site: str
    days: int = 7


KPI_TOOL = ToolSpec.from_model("get_kpis", "Production KPIs for a site", KpiArgs)


class Summary(BaseModel):
    site: str
    under_target: bool


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """LLMSettings also reads ./.env: run from an empty dir with no MINEOPS_LLM_* set."""
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith("MINEOPS_LLM_"):
            monkeypatch.delenv(key)


@pytest.fixture
def srv() -> Iterator[FakeLLMServer]:
    with FakeLLMServer() as s:
        yield s


def client(srv: FakeLLMServer, provider: str = "vllm", **kw: object) -> LLMClient:
    return LLMClient(
        LLMSettings(provider=provider, base_url=srv.base_url, model="fake", **kw)  # type: ignore[arg-type]
    )


def test_chat_text_and_usage(srv: FakeLLMServer) -> None:
    r = client(srv).chat([Message.system("be brief"), Message.user("hello")])
    assert r.content == "echo: hello"
    assert (r.usage.prompt_tokens, r.usage.completion_tokens, r.usage.total_tokens) == (11, 7, 18)
    assert (r.provider, r.model, r.finish_reason) == ("vllm", "fake", "stop")
    assert r.latency_ms > 0


def test_provider_switch_is_env_only(srv: FakeLLMServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINEOPS_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("MINEOPS_LLM_BASE_URL", srv.base_url)
    monkeypatch.setenv("MINEOPS_LLM_MODEL", "qwen-env")
    c = LLMClient()
    c.chat([Message.user("hi")])
    assert srv.requests[-1]["model"] == "qwen-env"
    assert srv.requests[-1]["reasoning_effort"] == "none"  # Ollama: thinking off

    monkeypatch.setenv("MINEOPS_LLM_PROVIDER", "vllm")
    LLMClient().chat([Message.user("hi")])
    assert srv.requests[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_effort" not in srv.requests[-1]


def test_hosted_requires_key() -> None:
    with pytest.raises(ValidationError):
        LLMClient(LLMSettings(provider="hosted", model="x"))
    LLMClient(LLMSettings(provider="hosted", model="x", api_key="sk-test"))  # type: ignore[arg-type]


def test_default_base_urls() -> None:
    assert LLMClient(LLMSettings(provider="ollama")).base_url == "http://localhost:11434/v1"
    assert LLMClient(LLMSettings(provider="vllm")).base_url == "http://localhost:8000/v1"


def test_tool_call_round_trip(srv: FakeLLMServer) -> None:
    srv.queue(
        FakeReply(tool_calls=[("get_kpis", {"site": "FRN", "days": 14})]), FakeReply(text="ok")
    )
    c = client(srv)
    msgs: list[Message] = [Message.user("FRN KPIs?")]
    r = c.chat(msgs, tools=[KPI_TOOL])
    assert r.finish_reason == "tool_calls"
    (call,) = r.tool_calls
    assert (call.name, call.arguments) == ("get_kpis", {"site": "FRN", "days": 14})
    sent_tools = srv.requests[0]["tools"]
    assert sent_tools[0]["function"]["parameters"]["properties"]["site"]["type"] == "string"
    assert srv.requests[0]["tool_choice"] == "auto"

    msgs += [r.as_message(), Message.tool_result(call.id, '{"attainment": 0.97}')]
    assert c.chat(msgs, tools=[KPI_TOOL]).content == "ok"
    replayed = srv.requests[1]["messages"]
    assert replayed[1]["tool_calls"][0]["function"]["name"] == "get_kpis"
    assert replayed[2] == {
        "role": "tool",
        "content": '{"attainment": 0.97}',
        "tool_call_id": "call_0",
    }


def test_invalid_tool_arguments_raise(srv: FakeLLMServer) -> None:
    srv.queue(FakeReply(tool_calls=[("get_kpis", {})], raw_arguments="{not json"))
    with pytest.raises(LLMBadResponseError):
        client(srv).chat([Message.user("x")], tools=[KPI_TOOL])


def test_think_block_stripped_and_vllm_text_tool_call_recovered(srv: FakeLLMServer) -> None:
    srv.queue(FakeReply(text="<think>hmm</think>Answer."))
    assert client(srv, "ollama").chat([Message.user("q")]).content == "Answer."
    srv.queue(
        FakeReply(text='<tool_call>{"name": "get_kpis", "arguments": {"site": "WSP"}}</tool_call>')
    )
    r = client(srv, "vllm").chat([Message.user("q")], tools=[KPI_TOOL])
    assert r.content is None
    assert [(c.name, c.arguments) for c in r.tool_calls] == [("get_kpis", {"site": "WSP"})]


def test_stream_text_tool_calls_and_usage(srv: FakeLLMServer) -> None:
    srv.queue(FakeReply(text="one two three"))
    events = list(client(srv).stream([Message.user("count")]))
    assert "".join(e.text for e in events if e.type == "text").strip() == "one two three"
    done = events[-1]
    assert done.type == "done" and done.result is not None and done.ttft_ms is not None
    assert done.result.usage.completion_tokens == 7
    assert srv.requests[0]["stream_options"] == {"include_usage": True}

    srv.queue(FakeReply(tool_calls=[("get_kpis", {"site": "JNU", "days": 30})]))
    events = list(client(srv).stream([Message.user("x")], tools=[KPI_TOOL]))
    calls = [e.tool_call for e in events if e.type == "tool_call"]
    assert [(c.name, c.arguments) for c in calls if c] == [
        ("get_kpis", {"site": "JNU", "days": 30})
    ]
    assert events[-1].result is not None and events[-1].result.finish_reason == "tool_calls"


def test_structured_output_with_repair(srv: FakeLLMServer) -> None:
    srv.queue(FakeReply(text='{"site": "WSP", "under_target": true}'))
    out, _ = client(srv).structured([Message.user("summarise")], Summary)
    assert out == Summary(site="WSP", under_target=True)
    fmt = srv.requests[0]["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["name"] == "Summary"
    assert srv.requests[0]["temperature"] == 0.0

    srv.queue(FakeReply(text="not json"), FakeReply(text='{"site": "FRN", "under_target": false}'))
    out, _ = client(srv).structured([Message.user("again")], Summary)
    assert out.site == "FRN"
    assert "not valid JSON" in srv.requests[-1]["messages"][-1]["content"]

    srv.queue(FakeReply(text="bad"), FakeReply(text="still bad"))
    with pytest.raises(LLMBadResponseError):
        client(srv).structured([Message.user("x")], Summary)


def test_retries_transient_errors_then_gives_up(srv: FakeLLMServer) -> None:
    srv.queue(FakeReply(status=503), FakeReply(text="recovered"))
    assert client(srv, max_retries=2).chat([Message.user("x")]).content == "recovered"
    assert len(srv.requests) == 2

    srv.queue(FakeReply(status=503), FakeReply(status=503))
    with pytest.raises(LLMError) as exc:
        client(srv, max_retries=1).chat([Message.user("x")])
    assert exc.value.details == {"status": 503}


def test_timeout_and_unreachable_map_to_envelope_codes(srv: FakeLLMServer) -> None:
    srv.queue(FakeReply(text="slow", delay_s=1.0))
    with pytest.raises(LLMTimeoutError) as exc:
        client(srv, timeout_s=0.2, max_retries=0).chat([Message.user("x")])
    assert exc.value.to_envelope().error.code == "LLM_TIMEOUT"

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # closed again on exit: nothing listens there
    dead = LLMClient(
        LLMSettings(provider="vllm", base_url=f"http://127.0.0.1:{port}/v1", max_retries=0)
    )
    with pytest.raises(LLMUnavailableError) as exc2:
        dead.chat([Message.user("x")])
    assert exc2.value.http_status == 503


def test_prompts_are_not_logged(srv: FakeLLMServer, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="mineops_core.llm.client"):
        client(srv).chat([Message.user("SECRET-PROMPT-TEXT")])
    rec = next(r for r in caplog.records if r.getMessage() == "llm call")
    assert rec.__dict__["completion_tokens"] == 7
    assert "SECRET-PROMPT-TEXT" not in str(rec.__dict__)


def test_async_client(srv: FakeLLMServer) -> None:
    srv.queue(FakeReply(text="async hello"), FakeReply(text="a b"))
    c = AsyncLLMClient(LLMSettings(provider="vllm", base_url=srv.base_url, model="fake"))

    async def run() -> tuple[str | None, str]:
        r = await c.chat([Message.user("x")])
        text = "".join([e.text async for e in c.stream([Message.user("y")]) if e.type == "text"])
        return r.content, text

    content, streamed = asyncio.run(run())
    assert content == "async hello"
    assert streamed.strip() == "a b"
