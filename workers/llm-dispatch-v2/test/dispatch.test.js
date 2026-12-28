import { routesEligibleFor, turnedRouteIds } from "../src/routes.js";
import test from "node:test";
import assert from "node:assert/strict";
import { LLMSchedulerDO } from "../src/coordinator.js";
import { zonedDateKey } from "../src/pacing.js";
import { ROWS_PER_BUNDLE, ROWS_PER_LEASE_WORST } from "../src/write_budget.js";
import TUNING from "../src/dispatch_tuning.json" with { type: "json" };
import {
  activeBundles, createMockSqlStorage, insertActiveBundle, withTestReservations,
} from "./helpers.js";

const TEST_CATALOG = {
  model_aliases: {},
  model_routes_map: {
    "gemini/gemini-flash-lite": ["route-a", "route-b"],
    "mistral/mistral-small": ["route-c"],
  },
  routes_by_id: {
    "route-a": {
      provider: "gemini",
      upstream_model: "gemini-flash-lite",
      rpm: 15,
      rpd: 500,
      tpm: 250000,
      free: true,
      input_context_limit: 1048576,
      output_context_limit: 65536,
    },
    "route-b": {
      provider: "gemini",
      upstream_model: "gemini-flash-lite",
      rpm: 15,
      rpd: 500,
      tpm: 250000,
      free: true,
      input_context_limit: 1048576,
      output_context_limit: 65536,
    },
    "route-c": {
      provider: "mistral",
      upstream_model: "mistral-small",
      rpm: 60,
      rpd: 10000,
      tpm: 500000,
      free: true,
      input_context_limit: 32000,
      output_context_limit: 8000,
    },
  },
};

/** Hold Date at noon UTC today. A test that claims minutes apart would otherwise cross into the
 * next quota day when run just before midnight, resetting the counters it asserts on. */
function pinNoon(t) {
  t.mock.timers.enable({ apis: ["Date"], now: new Date().setUTCHours(12, 0, 0, 0) });
}

function makeCoordinator(envOverrides = {}) {
  const { sql, storage } = createMockSqlStorage();
  const env = {
    MAX_JOBS_PER_UTC_DAY: "10000",
    MAX_BUNDLE_JOBS: "4",
    MAX_JOBS_PER_ROUTE_PER_BUNDLE: "4",
    MAX_CONCURRENT_ROUTE_LANES: "5",
    MAX_ACTIVE_BUNDLES: "2",
    MAX_IN_FLIGHT_LLM_CALLS: "8",
    MAX_BUNDLES_PER_UTC_DAY: "1000",
    MAX_QUEUE_WAIT_SECONDS: "3600",
    LEASE_DURATION_SECONDS: "840",
    MAX_429_RETRIES: "1",
    MAX_429_BACKOFF_SECONDS: "5",
    ESTIMATED_CALL_DURATION_CEILING_SECONDS: "5",
    DISPATCH_LIMITS_OVERRIDE: TEST_CATALOG,
    ...envOverrides,
  };
  return { coordinator: new LLMSchedulerDO({ storage }, withTestReservations(env)), sql };
}

function makeJob(id, overrides = {}) {
  return {
    id,
    idempotency_key: `key-${id}`,
    request_digest: `digest-${id}`,
    policy_json: JSON.stringify({ allowed_models: ["gemini/gemini-flash-lite"], allow_paid: false }),
    prompt_family: "tags",
    input_token_estimate: 500,
    max_output_token_estimate: 200,
    payload_key: `payloads/${id}/request.json`,
    ...overrides,
  };
}

test("claimDispatchWindow returns an empty plan when nothing is queued", async () => {
  const { coordinator } = makeCoordinator();
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(plan.bundle_id, null);
  assert.deepEqual(plan.jobs, []);
  assert.equal(plan.claim_reason, "no_queued_work");
  assert.equal(plan.claim_diagnostics.queued_jobs, 0);
});

test("claimDispatchWindow claims a queued job and leases it", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1")]);

  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.ok(plan.bundle_id);
  assert.ok(plan.execution_token);
  assert.equal(plan.jobs.length, 1);
  const claimed = plan.jobs[0];
  assert.equal(claimed.id, "j1");
  assert.equal(claimed.payload_key, "payloads/j1/request.json");
  assert.ok(claimed.lease_token);
  assert.ok(["route-a", "route-b"].includes(claimed.route_id));
  assert.equal(claimed.wait_ms, 0); // fresh route, no prior usage
  assert.ok(claimed.token_reservation >= 500);

  const rows = [...sql.exec("SELECT state, lease_token, bundle_id FROM jobs WHERE id = 'j1'")];
  assert.equal(rows[0].state, "leased");
  assert.equal(rows[0].lease_token, claimed.lease_token);
  assert.equal(rows[0].bundle_id, plan.bundle_id);
});

test("claimDispatchWindow respects MAX_BUNDLE_JOBS", async () => {
  const { coordinator } = makeCoordinator({ MAX_BUNDLE_JOBS: "2" });
  await coordinator.enqueueBatch([
    makeJob("j1"),
    makeJob("j2"),
    makeJob("j3"),
    makeJob("j4"),
  ]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(plan.jobs.length, 2);
});

test("claimDispatchWindow prefers priority=0 jobs ahead of priority=1", async () => {
  const { coordinator } = makeCoordinator({ MAX_BUNDLE_JOBS: "1" });
  await coordinator.enqueueBatch([
    makeJob("low", { priority: 1 }),
    makeJob("high", { priority: 0 }),
  ]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(plan.jobs.length, 1);
  assert.equal(plan.jobs[0].id, "high");
});

test("claimDispatchWindow paces same-route jobs by the RPM inter-request gap", async () => {
  // Force both jobs onto the same route by using a model with only one eligible route.
  const { coordinator } = makeCoordinator({ MAX_BUNDLE_JOBS: "4" });
  await coordinator.enqueueBatch([
    makeJob("j1", {
      policy_json: JSON.stringify({ allowed_models: ["mistral/mistral-small"], allow_paid: false }),
    }),
    makeJob("j2", {
      policy_json: JSON.stringify({ allowed_models: ["mistral/mistral-small"], allow_paid: false }),
    }),
  ]);
  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(plan.jobs.length, 2);
  assert.equal(plan.jobs[0].route_id, "route-c");
  assert.equal(plan.jobs[1].route_id, "route-c");
  // route-c has rpm=60 -> 1000ms min gap; second job must not start before the first's slot + gap.
  assert.equal(plan.jobs[1].min_inter_request_gap_ms, 1000);
  assert.ok(plan.jobs[1].not_before_at >= plan.jobs[0].not_before_at + 1000);
});

test(
  "claimDispatchWindow preserves a route's request-start safety margin across bundles",
  async () => {
    const catalog = structuredClone(TEST_CATALOG);
    Object.assign(catalog.routes_by_id["route-c"], {
      rpm: 1,
      request_start_margin_seconds: 2,
    });
    const { coordinator } = makeCoordinator({
      DISPATCH_LIMITS_OVERRIDE: catalog,
      MAX_BUNDLE_JOBS: "1",
    });
    await coordinator.enqueueBatch([
      makeJob("first", {
        policy_json: JSON.stringify({
          allowed_models: ["mistral/mistral-small"],
          allow_paid: false,
        }),
      }),
      makeJob("second", {
        policy_json: JSON.stringify({
          allowed_models: ["mistral/mistral-small"],
          allow_paid: false,
        }),
      }),
    ]);

    const now = Date.now();
    const first = await coordinator.claimDispatchWindow(now, 25);
    assert.equal(first.jobs.length, 1);
    assert.equal((await coordinator.claimDispatchWindow(now + 60_000, 25)).jobs.length, 0);
    assert.equal((await coordinator.claimDispatchWindow(now + 62_000, 25)).jobs.length, 1);
  }
);

test("claimDispatchWindow never opens more than MAX_CONCURRENT_ROUTE_LANES distinct lanes", async () => {
  const { coordinator } = makeCoordinator({ MAX_CONCURRENT_ROUTE_LANES: "1", MAX_BUNDLE_JOBS: "4" });
  await coordinator.enqueueBatch([makeJob("j1"), makeJob("j2"), makeJob("j3")]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const distinctRoutes = new Set(plan.jobs.map((j) => j.route_id));
  assert.equal(distinctRoutes.size, 1);
});

test("claimDispatchWindow returns empty once MAX_ACTIVE_BUNDLES is reached", async () => {
  const { coordinator } = makeCoordinator({ MAX_ACTIVE_BUNDLES: "1", MAX_BUNDLE_JOBS: "1" });
  await coordinator.enqueueBatch([makeJob("j1"), makeJob("j2")]);
  const now = Date.now();
  const first = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(first.jobs.length, 1);
  const second = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(second.bundle_id, null); // one active (uncompleted) bundle already outstanding
  assert.equal(second.claim_reason, "active_bundle_limit");
});

test("claimDispatchWindow reaps a bundle whose lease expired without completeBatch, freeing its MAX_ACTIVE_BUNDLES slot", async () => {
  const { coordinator, sql } = makeCoordinator({
    MAX_ACTIVE_BUNDLES: "1",
    MAX_BUNDLE_JOBS: "1",
    LEASE_DURATION_SECONDS: "1",
  });
  await coordinator.enqueueBatch([makeJob("j1")]);

  const start = Date.now();
  const stuck = await coordinator.claimDispatchWindow(start, 25);
  assert.equal(stuck.jobs.length, 1);
  // Simulate an executor that never called completeBatch (crash, eviction, uncaught error):
  // the bundle stays 'active' and its job stays 'leased' with nothing else to move either.

  // Before the lease expires, the stuck bundle still correctly blocks new claims.
  const tooSoon = await coordinator.claimDispatchWindow(start + 500, 25);
  assert.equal(tooSoon.bundle_id, null);

  // Once its lease has expired, the next call must reap the stuck bundle and its leased job
  // instead of returning empty forever.
  const after = start + 2000;
  const recovered = await coordinator.claimDispatchWindow(after, 25);
  assert.ok(recovered.bundle_id);
  assert.notEqual(recovered.bundle_id, stuck.bundle_id);
  assert.equal(recovered.jobs.length, 1);
  assert.equal(recovered.jobs[0].id, "j1");

  // The expired bundle is gone; only the recovering claim's bundle is active.
  assert.deepEqual(Object.keys(activeBundles(sql)), [recovered.bundle_id]);
});

test("a claim counts the attempt; attemptStarted is a write-free compatibility check", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1")]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const job = plan.jobs[0];
  assert.equal(sql.exec("SELECT attempts FROM jobs WHERE id = 'j1'")[0].attempts, 1);
  assert.equal(typeof job.lease_expires_at, "number");

  const rowsBefore = sql.exec("SELECT rows_written_today FROM scheduler")[0].rows_written_today;
  assert.equal((await coordinator.attemptStarted(job.id, job.lease_token)).fenced, true);
  assert.equal((await coordinator.attemptStarted(job.id, "wrong-lease-token")).fenced, false);
  assert.equal(sql.exec("SELECT attempts FROM jobs WHERE id = 'j1'")[0].attempts, 1);
  assert.equal(
    sql.exec("SELECT rows_written_today FROM scheduler")[0].rows_written_today,
    rowsBefore
  );
});

test("a result that never reached a provider gives its claimed attempt back", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1")]);
  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 25);
  const job = plan.jobs[0];
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [{
    job_id: job.id, lease_token: job.lease_token, attempt_id: "late-1",
    planned_at: job.not_before_at, actual_start_at: null, actual_end_at: null,
    outcome: "deferred_late",
  }]);
  const row = sql.exec("SELECT state, attempts FROM jobs WHERE id = 'j1'")[0];
  assert.equal(row.state, "queued");
  assert.equal(row.attempts, 0);
});

test("authorizeRetry authorizes a first 429 and declines a second on the same job", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_429_RETRIES: "1", MAX_429_BACKOFF_SECONDS: "2" });
  await coordinator.enqueueBatch([makeJob("j1")]);
  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 25);
  const job = plan.jobs[0];

  const first = await coordinator.authorizeRetry(job.id, job.lease_token, "attempt-1", now);
  assert.equal(first.authorized, true);
  assert.ok(first.retry_not_before > now);
  // The claim counted the first attempt; the granted retry counts the second.
  assert.equal(sql.exec("SELECT attempts FROM jobs WHERE id = 'j1'")[0].attempts, 2);

  const second = await coordinator.authorizeRetry(job.id, job.lease_token, "attempt-2", now);
  assert.equal(second.authorized, false);
});

test("authorizeRetry declines a retry that would not fit before the bundle deadline", async () => {
  // Backoff scales with the route's throttle_streak, capped by MAX_429_BACKOFF_SECONDS -- set the
  // cap high (so it isn't the limiting factor) and force the streak high directly on the ledger,
  // so the computed retry time clears the (default, 25s) dispatch window on its own.
  const { coordinator, sql } = makeCoordinator({ MAX_429_BACKOFF_SECONDS: "3600" });
  await coordinator.enqueueBatch([makeJob("j1")]);
  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 25);
  const job = plan.jobs[0];
  sql.exec("UPDATE routes SET throttle_streak = 100 WHERE route_id = ?", job.route_id);

  const auth = await coordinator.authorizeRetry(job.id, job.lease_token, "attempt-1", now);
  assert.equal(auth.authorized, false);
});

test("completeBatch settles a successful job and is a no-op for a stale execution_token", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1")]);
  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 25);
  const job = plan.jobs[0];

  await coordinator.completeBatch("not-the-real-bundle-id", "wrong-token", [
    { job_id: job.id, lease_token: job.lease_token, attempt_id: "a1", outcome: "success" },
  ]);
  let rows = [...sql.exec("SELECT state FROM jobs WHERE id='j1'")];
  assert.equal(rows[0].state, "leased"); // untouched by the stale call

  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: job.id,
      lease_token: job.lease_token,
      attempt_id: "a1",
      planned_at: job.not_before_at,
      actual_start_at: now,
      actual_end_at: now + 500,
      observed_input_tokens: 400,
      observed_output_tokens: 150,
      outcome: "success",
      provider_status_code: 200,
      gateway_correlation_id: "gw-1",
      result_key: "results/j1/lt1.json",
    },
  ]);
  rows = [...sql.exec("SELECT state, result_key FROM jobs WHERE id='j1'")];
  assert.equal(rows[0].state, "completed");
  assert.equal(rows[0].result_key, "results/j1/lt1.json");

  // Every leased job in the bundle settled, so the bundle row is deleted rather than kept.
  assert.equal(activeBundles(sql)[plan.bundle_id], undefined);
});

test("completeBatch requeues a deferred_late job without touching its attempt count", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1")]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const job = plan.jobs[0];

  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: job.id,
      lease_token: job.lease_token,
      attempt_id: "a1",
      planned_at: job.not_before_at,
      outcome: "deferred_late",
    },
  ]);
  const rows = [...sql.exec("SELECT state, lease_token, bundle_id, attempts FROM jobs WHERE id='j1'")];
  assert.equal(rows[0].state, "queued");
  assert.equal(rows[0].lease_token, null);
  assert.equal(rows[0].bundle_id, null);
  assert.equal(rows[0].attempts, 0);
});

test("completeBatch requeues one final 5xx after Gateway retries, then fails the next one", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_5XX_RETRIES: "1" });
  await coordinator.enqueueBatch([makeJob("j1")]);
  const now = Date.now();
  const firstPlan = await coordinator.claimDispatchWindow(now, 25);
  const first = firstPlan.jobs[0];

  await coordinator.completeBatch(firstPlan.bundle_id, firstPlan.execution_token, [
    {
      job_id: first.id,
      lease_token: first.lease_token,
      attempt_id: "first-503",
      planned_at: first.not_before_at,
      outcome: "retryable_error",
      provider_status_code: 503,
    },
  ]);

  let row = [...sql.exec("SELECT state, transient_retry_count FROM jobs WHERE id='j1'")][0];
  assert.equal(row.state, "queued");
  assert.equal(row.transient_retry_count, 1);
  const route = [...sql.exec("SELECT blocked_until FROM routes WHERE route_id=?", first.route_id)][0];
  assert.ok(route.blocked_until >= now + 60_000);
  const alternatePlan = await coordinator.claimDispatchWindow(now + 1_000, 25);
  assert.equal(alternatePlan.jobs[0].id, "j1");
  assert.notEqual(alternatePlan.jobs[0].route_id, first.route_id);

  await coordinator.completeBatch(alternatePlan.bundle_id, alternatePlan.execution_token, [
    {
      job_id: "j1",
      lease_token: alternatePlan.jobs[0].lease_token,
      attempt_id: "second-503",
      planned_at: alternatePlan.jobs[0].not_before_at,
      outcome: "retryable_error",
      provider_status_code: 503,
    },
  ]);
  row = [...sql.exec("SELECT state FROM jobs WHERE id='j1'")][0];
  assert.equal(row.state, "failed");
});

test("a job with backup_models survives past the ordinary 5xx ceiling to reach backup eligibility", async () => {
  // Without the retry-ceiling extension, this job would terminally fail on its SECOND attempt
  // (MAX_5XX_RETRIES=1 allows exactly one retry) -- long before attempts could ever reach
  // backup_after_attempts=3, which sits well inside the 5-20 range backupModelsActive (routes.js)
  // expects callers to use. A raw 503 classifies as `server_error` (classify.js's HTTP-5xx rule
  // runs before any 429/400 check), so this is the realistic dominant failure mode for a
  // best-effort free route, not an edge case.
  const { coordinator, sql } = makeCoordinator({ MAX_5XX_RETRIES: "1" });
  await coordinator.enqueueBatch([
    makeJob("j1", {
      policy_json: JSON.stringify({
        allowed_models: ["gemini/gemini-flash-lite"],
        backup_models: ["mistral/mistral-small"],
        backup_after_attempts: 3,
        allow_paid: false,
      }),
    }),
  ]);

  let now = Date.now();
  let attemptNumber = 0;
  let state = "queued";
  // Bounded loop: the extended ceiling is backup_after_attempts(3) + MAX_5XX_RETRIES(1) = 4, so
  // this must terminally fail well before 10 iterations if the extension is bounded correctly.
  while (state === "queued" && attemptNumber < 10) {
    attemptNumber += 1;
    const plan = await coordinator.claimDispatchWindow(now, 25);
    assert.equal(plan.jobs.length, 1, `expected a claimable job on attempt ${attemptNumber}`);
    const claimed = plan.jobs[0];

    if (attemptNumber === 2) {
      // The exact point the OLD (unextended) ceiling would have already failed the job: attempt 1
      // failed and requeued (transient_retry_count=1), and the old code checked
      // `1 < MAX_5XX_RETRIES(1)` -> false -> failed, on THIS attempt's own completion. Assert the
      // job is claimable at all, which it could not be if it had already failed after attempt 1.
      assert.ok(claimed, "job must still be claimable past the ordinary 5xx ceiling");
    }

    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
      {
        job_id: "j1",
        lease_token: claimed.lease_token,
        attempt_id: `attempt-${attemptNumber}`,
        planned_at: claimed.not_before_at,
        outcome: "retryable_error",
        provider_status_code: 503,
      },
    ]);
    const row = [...sql.exec("SELECT state, attempts FROM jobs WHERE id='j1'")][0];
    state = row.state;
    if (row.attempts >= 3) {
      // Once attempts crosses backup_after_attempts, the backup model must be indexed alongside
      // the primary -- confirming eligibility actually activated, not just that the job survived.
      const models = [...sql.exec(
        "SELECT model FROM job_models WHERE job_id='j1' ORDER BY model"
      )].map((r) => r.model);
      assert.deepEqual(models, ["gemini/gemini-flash-lite", "mistral/mistral-small"]);
    }
    // Comfortably above _max5xxBackoffMs()'s 300s cap so a route blocked by a prior 503 clears
    // its cooldown before the next claim -- otherwise, with only 2 gemini routes and backups not
    // yet eligible early on, both can be simultaneously blocked and nothing is claimable at all,
    // independent of the fix under test.
    now += 400_000;
  }

  assert.equal(state, "failed", "must still terminally fail eventually, not retry forever");
  assert.ok(attemptNumber > 2, "must survive past the ordinary (unextended) 5xx ceiling");
  // Whether route-c actually wins the ranking once eligible is a separate concern (capacity
  // score, free-before-paid) from reachability, which is what this test and the fix are about --
  // the job_models assertion above is the direct proof that eligibility itself activated.
});

test("completeBatch escalates blocked_until on consecutive 402s and clears it on the next success", async () => {
  const { coordinator, sql } = makeCoordinator();
  // Single-route model (see the next test's comment) so every claim below lands on route-c,
  // never a sibling route masking the block.
  const policy = JSON.stringify({ allowed_models: ["mistral/mistral-small"], allow_paid: false });

  // Pinned to a Wednesday. The escalation is calendar-based -- streak 1 blocks until tomorrow,
  // streak 2 until next UTC Monday -- so on a Sunday those two land on the SAME instant and the
  // strictly-greater assertion below fails through no fault of the code. Using the wall clock made
  // this test fail every Sunday; it surfaced on 2026-08-30.
  const FIXED_NOW = Date.parse("2026-08-26T12:00:00Z"); // Wednesday

  async function claimAndComplete(jobId, outcome, providerStatusCode) {
    await coordinator.enqueueBatch([makeJob(jobId, { policy_json: policy })]);
    const plan = await coordinator.claimDispatchWindow(FIXED_NOW, 25);
    const job = plan.jobs[0];
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
      {
        job_id: job.id,
        lease_token: job.lease_token,
        attempt_id: `attempt-${jobId}`,
        planned_at: job.not_before_at,
        outcome,
        provider_status_code: providerStatusCode,
      },
    ]);
    return job.route_id;
  }

  const routeId = await claimAndComplete("p1", "terminal_error", 402);
  assert.equal(routeId, "route-c");
  let row = [...sql.exec("SELECT payment_required_streak, blocked_until FROM routes WHERE route_id=?", routeId)][0];
  assert.equal(row.payment_required_streak, 1);
  const afterFirst = row.blocked_until;
  assert.ok(afterFirst > FIXED_NOW); // blocked into the future

  // Real time obviously can't advance a day inside a test; clear the block directly to simulate
  // it having already expired, exactly as it would in production once `now` passes blocked_until
  // -- this test is about what completeBatch does with the streak across separate 402s, not
  // about re-proving claimDispatchWindow's own blocked_until enforcement (see the next test).
  sql.exec("UPDATE routes SET blocked_until = 0 WHERE route_id = ?", routeId);

  await claimAndComplete("p2", "terminal_error", 402);
  row = [...sql.exec("SELECT payment_required_streak, blocked_until FROM routes WHERE route_id=?", routeId)][0];
  assert.equal(row.payment_required_streak, 2);
  assert.ok(row.blocked_until > afterFirst); // escalated further out (day -> week)

  sql.exec("UPDATE routes SET blocked_until = 0 WHERE route_id = ?", routeId);
  await claimAndComplete("p3", "success", 200);
  row = [...sql.exec("SELECT payment_required_streak, blocked_until FROM routes WHERE route_id=?", routeId)][0];
  assert.equal(row.payment_required_streak, 0);
  assert.equal(row.blocked_until, null);
});

test("claimDispatchWindow will not select a route still inside its 402 blocked_until window", async () => {
  const { coordinator } = makeCoordinator();
  // mistral/mistral-small has exactly one eligible route (route-c) in TEST_CATALOG, so blocking
  // it can't be masked by a sibling route picking up the second job instead.
  const policy = JSON.stringify({ allowed_models: ["mistral/mistral-small"], allow_paid: false });

  await coordinator.enqueueBatch([makeJob("b1", { policy_json: policy })]);
  const first = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(first.jobs[0].route_id, "route-c");
  await coordinator.completeBatch(first.bundle_id, first.execution_token, [
    {
      job_id: first.jobs[0].id,
      lease_token: first.jobs[0].lease_token,
      attempt_id: "a-b1",
      planned_at: first.jobs[0].not_before_at,
      outcome: "terminal_error",
      provider_status_code: 402,
    },
  ]);

  await coordinator.enqueueBatch([makeJob("b2", { policy_json: policy })]);
  const second = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(second.jobs.length, 0); // route-c is blocked until tomorrow; no other route serves this model
});

test("claimDispatchWindow skips a 402-blocked model without reading its queued prefix", async () => {
  const { coordinator } = makeCoordinator();
  const mistralPolicy = JSON.stringify({
    allowed_models: ["mistral/mistral-small"],
    allow_paid: false,
  });

  // Create route-c's durable ledger, then give it the same 402 block the production incident
  // writes. Twenty Mistral jobs precede Gemini work, but the model score is now zero.
  await coordinator.enqueueBatch([makeJob("seed", { policy_json: mistralPolicy })]);
  const seedPlan = await coordinator.claimDispatchWindow(Date.now(), 25);
  await coordinator.completeBatch(seedPlan.bundle_id, seedPlan.execution_token, [
    {
      job_id: seedPlan.jobs[0].id,
      lease_token: seedPlan.jobs[0].lease_token,
      attempt_id: "seed-402",
      planned_at: seedPlan.jobs[0].not_before_at,
      outcome: "terminal_error",
      provider_status_code: 402,
    },
  ]);

  await coordinator.enqueueBatch([
    ...Array.from({ length: 20 }, (_, index) =>
      makeJob(`blocked-${index}`, { policy_json: mistralPolicy })
    ),
    ...Array.from({ length: 4 }, (_, index) => makeJob(`gemini-${index}`)),
  ]);

  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.deepEqual(
    new Set(plan.jobs.map((job) => job.id)),
    new Set(["gemini-0", "gemini-1", "gemini-2", "gemini-3"])
  );
  assert.ok(plan.jobs.every((job) => ["route-a", "route-b"].includes(job.route_id)));
});

test("claimDispatchWindow skips a model whose live RPM capacity is exhausted", async () => {
  const { coordinator, sql } = makeCoordinator();
  const mistralPolicy = JSON.stringify({
    allowed_models: ["mistral/mistral-small"],
    allow_paid: false,
  });

  // Seed route-c, complete its bundle, then make its RPM window full. This is intentionally not
  // a 402: capacity-based deferrals must not hide later Gemini work either.
  await coordinator.enqueueBatch([makeJob("seed", { policy_json: mistralPolicy })]);
  const seedPlan = await coordinator.claimDispatchWindow(Date.now(), 25);
  await coordinator.completeBatch(seedPlan.bundle_id, seedPlan.execution_token, [
    {
      job_id: seedPlan.jobs[0].id,
      lease_token: seedPlan.jobs[0].lease_token,
      attempt_id: "seed-success",
      planned_at: seedPlan.jobs[0].not_before_at,
      outcome: "success",
      provider_status_code: 200,
    },
  ]);
  sql.exec("UPDATE routes SET rpm_window_start=?, rpm_count=60 WHERE route_id='route-c'", Date.now());

  await coordinator.enqueueBatch([
    ...Array.from({ length: 20 }, (_, index) =>
      makeJob(`limited-${index}`, { policy_json: mistralPolicy })
    ),
    ...Array.from({ length: 4 }, (_, index) => makeJob(`gemini-${index}`)),
  ]);

  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.deepEqual(
    new Set(plan.jobs.map((job) => job.id)),
    new Set(["gemini-0", "gemini-1", "gemini-2", "gemini-3"])
  );
});

test("claimDispatchWindow prefers a higher-capacity model over older queued work", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_BUNDLE_JOBS: "1" });
  const mistralPolicy = JSON.stringify({
    allowed_models: ["mistral/mistral-small"],
    allow_paid: false,
  });

  // Establish a live Mistral ledger, then leave it with only 1% of its daily capacity. Gemini's
  // routes remain at 100%, so this must outrank an older Mistral job without a global queue scan.
  await coordinator.enqueueBatch([makeJob("seed", { policy_json: mistralPolicy })]);
  const seedPlan = await coordinator.claimDispatchWindow(Date.now(), 25);
  await coordinator.completeBatch(seedPlan.bundle_id, seedPlan.execution_token, [
    {
      job_id: seedPlan.jobs[0].id,
      lease_token: seedPlan.jobs[0].lease_token,
      attempt_id: "seed-success",
      planned_at: seedPlan.jobs[0].not_before_at,
      outcome: "success",
      provider_status_code: 200,
    },
  ]);
  sql.exec("UPDATE routes SET rpd_window_start=?, rpd_count=9900 WHERE route_id='route-c'", Date.now());

  await coordinator.enqueueBatch([
    makeJob("mistral-first", { policy_json: mistralPolicy }),
    makeJob("gemini-later"),
  ]);

  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(plan.jobs[0].id, "gemini-later");
  assert.ok(["route-a", "route-b"].includes(plan.jobs[0].route_id));
});

test("claimDispatchWindow does not let oversized jobs permanently block a fit job behind them", async () => {
  const { coordinator } = makeCoordinator();
  const mistralPolicy = JSON.stringify({
    allowed_models: ["mistral/mistral-small"],
    allow_paid: false,
  });

  // Four jobs whose input_token_estimate exceeds route-c's own configured 32,000
  // input_context_limit -- no currently configured Mistral route could ever serve them --
  // followed by one ordinary job for the same model. Before the fix, indexing the oversized jobs
  // under "mistral/mistral-small" meant the bounded MAX_JOBS_PER_MODEL_CLAIM=4 read returned the
  // same four ineligible rows on every claim, and the fifth (perfectly dispatchable) job was
  // never even read, let alone claimed.
  await coordinator.enqueueBatch([
    ...Array.from({ length: 4 }, (_, i) =>
      makeJob(`hog-${i}`, { policy_json: mistralPolicy, input_token_estimate: 40000 })
    ),
    makeJob("zzz-fits", { policy_json: mistralPolicy }),
  ]);

  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.deepEqual(plan.jobs.map((job) => job.id), ["zzz-fits"]);
  assert.equal(plan.jobs[0].route_id, "route-c");

  // The oversized jobs themselves stay queued -- nothing configured could ever serve them -- but
  // are never wrongly claimed, on this tick or a later one.
  const second = await coordinator.claimDispatchWindow(Date.now() + 1000, 25);
  assert.deepEqual(second.jobs, []);
});

test("claimDispatchWindow honors a direct jobs.priority recovery edit on an already-queued job", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_BUNDLE_JOBS: "1" });

  // Both default to priority=1; "old-normal" is enqueued first, so plain FIFO would pick it.
  await coordinator.enqueueBatch([makeJob("old-normal")]);
  await coordinator.enqueueBatch([makeJob("urgent-but-late")]);

  // review/44's documented recovery/testing path: an operator promotes an already-queued job with
  // a direct SQLite edit (Cloudflare's dashboard Data Studio, or wrangler dev's Local Explorer SQL
  // Studio) rather than through enqueueBatch. The trg_jobs_priority_sync trigger must propagate
  // this into job_models.priority, or admission order silently never reflects the promotion.
  sql.exec("UPDATE jobs SET priority = 0 WHERE id = 'urgent-but-late'");

  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(plan.jobs[0]?.id, "urgent-but-late");
});

test("completeBatch calibration only ever raises margin_tokens, never lowers it", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1"), makeJob("j2")]);
  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 25);

  // First observation: 900 tokens, above the reservation -- establishes the margin.
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: plan.jobs[0].id,
      lease_token: plan.jobs[0].lease_token,
      attempt_id: "a1",
      planned_at: plan.jobs[0].not_before_at,
      observed_input_tokens: 700,
      observed_output_tokens: 200,
      outcome: "success",
      result_key: "results/j1/lt1.json",
    },
  ]);
  let rows = [...sql.exec("SELECT margin_tokens, sample_count FROM estimates")];
  assert.equal(rows.length, 1);
  assert.equal(rows[0].margin_tokens, 900);
  assert.equal(rows[0].sample_count, 1);

  // Second observation, LOWER than the first: must not decrease the recorded margin.
  const plan2 = await coordinator.claimDispatchWindow(now + 1, 25);
  if (plan2.jobs.length > 0) {
    await coordinator.completeBatch(plan2.bundle_id, plan2.execution_token, [
      {
        job_id: plan2.jobs[0].id,
        lease_token: plan2.jobs[0].lease_token,
        attempt_id: "a2",
        planned_at: plan2.jobs[0].not_before_at,
        observed_input_tokens: 300,
        observed_output_tokens: 100,
        outcome: "success",
        result_key: "results/j2/lt2.json",
      },
    ]);
    rows = [...sql.exec("SELECT margin_tokens, sample_count FROM estimates")];
    assert.equal(rows[0].margin_tokens, 900); // unchanged
    assert.equal(rows[0].sample_count, 2); // still recorded as an observation
  }
});

const CEILING_CATALOG = {
  model_aliases: {},
  model_routes_map: { "google/gemma-4-31b-it": ["gemma-ai-studio"] },
  routes_by_id: {
    "gemma-ai-studio": {
      provider: "gemini",
      upstream_model: "gemma-4-31b-it",
      rpm: 30,
      rpd: 14400,
      tpm: 14400,
      hard_input_ceiling: 10000,
      input_token_ratio: 1.2,
      free: true,
      input_context_limit: 262144,
      output_context_limit: 32768,
    },
  },
};

function gemmaJob(id, input, overrides = {}) {
  return makeJob(id, {
    policy_json: JSON.stringify({ allowed_models: ["google/gemma-4-31b-it"], allow_paid: false }),
    input_token_estimate: input,
    max_output_token_estimate: 1000,
    ...overrides,
  });
}

async function succeed(coordinator, plan, job, observedInput, observedOutput, attemptId) {
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: job.id,
      lease_token: job.lease_token,
      attempt_id: attemptId,
      planned_at: job.not_before_at,
      observed_input_tokens: observedInput,
      observed_output_tokens: observedOutput,
      outcome: "success",
      result_key: `results/${job.id}/${job.lease_token}.json`,
    },
  ]);
}

test("claim reserves input in the route's tokenizer units via its input_token_ratio prior", async () => {
  const { coordinator } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: CEILING_CATALOG });
  await coordinator.enqueueBatch([gemmaJob("g1", 5000)]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.jobs.length, 1);
  // ceil(5000 * 1.2) input plus the full 1000 max_tokens output reserve.
  assert.equal(plan.jobs[0].token_reservation, 7000);
});

