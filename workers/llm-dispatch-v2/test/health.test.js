import assert from "node:assert/strict";
import test from "node:test";

import { LLMSchedulerDO } from "../src/coordinator.js";
import { nextZonedMidnightMs, zonedDateKey } from "../src/pacing.js";
import { finalizeHealthReport } from "../src/health.js";
import { createMockSqlStorage, insertActiveBundle, withTestReservations } from "./helpers.js";

const NOW = Date.UTC(2026, 11, 24, 12, 0, 0);
const TODAY = new Date(NOW).toISOString().slice(0, 10);
const BASE_ROUTE = {
  free: true, rpm: 60, rpd: 100, tpm: 100000,
  input_context_limit: 10000, output_context_limit: 2000,
};

function makeCatalog(routes, providers = {}) {
  const routesById = {};
  const modelRoutes = {};
  for (const [routeId, route] of Object.entries(routes)) {
    routesById[routeId] = { ...BASE_ROUTE, ...route, provider: route.provider || "pa" };
    modelRoutes[route.model || `model/${routeId}`] ||= [];
    modelRoutes[route.model || `model/${routeId}`].push(routeId);
  }
  return { providers, model_aliases: {}, model_routes_map: modelRoutes, routes_by_id: routesById };
}

function makeCoordinator(catalog, envOverrides = {}) {
  const { sql, storage } = createMockSqlStorage();
  const env = {
    MAX_JOBS_PER_UTC_DAY: "100",
    DISPATCH_LIMITS_OVERRIDE: catalog,
    ...envOverrides,
  };
  return { coordinator: new LLMSchedulerDO({ storage }, withTestReservations(env)), sql };
}

function job(id, model) {
  return {
    id,
    idempotency_key: `key-${id}`,
    request_digest: `digest-${id}`,
    policy_json: JSON.stringify({ allowed_models: [model], allow_paid: false }),
    prompt_family: "tags",
    input_token_estimate: 500,
    max_output_token_estimate: 200,
    payload_key: `payloads/${id}.json`,
  };
}

test("health report is healthy for a configured route and never touches detailedStats", async () => {
  const catalog = makeCatalog(
    { "r-one": { model: "model/one", provider: "pa" } },
    { pa: { accounts: [{ id: "default", api_key_env: "PA_KEY" }] } }
  );
  const { coordinator } = makeCoordinator(catalog, { PA_KEY: "secret" });
  coordinator.detailedStats = () => { throw new Error("detailedStats must not be called"); };
  coordinator.detailedStatsGuarded = () => { throw new Error("detailedStatsGuarded must not be called"); };

  const report = await coordinator.healthStats(NOW, 100);
  assert.equal(report.health_version, 1);
  assert.equal(report.status, "healthy");
  assert.deepEqual(report.findings, []);
  assert.equal(report.queued.total, 0);
  assert.equal(report.queued.oldest_age_ms, null);
  assert.equal(report.routes.counts.total, 1);
  assert.equal(report.routes.counts.healthy, 1);
  assert.equal(report.routes.healthy[0].route_id, "r-one");
  assert.equal(report.routes.healthy[0].capacity, 1);
  assert.equal(report.routes.healthy[0].credential_ok, true);
  assert.equal(report.ingress.open, true);
  assert.equal(report.failures_today.rows.length, 0);
});

