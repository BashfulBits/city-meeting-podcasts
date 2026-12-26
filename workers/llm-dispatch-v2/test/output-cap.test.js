import test from "node:test";
import assert from "node:assert/strict";
import { LLMSchedulerDO } from "../src/coordinator.js";
import { outputTokensForRoute } from "../src/gateway.js";
import { routeFitsContext } from "../src/routes.js";
import {
  OUTPUT_CAP_FLOOR, OUTPUT_CAP_STEP, OUTPUT_CAP_WINDOW_MS, OUTPUT_CAP_COOLDOWN_MS,
  activeLearnedOutputCap, applyOutputSuccess, applyOutputTimeout, effectiveOutputLimit,
  outputCapForSend, parseOutputCapEvidence, parseOutputSeen, parseOutputSpeeds,
} from "../src/output_cap.js";
import { newRouteRow, parsePackedRoutes } from "../src/packed_state.js";
import { createMockSqlStorage, withTestReservations } from "./helpers.js";

const HOUR = 60 * 60 * 1000;
const DEADLINE_MS = 420_000;
const CONFIGURED_CAP = 65536;
const SLOW_TPS = 65; // 65536 / 65 = 1008 s > 0.9 x 420 s
const FAST_TPS = 500; // 65536 / 500 = 131 s <= 0.9 x 420 s

function speedJson(tps, count = 10, at = 1_000_000) {
  return JSON.stringify(Array.from({ length: count }, (_, i) => [tps, at - i * 1000]));
}

function seededRoute(overrides = {}) {
  return {
    output_context_limit: CONFIGURED_CAP,
    output_cap_learned: 0,
    output_cap_at: 0,
    output_cap_evidence_json: "[]",
    output_cap_speed_json: speedJson(SLOW_TPS),
    output_cap_ok_streak: 0,
    ...overrides,
  };
}

test("learned output cap: 3 sustained near-deadline timeouts lower 15% to a per-route floor", () => {
  const now = 10 * HOUR;
  let route = seededRoute();
  let verdict;
  for (let i = 0; i < 2; i++) {
    verdict = applyOutputTimeout(route, {
      configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS, durationMs: 380_000,
      nowMs: now + i * HOUR,
    });
    assert.equal(verdict.counted, true);
    assert.equal(verdict.lowered, false, `timeout ${i + 1} alone does not drop`);
    Object.assign(route, verdict.fields);
  }
  verdict = applyOutputTimeout(route, {
    configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS, durationMs: 380_000,
    nowMs: now + 2 * HOUR,
  });
  assert.equal(verdict.lowered, true);
  assert.equal(verdict.learnedCap, Math.floor(CONFIGURED_CAP * (1 - OUTPUT_CAP_STEP)));
  Object.assign(route, verdict.fields);
  assert.equal(activeLearnedOutputCap(route, now + 2 * HOUR), 55705);
  assert.equal(effectiveOutputLimit(route, now + 2 * HOUR), 55705);
  assert.equal(outputCapForSend({ ...route, output_cap_learned: 55705 }), 55705);
  assert.equal(parseOutputCapEvidence(route.output_cap_evidence_json).length, 0,
    "evidence resets after a drop");

  // 24 h cooldown: 3 more counted timeouts do not drop again inside 24 h.
  let inCooldown = route;
  for (let i = 0; i < 3; i++) {
    verdict = applyOutputTimeout(inCooldown, {
      configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS, durationMs: 380_000,
      nowMs: now + 2 * HOUR + (i + 1) * HOUR,
    });
    assert.equal(verdict.counted, true);
    assert.equal(verdict.lowered, false);
    assert.equal(verdict.reason, "cooldown");
    inCooldown = { ...inCooldown, ...verdict.fields, output_cap_at: route.output_cap_at };
  }
  // After the cooldown the next counted timeout drops one more step.
  verdict = applyOutputTimeout(inCooldown, {
    configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS, durationMs: 380_000,
    nowMs: now + 2 * HOUR + OUTPUT_CAP_COOLDOWN_MS + 1000,
  });
  assert.equal(verdict.lowered, true);
  assert.equal(verdict.learnedCap, Math.max(OUTPUT_CAP_FLOOR,
    Math.floor(55705 * (1 - OUTPUT_CAP_STEP))));
});

