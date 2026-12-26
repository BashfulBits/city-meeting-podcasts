import test from "node:test";
import assert from "node:assert/strict";
import { LLMSchedulerDO } from "../src/coordinator.js";
import {
  createRecordingSqlStorage,
  estimateRowsRead,
  GROWABLE_TABLES,
  withTestReservations,
} from "./helpers.js";

/**
 * Guards against the bug class behind the 2026-08-27 Durable Objects free-tier overage: a
 * statement whose cost scales with how much history the DO has accumulated rather than with how
 * much work the tick actually does. There, `bundles` had no index on `state`, so two statements
 * in every cron tick full-scanned it, and nothing ever deleted from it -- 6,400 of a tick's
 * 6,424 rows read at 3,200 accumulated bundles.
 *
 * Two invariants apply to every recurring coordinator RPC rather than to a hand-picked query
 * list, so a NEW automated method with the same defect is caught without anyone remembering to
 * add a case here. The explicitly manual `detailedStats` path is excluded: it is never a
 * workflow dependency and intentionally trades reads for an operator's one-off diagnosis.
 *
 *   1. No statement may SCAN a growable table (jobs/job_models).
 *      `routes` and `scheduler` are exempt: both are bounded by static config, not by traffic.
 *
 *   2. Scale invariance -- the same operations against 10x the accumulated history must read
 *      about the same number of rows. This is the stronger check, because it does not depend on
 *      anyone predicting which query shape goes wrong: anything O(history) fails it.
 */

const CATALOG = {
  model_aliases: {},
  model_routes_map: { "gemini/gemini-flash-lite": ["route-a"], "mistral/mistral-small": ["route-c"] },
  routes_by_id: {
    "route-a": { provider: "gemini", upstream_model: "g", rpm: 15, rpd: 500, tpm: 250000, free: true,
      input_context_limit: 1048576, output_context_limit: 65536 },
    "route-c": { provider: "mistral", upstream_model: "m", rpm: 60, rpd: 10000, tpm: 500000, free: true,
      input_context_limit: 32000, output_context_limit: 8000 },
  },
};

/**
 * A DO carrying `history` worth of accumulated state, plus a fixed-size live working set. Only
 * the history varies between scales -- the actionable work does not -- so any growth in rows read
 * is unambiguously history-driven.
 *
 * History spans every table that grows in production, not just the terminal ones: an undrained
 * queued backlog grows `jobs` AND `job_models`, so the candidate-lookup path is covered too.
 *
 * `queuedBacklog` lets a test hold the live queue fixed while retained history scales. `/v2/stats`
 * reports pending from the queued rows (a covering partial-index scan, bounded by the queue caps),
 * so it is the one operation whose read count follows queue depth; every other statement, and
 * stats' own cost above the live queue, must stay independent of accumulated history.
 */
