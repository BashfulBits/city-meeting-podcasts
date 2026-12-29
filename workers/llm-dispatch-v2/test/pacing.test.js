import test from "node:test";
import assert from "node:assert/strict";
import {
  minInterRequestGapMs,
  requestStartMarginMs,
  tpmWindowMarginMs,
  tpmWindowSpanMs,
  rpmWindowDurationMs,
  availableTokenBudget,
  reservationFor,
  earliestSafeStart,
  routeHasCapacityFor,
  computeRouteLaneWait,
  zonedDateKey,
  nextZonedMidnightMs,
  paymentRequiredBackoffUntil,
  FULL_TOKEN_BUDGET_WINDOWS,
  effectiveBufferSeconds,
  providerDailyPoolLimit,
  providerDailyQuotaReadyAt,
  providerDailyUsed,
  providerMinuteReadyAt,
} from "../src/pacing.js";

const NOW = 1_700_000_000_000;

function freshRoute(overrides = {}) {
  return {
    route_id: "r1",
    rpm: 30,
    rpd: 500,
    tpm: 10000,
    rpm_window_start: 0,
    rpm_count: 0,
    rpd_window_start: 0,
    rpd_count: 0,
    tpm_window_start: 0,
    tpm_reserved: 0,
    full_token_budget: 10000 * FULL_TOKEN_BUDGET_WINDOWS,
    token_budget_updated_at: NOW,
    throttle_streak: 0,
    blocked_until: null,
    buffer_seconds: 0,
    ...overrides,
  };
}

function job(overrides = {}) {
  return { input_token_estimate: 500, max_output_token_estimate: 200, ...overrides };
}

test("minInterRequestGapMs paces evenly to the RPM limit", () => {
  assert.equal(minInterRequestGapMs({ rpm: 30 }), 2000); // 60000/30
  assert.equal(minInterRequestGapMs({ rpm: 60 }), 1000);
  assert.equal(minInterRequestGapMs({ rpm: 0 }), 0);
  assert.equal(minInterRequestGapMs({}), 0);
});

test("minInterRequestGapMs adds a request-start safety margin without using response time", () => {
  const route = { rpm: 1, request_start_margin_seconds: 2 };
  assert.equal(requestStartMarginMs(route), 2000);
  assert.equal(minInterRequestGapMs(route), 62_000);
  assert.equal(rpmWindowDurationMs(route), 62_000);

  const exhausted = freshRoute({
    rpm: 1,
    request_start_margin_seconds: 2,
    rpm_window_start: NOW,
    rpm_count: 1,
  });
  assert.equal(earliestSafeStart(exhausted, job(), NOW, NOW).notBeforeAt, NOW + 62_000);
});

test("availableTokenBudget refills linearly and caps at burst_tokens", () => {
  const route = freshRoute({ full_token_budget: 0, token_budget_updated_at: NOW, tpm: 6000 });
  assert.equal(availableTokenBudget(route, NOW), 0);
  assert.equal(availableTokenBudget(route, NOW + 30_000), 3000); // half a minute -> half of tpm
  assert.equal(availableTokenBudget(route, NOW + 999_000_000), 6000, "default burst is tpm");
  const bursty = { ...route, burst_tokens: 24000 };
  assert.equal(availableTokenBudget(bursty, NOW + 999_000_000), 24000);
});

test("reservationFor scales input by the route ratio and reserves the output forecast", () => {
  const j = { input_token_estimate: 500, max_output_token_estimate: 200 };
  // No ratio, no forecast: the raw estimate plus the full max_tokens (the pre-calibration shape).
  assert.equal(reservationFor(j), 700);
  assert.equal(reservationFor(j, { estimateFloor: 1000 }), 1000);
  // A route's static prior scales only the input side.
  assert.equal(reservationFor(j, { route: { input_token_ratio: 2 } }), 1200);
  // An explicit calibrated ratio wins over the route prior.
  assert.equal(reservationFor(j, { route: { input_token_ratio: 2 }, inputRatio: 1.5 }), 950);
  // A learned output forecast replaces max_tokens, but never exceeds it.
  assert.equal(reservationFor(j, { outputForecast: 80 }), 580);
  assert.equal(reservationFor(j, { outputForecast: 5000 }), 700);
});

test("earliestSafeStart compares hard_input_ceiling in the provider's token units", () => {
  const now = Date.now();
  const route = { rpm: 30, tpm: 14400, hard_input_ceiling: 10000, input_token_ratio: 1.2 };
  // 8,000 raw chars/4 tokens is 9,600 Gemma tokens: admissible.
  assert.notEqual(earliestSafeStart(route, { input_token_estimate: 8000 }, now, now), null);
  // 9,000 raw is 10,800 Gemma tokens: over the measured ceiling, although the raw figure is not.
  assert.equal(earliestSafeStart(route, { input_token_estimate: 9000 }, now, now), null);
});