test("calibration follows recent output sizes instead of ratcheting on one large job", async () => {
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: CEILING_CATALOG });
  const key = "pool:google/gemma-4-31b-it:tags";
  // A full window of 64 recent completions: ratio 1.0, outputs of 200 tokens -- plus a stale
  // high-water margin that the old calibration would have reserved for every later job.
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 15000, 64, ?, 0)`,
    key,
    JSON.stringify({ r: Array(64).fill(1.0), o: Array(64).fill(200) })
  );
  await coordinator.enqueueBatch([gemmaJob("g1", 5000)]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  // With a full window the learned tail stands alone (the prior is a seed, not a floor): the
  // learned ratio is 1.0 x the 1.2 gemma headroom = 1.2, so 5000 * 1.2 input plus the learned
  // 250 output reserve; the old 15000 margin does not apply.
  assert.equal(plan.jobs[0].token_reservation, 6250);

  await succeed(coordinator, plan, plan.jobs[0], 5100, 180, "a1");
  const row = [...sql.exec("SELECT margin_tokens, recent_observed_summary FROM estimates WHERE key = ?", key)][0];
  assert.equal(row.margin_tokens, 15000); // diagnostic high-water only
  const summary = JSON.parse(row.recent_observed_summary);
  assert.equal(summary.r.at(-1), 1.02);
  assert.equal(summary.o.at(-1), 180);
});

test("a successful completion settles the token bucket to actual usage", async () => {
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: CEILING_CATALOG });
  await coordinator.enqueueBatch([gemmaJob("g1", 5000)]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  const reservation = plan.jobs[0].token_reservation;
  const read = () =>
    [...sql.exec(
      "SELECT full_token_budget, tpm_reserved FROM routes WHERE route_id = 'gemma-ai-studio'"
    )][0];
  const before = read();
  await succeed(coordinator, plan, plan.jobs[0], 4000, 300, "a1");
  const after = read();
  const refund = reservation - 4300;
  assert.ok(refund > 0);
  assert.equal(after.full_token_budget, before.full_token_budget + refund);
  assert.equal(after.tpm_reserved, Math.max(0, before.tpm_reserved - refund));
});

test("a refill route admits up to reviewed burst_tokens and settles to total usage", async () => {
  const catalog = structuredClone(CEILING_CATALOG);
  Object.assign(catalog.routes_by_id["gemma-ai-studio"], {
    provider: "nvidia",
    burst_tokens: 20000,
  });
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  // 8,000 raw x 1.2 = 9,600 input + 8,000 max_tokens = 17,600 <= 20,000 burst.
  await coordinator.enqueueBatch([
    gemmaJob("big-reservation", 8000, { max_output_token_estimate: 8000 }),
  ]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  const job = plan.jobs[0];
  assert.ok(job.token_reservation > 14400);
  sql.exec("UPDATE routes SET tpm_reserved = 5000 WHERE route_id = 'gemma-ai-studio'");
  const before = [...sql.exec(
    "SELECT full_token_budget FROM routes WHERE route_id = 'gemma-ai-studio'"
  )][0];
  await succeed(coordinator, plan, job, 9000, 300, "a1");
  const after = [...sql.exec(
    "SELECT full_token_budget, tpm_reserved FROM routes WHERE route_id = 'gemma-ai-studio'"
  )][0];
  assert.equal(after.full_token_budget, before.full_token_budget + (job.token_reservation - 9300));
});

test("claim looks past queue-head jobs too large for every route with capacity", async () => {
  // The production shape: large Gemma batches are indexed because an uncapped leg (SambaNova)
  // can take them, but that leg is out of capacity, leaving only the 10k-ceiling AI Studio route.
  const catalog = {
    ...CEILING_CATALOG,
    model_routes_map: { "google/gemma-4-31b-it": ["gemma-ai-studio", "gemma-uncapped"] },
    routes_by_id: {
      ...CEILING_CATALOG.routes_by_id,
      "gemma-uncapped": {
        provider: "sambanova",
        upstream_model: "gemma-4-31b-it",
        rpm: 20,
        rpd: 20,
        tpm: 90000,
        input_token_ratio: 1.2,
        concurrency: 1,
        free: true,
        input_context_limit: 131072,
        output_context_limit: 32768,
      },
    },
  };
  const { coordinator, sql } = makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: catalog,
    MAX_BUNDLE_JOBS: "2",
    MAX_JOBS_PER_MODEL_CLAIM: "2",
  });
  const big = Array.from({ length: 6 }, (_, i) => gemmaJob(`big-${i}`, 13000));
  await coordinator.enqueueBatch(big);
  await coordinator.enqueueBatch([gemmaJob("small", 6000)]);
  const indexed = [...sql.exec(
    "SELECT COUNT(*) AS n FROM job_models WHERE model = 'google/gemma-4-31b-it'"
  )][0].n;
  assert.equal(indexed, 7, "the large jobs are queued under the model via the uncapped leg");
  // The uncapped leg is out of capacity (blocked) for this tick.
  await coordinator.claimDispatchWindow(Date.now(), 30); // creates both route ledgers
  sql.exec("UPDATE jobs SET state = 'queued', lease_token = NULL WHERE state = 'leased'");
  sql.exec("UPDATE scheduler SET active_bundles_json = '{}' WHERE id = 1");
  sql.exec("UPDATE routes SET blocked_until = ? WHERE route_id = 'gemma-uncapped'", Date.now() + 3_600_000);
  sql.exec("DELETE FROM job_models");
  for (const row of sql.exec("SELECT id, priority, created_at FROM jobs WHERE state = 'queued'")) {
    sql.exec(
      "INSERT INTO job_models (job_id, model, priority, created_at) VALUES (?, 'google/gemma-4-31b-it', ?, ?)",
      row.id,
      row.priority,
      row.created_at
    );
  }
  const plan = await coordinator.claimDispatchWindow(Date.now() + 120_000, 30);
  assert.deepEqual(plan.jobs.map((job) => job.id), ["small"]);
  // A cooling uncapped leg can still take the large jobs later, so none of them is failed.
  const failed = [...sql.exec("SELECT COUNT(*) AS n FROM jobs WHERE state = 'failed'")][0].n;
  assert.equal(failed, 0);
  assert.equal(plan.claim_diagnostics.oversize_failed_jobs, 0);
});

test("lookahead uses the calibrated ratio, not the static prior, to skip unservable jobs", async () => {
  const { coordinator, sql } = makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: CEILING_CATALOG,
    MAX_BUNDLE_JOBS: "2",
    MAX_JOBS_PER_MODEL_CLAIM: "2",
  });
  // Learned ratio 1.4 is above the route's 1.2 prior, and this route's model carries the
  // "google/gemma-4-" gemma headroom, so the effective ratio is 1.4 * 1.2 = 1.68.
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 0, 64, ?, 0)`,
    "gemma-ai-studio:google/gemma-4-31b-it:tags",
    JSON.stringify({ r: Array(64).fill(1.4), o: Array(64).fill(200) })
  );
  // 7,500 raw fits the ceiling at the 1.2 prior (9,000) but not at the effective 1.68 (12,600).
  // A static-ratio SQL prefilter would return only these and stall the model.
  const headOfLine = Array.from({ length: 4 }, (_, i) => gemmaJob(`mid-${i}`, 7500));
  await coordinator.enqueueBatch(headOfLine);
  await coordinator.enqueueBatch([gemmaJob("fits", 5000)]); // 8,400 at 1.68
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.deepEqual(plan.jobs.map((job) => job.id), ["fits"]);
});

test("near misses over the calibrated ceiling drain only when nothing else is dispatchable", async () => {
  // 2026-09-25: producer-sized 10,000-token Gemma batches (14,000 at the 1.4 prior) met a learned
  // 1.3 x 1.2 = 1.56 ratio (15,600) at claim time and were refused forever on a strict 14,400,
  // filling the claim lookahead while nothing else could run. Since review/55 piece 2 the size gate
  // uses the lower ADMISSION ratio (p75 x 1.05), so that exact case is simply admitted; the near
  // miss below is a route whose traffic measures 1.45 (admission 1.52 -> 15,225 > 14,400).
  const coordinatorWith = (tolerance) => {
    const { coordinator, sql } = makeCoordinator({
      MAX_BUNDLE_JOBS: "4",
      DISPATCH_LIMITS_OVERRIDE: {
        ...CEILING_CATALOG,
        routes_by_id: {
          "gemma-ai-studio": {
            ...CEILING_CATALOG.routes_by_id["gemma-ai-studio"],
            hard_input_ceiling: 14400,
            hard_input_ceiling_tolerance: tolerance,
            // Synthetic quota leaves room above this ceiling; production Gemma does not.
            tpm: 16000,
            burst_tokens: 20000,
            input_token_ratio: 1.4,
          },
        },
      },
    });
    sql.exec(
      `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
       VALUES (?, 0, 64, ?, 0)`,
      "gemma-ai-studio:google/gemma-4-31b-it:tags",
      JSON.stringify({ r: Array(64).fill(1.45), o: Array(64).fill(200) })
    );
    return coordinator;
  };
  const claim = async (coordinator) =>
    (await coordinator.claimDispatchWindow(Date.now(), 30)).jobs.map((job) => job.id);

  // No tolerance on the route: the near miss is never tried.
  const strict = coordinatorWith(null);
  await strict.enqueueBatch([gemmaJob("near-miss", 10_000)]);
  assert.deepEqual(await claim(strict), []);

  // Servable work goes first; the near miss waits even though it is older.
  const busy = coordinatorWith(0.1);
  await busy.enqueueBatch([gemmaJob("near-miss", 10_000)]);
  await busy.enqueueBatch([gemmaJob("fits", 5_000)]);
  assert.deepEqual(await claim(busy), ["fits"]);

  // With nothing else dispatchable, the near misses drain one per route per claim.
  const idle = coordinatorWith(0.1);
  await idle.enqueueBatch([gemmaJob("near-miss-1", 10_000), gemmaJob("near-miss-2", 10_000)]);
  assert.deepEqual(await claim(idle), ["near-miss-1"]);
});

test("jobs over every live route ceiling fail instead of holding the lookahead", async () => {
  // 2026-09-26: once the drain pass had taken the near misses, the oldest 32 Gemma batches were
  // over the ceiling even with its tolerance and filled the lookahead on every tick, so the
  // fitting batches behind them were never read.
  const { coordinator, sql } = makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: CEILING_CATALOG,
    MAX_BUNDLE_JOBS: "2",
    MAX_JOBS_PER_MODEL_CLAIM: "1",
    MAX_CANDIDATE_LOOKAHEAD: "2",
  });
  // Learned 1.4 x 1.2 headroom = 1.68: 7,500 raw is 12,600, over the 10,000 ceiling.
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 0, 64, ?, 0)`,
    "gemma-ai-studio:google/gemma-4-31b-it:tags",
    JSON.stringify({ r: Array(64).fill(1.4), o: Array(64).fill(200) })
  );
  await coordinator.enqueueBatch([gemmaJob("over-1", 7500), gemmaJob("over-2", 7500)]);
  await coordinator.enqueueBatch([gemmaJob("tail-fits", 5000)]); // 8,400 at 1.68; ids break created_at ties

  const first = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.deepEqual(first.jobs, [], "the lookahead held only the oversized jobs");
  assert.equal(first.claim_diagnostics.oversize_failed_jobs, 2);
  const states = Object.fromEntries(
    [...sql.exec("SELECT id, state FROM jobs")].map((row) => [row.id, row.state])
  );
  assert.deepEqual(states, { "over-1": "failed", "over-2": "failed", "tail-fits": "queued" });
  const indexed = [...sql.exec("SELECT job_id FROM job_models")].map((row) => row.job_id);
  assert.deepEqual(indexed, ["tail-fits"]);
  const queued = [...sql.exec("SELECT queued_job_count FROM scheduler WHERE id = 1")][0];
  assert.equal(queued.queued_job_count, 1);
  const failures = [...sql.exec(
    "SELECT route_id, failure_class, count FROM route_failures"
  )];
  assert.deepEqual(failures.map((row) => ({ ...row })), [
    { route_id: "gemma-ai-studio", failure_class: "input_over_route_ceiling", count: 2 },
  ]);
  const polled = await coordinator.pollBatch(["over-1"]);
  assert.equal(polled.statuses[0].error, "job_failed");

  const second = await coordinator.claimDispatchWindow(Date.now() + 1000, 30);
  assert.deepEqual(second.jobs.map((job) => job.id), ["tail-fits"]);
});

test("an oversized job fails even when the model's live uncapped route cannot fit it", async () => {
  // The uncapped leg is live for the model, so the model is not ceiling-bound, but its context
  // limit makes it ineligible for this job: only the ceilinged route is left, and the job is over it.
  const catalog = {
    ...CEILING_CATALOG,
    model_routes_map: { "google/gemma-4-31b-it": ["gemma-ai-studio", "gemma-small-uncapped"] },
    routes_by_id: {
      ...CEILING_CATALOG.routes_by_id,
      "gemma-small-uncapped": {
        provider: "sambanova",
        upstream_model: "gemma-4-31b-it",
        rpm: 20,
        rpd: 20,
        tpm: 90000,
        input_token_ratio: 1.2,
        concurrency: 1,
        free: true,
        input_context_limit: 4000,
        output_context_limit: 2000,
      },
    },
  };
  const { coordinator, sql } = makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: catalog,
    MAX_BUNDLE_JOBS: "2",
    MAX_JOBS_PER_MODEL_CLAIM: "2",
  });
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 0, 64, ?, 0)`,
    "gemma-ai-studio:google/gemma-4-31b-it:tags",
    JSON.stringify({ r: Array(64).fill(1.4), o: Array(64).fill(200) })
  );
  await coordinator.enqueueBatch([gemmaJob("big", 7500)]); // 12,600 at 1.68; 9,000 > 4,000 context
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.deepEqual(plan.jobs, []);
  assert.equal(plan.claim_diagnostics.oversize_failed_jobs, 1);
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id = 'big'")][0].state, "failed");
});

const SIZE_ROUTE = {
  provider: "sambanova", upstream_model: "gemma-4-31b-it", rpm: 20, tpm: 10_000_000,
  input_token_ratio: 1, free: true, input_context_limit: 1_000_000, output_context_limit: 32768,
};
const SIZE_CATALOG = {
  model_aliases: {},
  model_routes_map: { "google/gemma-4-31b-it": ["huge", "snug"] },
  routes_by_id: {
    huge: { ...SIZE_ROUTE, rpd: 1000, hard_input_ceiling: 900_000 },
    snug: { ...SIZE_ROUTE, rpd: 100, hard_input_ceiling: 20_000 },
  },
};

test("a job takes the smallest route class it fits, leaving larger routes for larger jobs", async () => {
  const { coordinator } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: SIZE_CATALOG });
  await coordinator.enqueueBatch([gemmaJob("small", 5000)]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.deepEqual(plan.jobs.map((job) => job.lease_route_id ?? job.route_id), ["snug"]);
});

test("lane spreading does not move a job to a larger route while the smaller one has room", async () => {
  const { coordinator } = makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: SIZE_CATALOG,
    MAX_BUNDLE_JOBS: "2",
    MAX_JOBS_PER_MODEL_CLAIM: "2",
  });
  await coordinator.enqueueBatch([gemmaJob("small-1", 5000), gemmaJob("small-2", 5000)]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 60);
  assert.deepEqual(plan.jobs.map((job) => job.lease_route_id ?? job.route_id), ["snug", "snug"]);
});

test("a job only a retired route could take is failed for re-planning", async () => {
  // The 900k route is gone; the survivor's context window cannot hold the job at all.
  const catalog = {
    ...SIZE_CATALOG,
    model_routes_map: { "google/gemma-4-31b-it": ["snug"] },
    routes_by_id: { snug: { ...SIZE_CATALOG.routes_by_id.snug, input_context_limit: 32768 } },
  };
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  await coordinator.enqueueBatch([gemmaJob("orphaned", 200_000)]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.claim_diagnostics.unroutable_failed, 1);
  const [row] = [...sql.exec("SELECT state, terminal_reason FROM jobs WHERE id = 'orphaned'")];
  assert.deepEqual([row.state, row.terminal_reason], ["failed", "unadmissible"]);
});

test("packingCeiling is the smallest free route's limit over the p95 packing ratio", async () => {
  const catalog = {
    ...CEILING_CATALOG,
    model_routes_map: { "google/gemma-4-31b-it": ["gemma-ai-studio", "gemma-roomy"] },
    routes_by_id: {
      ...CEILING_CATALOG.routes_by_id,
      "gemma-roomy": {
        provider: "sambanova",
        upstream_model: "gemma-4-31b-it",
        rpm: 20,
        rpd: 20,
        tpm: 90000,
        input_token_ratio: 1.2,
        free: true,
        input_context_limit: 131072,
        output_context_limit: 32768,
      },
    },
  };
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  // 16 samples at 1.2 -> packing ratio 1.2 x 1.05 = 1.26 on the ceilinged route.
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 0, 64, ?, 0)`,
    "gemma-ai-studio:google/gemma-4-31b-it:judge",
    JSON.stringify({ r: Array(64).fill(1.2), o: Array(64).fill(200) })
  );
  const status = await coordinator.packingCeiling("google/gemma-4-31b-it", "judge");
  const ceilinged = status.routes.find((r) => r.route_id === "gemma-ai-studio");
  const roomy = status.routes.find((r) => r.route_id === "gemma-roomy");
  assert.equal(ceilinged.input_estimate_limit, Math.floor(10000 / 1.26));
  assert.ok(roomy.input_estimate_limit > ceilinged.input_estimate_limit);
  assert.equal(status.pack_ceiling_input_estimate, ceilinged.input_estimate_limit);
  assert.equal(status.counted_admission, true);
  assert.equal(ceilinged.output_context_limit, 32768);
  // It only reads: no ledger row is created for a route that has none.
  assert.equal([...sql.exec("SELECT COUNT(*) AS n FROM routes WHERE route_id='gemma-roomy'")][0].n, 0);
  assert.equal(await coordinator.packingCeiling("no/such-model", "judge"), null);
  // A learned free-prompt cap is a raw estimate limit and tightens the preflight further.
  const cappedNow = Date.now();
  coordinator._getOrCreateRouteLedger("gemma-roomy", cappedNow, {});
  sql.exec("UPDATE routes SET prompt_cap_estimate = 3000, prompt_cap_at = ? WHERE route_id = 'gemma-roomy'", cappedNow);
  const capped = await coordinator.packingCeiling("google/gemma-4-31b-it", "judge");
  assert.equal(capped.routes.find((r) => r.route_id === "gemma-roomy").input_estimate_limit, 3000);
  assert.equal(capped.pack_ceiling_input_estimate, 3000);
  // A route with an unspecified (null) daily quota still counts.
  const nullRpd = {
    ...catalog,
    routes_by_id: {
      ...catalog.routes_by_id,
      "gemma-roomy": { ...catalog.routes_by_id["gemma-roomy"], rpd: null },
    },
  };
  const other = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: nullRpd });
  const uncapped = await other.coordinator.packingCeiling("google/gemma-4-31b-it", "judge");
  assert.ok(uncapped.routes.some((r) => r.route_id === "gemma-roomy"));
});

test("packingCeiling reserves the output budget in the counted token limit", async () => {
  const catalog = {
    ...CEILING_CATALOG,
    model_routes_map: { "qwen/qwen3.8-27b": ["groq-qwen"] },
    routes_by_id: {
      ...CEILING_CATALOG.routes_by_id,
      "groq-qwen": {
        provider: "groq",
        upstream_model: "qwen/qwen3.8-27b",
        model: "qwen/qwen3.8-27b",
        rpm: 30,
        rpd: 1000,
        tpm: 6300,
        burst_tokens: 7000,
        hard_input_ceiling: 7000,
        free: true,
        input_context_limit: 131072,
        output_context_limit: 16384,
      },
    },
  };
  const { coordinator } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  const status = await coordinator.packingCeiling("qwen/qwen3.8-27b", "judge", 2048);
  assert.equal(status.output_budget, 2048);
  assert.equal(status.routes[0].token_limit, 4952);
  assert.equal(status.pack_ceiling_token_limit, 4952);
  assert.equal(status.pack_ceiling_input_estimate, 4952);
  // Without an output budget the same route keeps its full 7,000-token input limit.
  const uncounted = await coordinator.packingCeiling("qwen/qwen3.8-27b", "judge");
  assert.equal(uncounted.pack_ceiling_token_limit, 7000);
});

test("a job over a route's configured ceiling is not failed once the route has served that size", async () => {
  // The learned accepted-input maximum (review/55 piece 3) lifts the conservative configured
  // ceiling in the structural check as well as in admission.
  const catalog = {
    ...CEILING_CATALOG,
    model_routes_map: { "google/gemma-4-31b-it": ["gemma-ai-studio"] },
  };
  const { coordinator, sql } = makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: catalog,
    MAX_BUNDLE_JOBS: "2",
    MAX_JOBS_PER_MODEL_CLAIM: "2",
  });
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 0, 64, ?, 0)`,
    "gemma-ai-studio:google/gemma-4-31b-it:tags",
    JSON.stringify({ r: Array(64).fill(1.4), o: Array(64).fill(200) })
  );
  coordinator._getOrCreateRouteLedger("gemma-ai-studio", Date.now(), {});
  sql.exec(
    "UPDATE routes SET input_accepted_max = 20000, input_accepted_at = ? WHERE route_id = ?",
    Date.now(),
    "gemma-ai-studio"
  );
  await coordinator.enqueueBatch([gemmaJob("served-size", 7500)]); // 12,600 at 1.68
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.claim_diagnostics.oversize_failed_jobs, 0);
  assert.notEqual([...sql.exec("SELECT state FROM jobs WHERE id = 'served-size'")][0].state, "failed");
});

test("a job over a Gemini route's per-minute input quota is failed unless the route has served that size", async () => {
  // pacing.js refuses it forever (input_over_minute_quota), so it must fail here and be re-planned.
  const catalog = {
    ...CEILING_CATALOG,
    routes_by_id: { "gemma-ai-studio": { ...CEILING_CATALOG.routes_by_id["gemma-ai-studio"], tpm: 8000 } },
  };
  const { coordinator, sql } = makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: catalog,
    MAX_BUNDLE_JOBS: "2",
    MAX_JOBS_PER_MODEL_CLAIM: "2",
  });
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 0, 64, ?, 0)`,
    "gemma-ai-studio:google/gemma-4-31b-it:tags",
    JSON.stringify({ r: Array(64).fill(1.4), o: Array(64).fill(200) })
  );
  await coordinator.enqueueBatch([gemmaJob("over-quota", 7500)]); // 9,000+ at any admit ratio > 8,000 tpm
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.claim_diagnostics.oversize_failed_jobs, 1);
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id = 'over-quota'")][0].state, "failed");
});

test("a counted job over a route's tpm stays queued when burst_tokens and served size admit it", async () => {
  // Burst above tpm requires a tokenizer count (COUNTED_ADMISSION=1) plus reviewed burst_tokens.
  const catalog = {
    ...CEILING_CATALOG,
    routes_by_id: {
      "gemma-ai-studio": {
        ...CEILING_CATALOG.routes_by_id["gemma-ai-studio"],
        tpm: 8000,
        burst_tokens: 20000,
      },
    },
  };
  const { coordinator, sql } = makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: catalog,
    COUNTED_ADMISSION: "1",
    MAX_BUNDLE_JOBS: "2",
    MAX_JOBS_PER_MODEL_CLAIM: "2",
  });
  coordinator._getOrCreateRouteLedger("gemma-ai-studio", Date.now(), {});
  sql.exec(
    "UPDATE routes SET input_accepted_max = 20000, input_accepted_at = ? WHERE route_id = ?",
    Date.now(),
    "gemma-ai-studio"
  );
  await coordinator.enqueueBatch([
    gemmaJob("over-quota", 7500, {
      policy_json: JSON.stringify({
        allowed_models: ["google/gemma-4-31b-it"],
        allow_paid: false,
        input_tokens_by_model: { "google/gemma-4-31b-it": 10500 },
        input_token_count_source: "tokenizer-v1",
      }),
    }),
  ]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.claim_diagnostics.oversize_failed_jobs, 0);
  assert.notEqual([...sql.exec("SELECT state FROM jobs WHERE id = 'over-quota'")][0].state, "failed");
});

test("an oversized job stays queued while a fitting uncapped route has spent daily quota", async () => {
  const catalog = {
    ...CEILING_CATALOG,
    model_routes_map: { "google/gemma-4-31b-it": ["gemma-ai-studio", "gemma-uncapped"] },
    routes_by_id: {
      ...CEILING_CATALOG.routes_by_id,
      "gemma-uncapped": {
        provider: "sambanova",
        upstream_model: "gemma-4-31b-it",
        rpm: 20,
        rpd: 20,
        tpm: 90000,
        input_token_ratio: 1.2,
        concurrency: 1,
        free: true,
        input_context_limit: 131072,
        output_context_limit: 32768,
      },
    },
  };
  const { coordinator, sql } = makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: catalog,
    MAX_BUNDLE_JOBS: "2",
    MAX_JOBS_PER_MODEL_CLAIM: "2",
  });
  // 7,500 raw fits the ceiling at the 1.2 prior (9,000), so both legs are eligible, but not at the
  // learned 1.68 (12,600).
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 0, 64, ?, 0)`,
    "gemma-ai-studio:google/gemma-4-31b-it:tags",
    JSON.stringify({ r: Array(64).fill(1.4), o: Array(64).fill(200) })
  );
  const now = Date.now();
  await coordinator.enqueueBatch([gemmaJob("big", 7500)]);
  await coordinator.claimDispatchWindow(now, 30); // creates both route ledgers
  sql.exec("UPDATE jobs SET state = 'queued', lease_token = NULL WHERE state = 'leased'");
  sql.exec("UPDATE scheduler SET active_bundles_json = '{}' WHERE id = 1");
  sql.exec("DELETE FROM job_models");
  for (const row of sql.exec("SELECT id, priority, created_at FROM jobs WHERE state = 'queued'")) {
    sql.exec(
      "INSERT INTO job_models (job_id, model, priority, created_at) VALUES (?, 'google/gemma-4-31b-it', ?, ?)",
      row.id,
      row.priority,
      row.created_at
    );
  }
  sql.exec(
    "UPDATE routes SET blocked_until = ? WHERE route_id = 'gemma-uncapped'",
    now + 3_600_000
  );
  const cooling = await coordinator.claimDispatchWindow(now + 1000, 30);
  assert.equal(cooling.claim_diagnostics.oversize_failed_jobs, 0);
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id = 'big'")][0].state, "queued");

  sql.exec(
    "UPDATE routes SET rpd_count = 20, rpd_day_key = ? WHERE route_id = 'gemma-uncapped'",
    zonedDateKey(now + 2000, "UTC")
  );
  const spent = await coordinator.claimDispatchWindow(now + 2000, 30);
  assert.equal(spent.claim_diagnostics.oversize_failed_jobs, 0);
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id = 'big'")][0].state, "queued");
});

test("claims stop at MAX_LEASES_PER_UTC_DAY and resume on the next UTC day", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_LEASES_PER_UTC_DAY: "3", MAX_BUNDLE_JOBS: "4" });
  await coordinator.enqueueBatch(Array.from({ length: 6 }, (_, i) => makeJob(`lease-${i}`)));
  const day = Date.UTC(2026, 8, 23, 12);
  const first = await coordinator.claimDispatchWindow(day, 30);
  assert.ok(first.jobs.length <= 3 && first.jobs.length > 0);
  let leased = first.jobs.length;
  // Settle the first bundle so concurrency never masks the lease cap.
  sql.exec("UPDATE scheduler SET active_bundles_json = '{}' WHERE id = 1");
  sql.exec("UPDATE jobs SET state = 'completed' WHERE state = 'leased'");
  for (let t = 1; t < 5 && leased < 3; t += 1) {
    const plan = await coordinator.claimDispatchWindow(day + t * 61_000, 30);
    leased += plan.jobs.length;
    sql.exec("UPDATE scheduler SET active_bundles_json = '{}' WHERE id = 1");
    sql.exec("UPDATE jobs SET state = 'completed' WHERE state = 'leased'");
  }
  assert.equal(leased, 3, "never more leases than the daily cap");
  const capped = await coordinator.claimDispatchWindow(day + 10 * 61_000, 30);
  assert.equal(capped.claim_reason, "daily_lease_limit");
  const scheduler = [...sql.exec("SELECT lease_count_today FROM scheduler WHERE id = 1")][0];
  assert.equal(scheduler.lease_count_today, 3);
  const nextDay = await coordinator.claimDispatchWindow(Date.UTC(2026, 8, 24, 0, 1), 30);
  assert.ok(nextDay.jobs.length > 0, "the counter resets with the UTC day");
});

test("a 404 requeues the job with a short escalating cooldown, not the retirement block", async () => {
  const { coordinator, sql } = makeCoordinator({ ROUTE_UNAVAILABLE_BLOCK_SECONDS: "21600" });
  await coordinator.enqueueBatch([makeJob("j1")]);
  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 30);
  const job = plan.jobs[0];
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: job.id,
      lease_token: job.lease_token,
      attempt_id: "a1",
      planned_at: job.not_before_at,
      actual_start_at: now,
      actual_end_at: now + 100,
      outcome: "retryable_error",
      provider_status_code: 404,
      failure_class: "upstream_capacity",
    },
  ]);
  const jobRow = [...sql.exec("SELECT state FROM jobs WHERE id = 'j1'")][0];
  assert.equal(jobRow.state, "queued");
  const route = [...sql.exec(
    "SELECT blocked_until, upstream_capacity_streak FROM routes WHERE route_id = ?",
    job.route_id
  )][0];
  assert.equal(route.upstream_capacity_streak, 1);
  assert.ok(route.blocked_until > now && route.blocked_until <= now + 300_000);
  // The 404 also counts under its own telemetry class, and the availability snapshot exposes it.
  const snapshot = await coordinator.availabilityFailureStats(now);
  assert.equal(snapshot.kind, "availability_failures");
  assert.deepEqual(
    snapshot.route_failures.map((row) => ({ ...row, utc_day: undefined })),
    [{ utc_day: undefined, route_id: job.route_id, failure_class: "route_not_found", count: 1 }]
  );
  assert.equal((await coordinator.rateFailureStats(now)).route_failures.length, 0);
});

test("a 410 requeues the job and stands the whole route down", async () => {
  const { coordinator, sql } = makeCoordinator({ ROUTE_UNAVAILABLE_BLOCK_SECONDS: "3600" });
  await coordinator.enqueueBatch([makeJob("j1")]);
  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 30);
  const job = plan.jobs[0];
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: job.id,
      lease_token: job.lease_token,
      attempt_id: "a1",
      planned_at: job.not_before_at,
      actual_start_at: now,
      actual_end_at: now + 100,
      outcome: "retryable_error",
      provider_status_code: 410,
      failure_class: "route_unavailable",
    },
  ]);
  const jobRow = [...sql.exec("SELECT state, transient_retry_count FROM jobs WHERE id = 'j1'")][0];
  assert.equal(jobRow.state, "queued");
  assert.equal(jobRow.transient_retry_count, 1);
  const route = [...sql.exec(
    "SELECT blocked_until, last_failure_class FROM routes WHERE route_id = ?",
    job.route_id
  )][0];
  assert.ok(route.blocked_until >= now + 3_600_000 - 1000);
  assert.equal(route.last_failure_class, "route_unavailable");
  const gone = (await coordinator.availabilityFailureStats(now)).route_failures;
  assert.deepEqual(gone.map((row) => [row.failure_class, row.count]), [["route_gone", 1]]);
  const indexed = [...sql.exec("SELECT COUNT(*) AS n FROM job_models WHERE job_id = 'j1'")][0];
  assert.ok(indexed.n > 0, "a requeued job must be re-indexed so a sibling route can take it");
});

test("a 401 invalid credentials requeues the job and blocks account routes", async () => {
  const { coordinator, sql } = makeCoordinator({ ROUTE_UNAVAILABLE_BLOCK_SECONDS: "3600" });
  await coordinator.enqueueBatch([makeJob("j1")]);
  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 30);
  const job = plan.jobs[0];
  assert.equal(job.route_id, "route-a");

  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: job.id,
      lease_token: job.lease_token,
      attempt_id: "a1",
      planned_at: job.not_before_at,
      actual_start_at: now,
      actual_end_at: now + 100,
      outcome: "retryable_error",
      provider_status_code: 401,
      failure_class: "route_unavailable",
      rule_id: "http-401-invalid-credentials",
      scope: "account",
    },
  ]);

  const jobRow = [...sql.exec("SELECT state, transient_retry_count FROM jobs WHERE id = 'j1'")][0];
  assert.equal(jobRow.state, "queued");
  assert.equal(jobRow.transient_retry_count, 1);

  // Both route-a and sibling route-b (same gemini provider) must be blocked
  const routeA = [...sql.exec(
    "SELECT blocked_until, last_failure_class FROM routes WHERE route_id = 'route-a'"
  )][0];
  assert.ok(routeA.blocked_until >= now + 3_600_000 - 1000);
  assert.equal(routeA.last_failure_class, "route_unavailable");

  const routeB = [...sql.exec(
    "SELECT blocked_until, last_failure_class FROM routes WHERE route_id = 'route-b'"
  )][0];
  assert.ok(routeB.blocked_until >= now + 3_600_000 - 1000);
  assert.equal(routeB.last_failure_class, "route_unavailable");

  // route-c (mistral) must remain unblocked
  const routeC = [...sql.exec(
    "SELECT blocked_until FROM routes WHERE route_id = 'route-c'"
  )][0];
  assert.equal(routeC?.blocked_until ?? null, null);
});