test("learned output cap: floor never raises a smaller configured cap and stopped caps stay put", () => {
  const base = 1_000_000;
  for (const configured of [8000, 16384, 20000]) {
    const floor = Math.min(OUTPUT_CAP_FLOOR, configured);
    let route = seededRoute({ output_context_limit: configured });
    let at = base;
    for (let i = 0; i < 40; i++) {
      at += OUTPUT_CAP_COOLDOWN_MS + 1000;
      route = { ...route, output_cap_speed_json: speedJson(10, 10, at) };
      const verdict = applyOutputTimeout(route, {
        configuredCap: configured, deadlineMs: DEADLINE_MS, durationMs: 380_000, nowMs: at,
      });
      route = { ...route, ...verdict.fields };
      if (route.output_cap_learned > 0) {
        assert.ok(route.output_cap_learned >= floor);
        assert.ok(route.output_cap_learned <= configured);
      }
    }
    assert.equal(effectiveOutputLimit(route, at), floor);
    assert.ok(effectiveOutputLimit(route, at) <= configured);
    // Once at the floor, further evidence never raises or lowers it.
    const atFloor = route.output_cap_learned;
    at += OUTPUT_CAP_COOLDOWN_MS + 1000;
    route = { ...route, output_cap_speed_json: speedJson(10, 10, at) };
    const again = applyOutputTimeout(route, {
      configuredCap: configured, deadlineMs: DEADLINE_MS, durationMs: 380_000, nowMs: at,
    });
    assert.equal(again.lowered, false);
    assert.equal(again.reason, "floor");
    assert.equal((again.fields.output_cap_learned ?? atFloor), atFloor);
  }
  assert.equal(OUTPUT_CAP_FLOOR, 16384);
});

test("learned output cap: speed check, near-deadline gate, dedupe, and window", () => {
  const now = 5 * HOUR;
  const base = { configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS, nowMs: now };
  assert.equal(applyOutputTimeout(seededRoute(), { ...base, durationMs: 300_000 }).reason,
    "near_deadline", "80% of 420 s is 336 s");
  assert.equal(applyOutputTimeout(seededRoute(), { ...base, durationMs: 336_000 }).counted,
    true);
  assert.equal(applyOutputTimeout(seededRoute({ output_cap_speed_json: speedJson(FAST_TPS) }), {
    ...base, durationMs: 380_000,
  }).reason, "speed_feasible");
  assert.equal(applyOutputTimeout(seededRoute({ output_cap_speed_json: "[]" }), {
    ...base, durationMs: 380_000,
  }).reason, "insufficient_speed_samples");

  let route = seededRoute();
  const first = applyOutputTimeout(route, { ...base, durationMs: 380_000, eventId: "probe:1" });
  assert.equal(first.counted, true);
  route = { ...route, ...first.fields };
  const dup = applyOutputTimeout(route, {
    configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS, nowMs: now,
    durationMs: 380_000, eventId: "probe:1",
  });
  assert.equal(dup.reason, "duplicate");
  assert.equal(dup.changed, false);
  // Outside 72 h the old evidence expires and does not count toward the gate.
  const later = now + OUTPUT_CAP_WINDOW_MS + 1000;
  const stale = applyOutputTimeout(route, {
    configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS, durationMs: 380_000, nowMs: later,
  });
  assert.equal(stale.counted, true);
  assert.equal(stale.lowered, false);
  assert.equal(parseOutputCapEvidence(stale.fields.output_cap_evidence_json).length, 1);
  // 7 quiet days expire the learned cap without a write.
  const relaxed = seededRoute({ output_cap_learned: 55705, output_cap_at: now });
  assert.equal(activeLearnedOutputCap(relaxed, now + 7 * 24 * HOUR + 1), 0);
  assert.equal(effectiveOutputLimit(relaxed, now + 7 * 24 * HOUR + 1), CONFIGURED_CAP);
});