test("earliestSafeStart allows the ceiling tolerance only when the caller asks for it", () => {
  const now = Date.now();
  const route = {
    rpm: 30,
    tpm: 20000,
    burst_tokens: 16000,
    hard_input_ceiling: 14400,
    hard_input_ceiling_tolerance: 0.1,
    input_token_ratio: 1.4,
  };
  const at = (raw, extra = {}) => earliestSafeStart(route,
    { input_token_estimate: raw, max_output_token_estimate: 0 }, now, now,
    { inputRatio: 1.56, ...(raw >= 10000 ? { tokenCountAdmission: true,
      countedTokens: Math.ceil(raw * 1.56) } : {}), ...extra });
  // At a learned 1.56, 10,000 raw is 15,600 provider tokens: over 14,400 but inside 15,840.
  assert.equal(at(10_000), null);
  assert.notEqual(at(10_000, { ceilingTolerance: true }), null);
  // 10,200 raw is 15,912: beyond the tolerance too.
  assert.equal(at(10_200, { ceilingTolerance: true }), null);
});

test("earliestSafeStart admits immediately when a fresh route has full headroom", () => {
  const route = freshRoute();
  const result = earliestSafeStart(route, job(), NOW, NOW);
  assert.equal(result.notBeforeAt, NOW);
  assert.equal(result.reservation, 700);
});

test("earliestSafeStart waits for the next RPM window once the window is full", () => {
  const route = freshRoute({ rpm: 30, rpm_window_start: NOW, rpm_count: 30 });
  const result = earliestSafeStart(route, job(), NOW, NOW);
  assert.equal(result.notBeforeAt, NOW + 60_000);
});

test("earliestSafeStart does not wait once the RPM window has rolled over", () => {
  const route = freshRoute({ rpm: 30, rpm_window_start: NOW - 61_000, rpm_count: 30 });
  const result = earliestSafeStart(route, job(), NOW, NOW);
  assert.equal(result.notBeforeAt, NOW);
});

test("earliestSafeStart waits for the provider's next calendar day once the daily cap is full", () => {
  // Daily quotas roll on the provider's clock, not 24h after our first request of the day. The
  // route is exhausted only while its recorded day key is still today in that timezone.
  const tz = "America/Los_Angeles";
  const today = zonedDateKey(NOW, tz);
  const route = freshRoute({ rpd: 500, rpd_day_key: today, rpd_count: 500, reset_timezone: tz });
  const result = earliestSafeStart(route, job(), NOW, NOW);
  assert.equal(result.notBeforeAt, nextZonedMidnightMs(NOW, tz));
  assert.ok(
    result.notBeforeAt - NOW < 86_400_000,
    "next local midnight must be sooner than a full rolling 24h from now",
  );
});

test("a stale day key means the provider already reset, so the route is ready now", () => {
  // The bug this covers: v2 anchored the daily window on first use, so a route exhausted at (say)
  // 14:00 local stayed exhausted until 14:00 the NEXT day -- ~14 hours past Gemini's actual
  // midnight-Pacific rollover. Because an exhausted route scores 0 in _capacityFraction, its whole
  // model then drops out of the ranking and its jobs go unclaimed.
  const tz = "America/Los_Angeles";
  const route = freshRoute({
    rpd: 500,
    rpd_day_key: zonedDateKey(NOW - 86_400_000, tz), // yesterday, in the provider's timezone
    rpd_count: 500,
    reset_timezone: tz,
  });
  const result = earliestSafeStart(route, job(), NOW, NOW);
  assert.equal(result.notBeforeAt, NOW, "a rolled-over daily quota must not hold the route");
});

test("rpd:0 is terminally unavailable to the pacing primitive", () => {
  const route = freshRoute({ rpd: 0, rpd_count: 0 });
  assert.equal(earliestSafeStart(route, job(), NOW, NOW), null);
  assert.equal(routeHasCapacityFor(route, job(), NOW, 25), false);
});

test("earliestSafeStart waits for token budget to refill for an oversized job", () => {
  // A job needing 5000 tokens on a route with only 1000 currently available (tpm=6000, budget
  // drained to near-zero) must wait for enough to accumulate, not be rejected outright.
  const route = freshRoute({ tpm: 6000, full_token_budget: 1000, token_budget_updated_at: NOW });
  const bigJob = job({ input_token_estimate: 4000, max_output_token_estimate: 1000 }); // 5000
  const result = earliestSafeStart(route, bigJob, NOW, NOW);
  assert.ok(result.notBeforeAt > NOW);
  // Refill rate is tpm/60000 tokens/ms; deficit is 5000-1000=4000 tokens.
  const expectedWaitMs = Math.ceil((4000 * 60_000) / 6000);
  assert.equal(result.notBeforeAt, NOW + expectedWaitMs);
});

