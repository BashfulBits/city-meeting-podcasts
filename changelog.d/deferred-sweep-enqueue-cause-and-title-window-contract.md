- **Deferred sweep names a failed enqueue's cause.** `_enqueue_batch_with_retry` now carries the
  underlying exception's type and message into each job's `LLM dispatch v2 enqueue recovery batch
  failed` error instead of a fixed string, so the pre-submit guard that rejected a whole chunk is
  visible in the workflow log. The sweep failed every hourly run from 2026-12-02T23:52 with
  nothing in the log able to name its cause.
- **The deferred sweep registers the `chapter-title-window` contract.** `_register_known_contracts`
  now registers `citypods.chapter_title_window` alongside the other features' structured-output
  contracts, so a pending `chapter-titles` record can be validated in the sweep's own process;
  without it `response_model("chapter-title-window")` raises `unknown structured-output contract`.