test("purgePendingBatch and confirmPurge clean up old terminal jobs idempotently", async () => {
  const { coordinator, sql } = makeCoordinator({ COMPLETED_RETENTION_DAYS: "1" });
  await coordinator.enqueueBatch([makeJob("j1")]);
  const longAgo = Date.now() - 5 * 86_400_000;
  sql.exec(
    "UPDATE jobs SET state='completed', result_key='results/j1/x.json', updated_at=? WHERE id='j1'",
    longAgo
  );

  const pending = await coordinator.purgePendingBatch(10);
  assert.equal(pending.jobs.length, 1);
  assert.equal(pending.jobs[0].id, "j1");
  assert.equal(pending.jobs[0].payload_key, "payloads/j1/request.json");

  let rows = [...sql.exec("SELECT state FROM jobs WHERE id='j1'")];
  assert.equal(rows[0].state, "purge_pending");

  const result = await coordinator.confirmPurge(["j1"]);
  assert.equal(result.purged, 1);
  rows = [...sql.exec("SELECT id FROM jobs WHERE id='j1'")];
  assert.equal(rows.length, 0);

  // Repeating confirmPurge for the same (now-gone) id is a safe no-op.
  const again = await coordinator.confirmPurge(["j1"]);
  assert.equal(again.purged, 1); // counts attempted ids, not rows actually deleted; idempotent either way
});

test("confirmNeverAccepted reports which preassigned ids the DO has no record of", async () => {
  const { coordinator } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("accepted-1")]);
  const result = await coordinator.confirmNeverAccepted(["accepted-1", "never-sent-2"]);
  assert.deepEqual(result.neverAccepted, ["never-sent-2"]);
});

// --------------------------------------------------------------------------------------------
// Rows-read regression guards (2026-08-27 Durable Objects free-tier overage).
//
// The incident's cause was structural: a `bundles` table with no state index was full-scanned
// twice per cron tick and never pruned. Since 2026-10-07 the active bundles are a small map in
// the scheduler row, so a claim reads one singleton row for them however many bundles have run.
// --------------------------------------------------------------------------------------------

test("a claim keeps active bundles in the scheduler row, bounded by MAX_ACTIVE_BUNDLES", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_ACTIVE_BUNDLES: "2", MAX_BUNDLE_JOBS: "1" });
  await coordinator.enqueueBatch(Array.from({ length: 3 }, (_, i) => makeJob(`active-${i}`)));
  const now = Date.now();
  const first = await coordinator.claimDispatchWindow(now, 25);
  const second = await coordinator.claimDispatchWindow(now + 61_000, 25);
  assert.deepEqual(Object.keys(activeBundles(sql)).sort(), [first.bundle_id, second.bundle_id].sort());
  const third = await coordinator.claimDispatchWindow(now + 122_000, 25);
  assert.equal(third.claim_reason, "active_bundle_limit");
  assert.equal(
    sql.exec("SELECT COUNT(*) AS n FROM sqlite_master WHERE type = 'table' AND name = 'bundles'")[0].n,
    0
  );
});

test("_pruneTerminalRecords deletes aged-out usage cells, bounded per tick", async () => {
  const { coordinator, sql } = makeCoordinator({
    ATTEMPT_RETENTION_DAYS: "7",
    MAX_ATTEMPT_PRUNE_PER_TICK: "10",
  });
  const now = Date.now();
  const oldDay = new Date(now - 30 * 86_400_000).toISOString().slice(0, 10);
  for (let i = 0; i < 25; i++) {
    sql.exec(
      "INSERT INTO attempt_usage (utc_day, purpose, route_id, calls) VALUES (?, 'lane', ?, 1)",
      oldDay, `route-${i}`
    );
  }
  // Today's cell is inside the window and stays.
  sql.exec(
    "INSERT INTO attempt_usage (utc_day, purpose, route_id, calls) VALUES (?, 'lane', 'route-now', 1)",
    new Date(now).toISOString().slice(0, 10)
  );

  assert.deepEqual(
    coordinator._pruneTerminalRecords(now),
    { attemptUsageDeleted: 10, routeFailuresDeleted: 0 }
  );
  assert.equal([...sql.exec("SELECT COUNT(*) n FROM attempt_usage")][0].n, 16);

  // Repeated ticks drain the backlog and then stop finding work.
  coordinator._pruneTerminalRecords(now);
  assert.deepEqual(
    coordinator._pruneTerminalRecords(now),
    { attemptUsageDeleted: 5, routeFailuresDeleted: 0 }
  );
  assert.deepEqual(
    coordinator._pruneTerminalRecords(now),
    { attemptUsageDeleted: 0, routeFailuresDeleted: 0 }
  );
  assert.equal([...sql.exec("SELECT route_id FROM attempt_usage")][0].route_id, "route-now");
});

test("a zero per-tick prune cap pauses retention without affecting dispatch", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_ATTEMPT_PRUNE_PER_TICK: "0" });
  const now = Date.now();
  sql.exec(
    "INSERT INTO attempt_usage (utc_day, purpose, route_id, calls) VALUES ('2020-01-01', 'lane', 'r', 1)"
  );
  assert.deepEqual(
    coordinator._pruneTerminalRecords(now),
    { attemptUsageDeleted: 0, routeFailuresDeleted: 0 }
  );
  assert.equal([...sql.exec("SELECT COUNT(*) n FROM attempt_usage")][0].n, 1);

  await coordinator.enqueueBatch([makeJob("j1")]);
  assert.equal((await coordinator.claimDispatchWindow(now, 25)).jobs.length, 1);
});

// --------------------------------------------------------------------------------------------
// Consumption ack (review/44 "Consumption ack"). The client acks a job once its result is
// fetched, validated and durably written to the deferred registry, which is the real moment the
// DO row and its B2 objects stop being needed -- COMPLETED_RETENTION_DAYS is only the backstop.
// --------------------------------------------------------------------------------------------

/** Enqueue, claim and settle `jobId` with the given outcome, returning nothing. */
async function settleJob(coordinator, jobId, outcome, extra = {}, job = {}) {
  await coordinator.enqueueBatch([makeJob(jobId, job)]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const claimed = plan.jobs.find((j) => j.id === jobId);
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: claimed.id,
      lease_token: claimed.lease_token,
      attempt_id: `att-${jobId}`,
      planned_at: claimed.not_before_at,
      actual_start_at: Date.now(),
      actual_end_at: Date.now(),
      outcome,
      ...extra,
    },
  ]);
}

test("ackResults retires a completed job immediately, without waiting out COMPLETED_RETENTION_DAYS", async () => {
  const { coordinator, sql } = makeCoordinator();
  await settleJob(coordinator, "j1", "success", {
    provider_status_code: 200,
    result_key: "results/j1.json",
  });

  // Not yet ackable-by-age: freshly completed, so the time-based purge finds nothing.
  assert.deepEqual((await coordinator.purgePendingBatch(10)).jobs, []);

  const result = await coordinator.ackResults(["j1"]);
  assert.deepEqual(result, { acked: ["j1"], ignored: [] });
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id='j1'")][0].state, "purge_pending");

  // The existing cleanup handshake now picks it up and hands back both B2 keys to delete.
  const pending = await coordinator.purgePendingBatch(10);
  assert.deepEqual(pending.jobs.map((j) => j.id), ["j1"]);
  assert.equal(pending.jobs[0].result_key, "results/j1.json");
  await coordinator.confirmPurge(["j1"]);
  assert.equal([...sql.exec("SELECT id FROM jobs WHERE id='j1'")].length, 0);
});

test("ackResults refuses a failed job so the sweep's schema-correction path keeps its row", async () => {
  const { coordinator, sql } = makeCoordinator();
  await settleJob(coordinator, "bad", "terminal_error", { provider_status_code: 400 }, {
    policy_json: JSON.stringify({
      allowed_models: ["gemini/gemini-flash-lite"], allowed_route_ids: ["route-a"],
    }),
  });
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id='bad'")][0].state, "failed");

  const result = await coordinator.ackResults(["bad"]);
  assert.deepEqual(result, { acked: [], ignored: ["bad"] });
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id='bad'")][0].state, "failed");
});

test("ackResults never retires a job that is still queued or leased, and reports unknown ids", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("queued-1")]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const leasedId = plan.jobs[0].id;
  await coordinator.enqueueBatch([makeJob("queued-2")]);

  const result = await coordinator.ackResults([leasedId, "queued-2", "never-existed"]);
  assert.deepEqual(result.acked, []);
  assert.deepEqual(new Set(result.ignored), new Set([leasedId, "queued-2", "never-existed"]));
  const states = [...sql.exec("SELECT id, state FROM jobs ORDER BY id")];
  assert.deepEqual(states.find((r) => r.id === leasedId).state, "leased");
  assert.deepEqual(states.find((r) => r.id === "queued-2").state, "queued");
});

test("ackResults is idempotent and chunks past the 100 bound-parameter ceiling", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_BUNDLE_JOBS: "4" });
  const ids = Array.from({ length: 250 }, (_, i) => `bulk-${i}`);
  await coordinator.enqueueBatch(ids.map((id) => makeJob(id)));
  // Settle them all directly: this test is about ack chunking, not dispatch pacing.
  sql.exec("UPDATE jobs SET state='completed', result_key='r.json' WHERE state='queued'");

  const first = await coordinator.ackResults(ids);
  assert.equal(first.acked.length, 250);
  assert.deepEqual(first.ignored, []);
  assert.equal(
    [...sql.exec("SELECT COUNT(*) n FROM jobs WHERE state='purge_pending'")][0].n,
    250
  );

  // A replayed ack (client retry) is a harmless no-op, not an error.
  const second = await coordinator.ackResults(ids);
  assert.deepEqual(second.acked, []);
  assert.equal(second.ignored.length, 250);
});

test("purgePendingBatch re-lists a job stranded in purge_pending by a crashed cleanup run", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1")]);
  sql.exec(
    "UPDATE jobs SET state='completed', result_key='results/j1.json', updated_at=? WHERE id='j1'",
    Date.now() - 60 * 86_400_000
  );

  // First run marks it and hands back its keys...
  const first = await coordinator.purgePendingBatch(10);
  assert.deepEqual(first.jobs.map((j) => j.id), ["j1"]);
  // ...then the executor dies before confirmPurge. The row must not be stranded: the next run has
  // to hand back the very same keys so the orphaned B2 objects still get deleted.
  const second = await coordinator.purgePendingBatch(10);
  assert.deepEqual(second.jobs.map((j) => j.id), ["j1"]);
  assert.equal(second.jobs[0].payload_key, "payloads/j1/request.json");
  assert.equal(second.jobs[0].result_key, "results/j1.json");

  await coordinator.confirmPurge(["j1"]);
  assert.deepEqual((await coordinator.purgePendingBatch(10)).jobs, []);
});

test("purgePendingBatch honors its limit across carried-over and newly-eligible rows together", async () => {
  const { coordinator, sql } = makeCoordinator();
  const ids = Array.from({ length: 8 }, (_, i) => `j${i}`);
  await coordinator.enqueueBatch(ids.map((id) => makeJob(id)));
  sql.exec("UPDATE jobs SET state='completed', updated_at=? WHERE state='queued'",
    Date.now() - 60 * 86_400_000);

  const first = await coordinator.purgePendingBatch(3);
  assert.equal(first.jobs.length, 3); // 3 newly eligible, now purge_pending
  const second = await coordinator.purgePendingBatch(5);
  // 3 carried over + 2 newly eligible, never more than the limit.
  assert.equal(second.jobs.length, 5);
  assert.equal(
    [...sql.exec("SELECT COUNT(*) n FROM jobs WHERE state='purge_pending'")][0].n,
    5
  );
});

// A paid route deliberately given far more headroom than the free one it competes with: the
// capacity ranking alone would pick it every time. `allow_paid` is permission to spend when
// nothing free will do, not a preference for spending, so free must win regardless of headroom.
const FREE_VS_PAID_CATALOG = {
  model_aliases: {},
  // Paid listed first on purpose: the routes tie on capacity fraction (both unused), so without
  // an explicit free-before-paid term the tie falls through to catalog order and the paid route
  // wins. Listing free first would let this test pass with the bug still present.
  model_routes_map: { "opencode/mimo-v2.5-free": ["paid-large", "free-small"] },
  routes_by_id: {
    "free-small": {
      provider: "opencode",
      upstream_model: "mimo-v2.5-free",
      rpm: 5,
      rpd: 50,
      tpm: 100000,
      free: true,
      input_context_limit: 1000000,
      output_context_limit: 100000,
    },
    "paid-large": {
      provider: "siliconflow",
      upstream_model: "deepseek-ai/DeepSeek-V4-Flash-0731",
      rpm: 1000,
      rpd: 100000,
      tpm: 10000000,
      free: false,
      input_context_limit: 1000000,
      output_context_limit: 100000,
    },
  },
};

test("a job allowing paid still takes the free route when the paid one has more capacity", async () => {
  const { sql, storage } = createMockSqlStorage();
  const env = {
    MAX_JOBS_PER_UTC_DAY: "10000",
    MAX_BUNDLE_JOBS: "1",
    MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1",
    MAX_CONCURRENT_ROUTE_LANES: "5",
    MAX_ACTIVE_BUNDLES: "2",
    MAX_IN_FLIGHT_LLM_CALLS: "8",
    MAX_BUNDLES_PER_UTC_DAY: "1000",
    MAX_QUEUE_WAIT_SECONDS: "3600",
    LEASE_DURATION_SECONDS: "840",
    MAX_429_RETRIES: "1",
    MAX_429_BACKOFF_SECONDS: "5",
    ESTIMATED_CALL_DURATION_CEILING_SECONDS: "5",
    DISPATCH_LIMITS_OVERRIDE: FREE_VS_PAID_CATALOG,
  };
  const coordinator = new LLMSchedulerDO({ storage }, withTestReservations(env));
  const paidJob = (id) => ({
    id,
    idempotency_key: `key-${id}`,
    request_digest: `digest-${id}`,
    policy_json: JSON.stringify({
      allowed_models: ["opencode/mimo-v2.5-free"],
      allow_paid: true,
    }),
    prompt_family: "tags",
    input_token_estimate: 500,
    max_output_token_estimate: 200,
    payload_key: `payloads/${id}/request.json`,
  });

  // Spend some of the free route's capacity first, so the two routes are NOT tied on capacity
  // fraction: paid-large (1000 rpm / 100k rpd, untouched) now scores strictly higher than
  // free-small (5 rpm / 50 rpd, partly consumed). Without a real difference the comparator's
  // capacity terms tie and the assertion below would also pass with capacity ranked ahead of
  // free -- it would only be testing the tie-break, not the precedence.
  const t0 = Date.now();
  await coordinator.enqueueBatch([paidJob("warmup")]);
  const warm = await coordinator.claimDispatchWindow(t0, 25);
  assert.equal(warm.jobs[0].route_id, "free-small");
  await coordinator.completeBatch(warm.bundle_id, warm.execution_token, [
    {
      job_id: "warmup",
      lease_token: warm.jobs[0].lease_token,
      attempt_id: "warmup-attempt",
      planned_at: warm.jobs[0].not_before_at,
      actual_start_at: t0,
      actual_end_at: t0 + 500,
      observed_input_tokens: 500,
      observed_output_tokens: 200,
      outcome: "success",
      provider_status_code: 200,
      result_key: "results/warmup.json",
    },
  ]);

  const consumed = [...sql.exec("SELECT rpm_count, rpd_count FROM routes WHERE route_id=?", "free-small")];
  assert.ok(
    (consumed[0]?.rpm_count || 0) > 0 || (consumed[0]?.rpd_count || 0) > 0,
    "the free route must actually have spent capacity for this test to mean anything",
  );

  await coordinator.enqueueBatch([paidJob("paid-allowed")]);
  const plan = await coordinator.claimDispatchWindow(t0 + 60_000, 25);
  assert.equal(plan.jobs.length, 1);
  assert.equal(
    plan.jobs[0].route_id,
    "free-small",
    "allow_paid must not send a job to a paid route while a free one has capacity, even when the "
      + "paid route ranks higher on available capacity",
  );
});

// A backup-tier route (BeatAPI's single-flight free chat legs, review/49 section 4c) listed first
// and given more headroom than the primary it pools with: the capacity ranking alone would pick
// it. Backup is spill capacity, so the primary must win while it has any capacity left, and the
// backup must still serve once the primary is spent.
const PRIMARY_VS_BACKUP_CATALOG = {
  model_aliases: {},
  model_routes_map: { "deepseek/deepseek-v4-flash": ["backup-idle", "primary-small"] },
  routes_by_id: {
    "backup-idle": {
      provider: "beatapi",
      upstream_model: "deepseek-v4-flash-0731-free",
      rpm: 1000,
      rpd: 100000,
      free: true,
      tier: "backup",
      input_context_limit: 1000000,
      output_context_limit: 100000,
    },
    "primary-small": {
      provider: "orcarouter",
      upstream_model: "deepseek/deepseek-v4-flash-free",
      rpm: 1000,
      rpd: 2,
      free: true,
      input_context_limit: 1000000,
      output_context_limit: 100000,
    },
  },
};

test("a backup-tier route is used only after the pool's primary routes run out", async () => {
  const { sql, storage } = createMockSqlStorage();
  const env = {
    MAX_JOBS_PER_UTC_DAY: "10000",
    MAX_BUNDLE_JOBS: "1",
    MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1",
    MAX_CONCURRENT_ROUTE_LANES: "5",
    MAX_ACTIVE_BUNDLES: "2",
    MAX_IN_FLIGHT_LLM_CALLS: "8",
    MAX_BUNDLES_PER_UTC_DAY: "1000",
    MAX_QUEUE_WAIT_SECONDS: "3600",
    LEASE_DURATION_SECONDS: "840",
    MAX_429_RETRIES: "1",
    MAX_429_BACKOFF_SECONDS: "5",
    ESTIMATED_CALL_DURATION_CEILING_SECONDS: "5",
    DISPATCH_LIMITS_OVERRIDE: PRIMARY_VS_BACKUP_CATALOG,
  };
  const coordinator = new LLMSchedulerDO({ storage }, withTestReservations(env));
  const job = (id) => ({
    id,
    idempotency_key: `key-${id}`,
    request_digest: `digest-${id}`,
    policy_json: JSON.stringify({ allowed_models: ["deepseek/deepseek-v4-flash"] }),
    prompt_family: "tags",
    input_token_estimate: 500,
    max_output_token_estimate: 200,
    payload_key: `payloads/${id}/request.json`,
  });
  const runOne = async (id, at) => {
    await coordinator.enqueueBatch([job(id)]);
    const plan = await coordinator.claimDispatchWindow(at, 25);
    assert.equal(plan.jobs.length, 1, id);
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
      {
        job_id: id,
        lease_token: plan.jobs[0].lease_token,
        attempt_id: `${id}-attempt`,
        planned_at: plan.jobs[0].not_before_at,
        actual_start_at: at,
        actual_end_at: at + 500,
        observed_input_tokens: 500,
        observed_output_tokens: 200,
        outcome: "success",
        provider_status_code: 200,
        result_key: `results/${id}.json`,
      },
    ]);
    return plan.jobs[0].route_id;
  };

  // All three claims must fall in one UTC day: the primary's daily quota resets at midnight, and
  // a run started at 23:58 UTC otherwise sees it refilled before the third claim.
  const now = Date.now();
  const msToMidnight = 86_400_000 - (now % 86_400_000);
  const t0 = msToMidnight < 300_000 ? now + msToMidnight + 1_000 : now;
  // Untouched, both score full capacity; the backup is listed first, so only the tier term
  // keeps it from winning the tie.
  assert.equal(await runOne("first", t0), "primary-small");
  // The primary is now half spent and scores strictly below the idle backup: precedence, not a
  // tie-break, must still choose the primary.
  const consumed = [...sql.exec("SELECT rpd_count FROM routes WHERE route_id=?", "primary-small")];
  assert.ok((consumed[0]?.rpd_count || 0) > 0, "the primary must have spent capacity");
  assert.equal(await runOne("second", t0 + 60_000), "primary-small");
  // Primary's daily quota is spent: the backup now serves instead of the job waiting.
  assert.equal(await runOne("third", t0 + 120_000), "backup-idle");
});

// `yields_to` (review/53 PR1): BeatAPI's free chat routes share one single-flight account window
// with JEV, so a chat route that yields must step aside while JEV has queued work -- and the job it
// holds back must stay queued (an ordering rule like a pause), never be failed as unroutable.
const YIELD_CATALOG = {
  model_aliases: {},
  model_routes_map: {
    "typesafe/jev-1.13": ["beatapi_jev"],
    "deepseek/deepseek-v4-pro": ["beatapi_v4_pro"],
  },
  routes_by_id: {
    beatapi_jev: {
      model: "typesafe/jev-1.13",
      provider: "beatapi",
      upstream_model: "jev-1.13-free",
      api_shape: "systemone",
      request_path: "/systemone",
      rpm: 1000,
      rpd: 100000,
      free: true,
      input_context_limit: 64000,
      output_context_limit: 4096,
    },
    beatapi_v4_pro: {
      model: "deepseek/deepseek-v4-pro",
      provider: "beatapi",
      upstream_model: "deepseek-v4-pro-free",
      rpm: 1000,
      rpd: 100000,
      free: true,
      tier: "backup",
      yields_to: ["beatapi_jev"],
      input_context_limit: 128000,
      output_context_limit: 16384,
    },
  },
};

test("a yielding route steps aside while the route it yields to has queued work", async () => {
  const { sql, storage } = createMockSqlStorage();
  const env = {
    MAX_JOBS_PER_UTC_DAY: "10000",
    MAX_BUNDLE_JOBS: "4",
    MAX_JOBS_PER_ROUTE_PER_BUNDLE: "4",
    MAX_CONCURRENT_ROUTE_LANES: "5",
    MAX_ACTIVE_BUNDLES: "4",
    MAX_IN_FLIGHT_LLM_CALLS: "8",
    MAX_BUNDLES_PER_UTC_DAY: "1000",
    MAX_QUEUE_WAIT_SECONDS: "3600",
    LEASE_DURATION_SECONDS: "840",
    MAX_429_RETRIES: "1",
    MAX_429_BACKOFF_SECONDS: "5",
    ESTIMATED_CALL_DURATION_CEILING_SECONDS: "5",
    DISPATCH_LIMITS_OVERRIDE: YIELD_CATALOG,
  };
  const coordinator = new LLMSchedulerDO({ storage }, withTestReservations(env));
  const job = (id, model, outputTokens = 200) => ({
    id,
    idempotency_key: `key-${id}`,
    request_digest: `digest-${id}`,
    policy_json: JSON.stringify({ allowed_models: [model] }),
    prompt_family: "tags",
    input_token_estimate: 500,
    max_output_token_estimate: outputTokens,
    payload_key: `payloads/${id}/request.json`,
  });
  const state = (id) => [...sql.exec("SELECT state FROM jobs WHERE id = ?", id)][0]?.state;

  const t0 = Date.now();
  await coordinator.enqueueBatch([job("chat", "deepseek/deepseek-v4-pro"), job("jev", "typesafe/jev-1.13")]);
  const first = await coordinator.claimDispatchWindow(t0, 25);
  const firstIds = first.jobs.map((entry) => entry.job_id || entry.id);
  assert.ok(firstIds.includes("jev"), "JEV's own work is claimed");
  assert.ok(!firstIds.includes("chat"), "the yielding chat route must not take the account while JEV work is queued");
  assert.equal(state("chat"), "queued", "held back, not failed as unroutable");

  // With no JEV work queued, the same chat job is claimable on its yielding route.
  const second = await coordinator.claimDispatchWindow(t0 + 60_000, 25);
  assert.deepEqual(second.jobs.map((entry) => entry.job_id || entry.id), ["chat"]);
  assert.equal(second.jobs[0].route_id, "beatapi_v4_pro");
});

test("a 402-requeued job is claimable again, not stranded queued-without-index", async () => {
  // Claiming a job deletes its job_models index rows. A requeue that only rewrites `state` leaves
  // the job queued with a stale lease and no index row, so claimDispatchWindow can never select it
  // again -- silently stranded, and invisible to the operator requeue script, which only reads
  // v1's R2 queue. The second claim below is the actual assertion.
  const { coordinator } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-402")]);

  const first = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(first.jobs.length, 1);
  const claimed = first.jobs[0];

  const t = Date.now();
  await coordinator.completeBatch(first.bundle_id, first.execution_token, [
    {
      job_id: claimed.id,
      lease_token: claimed.lease_token,
      attempt_id: "attempt-402",
      planned_at: claimed.not_before_at,
      actual_start_at: t,
      actual_end_at: t + 500,
      observed_input_tokens: 400,
      observed_output_tokens: 0,
      outcome: "retryable_error",
      provider_status_code: 402,
    },
  ]);

  const second = await coordinator.claimDispatchWindow(Date.now() + 120_000, 25);
  assert.equal(second.jobs.length, 1, "the 402-requeued job must be claimable again");
  assert.equal(second.jobs[0].id, "j-402");
});

// A provider whose daily quota rolls at midnight Pacific, probed at a moment when UTC and Pacific
// disagree about the date: 2026-08-29T03:00Z is still 2026-08-28 20:00 in America/Los_Angeles.
// Keying the daily window on UTC (or on a rolling 24h from first use) gets this backwards.
const PACIFIC_CATALOG = {
  model_aliases: {},
  model_routes_map: { "gemini/flash-lite": ["gem-a"] },
  providers: { gemini: { reset_timezone: "America/Los_Angeles" } },
  routes_by_id: {
    "gem-a": {
      provider: "gemini",
      upstream_model: "flash-lite",
      rpm: 15,
      rpd: 250,
      tpm: 250000,
      free: true,
      input_context_limit: 1000000,
      output_context_limit: 65536,
    },
  },
};
const PACIFIC_NOW = Date.parse("2026-08-29T03:00:00Z"); // 2026-08-28 20:00 Pacific

function pacificCoordinator() {
  const { sql, storage } = createMockSqlStorage();
  const coordinator = new LLMSchedulerDO(
    { storage },
    withTestReservations({
      MAX_JOBS_PER_UTC_DAY: "10000",
      MAX_BUNDLE_JOBS: "1",
      MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1",
      MAX_CONCURRENT_ROUTE_LANES: "5",
      MAX_ACTIVE_BUNDLES: "2",
      MAX_IN_FLIGHT_LLM_CALLS: "8",
      MAX_BUNDLES_PER_UTC_DAY: "1000",
      MAX_QUEUE_WAIT_SECONDS: "86400",
      LEASE_DURATION_SECONDS: "840",
      MAX_429_RETRIES: "1",
      MAX_429_BACKOFF_SECONDS: "5",
      ESTIMATED_CALL_DURATION_CEILING_SECONDS: "5",
      DISPATCH_LIMITS_OVERRIDE: PACIFIC_CATALOG,
    })
  );
  return { coordinator, sql };
}

function pacificJob(id) {
  return {
    id,
    idempotency_key: `key-${id}`,
    request_digest: `digest-${id}`,
    policy_json: JSON.stringify({ allowed_models: ["gemini/flash-lite"], allow_paid: false }),
    prompt_family: "tags",
    input_token_estimate: 500,
    max_output_token_estimate: 200,
    payload_key: `payloads/${id}/request.json`,
  };
}

test("a daily quota spent earlier the same Pacific day still blocks, even though UTC has rolled", async () => {
  const { coordinator, sql } = pacificCoordinator();
  await coordinator.enqueueBatch([pacificJob("j-pt-1")]);
  coordinator._getOrCreateRouteLedger("gem-a", PACIFIC_NOW, PACIFIC_CATALOG.routes_by_id["gem-a"]);
  // Exhausted earlier today in Pacific terms. UTC is already 2026-08-29, so a UTC-keyed (or
  // rolling-window) implementation would wrongly consider this reset.
  sql.exec("UPDATE routes SET rpd_count = 250, rpd_day_key = '2026-08-28' WHERE route_id = 'gem-a'");

  const plan = await coordinator.claimDispatchWindow(PACIFIC_NOW, 25);
  assert.equal(plan.jobs.length, 0, "the provider's day has not rolled yet, so nothing may dispatch");
});

test("once the Pacific day rolls, the quota resets even though under 24h has passed", async () => {
  const { coordinator, sql } = pacificCoordinator();
  await coordinator.enqueueBatch([pacificJob("j-pt-2")]);
  coordinator._getOrCreateRouteLedger("gem-a", PACIFIC_NOW, PACIFIC_CATALOG.routes_by_id["gem-a"]);
  // Exhausted yesterday in Pacific terms; the provider has since rolled over.
  sql.exec("UPDATE routes SET rpd_count = 250, rpd_day_key = '2026-08-27' WHERE route_id = 'gem-a'");

  const plan = await coordinator.claimDispatchWindow(PACIFIC_NOW, 25);
  assert.equal(plan.jobs.length, 1, "a rolled-over daily quota must not keep the model out");
  assert.equal(plan.jobs[0].route_id, "gem-a");
});

test("_capacityFraction reads the daily quota on the provider's calendar, not UTC", () => {
  // Direct unit assertion: with one model the ranking order is unobservable end-to-end, so the
  // score has to be checked here or a UTC-keyed regression slips through.
  const { coordinator } = pacificCoordinator();
  const route = {
    ...PACIFIC_CATALOG.routes_by_id["gem-a"],
    route_id: "gem-a",
    reset_timezone: "America/Los_Angeles",
    rpm_window_start: 0,
    rpm_count: 0,
    rpd_count: 250,
    tpm_window_start: 0,
    tpm_reserved: 0,
    full_token_budget: 250000 * 5,
    token_budget_updated_at: PACIFIC_NOW,
    blocked_until: null,
    buffer_seconds: 0,
  };
  // Spent earlier the same Pacific day -> no capacity, even though UTC has already rolled to 08-29.
  assert.equal(
    coordinator._capacityFraction({ ...route, rpd_day_key: "2026-08-28" }, PACIFIC_NOW, 60),
    0,
  );
  // Spent the previous Pacific day -> the provider has reset, so full daily headroom.
  assert.ok(
    coordinator._capacityFraction({ ...route, rpd_day_key: "2026-08-27" }, PACIFIC_NOW, 60) > 0,
  );
});

test("a reservation stamps the provider's calendar day, not a rolling-window anchor", async () => {
  const { coordinator, sql } = pacificCoordinator();
  await coordinator.enqueueBatch([pacificJob("j-pt-3")]);
  const plan = await coordinator.claimDispatchWindow(PACIFIC_NOW, 25);
  assert.equal(plan.jobs.length, 1);

  const row = [...sql.exec("SELECT rpd_day_key, rpd_count FROM routes WHERE route_id='gem-a'")][0];
  assert.equal(row.rpd_day_key, "2026-08-28", "must record the Pacific date, not UTC's 08-29");
  assert.equal(row.rpd_count, 1);
});

test("a capacity-400 requeues the job and stands the route down, like a final 5xx", async () => {
  // v2's half of the OpenCode Zen case: HTTP 400 whose body blames the provider's own upstream.
  // The DO never sees payloads, so the dispatcher does the sniffing and completeBatch keys off
  // the pair (retryable_error, 400) alone. Without the pairing this fell to the generic branch,
  // failing the job and leaving the route selectable for every sibling behind it.
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-cap-400")]);

  const first = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(first.jobs.length, 1);
  const claimed = first.jobs[0];
  const routeId = claimed.route_id;

  const t = Date.now();
  await coordinator.completeBatch(first.bundle_id, first.execution_token, [
    {
      job_id: claimed.id,
      lease_token: claimed.lease_token,
      attempt_id: "attempt-cap-400",
      planned_at: claimed.not_before_at,
      actual_start_at: t,
      actual_end_at: t + 500,
      observed_input_tokens: 400,
      observed_output_tokens: 0,
      outcome: "retryable_error",
      provider_status_code: 400,
    },
  ]);

  const blockedUntil = [...sql.exec(
    "SELECT blocked_until FROM routes WHERE route_id=?", routeId)][0]?.blocked_until;
  assert.ok(blockedUntil && blockedUntil > t, "the unreachable route must be stood down");
  // Clear it so the retry below is testing job recoverability, not this same block.
  sql.exec("UPDATE routes SET blocked_until = 0 WHERE route_id = ?", routeId);

  const second = await coordinator.claimDispatchWindow(Date.now() + 120_000, 25);
  assert.equal(second.jobs.length, 1, "the job must be retried, not destroyed");
  assert.equal(second.jobs[0].id, "j-cap-400");
});

test("a provider missing-function 404 requeues and cools only the affected route", async () => {
  // NVIDIA NIM reports a retired hosted function as HTTP 404. It is not a malformed job, so the
  // classifier must preserve the upstream_capacity signal through completeBatch; otherwise this
  // response is terminal and every large submission is lost before lane backups can activate.
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-cap-404")]);

  const first = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(first.jobs.length, 1);
  const claimed = first.jobs[0];
  const routeId = claimed.route_id;

  const t = Date.now();
  await coordinator.completeBatch(first.bundle_id, first.execution_token, [
    {
      job_id: claimed.id,
      lease_token: claimed.lease_token,
      attempt_id: "attempt-cap-404",
      planned_at: claimed.not_before_at,
      actual_start_at: t,
      actual_end_at: t + 500,
      observed_input_tokens: 400,
      observed_output_tokens: 0,
      outcome: "retryable_error",
      provider_status_code: 404,
      failure_class: "upstream_capacity",
    },
  ]);

  const route = [...sql.exec(
    "SELECT blocked_until, upstream_capacity_streak FROM routes WHERE route_id=?",
    routeId,
  )][0];
  assert.ok(route.blocked_until && route.blocked_until > t, "the missing function route is cooled");
  assert.equal(route.upstream_capacity_streak, 1);

  sql.exec("UPDATE routes SET blocked_until = 0 WHERE route_id = ?", routeId);
  const second = await coordinator.claimDispatchWindow(Date.now() + 120_000, 25);
  assert.equal(second.jobs.length, 1, "the job must be retried, not destroyed");
  assert.equal(second.jobs[0].id, "j-cap-404");
});