test("earliestSafeStart rejects a reservation over burst_tokens and waits when burst admits it", () => {
  const route = freshRoute({ tpm: 1000, full_token_budget: 0, token_budget_updated_at: NOW });
  const hugeJob = job({ input_token_estimate: 4000, max_output_token_estimate: 2000 }); // 6000
  assert.equal(earliestSafeStart(route, hugeJob, NOW, NOW), null);
  const bursty = { ...route, burst_tokens: 6000 };
  const opts = { tokenCountAdmission: true, countedTokens: 4000 };
  const result = earliestSafeStart(bursty, hugeJob, NOW, NOW, opts);
  assert.notEqual(result, null);
  assert.ok(result.notBeforeAt > NOW);
});

test("earliestSafeStart returns null for a hard_input_ceiling route, well inside the normal burst window", () => {
  // Gemini-shaped route: tpm=250000 puts the ordinary burst ceiling at 1.25M (comfortably above
  // this reservation), but a verified hard_input_ceiling below tpm itself must still reject it --
  // confirmed live: Gemini's free tier rejects a single oversized request outright with no burst
  // room, unlike the ordinary FULL_TOKEN_BUDGET_WINDOWS bucket assumed above.
  const route = freshRoute({
    tpm: 250_000,
    hard_input_ceiling: 120_000,
    full_token_budget: 250_000 * FULL_TOKEN_BUDGET_WINDOWS,
  });
  const oversizedJob = job({ input_token_estimate: 150_000, max_output_token_estimate: 1000 });
  const result = earliestSafeStart(route, oversizedJob, NOW, NOW);
  assert.equal(result, null);
});

test("earliestSafeStart checks hard_input_ceiling against the input estimate alone, not reservation", () => {
  // Mirrors the Python scheduler's `select_route` contract (llm_scheduler.py): the hard ceiling
  // gates `input_tokens` only. A 119k-token input plus a 5k-token output estimate makes
  // `reservation` (124k) exceed a 120k ceiling, but the input estimate alone (119k) does not --
  // this must be admitted, not rejected, or the Worker disagrees with the scheduler that already
  // accepted the job.
  const route = freshRoute({
    tpm: 250_000,
    hard_input_ceiling: 120_000,
    full_token_budget: 250_000 * FULL_TOKEN_BUDGET_WINDOWS,
  });
  const boundaryJob = job({ input_token_estimate: 119_000, max_output_token_estimate: 5000 });
  const result = earliestSafeStart(route, boundaryJob, NOW, NOW);
  assert.ok(result !== null);
});

test("earliestSafeStart caps uncounted input at tpm and admits reviewed burst with a count", () => {
  const route = freshRoute({ tpm: 40_000, burst_tokens: 116_000, full_token_budget: 116_000 });
  const largeJob = job({ input_token_estimate: 115_000, max_output_token_estimate: 500 });
  assert.equal(earliestSafeStart(route, largeJob, NOW, NOW), null, "uncounted cannot use burst");
  const counted = earliestSafeStart(route, largeJob, NOW, NOW,
    { tokenCountAdmission: true, countedTokens: 115_000 });
  assert.notEqual(counted, null);
});

test("earliestSafeStart honors an additive route buffer from repeated 429s", () => {
  // The buffer now carries the moment it was raised, so it can be spent down; a buffer raised
  // right now is still owed in full.
  const route = freshRoute({ buffer_seconds: 30, buffer_updated_at: NOW });
  const result = earliestSafeStart(route, job(), NOW, NOW);
  assert.equal(result.notBeforeAt, NOW + 30_000);
});

test("earliestSafeStart spends the route buffer down as time passes", () => {
  // The other half of the 2026-08-30 stall. This delay is applied relative to `now`, so reading
  // the stored figure pushed every future dispatch a full buffer into the future forever -- the
  // capacity fix alone did not free the route, because this kept it unschedulable.
  const route = freshRoute({ buffer_seconds: 30, buffer_updated_at: NOW });
  assert.equal(earliestSafeStart(route, job(), NOW + 10_000, NOW + 10_000).notBeforeAt,
    NOW + 10_000 + 20_000, "only the remaining 20s is still owed");
  assert.equal(earliestSafeStart(route, job(), NOW + 30_000, NOW + 30_000).notBeforeAt,
    NOW + 30_000, "fully spent, so no delay at all");
});

test("earliestSafeStart ignores a buffer with no timestamp, as written before the migration", () => {
  const route = freshRoute({ buffer_seconds: 30 });
  assert.equal(earliestSafeStart(route, job(), NOW, NOW).notBeforeAt, NOW);
});

test("earliestSafeStart honors an explicit blocked_until floor", () => {
  const route = freshRoute({ blocked_until: NOW + 45_000 });
  const result = earliestSafeStart(route, job(), NOW, NOW);
  assert.equal(result.notBeforeAt, NOW + 45_000);
});