test("learned output cap: an expired cap does not reactivate with fresh evidence", () => {
  const now = 10 * 24 * HOUR;
  let route = seededRoute({
    output_cap_learned: 55705, output_cap_at: now - 8 * 24 * HOUR,
    output_cap_speed_json: speedJson(SLOW_TPS, 10, now),
  });
  assert.equal(activeLearnedOutputCap(route, now), 0);
  const first = applyOutputTimeout(route, {
    configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS, durationMs: 380_000, nowMs: now,
  });
  assert.equal(first.counted, true);
  assert.equal(first.lowered, false);
  route = { ...route, ...first.fields };
  assert.equal(route.output_cap_learned, 0, "expired cap is cleared before fresh evidence");
  assert.equal(route.output_cap_at, 0);
  assert.equal(activeLearnedOutputCap(route, now), 0);
  assert.equal(effectiveOutputLimit(route, now), CONFIGURED_CAP);
  assert.equal(parseOutputCapEvidence(route.output_cap_evidence_json).length, 1);
});

test("learned output cap: processed event ids stay deduplicated after a drop", () => {
  const now = 10 * HOUR;
  let route = seededRoute();
  const base = { configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS, durationMs: 380_000 };
  for (let i = 1; i <= 3; i++) {
    const verdict = applyOutputTimeout(route, {
      ...base, nowMs: now + i * 1000, occurredAtMs: now + i * 1000, eventId: `probe:${i}`,
    });
    route = { ...route, ...verdict.fields };
    if (i === 3) assert.equal(verdict.lowered, true);
  }
  assert.equal(parseOutputCapEvidence(route.output_cap_evidence_json).length, 0);
  assert.equal(parseOutputSeen(route.output_cap_seen_json).length, 3);
  // Replays remain duplicates after the 24 h cooldown and cannot count toward the next step.
  const later = now + OUTPUT_CAP_COOLDOWN_MS + HOUR;
  for (let i = 1; i <= 3; i++) {
    const replay = applyOutputTimeout(route, {
      ...base, nowMs: later, occurredAtMs: later, eventId: `probe:${i}`,
    });
    assert.equal(replay.reason, "duplicate");
    assert.equal(replay.lowered, false);
  }
  const fresh = applyOutputTimeout(route, {
    ...base, nowMs: later, occurredAtMs: later, eventId: "probe:4",
  });
  assert.equal(fresh.lowered, false);
  assert.equal(fresh.reason, "insufficient_events");
  assert.equal(parseOutputCapEvidence(fresh.fields.output_cap_evidence_json).length, 1);
});

test("learned output cap: an incoming timeout older than 72 h is ignored", () => {
  const now = 10 * 24 * HOUR;
  let route = seededRoute({ output_cap_speed_json: speedJson(SLOW_TPS, 10, now) });
  const base = { configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS, durationMs: 380_000 };
  for (let i = 1; i <= 2; i++) {
    const verdict = applyOutputTimeout(route, {
      ...base, nowMs: now, occurredAtMs: now - i * HOUR, eventId: `recent:${i}`,
    });
    assert.equal(verdict.counted, true);
    route = { ...route, ...verdict.fields };
  }
  const stale = applyOutputTimeout(route, {
    ...base, nowMs: now, occurredAtMs: now - OUTPUT_CAP_WINDOW_MS - 1, eventId: "stale:1",
  });
  assert.equal(stale.counted, false);
  assert.equal(stale.changed, false);
  assert.equal(stale.reason, "stale");
  assert.equal(stale.lowered, false);
  assert.equal(parseOutputCapEvidence(route.output_cap_evidence_json).length, 2);
});

