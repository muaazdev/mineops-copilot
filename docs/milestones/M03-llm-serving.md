# M3 — LLM client abstraction, Ollama local, vLLM-ready

> **Scope change (2026-10-20):** all Colab/GPU work (task 5, benchmark parts of task 6, the Colab done-checklist item) is **deferred to M11**, after M10. In M3, do tasks 1–4, write `docs/gpu/vllm-notes.md` as a conceptual + config doc (no benchmark numbers yet), and add the `vllm` provider adapter tested against the fake server. Do not touch Colab.

**Goal:** a provider-agnostic, OpenAI-compatible client used by all later code; works locally with Ollama; `vllm` provider ready by config.

**Cost / approval gates:**
- Ollama local: free (CPU; warn about RAM and model download size).
- **Colab: ASK THE OWNER before every Colab step** (see `docs/gpu/colab-vllm.md`). Free tier first; paid Colab compute or GCP GPU only with explicit approval.
- Hosted API fallback: token-billed — ask before using.

**Owner is weaker in vLLM internals — go deep in comments and interview notes.**

## Tasks
1. `mineops_core.llm`: `LLMClient` (chat, stream, tool calls, JSON-mode/structured output), settings `MINEOPS_LLM_PROVIDER|BASE_URL|MODEL|API_KEY|TIMEOUT`, retries with jittered backoff, token usage capture, provider adapters for tool-call quirks.
2. Fake OpenAI-compatible server for tests (deterministic responses, tool-call fixtures).
3. Compose profile `llm` with Ollama; `make llm-pull` pulls the chosen small multilingual instruct model. Pin model at this milestone (Qwen-family default — verify current best small model with good Arabic + tool calling).
4. Smoke script `scripts/llm_smoke.py`: EN + AR prompt, one tool call, streaming, prints latency/tokens.
5. **vLLM notebook** `notebooks/vllm_colab.ipynb` (run via VS Code Colab extension, after approval):
   - install vLLM, serve same model family with OpenAI-compatible server inside the runtime
   - enable the correct tool-call parser for the model
   - call it with *our* `LLMClient` from inside the notebook
   - benchmark: throughput vs concurrency (1/4/16/64), TTFT, p95 latency; with/without prefix caching; record GPU type and memory
   - note GPU compatibility (verify the free GPU type is supported by current vLLM; if not, stop and report options + costs)
   - commit the executed notebook outputs (no secrets)
6. `docs/gpu/vllm-notes.md`: continuous batching, PagedAttention, KV-cache sizing math for the chosen model, `--max-model-len`, `--gpu-memory-utilization`, quantization options (AWQ/GPTQ/FP8) and their trade-offs, tensor parallelism — tied to the benchmark numbers.
7. K8s-ready config shape for vLLM (values only; manifests in M9).

## Done checklist
- [x] Agents-to-be can switch provider via env only
- [x] Ollama smoke passes locally; unit tests use the fake server
- [x] ~~Colab benchmark executed (if approved) and results in `docs/gpu/vllm-notes.md`~~ (deferred to M11 by the 2026-10-20 scope change; vllm-notes.md is written as a conceptual and config doc)
- [x] `docs/interview/M03.md` (continuous batching, PagedAttention, KV cache math, quantization, OpenAI-compatible abstraction; sovereign note: air-gapped model registry/weights)

## Notes (implementation, 2026-12-02)

### What was built
- **`mineops_core.llm`:** `LLMClient` and `AsyncLLMClient` with `chat`, `stream` and `structured`.
  - **Tools:** `ToolSpec.from_model(pydantic)`, `ToolCall`, and a `Message.tool_result` round trip.
  - **Usage:** token counts on every call (streams send `stream_options.include_usage`).
  - **Errors:** SDK errors map to envelope codes `LLM_UNAVAILABLE` 503, `LLM_TIMEOUT` 504, `LLM_RATE_LIMITED` 429 and `LLM_BAD_RESPONSE` 502.
  - **Logging:** prompts and completions are never logged; only model, latency and token counts, at DEBUG.