test("health report categorizes backoff, exhausted, paused, half-open and misconfigured routes", async () => {
  const catalog = makeCatalog(
    {
      healthy: { model: "m/healthy", provider: "pa" },
      blocked: { model: "m/blocked", provider: "pb" },
      buffer: { model: "m/buffer", provider: "pc" },
      exhausted: { model: "m/exhausted", provider: "pd", rpd: 10 },
      paused: { model: "m/paused", provider: "pe" },
      stood: { model: "m/stood", provider: "pf", rpd: 0 },
      missing: { model: "m/missing", provider: "pm" },
      half: { model: "m/half", provider: "pg" },
    },
    {
      pa: { accounts: [{ id: "default", api_key_env: "PA_KEY" }] },
      pm: { accounts: [{ id: "default", api_key_env: "MISSING_KEY" }] },
    }
  );
  const { coordinator, sql } = makeCoordinator(catalog, { PA_KEY: "secret" });

  sql.exec(
    "INSERT INTO routes (route_id, blocked_until, last_provider_status) VALUES ('blocked', ?, 410)",
    NOW + 60_000
  );
  sql.exec(
    "INSERT INTO routes (route_id, buffer_seconds, buffer_updated_at) VALUES ('buffer', 60, ?)",
    NOW
  );
  sql.exec(
    "INSERT INTO routes (route_id, rpd_count, rpd_day_key) VALUES ('exhausted', 10, ?)", TODAY
  );
  sql.exec(
    "UPDATE scheduler SET route_health_json = ? WHERE id = 1",
    JSON.stringify({
      half: { timeout: 1, capacity: 0, defect: 0, rung: 1, until: NOW - 1000, class: "timeout" },
    })
  );
  await coordinator.pauseDispatch({ scope: "route", target: "paused", seconds: 600 }, NOW);

  const report = await coordinator.healthStats(NOW, 100);
  assert.equal(report.routes.counts.total, 8);
  assert.equal(report.routes.counts.healthy, 1);
  assert.equal(report.routes.counts.backoff, 2);
  assert.equal(report.routes.counts.exhausted, 1);
  assert.equal(report.routes.counts.paused, 1);
  assert.equal(report.routes.counts.stood_down, 1);
  assert.equal(report.routes.counts.misconfigured, 1);
  assert.equal(report.routes.counts.half_open, 1);

  const byId = (list) => Object.fromEntries(list.map((entry) => [entry.route_id, entry]));
  const backoff = byId(report.routes.backoff);
  assert.equal(backoff.blocked.reason, "route_gone");
  assert.equal(backoff.blocked.blocked_remaining_seconds, 60);
  assert.equal(backoff.buffer.reason, "rate_limit_buffer");
  assert.equal(byId(report.routes.exhausted).exhausted.reason, "rpd_exhausted");
  assert.ok(byId(report.routes.exhausted).exhausted.resets_at > NOW);
  assert.equal(byId(report.routes.paused).paused.reason, "dispatch_pause_route");
  assert.equal(byId(report.routes.stood_down).stood.reason, "route_paused_config");
  assert.equal(byId(report.routes.misconfigured).missing.reason, "missing_api_key");
  assert.equal(byId(report.routes.half_open).half.reason, "health_ladder_half_open");
  assert.equal(byId(report.routes.healthy).healthy.reason, null);

  const codes = report.findings.map((finding) => finding.code);
  assert.ok(codes.includes("missing_api_keys"));
  assert.ok(codes.includes("routes_paused_by_operator"));
  assert.ok(codes.includes("route_cooldown_route_gone"));
  assert.ok(codes.includes("routes_degraded"));
  assert.equal(report.status, "critical");

  const missing = report.findings.find((finding) => finding.code === "missing_api_keys");
  assert.equal(missing.severity, "error");
  assert.deepEqual(missing.evidence.misconfigured_routes, ["missing"]);
  assert.equal(missing.evidence.accounts[0].api_key_env, "MISSING_KEY");
  assert.match(missing.actions[0].description, /`MISSING_KEY`/);
  const paused = report.findings.find((finding) => finding.code === "routes_paused_by_operator");
  assert.match(paused.actions[0].verify, /scope=route&target=paused/);
  const blocked = report.findings.find((finding) => finding.code === "route_cooldown_route_gone");
  const unblock = blocked.actions.find((item) => item.request?.path === "/v2/routes:unblock");
  assert.deepEqual(unblock.request.body, {
    route_id: "blocked", confirm: "unblock-blocked",
  });
});