function seed(history, { liveQueued = 6, queuedBacklog = null } = {}) {
  const backlog = queuedBacklog ?? history;
  const { storage, db, recorder } = createRecordingSqlStorage();
  const env = {
    MAX_JOBS_PER_UTC_DAY: "100000",
    MAX_BUNDLE_JOBS: "4",
    MAX_JOBS_PER_ROUTE_PER_BUNDLE: "4",
    MAX_CONCURRENT_ROUTE_LANES: "5",
    MAX_ACTIVE_BUNDLES: "2",
    MAX_IN_FLIGHT_LLM_CALLS: "8",
    LEASE_DURATION_SECONDS: "840",
    ESTIMATED_CALL_DURATION_CEILING_SECONDS: "5",
    // Retention off: this test is about read cost at a given table size, and letting the prune
    // delete the very history being measured would mask a regression.
    MAX_BUNDLE_PRUNE_PER_TICK: "0",
    MAX_ATTEMPT_PRUNE_PER_TICK: "0",
    DISPATCH_LIMITS_OVERRIDE: CATALOG,
  };
  const coordinator = new LLMSchedulerDO({ storage }, withTestReservations(env));
  const now = Date.now();
  const old = now - 90 * 86_400_000;

  db.exec("BEGIN");
  // Column-explicit on purpose: a positional INSERT here breaks every time the jobs table gains
  // a column, which says nothing about the rows-read behaviour this file exists to pin.
  const JOB_COLUMNS = [
    "id", "idempotency_key", "request_digest", "provider_idempotency_key", "state", "priority",
    "policy_json", "prompt_family", "input_token_estimate", "max_output_token_estimate",
    "payload_key", "result_key", "lease_token", "lease_route_id", "lease_expires_at",
    "bundle_id", "attempts", "transient_retry_count", "queue_models", "created_at", "updated_at",
  ];
  const insJob = db.prepare(
    `INSERT INTO jobs (${JOB_COLUMNS.join(",")}) VALUES (${JOB_COLUMNS.map(() => "?").join(",")})`
  );
  const policy = JSON.stringify({ allowed_models: ["gemini/gemini-flash-lite"], allow_paid: false });
  // Every queued job records the job_models keys it is indexed under (2026-10-07); job_models
  // has no job_id index, so unindexing seeks these primary keys.
  const queueModels = JSON.stringify(["gemini/gemini-flash-lite"]);
  const insJobModel = db.prepare("INSERT INTO job_models VALUES (?,?,?,?)");
  for (let i = 0; i < history; i++) {
    insJob.run(`h${i}`, `kh${i}`, "d", null, "completed", 1, policy, "tags", 500, 200,
      `payloads/h${i}.json`, `results/h${i}.json`, null, null, null, null, 1, 0, null, old, old);
    // An undrained queued backlog: grows both `jobs` and its `job_models` work index, which is
    // what the per-model candidate lookup walks.
    if (i < backlog) {
      insJob.run(`bk${i}`, `kbk${i}`, "d", null, "queued", 1, policy, "tags", 500, 200,
        `payloads/bk${i}.json`, null, null, null, null, null, 0, 0, queueModels, old + i, old + i);
      insJobModel.run(`bk${i}`, "gemini/gemini-flash-lite", 1, old + i);
    }
    // An acked-but-not-yet-purged backlog (18k rows in production on 2026-09-24): statements
    // that look jobs up by id and also filter on state must not walk this by the state index.
    insJob.run(`pp${i}`, `kpp${i}`, "d", null, "purge_pending", 1, policy, "tags", 500, 200,
      `payloads/pp${i}.json`, `results/pp${i}.json`, null, null, null, null, 1, 0, null, old, now);
  }
  db.exec("COMMIT");
  // Seed uses raw SQL to create historical rows, so it deliberately bypasses the production
  // queued-count triggers. Mirror the completed one-time migration before measuring recurring
  // operations; an O(history) migration must never be confused with per-RPC telemetry cost.
  db.prepare(
    "UPDATE scheduler SET queued_job_count = ?, queued_job_count_initialized = 1 WHERE id = 1"
  ).run(backlog);

  // Live working set, identical at every scale.
  const jobs = Array.from({ length: liveQueued }, (_, i) => ({
    id: `live-${i}`, idempotency_key: `klive-${i}`, request_digest: `d${i}`, policy_json: policy,
    prompt_family: "tags", input_token_estimate: 500, max_output_token_estimate: 200,
    payload_key: `payloads/live-${i}.json`,
  }));
  return { coordinator, db, recorder, env, now, jobs };
}

/** Run the full RPC surface once, returning per-operation rows read and every statement seen. */
async function exerciseAll(fixture) {
  const { coordinator, db, recorder, now, jobs } = fixture;
  const perOp = {};
  const all = [];

  const run = async (label, fn) => {
    recorder.reset();
    const value = await fn();
    const statements = recorder.statements.slice();
    perOp[label] = statements.reduce((sum, s) => sum + estimateRowsRead(db, s), 0);
    all.push(...statements);
    return value;
  };

  recorder.start();
  await run("enqueueBatch", () => coordinator.enqueueBatch(jobs));
  await run("stats", () => coordinator.stats(now));
  // Categorized health view: bounded like stats() + route inventory + today's failure cells.
  await run("healthStats", () => coordinator.healthStats(now, 100));
  // The cheap route view that replaced polling the detailed snapshot (2026-10-13 read-quota outage).
  await run("routeInventoryStats", () => coordinator.routeInventoryStats(now, 100));
  await run("rateFailureStats", () => coordinator.rateFailureStats(now));
  const plan = await run("claimDispatchWindow", () => coordinator.claimDispatchWindow(now, 25));
  const claimed = plan.jobs[0];
  await run("pollBatch", () => coordinator.pollBatch(jobs.map((j) => j.id)));
  await run("authorizeRetry", () =>
    coordinator.authorizeRetry(claimed.id, claimed.lease_token, "att-1", now));
  await run("completeBatch", () =>
    coordinator.completeBatch(plan.bundle_id, plan.execution_token,
      plan.jobs.map((job, i) => ({
        job_id: job.id, lease_token: job.lease_token, attempt_id: `done-${i}`,
        planned_at: job.not_before_at, actual_start_at: now, actual_end_at: now,
        observed_input_tokens: 500, observed_output_tokens: 100, outcome: "success",
        provider_status_code: 200, result_key: `results/${job.id}.json`,
      }))));
  await run("ackResults", () => coordinator.ackResults([plan.jobs[0].id, "nope"]));
  await run("retireConsumed", () =>
    coordinator.retireConsumed(plan.jobs.slice(1).map((job) => ({
      id: job.id, result_key: `results/${job.id}.json`,
    }))));
  await run("resolveUnknownBatch", () => coordinator.resolveUnknownBatch(["att-1", "nope"]));
  await run("confirmNeverAccepted", () => coordinator.confirmNeverAccepted(["live-0", "nope"]));
  await run("terminalFeed", () => coordinator.terminalFeed({ updated_at: 0, id: "" }, 20));
  const purge = await run("purgePendingBatch", () => coordinator.purgePendingBatch(20));
  await run("confirmPurge", () => coordinator.confirmPurge(purge.jobs.map((j) => j.id)));
  await run("pruneTerminalRecords", async () => coordinator._pruneTerminalRecords(now));

  return { perOp, all, total: Object.values(perOp).reduce((a, b) => a + b, 0) };
}