- **Settings:** `LLMSettings` reads `MINEOPS_LLM_PROVIDER|BASE_URL|MODEL|API_KEY|TIMEOUT_S` (plus `MAX_RETRIES`, `TEMPERATURE`, `MAX_TOKENS`, `THINKING`), exactly the names in ADR-0008. Switching provider needs only env vars (tested).
- **Retries:** the openai SDK's own exponential backoff with jitter (`max_retries`) on connection errors, 408/409/429 and 5xx. Streams retry only before the first byte. We didn't add tenacity.
- **Provider adapters** (`providers.py`) hold every provider quirk:
  - **Ollama:** thinking off via `reasoning_effort: "none"`.
  - **vLLM:** thinking off via `chat_template_kwargs.enable_thinking=false`, and recovery of `<tool_call>{...}</tool_call>` text when the server's tool parser is misconfigured.
  - **All providers:** stray `<think>` blocks are stripped from content.
- **Structured output:** `response_format: json_schema` from the Pydantic model, validated, with one repair round trip; then `LLM_BAD_RESPONSE`.
- **Fake server** (`mineops_core.llm.testing.FakeLLMServer`): real HTTP + SSE on a thread with scripted replies (text, tool calls, invalid args, error status, delay). Reusable by later milestones' agent tests.
- **Compose `llm` profile:** `ollama/ollama:0.40.19`, keep-alive 30 m, 1 parallel slot, 8k context. `make up-llm`, `make llm-pull`, `make llm-smoke`.
- **Proxy CA override:** `docker-compose.proxy-ca.yml` (`make llm-pull PROXY_CA=/path/ca.crt`) for networks that re-terminate TLS at an egress proxy, such as this sandbox. Containers don't inherit the host trust store, so Ollama's pull failed with `x509: unknown authority` until the CA was mounted and `SSL_CERT_FILE` set.
- **`docs/gpu/vllm-notes.md`:** continuous batching, PagedAttention, KV maths for Qwen3.5's hybrid architecture, flags, quantization, TP. **`deploy/helm/vllm-values.example.yaml`:** the value shape for M9.

### Model choice
- **`qwen3.5:2b`** (Ollama digest `0689d44085e0`, 2.7 GB) is the default for 4-vCPU dev boxes.
- **`qwen3.5:4b`** (about 3.3 GB) is recommended where there's ≥ 8 GB free RAM.
- **Why Qwen3.5:** it's the newest small Qwen on Ollama with tool support, it covers Arabic, and it's the same family vLLM will serve at M11.
- **Hybrid architecture:** 3 linear-attention layers per full-attention layer, so a quarter of the KV cache of a same-size dense model. Details in the vLLM notes.

### Measured (this sandbox: 4 vCPU Xeon 2.1 GHz, CPU only, qwen3.5:2b)
| Check | Result |
|---|---|
| English | 3.0 s, 46 tokens |
| Arabic | 1.9 s, 100% Arabic script |
| Tool call | 3.9 s, correct `get_production_vs_target(site_code="WSP")` |
| Tool-result answer | 2.6 s, used the 71% figure |
| Streaming | TTFT 451 ms, ~15 tok/s |
| Thinking off vs on (one-line answer) | 3 vs 194 completion tokens, 4.1 s vs 10.7 s |

The 2B model's Arabic is fluent but shallow: it explained energy isolation as preventing equipment faults rather than injury. Use 4B or a vLLM-served model for real answers.

### Verification (2026-12-02)
Fresh clone in a fresh container:
- `make setup` 52 s, `make up` 13 s, `make migrate` 2 s, `make seed SCALE=small` 2 s.
- `make lint` clean, `make test` 113 passed.
- `make llm-pull PROXY_CA=...` 49 s.
- `make llm-smoke`: all 5 checks pass.

The first smoke request took 94.6 s, because Ollama loads the 2.7 GB model from disk on first use after a pull. Warm requests take 2.7–3.5 s, with TTFT 440 ms and 16.8 tok/s. In services, warm the model at startup and keep `OLLAMA_KEEP_ALIVE` long.

### Not done here
- **Hosted provider, live:** the adapter is unit-tested against the fake server, but a real call needs an API key and spends tokens, so it waits for the owner's approval.
- **Colab/vLLM benchmarks:** deferred to M11.

### Pinned versions (2026-12-02)
| Dependency | Version |
|---|---|
| openai | 3.61.0 (3.62.x published the same day; held back one release) |
| Image: `ollama/ollama` | 0.40.19 |
| Model: `qwen3.5:2b` | digest `0689d44085e0` |