test("health report ages queued jobs, surfaces empty claims, failures and expired bundles", async () => {
  const catalog = makeCatalog({ "r-one": { model: "model/one", provider: "pa" } });
  const { coordinator, sql } = makeCoordinator(catalog);
  await coordinator.enqueueBatch([
    job("j1", "model/one"), job("j2", "model/one"),
    { ...job("j3", "model/one"), purpose: "r6-moments" },
  ]);
  const older = NOW - 45 * 60_000;
  sql.exec("UPDATE jobs SET created_at = ? WHERE id = 'j1'", older);
  sql.exec("UPDATE jobs SET created_at = ? WHERE id = 'j2'", older + 60_000);
  sql.exec("UPDATE jobs SET created_at = ? WHERE id = 'j3'", NOW - 5 * 60_000);
  const diagnostics = {
    at: NOW - 60_000,
    rejections: { route_capacity: 4 },
    candidate_frontiers: { "model/one": { priority: 1, created_at: older, job_id: "j1" } },
    routes: {
      route_concurrency: {},
      provider_concurrency: {},
      route_capacity: { "r-one": { gates: { "wait:requests_per_day": 1 }, max_wait_ms: 3600000 } },
      route_health: {},
    },
  };
  sql.exec(
    `UPDATE scheduler SET last_claim_at = ?, last_claim_result = 'empty',
       last_claim_reason = 'no_eligible_route', claim_empty_count_today = 4,
       claim_reason_counts_json = ?, last_empty_claim_diagnostics_json = ? WHERE id = 1`,
    NOW - 60_000,
    JSON.stringify({ no_eligible_route: 4 }),
    JSON.stringify(diagnostics)
  );
  insertActiveBundle(sql, "expired-bundle", "tok", NOW - 1000, NOW - 2000, NOW - 60_000);
  sql.exec(
    `INSERT INTO route_failures
       (utc_day, route_id, failure_class, count, last_status, last_seen_at)
     VALUES (?, 'r-one', 'route_gone', 2, 410, ?)`,
    TODAY, NOW
  );

  const report = await coordinator.healthStats(NOW, 100);
  assert.equal(report.queued.total, 3);
  // Oldest age is the oldest across lanes, not the newest lane's minimum.
  assert.ok(report.queued.oldest_age_ms >= 44 * 60_000);
  assert.equal(report.queued.lanes[0].purpose, "unspecified");
  assert.equal(report.queued.lanes[0].lowest_priority, 1);
  assert.equal(report.queued.lanes[0].category, "batch");
  assert.ok(report.queued.lanes[0].oldest_pending_age_ms >= 44 * 60_000);
  assert.deepEqual(report.queued.lanes[0].models, [{
    model: "model/one",
    canonical_model: "model/one",
    queued: 2,
    healthy_route_serves: true,
    healthy_routes: ["r-one"],
  }]);
  assert.equal(report.queued.lanes[0].models_unknown_jobs, 0);
  assert.equal(report.leases.expired_bundles, 1);

  const codes = report.findings.map((finding) => finding.code);
  assert.ok(codes.includes("queued_jobs_stuck"));
  assert.ok(codes.includes("claims_empty_with_queue"));
  assert.ok(codes.includes("expired_leases_or_bundles"));
  assert.ok(codes.includes("route_availability_failures_route_gone"));
  const stuck = report.findings.find((finding) => finding.code === "queued_jobs_stuck");
  assert.equal(stuck.severity, "warning");
  const emptyClaims = report.findings.find((finding) => finding.code === "claims_empty_with_queue");
  assert.ok(emptyClaims.actions.some((item) => item.kind === "inspect"));
  assert.deepEqual(stuck.actions, []);
  assert.deepEqual(stuck.shared_actions_with, ["claims_empty_with_queue"]);
  assert.deepEqual(report.claim.last_empty_diagnostics.rejections, { route_capacity: 4 });
  assert.equal(report.failures_today.rows[0].failure_class, "route_gone");

  // Default /v2/stats carries the same per-lane oldest pending age without a second scan.
  const stats = await coordinator.stats(NOW);
  const lane = stats.ingress.by_purpose.find((row) => row.purpose === "unspecified");
  assert.ok(lane.oldest_pending_age_ms >= 44 * 60_000);
  assert.deepEqual(lane.queued_models, [{ model: "model/one", queued: 2 }]);
});

test("health queued lanes label interactive priority-0 work separately from batch work", async () => {
  const catalog = makeCatalog({ "r-one": { model: "model/one", provider: "pa" } });
  const { coordinator } = makeCoordinator(catalog);
  await coordinator.enqueueBatch([
    { ...job("interactive", "model/one"), priority: 0, purpose: "r6-moments" },
    { ...job("batch", "model/one"), priority: 1, purpose: "unspecified" },
  ]);
  const report = await coordinator.healthStats(NOW, 100);
  const interactive = report.queued.lanes.find((row) => row.purpose === "r6-moments");
  const batch = report.queued.lanes.find((row) => row.purpose === "unspecified");
  assert.equal(interactive.lowest_priority, 0);
  assert.equal(interactive.category, "interactive");
  assert.equal(batch.lowest_priority, 1);
  assert.equal(batch.category, "batch");
});