test("earliestSafeStart never returns a time before the lane's own earliestCandidateTime", () => {
  const route = freshRoute();
  const laneTime = NOW + 10_000; // a predecessor in this lane already occupies until here
  const result = earliestSafeStart(route, job(), laneTime, NOW);
  assert.equal(result.notBeforeAt, laneTime);
});

test("routeHasCapacityFor is false when the safe start plus call duration exceeds the window", () => {
  const route = freshRoute({ blocked_until: NOW + 20_000 });
  const withinWindow = routeHasCapacityFor(route, job(), NOW, 25, { callDurationCeilingMs: 1000 });
  assert.equal(withinWindow, true); // 20s block + 1s ceiling < 25s window

  const tooLate = routeHasCapacityFor(route, job(), NOW, 25, { callDurationCeilingMs: 6000 });
  assert.equal(tooLate, false); // 20s block + 6s ceiling > 25s window
});

test("routeHasCapacityFor is false for an oversized reservation within the probe window, true for a hard_input_ceiling rejection", () => {
  // With no cap, a reservation far beyond tpm just needs a long wait -- so within an ordinary
  // short probe window (25s) it correctly reads as "not now" (false), for a timing reason, not a
  // permanent one. A route WITH a measured hard_input_ceiling below the job's input is the one
  // case that is permanently false regardless of window size.
  const route = freshRoute({ tpm: 100, full_token_budget: 0, token_budget_updated_at: NOW });
  const hugeJob = job({ input_token_estimate: 10_000, max_output_token_estimate: 10_000 });
  assert.equal(routeHasCapacityFor(route, hugeJob, NOW, 25), false);

  const gatedRoute = freshRoute({ tpm: 250_000, hard_input_ceiling: 1000 });
  const gatedJob = job({ input_token_estimate: 5000, max_output_token_estimate: 100 });
  assert.equal(routeHasCapacityFor(gatedRoute, gatedJob, NOW, 999_999_999), false);
});

test("computeRouteLaneWait returns wait_ms relative to now, plus the inter-request gap", () => {
  const route = freshRoute({ rpm: 30 });
  const laneTime = NOW + 5000;
  const result = computeRouteLaneWait(route, job(), laneTime, NOW);
  assert.equal(result.wait_ms, 5000);
  assert.equal(result.not_before_at, laneTime);
  assert.equal(result.min_inter_request_gap_ms, 2000);
  assert.equal(result.reservation, 700);
});

test("computeRouteLaneWait waits inside a reviewed burst and rejects a ceiling miss", () => {
  const route = freshRoute({ tpm: 100, burst_tokens: 25000,
    full_token_budget: 0, token_budget_updated_at: NOW });
  const hugeJob = job({ input_token_estimate: 10_000, max_output_token_estimate: 10_000 });
  const result = computeRouteLaneWait(route, hugeJob, NOW, NOW,
    { tokenCountAdmission: true, countedTokens: 12000 });
  assert.notEqual(result, null);
  assert.ok(result.wait_ms > 0);

  const gatedRoute = freshRoute({ tpm: 250_000, hard_input_ceiling: 1000 });
  const gatedJob = job({ input_token_estimate: 5000, max_output_token_estimate: 100 });
  assert.equal(computeRouteLaneWait(gatedRoute, gatedJob, NOW, NOW), null);
});

test("paymentRequiredBackoffUntil blocks until the start of the next UTC day on the first 402", () => {
  const now = Date.UTC(2024, 0, 3, 15, 0, 0); // Wed 2024-01-03 15:00 UTC
  assert.equal(paymentRequiredBackoffUntil(1, now), Date.UTC(2024, 0, 4));
});

test("paymentRequiredBackoffUntil blocks until next UTC Monday on the second consecutive 402", () => {
  const wednesday = Date.UTC(2024, 0, 3); // 2024-01-03 is a Wednesday
  assert.equal(paymentRequiredBackoffUntil(2, wednesday), Date.UTC(2024, 0, 8)); // next Monday

  // A streak reached exactly on a Monday still gets a full week out, not zero.
  const monday = Date.UTC(2024, 0, 1); // 2024-01-01 is a Monday
  assert.equal(paymentRequiredBackoffUntil(2, monday), Date.UTC(2024, 0, 8));
});

test("paymentRequiredBackoffUntil blocks until the start of next UTC month on the third+ consecutive 402", () => {
  const now = Date.UTC(2024, 0, 20);
  assert.equal(paymentRequiredBackoffUntil(3, now), Date.UTC(2024, 1, 1));
  // Stays pinned to "next month," not escalating indefinitely past this point.
  assert.equal(paymentRequiredBackoffUntil(5, now), Date.UTC(2024, 1, 1));
});

test("paymentRequiredBackoffUntil rolls the year over correctly for a December streak", () => {
  const december = Date.UTC(2024, 11, 15);
  assert.equal(paymentRequiredBackoffUntil(3, december), Date.UTC(2025, 0, 1));
});