test("no coordinator statement ever full-scans a table that grows with traffic", async () => {
  const fixture = seed(400);
  const { all } = await exerciseAll(fixture);
  assert.ok(all.length > 30, "expected the RPC surface to issue a meaningful number of statements");

  const offenders = [];
  const tempSorts = [];
  for (const statement of all) {
    let plan;
    try {
      plan = fixture.db.prepare(`EXPLAIN QUERY PLAN ${statement.query}`).all(...statement.params);
    } catch {
      continue;
    }
    for (const { detail } of plan) {
      const scan = detail.match(/^SCAN (\w+)/);
      if (scan && GROWABLE_TABLES.includes(scan[1])) {
        offenders.push(`${detail}  <-  ${statement.query.slice(0, 110)}`);
      }
      if (
        detail.includes("USE TEMP B-TREE FOR ORDER BY") &&
        GROWABLE_TABLES.some((table) => statement.query.includes(` ${table}`))
      ) {
        tempSorts.push(`${detail}  <-  ${statement.query.slice(0, 110)}`);
      }
    }
  }
  assert.deepEqual(
    offenders,
    [],
    "a statement full-scans a growable table; add an index or bound the predicate:\n" +
      offenders.join("\n")
  );
  assert.deepEqual(
    tempSorts,
    [],
    "a statement temp-sorts a growable table; split multi-state queries or add an ordered index:\n" +
      tempSorts.join("\n")
  );
});

test("rows read per operation does not grow with accumulated history", async () => {
  // Same live queue at both scales: stats reports pending from the queued rows, and that cost is
  // pinned separately below rather than being allowed to mask an O(history) regression.
  const small = await exerciseAll(seed(200, { queuedBacklog: 200 }));
  const large = await exerciseAll(seed(2000, { queuedBacklog: 200 })); // 10x the history

  const regressions = [];
  for (const [op, smallRows] of Object.entries(small.perOp)) {
    const largeRows = large.perOp[op];
    // Allow a small absolute slack for incidental variation, but nothing proportional to the
    // 10x history growth: an O(history) statement blows past this immediately.
    if (largeRows > smallRows + 20) {
      regressions.push(`${op}: ${smallRows} rows at 200 history -> ${largeRows} at 2000`);
    }
  }
  assert.deepEqual(
    regressions,
    [],
    "rows read scaled with accumulated history (the 2026-08-27 overage shape):\n" +
      regressions.join("\n")
  );

  // Whole-surface guard too, so cost cannot be shuffled between operations.
  assert.ok(
    large.total <= small.total + 40,
    `total rows read scaled with history: ${small.total} -> ${large.total}`
  );
});

test("stats reads follow live queue depth, not retained history", async () => {
  // 2,000 retained rows but only 20 queued backlog (+ 6 live jobs).
  const shallow = await exerciseAll(seed(2000, { queuedBacklog: 20 }));
  // 200 retained rows, 200 queued backlog (+ 6 live jobs).
  const deeper = await exerciseAll(seed(200, { queuedBacklog: 200 }));

  assert.ok(
    shallow.perOp.stats < 120,
    `stats read scaled with retained history instead of the queue: ${shallow.perOp.stats}`
  );
  assert.ok(
    deeper.perOp.stats >= 200,
    `stats did not read the queued rows: ${deeper.perOp.stats}`
  );
});

test("bounded stats preserves the trigger-maintained queue count through a claim", async () => {
  const { coordinator, now, jobs } = seed(200);
  await coordinator.enqueueBatch(jobs);
  const beforeClaim = await coordinator.stats(now);
  assert.equal(beforeClaim.jobs.by_state.queued, 206);

  const plan = await coordinator.claimDispatchWindow(now, 25);
  const afterClaim = await coordinator.stats(now);
  assert.equal(afterClaim.jobs.by_state.queued, 206 - plan.jobs.length);
});

