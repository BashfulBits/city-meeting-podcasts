# review/77 — Learned output-token cap for long timeouts (GH#3459)

**Status: implemented for GH#3459; awaiting PR merge.** Related:
[`review/58`](58-llm-pipeline-throughput-balance.md) §12.5 (response deadlines and lease
arithmetic), [`review/75`](75-streamed-long-replies.md) (streamed long replies on slow routes).

## 1. Problem

A route's `route_max` jobs are sent its configured `output_context_limit` (bounded by
`MAX_ROUTE_OUTPUT_TOKENS = 65536`). On a route that cannot generate that many tokens inside its
response deadline, long calls run to the deadline and fail as `provider_response_timeout`, holding
a route slot for the whole wait. A fixed global reduction would hurt routes that use the full cap
successfully, and a reduction on one noise timeout would react to temporary slowness. The cap must
adapt per physical route from sustained, length-plausible timeout evidence, without a deploy, and
recover on its own.

## 2. Chosen rule (Design 1: fixed 15% steps with speed check)

The learned cap is stored in the route ledger (`output_cap_*` columns). The effective output limit
is always `min(configured output_context_limit, learned cap)`; the floor never raises a configured
cap.

| Part | Rule |
|---|---|
| Step | Multiply the current effective cap by 0.85 (`floor`), never raising it. |
| Floor | `min(16_384, configured output_context_limit)`. A route already at or below the floor never drops. |
| Timeout classes | Executor deadline abort (`provider_response_timeout` with no status) or gateway `504`/`524`. |
| Near-deadline gate | Count only when `duration >= 80%` of the route deadline (or an explicit probe `timeout_ms`). |
| Speed check | Median successful output tokens/s from the prior 7 days (minimum 10 samples); count only when `effective_cap / median_tps > 0.9 * route_deadline_seconds`. A fast route's rare stall is ignored. |
| Sustained gate | 3 counted timeouts inside 72 h. Stored or incoming events older than 72 h are ignored. |
| Cooldown | At least 24 h between cap changes; recovery successes during the cooldown are counted but do not raise until it ends. |
| Evidence reset | Pending evidence is cleared when a step is applied, so each step needs 3 new sustained timeouts; processed event IDs stay deduplicated for 72 h. |
| Recovery | Raise 15% (toward the configured cap; clear when it reaches the configured cap) after 3 successes filling >= 90% of the learned cap and finishing in <= 60% of the deadline, once the 24 h cooldown has ended. |
| Expiry | A learned cap with 7 quiet days is treated as unset on read and cleared on the next success/timeout write. |
| Idempotency | Probe events carry `event_id`; processed IDs are kept in `output_cap_seen_json` for 72 h and duplicates are ignored across steps and recovery. |

Why the floor is 16,384: it is a stop for large-cap routes, not a minimum sent cap. The floor is
`min(16_384, configured)`, so a route configured at or below 16,384 never drops below its own
configured cap, and a learned cap can never raise a cap above a successful probe test.

## 3. Implementation

### Dispatch Worker (`workers/llm-dispatch-v2`)

- `src/output_cap.js` holds the pure rule: `configuredOutputCap`, `activeLearnedOutputCap`,
  `effectiveOutputLimit`, `outputCapForSend`, `medianOutputSpeed`, `classifyOutputTimeout`,
  `applyOutputTimeout`, `applyOutputSuccess`. Defaults: step 0.15, floor 16,384, 3 timeouts / 72 h,
  24 h cooldown, 80% near-deadline, 0.9 speed fraction, 7-day speed window with 10 samples,
  3 recovery successes. `MAX_OUTPUT_CAP` is the Worker twin of `MAX_ROUTE_OUTPUT_TOKENS`.
- Ledger columns (legacy schema and packed-state route rows): `output_cap_learned`,
  `output_cap_at`, `output_cap_evidence_json`, `output_cap_seen_json`, `output_cap_speed_json`,
  `output_cap_ok_streak`.
- `src/coordinator.js`: settlements feed near-deadline timeouts and success speed/recovery samples
  into the route row in the existing success/flush path; the claim response carries
  `output_cap_learned`. `recordOutputTimeouts(events, now)` applies probe evidence under the same
  rule, checks the optional row-budget stop before writing, and ignores unknown route IDs. A
  ledger-only `sizing.route` keeps the configured limits at admission. `_routeInventory` exposes
  `output_cap_configured`, `output_cap_learned`,
  `output_cap_effective`, and `output_cap_evidence_count` in `/v2/stats` (both detail and
  `?routes=1`).