test("upstream_capacity refusals retry without spending the job's retry budget", async () => {
  // 2026-11-19: NVIDIA MiniMax answered 4 of 7 probes with 529 and admitted the rest, so a
  // capacity refusal is never the job's fault. Even a job far past the upstream retry ceiling
  // requeues, and its transient_retry_count is left alone; the route cooldown paces retries.
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-cap-loop")]);
  sql.exec("UPDATE jobs SET transient_retry_count = 50 WHERE id = 'j-cap-loop'");
  for (let i = 0; i < 3; i += 1) {
    sql.exec("UPDATE routes SET blocked_until = 0");
    const t = Date.now() + i * 120_000;
    const plan = await coordinator.claimDispatchWindow(t, 25);
    assert.equal(plan.jobs.length, 1, `attempt ${i} must be claimable`);
    const claimed = plan.jobs[0];
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
      {
        job_id: claimed.id,
        lease_token: claimed.lease_token,
        attempt_id: `attempt-cap-loop-${i}`,
        planned_at: claimed.not_before_at,
        actual_start_at: t,
        actual_end_at: t + 500,
        observed_input_tokens: 400,
        observed_output_tokens: 0,
        outcome: "retryable_error",
        provider_status_code: 529,
        failure_class: "upstream_capacity",
      },
    ]);
    const row = [...sql.exec(
      "SELECT state, transient_retry_count FROM jobs WHERE id = 'j-cap-loop'"
    )][0];
    assert.equal(row.state, "queued", "a capacity refusal never fails the job");
    assert.equal(row.transient_retry_count, 50, "a capacity refusal spends no retry budget");
  }
});

test("a provider input-limit failure requeues for a sibling route", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-input-limit")]);

  const first = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(first.jobs.length, 1);
  const claimed = first.jobs[0];
  const now = Date.now();
  await coordinator.completeBatch(first.bundle_id, first.execution_token, [
    {
      job_id: claimed.id,
      lease_token: claimed.lease_token,
      attempt_id: "attempt-input-limit",
      planned_at: claimed.not_before_at,
      actual_start_at: now,
      actual_end_at: now + 100,
      outcome: "terminal_error",
      provider_status_code: 500,
      failure_class: "route_input_limit",
    },
  ]);

  const job = [...sql.exec(
    "SELECT state, transient_retry_count, size_excluded_routes FROM jobs WHERE id='j-input-limit'"
  )][0];
  assert.equal(job.state, "queued");
  // A size rejection is not a transient failure: the 5xx retry budget is untouched.
  assert.equal(job.transient_retry_count, 0);
  assert.deepEqual(JSON.parse(job.size_excluded_routes), [claimed.route_id]);
  const route = [...sql.exec(
    "SELECT blocked_until, last_failure_class FROM routes WHERE route_id=?",
    claimed.route_id
  )][0];
  // The route is NOT stood down for other jobs; the rejection is only recorded.
  assert.ok(!route.blocked_until);
  assert.equal(route.last_failure_class, "route_input_limit");

  const second = await coordinator.claimDispatchWindow(now + 1_000, 25);
  assert.equal(second.jobs.length, 1);
  assert.equal(second.jobs[0].id, "j-input-limit");
  assert.notEqual(second.jobs[0].route_id, claimed.route_id);
});

test("a size rejection leaves the route selectable for other jobs", async () => {
  const { coordinator } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-big")]);
  const first = await coordinator.claimDispatchWindow(Date.now(), 25);
  const big = first.jobs[0];
  const t = Date.now();
  await coordinator.completeBatch(first.bundle_id, first.execution_token, [
    {
      job_id: big.id,
      lease_token: big.lease_token,
      attempt_id: "attempt-big",
      planned_at: big.not_before_at,
      actual_start_at: t,
      actual_end_at: t + 100,
      outcome: "terminal_error",
      provider_status_code: 400,
      failure_class: "route_input_limit",
    },
  ]);
  // A small job enqueued right after can still be claimed on the very route that rejected the big
  // one (the big job itself is excluded from that route, so it cannot take the slot).
  // Pin the small job to the route that rejected the big one: it can only be claimed there if the
  // route was not stood down.
  await coordinator.enqueueBatch([
    makeJob("j-small", {
      policy_json: JSON.stringify({
        allowed_models: ["gemini/gemini-flash-lite"],
        allow_paid: false,
        allowed_route_ids: [big.route_id],
      }),
    }),
  ]);
  const seen = new Map();
  for (let i = 0; i < 4; i += 1) {
    const plan = await coordinator.claimDispatchWindow(t + 1_000 + i * 90_000, 25);
    for (const job of plan.jobs) seen.set(job.id, job.route_id);
  }
  assert.equal(seen.get("j-small"), big.route_id, "the small job runs on the rejecting route");
  assert.ok(seen.has("j-big"), "the big job is dispatched to a sibling route");
  assert.notEqual(seen.get("j-big"), big.route_id, "never back to the rejecting route");
});

test("a job rejected for size by every route fails to its producer as input_too_large", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-too-big")]);
  let when = Date.now();
  const tried = [];
  for (let attempt = 0; attempt < 6; attempt += 1) {
    const plan = await coordinator.claimDispatchWindow(when, 25);
    if (plan.jobs.length === 0) break;
    const claimed = plan.jobs[0];
    tried.push(claimed.route_id);
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
      {
        job_id: claimed.id,
        lease_token: claimed.lease_token,
        attempt_id: `attempt-too-big-${attempt}`,
        planned_at: claimed.not_before_at,
        actual_start_at: when,
        actual_end_at: when + 100,
        outcome: "terminal_error",
        provider_status_code: 400,
        failure_class: "route_input_limit",
      },
    ]);
    when += 90_000;
  }
  assert.equal(new Set(tried).size, tried.length, "no route is tried twice for the same job");
  const job = [...sql.exec(
    "SELECT state, terminal_reason, transient_retry_count FROM jobs WHERE id='j-too-big'"
  )][0];
  assert.equal(job.state, "failed");
  assert.equal(job.terminal_reason, "split_required");
  assert.equal(job.transient_retry_count, 0);
});

test("a size rejection reported as a retryable 5xx still fails when no route is left", async () => {
  // The executor can map a classified size error to retryable_error; the 5xx retry predicates
  // must not requeue a job that has no sibling route left.
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-5xx-size")]);
  let when = Date.now();
  for (let attempt = 0; attempt < 6; attempt += 1) {
    const plan = await coordinator.claimDispatchWindow(when, 25);
    if (plan.jobs.length === 0) break;
    const claimed = plan.jobs[0];
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
      {
        job_id: claimed.id,
        lease_token: claimed.lease_token,
        attempt_id: `attempt-5xx-size-${attempt}`,
        planned_at: claimed.not_before_at,
        actual_start_at: when,
        actual_end_at: when + 100,
        outcome: "retryable_error",
        provider_status_code: 500,
        failure_class: "route_input_limit",
      },
    ]);
    when += 90_000;
  }
  const job = [...sql.exec(
    "SELECT state, terminal_reason FROM jobs WHERE id='j-5xx-size'"
  )][0];
  assert.equal(job.state, "failed");
  assert.equal(job.terminal_reason, "split_required");
});

test("a size rejection records the smallest refused input on the route", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-learn-reject", { input_token_estimate: 4000 })]);
  const first = await coordinator.claimDispatchWindow(Date.now(), 25);
  const claimed = first.jobs[0];
  const t = Date.now();
  await coordinator.completeBatch(first.bundle_id, first.execution_token, [
    {
      job_id: claimed.id,
      lease_token: claimed.lease_token,
      attempt_id: "attempt-learn-reject",
      planned_at: claimed.not_before_at,
      actual_start_at: t,
      actual_end_at: t + 100,
      outcome: "terminal_error",
      provider_status_code: 400,
      failure_class: "route_input_limit",
    },
  ]);
  const row = [...sql.exec(
    "SELECT input_rejected_min, input_rejected_at FROM routes WHERE route_id=?", claimed.route_id
  )][0];
  assert.ok(row.input_rejected_min >= 4000, "recorded in the provider's tokens (ratio >= 1)");
  assert.ok(row.input_rejected_at >= t);
});

test("a 429 route_input_limit updates input_rejected_min and excludes route", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([
    makeJob("j-429-oversize", { input_token_estimate: 80000 }),
  ]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const claimed = plan.jobs[0];
  const t = Date.now();
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: claimed.id,
      lease_token: claimed.lease_token,
      attempt_id: "attempt-429-oversize",
      planned_at: claimed.not_before_at,
      actual_start_at: t,
      actual_end_at: t + 100,
      outcome: "terminal_error",
      provider_status_code: 429,
      failure_class: "route_input_limit",
    },
  ]);
  const routeRow = [...sql.exec(
    "SELECT input_rejected_min, input_rejected_at, last_failure_class, blocked_until " +
    "FROM routes WHERE route_id=?",
    claimed.route_id
  )][0];
  assert.ok(routeRow.input_rejected_min >= 80000, "input_rejected_min is updated");
  assert.ok(routeRow.input_rejected_at >= t);
  assert.equal(routeRow.last_failure_class, "route_input_limit");
  assert.ok(!routeRow.blocked_until, "route is not blocked");

  const jobRow = [...sql.exec(
    "SELECT state, size_excluded_routes FROM jobs WHERE id='j-429-oversize'"
  )][0];
  assert.equal(jobRow.state, "queued");
  assert.deepEqual(JSON.parse(jobRow.size_excluded_routes), [claimed.route_id]);
});

test("content_policy_violation excludes route without setting input_rejected_min", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([
    makeJob("j-policy-1", { input_token_estimate: 500 }),
  ]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const claimed = plan.jobs[0];
  const t = Date.now();
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: claimed.id,
      lease_token: claimed.lease_token,
      attempt_id: "attempt-policy",
      planned_at: claimed.not_before_at,
      actual_start_at: t,
      actual_end_at: t + 100,
      outcome: "retryable_error",
      provider_status_code: 400,
      failure_class: "content_policy_violation",
    },
  ]);

  const routeRow = [...sql.exec(
    "SELECT input_rejected_min, blocked_until, input_window_json FROM routes WHERE route_id=?",
    claimed.route_id
  )][0];
  assert.equal(routeRow.input_rejected_min || 0, 0, "must not update input_rejected_min");
  assert.ok(!routeRow.blocked_until, "must not block route");
  const windowEntries = JSON.parse(routeRow.input_window_json || "[]");
  assert.equal(windowEntries.length, 0, "non-consuming failure must prune input_window_json");

  const jobRow = [...sql.exec(
    "SELECT state, transient_retry_count, size_excluded_routes FROM jobs WHERE id='j-policy-1'"
  )][0];
  assert.equal(jobRow.state, "queued");
  assert.equal(jobRow.transient_retry_count, 0, "transient retry count untouched");
  assert.deepEqual(JSON.parse(jobRow.size_excluded_routes), [claimed.route_id]);

  // Re-claim moves to a sibling route, not the excluded one
  const second = await coordinator.claimDispatchWindow(t + 1000, 25);
  assert.equal(second.jobs.length, 1);
  assert.equal(second.jobs[0].id, "j-policy-1");
  assert.notEqual(second.jobs[0].route_id, claimed.route_id);
});

test("HTTP 200 policy refusal retains observed usage and excludes only this job", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("filtered-200", { input_token_estimate: 500 })]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const claimed = plan.jobs[0];
  const t = Date.now();
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [{
    job_id: claimed.id, lease_token: claimed.lease_token, attempt_id: "filter-200",
    planned_at: claimed.not_before_at, actual_start_at: t, actual_end_at: t + 100,
    outcome: "retryable_error", provider_status_code: 200,
    failure_class: "content_policy_violation", observed_input_tokens: 500,
    observed_output_tokens: 0,
  }]);
  const job = [...sql.exec("SELECT state, size_excluded_routes FROM jobs WHERE id='filtered-200'")][0];
  assert.equal(job.state, "queued");
  assert.deepEqual(JSON.parse(job.size_excluded_routes), [claimed.route_id]);
  const route = [...sql.exec("SELECT settled_usage, blocked_until, tpm_reserved FROM routes WHERE route_id=?",
    claimed.route_id)][0];
  assert.equal(route.settled_usage, 500, "a served refusal must retain reported usage");
  assert.equal(route.tpm_reserved, 500, "the current TPM window settles to observed input");
  assert.ok(!route.blocked_until, "other jobs may still use this route");
  const next = await coordinator.claimDispatchWindow(t + 1000, 25);
  assert.equal(next.jobs[0].id, "filtered-200");
  assert.notEqual(next.jobs[0].route_id, claimed.route_id);
});

test("filtered response does not alter a newer TPM reservation window", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("filter-old-window", { input_token_estimate: 500 })]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const claimed = plan.jobs[0];
  const lease = [...sql.exec("SELECT reservation_tpm_window_start FROM jobs WHERE id=?", claimed.id)][0];
  sql.exec("UPDATE routes SET tpm_window_start=?, tpm_reserved=? WHERE route_id=?",
    lease.reservation_tpm_window_start + 60000, 1234, claimed.route_id);
  const t = Date.now();
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [{
    job_id: claimed.id, lease_token: claimed.lease_token, attempt_id: "old-window-filter",
    planned_at: claimed.not_before_at, actual_start_at: t, actual_end_at: t + 100,
    outcome: "retryable_error", provider_status_code: 200,
    failure_class: "content_policy_violation", observed_input_tokens: 500, observed_output_tokens: 0,
  }]);
  const row = [...sql.exec("SELECT tpm_reserved FROM routes WHERE route_id=?", claimed.route_id)][0];
  assert.equal(row.tpm_reserved, 1234);
});

test("content filter activates an allowed backup model when primary routes are excluded", async () => {
  const { coordinator } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("filter-backup", {
    policy_json: JSON.stringify({
      allowed_models: ["gemini/gemini-flash-lite"], backup_models: ["mistral/mistral-small"],
      backup_after_attempts: 5, allowed_route_ids: ["route-a", "route-c"], allow_paid: false,
    }),
  })]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const claimed = plan.jobs[0];
  assert.equal(claimed.route_id, "route-a");
  const t = Date.now();
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [{
    job_id: claimed.id, lease_token: claimed.lease_token, attempt_id: "filter-backup-attempt",
    planned_at: claimed.not_before_at, actual_start_at: t, actual_end_at: t + 100,
    outcome: "retryable_error", provider_status_code: 200,
    failure_class: "content_policy_violation", observed_input_tokens: 500,
    observed_output_tokens: 0,
  }]);
  const next = await coordinator.claimDispatchWindow(t + 1000, 25);
  assert.equal(next.jobs[0].route_id, "route-c");
});

for (const policyStatus of [200, 400]) test(`content policy ${policyStatus} on sole route fails terminally`, async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([
    makeJob("j-policy-sole", {
      input_token_estimate: 500,
      policy_json: JSON.stringify({
        allowed_models: ["gemini/gemini-flash-lite"],
        allow_paid: false,
        allowed_route_ids: ["route-a"],
      }),
    }),
  ]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(plan.jobs.length, 1);
  const claimed = plan.jobs[0];
  const t = Date.now();
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: claimed.id,
      lease_token: claimed.lease_token,
      attempt_id: "attempt-policy-sole",
      planned_at: claimed.not_before_at,
      actual_start_at: t,
      actual_end_at: t + 100,
      outcome: "retryable_error",
      provider_status_code: policyStatus,
      failure_class: "content_policy_violation",
    },
  ]);

  const jobRow = [...sql.exec(
    "SELECT state, terminal_reason FROM jobs WHERE id='j-policy-sole'"
  )][0];
  assert.equal(jobRow.state, "failed");
  assert.equal(jobRow.terminal_reason, "content_policy_violation");
});

test("a success raises the route's accepted-input high-water mark and never lowers it", async () => {
  const { coordinator, sql } = makeCoordinator();
  let pinned = null;
  let turn = 0;
  const complete = async (id, observedInput) => {
    const policy = { allowed_models: ["gemini/gemini-flash-lite"], allow_paid: false };
    if (pinned) policy.allowed_route_ids = [pinned];
    await coordinator.enqueueBatch([makeJob(id, { policy_json: JSON.stringify(policy) })]);
    turn += 1;
    const plan = await coordinator.claimDispatchWindow(Date.now() + turn * 120_000, 25);
    const claimed = plan.jobs.find((j) => j.id === id);
    assert.ok(claimed, `${id} was claimed`);
    const t = Date.now();
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
      {
        job_id: claimed.id,
        lease_token: claimed.lease_token,
        attempt_id: `attempt-${id}`,
        planned_at: claimed.not_before_at,
        actual_start_at: t,
        actual_end_at: t + 100,
        outcome: "success",
        provider_status_code: 200,
        observed_input_tokens: observedInput,
        observed_output_tokens: 50,
        result_key: `results/${id}.json`,
      },
    ]);
    pinned ??= claimed.route_id;
    return [...sql.exec(
      "SELECT input_accepted_max FROM routes WHERE route_id=?", pinned
    )][0].input_accepted_max;
  };
  assert.equal(await complete("j-acc-1", 3000), 3000);
  assert.equal(await complete("j-acc-2", 1000), 3000, "a smaller success does not lower it");
  assert.equal(await complete("j-acc-3", 5000), 5000, "a larger one raises it");
});

test("a genuine 400 still fails the job terminally and leaves the route selectable", async () => {
  // The negative case that keeps the pairing narrow. A real request defect reaches the DO as
  // `terminal_error`, and must not block a healthy route just because it shares a status code.
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-bad-400")]);

  const first = await coordinator.claimDispatchWindow(Date.now(), 25);
  const claimed = first.jobs[0];
  const routeId = claimed.route_id;

  const t = Date.now();
  await coordinator.completeBatch(first.bundle_id, first.execution_token, [
    {
      job_id: claimed.id,
      lease_token: claimed.lease_token,
      attempt_id: "attempt-bad-400",
      planned_at: claimed.not_before_at,
      actual_start_at: t,
      actual_end_at: t + 500,
      observed_input_tokens: 400,
      observed_output_tokens: 0,
      outcome: "terminal_error",
      provider_status_code: 400,
    },
  ]);

  const row = [...sql.exec("SELECT blocked_until FROM routes WHERE route_id=?", routeId)][0];
  assert.ok(!row?.blocked_until, "a malformed request says nothing about the route's health");

  const second = await coordinator.claimDispatchWindow(Date.now() + 120_000, 25);
  assert.notEqual(second.jobs[0].route_id, routeId, "the defective route's turn is used up");
});

test("stats distinguishes an empty queue from a stranded one", async () => {
  // The whole reason the endpoint exists. On 2026-08-29 v2 idled through 705 of 721 cron ticks
  // and there was no way to tell from outside whether the queue was empty, every route was
  // blocked, or jobs were queued but missing their job_models index rows -- three causes that
  // look identical and have nothing in common.
  const { coordinator, sql } = makeCoordinator();

  const empty = await coordinator.detailedStats(Date.now());
  assert.equal(empty.jobs.by_state.queued ?? 0, 0);
  assert.equal(empty.jobs.queued_without_model_index, 0);
  assert.equal(empty.jobs.oldest_queued_age_ms, null);
  assert.deepEqual(empty.queued_by_model, []);

  await coordinator.enqueueBatch([makeJob("j-a"), makeJob("j-b")]);
  const queued = await coordinator.detailedStats(Date.now());
  assert.equal(queued.jobs.by_state.queued, 2);
  assert.equal(queued.jobs.queued_without_model_index, 0, "healthy jobs are indexed");
  assert.ok(queued.queued_by_model.length > 0, "queued work is visible per model");
  assert.equal(
    queued.queued_by_model.reduce((n, r) => Math.max(n, r.queued), 0),
    2
  );

  // Now reproduce the stranding shape: rows present, index gone. by_state still says "queued".
  sql.exec("DELETE FROM job_models");
  const stranded = await coordinator.detailedStats(Date.now());
  assert.equal(stranded.jobs.by_state.queued, 2, "still queued as far as the jobs table knows");
  assert.deepEqual(stranded.queued_by_model, [], "but invisible to the scheduler");
  assert.equal(stranded.jobs.queued_without_model_index, 2, "which is exactly what this reports");
});

test("stats reports a standing-down route and its reason", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-blocked")]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const job = plan.jobs[0];
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: job.id,
      lease_token: job.lease_token,
      attempt_id: "a-402",
      planned_at: job.not_before_at,
      outcome: "terminal_error",
      provider_status_code: 402,
    },
  ]);

  const now = Date.now();
  const s = await coordinator.detailedStats(now);
  const blocked = s.routes.blocked.find((r) => r.route_id === job.route_id);
  assert.ok(blocked, "a 402-blocked route must be listed");
  assert.ok(blocked.blocked_until > now);
  assert.equal(blocked.payment_required_streak, 1);
  assert.equal(blocked.last_provider_status, 402);

  // A route whose block has lapsed is healthy again and must drop off the list, or every route
  // ever throttled would accumulate here and bury the ones actually standing down.
  sql.exec("UPDATE routes SET blocked_until = ? WHERE route_id = ?", now - 1000, job.route_id);
  const after = await coordinator.detailedStats(now);
  assert.equal(after.routes.blocked.find((r) => r.route_id === job.route_id), undefined);
});

test("a route that took a 429 becomes claimable again once its buffer decays", async () => {
  // THE 2026-08-30 production stall. One 429 added 60s of buffer; _capacityFraction scores a
  // route 0 as soon as its buffer covers the 25s dispatch window; and the only code that cleared
  // the buffer ran on a *successful* completeBatch for that route -- which scoring 0 makes
  // unreachable. A single 429 therefore removed a route from the ranking permanently, with no
  // blocked_until and no error: 15,833 jobs queued, every route silently at zero, nothing
  // dispatched for days. The final claim below is the whole assertion.
  const { coordinator, sql } = makeCoordinator();
  // Single-route model, or a sibling route absorbs the claim and the buffer is never exercised.
  const soloPolicy = JSON.stringify({
    allowed_models: ["mistral/mistral-small"],
    allow_paid: false,
  });
  await coordinator.enqueueBatch([makeJob("j-buffered-1", { policy_json: soloPolicy })]);

  const first = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(first.jobs.length, 1);
  const routeId = first.jobs[0].route_id;
  const t = Date.now();

  // Settle the first bundle so it is not itself holding a slot, and settle it with a plain
  // terminal 400 -- a success would clear buffer_seconds and a 5xx would set blocked_until,
  // and either would mask the thing under test.
  await coordinator.completeBatch(first.bundle_id, first.execution_token, [
    {
      job_id: first.jobs[0].id,
      lease_token: first.jobs[0].lease_token,
      attempt_id: "a-settle",
      planned_at: first.jobs[0].not_before_at,
      outcome: "terminal_error",
      provider_status_code: 400,
    },
  ]);

  // Fresh queued work for the two claims below.
  await coordinator.enqueueBatch([makeJob("j-buffered-2", { policy_json: soloPolicy })]);

  // Put the route in exactly the state one 429 leaves behind.
  sql.exec(
    "UPDATE routes SET buffer_seconds = 60, buffer_updated_at = ?, throttle_streak = 1 WHERE route_id = ?",
    t,
    routeId
  );

  // While the buffer is still owed the route is correctly stood down...
  const during = await coordinator.claimDispatchWindow(t + 1000, 25);
  assert.equal(during.jobs.length, 0, "the buffer should gate the route while it is still owed");

  // ...and once it has run down the route must come back on its own, with no success required.
  const after = await coordinator.claimDispatchWindow(t + 120_000, 25);
  assert.equal(after.jobs.length, 1, "a 429 must not remove a route from the ranking forever");
  assert.equal(after.jobs[0].route_id, routeId);
});

test("an expired bundle gives its token reservation back to the route", async () => {
  // provisional_reservation is added at claim and subtracted only in completeBatch, which by
  // definition never runs for a bundle that died mid-tick. Without an explicit release here the
  // expire-sweep requeued the job but kept its reservation charged against the route forever --
  // a silent, cumulative drain that lowers the route's capacity score on every crash until it
  // stops being ranked at all.
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-leak")]);

  const before = [...sql.exec("SELECT route_id, provisional_reservation FROM routes")];
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(plan.jobs.length, 1);
  const routeId = plan.jobs[0].route_id;

  const held = [...sql.exec(
    "SELECT provisional_reservation FROM routes WHERE route_id = ?", routeId
  )][0].provisional_reservation;
  assert.ok(held > 0, "claiming must actually reserve something for this test to mean anything");

  // Let the lease expire without any completeBatch, then run the sweep via the next claim.
  // LEASE_DURATION_SECONDS is 840 in this env, so step comfortably past it.
  const later = Date.now() + 20 * 60 * 1000;
  await coordinator.claimDispatchWindow(later, 25);

  // Assert the accounting identity, not one route's balance. That same claim tick also REQUEUES
  // the expired job and immediately re-leases it, so `routeId` legitimately ends up holding a
  // reservation again whenever the re-claim happens to rank the same route first. Which route
  // wins depends on live daily-quota state, which keys on the provider's calendar day -- so the
  // old per-route assertion passed only when the re-claim landed elsewhere, and failed for real
  // on any run whose +20min step crossed UTC midnight (observed in CI at 23:50 UTC, and
  // reproducible at will by pinning the clock). The release itself was never broken.
  //
  // What "not leaked" actually means: every token still reserved on a route must belong to a
  // lease that is still alive. A leaked dead lease shows up as exactly one job's reservation
  // counted twice.
  const reservedOnRoutes = [...sql.exec(
    "SELECT COALESCE(SUM(provisional_reservation), 0) AS n FROM routes"
  )][0].n;
  const heldByLiveLeases = [...sql.exec(
    "SELECT COALESCE(SUM(token_reservation), 0) AS n FROM jobs WHERE state = 'leased'"
  )][0].n;
  assert.equal(
    reservedOnRoutes,
    heldByLiveLeases,
    "the dead lease's reservation must be released, not leaked: routes hold " +
      `${reservedOnRoutes} tokens but only ${heldByLiveLeases} belong to a live lease`
  );
  assert.ok(before.every((r) => r.provisional_reservation === 0), "baseline sanity");
});

test("stats surfaces a route zeroed by its 429 buffer, not just by blocked_until", async () => {
  // The observability half of the same bug: the first version of this endpoint reported only
  // blocked_until, so during the stall it showed an empty `blocked` list while every route was
  // scoring 0. Capacity is the number the scheduler ranks on, so report that.
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-stats-buffer")]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  const routeId = plan.jobs[0].route_id;

  const t = Date.now();
  sql.exec(
    "UPDATE routes SET buffer_seconds = 60, buffer_updated_at = ? WHERE route_id = ?",
    t,
    routeId
  );

  const s = await coordinator.detailedStats(t + 1000);
  const row = s.routes.all.find((r) => r.route_id === routeId);
  assert.ok(row, "the route must appear even though nothing blocked it");
  assert.equal(row.blocked_until, null, "no block is set on this path -- that was the trap");
  assert.ok(row.buffer_remaining_seconds > 25, "the buffer still covers the dispatch window");
  assert.equal(row.capacity, 0, "so it contributes no capacity");
  assert.ok(
    s.routes.zero_capacity.some((r) => r.route_id === routeId),
    "and it must be listed as zero-capacity"
  );
  assert.ok(s.routes.zero_capacity_count >= 1);
});

test("a superseded job is claimable and completes, closing the 2026-08-25 enqueue stall", async () => {
  // End-to-end version of the coordinator-level supersede tests: not just that enqueueBatch
  // accepts the corrected resubmission, but that the resulting row is actually reachable by
  // claimDispatchWindow and can run to completion under its new payload.
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j-stale", { request_digest: "digest-v1-leaked-fields" })]);
  sql.exec("UPDATE jobs SET state = 'failed', updated_at = ? WHERE id = 'j-stale'", Date.now());

  const enqueueResult = await coordinator.enqueueBatch([
    makeJob("resubmit", {
      idempotency_key: "key-j-stale",
      request_digest: "digest-v2-corrected",
      payload_key: "payloads/j-stale/v2.json",
    }),
  ]);
  assert.deepEqual(enqueueResult.accepted, [
    { id: "j-stale", submitted_id: "resubmit", superseded: true },
  ]);

  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(plan.jobs.length, 1, "the superseded row must be reachable by the scheduler");
  assert.equal(plan.jobs[0].id, "j-stale");
  assert.equal(plan.jobs[0].payload_key, "payloads/j-stale/v2.json");

  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: plan.jobs[0].id,
      lease_token: plan.jobs[0].lease_token,
      attempt_id: "a-resubmit",
      planned_at: plan.jobs[0].not_before_at,
      actual_start_at: Date.now(),
      actual_end_at: Date.now() + 500,
      observed_input_tokens: 100,
      observed_output_tokens: 50,
      outcome: "success",
      provider_status_code: 200,
      result_key: "results/j-stale/v2.json",
    },
  ]);
  const row = [...sql.exec("SELECT state, result_key FROM jobs WHERE id = 'j-stale'")][0];
  assert.equal(row.state, "completed");
  assert.equal(row.result_key, "results/j-stale/v2.json");
});

test("authorizeRetry honors an explicit Retry-After floor and blocks the route", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_429_RETRIES: "3" });
  await coordinator.enqueueBatch([makeJob("j1")]);
  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 25);
  const job = plan.jobs[0];

  // Upstream returns 429 with Retry-After: 5
  const auth = await coordinator.authorizeRetry(job.id, job.lease_token, "attempt-1", now, 5);
  assert.equal(auth.authorized, true);
  // Positive jitter may follow an upstream delay, but can never move the retry before it.
  assert.ok(auth.retry_not_before >= now + 5000);
  assert.ok(auth.retry_not_before <= now + 6000);

  const routeRow = [
    ...sql.exec(
      "SELECT buffer_seconds, blocked_until, throttle_streak FROM routes WHERE route_id=?",
      job.route_id
    ),
  ][0];
  assert.ok(routeRow.buffer_seconds >= 5);
  assert.ok(routeRow.blocked_until >= now + 5000);
  assert.equal(routeRow.throttle_streak, 1);
});

test("authorizeRetry preserves an Airforce guarantee beyond the local buffer cap", async () => {
  const { coordinator, sql } = makeCoordinator({
    MAX_429_RETRIES: "3",
    MAX_ROUTE_BUFFER_SECONDS: "60",
  });
  await coordinator.enqueueBatch([makeJob("j-airforce")]);
  const now = Date.now();
  const plan = await coordinator.claimDispatchWindow(now, 25);
  const job = plan.jobs[0];

  // Production Airforce response: the next answer was guaranteed only after 111 seconds.
  const auth = await coordinator.authorizeRetry(job.id, job.lease_token, "attempt-1", now, 111);
  assert.equal(
    auth.authorized,
    false,
    "the retry must not squeeze into a 25-second bundle window"
  );

  const routeRow = [
    ...sql.exec(
      "SELECT buffer_seconds, blocked_until FROM routes WHERE route_id=?",
      job.route_id
    ),
  ][0];
  assert.equal(routeRow.buffer_seconds, 60, "the adaptive buffer remains separately bounded");
  assert.ok(
    routeRow.blocked_until >= now + 111_000,
    "a later cron must not bypass Airforce's guaranteed-response deadline"
  );
  }
);

test("claimDispatchWindow enforces route-level and provider-level concurrency", async () => {
  const limits = {
    providers: {
      strict_prov: {
        api_base: "https://example.com",
        accounts: [{ id: "acc1" }],
        concurrency: 1,
      },
    },
    routes_by_id: {
      r1: {
        route_id: "r1",
        model: "m1",
        provider: "strict_prov",
        account_id: "acc1",
        input_context_limit: 100000,
        output_context_limit: 10000,
        rpm: 30,
        rpd: 1000,
        free: true,
        concurrency: 1,
      },
      r2: {
        route_id: "r2",
        model: "m2",
        provider: "strict_prov",
        account_id: "acc1",
        input_context_limit: 100000,
        output_context_limit: 10000,
        rpm: 30,
        rpd: 1000,
        free: true,
        concurrency: 1,
      },
    },
    model_routes_map: {
      m1: ["r1"],
      m2: ["r2"],
    },
  };

  const { coordinator } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: limits });
  await coordinator.enqueueBatch([
    makeJob("j1", { policy_json: JSON.stringify({ allowed_models: ["m1"] }) }),
    makeJob("j2", { policy_json: JSON.stringify({ allowed_models: ["m2"] }) }),
  ]);

  const now = Date.now();
  // Provider concurrency is 1, so only 1 job should be admitted across the whole provider
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(plan.jobs.length, 1);

  // A second claim while j1 is still leased admits 0 jobs
  const secondPlan = await coordinator.claimDispatchWindow(now + 100, 25);
  assert.equal(secondPlan.jobs.length, 0);
  assert.equal(secondPlan.claim_result, "empty");
  assert.equal(secondPlan.claim_reason, "concurrency_limit");
  assert.equal(secondPlan.claim_diagnostics.rejections.provider_concurrency, 1);
  assert.deepEqual(secondPlan.claim_diagnostics.routes.provider_concurrency, { strict_prov: 1 });

  const stats = await coordinator.detailedStats(now + 100);
  assert.equal(stats.claim.last_result, "empty");
  assert.equal(stats.claim.last_reason, "concurrency_limit");
  assert.equal(stats.claim.empty_count_today, 1);
  assert.equal(stats.claim.reason_counts_today.concurrency_limit, 1);
  assert.equal(stats.in_flight.by_provider.strict_prov, 1);
});

test("claimDispatchWindow identifies a route concurrency ceiling", async () => {
  const limits = {
    providers: {
      route_only_prov: {
        api_base: "https://example.com",
        accounts: [{ id: "acc1" }],
      },
    },
    routes_by_id: {
      route_only: {
        route_id: "route_only",
        model: "route-model",
        provider: "route_only_prov",
        account_id: "acc1",
        input_context_limit: 100000,
        output_context_limit: 10000,
        rpm: 30,
        rpd: 1000,
        free: true,
        concurrency: 1,
      },
    },
    model_routes_map: { "route-model": ["route_only"] },
  };

  const { coordinator } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: limits });
  await coordinator.enqueueBatch([
    makeJob("route-j1", { policy_json: JSON.stringify({ allowed_models: ["route-model"] }) }),
    makeJob("route-j2", { policy_json: JSON.stringify({ allowed_models: ["route-model"] }) }),
  ]);

  const now = Date.now();
  const first = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(first.jobs.length, 1);
  const second = await coordinator.claimDispatchWindow(now + 100, 25);
  assert.equal(second.claim_reason, "concurrency_limit");
  assert.equal(second.claim_diagnostics.rejections.route_concurrency, 1);
  assert.deepEqual(second.claim_diagnostics.routes.route_concurrency, { route_only: 1 });
});

