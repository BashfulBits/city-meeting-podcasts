# review/69 — Tokenizer-count admission (remove chars/4 as the size basis)

**Maturity: L3 (development-ready).** Maintainer decision 2026-12-14: design, code,
PR, merge, then Worker deploy (option 1C). This doc is the coordination shape that
the unmerged moments-split work (`feat/3223-moments-split`, #3223) must conform to.

**Implemented in PR #3243** (merged 2026-12-14, merge commit `636f7f0c`); Worker
deployed the same day (gate `COUNTED_ADMISSION` compiled 0; flip is the §5
follow-up). Frozen as a point-in-time record: later changes go in new docs.

**2026-12-17 addendum — unified burst capacity and tokenizer offsets.** The legacy
Gemini per-minute input-only window and provider-specific burst paths are replaced by
one route ledger (`tpm`, reviewed `burst_tokens`, `quota_accounting`), reserving full
input plus output and settling provider usage/refunding failures. The Worker learns a
bounded 7-day high-water tokenizer offset per canonical model from verified provider
prompt tokens above the raw count and adds it once for counted jobs; `GET /v2/calibration`
returns `tokenizer_offset`, and producers cache it for local sizing/splitting without
changing the raw counts sent. `COUNTED_ADMISSION` stays compiled 0 until the ledger and
offset deploy; flip it to 1 as the next rollout step.

## 1. Why

On 2026-12-14, 66 `r6-moments` jobs were refused `unadmissible` at chars/4 estimates
of 100,211–212,953, below paper 1M-context routes. The binding cap was a learned
OrcaRouter prompt cap stored in raw-estimate units (DeepSeek 95,658, GLM 113,988;
re-verified read-only on 2026-12-14 via `GET /v2/stats?routes=1`: those raw caps are
still live, while the same routes' provider-token accepted maxima are 112,133 and
134,001). Any counted job above the raw cap was refused before its real count was
ever compared with a provider-unit limit.

## 2. Audit of the current path (2026-12-14, `main` @ d28b0367)

Producer (`citypods/compute/llm.py`, `enqueue_batch` ~line 2573):

- Sends `input_token_estimate = ceil(chars/4)` (`llm_policy.estimate_tokens`) plus
  `policy_json.input_tokens_by_model`: real per-model tokenizer counts from
  `citypods/compute/token_count.py` (`config/tokenizers.yml`, pinned revisions;
  chat messages and typed `systemone` requests). A model with no tokenizer, a
  disabled counter (`CITYPODS_TOKEN_COUNT=0`), a load error, or a lone-surrogate
  text returns `None` and is simply absent from that map.
- Direct (non-Worker) calls still use `estimate_tokens` x `input_token_ratio`
  (`route_input_tokens`, `llm_scheduler`). Out of scope here: the brief is the
  Worker admission path. Direct calls never touch `prompt_cap_estimate`.

Worker (`workers/llm-dispatch-v2/src/`):

- `routes.js: countedInputRatio` converts a counted job back into
  `count / chars4_estimate`, clamped to [0.25, 8]. Every size gate then scales the
  chars/4 estimate by that ratio. In exact arithmetic this equals the count; in
  practice the clamp can silently alter it, and every gate still speaks in
  estimate units, which forces the raw-unit prompt cap below.
- `calibration.js` learned sizes are already in provider tokens:
  `input_accepted_max` (from `usage` prompt tokens) and `input_rejected_min`
  (provider-unit refusal size). `hard_input_ceiling`, `input_context_limit`, and
  the Gemini minute quota are provider units from `config/provider_limits.yml`,
  compiled to `dispatch_limits.json` by `scripts/compile_llm_limits.py`.
- The one raw-unit gate: `effectivePromptCap` reads `prompt_cap_estimate`, written
  on an OrcaRouter `err_free_prompt_cap` refusal as
  `cap = job.input_token_estimate - 1` (chars/4 units), TTL 7 days, minimum kept.
  `routes.js routeFitsContext`, `pacing.js earliestSafeStart`, and
  `coordinator.js _exceedsEveryLiveCeiling/_packingRouteLimit/_routeSizeBand` all
  compare the raw estimate (or a chars/4 packing limit) against it. This is the
  gate that refused the 66 moments jobs: for a counted job it ignores the count.
- Packing preflight (`GET /v2/calibration?model=`) already returns both
  `input_estimate_limit` (chars/4) and `token_limit` (provider tokens, via
  `packingInputLimit(route, 1)`), but `token_limit` does not apply the prompt cap,
  so a counted producer can pack above the OrcaRouter cap and learn by refusal.
- Learned ceilings already store provider-reported `usage` input tokens
  (`index.js` normalizes `usage.input`/`prompt_tokens` etc. to
  `observed_input_tokens`; `coordinator.js` raises `input_accepted_max` on
  success and sets `input_rejected_min` on a size refusal, TTL 7 days, most
  recent wins on contradiction). No new usage field is needed.
- Producer pre-checks and packing already prefer real counts
  (`moments.py`, `tags.py`, `packet_sizing.py`, locator split); they are not the
  admission path. The Worker is.

## 3. Coordination shape (binding for moments-split and all producers)

### 3.1 Producer → Worker fields

No new top-level job field. The existing carrier becomes authoritative:

| Field | Unit | Meaning |
|---|---|---|
| `jobs.input_token_estimate` | chars/4 (legacy) |
| | | Kept for compatibility and the uncounted fallback only. |
| | | Admission must not use it when a count exists. |
| `policy_json.input_tokens_by_model` | **provider tokens** |
| | | Real tokenizer count incl. wrapper `overhead`. Key = |
| | | canonical model. Authoritative for routes serving it. |
| `policy_json.input_token_count_source` (new) | `tokenizer-v1` |
| | | Present iff counts are present. Absent = legacy. |

Validation: counts must be positive integers; the Worker ignores a count whose
ratio to the chars/4 estimate falls outside [0.25, 8] (existing guard) and treats
the job as uncounted. Counts are producer data, never trusted above that guard.

### 3.2 Worker admission with a count (the change)

Add `countedInputTokens(job, route, catalog)` in `routes.js` returning the count
for the route's primary model (existing lookup in `countedInputRatio`), or null.
Add a `counted` entry to the sizing object threaded through
`_sizingResolver`/`_jobCalibration` so `routeFitsContext`, `pacing.js`, and
`_exceedsEveryLiveCeiling` share one size value:

- **Counted size** = the count itself. Size gates compare it directly (ratio 1.0)
  against every limit that is already in provider tokens:
  `hard_input_ceiling` (+ tolerance in drain), `input_context_limit`,
  `input_accepted_max`, `input_rejected_min`, the Gemini minute quota, and the
  new token prompt cap (§3.4). Reservations use the count as the input part
  (plus the output forecast, unchanged).
- The `count/estimate` ratio is no longer formed for admission. It remains only
  to validate the count (§3.1) and for the uncounted fallback (§3.3).
- `routeFitsContext`'s context check (`input + output <= context`) uses the
  counted size for counted jobs.

### 3.3 Fallback when there is no count

**Choice: chars/4 stays only as a last-resort fallback for uncounted jobs.**
Rationale: a model with no configured tokenizer (new route, download failure,
`CITYPODS_TOKEN_COUNT=0`) must not become unsubmittable — that would strand
whole lanes on a missing data file, which is worse than an approximate gate.
The goal is met differently: no admission decision for a *counted* job ever
passes through chars/4, and the fallback is visible (§3.6 stats) so an
uncounted model is a config task (add it to `config/tokenizers.yml`), not a
silent permanent path. Removing the fallback entirely was rejected: it trades
the 66-job refusal for total refusal of any lane whose tokenizer is missing.

Uncounted path is unchanged: learned ratio / catalog `input_token_ratio` scales
the estimate, and the legacy raw `prompt_cap_estimate` still applies to it.

### 3.4 The prompt cap moves to provider tokens

Root cause fix. New route-ledger columns (SQLite + packed state, same pattern as
`input_accepted_max`):

- `prompt_cap_tokens` INTEGER, `prompt_cap_tokens_at` INTEGER.
  On an OrcaRouter `err_free_prompt_cap` refusal: if the job is counted for the
  route's model, `cap = counted - 1` (provider tokens); otherwise
  `cap = scaled estimate - 1` via the existing `_jobCalibration` path (the same
  value `input_rejected_min` learning already computes). Keep the minimum within
  the 7-day TTL, exactly as `input_rejected_min` does. `effectivePromptCap`
  gains a counted branch: counted jobs compare their count to
  `prompt_cap_tokens`; uncounted jobs compare their estimate to
  `prompt_cap_estimate`. The two caps never mix units.
- Migration safety: rows written before this change have `prompt_cap_tokens = 0`
  (no token cap). A counted job is then gated by `input_rejected_min` learning
  and the catalog ceilings — both provider units — until the next refusal writes
  a token cap. The live raw caps (95,658 / 113,988) stop applying to counted
  jobs at cutover; they keep applying to uncounted jobs.
- `GET /v2/stats` route rows gain `prompt_cap_tokens` (TTL-filtered) alongside
  the existing `prompt_cap_estimate`, so rollout is observable (§5).
- Packing preflight: `token_limit` now also applies `prompt_cap_tokens` for
  counted producers, and each route row gains `token_cap` (the prompt-cap value
  or null). `raw_estimate_cap` stays for uncounted producers.

### 3.5 Precedence when limits disagree (both units, one order)

For a counted job on one route, refusal reasons in this order:

1. `input_rejected_min` (learned, provider tokens): at/above it → refuse,
   except drain pass (`tolerant`), matching today's `inputSizeRefusal`.
2. Token prompt cap (§3.4): above it → refuse (drain pass does not override a
   learned cap; it re-tests only via the 7-day TTL/amnesty already in place).
3. `hard_input_ceiling` (catalog, provider tokens) vs `input_accepted_max`
   (learned, provider tokens): admit up to `max(ceiling, acceptedMax)` — served
   evidence beats a static ceiling, as today. `input_context_limit` is a hard
   outer bound in all cases.
4. Gemini minute quota: `max(tpm, acceptedMax)`, as today.

Catalog ceilings are the outer bound; learned values can only (a) lower the
effective limit below the catalog ceiling (refusals), or (b) raise it when the
route has actually served a larger input (`acceptedMax`). A learned value never
raises the limit above a refusal, and contradictory learned values resolve to
the most recent observation (existing `learnedCeilings` rule). Expiry: all
learned sizes TTL at 7 days (`LEARNED_CEILING_TTL_MS`).

### 3.6 What the Worker learns from each response (unchanged fields, one addition)

- `observed_input_tokens` (provider `usage` prompt/input tokens, normalized in
  `index.js`): raises `input_accepted_max` on success; unchanged.
- Size refusals (`route_input_limit`, `free_prompt_cap`): lower
  `input_rejected_min`, and for `free_prompt_cap` also `prompt_cap_tokens`
  (§3.4). Unchanged except the prompt-cap unit.
- Calibration rings (`observed / estimate` ratios) keep feeding the *uncounted*
  fallback and output forecasts. For counted jobs the ring is not used for
  admission; it still records, so fallback quality does not decay if counting
  is later disabled.
- Stats visibility: route rows in `/v2/stats` already expose
  `input_accepted_max`, `input_rejected_min`, `prompt_cap_estimate`; add
  `prompt_cap_tokens`. No new endpoint.

### 3.7 Safety margin

Counted admission compares the count against the ceiling with **no extra
percentage margin**, for one reason: the count already includes the measured
wrapper `overhead` per tokenizer family (`config/tokenizers.yml`: e.g.
DeepSeek +647, GLM +25, Nemotron +16; unmeasured families carry a conservative
256). Provider refusals at/near the cap are one cheap refused call that teaches
`prompt_cap_tokens`/`input_rejected_min` (review/55 piece 2 logic), while a
blanket margin would re-create the over-refusal this change removes. The
existing drain-pass tolerance (`hard_input_ceiling_tolerance`) is unchanged.
Producer packing keeps its own headroom (`PACK_HEADROOM`), unchanged.

### 3.8 Config regeneration

- `config/provider_limits.yml` → `scripts/compile_llm_limits.py` →
  `workers/llm-dispatch-v2/src/dispatch_limits.json`: unchanged process, still
  drift-checked in `llm-dispatch-v2-worker-deploy.yml`. No catalog change is
  needed for this work; ceilings stay authored only where verified.
- Rollout gate: `config/dispatch_tuning.yml` gains
  `COUNTED_ADMISSION: 0|1`, compiled by
  `scripts/compile_dispatch_tuning.py` to `dispatch_tuning.json` (drift-checked
  the same way). Default 0 = today's behavior for every job. 1 = counted jobs
  use §3.2/§3.4. A Cloudflare var of the same name still wins at runtime
  (`src/tuning.js` precedence), so rollback needs no deploy (§5).
- No new dependency, no Python-lane change: `token_count.py` already uses the
  pinned `tokenizers`/`tiktoken` stack. No pipeline-version bump: admission is
  transport sizing, not an artifact recipe; already-stored artifacts are not
  reprocessed. Queued counted jobs simply re-evaluate under the new gate.

## 4. Implementation plan (files)

| File | Change |
|---|---|
| `citypods/compute/llm.py` | Add `input_token_count_source: "tokenizer-v1"` |
| | | next to `input_tokens_by_model` (enqueue + recovery). |
| `workers/llm-dispatch-v2/src/routes.js` | `countedInputTokens()`; sizing carries |
| | | `counted`; `routeFitsContext` uses counted size. |
| `workers/llm-dispatch-v2/src/calibration.js` | `effectiveTokenPromptCap()`; token |
| | | branch in size-gate helpers. |
| `workers/llm-dispatch-v2/src/pacing.js` | Counted size for reservation, minute |
| | | window, prompt-cap refusal. |
| `workers/llm-dispatch-v2/src/coordinator.js` | New columns; token prompt-cap write; |
| | | counted sizing; structural/packing/stats; gate read. |
| `workers/llm-dispatch-v2/src/packed_state.js` |
| | `prompt_cap_tokens(_at)` in defaults. |
| `config/dispatch_tuning.yml` (+ compiled JSON) |
| | `COUNTED_ADMISSION: 0` initially. |
| `ARCHITECTURE.md` | Update the admission paragraph (§2 of the audit) after merge. |
| `changelog.d/<slug>.md` | Fragment; never edit `CHANGELOG.md`. |
| `review/11` | Catalog row → Shipped (+PR) after merge; freeze this doc then. |

Do-not-modify: moments-split code/branch, `config/provider_limits.yml` ceilings,
direct-transport scheduler (`llm_scheduler.py`), producer packing policy.

## 5. Rollout and rollback

1. Worker deploys with `COUNTED_ADMISSION=0` (compiled default). Behavior is
   byte-for-byte today's path; `prompt_cap_tokens` columns exist and stay 0.
2. Producer change (`input_token_count_source`) is output-only metadata; safe to
   ship before or with the Worker.
3. Flip: set the compiled value to 1 in a follow-up PR (or a Cloudflare var
   `COUNTED_ADMISSION=1` for a faster flip; the var wins over the compiled
   map). Counted jobs then use direct counts. Existing queued counted jobs pick
   it up on their next claim — no re-enqueue needed.
4. During rollout, `/v2/stats?routes=1` shows per route: `prompt_cap_estimate`
   (legacy, uncounted jobs only), `prompt_cap_tokens` (counted jobs),
   `input_accepted_max`, `input_rejected_min`. Acceptance check: an OrcaRouter
   counted refusal writes `prompt_cap_tokens > 0` and counted jobs at/below
   the provider-token accepted maxima are no longer refused by the raw cap.
5. Rollback: set `COUNTED_ADMISSION=0` (var or compiled value) and redeploy
   — or, for a full revert, `npx wrangler deploy` of the previous Worker version
   (`.github/workflows/llm-dispatch-v2-worker-deploy.yml`). The new columns are
   additive and inert when the gate is off; no data migration is needed either
   way. Producer metadata field is ignored by an older Worker.

## 6. Tests and acceptance

Producer (pytest, offline):

- Enqueue payload carries `input_token_count_source: "tokenizer-v1"` iff counts
  are present; absent counts → field absent.
- Existing `token_count` tests unchanged (`None` paths still return `None`).

Worker (node --test):

- Counted job above the raw `prompt_cap_estimate` but below the
  provider-token ceilings is admitted (the 66-job regression, both
  `routeFitsContext` and pacing).
- Counted job above `prompt_cap_tokens` is refused `over_prompt_cap` in pacing
  and excluded in `routeFitsContext`; uncounted job still uses the raw cap.
- `free_prompt_cap` completion on a counted job writes `prompt_cap_tokens =
  counted - 1` (SQLite and packed paths); on an uncounted job writes the raw
  cap as today.
- Gate off: counted job behaves exactly as today (ratio path, raw cap).
- Packing preflight `token_limit`/`token_cap` reflect the token cap.
- `input_rejected_min >= counted` learned refusal still refuses a counted job;
  `input_accepted_max` above the catalog ceiling still admits one.

Acceptance (run before merge): focused pytest for touched producer files;
`node --test` for the Worker package; `ruff check .` exit 0 (≤100 chars);
`ruff format --check .`; deploy-workflow drift checks for both compiled JSON
files. Post-deploy acceptance is §5 step 4 against live `/v2/stats`.

## 7. Moments-split coordination (crisp contract)

For `feat/3223-moments-split` and any future split/packing code:

- Size every part with `token_count.count_input_tokens` (or
  `counts_by_model` / `typed_counts_by_model`) — never `estimate_tokens` — when
  checking "too big". `estimate_tokens` is a fallback display unit only.
- A part is admissible on a route iff its counted tokens are below §3.5's
  precedence for that route. Use `GET /v2/calibration?model=` `token_limit`
  (now incl. `token_cap`) as the producer-side mirror; do not read
  `input_estimate_limit` for counted tiers.
- Submit counted jobs exactly as today (`input_tokens_by_model` +
  `input_token_count_source: "tokenizer-v1"`). Split decisions must not invent
  a second size field.