test("effectiveBufferSeconds decays a 429 buffer to nothing over its own duration", () => {
  // The 2026-08-30 deadlock in miniature. A stored buffer of 60s is >= the 25s dispatch window,
  // so _capacityFraction scores the route 0; with no decay the only escape was a success that
  // scoring 0 makes impossible. It must instead run down on its own.
  const now = Date.parse("2026-08-30T12:00:00Z");
  const route = { buffer_seconds: 60, buffer_updated_at: now };

  assert.equal(effectiveBufferSeconds(route, now), 60);
  assert.equal(effectiveBufferSeconds(route, now + 20_000), 40);
  // Below the 25s window here, so the route starts being ranked again.
  assert.ok(effectiveBufferSeconds(route, now + 40_000) < 25);
  assert.equal(effectiveBufferSeconds(route, now + 60_000), 0);
  assert.equal(effectiveBufferSeconds(route, now + 600_000), 0, "never goes negative");
});

test("effectiveBufferSeconds treats a pre-migration row as already elapsed", () => {
  // Rows written before buffer_updated_at existed carry 0. Those are precisely the routes stuck
  // under the old behaviour, so they must read as recovered rather than as blocked at t=0.
  const now = Date.parse("2026-08-30T12:00:00Z");
  assert.equal(effectiveBufferSeconds({ buffer_seconds: 120, buffer_updated_at: 0 }, now), 0);
  assert.equal(effectiveBufferSeconds({ buffer_seconds: 120 }, now), 0);
});

test("effectiveBufferSeconds ignores absent or nonsensical buffers", () => {
  const now = Date.now();
  assert.equal(effectiveBufferSeconds({}, now), 0);
  assert.equal(effectiveBufferSeconds(null, now), 0);
  assert.equal(effectiveBufferSeconds({ buffer_seconds: 0, buffer_updated_at: now }, now), 0);
  assert.equal(effectiveBufferSeconds({ buffer_seconds: -5, buffer_updated_at: now }, now), 0);
});


test("TPD refills continuously: the reported 748-token deficit takes 323.136 seconds", () => {
  const route = freshRoute({ tpd: 200000, tpd_used: 199659, tpd_updated_at: NOW });
  const request = { input_token_estimate: 1000, max_output_token_estimate: 89 };
  assert.equal(earliestSafeStart(route, request, NOW, NOW).notBeforeAt, NOW + 323136);
  assert.equal(earliestSafeStart(route, request, NOW + 86400000, NOW + 86400000).notBeforeAt,
    NOW + 86400000);
  assert.equal(earliestSafeStart(route,
    { input_token_estimate: 200001, max_output_token_estimate: 0 }, NOW, NOW), null);
});

test("learned free prompt cap preserves small requests and rejects larger ones", () => {
  const route = freshRoute({ prompt_cap_estimate: 1000, prompt_cap_at: NOW });
  assert.notEqual(earliestSafeStart(route,
    { input_token_estimate: 1000, max_output_token_estimate: 0 }, NOW, NOW), null);
  assert.equal(earliestSafeStart(route,
    { input_token_estimate: 1001, max_output_token_estimate: 0 }, NOW, NOW), null);
});

test("rolling quota reserves input plus output and waits for trailing-window credit", () => {
  const route = freshRoute({ provider: "gemini", quota_accounting: "rolling", tpm: 10000,
    burst_tokens: 18000,
    input_window_json: JSON.stringify([{ at: NOW - 1000, tokens: 9000 }]),
    full_token_budget: 1000000 });
  const request = { input_token_estimate: 2000, max_output_token_estimate: 8192 };
  assert.equal(reservationFor(request, { route }), 10192);
  assert.equal(earliestSafeStart(route, request, NOW, NOW).notBeforeAt, NOW + 59000);
  assert.equal(earliestSafeStart(route,
    { input_token_estimate: 800, max_output_token_estimate: 100 }, NOW, NOW).notBeforeAt, NOW);
});


test("rolling quota releases trailing-window credit chronologically across overlapping claims", () => {
  const route = freshRoute({ quota_accounting: "rolling", tpm: 21000, burst_tokens: 21000,
    full_token_budget: 1000000,
    input_window_json: JSON.stringify([
      { at: NOW - 10000, tokens: 8000 }, { at: NOW - 50000, tokens: 4000 },
    ]) });
  const request = { input_token_estimate: 1000, max_output_token_estimate: 8192 };
  assert.equal(earliestSafeStart(route, request, NOW, NOW).notBeforeAt, NOW + 10000);
});