test("learned output cap: recovery waits for the 24 h cooldown", () => {
  const now = 10 * HOUR;
  let route = seededRoute({ output_cap_learned: 55705, output_cap_at: now });
  const sample = { configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS,
    outputTokens: 52_000, durationMs: 200_000 };
  for (let i = 1; i <= 3; i++) {
    const verdict = applyOutputSuccess(route, { ...sample, nowMs: now + i * HOUR });
    assert.equal(verdict.raised, false);
    route = { ...route, ...verdict.fields };
  }
  assert.equal(route.output_cap_ok_streak, 3);
  assert.equal(route.output_cap_learned, 55705);
  assert.equal(parseOutputSpeeds(route.output_cap_speed_json).length >= 3, true);
  const raised = applyOutputSuccess(route, {
    ...sample, nowMs: now + OUTPUT_CAP_COOLDOWN_MS + 1,
  });
  assert.equal(raised.raised, true);
  assert.equal(raised.fields.output_cap_learned, Math.round(55705 * 1.15));
});

test("learned output cap: 3 fast full-cap successes raise 15%, then clear at configured", () => {
  const now = 20 * HOUR;
  let route = seededRoute({
    output_cap_learned: 55705, output_cap_at: now - OUTPUT_CAP_COOLDOWN_MS - HOUR,
  });
  const sample = { configuredCap: CONFIGURED_CAP, deadlineMs: DEADLINE_MS,
    outputTokens: 52_000, durationMs: 200_000, nowMs: now };
  let verdict = applyOutputSuccess(route, sample);
  assert.equal(verdict.raised, false);
  assert.equal(verdict.fields.output_cap_ok_streak, 1);
  route = { ...route, ...verdict.fields };
  verdict = applyOutputSuccess(route, sample);
  assert.equal(verdict.raised, false);
  route = { ...route, ...verdict.fields };
  verdict = applyOutputSuccess(route, sample);
  assert.equal(verdict.raised, true);
  assert.equal(verdict.fields.output_cap_learned, Math.round(55705 * 1.15));
  assert.equal(verdict.fields.output_cap_ok_streak, 0);
  route = { ...route, ...verdict.fields };
  // A slow success below 90% of the learned cap or above 60% of the deadline does not raise.
  const belowCap = applyOutputSuccess(route, { ...sample, outputTokens: 40_000 });
  assert.equal(belowCap.fields.output_cap_ok_streak ?? route.output_cap_ok_streak, 0);
  const late = applyOutputSuccess(route, { ...sample, durationMs: 253_000 });
  assert.equal(late.fields.output_cap_ok_streak ?? route.output_cap_ok_streak, 0);
  // Three more qualifying successes clear the learned cap at the configured cap.
  for (let i = 0; i < 3; i++) {
    verdict = applyOutputSuccess(route, {
      ...sample, outputTokens: 60_000, nowMs: now + OUTPUT_CAP_COOLDOWN_MS + HOUR + i,
    });
    route = { ...route, ...verdict.fields };
  }
  assert.equal(route.output_cap_learned, 0);
  assert.equal(effectiveOutputLimit(route, now + 10), CONFIGURED_CAP);
  // Speed samples are validated, ring-bounded, and time-windowed.
  assert.equal(parseOutputSpeeds(JSON.stringify([["x", 1], [50, 2], [0, 3], [70, 4]])).length, 2);
});

test("gateway send cap and route admission use the min of configured and learned cap", () => {
  const payload = { max_tokens: 100, max_tokens_mode: "route_max" };
  const route = { output_context_limit: CONFIGURED_CAP, output_cap_learned: 55705 };
  assert.equal(outputTokensForRoute(payload, route, 1000), 55705);
  assert.equal(outputTokensForRoute(payload, { ...route, output_cap_learned: 0 }, 1000),
    CONFIGURED_CAP);
  assert.equal(outputTokensForRoute(payload, { ...route, output_context_limit: 8000,
    output_cap_learned: 55705 }, 1000), 8000);
  assert.equal(outputTokensForRoute(payload, {
    ...route, input_context_limit: 100_000,
  }, 60_000), 40_000, "learned cap also bounds the input room");
  const small = { input_context_limit: 64000, output_context_limit: 4096 };
  assert.equal(routeFitsContext(small, 500, 5000), false);
  assert.equal(routeFitsContext(small, 500, 4000), true);
  const limited = { ...small, output_context_limit: CONFIGURED_CAP };
  assert.equal(routeFitsContext(limited, 500, 50_000), true);
  assert.equal(routeFitsContext(limited, 500, 50_000, {
    route: { ...limited, output_cap_learned: 30_000, output_cap_at: Date.now() },
    now: Date.now(),
  }), false, "a learned cap rejects an otherwise over-cap job");
  assert.equal(routeFitsContext(small, 500, 4000, {
    route: { output_cap_learned: 30_000, output_cap_at: Date.now() },
    now: Date.now(),
  }), true, "ledger-only sizing keeps the configured output limit");
});