test("health queued lanes keep an older cache without priority data in the batch category", async () => {
  const catalog = makeCatalog({ "r-one": { model: "model/one", provider: "pa" } });
  const { coordinator, sql } = makeCoordinator(catalog);
  await coordinator.enqueueBatch([
    { ...job("batch", "model/one"), priority: 1, purpose: "unspecified" },
  ]);
  sql.exec("UPDATE scheduler SET stats_pending_json = ? WHERE id = 1", JSON.stringify({
    at: NOW,
    count: 1,
    pending: [["unspecified", 1]],
    oldest: [["unspecified", NOW - 44 * 60_000]],
    models: [["unspecified", [["model/one", 1]]]],
    unknown: [],
    unroutable: [],
  }));
  const report = await coordinator.healthStats(NOW, 100);
  const lane = report.queued.lanes.find((row) => row.purpose === "unspecified");
  assert.equal(lane.lowest_priority, null);
  assert.equal(lane.category, "batch");
});

test("health report names stuck lane models and their healthy-route coverage", async () => {
  const catalog = makeCatalog({
    "r-one": { model: "model/one", provider: "pa" },
    "r-two": { model: "model/two", provider: "pb" },
  });
  const { coordinator, sql } = makeCoordinator(catalog);
  await coordinator.enqueueBatch([
    job("j1", "model/one"), job("j2", "model/two"),
    { ...job("j3", "model/two"), purpose: "r6-moments" },
    job("j4", "model/one"),
    job("j5", "model/missing"),
  ]);
  sql.exec("UPDATE jobs SET queue_models = NULL WHERE id = 'j4'");
  const older = NOW - 40 * 60_000;
  sql.exec("UPDATE jobs SET created_at = ? WHERE id IN ('j1', 'j2', 'j4')", older);
  sql.exec(
    "INSERT INTO routes (route_id, blocked_until, last_provider_status) " +
    "VALUES ('r-two', ?, 410)",
    NOW + 60_000
  );

  const report = await coordinator.healthStats(NOW, 100);
  const lane = report.queued.lanes.find((row) => row.purpose === "unspecified");
  assert.deepEqual(lane.models, [
    {
      model: "model/one",
      canonical_model: "model/one",
      queued: 1,
      healthy_route_serves: true,
      healthy_routes: ["r-one"],
    },
    {
      model: "model/two",
      canonical_model: "model/two",
      queued: 1,
      healthy_route_serves: false,
      healthy_routes: [],
    },
  ]);
  assert.equal(lane.models_unknown_jobs, 1);
  assert.equal(lane.unroutable_jobs, 1);
  const moments = report.queued.lanes.find((row) => row.purpose === "r6-moments");
  assert.equal(moments.models[0].model, "model/two");
  assert.equal(moments.models[0].healthy_route_serves, false);
  const stuck = report.findings.find((finding) => finding.code === "queued_jobs_stuck");
  assert.deepEqual(stuck.evidence.lanes[0].models, lane.models);
  const stats = await coordinator.stats(NOW);
  assert.equal(
    stats.ingress.by_purpose.find((row) => row.purpose === "unspecified").queued_models_unroutable,
    1
  );
});

test("health model coverage follows every model pool a healthy route serves", async () => {
  const catalog = makeCatalog({ "r-both": { model: "model/one", provider: "pa" } });
  catalog.model_routes_map["model/two"] = ["r-both"];
  const { coordinator } = makeCoordinator(catalog);
  await coordinator.enqueueBatch([job("j1", "model/two")]);
  const report = await coordinator.healthStats(NOW, 100);
  assert.deepEqual(report.queued.lanes[0].models, [{
    model: "model/two",
    canonical_model: "model/two",
    queued: 1,
    healthy_route_serves: true,
    healthy_routes: ["r-both"],
  }]);
});