test("rolling quota lets one request use the burst but holds shared minutes to tpm", () => {
  const route = (entries) => freshRoute({ quota_accounting: "rolling", tpm: 10000,
    burst_tokens: 21000, input_window_json: JSON.stringify(entries) });
  const big = { input_token_estimate: 8000, max_output_token_estimate: 8000 };
  const small = { input_token_estimate: 3000, max_output_token_estimate: 16 };
  // Alone in the minute, a request over tpm is admitted up to the burst.
  assert.equal(earliestSafeStart(route([]), big, NOW, NOW).notBeforeAt, NOW);
  // Beside an earlier call it waits for the window to empty.
  const busy = route([{ at: NOW - 10000, tokens: 1000 }]);
  assert.equal(earliestSafeStart(busy, big, NOW, NOW).notBeforeAt, NOW + 50000);
  // Small calls fill the minute to tpm, not to the burst.
  const half = route([{ at: NOW - 10000, tokens: 6000 }]);
  assert.equal(earliestSafeStart(half, small, NOW, NOW).notBeforeAt, NOW);
  const full = route([{ at: NOW - 10000, tokens: 8000 }]);
  assert.equal(earliestSafeStart(full, small, NOW, NOW).notBeforeAt, NOW + 50000);
});

test("a learned refusal skips the route, the drain pass re-tests it, and a learned success lifts the ceiling", () => {
  const now = Date.now();
  const base = { rpm: 30, tpm: 100000, hard_input_ceiling: 10000, input_token_ratio: 1 };
  const at = (route, raw, options = {}) =>
    earliestSafeStart(route, { input_token_estimate: raw }, now, now, options);
  // Configured ceiling: 9,000 fits, 12,000 does not.
  assert.notEqual(at(base, 9000), null);
  assert.equal(at(base, 12000), null);
  // The route has actually accepted 13,000 provider tokens: the conservative ceiling no longer
  // rejects 12,000.
  const accepted = { ...base, input_accepted_max: 13000, input_accepted_at: now - 1000 };
  assert.notEqual(at(accepted, 12000), null);
  // ...but 14,000 is still above both.
  assert.equal(at(accepted, 14000), null);
  // The route refused 8,000: 8,000 and larger are skipped without calling it, smaller ones go.
  const refused = { ...base, input_rejected_min: 8000, input_rejected_at: now - 1000 };
  assert.equal(at(refused, 8000), null);
  assert.equal(at(refused, 9000), null);
  assert.notEqual(at(refused, 7000), null);
  // The claim's drain pass (ceilingTolerance) re-tests it so a refusal cannot strand a job.
  assert.notEqual(at(refused, 8500, { ceilingTolerance: true }), null);
  // A refusal older than the TTL is forgotten.
  const old = { ...base, input_rejected_min: 8000, input_rejected_at: now - 8 * 24 * 3600 * 1000 };
  assert.notEqual(at(old, 9000), null);
});

test("the size gates use the admission ratio while the reservation keeps the conservative one", () => {
  const now = Date.now();
  const route = { provider: "gemini", rpm: 30, tpm: 14400, burst_tokens: 16000,
    hard_input_ceiling: 14400, input_token_ratio: 1.4 };
  const job = { input_token_estimate: 11_000, max_output_token_estimate: 500 };
  // Conservatively 11,000 x 1.4 = 15,400 > 14,400: refused by the ceiling.
  assert.equal(earliestSafeStart(route, job, now, now, { inputRatio: 1.4 }), null);
  // At the admission ratio 1.15 it is 12,650: admitted, but still reserved at the conservative ratio.
  const start = earliestSafeStart(route, job, now, now, { inputRatio: 1.4, admitRatio: 1.15 });
  assert.notEqual(start, null);
  assert.equal(start.reservation, 15_900);
  // The admission ratio can never exceed the conservative one.
  assert.equal(earliestSafeStart(route, job, now, now, { inputRatio: 1.4, admitRatio: 2.0 }), null);
});

test("a gate object says which limit refused the job or set its start, and changes nothing else", () => {
  const request = { input_token_estimate: 2000, max_output_token_estimate: 8192 };
  // Held by the rolling trailing-minute input window.
  const busy = freshRoute({ provider: "gemini", quota_accounting: "rolling", tpm: 10000,
    burst_tokens: 15000,
    input_window_json: JSON.stringify([{ at: NOW - 1000, tokens: 9000 }]),
    full_token_budget: 1000000 });
  const gate = {};
  const withGate = earliestSafeStart(busy, request, NOW, NOW, { gate });
  assert.equal(gate.binding, "input_window");
  assert.deepEqual(withGate, earliestSafeStart(busy, request, NOW, NOW));
  const window = {};
  assert.equal(routeHasCapacityFor(busy, request, NOW, 30, { gate: window }), false);
  assert.equal(window.wait_ms, 59000);
  // Refused outright: over the configured input ceiling.
  const small = freshRoute({ hard_input_ceiling: 1000, input_token_ratio: 1, burst_tokens: 20000 });
  const refused = {};
  assert.equal(earliestSafeStart(small, request, NOW, NOW, { gate: refused }), null);
  assert.equal(refused.reason, "over_input_ceiling");
});