test("packed route rows without the new fields default them, and keep valid values", () => {
  const base = newRouteRow("r", 0, 0);
  for (const key of Object.keys(base)) {
    if (key.startsWith("output_cap_")) delete base[key];
  }
  const missing = parsePackedRoutes(JSON.stringify({ r: base }));
  assert.equal(missing.r.output_cap_learned, 0);
  assert.equal(missing.r.output_cap_evidence_json, "[]");
  assert.equal(missing.r.output_cap_seen_json, "[]");
  assert.equal(missing.r.output_cap_speed_json, "[]");
  assert.equal(missing.r.output_cap_ok_streak, 0);
  const present = parsePackedRoutes(JSON.stringify({ r: {
    ...base, output_cap_learned: 55705, output_cap_at: 123,
    output_cap_evidence_json: '[{"at":123,"source":"worker"}]',
    output_cap_speed_json: "[[65,123]]", output_cap_ok_streak: 2,
  } }));
  assert.equal(present.r.output_cap_learned, 55705);
  assert.equal(present.r.output_cap_ok_streak, 2);
});

// ---- Coordinator integration ------------------------------------------------------------------

const MODEL = "solo/one";
const ROUTE = "solo-a";
const CATALOG = {
  model_aliases: {},
  model_routes_map: { [MODEL]: [ROUTE] },
  routes_by_id: {
    [ROUTE]: {
      model: MODEL, provider: "solo", upstream_model: ROUTE, rpm: 1000, rpd: 100000,
      free: true, input_context_limit: 64000, output_context_limit: CONFIGURED_CAP,
      response_timeout_seconds: 420,
    },
  },
};
const BASE_ENV = {
  MAX_JOBS_PER_UTC_DAY: "10000", MAX_BUNDLE_JOBS: "4", MAX_JOBS_PER_ROUTE_PER_BUNDLE: "4",
  MAX_CONCURRENT_ROUTE_LANES: "5", MAX_ACTIVE_BUNDLES: "4", MAX_IN_FLIGHT_LLM_CALLS: "8",
  MAX_BUNDLES_PER_UTC_DAY: "1000", MAX_QUEUE_WAIT_SECONDS: "86400",
  LEASE_DURATION_SECONDS: "840", MAX_429_RETRIES: "1", MAX_429_BACKOFF_SECONDS: "5",
  ESTIMATED_CALL_DURATION_CEILING_SECONDS: "5",
};
const LIMITS = Object.freeze({ maxJobs: 200, maxModelRows: 400, maxGroups: 200, maxProviders: 20,
  maxStateRows: 500, reserveOtherWrites: 1000 });

function make(t, shared = createMockSqlStorage()) {
  const clock = { value: Date.UTC(2026, 11, 1, 12) };
  t.mock.method(Date, "now", () => clock.value);
  const env = withTestReservations({
    ...BASE_ENV, DISPATCH_LIMITS_OVERRIDE: CATALOG, MAX_RESPONSE_SECONDS: "720",
  });
  const coordinator = new LLMSchedulerDO({ storage: shared.storage }, env);
  return { coordinator, clock, ...shared };
}

let jobSeq = 0;
function newJob() {
  jobSeq += 1;
  const id = `cap-job-${jobSeq}`;
  return {
    id, idempotency_key: `key-${id}`, request_digest: `digest-${id}`,
    policy_json: JSON.stringify({ allowed_models: [MODEL] }), prompt_family: "notes",
    input_token_estimate: 500, max_output_token_estimate: 200,
    payload_key: `payloads/${id}/request.json`,
  };
}