- `src/index.js`: `dispatchOneJob` passes the claimed learned cap to the executor;
  `POST /v2/routes:output-timeout` is authenticated and validates 1–50 probe events.
- `src/gateway.js` / `src/routes.js`: `outputTokensForRoute` sends the min of configured and learned
  cap (still bounded by input room and 65,536) for every route, streamed or not; `routeFitsContext`
  applies the same effective output limit at admission.
- Logs: `output_cap_lowered` and `output_cap_recovered` structured events.

### Provider-catalog probe

- `citypods/provider_catalog/discovery.py` stamps `elapsed_seconds` for every probe axis from
  admission (after any pacing wait) to response; only input-axis slow successes get the existing
  input-slow classification.
- `citypods/provider_catalog/reconcile.py`: configured-route re-measurement (daily incremental and
  weekly full) extracts output-axis attempts whose diagnostic is a deadline or gateway timeout
  (`worker_response_timeout`, `transport_timeout`, `http_504`, `http_524`) and reports them as probe events
  (`route_id`, `event_id=probe:<attempt_id>`, `duration_ms`, `source=probe`), in batches of 50,
  best-effort. Failure is recorded in the report observations and never stops the run.
- `DispatchPauseClient.record_output_timeouts` (`citypods/compute/llm_dispatch_pause.py`) and
  `WorkerDispatchControl` / `NoDispatchControl` implement the endpoint call.
- `scripts/llm_budget_monitor.py` reads `routes.all` from `/v2/stats?detail=1` and adds a
  **Learned output caps** section with configured and current effective caps.

## 4. Back-test on 30 days of Cloudflare AI Gateway logs

The chosen final rule was replayed over 46,934 gateway log rows (2026-11-24 to 2026-12-24) using the
compiled route catalog and route deadlines (including Nemotron 3.5 Super's 420 s deadline before
2026-12-22 21:00 UTC). Matching used the same provider/model signatures as the earlier prototype.

| Route | Configured cap | Steps | Result | Notes |
|---|---|---|---|---|
| `openrouter_nvidia_nemotron_3_5_super_vl_free` | 65,536 | 5 | 65,536 → 29,077 by 2026-12-22 17:54 | Steps on 12-18, 12-19, 12-20, 12-21, 12-22; median speed 47–82 tok/s; 9 truncated successes. |
| `openrouter_nvidia_nemotron_3_ultra_550b_a55b_free` | 65,536 | 1 | 65,536 → 55,705 on 2026-12-23 14:09 | Median speed 65 tok/s. |

No fast route, BeatAPI streamed route, GLM, DeepSeek or other free route produced a step: their
near-deadline events were rejected by the 80% near-deadline gate or the 7-day median speed check.
Early gateway `524`s from before a route's rate/health changes did not count. Caveat: the gateway
logs are not a complete Worker ledger; `/v2/stats` on 2026-12-24 showed 21
`provider_response_timeout` rows for `nvidia_nemotron_3_5_super_vl_120b_a12b_free` that were not
visible in the gateway logs, so that route's real evidence needs the Worker-side ledger.

## 5. Acceptance checks

- Repeated near-deadline timeouts lower the effective cap stepwise to the per-route floor; short
  aborts, speed-feasible routes, and calls with too few speed samples do not lower it.
- Gateways `524`/`504` near deadline count; deadline aborts near deadline count; duplicates and
  cooldown are enforced.
- Effective cap applies to all dispatch Worker routes through `outputTokensForRoute` (streamed and
  non-streamed) and admission through `routeFitsContext`.
- Cap recovers without deploy after 3 qualifying successes, or expires after 7 quiet days.
- Configured, learned and effective caps appear in `/v2/stats` and in the budget monitor report.
- Probe evidence path is authenticated, best-effort, and covers daily + weekly configured-route
  re-measurement.

Tests: `workers/llm-dispatch-v2/test/output-cap.test.js`, endpoint test in
`workers/llm-dispatch-v2/test/index.test.js`, Python tests in `tests/test_llm_dispatch_pause.py`,
`tests/test_provider_catalog_discovery.py`, `tests/test_provider_catalog_reconcile.py`, and
`tests/test_llm_budget_monitor.py`.
