# vLLM notes: concepts, sizing and configuration

Status: **M3, conceptual.** Benchmarks (throughput vs concurrency, TTFT, prefix caching on/off)
are deferred to M11 (Colab GPU, owner approval per step). Numbers here come from model
configs and arithmetic, not from measurement. Where a claim depends on the vLLM version or GPU,
it is marked **verify at M11**.

Model family: Qwen3.5 (same as local Ollama). Configs read from `Qwen/Qwen3.5-2B` and
`Qwen/Qwen3.5-4B` `config.json` on 2026-12-02.

## 1. Why a serving engine at all

Ollama and llama.cpp are built for one user on one machine: they run requests through a small
fixed number of parallel slots (we set `OLLAMA_NUM_PARALLEL=1` on CPU). A government deployment
serving dozens of operators needs **throughput under concurrency**, and that is what vLLM
optimises: it keeps the GPU busy by batching many requests' decode steps together and by
managing KV-cache memory so many sequences fit at once.

## 2. Continuous batching

- **Static batching** waits for a batch to fill, runs it, and releases it only when the
  *longest* sequence finishes. Short answers sit idle, the GPU waits on stragglers, and new
  requests wait for the whole batch.
- **Continuous (in-flight) batching** schedules at the granularity of **one decode step**. After
  every step the scheduler removes finished sequences and admits waiting ones. So the batch is
  always as full as memory allows, and a new request only waits for the next step, not the next
  batch.
- **Why decode benefits:** decoding is memory-bandwidth bound. Each step reads all the weights
  to produce one token per sequence, so producing 32 tokens (32 sequences) costs barely more
  than producing 1. Throughput scales almost linearly with batch size until compute or KV memory
  runs out.
- **Prefill vs decode:** prefill (processing the prompt) is compute bound; decode is bandwidth
  bound. vLLM's **chunked prefill** splits long prompts into chunks interleaved with decode
  steps, so one 8k-token RAG prompt doesn't stall every other user's token stream. RAG prompts
  are long (8 chunks × ~500 tokens plus instructions ≈ 4–5k tokens), so this matters for us.

## 3. PagedAttention and the KV cache

- **What is cached:** every generated token needs the keys and values of all previous tokens
  in every attention layer. Recomputing them each step would be quadratic, so they are cached
  (the KV cache).
- **The old way:** allocate one contiguous KV buffer per sequence at the maximum length. That
  wastes memory to fragmentation and over-reservation, since most answers are far shorter than
  the maximum.
- **PagedAttention:** the virtual-memory idea applied to the KV cache. The cache is split into
  fixed-size **blocks** (e.g. 16 tokens), and each sequence holds a block table mapping logical
  positions to physical blocks. Memory is allocated on demand, block by block, so waste is less
  than one block per sequence.
- **What this enables:**
  - Many more concurrent sequences in the same memory, i.e. bigger batches and more throughput.
  - **Prefix caching:** blocks with identical content (same system prompt, same tool
    definitions) are shared between sequences by hash, copy-on-write. Every MineOps request
    starts with the same system prompt and tool schemas, so the shared prefix is computed once
    and reused. That cuts TTFT and prefill compute. To be measured at M11 with prefix caching
    on and off.
  - **Preemption:** under memory pressure, vLLM evicts or recomputes the lowest-priority
    sequences instead of failing.

## 4. KV-cache sizing for our model (the maths)

Per-token KV bytes for a standard transformer:

```
bytes/token = 2 (K and V) × n_attention_layers × n_kv_heads × head_dim × bytes_per_element
```

**Qwen3.5 is a hybrid.** `layer_types` alternates three `linear_attention` layers (Gated
DeltaNet-style, with a fixed-size recurrent state) with one `full_attention` layer
(`full_attention_interval: 4`). Only the full-attention layers have a KV cache that grows with
sequence length.

| | Qwen3.5-2B | Qwen3.5-4B |
|---|---|---|
| Layers (full-attention) | 24 (6) | 32 (8) |
| KV heads × head_dim | 2 × 256 | 4 × 256 (GQA: 16 query heads share 4 KV heads) |
| KV bytes/token (fp16/bf16) | 2×6×2×256×2 = **12 KiB** | 2×8×4×256×2 = **32 KiB** |
| …if all layers were full attention | 48 KiB | 128 KiB |
| KV for one 8k-token sequence | 96 MiB | 256 MiB |
| KV for one 32k-token sequence | 384 MiB | 1 GiB |
| Linear-attention state per sequence | 18 layers × 16 value heads × 128 × 128 × 2 B ≈ 9 MiB, constant | 24 layers × 32 value heads × 128 × 128 × 2 B ≈ 24 MiB, constant |

The linear-attention state is per sequence but does not grow with length. In fp32, which some
kernels use, double it. Verify at M11 how the vLLM version accounts for it: hybrid models need a
separate state cache alongside the paged KV blocks.

**Budget example: Qwen3.5-4B on a 16 GB T4 (Colab free tier, verify GPU at M11):**
- `--gpu-memory-utilization 0.90` gives vLLM 14.4 GB.
- Weights: about 4.5B parameters × 2 bytes ≈ 9 GB in fp16. The T4 has no bf16, so it needs
  `--dtype half`.