async function claimOne(f) {
  await f.coordinator.enqueueBatch([newJob()]);
  const plan = await f.coordinator.claimDispatchWindow(f.clock.value, 25);
  assert.equal(plan.jobs.length, 1,
    `the single route should admit the job: ${JSON.stringify(plan.diagnostics || {})}`);
  return plan;
}

function resultFor(planned, fields) {
  const now = Date.now();
  return {
    job_id: planned.id, lease_token: planned.lease_token, attempt_id: `att-${planned.id}-${now}`,
    planned_at: planned.not_before_at, actual_start_at: now, actual_end_at: now + 60_000,
    observed_input_tokens: 400, observed_output_tokens: 5000,
    result_key: `results/${planned.id}.json`, outcome: "success", provider_status_code: 200,
    ...fields,
  };
}

async function settleOne(f, plan, fields) {
  await f.coordinator.completeBatch(plan.bundle_id, plan.execution_token,
    plan.jobs.map(planned => resultFor(planned, fields)));
}

async function primeSpeed(f, count = 10) {
  for (let i = 0; i < count; i++) {
    const plan = await claimOne(f);
    await settleOne(f, plan, {
      actual_start_at: f.clock.value, actual_end_at: f.clock.value + 60_000,
      observed_output_tokens: 5000,
    });
    f.clock.value += 60_000;
  }
}

async function timeoutOnce(f, fields) {
  const plan = await claimOne(f);
  const claimedAt = f.clock.value;
  f.clock.value += 31 * 60_000; // settle after the simulated call
  await settleOne(f, plan, {
    outcome: "retryable_error", failure_class: "provider_response_timeout",
    provider_status_code: null, observed_output_tokens: null,
    actual_start_at: claimedAt, actual_end_at: claimedAt + 380_000,
    ...fields,
  });
  // One timeout event per cycle: clear the requeued job so the next cycle is a fresh call.
  f.sql.exec("UPDATE jobs SET state='failed' WHERE state='queued'");
  f.clock.value += 61 * 60_000; // past the route's timeout cooldown and top health rung
}

const routeRow = (f) => f.coordinator._routeRow(ROUTE);

test("Worker settlements: short timeouts do not count; 3 near-deadline timeouts lower the cap", async t => {
  const f = make(t);
  await primeSpeed(f);
  const primed = routeRow(f);
  assert.equal(parseOutputSpeeds(primed.output_cap_speed_json).length >= 10, true);
  assert.equal(activeLearnedOutputCap(primed, f.clock.value), 0);

  // A short abort (below 80% of 420 s) is not length-related evidence.
  await timeoutOnce(f, { actual_start_at: f.clock.value, actual_end_at: f.clock.value + 300_000 });
  assert.equal(parseOutputCapEvidence(routeRow(f).output_cap_evidence_json).length, 0);
  assert.equal(activeLearnedOutputCap(routeRow(f), f.clock.value), 0);

  // Three near-deadline deadline aborts in 72 h lower one 15% step.
  for (let i = 0; i < 3; i++) await timeoutOnce(f);
  const lowered = routeRow(f);
  assert.equal(lowered.output_cap_learned, 55705);
  assert.equal(parseOutputCapEvidence(lowered.output_cap_evidence_json).length, 0);
  const stats = await f.coordinator.routeInventoryStats(f.clock.value);
  const stat = stats.routes.all.find(r => r.route_id === ROUTE);
  assert.deepEqual(
    [stat.output_cap_configured, stat.output_cap_learned, stat.output_cap_effective],
    [CONFIGURED_CAP, 55705, 55705]
  );
  // The next claim carries the learned cap to the executor, which sends the min.
  const plan = await claimOne(f);
  assert.equal(plan.jobs[0].output_cap_learned, 55705);
  await settleOne(f, plan, { actual_start_at: f.clock.value, actual_end_at: f.clock.value + 5000 });
});