test("a global pause keeps route categories visible and reports the global pause", async () => {
  const catalog = makeCatalog({ "r-one": { model: "model/one", provider: "pa" } });
  const { coordinator } = makeCoordinator(catalog);
  await coordinator.enqueueBatch([job("j1", "model/one")]);
  await coordinator.pauseDispatch({ scope: "global", seconds: 600 }, NOW);
  const report = await coordinator.healthStats(NOW, 100);
  assert.equal(report.routes.counts.healthy, 1);
  assert.equal(report.routes.counts.paused, 0);
  assert.equal(report.routes.healthy[0].paused, null);
  assert.ok(report.findings.some((finding) => finding.code === "global_dispatch_paused"));
  assert.ok(!report.findings.some((finding) =>
    finding.code === "no_healthy_routes_with_queued_work"
  ));
});

test("health report flags row-budget stops and keeps the reconcile action bounded", async () => {
  const catalog = makeCatalog({ "r-one": { model: "model/one", provider: "pa" } });
  const { coordinator, sql } = makeCoordinator(catalog, {
    DO_ROWS_ENQUEUE_STOP: "5", DO_ROWS_CLAIM_STOP: "10", DO_ROWS_OPTIONAL_STOP: "15",
  });
  // The RPC wrapper rolls the scheduler day against the wall clock, so use today's real UTC date.
  const liveNow = Date.now();
  const liveToday = new Date(liveNow).toISOString().slice(0, 10);
  sql.exec("UPDATE scheduler SET utc_day = ?, rows_written_today = 20 WHERE id = 1", liveToday);

  const report = await coordinator.healthStats(liveNow, 100);
  assert.equal(report.row_budget.enqueue_open, false);
  assert.equal(report.row_budget.claims_open, false);
  const finding = report.findings.find((item) => item.code === "row_budget_exhausted");
  assert.ok(finding);
  assert.equal(finding.severity, "warning");
  const reconcile = finding.actions.find((item) => item.request?.path === "/v2/row-budget:reconcile");
  assert.ok(reconcile);
  assert.equal(reconcile.safe_to_automate, false);
  assert.equal(reconcile.request.body.utc_day, liveToday);
  assert.ok(reconcile.preconditions.some((line) => /never lower|only raises/i.test(line) ||
    /only raises/i.test(line)));
});

