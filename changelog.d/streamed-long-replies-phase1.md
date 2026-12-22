### Added
- **Streamed long replies, Phase 1 (`review/75`).** When a chat route sets `stream_response: true`,
  the `llm-dispatch-v2` Worker buffers the raw SSE stream, parses only its trailing 8 KB
  (`parseChatStreamTail`/`readChatStreamTail`) for `finish_reason`, `usage`, `[DONE]`, and `error`
  frames, and stores unmodified bytes at `results/{job}/{lease}.sse` via `B2Client.putBytes`
  (skipping the Worker's `replyProblem` check). When `PLACED_EGRESS` and `BEARER_TOKEN` are set,
  each streamed call runs through an isolated self-binding fetch hop (`/__stream_call`,
  `src/stream_hop.js`) with a `STREAM_HOP_ENABLED` fallback switch (in `config/dispatch_tuning.yml`,
  overridable via secret/var) so tail parsing and the B2 `PUT` run in their own CPU budget while
  returning a compact JSON summary for normal cron error handling and retry/backoff. Added
  `POST /v2/jobs:reject-result` and `coordinator.rejectResult` so the Python consumer reports empty
  or invalid structured JSON replies back for requeueing and route failure accounting while keeping
  the job payload intact.
- **Shared Python SSE assembler.** Added `citypods/compute/sse.py` (`assemble_chat_stream`,
  `assemble_chat_stream_chunks`, `structured_reply_problem`, `stream_request_timeout`), wired into
  `_poll_batch_chunk` for `.sse` results, direct chat calls, `llm_rate_probe`, `llm_route_probe`,
  and `provider_catalog.probe`, and compiled `stream_response` into `llm_routes.json` / `LLMRoute`
  when enabled. BeatAPI limits are not raised yet; wait for end-to-end 64k verification.