- Activations, CUDA graphs and allocator overhead: about 1–1.5 GB.
- That leaves roughly 4 GB for KV: 4 GiB / 32 KiB ≈ **130k tokens** of KV, plus about 24 MiB
  of linear state per running sequence.
- At our typical RAG request (about 5k-token prompt plus 500-token answer ≈ 5.5k tokens), that
  is **about 20 concurrent sequences** (their linear state, 20 × 24 MiB ≈ 0.5 GB, must fit
  too). Without the hybrid layers it would be about 6.
- With prefix caching, the shared system prompt and tool block (about 1k tokens) is stored once,
  not 20 times.

This is the core reason the hybrid architecture suits a GPU-poor sovereign deployment: four
times less KV memory per token means four times the concurrency on the same card.

## 5. The flags that matter

| Flag | What it does | Our setting and why |
|---|---|---|
| `--max-model-len` | Maximum prompt + output length; vLLM refuses to start if a single sequence of this length cannot fit in the KV budget | `16384`: RAG prompts are about 5k tokens. The model supports 262k, but reserving for that is pointless and caps concurrency |
| `--gpu-memory-utilization` | Fraction of GPU memory vLLM pre-allocates (weights + KV + overhead) | `0.90` on a dedicated GPU; lower it if another process (e.g. the reranker) shares the card |
| `--max-num-seqs` | Upper bound on sequences in a batch | Leave the default; KV memory is the real limit (§4) |
| `--enable-prefix-caching` | Share identical prefix blocks | On: same system prompt and tools on every request |
| `--enable-chunked-prefill` | Interleave long prefills with decode | On: long RAG prompts must not stall streams |
| `--dtype` | Weight and compute precision | `bfloat16` on Ampere and newer (A100, L4, H100); `half` on T4 / V100 |
| `--enable-auto-tool-choice --tool-call-parser <p>` | Turns the model's tool-call text into structured `tool_calls` | Required for agents. The parser must match the model's chat template: `hermes` for Qwen3; **verify the parser for Qwen3.5 at M11.** `VLLMAdapter` recovers `<tool_call>` text if the parser is wrong, so a misconfiguration degrades instead of silently dropping the call |
| `--tensor-parallel-size` | Split each layer across N GPUs (needs a fast interconnect) | `1`: a 2–4B model fits on one GPU. TP is for models that don't fit, or to cut latency on big models |
| `--quantization` | Load quantized weights | See §6 |
| `--served-model-name` | The name clients send | Set to the value of `MINEOPS_LLM_MODEL`, so the provider switch is env-only |

Thinking mode: `VLLMAdapter` sends `chat_template_kwargs.enable_thinking=false` per request, so
there's no server flag. On CPU via Ollama we measured thinking off vs on for a one-line answer:
3 vs 194 completion tokens (4.1 s vs 10.7 s).

## 6. Quantization trade-offs

| Method | Weights | Needs | Quality | Use when |
|---|---|---|---|---|
| FP16/BF16 | 2 B/param | any (bf16: Ampere+) | reference | Fits comfortably; simplest |
| FP8 (W8A8) | 1 B/param | Hopper / Ada (H100, L4) native FP8 | Near-lossless | L4/H100: halves weights, faster matmuls |
| AWQ (W4A16) | ~0.5 B/param | Calibration set; Marlin kernels | Small loss; protects salient channels | Memory-bound cards (T4) or a larger model on the same card |
| GPTQ (W4A16) | ~0.5 B/param | Calibration set | Similar to AWQ, varies by model | Same as AWQ; pick whichever has a vetted checkpoint |
| KV-cache FP8 (`--kv-cache-dtype fp8`) | KV halved | Supported GPU | Small loss on long context | When KV memory, not weights, is the limit |

For a 4B model, quantization mainly buys **KV room** (more concurrency) rather than "making it
fit". Every quantized checkpoint must be re-run through `make eval-retrieval`-style task evals
(answer faithfulness and Arabic quality), not just perplexity. Arabic is often hit harder than
English by aggressive quantization.

## 7. Tensor parallelism and when to scale out instead

- **Tensor parallelism (TP)** shards every matmul across GPUs, with an all-reduce per layer. It
  needs NVLink-class bandwidth and helps latency for big models.
- **Pipeline parallelism** splits layers across GPUs or nodes. It's cheaper on interconnect but
  adds pipeline bubbles.
- For a 2–4B model the right scaling unit is **replicas**: N independent vLLM pods behind a
  Service, scaled on queue depth or KV usage (M9). Not TP.

## 8. How this connects to our code

- `mineops_core.llm.LLMClient` speaks the OpenAI API to vLLM exactly as it does to Ollama.
  Switching is env-only:
  `MINEOPS_LLM_PROVIDER=vllm MINEOPS_LLM_BASE_URL=http://vllm:8000/v1 MINEOPS_LLM_MODEL=<served-name>`.
- `deploy/helm/vllm-values.example.yaml` holds the K8s value shape (manifests in M9).
- M11 plan: run the same `scripts/llm_smoke.py` checks inside the Colab notebook against
  in-notebook vLLM, then benchmark concurrency 1/4/16/64 with prefix caching on and off, and
  record GPU type, TTFT, p95 and tokens/s here.