test("health findings cover stuck decision batches and no healthy route with queued work", () => {
  const report = finalizeHealthReport({
    now: NOW,
    queued: {
      total: 12,
      oldest_age_ms: 3 * 60 * 60_000,
      lanes: [{ purpose: "chapter-agenda", queued: 12, oldest_pending_age_ms: 3 * 60 * 60_000 }],
    },
    decision_batches: {
      by_model: {
        "karpo-9b-fp8": {
          by_purpose: {
            "judge:anchor": { queued: 4, in_flight: 0, oldest_queued_age_seconds: 3600 },
          },
        },
      },
    },
    claim: {
      last_at: NOW - 60_000,
      last_result: "empty",
      last_reason: "no_eligible_route",
      empty_count_today: 5,
      reason_counts_today: { no_eligible_route: 5 },
      last_empty_diagnostics: {
        rejections: { route_capacity: 3 },
        routes: { route_health: {}, route_capacity: {}, route_concurrency: {} },
        candidate_frontiers: {},
      },
    },
    leases: {
      active_bundles: 0, active_calls: 0, expired_bundles: 0, expired_leases: 0,
      in_flight_by_route: {}, in_flight_by_provider: {},
    },
    recovery: {},
    routes: {
      total: 2,
      counts: {
        total: 2, healthy: 0, backoff: 1, exhausted: 1, paused: 0,
        stood_down: 0, misconfigured: 0, half_open: 0,
      },
      next_auto_recovery_at: NOW + 60_000,
      healthy: [],
      backoff: [{
        route_id: "r1", model: "m/one", provider: "pa", reason: "route_gone",
        blocked_until: NOW + 60_000, last_provider_status: 410,
        health_rung: 0, health_class: null, health_failures: null,
      }],
      exhausted: [{ route_id: "r2", reason: "rpd_exhausted", resets_at: NOW + 3600_000 }],
      paused: [], stood_down: [], misconfigured: [], half_open: [], retired: [],
    },
    failures_today: {
      utc_day: TODAY,
      rows: [
        {
          route_id: "r1", failure_class: "route_gone", count: 1,
          last_status: 410, last_seen_at: NOW,
        },
        {
          route_id: "r2", failure_class: "route_forbidden", count: 1,
          last_status: 403, last_seen_at: NOW,
        },
      ],
      truncated: false,
    },
    unconfigured_accounts: [],
    dispatch_pauses: [],
    row_budget: {
      rows_written_today: 0, enqueue_stop: 90000, claim_stop: 97000, optional_stop: 99000,
      account_safe_stop: 90000, enqueue_open: true, claims_open: true,
    },
    ingress: { open: true, enqueue_open: true, reasons: [], reserved_jobs_total: 0, lanes: [] },
    scheduler: { next_maintenance_alarm_at: NOW + 60_000, utc_day: TODAY },
    authority: {},
    catalog_rescue: { complete: true },
  });

  assert.equal(report.status, "critical");
  const codes = report.findings.map((finding) => finding.code);
  assert.ok(codes.includes("decision_batches_stuck"));
  assert.ok(codes.includes("no_healthy_routes_with_queued_work"));
  assert.ok(codes.includes("queued_jobs_stuck"));
  assert.ok(codes.includes("claims_empty_with_queue"));
  assert.ok(codes.includes("route_cooldown_route_gone"));
  assert.ok(codes.includes("route_availability_failures_route_gone"));
  assert.ok(codes.includes("route_availability_failures_route_forbidden"));
  const availability = report.findings.filter((finding) =>
    finding.code.startsWith("route_availability_failures_")
  );
  assert.ok(availability.some((finding) => finding.actions.length > 0));
  assert.ok(availability.some((finding) => Array.isArray(finding.shared_actions_with) &&
    finding.shared_actions_with.length > 0
  ));
  const stuck = report.findings.find((finding) => finding.code === "queued_jobs_stuck");
  assert.equal(stuck.severity, "error");
  const noHealth = report.findings.find((finding) => finding.code === "no_healthy_routes_with_queued_work");
  assert.ok(noHealth.actions.some((item) => item.kind === "wait" && item.wait_until === NOW + 60_000));
  // The overlapping empty-claim finding shares the stuck finding's actions; keep one copy.
  const emptyClaims = report.findings.find((finding) => finding.code === "claims_empty_with_queue");
  assert.deepEqual(emptyClaims.actions, []);
  assert.deepEqual(emptyClaims.shared_actions_with, ["queued_jobs_stuck"]);
  const seenActions = new Set();
  for (const finding of report.findings) {
    for (const item of finding.actions) {
      const key = JSON.stringify(item);
      assert.ok(!seenActions.has(key), `duplicate action: ${key}`);
      seenActions.add(key);
    }
  }
  // Findings are ordered most severe first.
  const rank = { error: 0, warning: 1, info: 2 };
  for (let index = 1; index < report.findings.length; index++) {
    assert.ok(rank[report.findings[index - 1].severity] <= rank[report.findings[index].severity]);
  }
});

test("health report applies the provider reset timezone to exhausted routes", async () => {
  const catalog = makeCatalog(
    { "r-la": { model: "model/la", provider: "pla", rpd: 10 } },
    {
      pla: {
        reset_timezone: "America/Los_Angeles",
        accounts: [{ id: "default", api_key_env: "PA_KEY" }],
      },
    }
  );
  const { coordinator, sql } = makeCoordinator(catalog, { PA_KEY: "secret" });
  const timeZone = "America/Los_Angeles";
  // 02:00 UTC is still the previous day in Los Angeles.
  const now = Date.UTC(2026, 11, 25, 2, 0, 0);
  sql.exec("UPDATE scheduler SET queued_job_count_initialized = 1 WHERE id = 1");
  sql.exec(
    "INSERT INTO routes (route_id, rpd_count, rpd_day_key) VALUES ('r-la', 10, ?)",
    zonedDateKey(now, timeZone)
  );
  const report = await coordinator.healthStats(now, 100);
  const route = report.routes.exhausted.find((item) => item.route_id === "r-la");
  assert.ok(route);
  assert.equal(route.resets_at, nextZonedMidnightMs(now, timeZone));
  assert.ok(route.resets_at < nextZonedMidnightMs(now, "UTC"));
});