test("tpm_window_margin_seconds releases a saturated rolling minute later, and only then", () => {
  // One ~11k packet fills a 14.4k minute: the next may start 60s after the last SCHEDULED start.
  // The margin keeps it off the provider's minute boundary, where arrival jitter would put the
  // two packets <60s apart (the 2026-10-19 own_tpm storm on gemma_4_31b_*).
  const big = { input_token_estimate: 9000, max_output_token_estimate: 800 };
  const make = (extra = {}) => freshRoute({
    provider: "gemini", quota_accounting: "rolling", tpm: 14400, burst_tokens: 14400,
    input_token_ratio: 1.2, full_token_budget: 1e9,
    input_window_json: JSON.stringify([{ at: NOW - 20_000, tokens: 10800 }]),
    ...extra,
  });
  const plain = earliestSafeStart(make(), big, NOW, NOW);
  assert.equal(plain.notBeforeAt, NOW + 40_000);
  const gate = {};
  const padded = earliestSafeStart(make({ tpm_window_margin_seconds: 15 }), big, NOW, NOW, { gate });
  assert.equal(padded.notBeforeAt, NOW + 55_000);
  assert.equal(gate.binding, "input_window");
  // A small packet that fits beside the recorded one is not delayed at all.
  const small = { input_token_estimate: 1000, max_output_token_estimate: 800 };
  assert.equal(earliestSafeStart(make({ tpm_window_margin_seconds: 15 }), small, NOW, NOW).notBeforeAt, NOW);
});

test("a rolling own_tpm refusal fills the window for the route's margin span", () => {
  const failedAt = NOW - 61_000;
  const make = (extra = {}) => freshRoute({
    provider: "gemini", quota_accounting: "rolling", tpm: 14400, burst_tokens: 14400,
    full_token_budget: 1e9,
    input_window_json: JSON.stringify([{ at: failedAt, tokens: 14400 }]),
    ...extra,
  });
  const request = { input_token_estimate: 1000, max_output_token_estimate: 800 };
  // The default 60s window has elapsed at 61s; a 15s margin keeps it until 75s.
  assert.equal(earliestSafeStart(make(), request, NOW, NOW).notBeforeAt, NOW);
  assert.equal(
    earliestSafeStart(make({ tpm_window_margin_seconds: 15 }), request, NOW, NOW).notBeforeAt,
    failedAt + 75_000
  );
});

test("tpmWindowMarginMs ignores absent, zero, negative and non-numeric margins", () => {
  for (const value of [undefined, null, 0, -5, "x", NaN]) {
    assert.equal(tpmWindowMarginMs({ tpm_window_margin_seconds: value }), 0);
    assert.equal(tpmWindowSpanMs({ tpm_window_margin_seconds: value }), 60_000);
  }
  assert.equal(tpmWindowMarginMs({ tpm_window_margin_seconds: 15 }), 15_000);
  assert.equal(tpmWindowSpanMs({ tpm_window_margin_seconds: 15 }), 75_000);
  // RPM spacing is a separate knob and must not move.
  assert.equal(minInterRequestGapMs({ rpm: 30, tpm_window_margin_seconds: 15 }), 2000);
});

test("burst above tpm requires a tokenizer count; uncounted jobs cap at tpm", () => {
  const fresh = freshRoute({ provider: "gemini", tpm: 10000, burst_tokens: 16000,
    hard_input_ceiling: 11000, input_token_ratio: 1 });
  const over = job({ input_token_estimate: 10500, max_output_token_estimate: 0 });
  assert.equal(earliestSafeStart(fresh, over, NOW, NOW), null, "uncounted caps at tpm");
  assert.notEqual(earliestSafeStart(fresh, over, NOW, NOW,
    { tokenCountAdmission: true, countedTokens: 10500 }), null, "counted uses reviewed burst");
  // Above the hard ceiling even with a count.
  assert.equal(earliestSafeStart(fresh, job({ input_token_estimate: 12000,
    max_output_token_estimate: 0 }), NOW, NOW,
    { tokenCountAdmission: true, countedTokens: 12000 }), null);
});

test("pending rolling input survives slow starts until lease plus window", () => {
  const route = freshRoute({ provider: "gemini", quota_accounting: "rolling", tpm: 14400,
    burst_tokens: 14400, input_token_ratio: 1, tpm_window_margin_seconds: 15,
    input_window_json: JSON.stringify([
      { at: NOW + 300_000, tokens: 11000, lease_token: "pending" },
    ]),
  });
  const next = job({ input_token_estimate: 11000, max_output_token_estimate: 0 });
  assert.equal(earliestSafeStart(route, next, NOW + 90_000, NOW + 90_000).notBeforeAt,
    NOW + 375_000);
  assert.equal(earliestSafeStart(route, next, NOW + 375_000, NOW + 375_000).notBeforeAt,
    NOW + 375_000, "a lost executor cannot block the route forever");
});