test("Worker settlements: gateway 524 near deadline counts, and fast routes ignore stalls", async t => {
  const f = make(t);
  await primeSpeed(f);
  const plan = await claimOne(f);
  const claimedAt = f.clock.value;
  f.clock.value += 31 * 60_000;
  await settleOne(f, plan, {
    outcome: "retryable_error", failure_class: "server_error", provider_status_code: 524,
    observed_output_tokens: null, actual_start_at: claimedAt, actual_end_at: claimedAt + 380_000,
  });
  assert.equal(parseOutputCapEvidence(routeRow(f).output_cap_evidence_json).length, 1);

  // A fast route's rare stall is excluded by the median speed check.
  const g = make(t);
  for (let i = 0; i < 10; i++) {
    const p = await claimOne(g);
    await settleOne(g, p, {
      actual_start_at: g.clock.value, actual_end_at: g.clock.value + 10_000,
      observed_output_tokens: 5000,
    });
    g.clock.value += 60_000;
  }
  for (let i = 0; i < 4; i++) await timeoutOnce(g);
  assert.equal(parseOutputCapEvidence(routeRow(g).output_cap_evidence_json).length, 0);
  assert.equal(activeLearnedOutputCap(routeRow(g), g.clock.value), 0);
});

test("Worker settlements: 3 fast full-cap successes raise a learned cap one step", async t => {
  const f = make(t);
  await primeSpeed(f);
  for (let i = 0; i < 3; i++) await timeoutOnce(f);
  assert.equal(routeRow(f).output_cap_learned, 55705);
  // The successes are fast enough (200 s <= 60% of 420 s) and fill >= 90% of the learned cap.
  for (let i = 0; i < 3; i++) {
    f.clock.value += HOUR;
    const plan = await claimOne(f);
    await settleOne(f, plan, {
      actual_start_at: f.clock.value, actual_end_at: f.clock.value + 200_000,
      observed_output_tokens: 52_000,
    });
    assert.equal(routeRow(f).output_cap_learned, 55705, "cooldown blocks the raise");
  }
  assert.equal(routeRow(f).output_cap_ok_streak, 3);
  f.clock.value = routeRow(f).output_cap_at + OUTPUT_CAP_COOLDOWN_MS + 1000;
  const plan = await claimOne(f);
  await settleOne(f, plan, {
    actual_start_at: f.clock.value, actual_end_at: f.clock.value + 200_000,
    observed_output_tokens: 52_000,
  });
  const row = routeRow(f);
  assert.equal(row.output_cap_learned, Math.round(55705 * 1.15));
  assert.equal(row.output_cap_ok_streak, 0);
});

test("probe evidence endpoint applies the same rule and dedupes event_id", async t => {
  const f = make(t);
  f.coordinator._transactionSync(() => {
    f.coordinator._getOrCreateRouteLedger(ROUTE, f.clock.value, CATALOG.routes_by_id[ROUTE]);
    f.coordinator._updateRoute(ROUTE, {
      output_cap_speed_json: speedJson(SLOW_TPS, 10, f.clock.value),
    });
  });
  const now = f.clock.value;
  const event = (id, overrides = {}) => ({
    route_id: ROUTE, event_id: id, duration_ms: 380_000, timeout_ms: DEADLINE_MS,
    occurred_at_ms: now, source: "probe", ...overrides,
  });
  const first = await f.coordinator.recordOutputTimeouts([
    event("probe:1"), event("probe:1"), event("probe:2"),
  ], now);
  assert.equal(first.results[0].counted, true);
  assert.equal(first.results[1].reason, "duplicate");
  assert.equal(first.results[2].counted, true);
  assert.equal(routeRow(f).output_cap_learned, 0);
  const third = await f.coordinator.recordOutputTimeouts([event("probe:3")], now + 1000);
  assert.equal(third.results[0].lowered, true);
  assert.equal(routeRow(f).output_cap_learned, 55705);
  // A replay after the drop is a duplicate and does not lower again.
  const replay = await f.coordinator.recordOutputTimeouts([
    event("probe:3", { occurred_at_ms: now + 2000 }),
  ], now + 2000);
  assert.equal(replay.results[0].lowered, false);
  assert.equal(replay.results[0].reason, "duplicate");
  assert.equal(routeRow(f).output_cap_learned, 55705);
  const unknown = await f.coordinator.recordOutputTimeouts([event("probe:x", { route_id: "nope" })], now);
  assert.equal(unknown.results[0].reason, "unknown_route");
});