test("claimDispatchWindow enforces provider-level TPM across routes sharing a provider", async () => {
  const limits = {
    providers: {
      shared_tpm_prov: {
        api_base: "https://example.com",
        accounts: [{ id: "acc1" }],
        tpm: 60000,
      },
    },
    routes_by_id: {
      tpm_r1: {
        route_id: "tpm_r1",
        model: "tm1",
        provider: "shared_tpm_prov",
        account_id: "acc1",
        input_context_limit: 100000,
        output_context_limit: 50000,
        rpm: 30,
        rpd: 1000,
        tpm: 100000,
        free: true,
      },
      tpm_r2: {
        route_id: "tpm_r2",
        model: "tm2",
        provider: "shared_tpm_prov",
        account_id: "acc1",
        input_context_limit: 100000,
        output_context_limit: 50000,
        rpm: 30,
        rpd: 1000,
        tpm: 100000,
        free: true,
      },
    },
    model_routes_map: {
      tm1: ["tpm_r1"],
      tm2: ["tpm_r2"],
    },
  };

  const { coordinator } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: limits });
  // Each job requests 60,000 tokens (exhausts the 1-minute provider TPM window of 60k)
  await coordinator.enqueueBatch([
    makeJob("j1", {
      input_token_estimate: 30000,
      max_output_token_estimate: 30000,
      policy_json: JSON.stringify({ allowed_models: ["tm1"] }),
    }),
    makeJob("j2", {
      input_token_estimate: 30000,
      max_output_token_estimate: 30000,
      policy_json: JSON.stringify({ allowed_models: ["tm2"] }),
    }),
  ]);

  const now = Date.now();
  // Within a 25-second dispatch window, only 1 job fits into the 60k TPM allowance
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(plan.jobs.length, 1);
});

test("calibration persists every completion until its window is full, then a 1-in-4 sample", () => {
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: CEILING_CATALOG });
  const key = "pool:google/gemma-4-31b-it:tags";
  const summary = () => {
    const row = [...sql.exec("SELECT recent_observed_summary FROM estimates WHERE key = ?", key)][0];
    return row ? JSON.parse(row.recent_observed_summary) : { r: [], o: [] };
  };
  const writes = [];
  const record = (i) => {
    const before = JSON.stringify(summary());
    coordinator._calibrateEstimate("gemma-ai-studio", "tags", 1300, Date.now(), {
      jobId: `job-${i}`,
      inputEstimate: 1000,
      observedInput: 1100,
      observedOutput: 200 + i,
    });
    writes.push(JSON.stringify(summary()) !== before);
  };
  for (let i = 0; i < 128; i += 1) record(i);
  assert.ok(writes.every(Boolean), "every completion is recorded while the window fills");
  writes.length = 0;
  for (let i = 128; i < 728; i += 1) record(i);
  const rate = writes.filter(Boolean).length / writes.length;
  assert.ok(rate > 0.15 && rate < 0.35, `sampled write rate ${rate}`);
});

test("routes serving the same model pool their observations under one key", () => {
  const catalog = {
    ...CEILING_CATALOG,
    model_routes_map: { "google/gemma-4-31b-it": ["gemma-ai-studio", "gemma-b"] },
    routes_by_id: {
      ...CEILING_CATALOG.routes_by_id,
      "gemma-b": { ...CEILING_CATALOG.routes_by_id["gemma-ai-studio"], upstream_model: "gemma-4-31b-it" },
    },
  };
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  const sample = (route, i) =>
    coordinator._calibrateEstimate(route, "tags", 1300, Date.now(), {
      jobId: `job-${route}-${i}`,
      inputEstimate: 1000,
      observedInput: 1100,
      observedOutput: 200,
    });
  for (let i = 0; i < 5; i += 1) {
    sample("gemma-ai-studio", i);
    sample("gemma-b", i);
  }
  const rows = [...sql.exec("SELECT key, recent_observed_summary FROM estimates")];
  assert.deepEqual(rows.map((r) => r.key), ["pool:google/gemma-4-31b-it:tags"]);
  assert.equal(JSON.parse(rows[0].recent_observed_summary).r.length, 10);
});

test("a sparse pooled ring falls back to the route's older per-route ring when that has more", () => {
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: CEILING_CATALOG });
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 0, 64, ?, 0)`,
    "gemma-ai-studio:google/gemma-4-31b-it:tags",
    JSON.stringify({ r: Array(64).fill(1.5), o: Array(64).fill(200) })
  );
  const route = {
    ...CEILING_CATALOG.routes_by_id["gemma-ai-studio"],
    route_id: "gemma-ai-studio",
    model: "google/gemma-4-31b-it",
  };
  // Only the legacy ring exists: it carries the learned ratio (1.5 x 1.2 gemma headroom).
  assert.ok(Math.abs(coordinator._calibration(route, "tags").inputRatio - 1.8) < 1e-9);
  // A pooled ring with a few samples does not shadow the fuller legacy one.
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 0, 3, ?, 0)`,
    "pool:google/gemma-4-31b-it:tags",
    JSON.stringify({ r: [1.0, 1.0, 1.0], o: [100, 100, 100] })
  );
  assert.ok(Math.abs(coordinator._calibration(route, "tags", new Map()).inputRatio - 1.8) < 1e-9);
});

test("retireConsumed deletes only completed jobs whose consumed result_key still matches", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch(["done", "stale", "queued", "failed"].map((id) => makeJob(id)));
  sql.exec("UPDATE jobs SET state = 'completed', result_key = 'results/' || id || '/r1.json' WHERE id IN ('done', 'stale')");
  sql.exec("UPDATE jobs SET state = 'failed' WHERE id = 'failed'");
  sql.exec("DELETE FROM job_models WHERE job_id IN ('done', 'stale', 'failed')");
  // 'stale' was superseded and re-completed after the consumer polled it: new result_key.
  sql.exec("UPDATE jobs SET result_key = 'results/stale/r2.json' WHERE id = 'stale'");
  const result = await coordinator.retireConsumed([
    { id: "done", result_key: "results/done/r1.json" },
    { id: "stale", result_key: "results/stale/r1.json" },
    { id: "queued", result_key: "results/queued/x.json" },
    { id: "failed", result_key: "results/failed/x.json" },
    { id: "unknown", result_key: "results/unknown/x.json" },
  ]);
  assert.deepEqual(result.retired, ["done"]);
  assert.deepEqual(result.ignored.sort(), ["failed", "queued", "stale", "unknown"]);
  const remaining = sql.exec("SELECT id, state FROM jobs ORDER BY id").map((row) => `${row.id}:${row.state}`);
  assert.deepEqual(remaining, ["failed:failed", "queued:queued", "stale:completed"]);
});

test("retireConsumed retires failed jobs only while failed with the consumed payload_key (P6)", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch(["f1", "f2", "f3", "c1"].map((id) => makeJob(id)));
  sql.exec("UPDATE jobs SET state = 'failed' WHERE id IN ('f1', 'f2')");
  sql.exec("UPDATE jobs SET state = 'completed', result_key = 'results/c1/r.json' WHERE id = 'c1'");
  sql.exec("DELETE FROM job_models WHERE job_id IN ('f1', 'f2', 'c1')");
  const result = await coordinator.retireConsumed([
    { id: "f1", state: "failed", payload_key: "payloads/f1/request.json" },
    { id: "f2", state: "failed", payload_key: "payloads/other/request.json" }, // superseded payload
    { id: "f3", state: "failed", payload_key: "payloads/f3/request.json" }, // still queued
    // A completed row is never retired through the failed shape: schema correction reads it.
    { id: "c1", state: "failed", payload_key: "payloads/c1/request.json" },
  ]);
  assert.deepEqual(result.retired, ["f1"]);
  assert.deepEqual(result.ignored.sort(), ["c1", "f2", "f3"]);
  const { statuses } = await coordinator.pollBatch(["f2"]);
  assert.equal(statuses[0].payload_key, "payloads/f2/request.json", "failed jobs expose payload_key");
});

test("pollBatch reports the payload_key of a completed job for consumption-based retirement", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("p1"), makeJob("p2")]);
  sql.exec("UPDATE jobs SET state = 'completed', result_key = 'results/p1/r.json' WHERE id = 'p1'");
  const { statuses } = await coordinator.pollBatch(["p1", "p2"]);
  const byId = Object.fromEntries(statuses.map((s) => [s.id, s]));
  assert.equal(byId.p1.payload_key, "payloads/p1/request.json");
  assert.equal(byId.p2.payload_key, null, "queued jobs do not expose their payload_key");
});

test("an empty claim counts jobs its own lease sweep just requeued", async () => {
  const { coordinator, sql } = makeCoordinator({
    MAX_ACTIVE_BUNDLES: "1",
    MAX_BUNDLE_JOBS: "1",
    LEASE_DURATION_SECONDS: "1",
  });
  // A single-route model, so blocking that route leaves the reaped job nowhere to go.
  await coordinator.enqueueBatch([
    makeJob("j1", {
      policy_json: JSON.stringify({ allowed_models: ["mistral/mistral-small"], allow_paid: false }),
    }),
  ]);
  const start = Date.now();
  const stuck = await coordinator.claimDispatchWindow(start, 25);
  assert.equal(stuck.jobs.length, 1);
  // Nothing can take the job once it is reaped, so the reaping tick itself comes back empty.
  sql.exec("UPDATE routes SET blocked_until = ?", start + 3_600_000);
  const after = await coordinator.claimDispatchWindow(start + 2000, 25);
  assert.equal(after.bundle_id, null);
  assert.notEqual(after.claim_reason, "no_queued_work");
  assert.equal(after.claim_diagnostics.queued_jobs, 1);
});

test("a claim writes each route's ledger once however many jobs it admits there", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1"), makeJob("j2"), makeJob("j3")]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.jobs.length, 3);
  const byRoute = new Map();
  for (const job of plan.jobs) byRoute.set(job.route_id, (byRoute.get(job.route_id) || 0) + 1);
  for (const [routeId, count] of byRoute) {
    const [route] = [...sql.exec(
      "SELECT rpm_count, provisional_reservation FROM routes WHERE route_id = ?",
      routeId
    )];
    const reserved = plan.jobs
      .filter((job) => job.route_id === routeId)
      .reduce((sum, job) => sum + job.token_reservation, 0);
    // The single flushed write carries every admitted job's reservation.
    assert.equal(route.rpm_count, count);
    assert.equal(route.provisional_reservation, reserved);
  }
});

test("completeBatch folds same-route successes into one settlement", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_CONCURRENT_ROUTE_LANES: "1" });
  await coordinator.enqueueBatch([makeJob("j1"), makeJob("j2")]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.jobs.length, 2);
  const routeId = plan.jobs[0].route_id;
  assert.equal(plan.jobs[1].route_id, routeId);
  sql.exec("UPDATE routes SET throttle_streak = 3 WHERE route_id = ?", routeId);
  await coordinator.completeBatch(
    plan.bundle_id,
    plan.execution_token,
    plan.jobs.map((job, i) => ({
      job_id: job.id,
      lease_token: job.lease_token,
      attempt_id: `a${i}`,
      planned_at: Date.now(),
      outcome: "success",
      provider_status_code: 200,
      observed_input_tokens: 400,
      observed_output_tokens: 100,
      result_key: `results/${job.id}.json`,
    }))
  );
  const [route] = [...sql.exec(
    "SELECT provisional_reservation, settled_usage, throttle_streak FROM routes WHERE route_id = ?",
    routeId
  )];
  assert.equal(route.provisional_reservation, 0);
  assert.equal(route.settled_usage, 1000);
  assert.equal(route.throttle_streak, 0);
});

test("a failure after a same-route success in one batch keeps its block", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_CONCURRENT_ROUTE_LANES: "1" });
  await coordinator.enqueueBatch([makeJob("j1"), makeJob("j2")]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  const [first, second] = plan.jobs;
  assert.equal(first.route_id, second.route_id);
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    {
      job_id: first.id,
      lease_token: first.lease_token,
      attempt_id: "a1",
      planned_at: Date.now(),
      outcome: "success",
      provider_status_code: 200,
      observed_input_tokens: 400,
      observed_output_tokens: 100,
      result_key: "results/j1.json",
    },
    {
      job_id: second.id,
      lease_token: second.lease_token,
      attempt_id: "a2",
      planned_at: Date.now(),
      outcome: "retryable_error",
      provider_status_code: 503,
    },
  ]);
  const [route] = [...sql.exec(
    "SELECT blocked_until, last_provider_status FROM routes WHERE route_id = ?",
    first.route_id
  )];
  // Per-job statement order: the success's backoff reset must not land after the 503's block.
  assert.ok(route.blocked_until > Date.now());
  assert.equal(route.last_provider_status, 503);
});

test("a bundles table moves into the scheduler row, keeping only active bundles", () => {
  const { sql, storage } = createMockSqlStorage();
  // A coordinator from before 2026-10-07 (any bundles shape), with one open bundle.
  new LLMSchedulerDO({ storage }, withTestReservations({ DISPATCH_LIMITS_OVERRIDE: TEST_CATALOG }));
  sql.exec(`
    CREATE TABLE bundles (
      bundle_id TEXT PRIMARY KEY, execution_token TEXT NOT NULL,
      state TEXT NOT NULL CHECK (state IN ('active','completed','expired')),
      lease_expires_at INTEGER NOT NULL, active_call_count INTEGER NOT NULL DEFAULT 0,
      dispatch_window_end INTEGER NOT NULL, created_at INTEGER NOT NULL
    );
    CREATE INDEX idx_bundles_state_created ON bundles (state, created_at);
    INSERT INTO bundles VALUES ('b-active','t','active',9,1,8,1);
    INSERT INTO bundles VALUES ('b-expired','t','expired',9,0,9,2);
    INSERT INTO bundles VALUES ('b-done','t','completed',9,0,9,3);
  `);
  const coordinator = new LLMSchedulerDO(
    { storage },
    withTestReservations({ DISPATCH_LIMITS_OVERRIDE: TEST_CATALOG })
  );
  assert.equal(coordinator._inspectCurrentSchema().current, true);
  assert.deepEqual(activeBundles(sql), {
    "b-active": {
      execution_token: "t", lease_expires_at: 9, active_call_count: 1, dispatch_window_end: 8,
      created_at: 1,
    },
  });
  assert.equal(
    sql.exec("SELECT COUNT(*) AS n FROM sqlite_master WHERE name LIKE '%bundles%'")[0].n,
    0
  );
});

// ---- Daily DO row thresholds -------------------------------------------------------------

function setRowsWrittenToday(sql, rows) {
  sql.exec("UPDATE scheduler SET rows_written_today = ? WHERE id = 1", rows);
}

test("the coordinator persists every writing transaction before the next claim", async (t) => {
  pinNoon(t);
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1"), makeJob("j2")]);
  const afterEnqueue = [...sql.exec("SELECT rows_written_today FROM scheduler WHERE id = 1")][0];
  await coordinator.claimDispatchWindow(Date.now(), 30);
  await coordinator.claimDispatchWindow(Date.now() + 61_000, 30);
  const afterClaims = [...sql.exec("SELECT rows_written_today FROM scheduler WHERE id = 1")][0];
  assert.ok(afterClaims.rows_written_today > afterEnqueue.rows_written_today);
  const stats = await coordinator.stats(Date.now());
  assert.ok(stats.row_budget.rows_written_today >= afterClaims.rows_written_today);
  assert.equal(stats.row_budget.enqueue_open, true);
});

test("at the account safe stop, replays remain write-free and new work is deferred", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1")]);
  setRowsWrittenToday(sql, 90_000);
  const result = await coordinator.enqueueBatch([makeJob("j1"), makeJob("j2")]);
  assert.deepEqual(result.accepted.map((row) => row.id), ["j1"]);
  assert.deepEqual(result.rejected, [{ id: "j2", reason: "daily_row_budget" }]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.bundle_id, null);
  assert.equal(plan.claim_reason, "daily_row_budget");
  // Scheduled cleanup waits for tomorrow.
  assert.deepEqual(await coordinator.purgePendingBatch(15), { jobs: [] });
});

test("the pending cap refuses new jobs once MAX_QUEUED_JOBS are waiting", async () => {
  const { coordinator } = makeCoordinator({ MAX_QUEUED_JOBS: "2" });
  const result = await coordinator.enqueueBatch([makeJob("j1"), makeJob("j2"), makeJob("j3")]);
  assert.deepEqual(result.accepted.map((row) => row.id), ["j1", "j2"]);
  assert.deepEqual(result.rejected, [{ id: "j3", reason: "queue_full" }]);
});

test("past the claim threshold no lease is claimed and pending rows still get persisted", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1")]);
  setRowsWrittenToday(sql, 97_000);
  const read = () => [...sql.exec("SELECT last_claim_reason, rows_written_today FROM scheduler")][0];
  const before = read();
  // Rows written since the last flush (in production: completions, acks, retires).
  coordinator._rowsUnflushed = 40;
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.bundle_id, null);
  assert.equal(plan.claim_reason, "daily_row_budget");
  const after = read();
  assert.equal(after.last_claim_reason, before.last_claim_reason);
  assert.ok(after.rows_written_today >= before.rows_written_today + 40);
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id = 'j1'")][0].state, "queued");
  // An idle braked tick (nothing pending but its own reads) writes nothing more.
  coordinator._rowsUnflushed = 0;
  const settled = read().rows_written_today;
  await coordinator.claimDispatchWindow(Date.now() + 61_000, 30);
  assert.ok(read().rows_written_today - settled <= 1);
});

test("past the optional threshold acks and retires are refused but completions still land", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1"), makeJob("j2")]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  setRowsWrittenToday(sql, 99_000);
  await coordinator.completeBatch(
    plan.bundle_id,
    plan.execution_token,
    plan.jobs.map((job, i) => ({
      job_id: job.id,
      lease_token: job.lease_token,
      attempt_id: `a${i}`,
      planned_at: Date.now(),
      outcome: "success",
      provider_status_code: 200,
      result_key: `results/${job.id}.json`,
    }))
  );
  const states = [...sql.exec("SELECT state FROM jobs ORDER BY id")].map((row) => row.state);
  assert.deepEqual(states, ["completed", "completed"]);
  assert.deepEqual(await coordinator.ackResults(["j1"]), { acked: [], ignored: ["j1"] });
  assert.deepEqual(
    await coordinator.retireConsumed([{ id: "j2", result_key: "results/j2.json" }]),
    { retired: [], ignored: ["j2"] }
  );
  assert.equal([...sql.exec("SELECT COUNT(*) AS n FROM jobs")][0].n, 2);
});

test("yesterday's row count does not close today", async () => {
  const { coordinator, sql } = makeCoordinator();
  sql.exec("UPDATE scheduler SET utc_day = '2000-01-01', rows_written_today = 99999 WHERE id = 1");
  const status = await coordinator.ingressStatus("unspecified");
  assert.equal(status.open, true);
  const result = await coordinator.enqueueBatch([makeJob("j1")]);
  assert.equal(result.accepted.length, 1);
  const row = [...sql.exec("SELECT utc_day, rows_written_today FROM scheduler")][0];
  assert.notEqual(row.utc_day, "2000-01-01");
  assert.ok(row.rows_written_today < 1000);
});

test("ingressStatus reports why ingress is closed without writing anything", async () => {
  const { coordinator, sql } = makeCoordinator({ MAX_QUEUED_JOBS: "1" });
  const open = await coordinator.ingressStatus("unspecified");
  assert.equal(open.open, true);
  assert.deepEqual(open.reasons, []);
  assert.equal(open.purpose, "unspecified");

  await coordinator.enqueueBatch([makeJob("j1")]);
  setRowsWrittenToday(sql, 95_000);
  const snapshot = () => [...sql.exec("SELECT * FROM scheduler")][0];
  const before = snapshot();
  const closed = await coordinator.ingressStatus("unspecified");
  assert.equal(closed.open, false);
  assert.deepEqual(closed.reasons, ["daily_row_budget", "queue_full"]);
  assert.equal(closed.row_budget.enqueue_open, false);
  assert.equal(closed.row_budget.claims_open, false);
  assert.deepEqual(snapshot(), before);

  const unknown = await coordinator.ingressStatus("not-a-lane");
  assert.ok(unknown.reasons.includes("purpose_not_registered"));
});

test("ingressStatus closes a lane whose daily write units are spent", async () => {
  const { coordinator } = makeCoordinator({
    INGRESS_PURPOSE_RESERVATIONS: JSON.stringify({
      unspecified: { reserved_write_units: 0, daily_write_units: 4, write_units_per_job: 4 },
    }),
  });
  assert.equal((await coordinator.ingressStatus("unspecified")).open, true);
  await coordinator.enqueueBatch([makeJob("j1")]);
  const status = await coordinator.ingressStatus("unspecified");
  assert.equal(status.open, false);
  assert.deepEqual(status.reasons, ["purpose_write_budget_exceeded"]);
  assert.equal(status.lane.write_units_available, 0);
});

test("max_queued_jobs bounds per-purpose queue depth in preflight, enqueueBatch, and supersede", async () => {
  const { storage, sql } = createMockSqlStorage();
  const coordinator = new LLMSchedulerDO({ storage }, {
    ...withTestReservations({ DISPATCH_LIMITS_OVERRIDE: TEST_CATALOG }),
    INGRESS_PURPOSE_RESERVATIONS: JSON.stringify({
      unspecified: {
        reserved_write_units: 0,
        daily_write_units: 1000,
        max_queued_jobs: 2,
        write_units_per_job: 4,
      },
    }),
  });
  assert.equal((await coordinator.ingressStatus("unspecified")).open, true);

  // A batch that crosses the cap mid-batch accepts up to max_queued_jobs and rejects the rest
  const res1 = await coordinator.enqueueBatch([makeJob("j1"), makeJob("j2"), makeJob("j3")]);
  assert.equal(res1.accepted.length, 2);
  assert.equal(res1.rejected.length, 1);
  assert.equal(res1.rejected[0].id, "j3");
  assert.equal(res1.rejected[0].reason, "purpose_queue_full");

  // Preflight is now closed due to purpose_queue_full
  const status = await coordinator.ingressStatus("unspecified");
  assert.equal(status.open, false);
  assert.deepEqual(status.reasons, ["purpose_queue_full"]);
  assert.equal(status.lane.queued_jobs, 2);
  assert.equal(status.lane.max_queued_jobs, 2);

  // Superseding an already-queued job does not increase queue depth; it succeeds in-place
  const resSupersedeQueued = await coordinator.enqueueBatch([
    makeJob("resubmit-j1", {
      idempotency_key: "key-j1",
      request_digest: "digest-v2",
    }),
  ]);
  assert.equal(resSupersedeQueued.accepted.length, 1);
  assert.equal(resSupersedeQueued.accepted[0].superseded, true);

  // Mark j1 completed, leaving 1 queued job (j2). Then enqueue j4 to fill the lane again (2).
  sql.exec("UPDATE jobs SET state = 'completed' WHERE id = 'j1'");
  coordinator._purposeCountCache.clear(); // a direct row edit moves no generation
  const resFill = await coordinator.enqueueBatch([makeJob("j4")]);
  assert.equal(resFill.accepted.length, 1);

  // Superseding a completed job when the lane is full attempts to re-queue it, and must be rejected
  const resSupersedeCompleted = await coordinator.enqueueBatch([
    makeJob("resubmit-completed-j1", {
      idempotency_key: "key-j1",
      request_digest: "digest-v3",
    }),
  ]);
  assert.equal(resSupersedeCompleted.accepted.length, 0);
  assert.equal(resSupersedeCompleted.rejected.length, 1);
  assert.equal(resSupersedeCompleted.rejected[0].reason, "purpose_queue_full");
});

test("a lane at its queue cap is counted once, not once per refused request", async () => {
  const { storage, sql } = createMockSqlStorage();
  const coordinator = new LLMSchedulerDO({ storage }, {
    ...withTestReservations({ DISPATCH_LIMITS_OVERRIDE: TEST_CATALOG }),
    INGRESS_PURPOSE_RESERVATIONS: JSON.stringify({
      unspecified: {
        reserved_write_units: 0, daily_write_units: 1000, max_queued_jobs: 3, write_units_per_job: 4,
      },
    }),
  });
  await coordinator.enqueueBatch([makeJob("a"), makeJob("b"), makeJob("c")]);
  const counts = [];
  const real = sql.exec.bind(sql);
  sql.exec = (query, ...args) => {
    if (/SELECT COUNT\(\*\) AS count FROM \(SELECT 1 FROM jobs WHERE state = 'queued'/.test(query)) {
      counts.push(query);
    }
    return real(query, ...args);
  };
  for (let i = 0; i < 25; i += 1) {
    const res = await coordinator.enqueueBatch([makeJob(`late-${i}`)]);
    assert.equal(res.rejected[0].reason, "purpose_queue_full");
  }
  assert.equal((await coordinator.ingressStatus("unspecified")).open, false);
  assert.equal(counts.length, 1, "25 refusals and a preflight share one count of the full lane");

  // A job leaving the queue forgets the answer, so the freed slot is usable at once.
  sql.exec = real;
  coordinator._purposeCountCache.clear(); // a direct row edit moves no generation
  sql.exec("UPDATE jobs SET state = 'completed' WHERE id = 'a'");
  const res = await coordinator.enqueueBatch([makeJob("fits")]);
  assert.equal(res.accepted.length, 1);
});

test("a cached full-lane count is dropped exactly when the queue moves, with no timer", async () => {
  const { coordinator } = makeCoordinator({
    INGRESS_PURPOSE_RESERVATIONS: JSON.stringify({
      unspecified: {
        reserved_write_units: 0, daily_write_units: 1000, max_queued_jobs: 2, write_units_per_job: 4,
      },
    }),
  });
  await coordinator.enqueueBatch([makeJob("a"), makeJob("b")]);
  const refused = await coordinator.enqueueBatch([makeJob("c")]);
  assert.equal(refused.rejected[0].reason, "purpose_queue_full");
  assert.equal((await coordinator.ingressStatus("unspecified")).open, false);

  // A lease takes a job off the queue: the very next request sees the room, well inside any TTL.
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.ok(plan.jobs.length > 0, "a job was leased");
  assert.equal((await coordinator.ingressStatus("unspecified")).open, true);
  const accepted = await coordinator.enqueueBatch([makeJob("d")]);
  assert.ok(accepted.accepted.length >= 1);
});

test("a cached lane count misses once the transaction has written, and a rollback forgets it", async () => {
  const { coordinator } = makeCoordinator({
    INGRESS_PURPOSE_RESERVATIONS: JSON.stringify({
      unspecified: { reserved_write_units: 0, daily_write_units: 1000, max_queued_jobs: 5, write_units_per_job: 4 },
      other: { reserved_write_units: 0, daily_write_units: 1000, max_queued_jobs: 1, write_units_per_job: 4 },
    }),
  });
  await coordinator.enqueueBatch([makeJob("a")]);
  assert.equal((await coordinator.ingressStatus("other")).lane.queued_jobs, 0); // zero is cached
  const sql = coordinator._getSql();
  const sched = () => [...sql.exec("SELECT * FROM scheduler")][0];

  // The batch moved job `a` into `other` (a supersede) and has billed a row not yet flushed to the
  // scheduler row: the generation moves with it, so the count is read again, not served as zero.
  sql.exec("UPDATE jobs SET purpose = 'other' WHERE id = 'a'");
  coordinator._rowsUnflushed = (coordinator._rowsUnflushed || 0) + 1;
  assert.equal(coordinator._purposeQueuedCount(sql, "other", 1, sched()), 1);

  // A rolled-back transaction leaves no cached count behind.
  assert.throws(() =>
    coordinator._transactionSync(() => {
      coordinator._purposeCountCache.set("other", { generation: "x", limit: 1, count: 1 });
      throw new Error("rollback");
    })
  );
  assert.equal(coordinator._purposeCountCache.size, 0);
});

test("a mid-day deploy seeds the new row counter from today's recorded work, never from zero", () => {
  const { sql, storage } = createMockSqlStorage();
  const env = withTestReservations({ DISPATCH_LIMITS_OVERRIDE: TEST_CATALOG });
  new LLMSchedulerDO({ storage }, env);
  // An already-deployed coordinator from before the counter existed, mid-way through its day.
  sql.exec("ALTER TABLE scheduler DROP COLUMN rows_written_today");
  sql.exec(
    `UPDATE scheduler SET ingress_write_units_today = 5000, lease_count_today = 1000,
       bundle_count_today = 400 WHERE id = 1`
  );
  const coordinator = new LLMSchedulerDO({ storage }, env);
  const { rows_written_today: seeded } = [...sql.exec("SELECT rows_written_today FROM scheduler")][0];
  // Today's recorded work at the measured worst-case costs, before the cleanup and idle-tick
  // allowance (which scales with minutes since UTC midnight, so it is no floor of its own).
  const floor = coordinator._rowsPerIngressWriteUnit() * 5000 +
    ROWS_PER_BUNDLE * 400 + ROWS_PER_LEASE_WORST * 1000;
  assert.ok(seeded >= floor, `seeded ${seeded} < ${floor}`);
  assert.ok(coordinator._readRowsWrittenToday() >= seeded);
  // A later construction (column present) leaves the running count alone.
  sql.exec("UPDATE scheduler SET rows_written_today = 5 WHERE id = 1");
  new LLMSchedulerDO({ storage }, env);
  assert.equal([...sql.exec("SELECT rows_written_today FROM scheduler")][0].rows_written_today, 5);
});

const TINY_CATALOG = {
  model_aliases: {},
  model_routes_map: { "acme/tiny-model": ["tiny-route"] },
  routes_by_id: {
    "tiny-route": {
      provider: "acme",
      upstream_model: "tiny-model",
      rpm: 30,
      rpd: 1000,
      tpm: 50000,
      free: true,
      input_context_limit: 2000,
      output_context_limit: 1000,
    },
  },
};

function tinyJob(id, input, overrides = {}) {
  return makeJob(id, {
    policy_json: JSON.stringify({ allowed_models: ["acme/tiny-model"], allow_paid: false }),
    input_token_estimate: input,
    max_output_token_estimate: 200,
    ...overrides,
  });
}

test("a job too big for every configured route is indexed __unroutable__ at enqueue time", async () => {
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: TINY_CATALOG });
  await coordinator.enqueueBatch([tinyJob("huge", 5000)]); // > 2,000-token context, every route
  const indexed = [...sql.exec("SELECT model FROM job_models WHERE job_id = 'huge'")];
  assert.deepEqual(
    indexed.map((row) => row.model),
    ["__unroutable__"]
  );
  // "__unroutable__" is never a key in model_routes_map, so no claim ever reads this row directly
  // -- only _reconcileUnroutableJobs's own bounded sweep does (see the next two tests).
  assert.equal("__unroutable__" in TINY_CATALOG.model_routes_map, false);
});

test("an unroutable job still too big today fails, recording the route it could never fit", async () => {
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: TINY_CATALOG });
  await coordinator.enqueueBatch([tinyJob("huge", 5000)]);

  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.deepEqual(plan.jobs, []);
  assert.equal(plan.claim_diagnostics.unroutable_failed, 1);
  assert.equal(plan.claim_diagnostics.unroutable_reindexed, 0);
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id = 'huge'")][0].state, "failed");
  assert.equal([...sql.exec("SELECT COUNT(*) AS n FROM job_models WHERE job_id = 'huge'")][0].n, 0);
  const failures = [...sql.exec(
    "SELECT route_id, failure_class, count FROM route_failures"
  )].map((row) => ({ ...row }));
  assert.deepEqual(failures, [
    { route_id: "tiny-route", failure_class: "job_unroutable", count: 1 },
  ]);
  const queued = [...sql.exec("SELECT queued_job_count FROM scheduler WHERE id = 1")][0];
  assert.equal(queued.queued_job_count, 0);
});

test("an unroutable job that now fits a grown catalog is reindexed, not failed, and dispatches", async () => {
  const { coordinator } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: TINY_CATALOG });
  await coordinator.enqueueBatch([tinyJob("huge", 5000)]); // indexed __unroutable__ at enqueue

  // The catalog grows a bigger route for the same model, before this job is ever reconciled --
  // exactly what a compile-time route addition looks like from the coordinator's own perspective
  // (env.DISPATCH_LIMITS_OVERRIDE is read fresh on every call, matching how a real deploy
  // replaces dispatch_limits.json). A job only ever gets one reconcile pass (reindexed or
  // failed), so this must land before the first claim, not between two.
  coordinator.env.DISPATCH_LIMITS_OVERRIDE = {
    ...TINY_CATALOG,
    model_routes_map: { "acme/tiny-model": ["tiny-route", "big-route"] },
    routes_by_id: {
      ...TINY_CATALOG.routes_by_id,
      "big-route": {
        provider: "acme",
        upstream_model: "tiny-model",
        rpm: 30,
        rpd: 1000,
        tpm: 500000,
        free: true,
        input_context_limit: 200000,
        output_context_limit: 65536,
      },
    },
  };

  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.claim_diagnostics.unroutable_reindexed, 1);
  assert.equal(plan.claim_diagnostics.unroutable_failed, 0);
  assert.deepEqual(plan.jobs.map((job) => job.id), ["huge"]);
  assert.equal(plan.jobs[0].route_id, "big-route");
});

test("MAX_UNROUTABLE_RECONCILE_PER_TICK=0 pauses the sweep without touching admission", async () => {
  const { coordinator, sql } = makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: TINY_CATALOG,
    MAX_UNROUTABLE_RECONCILE_PER_TICK: "0",
  });
  await coordinator.enqueueBatch([tinyJob("huge", 5000)]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.claim_diagnostics.unroutable_failed, 0);
  assert.equal(plan.claim_diagnostics.unroutable_reindexed, 0);
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id = 'huge'")][0].state, "queued");
});