test("health report ignores stored health ladder entries when the ladder is disabled", async () => {
  const catalog = makeCatalog({ "r-one": { model: "model/one", provider: "pa" } });
  const { coordinator, sql } = makeCoordinator(catalog, { ROUTE_HEALTH_LADDER_ENABLED: "0" });
  sql.exec("UPDATE scheduler SET queued_job_count_initialized = 1, route_health_json = ? WHERE id = 1",
    JSON.stringify({
      "r-one": { timeout: 1, capacity: 0, defect: 0, rung: 1, until: NOW - 1000, class: "timeout" },
    }));
  const report = await coordinator.healthStats(NOW, 100);
  assert.equal(report.routes.counts.healthy, 1);
  assert.equal(report.routes.counts.half_open, 0);
  assert.equal(report.routes.healthy[0].health_rung, 0);
});

test("a route refused with 401 is an error that asks for a new key", async () => {
  const catalog = makeCatalog({ "r-one": { model: "model/one", provider: "pa" } });
  const { coordinator, sql } = makeCoordinator(catalog);
  sql.exec(
    "INSERT INTO routes (route_id, blocked_until, last_provider_status) VALUES ('r-one', ?, 401)",
    NOW + 60_000,
  );

  const report = await coordinator.healthStats(NOW, 100);

  const finding = report.findings.find((item) => item.code === "rejected_api_keys");
  assert.equal(finding.severity, "error");
  assert.deepEqual(finding.evidence, { providers: ["pa"], routes: ["r-one"] });
});

test("unblockRoute clears a stale cooldown and keeps the health ladder entry for one probe", async () => {
  const catalog = makeCatalog({ "r-one": { model: "model/one", provider: "pa" } });
  const { coordinator, sql } = makeCoordinator(catalog);
  sql.exec("UPDATE scheduler SET queued_job_count_initialized = 1, route_health_json = ? WHERE id = 1",
    JSON.stringify({
      "r-one": {
        timeout: 0, capacity: 1, defect: 0, rung: 1, until: NOW + 60_000, class: "capacity",
      },
    }));
  sql.exec(
    "INSERT INTO routes (route_id, blocked_until, last_provider_status) VALUES ('r-one', ?, 410)",
    NOW + 60_000
  );
  const result = await coordinator.unblockRoute("r-one", NOW);
  assert.equal(result.ok, true);
  assert.equal(result.cleared, true);
  assert.equal(result.released_health_cooldown, true);
  const report = await coordinator.healthStats(NOW, 100);
  const route = report.routes.half_open.find((item) => item.route_id === "r-one");
  assert.ok(route);
  assert.equal(route.health_rung, 1);
  assert.equal(route.blocked_until, null);
  assert.equal((await coordinator.unblockRoute("missing", NOW)).ok, false);
});

test("health ingress findings use admission headroom, not reservation percent used", async () => {
  const catalog = makeCatalog({ "r-one": { model: "model/one", provider: "pa" } });
  const { coordinator, sql } = makeCoordinator(catalog, {
    MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY: "4400",
    INGRESS_PURPOSE_RESERVATIONS: JSON.stringify({
      unspecified: { reserved_write_units: 400, daily_write_units: 4000, write_units_per_job: 4 },
      other: { reserved_write_units: 4000, daily_write_units: 4000, write_units_per_job: 4 },
    }),
  });
  const today = new Date().toISOString().slice(0, 10);
  const now = Date.parse(`${today}T18:00:00Z`);
  sql.exec(
    `UPDATE scheduler SET utc_day = ?, jobs_ingested_today = 100,
       ingress_write_units_today = 400, queued_job_count_initialized = 1 WHERE id = 1`,
    today
  );
  sql.exec(
    `INSERT INTO ingress_purpose (utc_day, purpose, jobs_ingested, write_units)
     VALUES (?, 'unspecified', 100, 400)`,
    today
  );
  const report = await coordinator.healthStats(now, 100);
  const lane = report.ingress.lanes.find((item) => item.purpose === "unspecified");
  assert.equal(lane.percent_used, 100);
  assert.ok(!report.ingress.reasons.includes("purpose_write_budget_exhausted:unspecified"));
  assert.ok(!report.ingress.reasons.includes("ingress_write_budget_reserved"));
});