test("providerDailyPoolLimit reads a positive provider rpd and treats anything else as no pool", () => {
  assert.equal(providerDailyPoolLimit({ rpd: 800 }), 800);
  assert.equal(providerDailyPoolLimit(undefined, { provider_rpd: 50 }), 50);
  assert.equal(providerDailyPoolLimit({ rpd: 800 }, { provider_rpd: 50 }), 800);
  for (const bad of [undefined, null, 0, -5, "x", NaN]) {
    assert.equal(providerDailyPoolLimit({ rpd: bad }), null, String(bad));
  }
  assert.equal(providerDailyPoolLimit(undefined, undefined), null);
});

test("providerDailyUsed sums only today's route counts in the provider's timezone", () => {
  const day = zonedDateKey(NOW, "UTC");
  const ledgers = [
    { rpd_day_key: day, rpd_count: 5 },
    { rpd_day_key: day, rpd_count: 7 },
    { rpd_day_key: "1999-01-01", rpd_count: 900 }, // a previous day: already rolled over
    null,
    { rpd_day_key: day, rpd_count: -3 }, // never subtracts
  ];
  assert.equal(providerDailyUsed(ledgers, NOW, "UTC"), 12);
  // The same instant is a different calendar day in another timezone.
  const la = zonedDateKey(NOW, "Pacific/Kiritimati");
  assert.equal(providerDailyUsed([{ rpd_day_key: la, rpd_count: 4 }], NOW, "Pacific/Kiritimati"), 4);
  assert.equal(providerDailyUsed([{ rpd_day_key: day, rpd_count: 4 }], NOW, "Pacific/Kiritimati"), 0);
});

test("providerDailyQuotaReadyAt admits while the pool has room and waits for midnight when spent", () => {
  const route = { reset_timezone: "UTC" };
  assert.equal(providerDailyQuotaReadyAt({ limit: 10, used: 9 }, route, NOW), NOW);
  assert.equal(providerDailyQuotaReadyAt({ limit: 10, used: 10 }, route, NOW), nextZonedMidnightMs(NOW, "UTC"));
  assert.equal(providerDailyQuotaReadyAt({ limit: 10, used: 11 }, route, NOW), nextZonedMidnightMs(NOW, "UTC"));
  assert.equal(providerDailyQuotaReadyAt(null, route, NOW), NOW);
  assert.equal(providerDailyQuotaReadyAt({ limit: 0, used: 5 }, route, NOW), NOW);
});

test("earliestSafeStart waits for the reset when the provider's shared pool is spent", () => {
  const route = freshRoute({ reset_timezone: "UTC" });
  const job = { input_token_estimate: 100, max_output_token_estimate: 50 };
  const open = earliestSafeStart(route, job, NOW, NOW, { providerDaily: { limit: 800, used: 799 } });
  assert.equal(open.notBeforeAt, NOW);
  const gate = {};
  const spent = earliestSafeStart(route, job, NOW, NOW, { providerDaily: { limit: 800, used: 800 }, gate });
  assert.equal(spent.notBeforeAt, nextZonedMidnightMs(NOW, "UTC"));
  assert.equal(gate.binding, "provider_requests_per_day");
  // The route's own ceiling is still honoured independently of the pool.
  const own = earliestSafeStart(
    freshRoute({ reset_timezone: "UTC", rpd: 1, rpd_count: 1, rpd_day_key: zonedDateKey(NOW, "UTC") }),
    job, NOW, NOW, { providerDaily: { limit: 800, used: 1 } }
  );
  assert.equal(own.notBeforeAt, nextZonedMidnightMs(NOW, "UTC"));
});

test("providerMinuteReadyAt: the provider's routes share one minute allowance", () => {
  const pool = (limit, windows, windowMs = 60_500) => ({ limit, windowMs, windows });
  assert.equal(providerMinuteReadyAt(pool(1, []), NOW), NOW);
  assert.equal(providerMinuteReadyAt(pool(null, [{ start: NOW, count: 1 }]), NOW), NOW);
  // A sibling route called 10 s ago holds the account until its window ends.
  assert.equal(providerMinuteReadyAt(pool(1, [{ start: NOW - 10_000, count: 1 }]), NOW), NOW + 50_500);
  assert.equal(providerMinuteReadyAt(pool(1, [{ start: NOW - 61_000, count: 1 }]), NOW), NOW);
  // Refunded (count 0) windows hold nothing.
  assert.equal(providerMinuteReadyAt(pool(1, [{ start: NOW - 1000, count: 0 }]), NOW), NOW);
  // Above a limit of 2, only as many of the oldest windows need to expire as make room.
  assert.equal(providerMinuteReadyAt(
    pool(2, [{ start: NOW - 5000, count: 1 }, { start: NOW - 20_000, count: 1 }]), NOW
  ), NOW - 20_000 + 60_500);
  // A future reservation replaced its route's window, so what that window held is unknown.
  assert.equal(providerMinuteReadyAt(pool(2, [{ start: NOW + 10_000, count: 1 }]), NOW),
    NOW + 70_500);
});