test("reconciliation checks the full catalog, not the pause-filtered one, so a paused new route still reindexes", async () => {
  // The bug this guards: _claimDispatchLimits drops a paused route's id from model_routes_map
  // entirely. If reconciliation used that filtered catalog, a route added (or merely paused)
  // between enqueue and this tick would look absent, permanently failing a job that only needed
  // to wait -- the exact class of bug this whole sweep exists to fix.
  const catalog = {
    model_aliases: {},
    model_routes_map: { "acme/two-route-model": ["small-route"] },
    routes_by_id: {
      "small-route": {
        provider: "acme",
        upstream_model: "two-route-model",
        rpm: 30,
        rpd: 1000,
        tpm: 50000,
        free: true,
        input_context_limit: 500,
        output_context_limit: 200,
      },
    },
  };
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  const job = makeJob("grows-in", {
    policy_json: JSON.stringify({ allowed_models: ["acme/two-route-model"], allow_paid: false }),
    input_token_estimate: 2000, // over small-route's 500-token context
    max_output_token_estimate: 200,
  });
  await coordinator.enqueueBatch([job]);
  assert.deepEqual(
    [...sql.exec("SELECT model FROM job_models WHERE job_id = 'grows-in'")].map((r) => r.model),
    ["__unroutable__"]
  );

  // A bigger route is added for the same model, and paused immediately (e.g. babysitting a
  // rollout) -- present in the catalog, but not one claimDispatchWindow would currently admit to.
  coordinator.env.DISPATCH_LIMITS_OVERRIDE = {
    ...catalog,
    model_routes_map: { "acme/two-route-model": ["small-route", "big-route"] },
    routes_by_id: {
      ...catalog.routes_by_id,
      "big-route": {
        provider: "acme",
        upstream_model: "two-route-model",
        rpm: 30,
        rpd: 1000,
        tpm: 500000,
        free: true,
        input_context_limit: 5000,
        output_context_limit: 2000,
      },
    },
  };
  const now = Date.now();
  const paused = await coordinator.pauseDispatch(
    { scope: "route", target: "big-route", seconds: 600 },
    now
  );
  assert.equal(paused.ok, true);

  const plan = await coordinator.claimDispatchWindow(now, 30);
  assert.equal(plan.claim_diagnostics.unroutable_reindexed, 1);
  assert.equal(plan.claim_diagnostics.unroutable_failed, 0);
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id = 'grows-in'")][0].state, "queued");
  assert.deepEqual(
    [...sql.exec("SELECT model FROM job_models WHERE job_id = 'grows-in'")].map((r) => r.model),
    ["acme/two-route-model"]
  );
});

test("configured caps remove oversized queue heads so short work can drain", async () => {
  const catalog = {
    model_routes_map: { orca: ["orca"] },
    routes_by_id: { orca: { route_id: "orca", provider: "orcarouter", free: true,
      rpm: 10, rpd: 800, input_context_limit: 1000000, output_context_limit: 128000 } },
  };
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog,
    MAX_CANDIDATE_LOOKAHEAD: "2", MAX_JOBS_PER_MODEL_CLAIM: "1" });
  const now = Date.now();
  catalog.routes_by_id.orca.hard_input_ceiling = 500;
  coordinator._getOrCreateRouteLedger("orca", now, catalog.routes_by_id.orca);
  await coordinator.enqueueBatch([1000, 1000, 1000, 100].map((input, i) => makeJob(`orca-${i}`, {
    input_token_estimate: input, policy_json: JSON.stringify({ allowed_models: ["orca"] }),
  })));
  assert.equal((await coordinator.claimDispatchWindow(now, 25)).jobs.length, 0);
  assert.equal(sql.exec("SELECT COUNT(*) AS n FROM jobs WHERE state='failed'")[0].n, 2);
  assert.deepEqual((await coordinator.claimDispatchWindow(now + 1, 25)).jobs.map((j) => j.id),
    ["orca-3"]);
});

test("a learned cap never fails a job that has not tried the route", async () => {
  const catalog = {
    model_routes_map: { orca: ["orca"] },
    routes_by_id: { orca: { route_id: "orca", provider: "orcarouter", free: true,
      rpm: 10, rpd: 800, input_context_limit: 1000000, output_context_limit: 128000 } },
  };
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  const now = Date.now();
  coordinator._getOrCreateRouteLedger("orca", now, catalog.routes_by_id.orca);
  sql.exec("UPDATE routes SET prompt_cap_estimate=500, prompt_cap_at=? WHERE route_id='orca'", now);
  await coordinator.enqueueBatch([makeJob("orca-big", {
    input_token_estimate: 1000, policy_json: JSON.stringify({ allowed_models: ["orca"] }),
  })]);
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.deepEqual(plan.jobs.map((job) => job.id), ["orca-big"]);
  assert.equal(sql.exec("SELECT COUNT(*) AS n FROM jobs WHERE state='failed'")[0].n, 0);
});

test("a saturated route backs off from 60 s up to one probe a day; other upstream classes stay at 5 minutes", () => {
  const { coordinator } = makeCoordinator({});
  const now = 1_000_000;
  const wait = (streak, saturated) => coordinator._upstreamCapacityBlockedUntil(streak, now, saturated) - now;
  assert.ok(wait(1, true) >= 60_000 && wait(1, true) <= 90_000);
  assert.ok(wait(4, true) >= 480_000 && wait(4, true) <= 720_000, "doubles each failure");
  for (const streak of [12, 13, 200]) {
    assert.equal(wait(streak, true) <= 86_400_000, true, "jitter never exceeds the day");
  }
  assert.ok(wait(20, true) > 43_200_000, "a long streak waits most of a day");
  assert.ok(wait(20, false) <= 300_000, "gateway limits and bad replies keep the 5 minute ceiling");
});

test("an empty claim records which limit refused each route on capacity", async () => {
  const catalog = {
    model_routes_map: { "acme/m": ["g"] },
    routes_by_id: { g: { route_id: "g", provider: "gemini", upstream_model: "m", free: true,
      rpm: 30, rpd: 1000, tpm: 10000, burst_tokens: 10000, quota_accounting: "rolling",
      hard_input_ceiling: 10000, input_token_ratio: 1,
      input_context_limit: 100000, output_context_limit: 2000 } },
  };
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  const now = Date.now();
  coordinator._getOrCreateRouteLedger("g", now, catalog.routes_by_id.g);
  // 9,000 input tokens went out a second ago, so a 2,000-token job must wait most of a minute.
  sql.exec("UPDATE routes SET input_window_json = ? WHERE route_id = 'g'",
    JSON.stringify([{ at: now - 1000, tokens: 9000 }]));
  await coordinator.enqueueBatch([makeJob("waits", {
    input_token_estimate: 2000, policy_json: JSON.stringify({ allowed_models: ["acme/m"] }),
  })]);
  const plan = await coordinator.claimDispatchWindow(now, 30);
  assert.equal(plan.claim_result, "empty");
  const stats = await coordinator.stats(now);
  const entry = stats.claim.last_empty_diagnostics.routes.route_capacity.g;
  assert.deepEqual(entry.gates, { "wait:input_window": 1 });
  assert.ok(entry.max_wait_ms >= 58000 && entry.max_wait_ms <= 59000);
});

// A model with a roomy route that is busy (one call in flight, concurrency 1) and a tight Google
// route that only fits small jobs. Jobs over the tight route's ceiling can only wait for the
// roomy one.
async function stuckHeadFixture(env) {
  const catalog = {
    model_routes_map: { "acme/m": ["roomy", "tight"] },
    routes_by_id: {
      roomy: { route_id: "roomy", provider: "acme", upstream_model: "m", free: true, rpm: 30,
        rpd: 1000, tpm: 500000, concurrency: 1, input_context_limit: 100000,
        output_context_limit: 2000 },
      tight: { route_id: "tight", provider: "gemini", upstream_model: "m", free: true, rpm: 30,
        rpd: 1000, tpm: 500000, hard_input_ceiling: 10000, input_token_ratio: 1,
        input_context_limit: 100000, output_context_limit: 2000 },
    },
  };
  const made = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog, ...env });
  const now = Date.now();
  const policy = JSON.stringify({ allowed_models: ["acme/m"] });
  // Occupy the roomy route: a pinned job that claims onto it and stays in flight.
  await made.coordinator.enqueueBatch([makeJob("runner", {
    input_token_estimate: 100,
    policy_json: JSON.stringify({ allowed_models: ["acme/m"], allowed_route_ids: ["roomy"] }),
    created_at: now - 200_000,
  })]);
  const first = await made.coordinator.claimDispatchWindow(now, 30);
  assert.deepEqual(first.jobs.map((job) => job.route_id), ["roomy"]);
  return { ...made, now, policy };
}

test("a head of jobs no free route can take does not hide placeable jobs behind it", async () => {
  const { coordinator, now, policy } = await stuckHeadFixture({ MAX_JOBS_PER_MODEL_CLAIM: "4" });
  const big = [0, 1, 2, 3, 4, 5].map((i) => makeJob(`big-${i}`, {
    input_token_estimate: 12000, policy_json: policy, created_at: now - 100_000 + i }));
  const small = [0, 1, 2].map((i) => makeJob(`small-${i}`, {
    input_token_estimate: 4000, policy_json: policy, created_at: now - 50_000 + i }));
  await coordinator.enqueueBatch([...big, ...small]);
  const plan = await coordinator.claimDispatchWindow(now + 1, 30);
  assert.ok(plan.jobs.length > 0, "a small job behind the stuck head is claimed");
  assert.ok(plan.jobs.every((job) => job.id.startsWith("small-") && job.route_id === "tight"));
});

test("compiled per-model allowance can fill a six-job bundle from one healthy model", async () => {
  const route = { provider: "acme", upstream_model: "m", free: true, rpm: 60,
    rpd: 1000, tpm: 500000, input_context_limit: 100000, output_context_limit: 2000 };
  const catalog = { model_routes_map: { "acme/m": ["a", "b"] },
    routes_by_id: { a: { ...route, route_id: "a" }, b: { ...route, route_id: "b" } } };
  const { coordinator, sql } = makeCoordinator({ MAX_BUNDLE_JOBS: "6",
    MAX_JOBS_PER_ROUTE_PER_BUNDLE: "3", DISPATCH_LIMITS_OVERRIDE: catalog });
  await coordinator.enqueueBatch([...Array(7).keys()].map((i) => makeJob(`fill-${i}`, {
    policy_json: JSON.stringify({ allowed_models: ["acme/m"], allow_paid: false }) })));
  const limits = [];
  const exec = sql.exec.bind(sql);
  sql.exec = (query, ...params) => {
    if (query.includes("job_models.priority AS jm_priority")) limits.push(params.at(-1));
    return exec(query, ...params);
  };
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.equal(plan.jobs.length, 6, "the compiled allowance must not strand the sixth slot");
  assert.deepEqual(limits, [6], "one bundle-sized head suffices without an extended scan");
  for (const routeId of ["a", "b"]) {
    assert.ok(plan.jobs.filter((job) => job.route_id === routeId).length <= 3);
  }
});

test("a partially fillable head keeps looking for jobs to fill the model allowance", async () => {
  const { coordinator, sql, now, policy } = await stuckHeadFixture({
    MAX_JOBS_PER_MODEL_CLAIM: "3", MAX_CANDIDATE_LOOKAHEAD: "5" });
  sql.exec("UPDATE routes SET blocked_until = ? WHERE route_id = 'roomy'", now + 3_600_000);
  const jobs = [...Array(5).keys()].map((i) => makeJob(`partial-${i}`, {
    input_token_estimate: i === 0 ? 1000 : 12000,
    policy_json: policy, created_at: now - 100_000 + i }));
  jobs.push(...[0, 1].map((i) => makeJob(`z-later-${i}`, {
    input_token_estimate: 1000, policy_json: policy, created_at: now - 1000 + i })));
  await coordinator.enqueueBatch(jobs);
  const reads = [];
  const exec = sql.exec.bind(sql);
  sql.exec = (query, ...params) => {
    const rows = exec(query, ...params);
    if (query.includes("job_models.priority AS jm_priority")) {
      reads.push({ limit: params.at(-1), rows: rows.length });
    }
    return rows;
  };
  const plan = await coordinator.claimDispatchWindow(now + 1, 30);
  assert.deepEqual(plan.jobs.map((job) => job.id), ["partial-0", "z-later-0", "z-later-1"]);
  assert.equal(plan.claim_diagnostics.extended_scans, 1);
  assert.equal(plan.claim_diagnostics.at, now + 1);
  assert.deepEqual(reads, [{ limit: 5, rows: 5 }, { limit: 5, rows: 2 }],
    "one head and one extension retain the existing per-model read bound");
});

test("the stuck-head frontier advances each tick and wraps at the end of the queue", async () => {
  const { coordinator, now, policy } = await stuckHeadFixture({
    MAX_JOBS_PER_MODEL_CLAIM: "2", MAX_CANDIDATE_LOOKAHEAD: "5" });
  // Ten stuck jobs, then a placeable one only a later extended window reaches.
  const jobs = [...Array(10).keys()].map((i) => makeJob(`big-${i}`, {
    input_token_estimate: 12000, policy_json: policy, created_at: now - 100_000 + i }));
  jobs.push(makeJob("small-last", { input_token_estimate: 4000, policy_json: policy,
    created_at: now - 1000 }));
  await coordinator.enqueueBatch(jobs);
  const claimed = [];
  for (let tick = 1; tick <= 6 && claimed.length === 0; tick += 1) {
    const plan = await coordinator.claimDispatchWindow(now + tick, 30);
    claimed.push(...plan.jobs.map((job) => job.id));
  }
  assert.deepEqual(claimed, ["small-last"], "the frontier walks past the stuck jobs to reach it");
});

test("a ceiling-bound model's full, unclaimable head also advances the frontier", async () => {
  const { coordinator, sql, now, policy } = await stuckHeadFixture({
    MAX_JOBS_PER_MODEL_CLAIM: "2", MAX_CANDIDATE_LOOKAHEAD: "3" });
  // With the roomy route stood down only the tight, size-ceilinged route scores, so the model is
  // ceiling-bound and its head is the whole lookahead (3 rows).
  sql.exec("UPDATE routes SET blocked_until = ? WHERE route_id = 'roomy'", now + 3_600_000);
  const jobs = [...Array(7).keys()].map((i) => makeJob(`big-${i}`, {
    input_token_estimate: 12000, policy_json: policy, created_at: now - 100_000 + i }));
  jobs.push(makeJob("small-last", { input_token_estimate: 4000, policy_json: policy,
    created_at: now - 1000 }));
  await coordinator.enqueueBatch(jobs);
  const claimed = [];
  for (let tick = 1; tick <= 6 && claimed.length === 0; tick += 1) {
    const plan = await coordinator.claimDispatchWindow(now + tick, 30);
    claimed.push(...plan.jobs.map((job) => job.id));
  }
  assert.deepEqual(claimed, ["small-last"]);
});

test("a cold coordinator resumes the last persisted stuck-head frontier", async () => {
  const { coordinator, sql, now, policy } = await stuckHeadFixture({
    MAX_JOBS_PER_MODEL_CLAIM: "2", MAX_CANDIDATE_LOOKAHEAD: "3" });
  sql.exec("UPDATE routes SET blocked_until = ? WHERE route_id = 'roomy'", now + 3_600_000);
  const jobs = [...Array(8).keys()].map((i) => makeJob(`big-${i}`, {
    input_token_estimate: 12000, policy_json: policy }));
  jobs.push(makeJob("small-last", { input_token_estimate: 1000, policy_json: policy }));
  await coordinator.enqueueBatch(jobs);
  assert.equal((await coordinator.claimDispatchWindow(now + 1, 30)).jobs.length, 0);
  const restarted = new LLMSchedulerDO(coordinator.ctx, coordinator.env);
  const plan = await restarted.claimDispatchWindow(now + 60_000, 30);
  assert.deepEqual(plan.jobs.map((job) => job.id), ["small-last"]);
});

