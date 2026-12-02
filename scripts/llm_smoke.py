"""LLM smoke test against the configured provider (make llm-smoke).

Runs four checks through ``LLMClient`` and prints latency / tokens for each:
  1. English chat   2. Arabic chat (answer must be in Arabic)
  3. one tool call, round-tripped with a fake tool result   4. streaming (TTFT + total)
Exits non-zero if any check fails. Uses MINEOPS_LLM_* settings (provider switch is env-only).
"""

from __future__ import annotations

import json
import sys
import time

from pydantic import BaseModel, Field

from mineops_core.llm import LLMClient, Message, ToolSpec
from mineops_core.settings import LLMSettings


class KpiArgs(BaseModel):
    site_code: str = Field(description="Site code: FRN, WSP or JNU")


KPI_TOOL = ToolSpec.from_model(
    "get_production_vs_target", "Ore production vs target for one site, last 14 days", KpiArgs
)
SYSTEM = Message.system(
    "You are MineOps Copilot for Falcon Ridge Mining. Answer briefly, in the user's language."
)


def arabic_share(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    return sum(1 for c in letters if "؀" <= c <= "ۿ") / max(len(letters), 1)


def main() -> int:
    s = LLMSettings()
    c = LLMClient(s)
    print(f"provider={s.provider} model={s.model} base_url={c.base_url}")
    ok = True

    def report(name: str, passed: bool, detail: str) -> None:
        nonlocal ok
        ok &= passed
        print(f"[{'PASS' if passed else 'FAIL'}] {name}: {detail}")

    r = c.chat([SYSTEM, Message.user("In one sentence, why is lockout/tagout important?")])
    report(
        "english",
        bool(r.content),
        f"{r.latency_ms:.0f} ms, {r.usage.completion_tokens} tok | {r.content!r}",
    )

    r = c.chat([SYSTEM, Message.user("بجملة واحدة، لماذا يعد عزل مصادر الطاقة مهما قبل الصيانة؟")])
    share = arabic_share(r.content or "")
    report(
        "arabic", share > 0.6, f"{r.latency_ms:.0f} ms, Arabic letters {share:.0%} | {r.content!r}"
    )

    msgs = [
        SYSTEM,
        Message.user("How is Wadi Sahm (site WSP) doing against its production target?"),
    ]
    r = c.chat(msgs, tools=[KPI_TOOL])
    call = r.tool_calls[0] if r.tool_calls else None
    report(
        "tool call",
        call is not None
        and call.name == KPI_TOOL.name
        and call.arguments.get("site_code") == "WSP",
        f"{r.latency_ms:.0f} ms | {call.name if call else None}({json.dumps(call.arguments) if call else ''})",
    )
    if call:
        msgs += [
            r.as_message(),
            Message.tool_result(call.id, '{"site_code":"WSP","attainment":0.71}'),
        ]
        r2 = c.chat(msgs, tools=[KPI_TOOL])
        report(
            "tool result used",
            "71" in (r2.content or ""),
            f"{r2.latency_ms:.0f} ms | {r2.content!r}",
        )

    t = time.perf_counter()
    parts: list[str] = []
    ttft = None
    for ev in c.stream([SYSTEM, Message.user("List three items of PPE for crusher maintenance.")]):
        if ev.type == "text":
            parts.append(ev.text)
        elif ev.type == "done":
            ttft = ev.ttft_ms
            usage = ev.result.usage if ev.result else None
    total = (time.perf_counter() - t) * 1000
    toks = usage.completion_tokens if usage else 0
    report(
        "streaming",
        bool("".join(parts).strip()) and ttft is not None,
        f"TTFT {ttft or 0:.0f} ms, total {total:.0f} ms, {toks} tok "
        f"({toks / (total / 1000):.1f} tok/s)",
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
