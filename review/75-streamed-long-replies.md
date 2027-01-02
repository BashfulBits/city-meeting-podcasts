# review/75 — Streamed long replies on time-out-prone LLM routes

**Status: Phase 1 built and merged 2026-12-22 (PR #3452); enabled the same day on the BeatAPI
DeepSeek and GLM routes. Production acceptance (§2) is being measured after enablement.** The goal is larger
output budgets on routes whose provider cuts off a slow non-streaming reply. Target: replies of at
least 64k output tokens (BeatAPI first). Related: [`review/58`](58-llm-pipeline-throughput-balance.md)
§12.5 (780 s ceiling and lease arithmetic), [`review/44`](44-bounded-bundled-llm-dispatch.md)
(dispatcher).

## 1. Problem and evidence (2026-12-22)

| Observation | Value |
|---|---|
| `api.beatapi.io`, non-streaming | Cloudflare 524 at 125 s |
| `direct.beatapi.io`, non-streaming | BeatAPI's own `503 upstream_timeout`: GLM 5.3 Flash about 126 s, DeepSeek V4.1 Flash about 251 s (one run 279 s) |
| Streamed, direct | DeepSeek 100,000 tokens in 574 s (`length`); GLM 93,862 tokens in 909 s (`stop`) |
| Streamed, `api.beatapi.io` **through AI Gateway** | GLM 65,536 tokens in 645 s, first byte 2.9 s, largest gap 2.9 s, 4.45 MB |
| Streamed through AI Gateway | DeepSeek 65,536 tokens in 244 s, first byte 3.1 s, largest gap 3.1 s, 4.52 MB |

Streaming through the existing gateway provider works, so no new host or gateway provider is needed.
Each row is one run unless stated; contents were not checked, only token counts and finish reasons.

Streaming was switched off on 2026-11-02 because assembling a stream in the Worker cost 2,050 ms of
CPU. Measured on Cloudflare (`workers/llm-dispatch-v2/bench/stream-cpu/`):

| Reading a streamed reply | Output tokens | CPU |
|---|---|---|
| Old incremental assembler | 48,368 | 975 ms |
| Buffer, then parse every frame | 48,484 | 24 ms |
| Buffer, store raw, read only the end | 48,958 | 8 ms |
| Receive the bytes only | about 3 MB | 6 ms |

**CPU budget (maintainer):** Workers Free's 10 ms is treated as an average; a peak of 20 ms per
execution is the design limit. Only the store-raw variant fits.

## 2. Phase 1 — stream inside the existing cron path (chosen)

The cron still claims from the Durable Object and calls through AI Gateway. Cron invocations stop at
15 minutes of wall time, so `MAX_RESPONSE_SECONDS: 780`, `LEASE_DURATION_SECONDS: 870` and the
review/58 §12.5 arithmetic stay as they are. 64k tokens fits in 780 s at 82 tokens/s or faster
(observed streaming: about 102 to 174).

1. **Worker (`src/gateway.js`, `src/index.js`).** When a route streams: send `stream: true` with
   `stream_options.include_usage`; read with `response.arrayBuffer()`; parse only the last 8 KB for
   `finish_reason`, `usage`, `[DONE]` and an `error` frame; store the raw bytes at
   `results/{job}/{lease}.sse`. No finish reason and no `[DONE]` is `stream_ended_early`, retryable as
   today. `finish_reason: length` and zero completion tokens are settled as today.
2. **Consumer (`citypods/compute/llm.py`, result loading in `_poll_batch_chunk`).** Assemble a
   `.sse` result into the chat-completion JSON non-streaming calls return, then run the same checks.
3. **Bad replies are reported back.** New `POST /v2/jobs:reject-result` with the job id, `result_key`
   and a failure class (empty or invalid structured output). The coordinator requeues the job only if
   it is still completed with that key, and counts the failure against the route as the Worker's own
   `replyProblem` check does today. The consumer rejects instead of acknowledging, so the payload is
   still there.
4. **Direct calls and probes** (`citypods/compute/llm.py`, `llm_rate_probe.py`,
   `llm_route_probe.py`, `llm_compat_probe.py`, `provider_catalog/probe.py`) stream for the same
   routes with one shared Python assembler, so a measured limit is one the Worker can use.
5. **Limits.** After 1 to 4 are verified: `stream_response: true` on the verified BeatAPI DeepSeek
   and GLM routes (not provider-wide, so unqualified HY4 routes stay non-streaming per §3),
   `output_context_limit: 65536` and `response_timeout_seconds: 780` on those routes.

Known trade-off: `arrayBuffer()` has no idle timeout (`STREAM_IDLE_MS` needs a per-chunk loop, which
costs CPU). A stalled stream ends at the 780 s deadline.

**Tests:** Worker (tail parse across a cut first line, error frame, early end, `length`, empty; raw
bytes stored unchanged; non-streaming routes unchanged; reject endpoint state and idempotency);
Python (assembler fixtures for content, reasoning, tool calls and usage; rejection path).

**Acceptance, before raising limits:** bundle `cpuTime` including the B2 upload of a 4.5 MB body
stays at or under 20 ms (not yet measured: a whole cron run handles several jobs); result cleanup
also removes `.sse` objects; a 64k reply completes end to end.

## 3. Applying this to other routes

A route qualifies when its **provider** cuts off non-streaming calls before our 780 s ceiling (any
imposed limit under 720 s is worth a look) **and** its stream stays alive past that limit. To opt in:
prove it with one long stream through AI Gateway, set `stream_response` on the route or provider, then
raise its output limit. Only the `chat` API shape streams. Raw storage and the Python assembler must
handle that provider's chunk format.

## 4. Phase 2 (option 3, not built) — calls outside the cron

Build only if 780 s proves too short (timeouts on streamed routes, or replies above 64k).

- A GitHub Actions job claims one job from the Durable Object, calls the provider through AI Gateway
  itself (streaming), assembles and checks the reply in Python, stores it and completes the claim.
- New authenticated claim and complete endpoints for chat jobs (decision batches already have a
  claim/settle pair to follow). Completion passes status, error text, usage and timing so the Worker
  keeps classification, rate accounting and route health.
- The lease must outlast the call. Time limit: **20 minutes** (maintainer). The Worker cron can
  already start the workflow (`producer_trigger.js`).
- Worker CPU per job is a claim and a complete only; no stream passes through it.

Rejected for now: a Durable Object alarm (also 15 minutes); a Worker request held open by an Actions
job (needs a runner anyway and still spends Worker CPU); a Google `e2-micro` VM (about $3.65 a month
for external IPv4, plus a machine to patch and monitor).

## 5. Timeout audit (AI Gateway logs 2026-12-15 to 22, dispatcher counters for 2026-12-22 UTC)

**Correction (2026-12-31): NVIDIA also cuts non-streaming calls off.** AI Gateway logs from 12-30 to
12-31 13:00 UTC show Nemotron 3.5 Super failing with 520 at 340 s (78 of 472 calls, all at 340 s).
The gateway's three attempts hid this until 2026-12-29 (review/79 row 29). The §3 proof, through AI
Gateway: first byte 0.5 s, 65,536 tokens in 437.9 s, largest gap 2.5 s, 4.6 MB, read by both stream
parsers. A `json_schema` request with `strict` (900 entries, 332.6 s) assembled by
`assemble_chat_stream`, the Worker-result and direct-call assembler, matched the schema in every
entry. So that route streams.

GLM 5.3 Flash and MiniMax M3.1 Flash on NVIDIA did not qualify on 2026-12-31: their 504 at 302 s
came on five-item streamed requests too, with no byte sent, so the models were not answering at all.

**Update (2027-01-01): NVIDIA GLM 5.3 Flash now answers and qualifies.** AI Gateway logs since
2026-12-28 (123 calls) show 96/96 HTTP 200s under 300 s (p50 101.0 s, p90 244.8 s, max 299.5 s) and
25/25 HTTP 504s at 302.1–302.9 s (median 302.4 s). A direct non-streaming 16,384-token probe returned
504 at 302.35 s; streamed through AI Gateway, the same `json_schema` request ran to 364.48 s
(16,384 tokens, first byte 27.90 s, max gap 3.08 s, 1.92 MB SSE) and a 32,768-token request ran to
456.53 s (first byte 17.26 s, max gap 3.01 s, 2.80 MB SSE), both parsed identically by
`parseChatStreamTail` and `assemble_chat_stream`. A 5-item `strict: true` `json_schema` streamed
request returned `finish_reason: "stop"` in 20.15 s (`schema_ok: True`, both parsers agreeing). So
`nvidia_z_ai_glm_5_3_flash` streams (`stream_response: true`); MiniMax M3.1 Flash still times out
with 0 bytes on gateway and direct calls.

**Provider-imposed cut-offs (streaming helps): only BeatAPI** (196 × 524 at 125 s). No other provider
shows such a cluster; successful calls on NVIDIA, OrcaRouter and Gemini run to about 600 to 700 s.

**Our own shorter limits (no streaming needed; raise `response_timeout_seconds`):**

| Routes | Limit | Evidence |
|---|---|---|
| Nemotron 3.5 Super (NVIDIA, Kilo, OpenRouter) | 420 s (review/58 WP2 initial value) | `provider_response_timeout` today: 107, 21, 15. OpenRouter: 102 of 1,266 successes took over 378 s. Raised to 720 s with this document. |
| Gemma 4 31B (AI Studio) | 240 s | Little traffic; keep |
| Gemini 3.1/3.5 Flash Lite | 300 s | 1 success over 270 s in about 4,400 calls; keep |
| OrcaRouter DeepSeek V4 Flash free | 420 s | Successes at most 302 s; keep |

Raising a limit costs no Worker CPU but holds a slot longer when a call hangs.

**Probe timeouts** that are shorter than a long generation: route and compatibility probes 30 s (tiny
prompts); rate probe 15 s by default, 90 s in endurance, scaled at 0.25 s per 1k tokens; catalog
context probe 120 s. Phase 1 step 4 takes each streamed route's probe deadline from
`response_timeout_seconds`.

Also timing out at the general ceiling today, so not fixed by the above: MiniMax M3.1 Flash (NVIDIA,
16) and GLM 5.3 Flash (NVIDIA 6, OrcaRouter 4).