test("the claim's eligibility filter uses the learned admission ratio, not the catalog prior", async () => {
  // Catalog prior 1.4: an 11,000-token estimate is 15,400, over the 14,400 ceiling. The route's
  // own measurements say its ratio is 1.0, so it is admissible (admission 1.05 -> 11,550). A
  // roomy route that fits by the catalog (and is stood down) keeps the job indexed and queued.
  const catalog = {
    model_aliases: {},
    model_routes_map: { "google/gemma-4-31b-it": ["gemma-ai-studio", "roomy"] },
    routes_by_id: {
      "gemma-ai-studio": { provider: "gemini", upstream_model: "gemma-4-31b-it",
        rpm: 30, rpd: 14400, tpm: 16000, hard_input_ceiling: 14400, input_token_ratio: 1.4,
        free: true, input_context_limit: 262144, output_context_limit: 32768 },
      roomy: { provider: "acme", upstream_model: "gemma-4-31b-it", rpm: 30, rpd: 1000,
        tpm: 500000, free: true, input_context_limit: 262144, output_context_limit: 32768 },
    },
  };
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  const now = Date.now();
  coordinator._getOrCreateRouteLedger("roomy", now, catalog.routes_by_id.roomy);
  sql.exec("UPDATE routes SET blocked_until = ? WHERE route_id = 'roomy'", now + 3_600_000);
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 0, 64, ?, 0)`,
    "gemma-ai-studio:google/gemma-4-31b-it:tags",
    JSON.stringify({ r: Array(64).fill(1.0), o: Array(64).fill(200) })
  );
  await coordinator.enqueueBatch([gemmaJob("fits-learned", 11000)]);
  const plan = await coordinator.claimDispatchWindow(now, 30);
  assert.deepEqual(plan.jobs.map((job) => [job.id, job.route_id]), [["fits-learned", "gemma-ai-studio"]]);
});

test("purpose queue counts seek the queued-purpose index instead of scanning other lanes", () => {
  const { sql } = makeCoordinator();
  const plan = sql.exec(
    "EXPLAIN QUERY PLAN SELECT COUNT(*) AS count FROM (SELECT 1 FROM jobs WHERE state = 'queued' AND purpose = ? LIMIT ?)",
    "unspecified", 2
  );
  assert.ok(plan.some(row => /SEARCH jobs USING.*idx_jobs_queued_purpose/.test(row.detail)));
});

const GEMMA_MODEL = "google/gemma-4-31b-it";
function makeQuotaRecoveryCoordinator({ overflow = true, ...env } = {}) {
  const google = {
    provider: "gemini", model: GEMMA_MODEL, upstream_model: "gemma-4-31b-it",
    free: true, rpm: 15, rpd: 100, tpm: 14400,
    input_context_limit: 262144, output_context_limit: 32768, hard_input_ceiling: 14400,
  };
  const catalog = {
    model_aliases: {},
    model_routes_map: {
      [GEMMA_MODEL]: ["google-a", "google-b", ...(overflow ? ["overflow"] : [])],
    },
    routes_by_id: {
      "google-a": { ...google }, "google-b": { ...google },
      ...(overflow ? {
        overflow: { ...google, provider: "nvidia", hard_input_ceiling: null },
      } : {}),
    },
  };
  return makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog, MAX_5XX_RETRIES: "1", ...env });
}
function quotaRecoveryJob(id, policy = {}) {
  return makeJob(id, {
    policy_json: JSON.stringify({ allowed_models: [GEMMA_MODEL], allow_paid: false, ...policy }),
  });
}
function quotaResult(claimed, overrides = {}) {
  return {
    job_id: claimed.id, lease_token: claimed.lease_token,
    attempt_id: `attempt-${claimed.lease_token}`, planned_at: claimed.not_before_at,
    actual_start_at: claimed.not_before_at, actual_end_at: claimed.not_before_at + 100,
    outcome: "terminal_error", provider_status_code: 429, failure_class: "own_tpm",
    ...overrides,
  };
}
async function refuseQuota(coordinator, plan) {
  const claimed = plan.jobs[0];
  const result = quotaResult(claimed);
  await coordinator.authorizeRetry(claimed.id, claimed.lease_token, result.attempt_id,
    result.actual_end_at, 32, "own_tpm");
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [result]);
  return result;
}

test("two Google TPM refusals reach overflow with transient retries intact", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator();
  await coordinator.enqueueBatch([quotaRecoveryJob("quota-overflow")]);
  const start = Date.now();
  for (const [index, routeId] of ["google-a", "google-b"].entries()) {
    const plan = await coordinator.claimDispatchWindow(start + index * 120_000, 25);
    assert.equal(plan.jobs[0].route_id, routeId);
    const result = await refuseQuota(coordinator, plan);
    // Duplicate and stale settlement must not extend the route bound or alter retry accounting.
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [result]);
    const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='quota-overflow'")];
    assert.equal(row.state, "queued");
    assert.equal(row.transient_retry_count, 0);
    assert.equal(row.size_excluded_routes, null);
    assert.equal(JSON.parse(row.quota_excluded_routes).length, index + 1);
    const [ledger] = [...sql.exec("SELECT * FROM routes WHERE route_id=?", routeId)];
    assert.ok(ledger.blocked_until > result.actual_end_at, "retain Google cooldown");
    assert.equal(ledger.input_rejected_min, 0, "ambiguous quota is not a learned size bound");
  }
  const plan = await coordinator.claimDispatchWindow(start + 240_000, 25);
  assert.equal(plan.jobs[0].route_id, "overflow");
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    quotaResult(plan.jobs[0], {
      outcome: "success", provider_status_code: 200, failure_class: null,
      result_key: "results/quota-overflow.json",
      observed_input_tokens: 600, observed_output_tokens: 100,
    }),
  ]);
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='quota-overflow'")];
  assert.equal(row.state, "completed");
  assert.equal(row.attempts, 3);
});

test("quota overflow waits through pause, cooldown and exhausted daily capacity", async (t) => {
  pinNoon(t);
  const { coordinator, sql } = makeQuotaRecoveryCoordinator();
  await coordinator.enqueueBatch([quotaRecoveryJob("quota-wait")]);
  const start = Date.now();
  await refuseQuota(coordinator, await coordinator.claimDispatchWindow(start, 25));
  await coordinator.pauseDispatch({ scope: "route", target: "overflow", seconds: 600 }, start);
  await refuseQuota(coordinator, await coordinator.claimDispatchWindow(start + 120_000, 25));
  let plan = await coordinator.claimDispatchWindow(start + 240_000, 25);
  assert.equal(plan.jobs.length, 0);
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id='quota-wait'")][0].state, "queued");
  await coordinator.resumeDispatch({ scope: "route", target: "overflow" }, start + 240_000);
  coordinator._getOrCreateRouteLedger("overflow", start, {});
  sql.exec(
    "UPDATE routes SET blocked_until=?, rpd_count=100, rpd_day_key=? WHERE route_id='overflow'",
    start + 600_000, zonedDateKey(start, "UTC"));
  plan = await coordinator.claimDispatchWindow(start + 360_000, 25);
  assert.equal(plan.jobs.length, 0);
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id='quota-wait'")][0].state, "queued");
  sql.exec("UPDATE routes SET blocked_until=0 WHERE route_id='overflow'");
  plan = await coordinator.claimDispatchWindow(start + 480_000, 25);
  assert.equal(plan.jobs.length, 0, "daily quota still blocks overflow");
  sql.exec("UPDATE routes SET rpd_count=0 WHERE route_id='overflow'");
  plan = await coordinator.claimDispatchWindow(start + 720_000, 25);
  assert.equal(plan.jobs[0].route_id, "overflow");
});

test("Google-only quota recovery is finite and never claims proven oversize", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator({ overflow: false });
  await coordinator.enqueueBatch([quotaRecoveryJob("quota-exhausted")]);
  const start = Date.now();
  for (let index = 0; index < 2; index += 1) {
    const plan = await coordinator.claimDispatchWindow(start + index * 120_000, 25);
    await refuseQuota(coordinator, plan);
  }
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='quota-exhausted'")];
  assert.equal(row.state, "failed");
  assert.equal(row.terminal_reason, "quota_recovery_exhausted");
  assert.equal(row.transient_retry_count, 0);
  assert.equal(row.attempts, 2);
  assert.equal(JSON.parse(row.quota_excluded_routes).length, 2);
  assert.equal((await coordinator.claimDispatchWindow(start + 240_000, 25)).jobs.length, 0);
});

test("a packet that nearly fills a Gemini route's minute leaves it after one TPM refusal",
  async () => {
    // [packet tokens, routes left elsewhere, whether the refusing route is excluded]. The quota is
    // 14,400: 13,600 is 94% of it, the shape of the job sent 740 times on 2026-12-27.
    // A ceiling the other route learned from an earlier refusal only steers, so it still counts.
    for (const [tokens, overflow, excluded, learned] of [
      [13600, true, true], [6000, true, false], [13600, false, false], [13600, true, true, 100],
    ]) {
      const { coordinator, sql } = makeQuotaRecoveryCoordinator({ overflow });
      const model = "gemini/gemini-3.5-flash-lite";
      const catalog = JSON.parse(JSON.stringify(coordinator._dispatchLimits()));
      catalog.model_routes_map = { [model]: ["google-a"], other: overflow ? ["overflow"] : [] };
      catalog.routes_by_id["google-a"].model = model;
      coordinator.env.DISPATCH_LIMITS_OVERRIDE = catalog;
      if (learned) {
        coordinator._getOrCreateRouteLedger("overflow", Date.now(), catalog.routes_by_id.overflow);
        sql.exec("UPDATE routes SET prompt_cap_estimate=?, prompt_cap_at=? WHERE route_id='overflow'",
          learned, Date.now());
      }
      await coordinator.enqueueBatch([quotaRecoveryJob("large", {
        allowed_models: [model, "other"],
      })]);
      sql.exec("UPDATE jobs SET input_token_estimate=?, max_output_token_estimate=100", tokens);
      const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
      assert.equal(plan.jobs[0].route_id, "google-a");
      await refuseQuota(coordinator, plan);
      const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='large'")];
      assert.equal(row.quota_excluded_routes, excluded ? '["google-a"]' : null,
        `${tokens} tokens, overflow ${overflow}`);
      if (overflow) assert.equal(row.state, "queued");
    }
  });

test("multi-model tag quota recovery rotates routes without spending transient retries", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator({ overflow: false });
  await coordinator.enqueueBatch([quotaRecoveryJob("tag-quota", {
    allowed_models: [GEMMA_MODEL, "gemini/gemini-3.5-flash-lite"],
  })]);
  sql.exec("UPDATE jobs SET purpose='topic-tags:tagger' WHERE id='tag-quota'");
  const start = Date.now();
  for (let index = 0; index < 2; index += 1) {
    const plan = await coordinator.claimDispatchWindow(start + index * 120_000, 25);
    assert.equal(plan.jobs[0].route_id, ["google-a", "google-b"][index]);
    await refuseQuota(coordinator, plan);
  }
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='tag-quota'")];
  assert.equal(row.state, "failed");
  assert.equal(row.terminal_reason, "tag_quota_recovery_exhausted");
  assert.equal(row.transient_retry_count, 0);
  assert.equal(row.size_excluded_routes, null);
});

test("overflow failures retain the existing independent transient bound", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator();
  await coordinator.enqueueBatch([quotaRecoveryJob("quota-5xx")]);
  const start = Date.now();
  for (let index = 0; index < 5; index += 1) {
    const plan = await coordinator.claimDispatchWindow(start + index * 1_200_000, 25);
    if (index < 2) await refuseQuota(coordinator, plan);
    else {
      assert.equal(plan.jobs[0].route_id, "overflow");
      await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
        quotaResult(plan.jobs[0], {
          outcome: "retryable_error", provider_status_code: 503, failure_class: "server_error",
        }),
      ]);
    }
  }
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='quota-5xx'")];
  assert.equal(row.state, "failed");
  assert.equal(row.attempts, 5);
  assert.equal(row.terminal_reason, "provider_server_error");
});

test("mixed size/quota exhaustion does not become input_too_large", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator({ overflow: false });
  await coordinator.enqueueBatch([quotaRecoveryJob("quota-size")]);
  const start = Date.now();
  await refuseQuota(coordinator, await coordinator.claimDispatchWindow(start, 25));
  const plan = await coordinator.claimDispatchWindow(start + 120_000, 25);
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
    quotaResult(plan.jobs[0], {
      provider_status_code: 400, failure_class: "route_input_limit",
    }),
  ]);
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='quota-size'")];
  assert.equal(row.state, "failed");
  assert.equal(row.terminal_reason, "quota_recovery_exhausted");
});

test("lease expiry and stale completions preserve job-local quota exclusions", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator();
  await coordinator.enqueueBatch([quotaRecoveryJob("quota-expiry")]);
  const start = Date.now();
  const google = await coordinator.claimDispatchWindow(start, 25);
  const stale = await refuseQuota(coordinator, google);
  const stuck = await coordinator.claimDispatchWindow(start + 120_000, 25);
  assert.equal(stuck.jobs[0].route_id, "google-b");
  const recovered = await coordinator.claimDispatchWindow(stuck.jobs[0].lease_expires_at + 1, 25);
  assert.equal(recovered.jobs.length, 1);
  assert.notEqual(recovered.jobs[0].route_id, "google-a");
  await coordinator.completeBatch(recovered.bundle_id, recovered.execution_token, [stale]);
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='quota-expiry'")];
  assert.equal(row.state, "leased");
  assert.equal(row.lease_token, recovered.jobs[0].lease_token);
  assert.deepEqual(JSON.parse(row.quota_excluded_routes), ["google-a"]);
});

test("a spent transient allowance cannot prevent Google TPM route recovery", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator();
  await coordinator.enqueueBatch([quotaRecoveryJob("quota-spent")]);
  sql.exec("UPDATE jobs SET transient_retry_count=1 WHERE id='quota-spent'");
  const start = Date.now();
  for (let index = 0; index < 2; index += 1) {
    const plan = await coordinator.claimDispatchWindow(start + index * 120_000, 25);
    await refuseQuota(coordinator, plan);
  }
  assert.equal([...sql.exec("SELECT transient_retry_count FROM jobs WHERE id='quota-spent'")][0]
    .transient_retry_count, 1);
  assert.equal((await coordinator.claimDispatchWindow(start + 240_000, 25)).jobs[0].route_id,
    "overflow");
});

test("an unrelated 429 keeps the job waiting and excludes no route for quota", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator();
  await coordinator.enqueueBatch([quotaRecoveryJob("quota-unrelated")]);
  const start = Date.now();
  for (let index = 0; index < 2; index += 1) {
    const plan = await coordinator.claimDispatchWindow(start + index * 120_000, 25);
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
      quotaResult(plan.jobs[0], {
        failure_class: "own_rpm",
      }),
    ]);
  }
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='quota-unrelated'")];
  assert.equal(row.state, "queued");
  assert.equal(row.quota_excluded_routes, null);
  assert.equal(row.transient_retry_count, 2);
});

test("a physically pinned Google packet does not widen its policy on quota refusal", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator();
  await coordinator.enqueueBatch([
    quotaRecoveryJob("quota-pinned", { allowed_route_ids: ["google-a"] }),
  ]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  await refuseQuota(coordinator, plan);
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='quota-pinned'")];
  assert.equal(row.state, "failed");
  assert.equal(row.terminal_reason, "quota_recovery_exhausted");
});

test("TPM recovery does not change backup-model policies or unstarted calls", async () => {
  for (const variant of ["backup", "unstarted"]) {
    const { coordinator, sql } = makeQuotaRecoveryCoordinator();
    await coordinator.enqueueBatch([quotaRecoveryJob(`quota-${variant}`, variant === "backup" ? {
      backup_models: ["google/gemma-4-26b-a4b-it"], backup_after_attempts: 5,
    } : {})]);
    const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
    const result = quotaResult(plan.jobs[0], variant === "unstarted" ? {
      actual_start_at: null, actual_end_at: null,
    } : {});
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [result]);
    const [row] = [...sql.exec("SELECT * FROM jobs WHERE id=?", `quota-${variant}`)];
    assert.equal(row.state, "queued");
    assert.equal(row.quota_excluded_routes, null);
    assert.equal(row.transient_retry_count, 1);
  }
});

test("response timeouts use bounded route retries and retain quota charges", async (t) => {
  pinNoon(t);
  const { coordinator, sql } = makeCoordinator({ MAX_5XX_RETRIES: "1" });
  await coordinator.enqueueBatch([makeJob("response-timeout", {
    policy_json: JSON.stringify({
      allowed_models: ["gemini/gemini-flash-lite"],
      allowed_route_ids: ["route-a"], allow_paid: false,
    }),
  })]);
  const start = Date.now();
  for (let index = 0; index < 2; index += 1) {
    const plan = await coordinator.claimDispatchWindow(start + index * 120_000, 25);
    const result = quotaResult(plan.jobs[0], {
      outcome: "retryable_error", provider_status_code: null,
      failure_class: "provider_response_timeout",
    });
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [result]);
    const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='response-timeout'")];
    assert.equal(row.state, index === 0 ? "queued" : "failed");
    assert.equal(row.transient_retry_count, 0);
    assert.equal(row.terminal_reason, index === 0 ? null : "split_required");
    assert.equal(JSON.parse(row.response_timeout_routes)["route-a"], index + 1);
    const [ledger] = [...sql.exec("SELECT * FROM routes WHERE route_id='route-a'")];
    assert.ok(ledger.blocked_until > Date.now(), "a timeout cools the route like a final 5xx");
    assert.equal(ledger.rpd_count, index + 1, "timeout does not prove quota was unconsumed");
    assert.equal(ledger.input_rejected_min, 0);
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [result]);
    assert.equal([...sql.exec("SELECT rpd_count FROM routes WHERE route_id='route-a'")][0]
      .rpd_count, index + 1, "stale settlement does not change quota");
    if (index === 0) {
      assert.equal((await coordinator.claimDispatchWindow(start + 1000, 25)).jobs.length, 0,
        "the pinned route waits for its cooldown");
    }
  }
});

test("an overflow timeout preserves Google quota exclusions for its bounded retry", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator();
  await coordinator.enqueueBatch([quotaRecoveryJob("overflow-timeout")]);
  const start = Date.now();
  for (let index = 0; index < 2; index += 1) {
    const google = await coordinator.claimDispatchWindow(start + index * 120_000, 25);
    await refuseQuota(coordinator, google);
  }
  const plan = await coordinator.claimDispatchWindow(start + 240_000, 25);
  assert.equal(plan.jobs[0].route_id, "overflow");
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [quotaResult(plan.jobs[0], {
    outcome: "retryable_error", provider_status_code: null,
    failure_class: "provider_response_timeout",
  })]);
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='overflow-timeout'")];
  assert.equal(row.state, "queued");
  assert.deepEqual(JSON.parse(row.quota_excluded_routes), ["google-a", "google-b"]);
  assert.equal(row.transient_retry_count, 0);
  const retry = await coordinator.claimDispatchWindow(start + 360_000, 25);
  assert.equal(retry.jobs[0].route_id, "overflow", "never retry a quota-excluded Google project");
});

test("a sent transport failure uses a route turn; an unsent one keeps its bounded retry", async () => {
  for (const [failureClass, actualStart] of [
    ["server_error", Date.now()], ["server_error", null], ["provider_response_timeout", null],
  ]) {
    const { coordinator, sql } = makeCoordinator();
    await coordinator.enqueueBatch([makeJob("ambiguous-transport")]);
    const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
      quotaResult(plan.jobs[0], {
        outcome: "retryable_error", provider_status_code: null,
        failure_class: failureClass, actual_start_at: actualStart,
      }),
    ]);
    assert.equal([...sql.exec("SELECT state FROM jobs WHERE id='ambiguous-transport'")][0]
      .state, failureClass === "server_error" && actualStart ? "queued" : "failed");
  }
});

test("two deadlines move a packet to a fitting sibling when capacity returns", async () => {
  const { coordinator, sql } = makeCoordinator();
  const start = Date.now();
  coordinator._getOrCreateRouteLedger("route-b", start, {});
  sql.exec("UPDATE routes SET blocked_until=? WHERE route_id='route-b'", start + 600_000);
  await coordinator.enqueueBatch([makeJob("slow-provider")]);
  const timeOut = async (plan) => coordinator.completeBatch(
    plan.bundle_id, plan.execution_token, [quotaResult(plan.jobs[0], {
      outcome: "retryable_error", provider_status_code: null,
      failure_class: "provider_response_timeout",
    })]);
  const first = await coordinator.claimDispatchWindow(start, 25);
  assert.equal(first.jobs[0].route_id, "route-a");
  await timeOut(first);
  assert.equal((await coordinator.claimDispatchWindow(start + 240_000, 25)).jobs.length, 0,
    "route-a's second try waits for the sibling's first");
  sql.exec("UPDATE routes SET blocked_until=0 WHERE route_id='route-b'");
  const sibling = await coordinator.claimDispatchWindow(start + 360_000, 25);
  assert.equal(sibling.jobs[0].route_id, "route-b");
  await coordinator.completeBatch(sibling.bundle_id, sibling.execution_token, [
    quotaResult(sibling.jobs[0], {
      outcome: "success", provider_status_code: 200, failure_class: null,
      result_key: "results/slow-provider.json",
    }),
  ]);
  assert.equal([...sql.exec("SELECT state FROM jobs WHERE id='slow-provider'")][0]
    .state, "completed");
});

test("timeouts have a finite per-route bound and never widen token limits", async () => {
  for (const siblingFits of [true, false]) {
    const catalog = structuredClone(TEST_CATALOG);
    if (!siblingFits) catalog.routes_by_id["route-b"].input_context_limit = 100;
    const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
    await coordinator.enqueueBatch([makeJob("timeout-exhaustion")]);
    const start = Date.now();
    const expectedAttempts = siblingFits ? 4 : 2;
    for (let index = 0; index < expectedAttempts; index += 1) {
      const plan = await coordinator.claimDispatchWindow(start + index * 240_000, 25);
      assert.equal(plan.jobs.length, 1);
      await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
        quotaResult(plan.jobs[0], {
          outcome: "retryable_error", provider_status_code: null,
          failure_class: "provider_response_timeout",
        }),
      ]);
    }
    const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='timeout-exhaustion'")];
    assert.equal(row.state, "failed");
    assert.equal(row.attempts, expectedAttempts);
    assert.equal(row.terminal_reason, "split_required");
    assert.equal(row.transient_retry_count, 0);
    assert.ok(Object.values(JSON.parse(row.response_timeout_routes)).every(count => count === 2));
  }
});

test("lease expiry retains recorded timeout counts", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("timeout-expiry")]);
  const start = Date.now();
  const first = await coordinator.claimDispatchWindow(start, 25);
  await coordinator.completeBatch(first.bundle_id, first.execution_token, [
    quotaResult(first.jobs[0], { outcome: "retryable_error", provider_status_code: null,
      failure_class: "provider_response_timeout" }),
  ]);
  const next = await coordinator.claimDispatchWindow(start + 120_000, 25);
  await coordinator.claimDispatchWindow(next.jobs[0].lease_expires_at + 1, 25);
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='timeout-expiry'")];
  assert.deepEqual(JSON.parse(row.response_timeout_routes), { [first.jobs[0].route_id]: 1 });
});

test("explicit gateway timeouts share the route deadline bound and retain quota", async (t) => {
  pinNoon(t);
  for (const status of [504, 524]) {
    const { coordinator, sql } = makeCoordinator();
    await coordinator.enqueueBatch([makeJob("gateway-timeout", { policy_json: {
      allowed_models: ["gemini/gemini-flash-lite"], allowed_route_ids: ["route-a"],
    } })]);
    const start = Date.now();
    for (let index = 0; index < 2; index += 1) {
      const plan = await coordinator.claimDispatchWindow(start + index * 240_000, 25);
      const result = quotaResult(plan.jobs[0], {
        outcome: "retryable_error", provider_status_code: status, failure_class: "server_error",
      });
      await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [result]);
      const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='gateway-timeout'")];
      assert.equal(row.state, index === 0 ? "queued" : "failed");
      assert.equal(row.transient_retry_count, 0);
      assert.equal(JSON.parse(row.response_timeout_routes)[plan.jobs[0].route_id], index + 1);
      const [ledger] = [...sql.exec(
        "SELECT * FROM routes WHERE route_id=?", plan.jobs[0].route_id
      )];
      assert.equal(ledger.rpd_count, index + 1);
    }
  }
});

test("timeout recovery applies the claim's learned input-size gate", async () => {
  const catalog = structuredClone(TEST_CATALOG);
  catalog.routes_by_id["route-b"].provider = "gemini";
  catalog.routes_by_id["route-b"].model = "google/gemma-4-31b-it";
  catalog.routes_by_id["route-b"].hard_input_ceiling = 1000;
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  await coordinator.enqueueBatch([makeJob("learned-timeout")]);
  const start = Date.now();
  coordinator._getOrCreateRouteLedger("route-b", start, {});
  sql.exec("UPDATE routes SET blocked_until=? WHERE route_id='route-b'", start + 600_000);
  sql.exec(`INSERT INTO estimates
    (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
    VALUES (?, 0, 64, ?, ?)`,
  "route-b:google/gemma-4-31b-it:tags",
  JSON.stringify({ r: Array(64).fill(3), o: [100] }), start);
  for (let index = 0; index < 2; index += 1) {
    const plan = await coordinator.claimDispatchWindow(start + index * 240_000, 25);
    assert.equal(plan.jobs[0].route_id, "route-a");
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
      quotaResult(plan.jobs[0], { outcome: "retryable_error", provider_status_code: null,
        failure_class: "provider_response_timeout" }),
    ]);
  }
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='learned-timeout'")];
  assert.equal(row.state, "failed", "an unfit learned ceiling must not retain the job");
  assert.equal(row.terminal_reason, "split_required");
});

test("oversize checks ignore timeout-excluded routes", async () => {
  const catalog = structuredClone(TEST_CATALOG);
  catalog.routes_by_id["route-b"].provider = "gemini";
  catalog.routes_by_id["route-b"].model = "google/gemma-4-31b-it";
  catalog.routes_by_id["route-b"].hard_input_ceiling = 1000;
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  await coordinator.enqueueBatch([makeJob("excluded-oversize")]);
  sql.exec("UPDATE jobs SET response_timeout_routes=? WHERE id='excluded-oversize'",
    JSON.stringify({ "route-a": 2 }));
  const start = Date.now();
  coordinator._getOrCreateRouteLedger("route-b", start, {});
  sql.exec(`INSERT INTO estimates
    (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
    VALUES (?, 0, 64, ?, ?)`,
  "route-b:google/gemma-4-31b-it:tags",
  JSON.stringify({ r: Array(64).fill(3), o: [100] }), start);
  await coordinator.claimDispatchWindow(start, 25);
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='excluded-oversize'")];
  assert.equal(row.state, "failed", "an excluded route cannot mask unfit remaining routes");
  assert.equal(row.terminal_reason, "split_required");
});

test("one previous timeout does not hide a later proven input-size failure", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("timeout-then-size", { policy_json: {
    allowed_models: ["gemini/gemini-flash-lite"], allowed_route_ids: ["route-a"],
  } })]);
  const start = Date.now();
  const first = await coordinator.claimDispatchWindow(start, 25);
  await coordinator.completeBatch(first.bundle_id, first.execution_token, [
    quotaResult(first.jobs[0], { outcome: "retryable_error", provider_status_code: null,
      failure_class: "provider_response_timeout" }),
  ]);
  const second = await coordinator.claimDispatchWindow(start + 240_000, 25);
  await coordinator.completeBatch(second.bundle_id, second.execution_token, [
    quotaResult(second.jobs[0], { provider_status_code: 400, failure_class: "route_input_limit" }),
  ]);
  const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='timeout-then-size'")];
  assert.equal(row.state, "failed");
  assert.equal(row.terminal_reason, "split_required");
  assert.deepEqual(JSON.parse(row.response_timeout_routes), { "route-a": 1 });
});

test("one timeout does not relabel proven oversize as timeout exhaustion", async () => {
  for (const structural of [true, false]) {
    const catalog = structuredClone(TEST_CATALOG);
    for (const id of ["route-a", "route-b"]) {
      catalog.routes_by_id[id].hard_input_ceiling = structural ? 100 : 1000;
    }
    const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
    await coordinator.enqueueBatch([makeJob("one-timeout-oversize")]);
    const start = Date.now();
    sql.exec("UPDATE jobs SET response_timeout_routes=? WHERE id='one-timeout-oversize'",
      JSON.stringify({ "route-a": 1 }));
    if (!structural) {
      sql.exec(`INSERT INTO estimates
        (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
        VALUES (?, 0, 64, ?, ?)`, "pool:gemini/gemini-flash-lite:tags",
      JSON.stringify({ r: Array(64).fill(3), o: [100] }), start);
    }
    await coordinator.claimDispatchWindow(start, 25);
    const [row] = [...sql.exec("SELECT * FROM jobs WHERE id='one-timeout-oversize'")];
    assert.equal(row.state, "failed");
    assert.equal(row.terminal_reason, "unadmissible");
  }
});

function seedPackingResolutions(sql) {
  const samples = Array.from({ length: 19 }, (_, i) => ({
    id: `resolved-${i}`, input: 9000, output: 500, estimate: 8000, overflow: false,
  }));
  sql.exec(`INSERT INTO estimates
    (key, margin_tokens, sample_count, recent_observed_summary, updated_at) VALUES (?,0,19,?,?)`,
    `gemma-size:${GEMMA_MODEL}:tags`, JSON.stringify({ target: null, samples, fresh: 19 }), Date.now());
}

test("Google TPM then NVIDIA combined usage over 16k lowers only the producer bound", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator();
  seedPackingResolutions(sql);
  await coordinator.enqueueBatch([{
    ...quotaRecoveryJob("size-correlation"), input_token_estimate: 10000,
  }]);
  const start = Date.now();
  await refuseQuota(coordinator, await coordinator.claimDispatchWindow(start, 25));
  await refuseQuota(coordinator, await coordinator.claimDispatchWindow(start + 120_000, 25));
  const before = await coordinator.packingCeiling(GEMMA_MODEL, "tags");
  assert.equal(before.size_feedback.input_estimate_target, null);
  const plan = await coordinator.claimDispatchWindow(start + 240_000, 25);
  assert.equal(plan.jobs[0].route_id, "overflow");
  assert.equal(plan.jobs[0].request_digest, "digest-size-correlation");
  const result = quotaResult(plan.jobs[0], {
    outcome: "success", provider_status_code: 200, failure_class: null,
    result_key: "results/size-correlation.json",
    observed_input_tokens: 18000, observed_output_tokens: 200,
  });
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [result]);
  const after = await coordinator.packingCeiling(GEMMA_MODEL, "tags");
  assert.ok(after.pack_ceiling_input_estimate < before.pack_ceiling_input_estimate);
  assert.equal(after.size_feedback.correlated_size_overflows, 1);
  assert.equal(after.size_feedback.resolved_packets, 20);
  assert.ok(after.routes.find(r => r.route_id === "overflow").input_estimate_limit >
    after.size_feedback.input_estimate_target, "do not constrain the larger route");
  assert.equal([...sql.exec("SELECT input_rejected_min FROM routes WHERE route_id='google-a'")][0]
    .input_rejected_min, 0, "do not reclassify the ambiguous Google quota message");
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [result]);
  assert.deepEqual((await coordinator.packingCeiling(GEMMA_MODEL, "tags")).size_feedback,
    after.size_feedback, "duplicate settlement cannot update feedback twice");
  assert.equal((await coordinator.packingCeiling(GEMMA_MODEL, "other")).size_feedback
    .input_estimate_target, null, "family isolation");
});

test("NVIDIA input plus output above 16k is correlated budget overflow", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator();
  seedPackingResolutions(sql);
  await coordinator.enqueueBatch([{
    ...quotaRecoveryJob("small-input"), input_token_estimate: 10000,
  }]);
  const start = Date.now();
  await refuseQuota(coordinator, await coordinator.claimDispatchWindow(start, 25));
  await refuseQuota(coordinator, await coordinator.claimDispatchWindow(start + 120_000, 25));
  const previous = await coordinator.packingCeiling(GEMMA_MODEL, "tags");
  const plan = await coordinator.claimDispatchWindow(start + 240_000, 25);
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [quotaResult(plan.jobs[0], {
    outcome: "success", provider_status_code: 200, failure_class: null,
    result_key: "results/small-input.json", observed_input_tokens: 14000,
    observed_output_tokens: 4000,
  })]);
  const { size_feedback } = await coordinator.packingCeiling(GEMMA_MODEL, "tags");
  assert.equal(size_feedback.resolved_packets, 20);
  assert.equal(size_feedback.correlated_size_overflows, 1);
  assert.ok(size_feedback.input_estimate_target < previous.pack_ceiling_input_estimate);
  assert.ok(size_feedback.input_estimate_target >=
    Math.floor(previous.pack_ceiling_input_estimate * 0.9), "cold cut uses the normal ceiling");
});

test("NVIDIA combined usage without a prior Google refusal cannot lower packing", async () => {
  const { coordinator } = makeQuotaRecoveryCoordinator();
  await coordinator.enqueueBatch([quotaRecoveryJob("unpaired", { allowed_route_ids: ["overflow"] })]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(plan.jobs[0].route_id, "overflow");
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [quotaResult(plan.jobs[0], {
    outcome: "success", provider_status_code: 200, failure_class: null,
    result_key: "results/unpaired.json", observed_input_tokens: 14000,
    observed_output_tokens: 4000,
  })]);
  const { size_feedback } = await coordinator.packingCeiling(GEMMA_MODEL, "tags");
  assert.equal(size_feedback.resolved_packets, 0);
  assert.equal(size_feedback.input_estimate_target, null);
});


test("feedback ignores malformed model entries just like quota recovery", async () => {
  const { coordinator, sql } = makeQuotaRecoveryCoordinator();
  await coordinator.enqueueBatch([quotaRecoveryJob("model-entry")]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  sql.exec("UPDATE jobs SET policy_json=? WHERE id='model-entry'",
    JSON.stringify({ allowed_models: [GEMMA_MODEL, null], allow_paid: false }));
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [quotaResult(plan.jobs[0], {
    outcome: "success", provider_status_code: 200, failure_class: null,
    result_key: "results/model-entry.json", observed_input_tokens: 600, observed_output_tokens: 100,
  })]);
  assert.equal((await coordinator.packingCeiling(GEMMA_MODEL, "tags")).size_feedback
    .resolved_packets, 1);
});

// A provider-wide daily request pool (provider `rpd`): one allowance shared by every route of the
// provider, as OrcaRouter's 800/day free tier is. Each route keeps its own, larger, ceiling.
function poolCatalog(poolRpd) {
  return {
    model_aliases: {},
    model_routes_map: { "pool/m-a": ["pool-a"], "pool/m-b": ["pool-b"] },
    providers: {
      poolprov: { ...(poolRpd === null ? {} : { rpd: poolRpd }), reset_timezone: "UTC" },
    },
    routes_by_id: {
      "pool-a": {
        route_id: "pool-a", provider: "poolprov", upstream_model: "m-a", rpm: 1000, rpd: 100,
        free: true, input_context_limit: 100000, output_context_limit: 10000,
      },
      "pool-b": {
        route_id: "pool-b", provider: "poolprov", upstream_model: "m-b", rpm: 1000, rpd: 100,
        free: true, input_context_limit: 100000, output_context_limit: 10000,
      },
    },
  };
}

function poolFixture(catalog) {
  const { sql, storage } = createMockSqlStorage();
  const env = {
    MAX_JOBS_PER_UTC_DAY: "10000", MAX_BUNDLE_JOBS: "1", MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1",
    MAX_CONCURRENT_ROUTE_LANES: "5", MAX_ACTIVE_BUNDLES: "2", MAX_IN_FLIGHT_LLM_CALLS: "8",
    MAX_BUNDLES_PER_UTC_DAY: "1000", MAX_QUEUE_WAIT_SECONDS: "3600",
    LEASE_DURATION_SECONDS: "840", MAX_429_RETRIES: "1", MAX_429_BACKOFF_SECONDS: "5",
    ESTIMATED_CALL_DURATION_CEILING_SECONDS: "5", DISPATCH_LIMITS_OVERRIDE: catalog,
  };
  const coordinator = new LLMSchedulerDO({ storage }, withTestReservations(env));
  const enqueue = (id, model) => coordinator.enqueueBatch([{
    id, idempotency_key: `key-${id}`, request_digest: `digest-${id}`,
    policy_json: JSON.stringify({ allowed_models: [model] }), prompt_family: "tags",
    input_token_estimate: 500, max_output_token_estimate: 200, payload_key: `payloads/${id}.json`,
  }]);
  const complete = (plan, id, at) => coordinator.completeBatch(plan.bundle_id, plan.execution_token, [{
    job_id: id, lease_token: plan.jobs[0].lease_token, attempt_id: `${id}-attempt`,
    planned_at: plan.jobs[0].not_before_at, actual_start_at: at, actual_end_at: at + 500,
    observed_input_tokens: 500, observed_output_tokens: 200, outcome: "success",
    provider_status_code: 200, result_key: `results/${id}.json`,
  }]);
  // All claims in one UTC day: the pool resets at midnight UTC.
  const now = Date.now();
  const msToMidnight = 86_400_000 - (now % 86_400_000);
  const t0 = msToMidnight < 600_000 ? now + msToMidnight + 1_000 : now;
  return { coordinator, sql, enqueue, complete, t0 };
}

test("a provider-wide daily pool is shared across the provider's routes", async () => {
  const { coordinator, enqueue, complete, t0 } = poolFixture(poolCatalog(3));
  const runOne = async (id, model, at) => {
    await enqueue(id, model);
    const plan = await coordinator.claimDispatchWindow(at, 25);
    if (plan.jobs.length) await complete(plan, id, at);
    return plan.jobs[0]?.route_id ?? null;
  };
  // Two requests on route B and one on route A spend the 3-request pool, though each route's own
  // ceiling is 100.
  assert.equal(await runOne("b1", "pool/m-b", t0), "pool-b");
  assert.equal(await runOne("b2", "pool/m-b", t0 + 60_000), "pool-b");
  assert.equal(await runOne("a1", "pool/m-a", t0 + 120_000), "pool-a");
  // Route A has 99 of its own requests left, but the pool is spent: it must wait, not dispatch.
  assert.equal(await runOne("a2", "pool/m-a", t0 + 180_000), null);
  // The reset rolls the pool over (next UTC midnight): the held job dispatches then.
  const tomorrow = t0 - (t0 % 86_400_000) + 86_400_000 + 5_000;
  const resumed = await coordinator.claimDispatchWindow(tomorrow, 25);
  assert.equal(resumed.jobs[0]?.route_id, "pool-a");
});

test("without a provider-wide pool the same routes dispatch independently", async () => {
  const { coordinator, enqueue, complete, t0 } = poolFixture(poolCatalog(null));
  const runOne = async (id, model, at) => {
    await enqueue(id, model);
    const plan = await coordinator.claimDispatchWindow(at, 25);
    if (plan.jobs.length) await complete(plan, id, at);
    return plan.jobs[0]?.route_id ?? null;
  };
  assert.equal(await runOne("b1", "pool/m-b", t0), "pool-b");
  assert.equal(await runOne("b2", "pool/m-b", t0 + 60_000), "pool-b");
  assert.equal(await runOne("a1", "pool/m-a", t0 + 120_000), "pool-a");
  assert.equal(await runOne("a2", "pool/m-a", t0 + 180_000), "pool-a");
});

test("pause-status reports the shared pool and caps each route's remaining requests by it", async () => {
  const { coordinator, enqueue, complete, t0 } = poolFixture(poolCatalog(3));
  for (const [id, model, at] of [
    ["b1", "pool/m-b", t0], ["b2", "pool/m-b", t0 + 60_000], ["a1", "pool/m-a", t0 + 120_000],
  ]) {
    await enqueue(id, model);
    const plan = await coordinator.claimDispatchWindow(at, 25);
    await complete(plan, id, at);
  }
  // Asked about ONE route, the status still sums every route of its provider.
  const status = await coordinator.dispatchPauseStatus({ scope: "route", target: "pool-a" }, t0 + 200_000);
  assert.deepEqual(
    { ...status.provider_pools.poolprov, rpd_resets_at: undefined },
    { rpd_limit: 3, rpd_used: 3, rpd_remaining: 0, rpd_resets_at: undefined }
  );
  assert.equal(status.routes["pool-a"].rpd_used, 1);
  assert.equal(status.routes["pool-a"].rpd_limit, 100);
  assert.equal(status.routes["pool-a"].rpd_remaining, 0, "the pool, not the route ceiling, binds");
  const provider = await coordinator.dispatchPauseStatus({ scope: "provider", target: "poolprov" }, t0 + 200_000);
  assert.equal(provider.routes["pool-b"].rpd_remaining, 0);
});

test("pause-status of a provider without a pool has no provider_pools and keeps route limits", async () => {
  const { coordinator, t0 } = poolFixture(poolCatalog(null));
  const status = await coordinator.dispatchPauseStatus({ scope: "provider", target: "poolprov" }, t0);
  assert.equal(status.provider_pools, undefined);
  assert.equal(status.routes["pool-a"].rpd_remaining, 100);
});

test("a daily-window 429 on one route exhausts the provider's shared pool for every route", async (t) => {
  // The coordinator ignores a daily 429 in the first 10 minutes after the UTC reset (it belongs to
  // the previous window) and reads the wall clock, so pin Date to noon UTC.
  const noon = new Date();
  noon.setUTCHours(12, 0, 0, 0);
  t.mock.timers.enable({ apis: ["Date"], now: noon.getTime() });
  const { coordinator, enqueue, t0 } = poolFixture(poolCatalog(800));
  await enqueue("a1", "pool/m-a");
  const plan = await coordinator.claimDispatchWindow(t0, 25);
  assert.equal(plan.jobs[0].route_id, "pool-a");
  await coordinator.attemptStarted("a1", plan.jobs[0].lease_token);
  // Our own share of the pool is at its limit -- the corroboration `own_rpd` now requires for a
  // provider that declares one -- and 43,200 s from noon is the next 00:00 UTC reset besides.
  coordinator._updateRoute("pool-a", {
    rpd_count: 800, rpd_day_key: new Date(t0).toISOString().slice(0, 10),
  });
  const verdict = await coordinator.authorizeRetry(
    "a1", plan.jobs[0].lease_token, "a1-attempt", t0 + 1_000, 43_200, "own_rpd"
  );
  assert.equal(verdict.authorized, false);
  // The pool is spent for every route although the other route never ran.
  const status = await coordinator.dispatchPauseStatus({ scope: "provider", target: "poolprov" }, t0 + 2_000);
  assert.equal(status.provider_pools.poolprov.rpd_remaining, 0);
  assert.equal(status.routes["pool-b"].rpd_remaining, 0);
  await enqueue("b1", "pool/m-b");
  const blocked = await coordinator.claimDispatchWindow(t0 + 3_000, 25);
  assert.equal(blocked.jobs.length, 0);
});

test("an unconfirmed daily-window 429 leaves the shared pool usable for every route", async (t) => {
  const noon = new Date();
  noon.setUTCHours(12, 0, 0, 0);
  t.mock.timers.enable({ apis: ["Date"], now: noon.getTime() });
  const { coordinator, enqueue, t0 } = poolFixture(poolCatalog(800));
  await enqueue("a1", "pool/m-a");
  const plan = await coordinator.claimDispatchWindow(t0, 25);
  assert.equal(plan.jobs[0].route_id, "pool-a");
  await coordinator.attemptStarted("a1", plan.jobs[0].lease_token);
  // 29,000 s from noon is 20:03 UTC, not the 00:00 reset. On 2026-12-02 exactly this shape -- a long
  // wait the provider attached to something other than a spent day -- pinned OrcaRouter's pool at
  // 800/800 and held GLM, DeepSeek V4 Flash and HY3 for the rest of the day.
  await coordinator.authorizeRetry(
    "a1", plan.jobs[0].lease_token, "a1-attempt", t0 + 1_000, 29_000, "own_rpd"
  );
  const status = await coordinator.dispatchPauseStatus({ scope: "provider", target: "poolprov" }, t0 + 2_000);
  assert.equal(status.provider_pools.poolprov.rpd_remaining, 799, "only the claim itself is spent");

  await enqueue("b1", "pool/m-b");
  const next = await coordinator.claimDispatchWindow(t0 + 3_000, 25);
  assert.equal(next.jobs[0]?.route_id, "pool-b", "the sibling route must still dispatch");
});

// A model with one route that can take exactly one call a day: after the first claim the route is
// at its cap, so every later job for it fits a route that is only blocked, never missing.
const STRAND_MODEL = "acme/solo";
function makeStrandCoordinator() {
  const catalog = {
    model_aliases: {},
    model_routes_map: { [STRAND_MODEL]: ["solo-a"] },
    routes_by_id: {
      "solo-a": {
        model: STRAND_MODEL, provider: "solo", upstream_model: "solo-a", free: true,
        rpm: 1000, rpd: 1, tpm: 1000000,
        input_context_limit: 64000, output_context_limit: 4096,
      },
    },
  };
  return makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
}
const strandJob = (id) => makeJob(id, {
  policy_json: JSON.stringify({ allowed_models: [STRAND_MODEL], allow_paid: false }),
});

// Spend the route's single daily call so the next claim sees `wait:own_rpd` for its only route.
async function exhaustSoloRoute(coordinator, t0) {
  await coordinator.enqueueBatch([strandJob("occupant")]);
  const plan = await coordinator.claimDispatchWindow(t0, 25);
  assert.equal(plan.jobs.length, 1);
  assert.equal(plan.jobs[0].route_id, "solo-a");
}

const jobRow = (sql, id) => [...sql.exec("SELECT * FROM jobs WHERE id = ?", id)][0];

// These ticks run an hour after t0. Anchor t0 at 12:00 UTC today so the hour never crosses a UTC
// day boundary, where daily route quotas reset and the fixture's spent call would vanish.
const strandNow = () => { const d = new Date(); d.setUTCHours(12, 0, 0, 0); return d.getTime(); };

const WEEK_MS = 7 * 24 * 3600 * 1000;

// The probe reads one job per model, and this fixture's occupant is requeued once its 14-minute
// lease expires -- so a later tick would probe the occupant, not the job under test. Drop it: the
// route's spent daily call is what the tests need, not the row.
function dropOccupant(sql) {
  sql.exec("DELETE FROM job_models WHERE job_id = 'occupant'");
  sql.exec("DELETE FROM jobs WHERE id = 'occupant'");
}

test("a job whose every route is at its cap fails to its producer after a week", async () => {
  const { coordinator, sql } = makeStrandCoordinator();
  const t0 = strandNow();
  await exhaustSoloRoute(coordinator, t0);
  dropOccupant(sql);
  await coordinator.enqueueBatch([strandJob("stranded")]);
  // The window runs from the first claim that found every route refusing the job, not from its
  // queue age (see the test below), so seed that observation eight days back.
  sql.exec("UPDATE jobs SET stranded_since = ? WHERE id = 'stranded'", t0 - 8 * 24 * 3600 * 1000);

  // The probe for unranked models runs hourly, so a later tick is what sees this job.
  const plan = await coordinator.claimDispatchWindow(t0 + 3_600_001, 25);

  assert.equal(plan.jobs.length, 0);
  assert.equal(plan.claim_diagnostics.stranded_failed, 1);
  const row = jobRow(sql, "stranded");
  assert.equal(row.state, "failed");
  assert.equal(row.terminal_reason, "route_stranded");
  // Not a quota exclusion: the job keeps a clean policy, so the producer re-plans the same work.
  assert.equal(row.quota_excluded_routes, null);
  assert.equal(row.transient_retry_count, 0);
});

test("a month-old job whose routes only now reach their cap is marked, never failed", async () => {
  // The refusal has to be continuous. A job that spent a month behind real work proves nothing
  // about its routes, and failing it on the day they hit their daily cap would cancel work for
  // the backlog alone -- the case the stranding window exists to protect.
  const { coordinator, sql } = makeStrandCoordinator();
  const t0 = strandNow();
  await exhaustSoloRoute(coordinator, t0);
  dropOccupant(sql);
  await coordinator.enqueueBatch([strandJob("backlog")]);
  sql.exec("UPDATE jobs SET created_at = ? WHERE id = 'backlog'", t0 - 30 * 24 * 3600 * 1000);

  const t1 = t0 + 3_600_001;
  const plan = await coordinator.claimDispatchWindow(t1, 25);

  assert.equal(plan.jobs.length, 0);
  assert.equal(plan.claim_diagnostics.stranded_failed, 0);
  const row = jobRow(sql, "backlog");
  assert.equal(row.state, "queued");
  // First observation starts the clock; nothing is terminal until it has run a week.
  assert.equal(row.stranded_since, t1);
});

test("a claim that can route the job again clears its stranded interval", async () => {
  const { coordinator, sql } = makeStrandCoordinator();
  const t0 = strandNow();
  await coordinator.enqueueBatch([strandJob("revived")]);
  sql.exec(
    "UPDATE jobs SET stranded_since = ? WHERE id = 'revived'", t0 - WEEK_MS - 1000
  );

  const plan = await coordinator.claimDispatchWindow(t0, 25);

  assert.equal(plan.jobs.length, 1);
  assert.equal(plan.claim_diagnostics.stranded_failed, 0);
  const row = jobRow(sql, "revived");
  assert.equal(row.state, "leased");
  assert.equal(row.stranded_since, null);
});

test("an old job whose route has capacity is claimed, never stranded", async () => {
  const { coordinator, sql } = makeStrandCoordinator();
  const t0 = strandNow();
  await coordinator.enqueueBatch([strandJob("ancient")]);
  sql.exec("UPDATE jobs SET created_at = ? WHERE id = 'ancient'", t0 - 30 * 24 * 3600 * 1000);

  const plan = await coordinator.claimDispatchWindow(t0, 25);

  assert.equal(plan.jobs.length, 1);
  assert.equal(plan.claim_diagnostics.stranded_failed, 0);
  assert.equal(jobRow(sql, "ancient").state, "leased");
});

test("tuning lockstep: the compiled dispatch tuning carries the stranding window's code default", () => {
  assert.equal(TUNING.values.ROUTE_STRAND_AFTER_SECONDS, 7 * 24 * 3600);
  const { storage } = createMockSqlStorage();
  const bare = new LLMSchedulerDO({ storage }, {});
  assert.equal(bare._routeStrandAfterSeconds(), TUNING.values.ROUTE_STRAND_AFTER_SECONDS);
});

test("completeBatch keeps prompt_cap_at paired with the retained minimum prompt_cap_estimate", async () => {
  const { coordinator, sql } = makeCoordinator();
  const readRoute = (routeId) => {
    const sched = sql.exec("SELECT packed_state_active, packed_routes_json FROM scheduler")[0];
    return sched?.packed_state_active
      ? JSON.parse(sched.packed_routes_json)[routeId]
      : sql.exec("SELECT * FROM routes WHERE route_id = ?", routeId)[0];
  };
  const now = Date.now();
  const sixDaysAgo = now - 6 * 24 * 60 * 60 * 1000;

  await coordinator.enqueueBatch([makeJob("cap-1", { input_token_estimate: 1001 })]);
  const plan1 = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(plan1.jobs.length, 1);
  const job1 = plan1.jobs[0];
  await coordinator.completeBatch(plan1.bundle_id, plan1.execution_token, [{
    job_id: job1.id,
    lease_token: job1.lease_token,
    attempt_id: "cap-a1",
    planned_at: job1.not_before_at,
    actual_start_at: now,
    actual_end_at: now + 10,
    outcome: "terminal_error",
    failure_class: "free_prompt_cap",
    provider_status_code: 413,
    retryable: false,
  }]);
  const afterFirst = readRoute(job1.route_id);
  assert.equal(afterFirst.prompt_cap_estimate, 1000);
  assert.ok(afterFirst.prompt_cap_at >= now);

  // Backdate the 1000-token cap to 6 days ago, then reject a larger (5000) in-flight job.
  // The smaller cap (1000) is retained, and its original timestamp (sixDaysAgo) must NOT be refreshed.
  coordinator._mutateRoute(job1.route_id, (row) => {
    row.prompt_cap_at = sixDaysAgo;
  }, () => sql.exec("UPDATE routes SET prompt_cap_at = ? WHERE route_id = ?", sixDaysAgo, job1.route_id));
  await coordinator.enqueueBatch([makeJob("cap-2", { input_token_estimate: 500 })]);
  const plan2 = await coordinator.claimDispatchWindow(now, 25);
  const job2 = plan2.jobs.find((j) => j.id === "cap-2");
  assert.ok(job2);
  sql.exec("UPDATE jobs SET input_token_estimate = 5000 WHERE id = 'cap-2'");
  await coordinator.completeBatch(plan2.bundle_id, plan2.execution_token, [{
    job_id: job2.id,
    lease_token: job2.lease_token,
    attempt_id: "cap-a2",
    planned_at: job2.not_before_at,
    actual_start_at: now,
    actual_end_at: now + 10,
    outcome: "terminal_error",
    failure_class: "free_prompt_cap",
    provider_status_code: 413,
    retryable: false,
  }]);

  const afterSecond = readRoute(job2.route_id);
  assert.equal(afterSecond.prompt_cap_estimate, 1000);
  assert.equal(afterSecond.prompt_cap_at, sixDaysAgo);
});

test("claimDispatchWindow spills a second job to a larger fitting route when a smaller route's rpm is provisionally full", async () => {
  const catalog = {
    routes_by_id: {
      snug: {
        route_id: "snug",
        model: "m",
        provider: "p1",
        free: true,
        rpm: 1,
        tpm: 100_000,
        rpd: 100,
        hard_input_ceiling: 10_000,
        input_context_limit: 16_000,
        output_context_limit: 4_000,
      },
      big: {
        route_id: "big",
        model: "m",
        provider: "p2",
        free: true,
        rpm: 10,
        tpm: 100_000,
        rpd: 100,
        hard_input_ceiling: 100_000,
        input_context_limit: 128_000,
        output_context_limit: 4_000,
      },
    },
    model_routes_map: { m: ["snug", "big"] },
    providers: { p1: { rpm: 100, tpm: 1_000_000 }, p2: { rpm: 100, tpm: 1_000_000 } },
  };
  const { coordinator } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  const now = Date.now();
  await coordinator.enqueueBatch([
    makeJob("s1", { input_token_estimate: 500, policy_json: JSON.stringify({ allowed_models: ["m"] }) }),
    makeJob("s2", { input_token_estimate: 500, policy_json: JSON.stringify({ allowed_models: ["m"] }) }),
  ]);
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(plan.jobs.length, 2);
  const byId = new Map(plan.jobs.map((j) => [j.id, j.route_id]));
  assert.equal(byId.get("s1"), "snug");
  assert.equal(byId.get("s2"), "big");
});

test("a producer's counted tokens replace the ratio at every size gate", async () => {
  // 15,000 chars/4 at the route's 1.2 ratio is over the 10,000 ceiling; the model's own tokenizer
  // says 9,000, so the job dispatches. A count over the ceiling blocks a job the ratio would take.
  const policy = (count) => JSON.stringify({
    allowed_models: ["google/gemma-4-31b-it"], allow_paid: false,
    input_tokens_by_model: { "google/gemma-4-31b-it": count },
  });
  for (const [id, estimate, count, dispatched] of [
    ["fits-by-count", 15_000, 9_000, 1],
    ["over-by-count", 5_000, 12_000, 0],
    ["no-count", 15_000, undefined, 0],
  ]) {
    const { coordinator } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: CEILING_CATALOG });
    await coordinator.enqueueBatch([gemmaJob(id, estimate, { policy_json: policy(count) })]);
    const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
    assert.equal(plan.jobs.length, dispatched, id);
  }
});

test("_modelsForQueuedJob indexes backup models when live prompt_cap_estimate rejects primary despite counted fit", async () => {
  const catalog = {
    routes_by_id: {
      "prim-r": {
        route_id: "prim-r",
        model: "prim-m",
        provider: "p1",
        free: true,
        rpm: 10,
        tpm: 100_000,
        rpd: 1,
        hard_input_ceiling: 10_000,
        input_context_limit: 32_000,
        output_context_limit: 4_000,
        prior_input_token_ratio: 1.2,
      },
      "back-r": {
        route_id: "back-r",
        model: "back-m",
        provider: "p2",
        free: true,
        rpm: 10,
        tpm: 100_000,
        rpd: 100,
        hard_input_ceiling: 100_000,
        input_context_limit: 128_000,
        output_context_limit: 4_000,
      },
    },
    model_routes_map: { "prim-m": ["prim-r"], "back-m": ["back-r"] },
    providers: { p1: { rpm: 100, tpm: 1_000_000 }, p2: { rpm: 100, tpm: 1_000_000 } },
  };
  const { coordinator, sql } = makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: catalog,
    COUNTED_ADMISSION: "0",
  });
  const now = Date.now();
  coordinator._getOrCreateRouteLedger("prim-r", now, catalog.routes_by_id["prim-r"]);
  coordinator._mutateRoute("prim-r", (row) => {
    row.prompt_cap_estimate = 10_000;
    row.prompt_cap_at = now;
  }, () => sql.exec(
    "UPDATE routes SET prompt_cap_estimate = 10000, prompt_cap_at = ? WHERE route_id = 'prim-r'",
    now
  ));
  await coordinator.enqueueBatch([makeJob("cap-backup", {
    input_token_estimate: 15_000,
    policy_json: JSON.stringify({
      allowed_models: ["prim-m"],
      backup_models: ["back-m"],
      backup_after_attempts: 1,
      input_tokens_by_model: { "prim-m": 9_000 },
    }),
  })]);
  const indexed = [...sql.exec("SELECT model FROM job_models WHERE job_id = 'cap-backup'")].map((r) => r.model);
  assert.ok(indexed.includes("back-m"), `expected back-m in ${JSON.stringify(indexed)}`);
});

test("schemaRetry charges writeUnits using sanitized clonePolicy without source token counts", async () => {
  const catalog = {
    routes_by_id: {
      "prim-r": {
        route_id: "prim-r",
        model: "prim-m",
        provider: "p1",
        free: true,
        rpm: 10,
        tpm: 100_000,
        rpd: 100,
        hard_input_ceiling: 10_000,
        input_context_limit: 32_000,
        output_context_limit: 4_000,
        prior_input_token_ratio: 1.2,
      },
      "back-r": {
        route_id: "back-r",
        model: "back-m",
        provider: "p2",
        free: true,
        rpm: 10,
        tpm: 100_000,
        rpd: 100,
        hard_input_ceiling: 100_000,
        input_context_limit: 128_000,
        output_context_limit: 4_000,
      },
    },
    model_routes_map: { "prim-m": ["prim-r"], "back-m": ["back-r"] },
    providers: { p1: { rpm: 100, tpm: 1_000_000 }, p2: { rpm: 100, tpm: 1_000_000 } },
  };
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  const now = Date.now();
  await coordinator.enqueueBatch([makeJob("src-1", {
    input_token_estimate: 5_000,
    policy_json: JSON.stringify({
      allowed_models: ["prim-m"],
      backup_models: ["back-m"],
      backup_after_attempts: 2,
      input_tokens_by_model: { "prim-m": 9_000 },
    }),
  })]);
  sql.exec("UPDATE jobs SET state = 'completed' WHERE id = 'src-1'");
  sql.exec("DELETE FROM ingress_purpose");
  // Corrected estimate 16,000 at ratio 1.2 exceeds prim-r's 10,000 ceiling once source counts are
  // stripped, activating back-m. Both prim-m (skipSizeGate) and back-m are indexed => 3 + 2 = 5 units.
  const res = await coordinator.schemaRetry("src-1", {
    corrected_input_token_estimate: 16_000,
    corrected_request_digest: "digest-2",
    corrected_payload_key: "payload-2",
  });
  assert.equal(res.status, "accepted");
  const charged = [...sql.exec("SELECT write_units FROM ingress_purpose WHERE purpose = 'unspecified'")][0]?.write_units;
  const cloneModels = [...sql.exec("SELECT model FROM job_models WHERE job_id = ?", res.id)].length;
  assert.equal(charged, 3 + cloneModels);
});

test("COUNTED_ADMISSION on: counted job above raw prompt cap but below provider ceilings is admitted (review/69)", async () => {
  const { coordinator, sql } = makeCoordinator({ COUNTED_ADMISSION: "1" });
  const now = Date.now();
  // Seed the legacy raw cap (chars/4 units) that refused the 66 moments jobs.
  sql.exec("INSERT INTO routes (route_id, prompt_cap_estimate, prompt_cap_at, prompt_cap_tokens, prompt_cap_tokens_at) VALUES ('route-a', 1000, ?, 20000, ?)", now, now);
  sql.exec("INSERT INTO routes (route_id, prompt_cap_estimate, prompt_cap_at, prompt_cap_tokens, prompt_cap_tokens_at) VALUES ('route-b', 1000, ?, 20000, ?)", now, now);
  await coordinator.enqueueBatch([makeJob("counted-big", {
    input_token_estimate: 5000,
    policy_json: JSON.stringify({
      allowed_models: ["gemini/gemini-flash-lite"],
      allow_paid: false,
      input_tokens_by_model: { "gemini/gemini-flash-lite": 9000 },
      input_token_count_source: "tokenizer-v1",
    }),
  })]);
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(plan.jobs.length, 1, "counted job must not be refused by the raw cap");
  assert.equal(plan.jobs[0].id, "counted-big");
});

test("COUNTED_ADMISSION on: counted job above prompt_cap_tokens is refused; uncounted still uses raw cap (review/69)", async () => {
  const { coordinator, sql } = makeCoordinator({ COUNTED_ADMISSION: "1" });
  const now = Date.now();
  sql.exec("INSERT INTO routes (route_id, prompt_cap_tokens, prompt_cap_tokens_at, prompt_cap_estimate, prompt_cap_at) VALUES ('route-a', 8000, ?, 100000, ?)", now, now);
  await coordinator.enqueueBatch([makeJob("counted-over", {
    input_token_estimate: 5000,
    policy_json: JSON.stringify({
      allowed_models: ["gemini/gemini-flash-lite"],
      allow_paid: false,
      input_tokens_by_model: { "gemini/gemini-flash-lite": 9000 },
      input_token_count_source: "tokenizer-v1",
    }),
  })]);
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.deepEqual(plan.jobs.map((job) => job.route_id), ["route-b"],
    "the capped route is passed over");
});

test("COUNTED_ADMISSION on: free_prompt_cap on a counted job writes prompt_cap_tokens (review/69)", async () => {
  const { coordinator, sql } = makeCoordinator({ COUNTED_ADMISSION: "1" });
  const now = Date.now();
  await coordinator.enqueueBatch([makeJob("cap-counted", {
    input_token_estimate: 5000,
    policy_json: JSON.stringify({
      allowed_models: ["gemini/gemini-flash-lite"],
      allow_paid: false,
      input_tokens_by_model: { "gemini/gemini-flash-lite": 9000 },
      input_token_count_source: "tokenizer-v1",
    }),
  })]);
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(plan.jobs.length, 1);
  const job = plan.jobs[0];
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [{
    job_id: job.id,
    lease_token: job.lease_token,
    attempt_id: "cap-counted-a1",
    planned_at: job.not_before_at,
    actual_start_at: now,
    actual_end_at: now + 10,
    outcome: "terminal_error",
    failure_class: "free_prompt_cap",
    provider_status_code: 413,
    retryable: false,
  }]);
  const rows = [...sql.exec("SELECT prompt_cap_tokens, prompt_cap_estimate FROM routes WHERE route_id = ?", job.route_id)];
  assert.equal(rows[0].prompt_cap_tokens, 8999);
  assert.equal(rows[0].prompt_cap_estimate || 0, 0, "raw cap must not be written for a counted refusal");
});

test("COUNTED_ADMISSION on: learned tokenizer offset is applied once and exposed in calibration", async () => {
  const { coordinator, sql } = makeCoordinator({ COUNTED_ADMISSION: "1", MAX_BUNDLE_JOBS: "1" });
  const now = Date.now();
  const model = "gemini/gemini-flash-lite";
  sql.exec(
    `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
     VALUES (?, 0, 1, ?, ?)`,
    `tokenizer-offset:${model}`,
    JSON.stringify({ samples: [[150, now]] }),
    now
  );
  const countedPolicy = JSON.stringify({
    allowed_models: [model],
    allow_paid: false,
    input_tokens_by_model: { [model]: 9000 },
    input_token_count_source: "tokenizer-v1",
  });
  await coordinator.enqueueBatch([
    makeJob("offset-1", { input_token_estimate: 5000, policy_json: countedPolicy }),
    makeJob("offset-2", { input_token_estimate: 5000, policy_json: countedPolicy }),
  ]);
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(plan.jobs.length, 1);
  const job = plan.jobs[0];
  assert.equal(job.reserved_input_estimate, 9150, "raw count plus the learned offset once");
  assert.equal(job.token_reservation, 9150 + 200, "input plus output reserve");
  const status = await coordinator.calibrationStatus(job.route_id, "tags");
  assert.equal(status.tokenizer_offset, 150);
  const packing = await coordinator.packingCeiling(model, "tags");
  assert.equal(packing.tokenizer_offset, 150);
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [{
    job_id: job.id,
    lease_token: job.lease_token,
    attempt_id: "att-offset-1",
    planned_at: job.not_before_at,
    actual_start_at: now,
    actual_end_at: now + 10,
    outcome: "success",
    provider_status_code: 200,
    observed_input_tokens: 9300,
    observed_output_tokens: 100,
    result_key: "results/offset-1.json",
  }]);
  assert.equal((await coordinator.calibrationStatus(job.route_id, "tags")).tokenizer_offset,
    300, "success learns the positive excess over the raw count");
  const second = await coordinator.claimDispatchWindow(now + 10_000, 25);
  assert.equal(second.jobs.length, 1);
  assert.equal(second.jobs[0].reserved_input_estimate, 9300);
});

test("COUNTED_ADMISSION on: limit-only refusal learns a verified offset lower bound", async () => {
  const { coordinator, sql } = makeCoordinator({ COUNTED_ADMISSION: "1" });
  const now = Date.now();
  const model = "gemini/gemini-flash-lite";
  await coordinator.enqueueBatch([makeJob("offset-limit", {
    input_token_estimate: 5000,
    policy_json: JSON.stringify({
      allowed_models: [model],
      allow_paid: false,
      input_tokens_by_model: { [model]: 9000 },
      input_token_count_source: "tokenizer-v1",
    }),
  })]);
  const plan = await coordinator.claimDispatchWindow(now, 25);
  const job = plan.jobs[0];
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [{
    job_id: job.id,
    lease_token: job.lease_token,
    attempt_id: "att-offset-limit",
    planned_at: job.not_before_at,
    actual_start_at: now,
    actual_end_at: now + 10,
    outcome: "terminal_error",
    failure_class: "route_input_limit",
    provider_status_code: 413,
    limit_input_tokens: 9200,
    retryable: false,
  }]);
  const row = [...sql.exec(
    "SELECT recent_observed_summary FROM estimates WHERE key = ?",
    `tokenizer-offset:${model}`
  )][0];
  assert.deepEqual(JSON.parse(row.recent_observed_summary).samples[0][0], 201);
});

test("COUNTED_ADMISSION on: a stored implausible offset does not strand counted jobs", async () => {
  const { coordinator } = makeCoordinator({ COUNTED_ADMISSION: "1" });
  const now = Date.now();
  const model = "gemini/gemini-flash-lite";
  coordinator._insertEstimate(`tokenizer-offset:${model}`, 0, 1,
    JSON.stringify({ samples: [[2.026122206090573e24, now]] }), now);
  await coordinator.enqueueBatch([makeJob("offset-poisoned", {
    input_token_estimate: 5000,
    policy_json: JSON.stringify({
      allowed_models: [model],
      allow_paid: false,
      input_tokens_by_model: { [model]: 9000 },
      input_token_count_source: "tokenizer-v1",
    }),
  })]);
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.deepEqual(plan.jobs.map((job) => job.reserved_input_estimate), [9000]);
});

test("unblockRoute can also drop a wrongly learned input-size refusal", async () => {
  const { coordinator, sql } = makeCoordinator();
  const now = Date.now();
  sql.exec("INSERT INTO routes (route_id, input_rejected_min, input_rejected_at) " +
    "VALUES ('route-a', 106034, ?)", now);
  const stored = () => [...sql.exec(
    "SELECT input_rejected_min AS n FROM routes WHERE route_id = 'route-a'")][0].n;
  const kept = await coordinator.unblockRoute("route-a", now);
  assert.equal(kept.cleared_input_rejected_min, null);
  assert.equal(stored(), 106034);
  const cleared = await coordinator.unblockRoute("route-a", now, { clearInputLimit: true });
  assert.equal(cleared.cleared_input_rejected_min, 106034);
  assert.equal(stored(), 0);
});

test("unblockRoute clears a wrongly spent daily count only when asked", async () => {
  const { coordinator, sql } = makeCoordinator();
  const now = Date.now();
  sql.exec("INSERT INTO routes (route_id, rpd_count, rpd_day_key) VALUES ('route-a', 500, '2026-12-28')");
  const stored = () => [...sql.exec("SELECT rpd_count AS n FROM routes WHERE route_id = 'route-a'")][0].n;
  const kept = await coordinator.unblockRoute("route-a", now);
  assert.equal(kept.cleared_rpd_count, null);
  assert.equal(stored(), 500);
  const cleared = await coordinator.unblockRoute("route-a", now, { clearDailyCount: true });
  assert.equal(cleared.cleared_rpd_count, 500);
  assert.equal(stored(), 0);
});

test("a queued job that no route will take is reported in the claim diagnostics", async () => {
  const { coordinator, sql } = makeCoordinator({ COUNTED_ADMISSION: "1" });
  const model = "gemini/gemini-flash-lite";
  const now = Date.now();
  coordinator._insertEstimate(`tokenizer-offset:${model}`, 0, 1,
    JSON.stringify({ samples: [[20_000, now]] }), now);
  await coordinator.enqueueBatch([
    makeJob("fits"),
    // Its own count indexes it; with the learned offset it is over every route's context window.
    makeJob("no-route", {
      input_token_estimate: 150_000,
      policy_json: JSON.stringify({
        allowed_models: [model],
        allow_paid: false,
        input_tokens_by_model: { [model]: 1_040_000 },
        input_token_count_source: "tokenizer-v1",
      }),
    }),
  ]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(plan.jobs.length, 1);
  const skipped = plan.claim_diagnostics.no_eligible_route;
  assert.equal(skipped.jobs, 1);
  assert.deepEqual(skipped.by_model, { "gemini/gemini-flash-lite": 1 });
  assert.equal(skipped.sample_job_ids.length, 1);
  const states = [...sql.exec("SELECT state FROM jobs ORDER BY state")].map((row) => row.state);
  assert.deepEqual(states, ["leased", "queued"]);
});

test("noRouteReport groups unroutable queued jobs with each route's reason", async () => {
  const { coordinator, sql } = makeCoordinator();
  const catalog = coordinator._dispatchLimits();
  await coordinator.enqueueBatch([makeJob("fits"), makeJob("too-big")]);
  sql.exec("UPDATE jobs SET input_token_estimate = 50000000 WHERE id = 'too-big'");
  const before = [...sql.exec("SELECT * FROM jobs ORDER BY id")];
  const report = await coordinator.noRouteReport(Date.now());
  assert.equal(report.queued_scanned, 2);
  assert.equal(report.groups.length, 1);
  const [group] = report.groups;
  assert.equal(group.jobs, 1);
  assert.deepEqual(group.sample_job_ids, ["too-big"]);
  assert.deepEqual(Object.keys(group.reasons), catalog.model_routes_map[group.models[0]]);
  assert.deepEqual([...sql.exec("SELECT * FROM jobs ORDER BY id")], before);
});

test("noRouteReport keeps jobs refused for different reasons apart", async () => {
  const { coordinator, sql } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("too-big"), makeJob("pinned-away")]);
  sql.exec("UPDATE jobs SET input_token_estimate = 50000000 WHERE id = 'too-big'");
  const row = [...sql.exec("SELECT policy_json FROM jobs WHERE id = 'pinned-away'")][0];
  sql.exec("UPDATE jobs SET policy_json = ? WHERE id = 'pinned-away'",
    JSON.stringify({ ...JSON.parse(row.policy_json), allowed_route_ids: [] }));
  const report = await coordinator.noRouteReport(Date.now());
  assert.equal(report.groups.length, 2);
  assert.notDeepEqual(report.groups[0].reasons, report.groups[1].reasons);
});

test("cloud batch jobs are not reported as having no route", async () => {
  const catalog = structuredClone(TEST_CATALOG);
  catalog.model_routes_map.batch = ["route-batch"];
  catalog.routes_by_id["route-batch"] = {
    provider: "cloud_run", dispatch_mode: "cloud_run_batch", free: false,
    input_context_limit: 64000, output_context_limit: 8000,
  };
  const { coordinator } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
  await coordinator.enqueueBatch([makeJob("batch-job", {
    policy_json: JSON.stringify({ allowed_models: ["batch"], allow_paid: true }),
  })]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.equal(plan.claim_diagnostics.no_eligible_route, undefined);
  assert.deepEqual((await coordinator.noRouteReport(Date.now())).groups, []);
});

test("COUNTED_ADMISSION off: counted job still uses the raw prompt cap (review/69 gate-off parity)", async () => {
  const { coordinator, sql } = makeCoordinator({ COUNTED_ADMISSION: "0" });
  const now = Date.now();
  sql.exec("INSERT INTO routes (route_id, prompt_cap_estimate, prompt_cap_at) VALUES ('route-a', 1000, ?)", now);
  await coordinator.enqueueBatch([makeJob("counted-gateoff", {
    input_token_estimate: 5000,
    policy_json: JSON.stringify({
      allowed_models: ["gemini/gemini-flash-lite"],
      allow_paid: false,
      input_tokens_by_model: { "gemini/gemini-flash-lite": 9000 },
      input_token_count_source: "tokenizer-v1",
    }),
  })]);
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.deepEqual(plan.jobs.map((job) => job.route_id), ["route-b"],
    "the capped route is passed over");
});

test("COUNTED_ADMISSION on: route_input_limit refusal learns the count itself (review/69)", async () => {
  const { coordinator, sql } = makeCoordinator({ COUNTED_ADMISSION: "1" });
  const now = Date.now();
  await coordinator.enqueueBatch([makeJob("rej-counted", {
    input_token_estimate: 100000,
    policy_json: JSON.stringify({
      allowed_models: ["gemini/gemini-flash-lite"],
      allow_paid: false,
      input_tokens_by_model: { "gemini/gemini-flash-lite": 150000 },
      input_token_count_source: "tokenizer-v1",
    }),
  })]);
  // Force-claim around the size gates by seeding a route whose ceilings admit it:
  // the TEST_CATALOG has no per-request ceiling on route-a/b, so use context via raw enqueue+claim.
  const plan = await coordinator.claimDispatchWindow(now, 25);
  assert.equal(plan.jobs.length, 1, "counted job within context must claim");
  assert.equal(plan.jobs[0].reserved_input_estimate, 150000,
    "executor-facing reserved size must be the count, not estimate x ratio");
  const job = plan.jobs[0];
  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [{
    job_id: job.id,
    lease_token: job.lease_token,
    attempt_id: "rej-a1",
    planned_at: job.not_before_at,
    actual_start_at: now,
    actual_end_at: now + 10,
    outcome: "terminal_error",
    failure_class: "route_input_limit",
    provider_status_code: 413,
    retryable: false,
  }]);
  const rows = [...sql.exec("SELECT input_rejected_min FROM routes WHERE route_id = ?", job.route_id)];
  assert.equal(rows[0].input_rejected_min, 150000,
    "refusal learning must record the counted size in provider tokens");
});

// A route whose burst (7000) is close to a packet's size, so the output reserve decides the fit.
const BURST_CATALOG = {
  model_aliases: {},
  model_routes_map: { "vendor/burst-model": ["burst-route"] },
  routes_by_id: {
    "burst-route": {
      provider: "gemini", upstream_model: "burst-model", rpm: 30, rpd: 1000, tpm: 6300,
      burst_tokens: 7000, hard_input_ceiling: 7000, input_token_ratio: 1, free: true,
      input_context_limit: 131072, output_context_limit: 16384,
    },
  },
};

function burstCoordinator({ forecast }) {
  const made = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: BURST_CATALOG });
  if (forecast) {
    made.sql.exec(
      `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
       VALUES ('pool:vendor/burst-model:tags', 0, 64, ?, 0)`,
      JSON.stringify({ r: Array(64).fill(1.0), o: Array(64).fill(forecast) })
    );
  }
  return made;
}

const burstJob = (id, input) => makeJob(id, {
  policy_json: JSON.stringify({ allowed_models: ["vendor/burst-model"], allow_paid: false }),
  input_token_estimate: input,
  max_output_token_estimate: 2048,
});

test("eligibility reserves the measured output forecast, as pacing does, not max_tokens", async () => {
  // 5500 + 2048 is over the 7000 burst; 5500 plus the forecast is under it.
  const { coordinator } = burstCoordinator({ forecast: 200 });
  await coordinator.enqueueBatch([burstJob("fits", 5500)]);
  assert.deepEqual((await coordinator.noRouteReport(Date.now())).groups, []);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  assert.deepEqual(plan.jobs.map((job) => job.id), ["fits"]);
});

test("without measured outputs eligibility still reserves max_tokens", async () => {
  const { coordinator } = burstCoordinator({ forecast: null });
  await coordinator.enqueueBatch([burstJob("unmeasured", 5500)]);
  const report = await coordinator.noRouteReport(Date.now());
  assert.equal(report.groups[0].reasons["burst-route"], "reservation_over_burst");
});

test("a job over the burst even with the forecast is failed, not left queued", async () => {
  const { coordinator, sql } = burstCoordinator({ forecast: 1200 });
  await coordinator.enqueueBatch([burstJob("too-big", 6100)]);
  await coordinator.claimDispatchWindow(Date.now(), 30);
  const [row] = [...sql.exec("SELECT state, terminal_reason FROM jobs WHERE id = 'too-big'")];
  assert.deepEqual({ ...row }, { state: "failed", terminal_reason: "unadmissible" });
});

// A per_model job that names fallbacks: the first model's route is the only one of its own.
const FALLBACK_CATALOG = {
  model_aliases: {},
  model_routes_map: { "vendor/first": ["first-route"], "vendor/other": ["other-route"] },
  routes_by_id: Object.fromEntries(["first", "other"].map((name) => [`${name}-route`, {
    provider: "gemini", upstream_model: name, rpm: 30, rpd: name === "first" ? 100 : 10000,
    free: true, input_context_limit: 131072, output_context_limit: 16384,
  }])),
};

function fallbackCoordinator(shape = "per_model") {
  return makeCoordinator({
    DISPATCH_LIMITS_OVERRIDE: FALLBACK_CATALOG,
    INGRESS_PURPOSE_RESERVATIONS: JSON.stringify({
      titles: { reserved_write_units: 0, daily_write_units: 1000000, dispatch_shape: shape },
    }),
  });
}

const fallbackJob = (id) => makeJob(id, {
  policy_json: JSON.stringify({
    allowed_models: ["vendor/first", "vendor/other"], allow_paid: false, purpose: "titles",
  }),
});

async function claimedRoute(coordinator, health) {
  const sql = coordinator._getSql();
  await coordinator.enqueueBatch([fallbackJob("f1")]);
  if (health) {
    sql.exec("UPDATE scheduler SET route_health_json = ? WHERE id = 1",
      JSON.stringify({ "first-route": health }));
  }
  const plan = await coordinator.claimDispatchWindow(Date.now(), 30);
  return plan.jobs.map((job) => job.route_id);
}

test("a per_model job stays on its first model while that model is healthy", async () => {
  const { coordinator } = fallbackCoordinator();
  assert.deepEqual(await claimedRoute(coordinator), ["first-route"]);
});

test("a per_model job moves to its fallback while the first model's route cools", async () => {
  const { coordinator } = fallbackCoordinator();
  const cooling = { rung: 1, class: "timeout", until: Date.now() + 600000, timeout: 3, capacity: 0, defect: 0 };
  assert.deepEqual(await claimedRoute(coordinator, cooling), ["other-route"]);
});

test("the first model takes the job back once its cooldown has passed", async () => {
  const { coordinator } = fallbackCoordinator();
  const probe = { rung: 1, class: "timeout", until: Date.now() - 1000, timeout: 3, capacity: 0, defect: 0 };
  assert.deepEqual(await claimedRoute(coordinator, probe), ["first-route"]);
});

test("a per_model job moves to its fallback when the provider says the first model is gone", async () => {
  const { coordinator } = fallbackCoordinator();
  const now = Date.now();
  coordinator._getOrCreateRouteLedger("first-route", now, FALLBACK_CATALOG.routes_by_id["first-route"]);
  coordinator._getSql().exec(
    "UPDATE routes SET blocked_until = ?, last_provider_status = 404 WHERE route_id = ?",
    now + 600000, "first-route",
  );
  assert.deepEqual(await claimedRoute(coordinator), ["other-route"]);
});

test("a job fails only after every eligible route has had its turn, per failure class", async () => {
  const catalog = structuredClone(TEST_CATALOG);
  catalog.model_routes_map["gemini/gemini-flash-lite"] = ["route-a", "route-b"];
  for (const [failure, status, perRoute, reason] of [
    ["request_defect", 400, 1, "provider_request_defect"],
    ["structured_output_empty", 200, 1, "split_required"],
    ["output_budget_exhausted", 200, 1, "split_required"],
    ["content_policy_violation", 400, 1, "content_policy_violation"],
    ["server_error", 500, 3, "provider_server_error"],
  ]) {
    const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: catalog });
    await coordinator.enqueueBatch([makeJob("every-route")]);
    const used = {};
    let now = Date.now();
    for (let call = 0; call < perRoute * 2; call += 1) {
      assert.equal(sql.exec("SELECT state FROM jobs")[0].state, "queued", `${failure} ${call}`);
      now += 4_000_000;
      const plan = await coordinator.claimDispatchWindow(now, 25);
      used[plan.jobs[0].route_id] = (used[plan.jobs[0].route_id] || 0) + 1;
      await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
        quotaResult(plan.jobs[0], {
          outcome: "retryable_error", provider_status_code: status, failure_class: failure,
          actual_start_at: now, actual_end_at: now + 10,
        }),
      ]);
    }
    assert.deepEqual(used, { "route-a": perRoute, "route-b": perRoute }, failure);
    const [row] = [...sql.exec("SELECT state, terminal_reason FROM jobs")];
    assert.deepEqual([row.state, row.terminal_reason], ["failed", reason], failure);
  }
});

test("provider waits never use a route's turn", async () => {
  for (const [failure, status] of [
    ["upstream_capacity", 503], ["gateway_limit", 429], ["route_unavailable", 410],
    ["own_rpm", 429], ["payment_required", 402],
  ]) {
    const { coordinator, sql } = makeCoordinator();
    await coordinator.enqueueBatch([makeJob("waits")]);
    sql.exec("UPDATE jobs SET transient_retry_count = 50");
    const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
    await coordinator.completeBatch(plan.bundle_id, plan.execution_token, [
      quotaResult(plan.jobs[0], {
        outcome: "retryable_error", provider_status_code: status, failure_class: failure,
      }),
    ]);
    const [row] = [...sql.exec("SELECT state, route_turns, size_excluded_routes FROM jobs")];
    assert.deepEqual([row.state, row.size_excluded_routes], ["queued", null], failure);
    assert.deepEqual(turnedRouteIds(row), new Set(), failure);
  }
});

test("a capacity refusal is a route's first try, so the timed-out sibling gets its second", () => {
  const job = makeJob("tried", {
    response_timeout_routes: JSON.stringify({ "route-a": 1 }),
    route_turns: JSON.stringify({ "route-b": { tried: 1 } }),
  });
  assert.deepEqual(routesEligibleFor(job, TEST_CATALOG).map((route) => route.route_id),
    ["route-a", "route-b"]);
});

test("an admits-on-estimate route reserves chars/4 and takes one request up to its burst", async () => {
  const { coordinator, sql } = makeCoordinator({ DISPATCH_LIMITS_OVERRIDE: {
    model_aliases: {}, model_routes_map: { "acme/decide": ["decide-a"] },
    routes_by_id: { "decide-a": {
      model: "acme/decide", provider: "acme", upstream_model: "decide", free: true, rpm: 200,
      tpm: 45000, burst_tokens: 49000, hard_input_ceiling: 49000, admits_on_estimate: true,
      quota_accounting: "rolling", input_context_limit: 262144, output_context_limit: 1,
      input_token_ratio: 0.8,
    } },
  } });
  await coordinator.enqueueBatch([makeJob("big", {
    input_token_estimate: 47000, max_output_token_estimate: 1,
    policy_json: JSON.stringify({ allowed_models: ["acme/decide"],
      input_tokens_by_model: { "acme/decide": 30000 } }),
  })]);
  const plan = await coordinator.claimDispatchWindow(Date.now(), 25);
  assert.deepEqual(plan.jobs.map((job) => job.id), ["big"]);
  const [row] = [...sql.exec("SELECT token_reservation FROM jobs WHERE id = 'big'")];
  assert.equal(row.token_reservation, 47001);
});

test("stats reuses the per-lane pending breakdown for ten minutes and keeps the total current", async (t) => {
  pinNoon(t);
  const { coordinator } = makeCoordinator();
  await coordinator.enqueueBatch([makeJob("j1")]);
  const start = Date.now();
  const pendingOf = (stats) => stats.ingress.by_purpose.reduce((sum, lane) => sum + lane.pending, 0);
  assert.equal(pendingOf(await coordinator.stats(start)), 1);
  await coordinator.enqueueBatch([makeJob("j2")]);
  const cached = await coordinator.stats(start + 60_000);
  assert.equal(pendingOf(cached), 1);
  assert.equal(cached.jobs.by_state.queued, 2);
  assert.equal(pendingOf(await coordinator.stats(start + 600_000)), 2);
  // A counter repair drops the cache instead of being read as a change in the queue.
  coordinator.ctx.storage.sql.exec("UPDATE scheduler SET queued_job_count = 10 WHERE id = 1");
  assert.equal((await coordinator.stats(start + 1_200_000)).jobs.by_state.queued, 2);
  await coordinator.recountQueuedJobs();
  assert.equal((await coordinator.stats(start + 1_260_000)).jobs.by_state.queued, 2);
});