test("health findings do not depend on the display limit", async () => {
  const catalog = makeCatalog({
    "r-ladder": { model: "model/a", provider: "pa" },
    "r-gone": { model: "model/b", provider: "pa" },
  });
  const { coordinator, sql } = makeCoordinator(catalog);
  sql.exec("UPDATE scheduler SET queued_job_count_initialized = 1, route_health_json = ? WHERE id = 1",
    JSON.stringify({
      "r-ladder": {
        timeout: 1, capacity: 0, defect: 0, rung: 1, until: NOW + 120_000, class: "timeout",
      },
    }));
  sql.exec(
    "INSERT INTO routes (route_id, blocked_until, last_provider_status) VALUES ('r-ladder', ?, 410)",
    NOW + 120_000
  );
  sql.exec(
    "INSERT INTO routes (route_id, blocked_until, last_provider_status) VALUES ('r-gone', ?, 410)",
    NOW + 60_000
  );
  const report = await coordinator.healthStats(NOW, 1);
  assert.equal(report.routes.backoff.length, 1);
  assert.ok(report.findings.some((finding) => finding.code === "route_cooldown_route_gone"));
});

test("health report ignores missing keys on accounts with only stood-down routes", async () => {
  const catalog = makeCatalog(
    { "r-off": { model: "model/off", provider: "pm", rpd: 0 } },
    { pm: { accounts: [{ id: "default", api_key_env: "MISSING_KEY" }] } }
  );
  const { coordinator } = makeCoordinator(catalog);
  const report = await coordinator.healthStats(NOW, 100);
  assert.deepEqual(report.unconfigured_accounts, []);
  assert.ok(!report.findings.some((finding) => finding.code === "missing_api_keys"));
  assert.equal(report.status, "healthy");
});

test("health report reports exhausted quota for a half-open or tiny-buffer route", async () => {
  const catalog = makeCatalog({
    "r-half": { model: "model/half", provider: "pa", rpd: 10 },
    "r-buffer": { model: "model/buffer", provider: "pa", rpd: 10 },
  });
  const { coordinator, sql } = makeCoordinator(catalog);
  sql.exec("UPDATE scheduler SET queued_job_count_initialized = 1, route_health_json = ? WHERE id = 1",
    JSON.stringify({
      "r-half": { timeout: 1, capacity: 0, defect: 0, rung: 1, until: NOW - 1000, class: "timeout" },
    }));
  sql.exec(
    "INSERT INTO routes (route_id, rpd_count, rpd_day_key) VALUES ('r-half', 10, ?)",
    TODAY
  );
  sql.exec(
    "INSERT INTO routes (route_id, rpd_count, rpd_day_key, buffer_seconds, buffer_updated_at) " +
    "VALUES ('r-buffer', 10, ?, 5, ?)",
    TODAY, NOW
  );
  const report = await coordinator.healthStats(NOW, 100);
  const half = report.routes.exhausted.find((route) => route.route_id === "r-half");
  assert.ok(half);
  assert.equal(half.reason, "rpd_exhausted");
  assert.equal(half.health_rung, 1);
  const buffer = report.routes.exhausted.find((route) => route.route_id === "r-buffer");
  assert.ok(buffer);
  assert.equal(buffer.reason, "rpd_exhausted");
});

test("health ingress findings ignore yesterday's counters after midnight", async () => {
  const catalog = makeCatalog({ "r-one": { model: "model/one", provider: "pa" } });
  const { coordinator, sql } = makeCoordinator(catalog, {
    MAX_JOBS_PER_UTC_DAY: "1",
    INGRESS_PURPOSE_RESERVATIONS: JSON.stringify({
      unspecified: { reserved_write_units: 4, daily_write_units: 8, write_units_per_job: 4 },
    }),
  });
  const now = Date.now();
  const oldDay = new Date(now - 2 * 86_400_000).toISOString().slice(0, 10);
  sql.exec(
    `UPDATE scheduler SET utc_day = ?, jobs_ingested_today = 99,
       ingress_write_units_today = 999, queued_job_count_initialized = 1 WHERE id = 1`,
    oldDay
  );
  sql.exec(
    `INSERT INTO ingress_purpose (utc_day, purpose, jobs_ingested, write_units)
     VALUES (?, 'unspecified', 99, 999)`,
    oldDay
  );
  const report = await coordinator.healthStats(now, 100);
  assert.ok(!report.ingress.reasons.includes("daily_cap_exceeded"));
  assert.ok(!report.ingress.reasons.some((reason) =>
    reason.startsWith("purpose_write_budget_exhausted:")
  ));
  assert.ok(!report.ingress.reasons.includes("ingress_write_budget_reserved"));
});