test("route_failures queries use index and catch unindexed scan regression", async () => {
  // Test both scales: 20 rows (small) vs 200 rows (10x history)
  for (const scale of [20, 200]) {
    const { storage, db } = createRecordingSqlStorage();
    const coordinator = new LLMSchedulerDO({ storage }, withTestReservations());
    const now = Date.now();

    db.exec("BEGIN");
    for (let i = 0; i < scale; i++) {
      const day = new Date(now - i * 86_400_000).toISOString().slice(0, 10);
      db.prepare(
        `INSERT INTO route_failures (
           utc_day, route_id, failure_class, count, last_status, last_seen_at
         ) VALUES (?, 'route-a', 'own_rpm', 1, 429, ?)`
      ).run(day, now - i * 86_400_000);
    }
    db.exec("COMMIT");

    // 1. stats() query plan check: must use the primary key index
    const today = new Date(now).toISOString().slice(0, 10);
    const statsQuery =
      "SELECT utc_day, route_id, failure_class, count, last_status, last_seen_at" +
      " FROM route_failures WHERE utc_day = ? ORDER BY count DESC LIMIT 20";
    const statsPlan = db.prepare(`EXPLAIN QUERY PLAN ${statsQuery}`).all(today);
    assert.ok(
      !statsPlan.some((r) => r.detail.includes("SCAN route_failures")),
      `stats query plan scanned route_failures at scale ${scale}`
    );
    assert.ok(
      statsPlan.some(
        (r) =>
          r.detail.includes("SEARCH route_failures USING INDEX") ||
          r.detail.includes("SEARCH route_failures USING COVERING INDEX")
      ),
      `expected indexed search for stats query at scale ${scale}`
    );

    // 2. prune query plan check: must use the primary key index
    const pruneQuery =
      "SELECT utc_day, route_id, failure_class FROM route_failures" +
      " WHERE utc_day < ? ORDER BY utc_day ASC LIMIT 10";
    const prunePlan = db.prepare(`EXPLAIN QUERY PLAN ${pruneQuery}`).all(today);
    assert.ok(
      !prunePlan.some((r) => r.detail.includes("SCAN route_failures")),
      `prune query plan scanned route_failures at scale ${scale}`
    );
    assert.ok(
      prunePlan.some(
        (r) =>
          r.detail.includes("SEARCH route_failures USING INDEX") ||
          r.detail.includes("SEARCH route_failures USING COVERING INDEX")
      ),
      `expected indexed search for prune query at scale ${scale}`
    );
  }

  // 3. Deliberate mutation: recreate table without PRIMARY KEY.
  // Proves that the test is sensitive and catches an unindexed SCAN regression.
  const { db } = createRecordingSqlStorage();
  db.exec(`
    CREATE TABLE unindexed_route_failures (
      utc_day       TEXT    NOT NULL,
      route_id      TEXT    NOT NULL,
      failure_class TEXT    NOT NULL,
      count         INTEGER NOT NULL DEFAULT 0,
      last_status   INTEGER,
      last_seen_at  INTEGER NOT NULL
    );
  `);
  const mutatedPlan = db.prepare(
    "EXPLAIN QUERY PLAN SELECT utc_day, route_id, failure_class, count, last_status, last_seen_at" +
      " FROM unindexed_route_failures WHERE utc_day = ? ORDER BY count DESC LIMIT 20"
  ).all("2026-09-09");
  const hasScan = mutatedPlan.some((r) => r.detail.includes("SCAN unindexed_route_failures"));
  assert.ok(
    hasScan,
    "mutation test failed: removing PRIMARY KEY should have resulted in SCAN"
  );
});


test("counter-only telemetry remains bounded as retired route and daily history grows", async () => {
  const costs = [];
  for (const history of [100, 1000]) {
    const f = seed(history);
    const day = new Date(f.now).toISOString().slice(0, 10);
    const insert = f.db.prepare(
      "INSERT INTO route_failures (utc_day, route_id, failure_class, count, last_status, last_seen_at) VALUES (?,?,?,?,?,?)"
    );
    for (let i = 0; i < history; i++) {
      insert.run(day, `retired-${i}`, "own_rpm", 3, 429, f.now);
      insert.run("2020-01-01", `retired-${i}`, "own_tpm", 3, 429, f.now);
    }
    insert.run(day, "route-a", "own_rpm", 3, 429, f.now);
    f.recorder.reset();
    f.recorder.start();
    const result = await f.coordinator.rateFailureStats(f.now);
    assert.equal(result.route_failures.length, 1);
    const statements = f.recorder.statements.filter(s => /FROM route_failures/.test(s.query));
    assert.equal(statements.length, 6);
    for (const statement of statements) {
      const plan = f.db.prepare(`EXPLAIN QUERY PLAN ${statement.query}`).all(...statement.params);
      assert.ok(!plan.some(row => /SCAN route_failures/.test(row.detail)));
    }
    costs.push(statements.reduce((sum, s) => sum + estimateRowsRead(f.db, s), 0));
  }
  assert.equal(costs[0], costs[1]);
});