test("probe evidence endpoint refuses at row stop and rejects prototype route ids", async t => {
  const f = make(t);
  f.coordinator._transactionSync(() => {
    f.coordinator._getOrCreateRouteLedger(ROUTE, f.clock.value, CATALOG.routes_by_id[ROUTE]);
    f.coordinator._updateRoute(ROUTE, {
      output_cap_speed_json: speedJson(SLOW_TPS, 10, f.clock.value),
    });
  });
  const now = f.clock.value;
  const proto = await f.coordinator.recordOutputTimeouts([
    { route_id: "constructor", event_id: "probe:proto", duration_ms: 380_000,
      timeout_ms: DEADLINE_MS, occurred_at_ms: now },
  ], now);
  assert.equal(proto.results[0].reason, "unknown_route");
  assert.equal(f.coordinator._routeRow("constructor"), undefined);

  const day = new Date(now).toISOString().slice(0, 10);
  f.coordinator._transactionSync(() => f.sql.exec(
    "UPDATE scheduler SET rows_written_today = 99000, utc_day = ? WHERE id = 1", day
  ));
  const refused = await f.coordinator.recordOutputTimeouts([
    { route_id: ROUTE, event_id: "probe:budget", duration_ms: 380_000,
      timeout_ms: DEADLINE_MS, occurred_at_ms: now },
  ], now);
  assert.equal(refused.ok, false);
  assert.equal(refused.error, "daily_row_budget");
  assert.equal(parseOutputCapEvidence(routeRow(f).output_cap_evidence_json).length, 0);
});

test("packed ledger: timeout evidence and stats work on the packed route row", async t => {
  const f = make(t);
  const plan = await claimOne(f);
  await settleOne(f, plan, {
    actual_start_at: f.clock.value, actual_end_at: f.clock.value + 60_000,
    observed_output_tokens: 5000,
  });
  f.clock.value += 60_000;
  await f.coordinator.pauseDispatch({ scope: "global", seconds: 3600 }, f.clock.value - 960_000);
  f.coordinator._transactionSync(() =>
    f.coordinator._stagePackedCutover(f.clock.value, LIMITS));
  await f.coordinator.resumeDispatch({ scope: "global" }, f.clock.value);
  f.coordinator._transactionSync(() => {
    f.coordinator._getOrCreateRouteLedger(ROUTE, f.clock.value, CATALOG.routes_by_id[ROUTE]);
    f.coordinator._updateRoute(ROUTE, {
      output_cap_speed_json: speedJson(SLOW_TPS, 10, f.clock.value),
    });
  });
  const now = f.clock.value;
  await f.coordinator.recordOutputTimeouts([
    { route_id: ROUTE, event_id: "packed:1", duration_ms: 380_000, timeout_ms: DEADLINE_MS, occurred_at_ms: now },
    { route_id: ROUTE, event_id: "packed:2", duration_ms: 380_000, timeout_ms: DEADLINE_MS, occurred_at_ms: now },
    { route_id: ROUTE, event_id: "packed:3", duration_ms: 380_000, timeout_ms: DEADLINE_MS, occurred_at_ms: now },
  ], now);
  const row = routeRow(f);
  assert.equal(row.output_cap_learned, 55705);
  const stats = await f.coordinator.routeInventoryStats(now);
  const stat = stats.routes.all.find(r => r.route_id === ROUTE);
  assert.equal(stat.output_cap_effective, 55705);
  // Reloading the packed rows preserves the new fields.
  assert.equal(parsePackedRoutes(JSON.stringify({ [ROUTE]: row }))[ROUTE].output_cap_learned, 55705);
});
