/**
 * Durable Object Coordinator for LLM Dispatch v2.
 * Backed by SQLite inside Cloudflare Workers.
 */

import { AsyncLocalStorage } from "node:async_hooks";

import DISPATCH_LIMITS from "./dispatch_limits.json" with { type: "json" };
// Compiled from config/site_config.yml's `llm_lanes` block by scripts/compile_llm_lanes.py,
// the same block citypods/compute/llm_lanes.py reads, so client and Worker cannot disagree
// about which purposes exist or what each may spend. Drift-checked in the deploy workflow.
import INGRESS_RESERVATIONS from "./ingress_reservations.json" with { type: "json" };
import { withTuning } from "./tuning.js";
import { GOOGLE_LOCATION_RULE_ID, orcaDailyWindowCorroborated } from "./classify.js";
import {
  PARTIAL_ROWS_WORST, SETTLED_JOB_IDS_MAX, earlyReleaseConfig, partialRefusal,
} from "./early_release.js";
import {
  healthClassFor, parseRouteHealth, recordRouteHealthFailure, recordRouteHealthSuccess,
  routeHealthConfig, routeHealthEvent, routeHealthGate, serializeRouteHealth,
} from "./route_health.js";
import { classifyRoute, finalizeHealthReport } from "./health.js";
import {
  GEMMA_COMBINED_TARGET, gemmaPackingStatus, recordGemmaPacking,
} from "./gemma-packing.js";
import { canonicalJson, sha256Hex, validateReserveRequest } from "./protocol.js";
import { getOrCreateRouteLedger, readRouteLedgers, writeRouteClaim } from "./route_ledger.js";
import {
  PACKED_LEASES_MAX_ENTRIES, PackedTx, TELEMETRY_SHARDS,
  applyRouteSet, byteLength, failureKey, foldFailureCell, foldUsageCell, legacyRouteUpdate,
  newRouteRow, pruneShard, shardFor, usageKey,
} from "./packed_state.js";
import {
  PACKED_ROLLBACK_SETS, buildPackedMigration, buildPackedRollback, packedActivationSets,
  planPackedMigration, planPackedRollback,
} from "./packed_migration.js";
import {
  buildCompactMigration, buildCompactRollback, indexCompactJob, planCompactMigration,
  planCompactRollback, pruneEmptyCompactGroups, readCompactCandidates, unindexCompactJob,
} from "./compact_queue.js";
import {
  DO_ROWS_ACCOUNT_RESERVE,
  DO_ROWS_WRITTEN_PLATFORM_LIMIT,
  effectiveIngressWriteUnits,
  ROWS_PER_BUNDLE,
  ROWS_PER_CLEANUP_JOB,
  ROWS_PER_INGRESS_WRITE_UNIT,
  ROWS_PER_INGRESS_WRITE_UNIT_LEGACY_INDEX,
  ROWS_PER_LEASE_WORST,
} from "./write_budget.js";
import {
  countedInputRatio,
  countedInputTokens,
  admitsOnEstimate,
  withoutTokenCounts,
  canonicalModelName,
  jobPolicy,
  backupModelsActive,
  modelForRouteId,
  modelsForJob,
  quotaExcludedRoutes,
  routeFromCatalog,
  responseTimeoutCounts,
  routeFitsContext,
  routeTurns,
  splitWorthy,
  turnedRouteIds,
  routeIdsOutsideModelPool,
  routesEligibleFor,
  sizeExcludedRoutes,
  timeoutExcludedRoutes,
  withoutLearnedCeilings,
} from "./routes.js";
import {
  availableTokenCredit,
  burstTokenLimit,
  earliestSafeStart,
  quotaAccountingMode,
  dailyTokenDebt,
  inputWindow,
  settleInputWindow,
  computeRouteLaneWait,
  minInterRequestGapMs,
  rpmWindowDurationMs,
  tpmWindowSpanMs,
  routeHasCapacityFor,
  FULL_TOKEN_BUDGET_WINDOWS,
  paymentRequiredBackoffUntil,
  zonedDateKey,
  routeResetTimezone,
  nextZonedMidnightMs,
  effectiveBufferSeconds,
  providerDailyPoolLimit,
  providerDailyUsed,
} from "./pacing.js";
import {
  CALIBRATION_FULL_SAMPLES,
  CALIBRATION_WINDOW,
  calibrationFor,
  effectivePromptCap,
  effectiveTokenPromptCap,
  hardInputCeilingLimit,
  inputSizeRefusal,
  LEARNED_CEILING_TTL_MS,
  MAX_TOKENIZER_OFFSET,
  learnedCeilings,
  outputReserveFor,
  packingInputLimit,
  parseCalibrationSummary,
  parseTokenizerOffsetSummary,
  recordCalibrationSample,
  recordTokenizerOffsetSample,
  routeInputTokenRatio,
  scaledInputTokens,
  tokenizerOffsetFor,
} from "./calibration.js";

/** Persist calibration for 1 in this many completions once a key's window is full. */
const CALIBRATION_SAMPLE_EVERY = 4;
// The share of a Gemini route's per-minute token quota above which a TPM refusal is taken to be
// about the packet itself (_nearlyFillsTokenQuota).
const LARGE_PACKET_TPM_SHARE = 0.8;

/** A stable 0..buckets-1 bucket for an id (FNV-1a), so sampling is deterministic per job. */
function sampleBucket(id, buckets) {
  let hash = 0x811c9dc5;
  for (const ch of String(id ?? "")) {
    hash ^= ch.codePointAt(0);
    hash = Math.imul(hash, 0x01000193) >>> 0;
  }
  return hash % buckets;
}

/**
 * index.js's getCoordinator() reaches this class through env.LLM_SCHEDULER.getByName(), the
 * named-Durable-Object RPC binding style. That style requires the class itself to extend the
 * runtime's `DurableObject` base class (from "cloudflare:workers") -- without it, calling any
 * RPC method on the stub throws "The receiving Durable Object does not support RPC, because its
 * class was not declared with `extends DurableObject`" (confirmed against a live incident,
 * 2026-08-18: every enqueueBatch call failed this way from Phase 1's very first deploy, silently,
 * because the DO's own RPC-transport trace still reports outcome "ok" -- the error surfaces only
 * on the calling Worker's side -- and this repo's test suite calls `new LLMSchedulerDO(...)`
 * directly, bypassing the real binding/RPC layer entirely, so it never exercised this).
 *
 * "cloudflare:workers" only exists under the real Workers runtime; this repo's test suite runs
 * under plain Node (`node --test`, using `node:sqlite`) for speed, so import it dynamically and
 * fall back to a no-op base class there. The fallback is never reached in production -- only in
 * tests that construct LLMSchedulerDO directly and call its methods without a real DO binding.
 */
let DurableObjectBase;
try {
  ({ DurableObject: DurableObjectBase } = await import("cloudflare:workers"));
} catch {
  DurableObjectBase = class {};
}

/**
 * Failure classes where the provider never served the request, so it consumed none of our own
 * rate/token quota and the claim-time reservation must be refunded (see completeBatch).
 *
 * `own_rpm` / `own_rpd` / `own_tpm` are excluded on purpose: those rejections are evidence the
 * counters were RIGHT. `unknown_429` is excluded because we cannot demonstrate the request was
 * not ours, and over-charging a route is recoverable while under-charging it invites a real ban.
 */
const NON_CONSUMING_FAILURE_CLASSES = new Set([
  "upstream_capacity",
  "gateway_limit",
  "server_error",
  "route_input_limit",
  "payment_required",
  "request_defect",
  // A 410 for a retired model: nothing was served.
  "route_unavailable",
  "content_policy_violation",
  // Failures before the send (nothing reached a provider).
  "request_unbuildable",
  "payload_unreadable",
  "payload_missing",
]);

/** Claims that may fail to read a job's payload before the job fails: about ten minutes. */
const MAX_PAYLOAD_READ_RETRIES = 10;

/**
 * A route's configured numeric limit, or `null` when the route declares none.
 *
 * `Number(null) === 0`, and this repository uses an explicit `0` to mean "paused/exhausted" --
 * so coercing an unset limit with `Number()` made "no daily limit configured" indistinguishable
 * from "deliberately paused". `_capacityFraction` scored both 0, and `claimDispatchWindow`
 * filters `score > 0`, so every route with no `rpd` was silently dropped from the ranking: never
 * ranked, never claimed, never dispatched, with no `blocked_until` and no error to show for it.
 * That was 34 of 69 catalog routes, including all 14 Mistral routes -- which is why 21,287
 * `mistral/mistral-medium-latest` jobs sat queued for 22 days behind a route whose last
 * observed provider status was a plain 200.
 *
 * `undefined` (key absent) happened to survive, because `Number(undefined)` is `NaN` and the
 * `!Number.isFinite` branch returns a full score -- so this only ever bit routes whose compiled
 * JSON carried an explicit `null`, which is exactly what `compile_llm_limits.py` emits.
 */
function configuredLimit(value) {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function parseJsonObject(value, fallback = {}) {
  if (typeof value !== "string" || value.trim() === "") return fallback;
  try {
    const parsed = JSON.parse(value);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : fallback;
  } catch {
    return fallback;
  }
}

/** The catalog's paused-route convention: an explicit `rpd: 0` (routes.js, pacing.js agree). */
function isStoodDownRoute(route) {
  return route?.rpd != null && Number(route.rpd) === 0;
}

/**
 * What this catalog can schedule: the routes not stood down and the models and providers they
 * serve. Pass the pause-filtered catalog (`_claimDispatchLimits`) to also leave out routes under
 * an operator pause, or the compiled catalog for the configuration alone.
 */
function schedulableSets(catalog) {
  const routes = new Set();
  const models = new Set();
  const providers = new Set();
  for (const [model, routeIds] of Object.entries(catalog?.model_routes_map || {})) {
    for (const routeId of routeIds || []) {
      const route = catalog?.routes_by_id?.[routeId];
      if (!route || isStoodDownRoute(route)) continue;
      routes.add(routeId);
      models.add(model);
      if (route.provider) providers.add(route.provider);
    }
  }
  return { routes, models, providers };
}

/** The entries of a plain object whose key is in `keep`. */
function pickKeys(object, keep) {
  if (!object || typeof object !== "object" || Array.isArray(object)) return object;
  return Object.fromEntries(Object.entries(object).filter(([key]) => keep.has(key)));
}

/**
 * Merge two independently indexed ascending result sets without asking SQLite to globally sort
 * them.
 */
function mergeSortedRows(left, right, limit, compare) {
  const merged = [];
  let i = 0;
  let j = 0;
  while (merged.length < limit && (i < left.length || j < right.length)) {
    if (i >= left.length) {
      merged.push(right[j++]);
    } else if (j >= right.length) {
      merged.push(left[i++]);
    } else if (compare(left[i], right[j]) <= 0) {
      merged.push(left[i++]);
    } else {
      merged.push(right[j++]);
    }
  }
  return merged;
}

/** Keeps job_models' ordering priority in step with a direct jobs.priority edit (see the
 * comment where _initSchema installs it). Shared with _migrateJobModelsClustered, which must drop
 * and re-create it around the job_models rebuild.
 *
 * Seeks each of the job's index rows by full primary key, from the model list recorded on the job
 * (queue_models), because job_models has no job_id index. The second statement covers a job
 * queued before queue_models existed; it only matches while idx_job_models_job_model still
 * exists to serve it (see _retireLegacyJobModelsIndex), and its constant NULL test is evaluated
 * before any row is read otherwise. */
const JOB_PRIORITY_SYNC_TRIGGER = `
      CREATE TRIGGER IF NOT EXISTS trg_jobs_priority_sync
      AFTER UPDATE OF priority ON jobs
      WHEN NEW.priority IS NOT OLD.priority
      BEGIN
        UPDATE job_models SET priority = NEW.priority
         WHERE model IN (SELECT value FROM json_each(NEW.queue_models))
           AND priority = OLD.priority AND created_at = OLD.created_at AND job_id = NEW.id;
        UPDATE job_models SET priority = NEW.priority
         WHERE NEW.queue_models IS NULL AND job_id = NEW.id;
      END;`;

/** An empty claim with the same reason as the persisted last outcome is written at most this
 * often (#1844 P5). Each one cost two billed rows (the outcome and its accounting), ~2,880 rows
 * a day on an idle queue. Skipped outcomes are counted in memory and folded into the next write;
 * a hibernation in between loses only those diagnostic counts. */
const EMPTY_CLAIM_REFRESH_MS = 10 * 60 * 1000;

/** Queued jobs indexed before 2026-10-07 carry no queue_models; this index serves their
 * job_id-keyed deletes until none remain queued, then _retireLegacyJobModelsIndex drops it. */
const LEGACY_JOB_MODELS_INDEX = "idx_job_models_job_model";

/** One active bundle as stored in scheduler.active_bundles_json. */
function bundleEntry(row) {
  return {
    execution_token: row.execution_token,
    lease_expires_at: Number(row.lease_expires_at),
    active_call_count: Number(row.active_call_count) || 0,
    dispatch_window_end: Number(row.dispatch_window_end),
    created_at: Number(row.created_at),
  };
}

/** A stored JSON list of numbers (attempt_usage), tolerating a malformed or missing value. */
function parseNumberList(value) {
  try {
    const list = JSON.parse(value || "[]");
    return Array.isArray(list) ? list.map(Number).filter(Number.isFinite) : [];
  } catch {
    return [];
  }
}

const UNROUTABLE_QUEUE_MODEL = "__unroutable__";

/** A job's recorded job_models keys (jobs.queue_models), or null when it predates the column. */
function parseQueueModels(value) {
  if (value == null) return null;
  try {
    const models = JSON.parse(value);
    return Array.isArray(models) ? models.filter((model) => typeof model === "string") : [];
  } catch {
    return [];
  }
}

const CURRENT_SCHEMA_TABLES = [
  "jobs",
  "job_models",
  "routes",
  "providers",
  "attempt_usage",
  "estimates",
  "scheduler",
  "ingress_purpose",
  "route_failures",
  "dispatch_pause",
  "context_probe_weeks",
  "context_probe_attempts",
  "context_manual_weeks",
  "context_manual_attempts",
  "decision_batch_claims",
  "decision_batch_pages",
];

const DECISION_BATCH_ROUTES = new Set(["cloud_run_karpo_9b_fp8", "cloud_run_karpo_12b_fp8"]);
const HOSTED_LEASE_SQL = "(lease_route_id IS NULL OR lease_route_id NOT IN " +
  "('cloud_run_karpo_9b_fp8', 'cloud_run_karpo_12b_fp8'))";

function karpoPolicyModel(policy) {
  if (!policy || policy.purpose !== "judge:anchor" ||
      !Array.isArray(policy.allowed_models) || policy.allowed_models.length !== 1 ||
      (policy.backup_models != null && (!Array.isArray(policy.backup_models) || policy.backup_models.length)) ||
      !Array.isArray(policy.allowed_route_ids) || policy.allowed_route_ids.length !== 1) return null;
  const model = policy.allowed_models[0];
  const route = model === "karpo-9b-fp8" ? "cloud_run_karpo_9b_fp8"
    : model === "karpo-12b-fp8" ? "cloud_run_karpo_12b_fp8" : null;
  return route && policy.allowed_route_ids[0] === route ? model : null;
}

// One source for quota migration, startup readiness, and the write-free mutation preflight.
const ROUTE_QUOTA_COLUMNS = {
  tpd_updated_at: "INTEGER NOT NULL DEFAULT 0",
  tpd_used: "INTEGER NOT NULL DEFAULT 0",
  prompt_cap_estimate: "INTEGER NOT NULL DEFAULT 0",
  prompt_cap_at: "INTEGER NOT NULL DEFAULT 0",
  // Provider-token prompt cap (review/69); inert until a counted refusal writes it.
  prompt_cap_tokens: "INTEGER NOT NULL DEFAULT 0",
  prompt_cap_tokens_at: "INTEGER NOT NULL DEFAULT 0",
  input_window_json: "TEXT NOT NULL DEFAULT '[]'",
  // Learned input sizes (review/55 piece 3), in the provider's tokens.
  input_accepted_max: "INTEGER NOT NULL DEFAULT 0",
  input_accepted_at: "INTEGER NOT NULL DEFAULT 0",
  input_rejected_min: "INTEGER NOT NULL DEFAULT 0",
  input_rejected_at: "INTEGER NOT NULL DEFAULT 0",
};

// Columns added after the initial table definitions. Keep this list aligned with the
// _ensureColumn calls below: a current-schema fast path is safe only when all of these exist.
/** Scheduler columns the packed-state rollout adds; present (inactive) before any cutover. */
/** The route columns a claim rewrites (route_ledger.js writeRouteClaim). */
const CLAIM_ROUTE_COLUMNS = [
  "rpm_window_start", "rpm_count", "rpd_window_start", "rpd_count", "rpd_day_key",
  "tpm_window_start", "tpm_reserved", "full_token_budget", "token_budget_updated_at",
  "provisional_reservation", "tpd_used", "tpd_updated_at", "input_window_json",
];

const PACKED_STATE_SCHEDULER_COLUMNS = {
  packed_state_active: "INTEGER NOT NULL DEFAULT 0",
  packed_routes_json: "TEXT NOT NULL DEFAULT '{}'",
  packed_estimates_json: "TEXT NOT NULL DEFAULT '{}'",
  packed_leases_json: "TEXT NOT NULL DEFAULT '{}'",
};

/** Route health ladder state (review/58 WP3b, route_health.js). Additive: a Worker that predates
 * it never reads the column, and an empty map means every route is healthy. */
const ROUTE_HEALTH_SCHEDULER_COLUMNS = {
  route_health_json: "TEXT NOT NULL DEFAULT '{}'",
};

/** Early slot release day ledger (review/58 WP4, early_release.js): {utc_day, partial_rows}.
 * Additive: a Worker that predates it never reads the column. */
const EARLY_RELEASE_SCHEDULER_COLUMNS = {
  early_release_json: "TEXT NOT NULL DEFAULT '{}'",
};

/** Timers and cursors that must outlive the instance. An idle Durable Object hibernates within
 * seconds and loses its fields, so between one cron tick and the next nothing held in memory
 * survives (2026-12-28: "hourly" and "every five minutes" work ran on every claim).
 * `maintenance_json` is claim state; `stats_pending_json` is stats()'s pending breakdown, kept
 * apart so a claim never parses it. Additive: an older Worker never reads them. */
const MAINTENANCE_SCHEDULER_COLUMNS = {
  maintenance_json: "TEXT NOT NULL DEFAULT '{}'",
  stats_pending_json: "TEXT NOT NULL DEFAULT '{}'",
};

const CONTEXT_PROBE_SCHEMA = `
  CREATE TABLE IF NOT EXISTS context_probe_weeks (
    week_start TEXT PRIMARY KEY, run_id TEXT NOT NULL, catalog_digest TEXT NOT NULL,
    deadline_ms INTEGER NOT NULL, input_used INTEGER NOT NULL DEFAULT 0,
    output_used INTEGER NOT NULL DEFAULT 0, requests_used INTEGER NOT NULL DEFAULT 0
  );
  CREATE TABLE IF NOT EXISTS context_probe_attempts (
    attempt_id TEXT NOT NULL, week_start TEXT NOT NULL, run_id TEXT NOT NULL,
    route_id TEXT NOT NULL, dimension TEXT NOT NULL, request_digest TEXT NOT NULL,
    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, admitted_at INTEGER NOT NULL,
    PRIMARY KEY (week_start, attempt_id)
  ) WITHOUT ROWID;
`;

const CONTEXT_MANUAL_SCHEMA = `
  CREATE TABLE IF NOT EXISTS context_manual_weeks (
    week_start TEXT PRIMARY KEY, run_id TEXT NOT NULL, catalog_digest TEXT NOT NULL,
    deadline_ms INTEGER NOT NULL, input_used INTEGER NOT NULL DEFAULT 0,
    output_used INTEGER NOT NULL DEFAULT 0, requests_used INTEGER NOT NULL DEFAULT 0,
    run_input_used INTEGER NOT NULL DEFAULT 0, run_output_used INTEGER NOT NULL DEFAULT 0,
    run_requests_used INTEGER NOT NULL DEFAULT 0, limits_json TEXT NOT NULL
  );
  CREATE TABLE IF NOT EXISTS context_manual_attempts (
    attempt_id TEXT NOT NULL, week_start TEXT NOT NULL, run_id TEXT NOT NULL,
    route_id TEXT NOT NULL, dimension TEXT NOT NULL, request_digest TEXT NOT NULL,
    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, admitted_at INTEGER NOT NULL,
    PRIMARY KEY (week_start, attempt_id)
  ) WITHOUT ROWID;
`;

const DECISION_BATCH_SCHEMA = `
  CREATE TABLE IF NOT EXISTS decision_batch_claims (
    model TEXT PRIMARY KEY CHECK (model IN ('karpo-9b-fp8', 'karpo-12b-fp8')),
    claim_id TEXT NOT NULL, utc_day TEXT NOT NULL, mode TEXT NOT NULL,
    phase TEXT NOT NULL, packet_bindings_json TEXT NOT NULL,
    attempt_id TEXT, manifest_id TEXT, execution TEXT, last_operation_digest TEXT
  ) WITHOUT ROWID;
  CREATE TABLE IF NOT EXISTS decision_batch_pages (
    model TEXT NOT NULL, claim_id TEXT NOT NULL, page_offset INTEGER NOT NULL,
    receipt_id TEXT NOT NULL, digest TEXT NOT NULL, packets_json TEXT NOT NULL,
    completed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (model, claim_id, page_offset)
  ) WITHOUT ROWID;
`;

const CURRENT_SCHEMA_ADDED_COLUMNS = {
  routes: [
    ...Object.keys(ROUTE_QUOTA_COLUMNS),
    "rpd_window_start",
    "rpd_count",
    "rpd_day_key",
    "payment_required_streak",
    "upstream_capacity_streak",
    "last_failure_class",
    "buffer_updated_at",
  ],
  jobs: [
    "terminal_reason",
    "terminal_catalog_digest",
    "terminal_diagnostic",
    "queue_models",
    "stranded_since",
    "size_excluded_routes",
    "quota_excluded_routes",
    "response_timeout_routes",
    "busy_ms",
    "route_turns",
    "decision_batch_mode",
    "token_reservation",
    "purpose",
    "schema_retry_count",
    "transient_retry_count",
    "payload_read_failures",
    "reservation_rpm_window_start",
    "reservation_rpd_day_key",
    "reservation_tpm_window_start",
  ],
  route_failures: ["last_max_tokens_sent", "last_output_tokens", "max_output_tokens"],
  scheduler: [
    "decision_batch_stats_json",
    "ingress_write_units_today",
    "queued_job_count",
    "queued_job_count_initialized",
    "claim_empty_count_today",
    "completed_today",
    "failed_today",
    "retried_today",
    "hourly_burndown_json",
    "lease_count_today",
    "rows_written_today",
    "claim_reason_counts_json",
    "last_claim_at",
    "last_claim_result",
    "last_claim_reason",
    "last_claim_diagnostics_json",
    "last_empty_claim_diagnostics_json",
    "mistral_latest_migrated",
    "active_bundles_json",
    "recovery_stats_json",
    "compact_queue_active",
    "compact_group_cursor_json",
    "packed_providers_active",
    "packed_providers_json",
    "packed_state_active",
    "packed_routes_json",
    "packed_estimates_json",
    "packed_leases_json",
    "route_health_json",
    "early_release_json",
    "maintenance_json",
    "stats_pending_json",
    "catalog_digest",
    "catalog_rescue_cursor",
    "catalog_rescue_complete",
  ],
};

const DAY_MS = 86_400_000;

/**
 * How long after a provider's day reset a daily-class 429 is still read as the previous window's
 * answer rather than as this day's exhaustion (see `own_rpd` in `authorizeRetry`). A request that
 * was already in flight when the day rolled returns moments later carrying a `retry-after`
 * computed against the window it just left; spending the new day on it blocks a shared pool for
 * 24 h on zero usage.
 */
const DAY_ROLL_RETRY_GRACE_MS = 10 * 60_000;

/** Queued rows one `_reconcileRetiredLaneModels` pass may examine (it runs hourly at most). */
const RETIRED_LANE_SCAN_LIMIT = 500;

/** Billed rows one queued-row retirement can write (the job row plus its model-index entries). */
const RETIREMENT_ROWS_PER_JOB = 4;
// Backups for jobs whose primary routes are all down (_activateBackupsForDownPrimaries). A route is
// down on the health ladder's long rungs (15 minutes and up), which a success clears.
const DOWN_ROUTE_RUNG = 3;
// A missing, withdrawn or forbidden model blocks its route's ledger and climbs no ladder rung.
const DOWN_ROUTE_STATUSES = new Set([403, 404, 410]);
// How often a claim reads the queued jobs of busy models too, so their stranding timers stay true.
const BUSY_MODEL_READ_MS = 600_000;
// A call that wrote nothing is still logged once it has read this many rows.
const LOG_ROWS_READ_FROM = 1000;
// How old the per-lane pending breakdown of stats() may be. Building it reads every queued job
// (about 4,000 rows at 2,000 queued), and a desktop widget asks every few minutes.
const PENDING_BREAKDOWN_MS = 600_000;
const DOWN_PRIMARY_SCAN_LIMIT = 50;
const DOWN_PRIMARY_SWEEP_MS = 300_000;
// Once a whole pass over every down model's queue switches nothing on, only new arrivals can need
// backups. Each sweep reads 50 queued jobs per down model, so it then waits longer.
const DOWN_PRIMARY_IDLE_SWEEP_MS = 1_800_000;
// Rows billed to re-index one job.
const BACKUP_ACTIVATION_BASE_ROWS = 5; // plus two per old and per new model in the queue index

/** A submitted job's policy as stored. `primaries_down` is the coordinator's alone to set
 * (_activateBackupsForDownPrimaries); a submitted one would switch backups on untried. */
function submittedPolicyJson(job) {
  const raw = typeof job.policy_json === "string"
    ? job.policy_json : JSON.stringify(job.policy_json || {});
  // Test the decoded keys: JSON can spell this one with escapes, which a text search misses.
  try {
    const policy = JSON.parse(raw);
    if (!policy || typeof policy !== "object" || !Object.hasOwn(policy, "primaries_down")) {
      return raw;
    }
    delete policy.primaries_down;
    return JSON.stringify(policy);
  } catch {
    return raw;
  }
}

const CURRENT_SCHEMA_OBJECTS = [
  ["index", "idx_jobs_state_updated_id"],
  ["index", "idx_jobs_queued_purpose"],
  ["trigger", "trg_jobs_priority_sync"],
];

const RETIRED_SCHEMA_OBJECTS = [
  // Active bundles live in scheduler.active_bundles_json since 2026-10-07.
  ["table", "bundles"],
  // One row per provider attempt until 2026-10-07; attempt_usage replaced it (see that table).
  ["table", "attempts"],
  ["index", "idx_jobs_state_updated"],
  ["index", "idx_jobs_state_priority_created"],
  ["index", "idx_jobs_purpose_state_created"],
  ["index", "idx_attempts_created"],
  ["trigger", "trg_jobs_queued_count_insert"],
  ["trigger", "trg_jobs_queued_count_delete"],
  ["trigger", "trg_jobs_queued_count_state"],
];

// Routes whose largest inputs are within this ratio count as the same size class.
const ROUTE_SIZE_BAND_RATIO = 1.5;

/** A job that ran out of routes while queued: did a reply or a deadline fail, so that smaller
 * packets could help? A job refused only for size keeps `unadmissible`, which producers already
 * re-plan. */
function timedOutOrInvalid(job) {
  return timeoutExcludedRoutes(job).size > 0 ||
    [...routeTurns(job).values()].some((counts) => counts.invalid > 0);
}

export class LLMSchedulerDO extends DurableObjectBase {
  constructor(ctx, env) {
    super(ctx, env);
    this.ctx = ctx;
    this.env = withTuning(env);
    this.sql = ctx?.storage?.sql || ctx?.sql;
    this._schemaReady = false;
    this._rowLogContext = new AsyncLocalStorage();
    // Per model: where the last stuck-head extended read stopped (see claimDispatchWindow). In
    // memory between checkpoints; restored from persisted claim diagnostics after eviction.
    // Checkpointing rides on existing claim accounting, including idle-write coalescing.
    this._claimFrontier = null;

    let readiness;
    try {
      readiness = this._inspectCurrentSchema();
    } catch (error) {
      const detail = error instanceof Error
        ? `${error.name}: ${error.message}${error.stack ? `\n${error.stack}` : ""}`
        : String(error);
      console.error(`LLMSchedulerDO schema readiness check failed: ${detail}`);
      throw error;
    }
    if (readiness.current) {
      console.info("LLMSchedulerDO schema is current; skipped startup DDL and data migrations");
    } else {
      if (readiness.existingTables > 0) {
        console.warn(
          `LLMSchedulerDO schema needs initialization: ${readiness.missing.join(", ")}`
        );
      }
      // Existing production objects need only these additive columns. Do not rerun unrelated
      // DDL, index rebuilds, or data migrations over their queue to repair quota bookkeeping.
      const additiveOnly = readiness.missing.every(item =>
        ["table:context_probe_weeks", "table:context_probe_attempts",
          "table:context_manual_weeks", "table:context_manual_attempts",
          "table:decision_batch_claims", "table:decision_batch_pages"].includes(item) ||
        item === "column:jobs.quota_excluded_routes" ||
        item === "column:jobs.response_timeout_routes" ||
        item === "column:jobs.busy_ms" ||
        item === "column:jobs.route_turns" ||
        item === "column:jobs.payload_read_failures" ||
        item === "column:jobs.terminal_diagnostic" ||
        item === "column:jobs.stranded_since" ||
        item === "column:jobs.decision_batch_mode" ||
        item === "column:scheduler.decision_batch_stats_json" ||
        (item.startsWith("column:scheduler.") &&
          (Object.hasOwn(PACKED_STATE_SCHEDULER_COLUMNS, item.slice("column:scheduler.".length)) ||
            Object.hasOwn(ROUTE_HEALTH_SCHEDULER_COLUMNS, item.slice("column:scheduler.".length)) ||
            Object.hasOwn(EARLY_RELEASE_SCHEDULER_COLUMNS, item.slice("column:scheduler.".length)) ||
            Object.hasOwn(MAINTENANCE_SCHEDULER_COLUMNS, item.slice("column:scheduler.".length)))) ||
        (item.startsWith("column:routes.") &&
          Object.hasOwn(ROUTE_QUOTA_COLUMNS, item.slice("column:routes.".length))));
      if ((readiness.compactActive || readiness.packedActive) && !additiveOnly) {
        throw new Error(`Compact queue schema not ready: ${readiness.missing.join(", ")}`);
      }
      if (additiveOnly) {
        if (readiness.missing.some(item => item.startsWith("table:context_probe_"))) {
          this._getSql().exec(CONTEXT_PROBE_SCHEMA);
        }
        if (readiness.missing.some(item => item.startsWith("table:context_manual_"))) {
          this._getSql().exec(CONTEXT_MANUAL_SCHEMA);
        }
        if (readiness.missing.some(item => ["table:decision_batch_claims", "table:decision_batch_pages"].includes(item))) {
          this._getSql().exec(DECISION_BATCH_SCHEMA);
        }
        if (readiness.missing.includes("column:jobs.decision_batch_mode")) {
          this._ensureColumn("jobs", "decision_batch_mode", "TEXT");
        }
        if (readiness.missing.includes("column:scheduler.decision_batch_stats_json")) {
          this._ensureColumn("scheduler", "decision_batch_stats_json", "TEXT NOT NULL DEFAULT '{}'");
        }
        if (readiness.missing.includes("column:jobs.quota_excluded_routes")) {
          this._ensureColumn("jobs", "quota_excluded_routes", "TEXT");
        }
        if (readiness.missing.includes("column:jobs.response_timeout_routes")) {
          this._ensureColumn("jobs", "response_timeout_routes", "TEXT");
        }
        if (readiness.missing.includes("column:jobs.route_turns")) {
          this._ensureColumn("jobs", "route_turns", "TEXT");
        }
        if (readiness.missing.includes("column:jobs.payload_read_failures")) {
          this._ensureColumn("jobs", "payload_read_failures", "INTEGER NOT NULL DEFAULT 0");
        }
        if (readiness.missing.includes("column:jobs.busy_ms")) {
          this._ensureColumn("jobs", "busy_ms", "INTEGER NOT NULL DEFAULT 0");
        }
        if (readiness.missing.includes("column:jobs.terminal_diagnostic")) {
          this._ensureColumn("jobs", "terminal_diagnostic", "TEXT");
        }
        if (readiness.missing.includes("column:jobs.stranded_since")) {
          this._ensureColumn("jobs", "stranded_since", "INTEGER");
        }
        for (const [column, definition] of Object.entries({
          ...PACKED_STATE_SCHEDULER_COLUMNS, ...ROUTE_HEALTH_SCHEDULER_COLUMNS,
          ...EARLY_RELEASE_SCHEDULER_COLUMNS, ...MAINTENANCE_SCHEDULER_COLUMNS,
        })) {
          if (readiness.missing.includes(`column:scheduler.${column}`)) {
            this._ensureColumn("scheduler", column, definition);
          }
        }
        for (const [column, definition] of Object.entries(ROUTE_QUOTA_COLUMNS)) {
          if (readiness.missing.includes(`column:routes.${column}`)) {
            this._ensureColumn("routes", column, definition);
          }
        }
      } else {
        this._initSchema();
      }
      readiness = this._inspectCurrentSchema();
      if (!readiness.current) {
        throw new Error(`LLMSchedulerDO schema not ready: ${readiness.missing.join(", ")}`);
      }
    }
    this._schemaReady = true;
    this._accountingReady = true;
    this._transactionSync(() => {});
  }

  /**
   * The SQL handle every statement goes through. It records each cursor so the rows it writes
   * can be summed once the RPC finishes (_drainRowCount) -- `cursor.rowsWritten` is the same
   * figure Cloudflare bills against the Free plan's 100,000 rows/day, and it is only final once
   * the cursor is consumed. That running total is what the daily row thresholds gate on.
   */
  _getSql() {
    if (!this.sql) {
      this.sql = this.ctx?.storage?.sql || this.ctx?.sql;
    }
    if (!this.sql) return this.sql;
    if (!this._countingSql || this._countingSqlFor !== this.sql) {
      const raw = this.sql;
      const cursors = (this._openCursors = []);
      this._countingSqlFor = raw;
      this._countingSql = {
        exec: (...args) => {
          const cursor = raw.exec(...args);
          cursors.push({ cursor, owner: this._rowLogContext.getStore() ?? null });
          return cursor;
        },
        get databaseSize() {
          return raw.databaseSize;
        },
      };
    }
    return this._countingSql;
  }

  /** Fold the rows written by every statement since the last drain into the in-memory tally. */
  _drainRowCount() {
    const cursors = this._openCursors;
    if (!cursors || cursors.length === 0) return 0;
    let written = 0;
    for (const { cursor, owner } of cursors) {
      try {
        for (const _row of cursor) {
          // consume: rowsWritten is final only once the cursor is exhausted
        }
      } catch {
        // an already-closed cursor has nothing left to read
      }
      const count = Number(cursor?.rowsWritten) || 0;
      written += count;
      this._addLogRows(count, owner);
      if (owner) owner.read = (owner.read || 0) + (Number(cursor?.rowsRead) || 0);
    }
    cursors.length = 0;
    this._rowsUnflushed = (this._rowsUnflushed || 0) + written;
    return written;
  }

  // Attribute SQL to its originating RPC, even when another RPC drains the cursor. Writes
  // outside an RPC (such as constructor migrations) remain in the unassigned startup tally.
  _addLogRows(count, owner = this._rowLogContext.getStore()) {
    if (owner) owner.rows += count;
    else this._rowsSinceLog = (this._rowsSinceLog || 0) + count;
  }

  /** Rows written but not yet added to scheduler.rows_written_today; reset when persisted. */
  _takeUnflushedRows() {
    const rows = this._rowsUnflushed || 0;
    this._rowsUnflushed = 0;
    return rows;
  }

  /** Commit accounting with the writes it describes, before the instance can hibernate. */
  _transactionSync(callback) {
    if (!this._accountingReady) return this.ctx.storage.transactionSync(callback);
    // Prepare against the required quota columns before lease reaping, index deletes, or any
    // other mutation. LIMIT 0 reads no route rows and writes none. A stale/incomplete schema
    // therefore cannot repeatedly do job writes and roll them back on each cron tick.
    this._assertSchemaReady();
    try {
      for (const _row of this._getSql().exec(
        `SELECT ${Object.keys(ROUTE_QUOTA_COLUMNS).join(", ")} FROM routes LIMIT 0`
      )) {}
    } catch (error) {
      if (/no such (column|table)/i.test(String(error))) {
        this._schemaReady = false;
        throw new Error("LLMSchedulerDO schema not ready; recreate after migration", {
          cause: error,
        });
      }
      throw error; // A transient read failure may recover on the next call, before any writes.
    }
    this._drainRowCount();
    const pendingBefore = this._rowsUnflushed || 0;
    const loggedBefore = this._rowsSinceLog || 0;
    const logOwner = this._rowLogContext.getStore();
    const ownerLoggedBefore = logOwner?.rows || 0;
    const previousNow = this._transactionNow;
    this._transactionNow = Date.now();
    // Scheduler-row changes staged by this transaction (_stageSchedulerSet, _activeBundles); they
    // are written by its one accounting UPDATE rather than separate billed rows.
    this._txSchedulerSets = [];
    this._txBundles = null;
    this._txBundlesDirty = false;
    this._txCompactQueue = undefined;
    this._txPackedProviders = undefined;
    this._txPackedProvidersDirty = false;
    this._txPacked = undefined;
    this._txRouteHealth = undefined;
    this._txRouteHealthRaw = undefined;
    this._txRouteHealthDirty = false;
    this._txCutoverStaged = false;
    this._txRecoveryStaged = false;
    try {
      return this.ctx.storage.transactionSync(() => {
        const result = callback();
        this._persistRowCount();
        return result;
      });
    } catch (error) {
      // SQL rolled back; neither its cursors nor its in-memory increments are committed writes.
      this._openCursors.length = 0;
      this._rowsUnflushed = pendingBefore;
      // A lane count taken inside the rolled-back transaction described writes that never landed.
      this._purposeCountCache?.clear();
      this._rowsSinceLog = loggedBefore;
      if (logOwner) logOwner.rows = ownerLoggedBefore;
      throw error;
    } finally {
      this._transactionNow = previousNow;
      this._txSchedulerSets = null;
      this._txBundles = null;
      this._txBundlesDirty = false;
      this._txCompactQueue = undefined;
      this._txPackedProviders = undefined;
      this._txPackedProvidersDirty = false;
      this._txPacked = undefined;
      this._readView = undefined;
      this._txRouteHealth = undefined;
      this._txRouteHealthRaw = undefined;
      this._txRouteHealthDirty = false;
      this._readRouteHealthRaw = undefined;
      this._txCutoverStaged = false;
      this._txRecoveryStaged = false;
    }
  }

  _assertSchemaReady() {
    if (!this._schemaReady) {
      throw new Error("LLMSchedulerDO schema not ready; recreate after migration");
    }
  }

  /** Stage a `column = expression` change to the scheduler row for this transaction's accounting
   * UPDATE (_persistRowCount): one billed row for every scheduler change a transaction makes. */
  _stageSchedulerSet(assignment, ...params) {
    if (!this._txSchedulerSets) {
      throw new Error("scheduler changes are staged only inside _transactionSync");
    }
    this._txSchedulerSets.push({ assignment, params });
  }

  /**
   * Active bundles by id, from scheduler.active_bundles_json (2026-10-07; previously a `bundles`
   * table whose insert, index entry and delete cost three billed rows a bundle). At most
   * MAX_ACTIVE_BUNDLES entries plus any expired lease the next claim reaps. Inside a transaction
   * the map is loaded once, and _setActiveBundle/_deleteActiveBundle changes are written by its
   * accounting UPDATE.
   */
  _activeBundles() {
    if (this._txBundles) return this._txBundles;
    const [row] = [...this._getSql().exec(
      "SELECT active_bundles_json FROM scheduler WHERE id = 1"
    )];
    const bundles = new Map(Object.entries(parseJsonObject(row?.active_bundles_json)));
    if (this._txSchedulerSets) this._txBundles = bundles;
    return bundles;
  }

  _setActiveBundle(bundleId, bundle) {
    if (!this._txSchedulerSets) throw new Error("bundles change only inside _transactionSync");
    this._activeBundles().set(bundleId, bundle);
    this._txBundlesDirty = true;
  }

  _deleteActiveBundle(bundleId) {
    if (!this._txSchedulerSets) throw new Error("bundles change only inside _transactionSync");
    if (this._activeBundles().delete(bundleId)) this._txBundlesDirty = true;
  }

  _persistRowCount() {
    const sql = this._getSql();
    const packed = this._txPacked || null;
    const sets = [...(this._txSchedulerSets || [])];
    if (packed) this._flushPackedState(sql, packed, sets);
    this._drainRowCount();
    const pending = this._rowsUnflushed || 0;
    if (this._txPackedProvidersDirty) {
      const serialized = JSON.stringify(this._txPackedProviders);
      // The scheduler row contains other fields too. Keep provider data well below the
      // platform row limit; the combined row still needs a separate cutover size check.
      if (new TextEncoder().encode(serialized).length > 128 * 1024) {
        throw new Error("packed provider data exceeds safety limit");
      }
      sets.push({ assignment: "packed_providers_json = ?", params: [serialized] });
    }
    if (this._txBundlesDirty) {
      sets.push({
        assignment: "active_bundles_json = ?",
        params: [JSON.stringify(Object.fromEntries(this._txBundles))],
      });
    }
    // Written only when a route's ladder state changed (a tracked failure, or a success clearing
    // it): never on a healthy route's success, and always on this one accounting row.
    if (this._txRouteHealthDirty) {
      sets.push({
        assignment: "route_health_json = ?",
        params: [serializeRouteHealth(this._txRouteHealth)],
      });
    }
    // Read-only calls and idle braked ticks remain write-free.
    if (pending === 0 && sets.length === 0) return;
    // Completions may be the first writes after midnight. Preserve this transaction's writes
    // when rolling the rest of the daily scheduler counters, and count the rollover itself.
    this._rollUtcDayIfNeeded(this._transactionNow);
    this._rowsUnflushed = pending;
    this._drainRowCount();
    const rows = this._takeUnflushedRows();
    // scheduler has no secondary indexes: updating this singleton writes exactly one row, with
    // every staged scheduler change riding on it. Use the raw handle so the accounting write is
    // included once without recursive flushing.
    const cursor = this.sql.exec(
      `UPDATE scheduler SET rows_written_today = rows_written_today + ?${
        sets.map(({ assignment }) => `, ${assignment}`).join("")
      } WHERE id = 1`,
      rows + 1,
      ...sets.flatMap(({ params }) => params)
    );
    for (const _row of cursor) {} // Finalize the real runtime's billed-row cursor.
    this._addLogRows(Number(cursor.rowsWritten) || 0);
  }

  /** Persisted billed rows plus writes in the current, still-open synchronous transaction. */
  _rowsWrittenToday(sched) {
    const persisted =
      sched && sched.utc_day === this._currentUtcDay(Date.now())
        ? Number(sched.rows_written_today) || 0
        : 0;
    return persisted + (this._rowsUnflushed || 0) + (this._txPacked?.shardDirty.size || 0);
  }

  /** Operator repair: raise today's estimate from a dated platform/log observation. */
  async reconcileRowBudget({ utc_day, minimum_rows_written, observed_through_at, reason }, now = Date.now()) {
    const today = this._currentUtcDay(now);
    if (
      utc_day !== today ||
      !Number.isSafeInteger(minimum_rows_written) || minimum_rows_written < 0 ||
      minimum_rows_written > DO_ROWS_WRITTEN_PLATFORM_LIMIT ||
      !Number.isSafeInteger(observed_through_at) || observed_through_at > now ||
      observed_through_at < Date.parse(`${today}T00:00:00Z`) ||
      typeof reason !== "string" || reason.length < 1 || reason.length > 500
    ) {
      return { ok: false, error: "bad_request", detail: "A bounded current-day observation is required" };
    }
    const result = this._transactionSync(() => {
      const sched = this._rollUtcDayIfNeeded(now);
      const before = this._rowsWrittenToday(sched);
      if (minimum_rows_written > before) {
        this._getSql().exec(
          "UPDATE scheduler SET rows_written_today = MAX(rows_written_today, ?) WHERE id = 1",
          minimum_rows_written
        );
      }
      return { ok: true, utc_day, before, minimum_rows_written, observed_through_at, reason };
    });
    result.rows_written_today = this._readRowsWrittenToday();
    console.log(JSON.stringify({ event: "do_row_budget_reconciled", ...result }));
    return result;
  }

  static PACKED_LIMIT_BOUNDS = Object.freeze({
    maxJobs: 50_000, maxModelRows: 500_000, maxGroups: 10_000, maxProviders: 64, maxStateRows: 10_000,
    reserveOtherWrites: 50_000,
  });

  static validatePackedLimits(limits) {
    const bounds = LLMSchedulerDO.PACKED_LIMIT_BOUNDS;
    if (!limits || typeof limits !== "object" || Array.isArray(limits)) return null;
    const out = {};
    for (const [key, max] of Object.entries(bounds)) {
      const value = limits[key];
      if (!Number.isSafeInteger(value) || value < (key === "reserveOtherWrites" ? 0 : 1) || value > max) return null;
      out[key] = value;
    }
    return out;
  }

  /** Which representation is authoritative for each ledger (read-only). */
  async packedAuthority() {
    const [row] = [...this._getSql().exec(
      "SELECT compact_queue_active, packed_providers_active, packed_state_active FROM scheduler WHERE id = 1"
    )];
    return {
      compact_queue: row?.compact_queue_active === 1,
      packed_providers: row?.packed_providers_active === 1,
      packed_state: row?.packed_state_active === 1,
    };
  }

  /**
   * Operator RPC: switch to packed authority. Refuses unless a drained global pause is in effect
   * (see _compactMigrationContext) and the whole move fits the write reserve. All-or-nothing.
   */
  async packedCutover(limits, now = Date.now()) {
    return this._packedSwitch(limits, now, "cutover");
  }

  async packedRollback(limits, now = Date.now()) {
    return this._packedSwitch(limits, now, "rollback");
  }

  _packedSwitch(rawLimits, now, direction) {
    const limits = LLMSchedulerDO.validatePackedLimits(rawLimits);
    if (!limits) return { ok: false, error: "bad_request", detail: "Bounded integer limits are required" };
    try {
      const summary = this._transactionSync(() => direction === "cutover"
        ? this._stagePackedCutover(now, limits) : this._stagePackedRollback(now, limits));
      console.log(JSON.stringify({ event: `packed_state_${direction}`, ...summary }));
      return { ok: true, direction, ...summary };
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      console.error(JSON.stringify({ event: `packed_state_${direction}_failed`, detail }));
      return { ok: false, error: `${direction}_refused`, detail };
    }
  }

  /** Read-only variant for handlers that do not otherwise touch the scheduler row. */
  _readRowsWrittenToday() {
    const sched = [...this._getSql().exec(
      "SELECT utc_day, rows_written_today FROM scheduler WHERE id = 1"
    )][0];
    return this._rowsWrittenToday(sched);
  }

  // Effective row thresholds are clamped to the account-safe stop, leaving rows for account
  // peers and counter drift. The claim path applies an additional projection for already-active
  // work and the next bundle. Optional row-writing operations stop at the same safe boundary;
  // in-flight completions, retries, and safety pauses remain allowed.
  _enqueueRowStop() {
    return Math.min(
      this._envInt("DO_ROWS_ENQUEUE_STOP", 90000),
      this._accountRowsStop()
    );
  }

  _claimRowStop() {
    return Math.min(
      this._envInt("DO_ROWS_CLAIM_STOP", 97000),
      this._accountRowsStop()
    );
  }

  _optionalRowStop() {
    return Math.min(
      this._envInt("DO_ROWS_OPTIONAL_STOP", 99000),
      this._accountRowsStop()
    );
  }

  _accountRowsStop() {
    return DO_ROWS_WRITTEN_PLATFORM_LIMIT -
      this._envInt("DO_ROWS_ACCOUNT_RESERVE", DO_ROWS_ACCOUNT_RESERVE);
  }

  /** Emit a rate-limited breadcrumb when a soft row cap actually defers work. */
  _logRowBudgetStop(gate, details = {}) {
    const now = Date.now();
    const lastByGate = this._rowBudgetStopLogAt || (this._rowBudgetStopLogAt = new Map());
    const last = lastByGate.get(gate) || 0;
    if (now - last < 5 * 60_000) return;
    lastByGate.set(gate, now);

    let rowsWrittenToday = details.rows_written_today;
    if (rowsWrittenToday === undefined) {
      try {
        rowsWrittenToday = this._readRowsWrittenToday();
      } catch {
        rowsWrittenToday = null;
      }
    }
    const accountSafeStop = this._accountRowsStop();
    console.warn(JSON.stringify({
      event: "do_row_budget_stop",
      gate,
      rows_written_today: rowsWrittenToday,
      rows_to_account_limit: rowsWrittenToday === null
        ? null
        : DO_ROWS_WRITTEN_PLATFORM_LIMIT - rowsWrittenToday,
      rows_to_account_safe_stop: rowsWrittenToday === null
        ? null
        : accountSafeStop - rowsWrittenToday,
      account_reserve_rows: DO_ROWS_WRITTEN_PLATFORM_LIMIT - accountSafeStop,
      enqueue_stop: this._enqueueRowStop(),
      claim_stop: this._claimRowStop(),
      optional_stop: this._optionalRowStop(),
      account_safe_stop: accountSafeStop,
      ...details,
    }));
  }

  _rowBudgetSnapshot(sched) {
    const rows = this._rowsWrittenToday(sched);
    return {
      rows_written_today: rows,
      account_reserve_rows: DO_ROWS_WRITTEN_PLATFORM_LIMIT - this._accountRowsStop(),
      account_safe_stop: this._accountRowsStop(),
      enqueue_stop: this._enqueueRowStop(),
      claim_stop: this._claimRowStop(),
      optional_stop: this._optionalRowStop(),
      enqueue_open: rows < this._enqueueRowStop(),
      claims_open: rows < this._claimRowStop(),
    };
  }

  /**
   * Queued jobs for one lane, counted up to `limit`.
   *
   * The count reads one index row per queued job, so a lane at its cap cost `limit` reads on every
   * enqueue and every ingress preflight. A producer hammering a full 1,402-job queue read ~6M rows
   * in a day (2026-12-02), most of the free tier's 5M. The answer is remembered under the queue's
   * generation -- the UTC day, today's billed-row tally and the total queued counter -- the same
   * key `stats` uses for its per-lane pending map. Every queue mutation (enqueue, lease, retire)
   * lands a scheduler write that moves it, and a refused enqueue writes nothing, so a hit is
   * exact: no timer, no stale answer in either direction.
   */
  _purposeQueuedCount(sql, purpose, limit, sched) {
    // Fold this transaction's writes so far into the generation: a supersede earlier in a batch
    // moves a job between lanes without a scheduler write yet, and must miss the cache.
    this._drainRowCount();
    const generation = `${sched?.utc_day}:${this._rowsWrittenToday(sched)}:${Number(sched?.queued_job_count) || 0}`;
    const cache = (this._purposeCountCache ||= new Map());
    const hit = cache.get(purpose);
    if (hit && hit.generation === generation && hit.limit === limit) return hit.count;
    const count = [...sql.exec(
      "SELECT COUNT(*) AS count FROM (SELECT 1 FROM jobs WHERE state = 'queued' AND purpose = ? LIMIT ?)",
      purpose,
      limit
    )][0]?.count || 0;
    cache.set(purpose, { generation, limit, count });
    return count;
  }

  /**
   * Read-only admission preflight for producers (`GET /v2/ingress-status`): would a new job for
   * `purpose` be admitted right now? Producers call this before building prompts and staging
   * payloads, so a closed day costs them one request instead of a whole run of work the Worker
   * would reject. Advisory only -- enqueueBatch re-checks every condition, since the window can
   * close between this call and the enqueue. Writes nothing, including across a UTC rollover
   * (yesterday's counters simply read as zero).
   */
  async ingressStatus(purpose, now = Date.now()) {
    const sql = this._getSql();
    const today = this._currentUtcDay(now);
    const sched = [...sql.exec(
      `SELECT utc_day, jobs_ingested_today, ingress_write_units_today, rows_written_today,
              queued_job_count
         FROM scheduler WHERE id = 1`
    )][0] || {};
    const sameDay = sched.utc_day === today;
    const rowBudget = this._rowBudgetSnapshot(sched);
    const jobsToday = sameDay ? Number(sched.jobs_ingested_today) || 0 : 0;
    const unitsToday = sameDay ? Number(sched.ingress_write_units_today) || 0 : 0;
    const queued = Number(sched.queued_job_count) || 0;
    const maxQueued = this._maxQueuedJobs();
    const maxJobs = this._maxJobsPerUtcDay();
    const reasons = [];
    if (!rowBudget.enqueue_open) {
      reasons.push("daily_row_budget");
      this._logRowBudgetStop("ingress_preflight", rowBudget);
    }
    if (queued >= maxQueued) reasons.push("queue_full");
    if (jobsToday >= maxJobs) reasons.push("daily_cap_exceeded");

    let lane = null;
    if (purpose) {
      const reservations = this._ingressPurposeReservations();
      const config = Object.hasOwn(reservations, purpose) ? reservations[purpose] : null;
      if (!config) {
        reasons.push("purpose_not_registered");
      } else {
        const usage = new Map(
          sameDay
            ? [...sql.exec(
              "SELECT purpose, write_units FROM ingress_purpose WHERE utc_day = ?",
              today
            )].map((row) => [row.purpose, Number(row.write_units) || 0])
            : []
        );
        const used = usage.get(purpose) || 0;
        const daily = Number(config.daily_write_units);
        const otherReservations = Object.entries(reservations).reduce((sum, [other, cfg]) => {
          if (other === purpose || other.startsWith("_")) return sum;
          const reserved = Number(cfg?.reserved_write_units);
          if (!Number.isFinite(reserved) || reserved <= 0) return sum;
          return sum + Math.max(0, reserved - (usage.get(other) || 0));
        }, 0);
        const globalAvailable =
          this._maxIngressWriteUnitsPerUtcDay() -
          this._withheldReservationUnits(otherReservations, now) -
          unitsToday;
        const laneAvailable = Number.isFinite(daily) && daily >= 0 ? daily - used : Infinity;
        // The smallest job this lane submits (compiled from its model list); 3 + 1 by default.
        const minUnits = Number(config.write_units_per_job) || 4;
        if (laneAvailable < minUnits) reasons.push("purpose_write_budget_exceeded");
        if (globalAvailable < minUnits) reasons.push("ingress_write_budget_reserved");
        const maxQueuedForPurpose = Number(config.max_queued_jobs);
        let queuedForPurpose = null;
        if (Number.isFinite(maxQueuedForPurpose) && maxQueuedForPurpose > 0) {
          queuedForPurpose = this._purposeQueuedCount(sql, purpose, Math.floor(maxQueuedForPurpose), sched);
          if (queuedForPurpose >= maxQueuedForPurpose) reasons.push("purpose_queue_full");
        }
        lane = {
          write_units_used: used,
          daily_write_units: Number.isFinite(daily) ? daily : null,
          write_units_available: Math.max(0, Math.min(laneAvailable, globalAvailable)),
          queued_jobs: queuedForPurpose,
          max_queued_jobs: Number.isFinite(maxQueuedForPurpose) && maxQueuedForPurpose > 0
            ? maxQueuedForPurpose
            : null,
        };
      }
    }
    return {
      open: reasons.length === 0,
      reasons,
      purpose: purpose || null,
      row_budget: rowBudget,
      queued_jobs: queued,
      max_queued_jobs: maxQueued,
      jobs_ingested_today: jobsToday,
      max_jobs_per_day: maxJobs,
      lane,
    };
  }

  /** Global cap on queued jobs: new work is refused once this many are waiting. */
  _maxQueuedJobs() {
    return this._envInt("MAX_QUEUED_JOBS", 20000);
  }

  /**
   * Read-only cold-start check. Durable Object constructors run after eviction, so repeating
   * schema DDL and compatibility migrations on every activation can spend billed writes before
   * an RPC has a chance to apply its daily write guard. Only skip initialization when the live
   * schema, its one-time data migration, and its query-critical indexes/triggers are current.
   */
  _inspectCurrentSchema() {
    const sql = this._getSql();
    if (!sql) return { current: false, existingTables: 0, missing: ["SQL storage"] };

    const objects = new Map(
      [...sql.exec("SELECT type, name, sql FROM sqlite_master")].map((row) => [
        `${row.type}:${row.name}`,
        row,
      ])
    );
    const existingTables = CURRENT_SCHEMA_TABLES.filter((name) =>
      objects.has(`table:${name}`)
    ).length;
    const missing = [];

    for (const table of CURRENT_SCHEMA_TABLES) {
      if (!objects.has(`table:${table}`)) missing.push(`table:${table}`);
    }
    const tableColumns = new Map();
    for (const [table, columns] of Object.entries(CURRENT_SCHEMA_ADDED_COLUMNS)) {
      if (!objects.has(`table:${table}`)) continue;
      const present = new Set([...sql.exec(`PRAGMA table_info(${table})`)].map((row) => row.name));
      tableColumns.set(table, present);
      for (const column of columns) {
        if (!present.has(column)) missing.push(`column:${table}.${column}`);
      }
    }

    const schedulerColumns = tableColumns.get("scheduler");
    const scheduler = schedulerColumns?.has("mistral_latest_migrated")
      ? [...sql.exec(`SELECT mistral_latest_migrated${schedulerColumns.has("compact_queue_active")
        ? ", compact_queue_active" : ""}${schedulerColumns.has("packed_state_active")
        ? ", packed_state_active" : ""} FROM scheduler WHERE id = 1`)][0]
      : null;
    const compactActive = scheduler?.compact_queue_active === 1;
    const packedActive = schedulerColumns?.has("packed_state_active") && scheduler != null &&
      scheduler.packed_state_active !== 0;
    if (packedActive && scheduler.packed_state_active !== 1) {
      missing.push("invalid:packed_state_active");
    }
    if (packedActive && !objects.has("table:packed_telemetry")) missing.push("table:packed_telemetry");
    for (const [type, name] of CURRENT_SCHEMA_OBJECTS) {
      if (compactActive && name === "trg_jobs_priority_sync") continue;
      if (!objects.has(`${type}:${name}`)) missing.push(`${type}:${name}`);
    }
    if (compactActive) {
      for (const [type, name] of [["table", "compact_queue"], ["table", "compact_groups"],
        ["trigger", "trg_compact_priority_sync"]]) {
        if (!objects.has(`${type}:${name}`)) missing.push(`${type}:${name}`);
      }
      for (const [name, primaryKey] of [["compact_queue", ["model_set", "priority", "created_at", "job_id"]],
        ["compact_groups", ["model", "model_set"]]]) {
        const table = objects.get(`table:${name}`);
        if (!table) continue;
        const columns = [...sql.exec(`PRAGMA table_info(${name})`)];
        const actualKey = columns.filter(column => column.pk > 0)
          .sort((a, b) => a.pk - b.pk).map(column => column.name);
        if (!/WITHOUT\s+ROWID/i.test(String(table.sql)) ||
            JSON.stringify(actualKey) !== JSON.stringify(primaryKey)) {
          missing.push(`table-shape:${name}`);
        }
      }
      const compactTrigger = objects.get("trigger:trg_compact_priority_sync");
      if (compactTrigger && !/compact_queue/i.test(String(compactTrigger.sql))) {
        missing.push("trigger-shape:trg_compact_priority_sync");
      }
      if (objects.has("trigger:trg_jobs_priority_sync")) missing.push("retired-trigger:trg_jobs_priority_sync");
    }
    for (const [type, name] of RETIRED_SCHEMA_OBJECTS) {
      if (objects.has(`${type}:${name}`)) missing.push(`retired-${type}:${name}`);
    }

    const priorityTrigger = objects.get("trigger:trg_jobs_priority_sync");
    if (priorityTrigger && !/queue_models/.test(String(priorityTrigger.sql))) {
      missing.push("trigger-shape:trg_jobs_priority_sync queue_models");
    }

    const jobModels = objects.get("table:job_models");
    if (jobModels && !/WITHOUT\s+ROWID/i.test(String(jobModels.sql))) {
      missing.push("table-shape:job_models WITHOUT ROWID");
    }

    if (scheduler?.mistral_latest_migrated !== 1) {
      missing.push("migration:mistral_latest_migrated");
    }

    return { current: missing.length === 0, existingTables, missing, compactActive, packedActive };
  }

  _runSchemaInitStep(label, work) {
    try {
      return work();
    } catch (error) {
      const detail = error instanceof Error
        ? `${error.name}: ${error.message}${error.stack ? `\n${error.stack}` : ""}`
        : String(error);
      console.error(`LLMSchedulerDO schema initialization failed at ${label}: ${detail}`);
      throw error;
    }
  }

  _initSchema() {
    const sql = this._getSql();
    if (!sql) return;

    this._runSchemaInitStep("create base tables, indexes, and trigger", () => sql.exec(`
      CREATE TABLE IF NOT EXISTS jobs (
        id                          TEXT PRIMARY KEY,
        idempotency_key             TEXT NOT NULL UNIQUE,
        request_digest              TEXT NOT NULL,
        provider_idempotency_key    TEXT,
        state                       TEXT NOT NULL CHECK (state IN
                                       ('queued','leased','unknown_attempt','completed','retryable',
                                        'failed','purge_pending')),
        priority                    INTEGER NOT NULL DEFAULT 1 CHECK (priority IN (0,1)),
        purpose                     TEXT NOT NULL DEFAULT '',
        policy_json                 TEXT NOT NULL,
        prompt_family               TEXT NOT NULL,
        input_token_estimate        INTEGER NOT NULL,
        max_output_token_estimate   INTEGER NOT NULL,
        payload_key                 TEXT NOT NULL,
        result_key                  TEXT,
        terminal_reason             TEXT,
        terminal_catalog_digest     TEXT,
        terminal_diagnostic         TEXT,
        lease_token                 TEXT,
        lease_route_id              TEXT,
        lease_expires_at            INTEGER,
        bundle_id                   TEXT,
        attempts                    INTEGER NOT NULL DEFAULT 0,
        schema_retry_count          INTEGER NOT NULL DEFAULT 0,
        transient_retry_count       INTEGER NOT NULL DEFAULT 0,
        payload_read_failures       INTEGER NOT NULL DEFAULT 0,
        token_reservation           INTEGER NOT NULL DEFAULT 0,
        reservation_rpm_window_start INTEGER NOT NULL DEFAULT 0,
        reservation_rpd_day_key     TEXT NOT NULL DEFAULT '',
        reservation_tpm_window_start INTEGER NOT NULL DEFAULT 0,
        queue_models                TEXT,
        size_excluded_routes        TEXT,
        quota_excluded_routes       TEXT,
        response_timeout_routes     TEXT,
        busy_ms                     INTEGER NOT NULL DEFAULT 0,
        route_turns                 TEXT,
        created_at                  INTEGER NOT NULL,
        updated_at                  INTEGER NOT NULL
      );
      -- The terminal-history state index on jobs. Every state-filtered query seeks on it: purgePendingBatch
      -- and terminalFeed by (state, updated_at[, id]) -- an (state, priority, created_at) index
      -- forced them to read EVERY completed/failed row (60,189 -> 367 VDBE ops at 6,000 terminal
      -- jobs, the 2026-08-27 rows-read overage) -- and the queued/leased lookups by state alone.
      --
      -- Each index on jobs is a billed row written on every insert and every state change, and a
      -- job changes state ~4 times. Except for the queued-only purpose index, jobs carries none beyond
      -- its id/idempotency_key uniqueness. Three were dropped on 2026-09-23 (see _initSchema):
      -- (state, updated_at), an exact prefix of this one; (state, priority, created_at), obsolete
      -- since job_models took over admission ordering; and (purpose, state, created_at), which no
      -- query used. Measured under workerd: 44.3 -> 30.3 billed rows per completed job.
      CREATE INDEX IF NOT EXISTS idx_jobs_state_updated_id
        ON jobs (state, updated_at, id);

      -- A queued job can be compatible with more than one model. This small index is the
      -- scheduler's route-independent work index: admission asks for a few jobs belonging to a
      -- capacity-ranked model rather than reading an arbitrary prefix of the whole queue.
      --
      -- Clustered on the admission scan order (WITHOUT ROWID), so the claim reads it directly and
      -- an insert writes one billed row. There is deliberately no job_id index (2026-10-07): it
      -- cost a billed row per job and model at enqueue. A job records the models it is indexed
      -- under in jobs.queue_models (written by the statement that already writes its row), and
      -- every delete seeks the full primary key from it. Coordinators created before 2026-09-23
      -- are rebuilt into this shape by _migrateJobModelsClustered.
      CREATE TABLE IF NOT EXISTS job_models (
        job_id      TEXT NOT NULL,
        model       TEXT NOT NULL,
        priority    INTEGER NOT NULL,
        created_at  INTEGER NOT NULL,
        PRIMARY KEY (model, priority, created_at, job_id)
      ) WITHOUT ROWID;

      CREATE TABLE IF NOT EXISTS routes (
        route_id                TEXT PRIMARY KEY,
        rpm_window_start        INTEGER NOT NULL DEFAULT 0,
        rpm_count               INTEGER NOT NULL DEFAULT 0,
        rpd_window_start        INTEGER NOT NULL DEFAULT 0,
        rpd_count               INTEGER NOT NULL DEFAULT 0,
        rpd_day_key             TEXT NOT NULL DEFAULT '',
        tpm_window_start        INTEGER NOT NULL DEFAULT 0,
        tpm_reserved            INTEGER NOT NULL DEFAULT 0,
        full_token_budget       REAL NOT NULL DEFAULT 0,
        token_budget_updated_at INTEGER NOT NULL DEFAULT 0,
        provisional_reservation INTEGER NOT NULL DEFAULT 0,
        settled_usage           INTEGER NOT NULL DEFAULT 0,
        cost_accumulated         REAL NOT NULL DEFAULT 0,
        throttle_streak          INTEGER NOT NULL DEFAULT 0,
        last_provider_status     INTEGER,
        blocked_until            INTEGER,
        buffer_seconds           REAL NOT NULL DEFAULT 0,
        buffer_updated_at        INTEGER NOT NULL DEFAULT 0,
        payment_required_streak  INTEGER NOT NULL DEFAULT 0,
        upstream_capacity_streak INTEGER NOT NULL DEFAULT 0,
        last_failure_class       TEXT NOT NULL DEFAULT ''
      );

      CREATE TABLE IF NOT EXISTS providers (
        provider                TEXT PRIMARY KEY,
        tpm_window_start        INTEGER NOT NULL DEFAULT 0,
        tpm_reserved            INTEGER NOT NULL DEFAULT 0,
        full_token_budget       REAL NOT NULL DEFAULT 0,
        token_budget_updated_at INTEGER NOT NULL DEFAULT 0
      );

      -- Per (UTC day, lane, route) attempt usage for /v2/stats usage_today, folded from each
      -- completeBatch: one billed row per lane/route per completion instead of a row per attempt
      -- (insert, completion upsert and retention delete: ~3 billed rows per attempt). The value
      -- lists keep the day's exact percentiles up to ATTEMPT_USAGE_SAMPLE_CAP calls per cell.
      -- Per-attempt failure detail goes to Workers Logs (the attempt_outcome event) instead.
      CREATE TABLE IF NOT EXISTS attempt_usage (
        utc_day                 TEXT    NOT NULL,
        purpose                 TEXT    NOT NULL,
        route_id                TEXT    NOT NULL,
        calls                   INTEGER NOT NULL DEFAULT 0,
        measured_calls          INTEGER NOT NULL DEFAULT 0,
        measured_input_calls    INTEGER NOT NULL DEFAULT 0,
        reserved_sum            INTEGER NOT NULL DEFAULT 0,
        over_reservation_calls  INTEGER NOT NULL DEFAULT 0,
        slow_calls              INTEGER NOT NULL DEFAULT 0,
        max_duration_ms         INTEGER NOT NULL DEFAULT 0,
        outputs_json            TEXT    NOT NULL DEFAULT '[]',
        input_ratios_json       TEXT    NOT NULL DEFAULT '[]',
        PRIMARY KEY (utc_day, purpose, route_id)
      ) WITHOUT ROWID;

      CREATE TABLE IF NOT EXISTS estimates (
        key                     TEXT PRIMARY KEY,
        margin_tokens           INTEGER NOT NULL,
        sample_count            INTEGER NOT NULL DEFAULT 0,
        recent_observed_summary TEXT,
        updated_at              INTEGER NOT NULL
      );

      CREATE TABLE IF NOT EXISTS scheduler (
        id                                  INTEGER PRIMARY KEY CHECK (id = 1),
        utc_day                             TEXT NOT NULL,
        bundle_count_today                  INTEGER NOT NULL DEFAULT 0,
        jobs_ingested_today                 INTEGER NOT NULL DEFAULT 0,
        decision_batch_stats_json           TEXT NOT NULL DEFAULT '{}',
        queued_job_count                    INTEGER NOT NULL DEFAULT 0,
        queued_job_count_initialized        INTEGER NOT NULL DEFAULT 0,
        ingress_write_units_today           INTEGER NOT NULL DEFAULT 0,
        rows_written_today                  INTEGER NOT NULL DEFAULT 0,
        claim_empty_count_today             INTEGER NOT NULL DEFAULT 0,
        completed_today                     INTEGER NOT NULL DEFAULT 0,
        failed_today                         INTEGER NOT NULL DEFAULT 0,
        retried_today                        INTEGER NOT NULL DEFAULT 0,
        hourly_burndown_json                 TEXT NOT NULL DEFAULT '[]',
        claim_reason_counts_json            TEXT NOT NULL DEFAULT '{}',
        last_claim_at                       INTEGER,
        last_claim_result                   TEXT NOT NULL DEFAULT '',
        last_claim_reason                   TEXT NOT NULL DEFAULT '',
        last_claim_diagnostics_json         TEXT NOT NULL DEFAULT '{}',
        last_empty_claim_diagnostics_json   TEXT NOT NULL DEFAULT '{}',
        catalog_digest                      TEXT,
        catalog_rescue_cursor               TEXT,
        catalog_rescue_complete             INTEGER NOT NULL DEFAULT 0,
        cleanup_cursor                      TEXT,
        next_maintenance_alarm_at           INTEGER,
        -- Active bundles by id (see _activeBundles): at most MAX_ACTIVE_BUNDLES entries, written
        -- by the accounting UPDATE each claim and completion already make.
        active_bundles_json                 TEXT NOT NULL DEFAULT '{}',
        recovery_stats_json                 TEXT NOT NULL DEFAULT '{}',
        compact_queue_active                INTEGER NOT NULL DEFAULT 0,
        compact_group_cursor_json           TEXT,
        packed_providers_active             INTEGER NOT NULL DEFAULT 0,
        packed_providers_json               TEXT NOT NULL DEFAULT '{}',
        packed_state_active                 INTEGER NOT NULL DEFAULT 0,
        packed_routes_json                  TEXT NOT NULL DEFAULT '{}',
        packed_estimates_json               TEXT NOT NULL DEFAULT '{}',
        packed_leases_json                  TEXT NOT NULL DEFAULT '{}',
        -- Route health ladder (route_health.js): failing routes only, rides the accounting UPDATE.
        route_health_json                   TEXT NOT NULL DEFAULT '{}',
        -- Early slot release day ledger (early_release.js): rides the accounting UPDATE.
        early_release_json                  TEXT NOT NULL DEFAULT '{}',
        maintenance_json                    TEXT NOT NULL DEFAULT '{}',
        stats_pending_json                  TEXT NOT NULL DEFAULT '{}'
      );

      -- One small row per purpose/day makes ingress reservations durable without turning a
      -- batch admission check into a scan of the jobs table.  The global scheduler counter
      -- remains the circuit breaker; these rows keep bulk work from consuming capacity held for
      -- other feature lanes.
      CREATE TABLE IF NOT EXISTS ingress_purpose (
        utc_day                             TEXT NOT NULL,
        purpose                             TEXT NOT NULL,
        jobs_ingested                       INTEGER NOT NULL DEFAULT 0,
        write_units                         INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (utc_day, purpose)
      );

      -- Bounded per-class telemetry table (Initiative 20 / review/45 §20.7).
      -- Keyed so it can never grow with traffic (bounded at 65 routes * 9 classes
      -- * retention days).
      CREATE TABLE IF NOT EXISTS route_failures (
        utc_day       TEXT    NOT NULL,
        route_id      TEXT    NOT NULL,
        failure_class TEXT    NOT NULL,
        count         INTEGER NOT NULL DEFAULT 0,
        last_status   INTEGER,
        last_seen_at  INTEGER NOT NULL,
        -- output_budget_exhausted only: the output cap the last cut-off request carried, the
        -- tokens that reply held, and the largest such reply of the day.
        last_max_tokens_sent INTEGER,
        last_output_tokens   INTEGER,
        max_output_tokens    INTEGER,
        PRIMARY KEY (utc_day, route_id, failure_class)
      );

      -- Operator dispatch pauses (POST /v2/dispatch:pause). One row per active scope --
      -- 'global', 'provider:<name>' or 'route:<route_id>' -- so the table stays at a handful of
      -- rows. Every pause carries paused_until: a pause ends by itself, so a probe that crashes
      -- mid-run cannot leave production halted. Written only by pause/resume; the claim path reads
      -- an in-memory copy (see _pauseRows) and never touches this table per tick.
      CREATE TABLE IF NOT EXISTS dispatch_pause (
        scope         TEXT PRIMARY KEY,
        paused_until  INTEGER NOT NULL,
        reason        TEXT NOT NULL DEFAULT '',
        created_at    INTEGER NOT NULL
      );

      -- Keeps the model-queue index's ordering priority synchronized with a direct jobs.priority
      -- edit -- review/44 documents an operator promoting an already-queued job for
      -- recovery/testing as a direct SQLite edit through Cloudflare's dashboard Data Studio or
      -- wrangler dev's Local Explorer SQL Studio. job_models.priority is otherwise only ever set
      -- once, at enqueue/backfill time, so without this trigger such a promotion would silently
      -- never change admission order: the index row already exists, so backfill never revisits
      -- it either. A no-op UPDATE (0 rows matched) when the job isn't currently indexed -- e.g.
      -- already claimed -- is expected and harmless.
      ${CONTEXT_PROBE_SCHEMA}
      ${CONTEXT_MANUAL_SCHEMA}
      ${DECISION_BATCH_SCHEMA}
      ${JOB_PRIORITY_SYNC_TRIGGER}
    `));

    // CREATE TABLE IF NOT EXISTS only creates the table on its first-ever run for this DO
    // instance; it does not retroactively add a column introduced later (rpd_window_start/
    // rpd_count, added alongside Phase 2's claimDispatchWindow) to a `routes` table an earlier
    // deploy already created. Defensive, cheap, and a no-op on a fresh instance.
    this._ensureColumn("jobs", "terminal_reason", "TEXT");
    this._ensureColumn("jobs", "decision_batch_mode", "TEXT");
    this._ensureColumn("jobs", "terminal_catalog_digest", "TEXT");
    this._ensureColumn("jobs", "terminal_diagnostic", "TEXT");
    // Before the clustering migration and the trigger replacement below: both create the
    // priority trigger, whose body reads queue_models.
    this._ensureColumn("jobs", "queue_models", "TEXT");
    // When a claim first found every route refusing this queued job; NULL once a claim can route
    // it again. The stranding window runs on this, not on `created_at` (see `_strandInterval`).
    this._ensureColumn("jobs", "stranded_since", "INTEGER");
    // Routes that rejected this job for size (route_input_limit): a per-job exclusion, so the
    // requeued job moves to a sibling route without standing the route down for other jobs.
    this._ensureColumn("jobs", "size_excluded_routes", "TEXT");
    this._ensureColumn("jobs", "quota_excluded_routes", "TEXT");
    this._ensureColumn("jobs", "response_timeout_routes", "TEXT");
    this._ensureColumn("jobs", "busy_ms", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("jobs", "route_turns", "TEXT");
    this._runSchemaInitStep("cluster job_models", () => this._migrateJobModelsClustered());
    this._runSchemaInitStep("replace job priority trigger", () => {
      const [trigger] = [...sql.exec(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'trg_jobs_priority_sync'"
      )];
      if (trigger && /queue_models/.test(String(trigger.sql))) return;
      sql.exec(`DROP TRIGGER IF EXISTS trg_jobs_priority_sync; ${JOB_PRIORITY_SYNC_TRIGGER}`);
    });
    this._runSchemaInitStep("retire legacy job_models index", () =>
      this._retireLegacyJobModelsIndex()
    );
    this._ensureColumn("routes", "rpd_window_start", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("routes", "rpd_count", "INTEGER NOT NULL DEFAULT 0");
    // Daily quotas reset on the provider's calendar day, not 24h after first use.
    for (const [column, definition] of Object.entries(ROUTE_QUOTA_COLUMNS)) {
      this._ensureColumn("routes", column, definition);
    }
    this._ensureColumn("routes", "rpd_day_key", "TEXT NOT NULL DEFAULT ''");
    this._ensureColumn("routes", "payment_required_streak", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("routes", "upstream_capacity_streak", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("routes", "last_failure_class", "TEXT NOT NULL DEFAULT ''");
    // buffer_seconds needs a timestamp to decay against; without one it was a permanent kill
    // switch (see pacing.js's effectiveBufferSeconds). Existing rows get 0, which reads as
    // "fully elapsed" -- deliberately, since those are the routes stuck under the old behaviour.
    this._ensureColumn("routes", "buffer_updated_at", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("jobs", "token_reservation", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("jobs", "purpose", "TEXT NOT NULL DEFAULT ''");
    // Purpose counts must seek a covering index, including on upgrades from older schemas.
    sql.exec("CREATE INDEX IF NOT EXISTS idx_jobs_queued_purpose ON jobs (purpose) WHERE state = 'queued'");
    // Backup-model gating (routes.js's backupModelsActive) reads this alongside `attempts`; an
    // already-provisioned DO's existing rows get 0, same as a freshly-created job.
    this._ensureColumn("jobs", "schema_retry_count", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("jobs", "transient_retry_count", "INTEGER NOT NULL DEFAULT 0");
    // Storage read failures are counted apart from provider waits, which have no limit.
    this._ensureColumn("jobs", "payload_read_failures", "INTEGER NOT NULL DEFAULT 0");
    // The per-attempt journal (2026-10-07): attempt_usage replaces it. Dropping a table bills no
    // rows (measured under workerd), unlike pruning a week of attempts one billed row each.
    this._runSchemaInitStep("drop retired attempts table", () =>
      sql.exec("DROP TABLE IF EXISTS attempts")
    );
    // The route's own rpm/rpd/tpm window identity AT CLAIM TIME, so a non-consuming refund
    // (completeBatch) can tell whether the route's current window is still the one this
    // reservation actually counted against, or whether it has since rolled over (see
    // claimDispatchWindow's write site and completeBatch's refund for the full reasoning).
    // Existing leased rows get '' / 0, which never matches a real window identity -- exactly the
    // conservative direction: an in-flight reservation from before this migration simply skips
    // the counter decrement on refund rather than risking a wrong one.
    this._ensureColumn("jobs", "reservation_rpm_window_start", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("jobs", "reservation_rpd_day_key", "TEXT NOT NULL DEFAULT ''");
    this._ensureColumn("jobs", "reservation_tpm_window_start", "INTEGER NOT NULL DEFAULT 0");
    // Retired secondary indexes on jobs (2026-09-23): each cost a billed row on every insert and
    // state change, and no query needs them -- see the idx_jobs_state_updated_id comment. Dropping
    // an index is a schema change, not a row write.
    for (const index of [
      "idx_jobs_state_updated",
      "idx_jobs_state_priority_created",
      "idx_jobs_purpose_state_created",
      // Went with the attempts table it indexed (dropped above).
      "idx_attempts_created",
    ]) {
      this._runSchemaInitStep(`drop retired index ${index}`, () =>
        sql.exec(`DROP INDEX IF EXISTS ${index}`)
      );
    }
    this._ensureColumn("scheduler", "catalog_digest", "TEXT");
    this._ensureColumn("scheduler", "catalog_rescue_cursor", "TEXT");
    this._ensureColumn("scheduler", "catalog_rescue_complete", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("scheduler", "ingress_write_units_today", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("scheduler", "decision_batch_stats_json", "TEXT NOT NULL DEFAULT '{}'");
    // A recurring producer snapshot needs the queue depth, but COUNT(*) over a retained queue
    // makes that diagnostic proportional to backlog. These two columns turn it into a singleton
    // scheduler-row read. Existing DOs initialize exactly once on their next mutating RPC or
    // snapshot; fresh DOs start at zero and explicit deltas (see the note below) maintain it.
    this._ensureColumn("scheduler", "queued_job_count", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("scheduler", "queued_job_count_initialized", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("scheduler", "claim_empty_count_today", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("scheduler", "completed_today", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("scheduler", "failed_today", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("scheduler", "retried_today", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("scheduler", "hourly_burndown_json", "TEXT NOT NULL DEFAULT '[]'");
    this._ensureColumn("scheduler", "lease_count_today", "INTEGER NOT NULL DEFAULT 0");
    const addedRowCounter = this._ensureColumn(
      "scheduler",
      "rows_written_today",
      "INTEGER NOT NULL DEFAULT 0"
    );
    this._ensureColumn("scheduler", "claim_reason_counts_json", "TEXT NOT NULL DEFAULT '{}'");
    this._ensureColumn("scheduler", "last_claim_at", "INTEGER");
    this._ensureColumn("scheduler", "last_claim_result", "TEXT NOT NULL DEFAULT ''");
    this._ensureColumn("scheduler", "last_claim_reason", "TEXT NOT NULL DEFAULT ''");
    this._ensureColumn("scheduler", "last_claim_diagnostics_json", "TEXT NOT NULL DEFAULT '{}'");
    this._ensureColumn("scheduler", "last_empty_claim_diagnostics_json", "TEXT NOT NULL DEFAULT '{}'");
    this._ensureColumn("route_failures", "last_max_tokens_sent", "INTEGER");
    this._ensureColumn("route_failures", "last_output_tokens", "INTEGER");
    this._ensureColumn("route_failures", "max_output_tokens", "INTEGER");
    // The queued-job counter used to be maintained by three per-row triggers, which cost a billed
    // row on every insert, lease and requeue (~2 per job). It is now maintained explicitly inside
    // scheduler UPDATEs the hot paths already make (enqueue, claim, completion requeues, cancels,
    // schema retries), and recounted exactly once an hour by scheduled cleanup
    // (recountQueuedJobs), which also heals rare paths and direct Data Studio edits. The count is diagnostic only (stats and
    // the empty-claim reason), never an admission input.
    for (const trigger of [
      "trg_jobs_queued_count_insert",
      "trg_jobs_queued_count_delete",
      "trg_jobs_queued_count_state",
    ]) {
      this._runSchemaInitStep(`drop retired trigger ${trigger}`, () =>
        sql.exec(`DROP TRIGGER IF EXISTS ${trigger}`)
      );
    }
    // The job_models_backfill_*/legacy_retryable_recovery_*/migration_*_today columns that used to
    // be retrofitted here were the one-time compatibility migration's own bookkeeping (review/44's
    // "Durable Objects rows-read overage retrospective"). Both migrations completed in production
    // (confirmed 2026-08-28 via a Data Studio query showing both *_complete flags = 1) and their
    // code was retired; the columns themselves are left in place on already-migrated `scheduler`
    // rows rather than dropped -- an unused column on a single-row table costs nothing, and
    // ALTER TABLE ... DROP COLUMN against live production data is an unnecessary risk for zero
    // benefit.

    const today = new Date().toISOString().slice(0, 10);
    const existing = this._runSchemaInitStep("inspect scheduler row", () =>
      [...sql.exec("SELECT id FROM scheduler WHERE id = 1")]
    );
    if (existing.length === 0) {
      this._runSchemaInitStep("create scheduler row", () => sql.exec(
        `INSERT INTO scheduler (id, utc_day, bundle_count_today, jobs_ingested_today)
         VALUES (1, ?, 0, 0)`,
        today
      ));
    } else if (addedRowCounter) {
      this._runSchemaInitStep("seed daily row counter", () => this._seedRowCounter(today));
    }
    this._ensureColumn("scheduler", "mistral_latest_migrated", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("scheduler", "active_bundles_json", "TEXT NOT NULL DEFAULT '{}'");
    this._ensureColumn("scheduler", "recovery_stats_json", "TEXT NOT NULL DEFAULT '{}'");
    this._ensureColumn("scheduler", "compact_queue_active", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("scheduler", "compact_group_cursor_json", "TEXT");
    this._ensureColumn("scheduler", "packed_providers_active", "INTEGER NOT NULL DEFAULT 0");
    this._ensureColumn("scheduler", "packed_providers_json", "TEXT NOT NULL DEFAULT '{}'");
    for (const [column, definition] of Object.entries(PACKED_STATE_SCHEDULER_COLUMNS)) {
      this._ensureColumn("scheduler", column, definition);
    }
    for (const [column, definition] of Object.entries({
      ...ROUTE_HEALTH_SCHEDULER_COLUMNS, ...EARLY_RELEASE_SCHEDULER_COLUMNS,
      ...MAINTENANCE_SCHEDULER_COLUMNS,
    })) {
      this._ensureColumn("scheduler", column, definition);
    }
    this._runSchemaInitStep("move active bundles into the scheduler row", () =>
      this._migrateBundlesToScheduler()
    );
    this._runSchemaInitStep("migrate queued Mistral model aliases", () =>
      this._ensureMigratedJobModels()
    );
  }

  /**
   * One-time rebuild of a pre-2026-09-23 job_models (rowid table, PRIMARY KEY (job_id, model)
   * plus a separate (model, priority, created_at, job_id) index = 3 billed rows per insert) into
   * the clustered WITHOUT ROWID shape (2 rows per insert). job_models only ever holds QUEUED
   * work, so the copy is bounded by the queue (a few thousand rows, ~2 billed rows each, once).
   * Runs inside one transaction; the trigger that references job_models resolves by name at
   * execution time, so it keeps working across the swap.
   */
  _migrateJobModelsClustered() {
    const sql = this._getSql();
    const [row] = [...sql.exec(
      "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'job_models'"
    )];
    if (!row || /WITHOUT\s+ROWID/i.test(String(row.sql))) return;
    this._transactionSync(() => {
      sql.exec(`
        CREATE TABLE job_models_clustered (
          job_id      TEXT NOT NULL,
          model       TEXT NOT NULL,
          priority    INTEGER NOT NULL,
          created_at  INTEGER NOT NULL,
          PRIMARY KEY (model, priority, created_at, job_id)
        ) WITHOUT ROWID;
        INSERT OR IGNORE INTO job_models_clustered (job_id, model, priority, created_at)
          SELECT job_id, model, priority, created_at FROM job_models;
        DROP TRIGGER IF EXISTS trg_jobs_priority_sync;
        DROP TABLE job_models;
        ALTER TABLE job_models_clustered RENAME TO job_models;
        ${JOB_PRIORITY_SYNC_TRIGGER}
      `);
    });
  }

  /**
   * One-time move of the `bundles` table into scheduler.active_bundles_json (2026-10-07). Only
   * active bundles are carried over: a completed bundle was already deleted at completion, and an
   * expired one was kept only for retention to prune. Dropping the table bills no rows.
   */
  _migrateBundlesToScheduler() {
    const sql = this._getSql();
    const [table] = [...sql.exec(
      "SELECT 1 AS present FROM sqlite_master WHERE type = 'table' AND name = 'bundles'"
    )];
    if (!table) return;
    const active = {};
    for (const row of sql.exec("SELECT * FROM bundles WHERE state = 'active'")) {
      active[row.bundle_id] = bundleEntry(row);
    }
    this.ctx.storage.transactionSync(() => {
      sql.exec(
        "UPDATE scheduler SET active_bundles_json = ? WHERE id = 1",
        JSON.stringify(active)
      );
      sql.exec("DROP TABLE bundles");
    });
  }

  _ensureMigratedJobModels() {
    if (this._migratedJobModels) return;
    const sql = this._getSql();
    const schedulerRows = [...sql.exec("SELECT mistral_latest_migrated FROM scheduler WHERE id = 1")];
    if (schedulerRows.length > 0 && schedulerRows[0].mistral_latest_migrated === 1) {
      this._migratedJobModels = true;
      return;
    }
    sql.exec(`
      UPDATE OR IGNORE job_models SET model = 'mistral/mistral-medium-latest'
      WHERE model IN (
        'mistral/mistral-medium-2508',
        'mistral/mistral-medium-2505',
        'mistral/mistral-medium-3-5',
        'mistral-medium-2508',
        'mistral-medium-2505',
        'mistral-medium-3.5',
        'mistral-medium-latest'
      );
      DELETE FROM job_models WHERE model IN (
        'mistral/mistral-medium-2508',
        'mistral/mistral-medium-2505',
        'mistral/mistral-medium-3-5',
        'mistral-medium-2508',
        'mistral-medium-2505',
        'mistral-medium-3.5',
        'mistral-medium-latest'
      );
      UPDATE routes SET buffer_seconds = 0, buffer_updated_at = 0
      WHERE buffer_seconds > 0 AND buffer_updated_at = 0;
      UPDATE scheduler SET mistral_latest_migrated = 1 WHERE id = 1;
    `);
    this._migratedJobModels = true;
  }

  _ensureColumn(table, column, definition) {
    const ALLOWED_TABLES = new Set([
      "routes",
      "jobs",
      "bundles",
      "attempts",
      "estimates",
      "scheduler",
      "ingress_purpose",
      "route_failures",
    ]);
    const ALLOWED_COLUMNS = new Map([
      ["decision_batch_stats_json", "TEXT NOT NULL DEFAULT '{}'"],
      ["rpd_window_start", "INTEGER NOT NULL DEFAULT 0"],
      ["rpd_count", "INTEGER NOT NULL DEFAULT 0"],
      ["tpd_updated_at", "INTEGER NOT NULL DEFAULT 0"],
      ["tpd_used", "INTEGER NOT NULL DEFAULT 0"],
      ["prompt_cap_estimate", "INTEGER NOT NULL DEFAULT 0"],
      ["prompt_cap_tokens", "INTEGER NOT NULL DEFAULT 0"],
      ["prompt_cap_tokens_at", "INTEGER NOT NULL DEFAULT 0"],
      ["prompt_cap_at", "INTEGER NOT NULL DEFAULT 0"],
      ["input_accepted_max", "INTEGER NOT NULL DEFAULT 0"],
      ["input_accepted_at", "INTEGER NOT NULL DEFAULT 0"],
      ["input_rejected_min", "INTEGER NOT NULL DEFAULT 0"],
      ["input_rejected_at", "INTEGER NOT NULL DEFAULT 0"],
      ["input_window_json", "TEXT NOT NULL DEFAULT '[]'"],
      ["rpd_day_key", "TEXT NOT NULL DEFAULT ''"],
      ["payment_required_streak", "INTEGER NOT NULL DEFAULT 0"],
      ["upstream_capacity_streak", "INTEGER NOT NULL DEFAULT 0"],
      ["last_failure_class", "TEXT NOT NULL DEFAULT ''"],
      ["transient_retry_count", "INTEGER NOT NULL DEFAULT 0"],
      ["payload_read_failures", "INTEGER NOT NULL DEFAULT 0"],
      ["schema_retry_count", "INTEGER NOT NULL DEFAULT 0"],
      ["buffer_updated_at", "INTEGER NOT NULL DEFAULT 0"],
      ["token_reservation", "INTEGER NOT NULL DEFAULT 0"],
      ["purpose", "TEXT NOT NULL DEFAULT ''"],
      ["reserved_output_tokens", "INTEGER NOT NULL DEFAULT 0"],
      ["input_token_estimate", "INTEGER NOT NULL DEFAULT 0"],
      ["ingress_write_units_today", "INTEGER NOT NULL DEFAULT 0"],
      ["queued_job_count", "INTEGER NOT NULL DEFAULT 0"],
      ["queued_job_count_initialized", "INTEGER NOT NULL DEFAULT 0"],
      ["claim_empty_count_today", "INTEGER NOT NULL DEFAULT 0"],
      ["completed_today", "INTEGER NOT NULL DEFAULT 0"],
      ["failed_today", "INTEGER NOT NULL DEFAULT 0"],
      ["retried_today", "INTEGER NOT NULL DEFAULT 0"],
      ["hourly_burndown_json", "TEXT NOT NULL DEFAULT '[]'"],
      ["lease_count_today", "INTEGER NOT NULL DEFAULT 0"],
      ["rows_written_today", "INTEGER NOT NULL DEFAULT 0"],
      ["claim_reason_counts_json", "TEXT NOT NULL DEFAULT '{}'"],
      ["last_claim_at", "INTEGER"],
      ["last_claim_result", "TEXT NOT NULL DEFAULT ''"],
      ["last_claim_reason", "TEXT NOT NULL DEFAULT ''"],
      ["last_claim_diagnostics_json", "TEXT NOT NULL DEFAULT '{}'"],
      ["last_empty_claim_diagnostics_json", "TEXT NOT NULL DEFAULT '{}'"],
      ["mistral_latest_migrated", "INTEGER NOT NULL DEFAULT 0"],
      ["reservation_rpm_window_start", "INTEGER NOT NULL DEFAULT 0"],
      ["reservation_rpd_day_key", "TEXT NOT NULL DEFAULT ''"],
      ["reservation_tpm_window_start", "INTEGER NOT NULL DEFAULT 0"],
      ["catalog_digest", "TEXT"],
      ["catalog_rescue_cursor", "TEXT"],
      ["catalog_rescue_complete", "INTEGER NOT NULL DEFAULT 0"],
      ["terminal_reason", "TEXT"],
      ["terminal_catalog_digest", "TEXT"],
      ["terminal_diagnostic", "TEXT"],
      ["queue_models", "TEXT"],
      ["stranded_since", "INTEGER"],
      ["size_excluded_routes", "TEXT"],
      ["quota_excluded_routes", "TEXT"],
      ["response_timeout_routes", "TEXT"],
      ["busy_ms", "INTEGER NOT NULL DEFAULT 0"],
      ["route_turns", "TEXT"],
      ["decision_batch_mode", "TEXT"],
      ["active_bundles_json", "TEXT NOT NULL DEFAULT '{}'"],
      ["recovery_stats_json", "TEXT NOT NULL DEFAULT '{}'"],
      ["compact_queue_active", "INTEGER NOT NULL DEFAULT 0"],
      ["compact_group_cursor_json", "TEXT"],
      ["packed_providers_active", "INTEGER NOT NULL DEFAULT 0"],
      ["packed_providers_json", "TEXT NOT NULL DEFAULT '{}'"],
      ["packed_state_active", "INTEGER NOT NULL DEFAULT 0"],
      ["packed_routes_json", "TEXT NOT NULL DEFAULT '{}'"],
      ["packed_estimates_json", "TEXT NOT NULL DEFAULT '{}'"],
      ["packed_leases_json", "TEXT NOT NULL DEFAULT '{}'"],
      ["route_health_json", "TEXT NOT NULL DEFAULT '{}'"],
      ["early_release_json", "TEXT NOT NULL DEFAULT '{}'"],
      ...Object.entries(MAINTENANCE_SCHEDULER_COLUMNS),
      ["last_max_tokens_sent", "INTEGER"],
      ["last_output_tokens", "INTEGER"],
      ["max_output_tokens", "INTEGER"],
    ]);
    if (!ALLOWED_TABLES.has(table) || ALLOWED_COLUMNS.get(column) !== definition) {
      throw new Error(`_ensureColumn rejected unallowed schema mutation: ${table}.${column} ${definition}`);
    }
    return this._runSchemaInitStep(`ensure column ${table}.${column}`, () => {
      const sql = this._getSql();
      const columns = [...sql.exec(`PRAGMA table_info(${table})`)];
      if (columns.some((c) => c.name === column)) return false;
      sql.exec(`ALTER TABLE ${table} ADD COLUMN ${column} ${definition}`);
      return true;
    });
  }

  /**
   * A deploy that adds the row counter mid-day would otherwise start today's count at 0 after
   * the DO had already written an unknown number of rows, and could let the day run past the
   * platform limit. Seed it from what the scheduler already recorded today, each at its
   * worst-case measured cost (write_budget.js), plus a full cleanup and idle-tick allowance for
   * the minutes elapsed. It over-counts, which only stops enqueues or claims early on that one day.
   */
  _seedRowCounter(today) {
    const sql = this._getSql();
    const sched = [...sql.exec(
      `SELECT utc_day, ingress_write_units_today, lease_count_today, bundle_count_today
         FROM scheduler WHERE id = 1`
    )][0];
    if (!sched || sched.utc_day !== today) return;
    const minutes = Math.floor((Date.now() - Date.parse(`${today}T00:00:00Z`)) / 60_000);
    const cleanupRuns = Math.floor(minutes / Math.max(1, this._envInt("CLEANUP_INTERVAL_MINUTES", 10)));
    const estimate =
      this._rowsPerIngressWriteUnit() * (Number(sched.ingress_write_units_today) || 0) +
      ROWS_PER_BUNDLE * (Number(sched.bundle_count_today) || 0) +
      ROWS_PER_LEASE_WORST * (Number(sched.lease_count_today) || 0) +
      ROWS_PER_CLEANUP_JOB * cleanupRuns * this._envInt("PURGE_BATCH_LIMIT", 15) +
      2 * minutes; // Conservative allowance for earlier deployments' idle ticks and counter drift.
    sql.exec("UPDATE scheduler SET rows_written_today = ? WHERE id = 1", estimate);
  }

  _currentUtcDay(now = Date.now()) {
    return new Date(now).toISOString().slice(0, 10);
  }

  _maxJobsPerUtcDay() {
    const configured = Number(this.env.MAX_JOBS_PER_UTC_DAY);
    return Number.isFinite(configured) && configured > 0 ? configured : 5000;
  }

  _maxIngressWriteUnitsPerUtcDay() {
    const configured = Number(this.env.MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY);
    // Historical deployments set only MAX_JOBS_PER_UTC_DAY.  Preserve that protective bound
    // until the explicit write budget is configured, using four writes/job as its conservative
    // estimate (job row, model pointer, purpose counter, scheduler counter).
    const guard = Number.isFinite(configured) && configured > 0
      ? configured
      : this._maxJobsPerUtcDay() * 4;
    // review/58 section 12.11: never admit past the lanes' reserved total, which is split from
    // the daily row cap; anything above it is borrowed from unspent reservations, not new slack.
    return effectiveIngressWriteUnits(guard, this._ingressPurposeReservations());
  }

  /**
   * The share of another lane's *unspent* reservation this admission may borrow, in [0, 1].
   *
   * A reservation protects one lane's capacity for the whole UTC day, and admission withholds it
   * from everyone else for exactly that long. Late in the day that protection stops paying off:
   * an unspent reservation can no longer be used by the lane it was held for, so keeping it back
   * only refuses work that had the day's remaining budget to run in. Borrow progressively --
   * nothing while more than half the day is left, half with 12 hours to the rollover, and
   * everything in the last 6 hours -- so the reserve still does its job through the productive
   * part of the day and the tail is spent instead of discarded.
   */
  _reservationBorrowFraction(now = Date.now()) {
    // Epoch milliseconds are UTC-midnight aligned, so `now % day` is the time elapsed since
    // 00:00 UTC today and this is the time left until the next rollover.
    const remainingMs = 86_400_000 - (now % 86_400_000);
    if (remainingMs <= 6 * 3_600_000) return 1;
    if (remainingMs <= 12 * 3_600_000) return 0.5;
    return 0;
  }

  /**
   * The part of `unspentOtherReservations` this admission must still withhold (rounds up, so a
   * borrow never withholds less than the schedule allows).
   */
  _withheldReservationUnits(unspentOtherReservations, now = Date.now()) {
    const borrowed = this._reservationBorrowFraction(now);
    if (borrowed >= 1) return 0;
    return Math.ceil(Math.max(0, unspentOtherReservations) * (1 - borrowed));
  }

  /**
   * The per-purpose ingress budgets, compiled from config/site_config.yml's `llm_lanes` block by
   * scripts/compile_llm_lanes.py.
   *
   * This used to read a hand-maintained INGRESS_PURPOSE_RESERVATIONS env var, and its keys had
   * drifted to name purposes no client ever sends: `topic-tags` and `moments`, against real
   * purposes `topic-tags:tagger`, `topic-tags:prelabeler`, `r6-moments`, and `r6-judge`. Because
   * the admission arithmetic below subtracts every *other* purpose's reservation from the headroom
   * a job may use, those two unreachable keys withheld 10,000 of 30,000 daily write units from
   * every real lane while being unusable by the lanes they were meant to protect. Compiling from
   * the same block the Python client reads means the two halves cannot disagree about which
   * purposes exist.
   *
   * The env var is still honored as an explicit operator override for an incident (a reservation
   * can be widened without a client deploy), but it is no longer the source of truth and an
   * unparseable value is now a hard error rather than a silent `{}` -- an empty map reads as "no
   * lane has a reservation," which is precisely the failure this replaced.
   */
  _ingressPurposeReservations() {
    const raw = this.env.INGRESS_PURPOSE_RESERVATIONS;
    if (!raw) return INGRESS_RESERVATIONS.reservations;
    const parsed = typeof raw === "string" ? JSON.parse(raw) : raw;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("INGRESS_PURPOSE_RESERVATIONS override must be a JSON object");
    }
    return parsed;
  }

  /**
   * Whether `purpose` has a registered lane. An unregistered purpose is rejected at ingress
   * instead of drawing on unreserved shared headroom: silently absorbing a new verb/task is how
   * `topic-tags:prelabeler` came to compete with the production lanes for capacity nobody had
   * budgeted. The remedy is a new `llm_lanes` entry plus a recompile, which the rejection reason
   * names.
   */
  _purposeIsRegistered(purpose) {
    return Object.hasOwn(this._ingressPurposeReservations(), purpose);
  }

  /**
   * Models a job asks for that its own lane never declared, canonicalized on both sides.
   *
   * Registering the purpose is only half the contract. `_modelsForQueuedJob` indexes whatever
   * `allowed_models` the policy carries, so a job stamped with a registered purpose could be
   * claimed on a route that lane's `llm_lanes` entry does not list -- spending a budget sized for
   * one set of routes on another, and making the compiled map's `models` a description of intent
   * rather than of what actually runs. The producer already resolves its routes from
   * `lane_for(...)`; this is the ingress-side half of that, so a hand-run `--models` override or a
   * stale client cannot quietly widen a lane.
   *
   * Returns `[]` (admit) when the lane declares no `models` at all: the env-var override exists to
   * let an operator reshape budgets without a redeploy and need not restate route lists, and an
   * absent list must never be read as "no route is allowed".
   */
  _modelsOutsideLane(job, reservation, dispatchLimits, decisionBatchCanary = false) {
    // backup_models is enforced identically to models -- otherwise a lane could smuggle an
    // unbudgeted/unreviewed model into production via backup_models alone, which this ingress gate
    // would otherwise never see.
    const declared = [
      ...(Array.isArray(reservation?.models) ? reservation.models : []),
      ...(Array.isArray(reservation?.backup_models) ? reservation.backup_models : []),
    ];
    if (declared.length === 0) return [];
    const allowed = new Set(
      declared
        .filter((model) => typeof model === "string" && model.trim() !== "")
        .map((model) => canonicalModelName(model.trim(), dispatchLimits))
    );
    if (allowed.size === 0) return [];
    let policy;
    try {
      policy = typeof job.policy_json === "string" ? JSON.parse(job.policy_json) : job.policy_json;
    } catch {
      return [];
    }
    if ((this.env.DECISION_BATCH_KARPO_LIVE_ENABLED === "true" ||
         (decisionBatchCanary && this.env.DECISION_BATCH_KARPO_CANARY_ENABLED === "true")) &&
        karpoPolicyModel(policy)) return [];
    const requested = [
      ...(Array.isArray(policy?.allowed_models) ? policy.allowed_models : []),
      ...(Array.isArray(policy?.backup_models) ? policy.backup_models : []),
    ];
    const offenders = [];
    for (const rawModel of requested) {
      if (typeof rawModel !== "string" || rawModel.trim() === "") continue;
      if (!allowed.has(canonicalModelName(rawModel.trim(), dispatchLimits))) {
        offenders.push(rawModel.trim());
      }
    }
    return offenders;
  }

  /**
   * A registered purpose whose lane declares `backup_models` still may not activate them earlier
   * than the lane's own configured `backup_after_attempts` -- `_modelsOutsideLane` above only
   * enforces WHICH models a job may name, never WHEN a caller's own `policy_json` says they
   * activate. `validateEnqueueJob` never validates `policy_json` and the coordinator otherwise
   * only checks purpose/model allowlists, so without this a producer could pass a lower threshold
   * than the lane declares and unlock a reviewed/budgeted backup model far sooner than intended.
   * `schema_retry_count`'s independent activation trigger (routes.js's `backupModelsActive`) is
   * untouched -- this only floors the attempts-based threshold.
   *
   * Returns `false` (admit) when the job names no backup models, or when the lane itself declares
   * no `backup_after_attempts` floor to enforce.
   */
  _backupThresholdBelowLaneMinimum(job, reservation) {
    let policy;
    try {
      policy = typeof job.policy_json === "string" ? JSON.parse(job.policy_json) : job.policy_json;
    } catch {
      return false;
    }
    const requestedBackupModels = Array.isArray(policy?.backup_models) ? policy.backup_models : [];
    if (requestedBackupModels.length === 0) return false;
    const laneThreshold = reservation?.backup_after_attempts;
    if (!Number.isInteger(laneThreshold) || laneThreshold <= 0) return false;
    const requestedThreshold = policy?.backup_after_attempts;
    return !Number.isInteger(requestedThreshold) || requestedThreshold < laneThreshold;
  }

  _purposeForJob(job) {
    if (typeof job.purpose === "string" && job.purpose.trim()) return job.purpose.trim();
    try {
      const policy = typeof job.policy_json === "string" ? JSON.parse(job.policy_json) : job.policy_json;
      return typeof policy?.purpose === "string" && policy.purpose.trim()
        ? policy.purpose.trim()
        : "unspecified";
    } catch {
      return "unspecified";
    }
  }

  _ingressWriteUnitsFor(job) {
    // jobs + every model-index row + purpose-ledger + scheduler update. A batch performs only
    // one scheduler update, but charging one per job is the conservative circuit-breaker choice.
    return 3 + this._modelsToIndex(job).length;
  }

  _envInt(name, fallback) {
    const configured = Number(this.env[name]);
    return Number.isFinite(configured) && configured >= 0 ? configured : fallback;
  }

  /** Review/69 rollout gate: counted jobs use provider-token admission only when on. */
  _tokenCountAdmissionEnabled() {
    return this._envInt("COUNTED_ADMISSION", 0) > 0;
  }

  /** The dispatch window `capacity` in stats() is scored against, matching what the Worker passes
   * to claimDispatchWindow so the reported number is the one the scheduler actually ranks on. */
  _dispatchWindowSecondsForStats() {
    return this._envInt("DISPATCH_WINDOW_SECONDS", 25);
  }

  // The literal fallbacks in the `_max*` readers below are conservative defaults for a Worker with
  // no tuning; production values come from config/dispatch_tuning.yml (MAX_BUNDLE_JOBS 6,
  // MAX_JOBS_PER_ROUTE_PER_BUNDLE 1, MAX_CONCURRENT_ROUTE_LANES 6, MAX_ACTIVE_BUNDLES 12,
  // MAX_IN_FLIGHT_LLM_CALLS 20, MAX_BUNDLES_PER_UTC_DAY 1400, DISPATCH_WINDOW_SECONDS 30).
  _maxBundleJobs() {
    return this._envInt("MAX_BUNDLE_JOBS", 4);
  }

  _maxJobsPerModelClaim() {
    const configured = Number(this.env.MAX_JOBS_PER_MODEL_CLAIM);
    // A model is only allowed to contribute one bundle's worth of candidates. Exact token and
    // lane checks still run below, but never over an arbitrary global-queue prefix.
    return Number.isInteger(configured) && configured > 0 ? configured : this._maxBundleJobs();
  }

  /** How far down one model's queue the claim may look past jobs no available route can take. */
  _candidateLookahead() {
    return this._envInt("MAX_CANDIDATE_LOOKAHEAD", 32);
  }

  /**
   * Whether every route of this model that currently scores capacity carries a size ceiling --
   * i.e. whether some queued jobs may be too large for all of them right now, so the claim should
   * read a bounded lookahead rather than only the queue head.
   */
  _modelIsCeilingBound(modelPlan, dispatchLimits) {
    let live = 0;
    for (const [routeId, score] of modelPlan.routeScores || []) {
      if (!(score > 0)) continue;
      const catalogRoute = dispatchLimits?.routes_by_id?.[routeId];
      const ceiling = Number(catalogRoute?.hard_input_ceiling);
      const learnedCap = Number(this._routeRow(routeId)?.prompt_cap_estimate) || 0;
      if (!(Number.isFinite(ceiling) && ceiling > 0) && !(learnedCap > 0)) return false;
      live += 1;
    }
    return live > 0;
  }

  /** Whether the provider answered that this route is missing or forbidden, and it is still
   * blocked for it. Read only: it must not seed ledger rows for routes nothing has tried. */
  _routeGone(routeId, now) {
    const ledger = this._routeRow(routeId);
    return Number(ledger?.blocked_until) > now &&
      DOWN_ROUTE_STATUSES.has(Number(ledger.last_provider_status));
  }

  /**
   * In a `per_model` lane a job is meant for one model. When it names more, the first is that model
   * and the rest answer only while none of its routes can: every eligible one is cooling (route
   * health) or gone for this job (e.g. after its timeouts). The others are left to the ladder's
   * probe, so the first model takes its work back once it recovers.
   */
  _preferredModelRoutes(job, eligibleRoutes, catalog, isUnavailable) {
    if (this._ingressPurposeReservations()?.[job.purpose]?.dispatch_shape !== "per_model") {
      return eligibleRoutes;
    }
    const allowed = jobPolicy(job).allowed_models;
    if (!Array.isArray(allowed) || allowed.length < 2) return eligibleRoutes;
    const own = new Set(catalog.model_routes_map?.[canonicalModelName(allowed[0], catalog)] || []);
    const preferred = eligibleRoutes.filter(
      (route) => own.has(route.route_id) && !isUnavailable(route)
    );
    return preferred.length > 0 ? preferred : eligibleRoutes;
  }

  /** Live size-gate inputs for routesEligibleFor (routeFitsContext): the calibrated ratios and the
   * route merged with its ledger, so the claim's eligibility filter applies the same learned
   * admission as the pacing check (review/55) instead of the catalog's prior ratio. */
  _laneReasoningLevel(purpose, route) {
    const reservations = this._ingressPurposeReservations();
    const lane = purpose ? reservations?.[purpose] : null;
    return lane?.reasoning?.[route?.model] || null;
  }

  _sizingResolver(now, mergeRoute, calibrationCache) {
    return (route, job) => {
      const cal = this._jobCalibration(route, job, calibrationCache);
      return {
        inputRatio: cal.inputRatio,
        admitRatio: cal.admitRatio,
        countedTokens: cal.countedTokens ?? null,
        tokenCountAdmission: Boolean(cal.tokenCountAdmission),
        outputForecast: cal.outputForecast ?? null,
        route: mergeRoute(route),
        now,
        reasoningLevel: this._laneReasoningLevel(job.purpose, route),
      };
    };
  }

  /** Whether the cron claim never dispatches this job: every route of every model it may use is a
   * cloud batch route, which its own executor claims. */
  _isCloudBatchOnly(job, catalog) {
    const routeIds = modelsForJob(job, jobPolicy(job), catalog).flatMap(
      (model) => catalog.model_routes_map?.[canonicalModelName(model, catalog)] || []
    );
    return routeIds.length > 0 && routeIds.every(
      (routeId) => catalog.routes_by_id?.[routeId]?.dispatch_mode === "cloud_run_batch"
    );
  }

  /** Why `route` cannot take `job` at all, ignoring capacity, health and pauses. */
  _noRouteReason(route, job, sizing) {
    const policy = jobPolicy(job);
    if (sizeExcludedRoutes(job).has(route.route_id)) return "excluded_after_size_refusal";
    if (quotaExcludedRoutes(job).has(route.route_id)) return "excluded_after_quota_refusal";
    if (timeoutExcludedRoutes(job).has(route.route_id)) return "excluded_after_timeouts";
    if (turnedRouteIds(job).has(route.route_id)) return "excluded_after_failures";
    if (policy.allowed_route_ids && !policy.allowed_route_ids.includes(route.route_id)) {
      return "not_in_allowed_route_ids";
    }
    if (route.rpd != null && Number(route.rpd) === 0) return "route_paused";
    if (!policy.allow_paid && !route.free) return "paid_not_allowed";
    const merged = sizing.route;
    const counted = sizing.tokenCountAdmission ? sizing.countedTokens : null;
    const refusal = inputSizeRefusal(merged, counted ?? job.input_token_estimate, {
      inputRatio: counted != null ? 1 : sizing.inputRatio,
      admitRatio: counted != null ? 1 : sizing.admitRatio,
      now: sizing.now,
      tolerant: true,
      reasoningLevel: sizing.reasoningLevel,
      counted: counted != null,
      outputReserve: outputReserveFor(job, sizing.outputForecast),
    });
    return refusal || "over_prompt_cap_context_or_output_limit";
  }

  /**
   * Every queued job that no route would take, grouped by purpose and models, with each route's
   * reason. The claim only sees the jobs it happens to read; this reads them all, so it is for
   * the daily report, not for every tick. Read-only: it writes no row.
   */
  async noRouteReport(now) {
    const catalog = this._dispatchLimits();
    const calibrationCache = new Map();
    const merged = (route) => ({
      ...route, ...(this._routeRow(route.route_id) || {}), route_id: route.route_id,
    });
    const sizingFor = this._sizingResolver(now, merged, calibrationCache);
    const groups = new Map();
    let scanned = 0;
    for (const job of this._getSql().exec("SELECT * FROM jobs WHERE state = 'queued'")) {
      scanned += 1;
      if (this._isCloudBatchOnly(job, catalog)) continue;
      if (routesEligibleFor(job, catalog, catalog, sizingFor).length > 0) continue;
      const models = modelsForJob(job, jobPolicy(job), catalog, sizingFor);
      const purpose = this._purposeForJob(job) || "unspecified";
      const reasons = {};
      for (const model of models) {
        const canonical = canonicalModelName(model, catalog);
        for (const routeId of catalog.model_routes_map?.[canonical] || []) {
          const route = { ...catalog.routes_by_id[routeId], route_id: routeId };
          reasons[routeId] = this._noRouteReason(route, job, sizingFor(route, job));
        }
      }
      // Jobs refused for different reasons stay in separate groups.
      const key = JSON.stringify([purpose, models, reasons]);
      let group = groups.get(key);
      if (!group) {
        group = {
          purpose, models, jobs: 0, oldest_created_at: job.created_at,
          sample_job_ids: [], reasons,
        };
        groups.set(key, group);
      }
      group.jobs += 1;
      group.oldest_created_at = Math.min(group.oldest_created_at, job.created_at);
      if (group.sample_job_ids.length < 3) group.sample_job_ids.push(job.id);
    }
    return {
      now,
      queued_scanned: scanned,
      groups: [...groups.values()].sort((left, right) => right.jobs - left.jobs),
    };
  }

  /** The class of input size a route takes, as a log-scale band of its largest raw (chars/4)
   * input: routes within about 1.5x of each other share a band and are ranked by capacity. A route
   * stating no limit ranks as the largest. */
  _routeSizeBand(route, promptFamily, calibrationCache, now) {
    const { admitRatio } = this._calibration(route, promptFamily, calibrationCache);
    let limit = packingInputLimit(route, admitRatio, now);
    const promptCap = effectivePromptCap(route, now);
    if (promptCap > 0) limit = limit == null ? promptCap : Math.min(limit, promptCap);
    return limit > 0 ? Math.floor(Math.log(limit) / Math.log(ROUTE_SIZE_BAND_RATIO)) : 1000;
  }

  /** A structural learned-ceiling rejection, independent of pause or spent daily quota.
   * Every policy-permitted configured alternative is considered, including temporarily paused
   * routes. An uncapped fitting route prevents failure even when it must wait until tomorrow. */
  _exceedsEveryLiveCeiling(job, eligibleRoutes, calibrationCache, now = Date.now()) {
    if (!eligibleRoutes || eligibleRoutes.length === 0) return false;
    for (const route of eligibleRoutes) {
      const cal = this._jobCalibration(route, job, calibrationCache);
      const counted = cal.tokenCountAdmission && cal.countedTokens != null
        ? cal.countedTokens : null;
      if (counted != null) {
        const tokenCap = effectiveTokenPromptCap(route, now);
        if (tokenCap > 0 && counted > tokenCap) continue;
      } else {
        const promptCap = effectivePromptCap(route, now);
        if (promptCap > 0 &&
            Number(job.input_token_estimate) > promptCap) continue;
      }
      // Use the same size gate as the claim and pacing checks, including the uncounted tpm cap.
      const refusal = inputSizeRefusal(
        route,
        counted != null ? counted : job.input_token_estimate,
        {
          inputRatio: counted != null ? 1 : cal.admitRatio,
          admitRatio: counted != null ? 1 : cal.admitRatio,
          now,
          tolerant: true,
          reasoningLevel: this._laneReasoningLevel(job.purpose, route),
          counted: counted != null,
          outputReserve: outputReserveFor(job, cal.outputForecast),
        }
      );
      if (!refusal) return false;
    }
    return true;
  }

  /** Routes that still owe `job` a turn: the full catalog at its configured limits and measured
   * ratios, not the pause-filtered claim catalog, live ledger or learned ceilings. A route that is
   * busy, paused or out of quota still has its turn. */
  _routesOwingATurn(job, catalog, now) {
    return routesEligibleFor(job, catalog, catalog, this._sizingResolver(
      now,
      (route) => withoutLearnedCeilings({ ...route, ...this._routeRow(route.route_id) }),
      new Map()
    ));
  }

  _maxJobsPerRoutePerBundle() {
    return this._envInt("MAX_JOBS_PER_ROUTE_PER_BUNDLE", 4);
  }

  _maxConcurrentRouteLanes() {
    return this._envInt("MAX_CONCURRENT_ROUTE_LANES", 5);
  }

  _maxActiveBundles() {
    return this._envInt("MAX_ACTIVE_BUNDLES", 2);
  }

  _maxInFlightLlmCalls() {
    return this._envInt("MAX_IN_FLIGHT_LLM_CALLS", 8);
  }

  _maxLeasesPerUtcDay() {
    // A blast-radius backstop only; the daily row thresholds are the working limit.
    return this._envInt("MAX_LEASES_PER_UTC_DAY", 7000);
  }

  _maxBundlesPerUtcDay() {
    return this._envInt("MAX_BUNDLES_PER_UTC_DAY", 1000);
  }

  _leaseDurationMs() {
    return this._envInt("LEASE_DURATION_SECONDS", 840) * 1000;
  }

  /** Conservative upper bound on how long one provider call might take, so a job whose safe
   * start technically fits before the window's end but would still plausibly still be running
   * past it is excluded during admission rather than discovered as deferred_late later. */
  _callDurationCeilingMs() {
    return this._envInt("ESTIMATED_CALL_DURATION_CEILING_SECONDS", 20) * 1000;
  }

  _estimateFloor() {
    return this._envInt("ESTIMATE_MARGIN", 0);
  }

  _max429Retries() {
    return this._envInt("MAX_429_RETRIES", 1);
  }

  _max429BackoffMs() {
    return this._envInt("MAX_429_BACKOFF_SECONDS", 60) * 1000;
  }

  _upstreamCapacityCooldownSeconds() {
    return this._envInt("UPSTREAM_CAPACITY_COOLDOWN_SECONDS", 15);
  }

  _upstreamCapacityMaxCooldownSeconds() {
    return this._envInt("UPSTREAM_CAPACITY_MAX_COOLDOWN_SECONDS", 300);
  }

  /** Return an exponential route cooldown with randomized jitter for upstream_capacity/
   * gateway_limit -- factored out so authorizeRetry (mid-lease 429) and completeBatch (a final,
   * non-429 upstream_capacity outcome such as an empty 2xx) apply the identical backoff instead
   * of drifting apart. */
  _upstreamCapacityBlockedUntil(streak, now, saturated = false) {
    // `saturated`: the provider itself said its pool is full (failure_class upstream_capacity), as
    // opposed to a gateway limit or an unusable reply. Such a route that keeps failing is
    // probed less and less, down to one call per day (2026-10-17: the OpenRouter free Gemma routes
    // returned 116 upstream_capacity failures and no successes while every probe cost a call).
    // The streak resets on the route's first success, so a route that recovers is back in use.
    const baseCooldown = saturated
      ? this._envInt("UPSTREAM_CAPACITY_SATURATED_COOLDOWN_SECONDS", 60)
      : this._upstreamCapacityCooldownSeconds();
    const maxCooldown = saturated
      ? this._envInt("UPSTREAM_CAPACITY_SATURATED_MAX_COOLDOWN_SECONDS", 86400)
      : this._upstreamCapacityMaxCooldownSeconds();
    const expCooldown = Math.min(maxCooldown, baseCooldown * Math.pow(2, Math.min(streak, 40) - 1));
    // Jitter spreads probes but never lengthens the wait past the configured maximum.
    return now + Math.min(maxCooldown * 1000, Math.ceil(expCooldown * 1000 * (1 + Math.random() * 0.5)));
  }

  /** Transient Google availability cooldown; max 5s backoff per maintainer contract. */
  _googleGemmaAvailabilityBlockedUntil(streak, now, retryAfterSeconds = null) {
    const delay = Math.min(5000, 1000 * 2 ** Math.min(Math.max(0, streak - 1), 2)) * (0.8 + Math.random() * 0.4);
    const providerFloor = Number.isFinite(retryAfterSeconds) && retryAfterSeconds > 0
      ? retryAfterSeconds * 1000 : 0;
    return now + Math.ceil(providerFloor > 0 ? providerFloor : Math.min(5000, delay));
  }


  /** Retry budget for failures the provider caused (upstream saturation, gateway limits).
   * Larger than the 5xx budget on purpose: these clear on their own and cost us nothing to wait
   * out, whereas failing the job throws away work that was already admitted and paid for. */
  _maxUpstreamCapacityRetries() {
    return this._envInt("MAX_UPSTREAM_CAPACITY_RETRIES", 8);
  }

  _max5xxRetries() {
    return this._envInt("MAX_5XX_RETRIES", 1);
  }

  /** Output-limit retries for a job pinned to one model: the cut-off is the model's, so it recurs. */

  /** Maximum route-only cooldown applied after a final post-Gateway 5xx. */
  _max5xxBackoffMs() {
    return this._envInt("MAX_5XX_BACKOFF_SECONDS", 300) * 1000;
  }

  /** Retention for the per-day telemetry cells (attempt_usage, route_failures). Neither has a B2
   * counterpart or a client-side reader, so both age out entirely inside the DO. */
  _attemptRetentionMs() {
    return this._envInt("ATTEMPT_RETENTION_DAYS", 7) * 86_400_000;
  }

  /** Per-tick delete budget for each telemetry table. Deletes are row WRITES, so this bounds the
   * drain of a backlog (steady-state upkeep needs only a row or two per tick). Zero pauses it. */
  _maxAttemptPrunePerTick() {
    return this._envInt("MAX_ATTEMPT_PRUNE_PER_TICK", 50);
  }

  /** Per-tick budget for _reconcileUnroutableJobs. Each row costs a fresh routeFitsContext
   * re-check (more CPU than a bare delete), so this stays smaller than the prune budgets above;
   * a job handled once never needs handling again (reindexed under a real model or failed), so a
   * backlog drains across a few ticks rather than being re-read on every one. Zero pauses it. */
  _maxUnroutableReconcilePerTick() {
    return this._envInt("MAX_UNROUTABLE_RECONCILE_PER_TICK", 20);
  }

  /**
   * How long a job may sit queued with every route it fits blocked or at a cap before it is failed
   * back to its producer instead of waiting indefinitely. One week: a long backlog is not itself a
   * reason to cancel work, so this fires only once the routes -- not the queue -- are the reason the
   * job cannot start. 0 disables the check.
   */
  _routeStrandAfterSeconds() {
    return this._envInt("ROUTE_STRAND_AFTER_SECONDS", 7 * 24 * 3600);
  }

  /**
   * How long this job's current refusal has run, in ms, given whether this claim found every route
   * refusing it. Written once (the first observation) and cleared by any claim that can route the
   * job, so it measures continuous refusal as observed -- never the job's queue age. A job that
   * waited a week behind real work has proven nothing about its routes, and failing it on the day
   * they reach their cap would cancel work for the backlog alone. A pause needs no special case:
   * a job whose only route is paused has no eligible route at all, so it is never observed as
   * refused, and any claim in a gap between pauses clears the interval.
   */
  _strandInterval(job, now, refused) {
    const since = Number(job.stranded_since) || 0;
    if (!refused) {
      if (!since) return 0;
      this._getSql().exec(
        "UPDATE jobs SET stranded_since = NULL WHERE id = ? AND stranded_since IS NOT NULL", job.id
      );
      job.stranded_since = null;
      return 0;
    }
    // A claim that skipped one of this job's models as busy saw it waiting, not stranded.
    const skippedAt = since ? this._maintenanceState().busy_skipped_at : null;
    const interrupted = skippedAt &&
      (parseQueueModels(job.queue_models) ?? this._modelsForQueuedJob(job))
        .some((model) => skippedAt[model] >= since);
    if (since && !interrupted) return now - since;
    this._getSql().exec(
      "UPDATE jobs SET stranded_since = ? WHERE id = ?", now, job.id
    );
    job.stranded_since = now;
    return 0;
  }

  _maintenanceState() {
    const [row] = [...this._getSql().exec("SELECT maintenance_json FROM scheduler WHERE id = 1")];
    return parseJsonObject(row?.maintenance_json);
  }

  _saveMaintenance(patch) {
    this._getSql().exec(
      "UPDATE scheduler SET maintenance_json = ? WHERE id = 1",
      JSON.stringify({ ...this._maintenanceState(), ...patch })
    );
  }

  /** Whether `period` has passed since `key` last ran, recording this run if so. With `queuedOnly`
   * the work concerns queued jobs, so an empty queue is never due: an idle claim writes nothing. */
  _maintenanceDue(key, now, period, { queuedOnly = true } = {}) {
    const [row] = [...this._getSql().exec(
      "SELECT queued_job_count, maintenance_json FROM scheduler WHERE id = 1"
    )];
    const queued = (Number(row?.queued_job_count) || 0) + (this._claimRecovered || 0);
    if (queuedOnly && !(queued > 0)) return false;
    const last = Number(parseJsonObject(row?.maintenance_json)[key]);
    if (last && now - last < period) return false;
    this._saveMaintenance({ [key]: now });
    return true;
  }

  /** Return an exponential route cooldown with randomized jitter for a final Gateway 5xx. */
  _5xxBlockedUntil(retryCount, now) {
    const baseMs = 60_000;
    const baseDelayMs = Math.min(baseMs * 2 ** Math.max(0, retryCount - 1), this._max5xxBackoffMs());
    const jitter = Math.random() * 0.5;
    return now + Math.round(baseDelayMs * (1.0 + jitter));
  }

  /** How long a route answering 410 Gone (model retired) stays stood down. */
  _routeUnavailableBlockMs() {
    return this._envInt("ROUTE_UNAVAILABLE_BLOCK_SECONDS", 21600) * 1000;
  }

  _maxRouteBufferSeconds() {
    return this._envInt("MAX_ROUTE_BUFFER_SECONDS", 120);
  }

  /** The real compiled catalog, unless a test has injected its own via the (object-valued, so
   * never confusable with a real Cloudflare string env var) env.DISPATCH_LIMITS_OVERRIDE. */
  _dispatchLimits() {
    return this.env.DISPATCH_LIMITS_OVERRIDE || DISPATCH_LIMITS;
  }

  // ---------------------------------------------------------------------------------------------
  // Dispatch pause (POST /v2/dispatch:pause|resume, GET /v2/dispatch:pause-status,
  // POST /v2/dispatch:reserve). Lets an out-of-band caller -- a catalog canary, a rate probe, an
  // incident responder -- stop NEW claims for a whole deployment, one provider, or one route
  // without a redeploy, then wait for that selection's in-flight work to drain. In-flight bundles
  // are never interrupted and their 429 retries are not refused: a refused retry ends the attempt
  // as terminal_error, which would fail the job rather than pause it. The drain signal
  // (leased jobs for the selection) already waits for those retries to finish.
  //
  // Row budget: only pause, resume and reserve write, one or two rows each. A claim tick reads the
  // in-memory copy below, and a globally paused tick returns before any other statement runs.
  // ---------------------------------------------------------------------------------------------

  static PAUSE_MAX_SECONDS = 3600;

  /** `global`, `provider:<name>` or `route:<route_id>`. */
  static pauseScopeKey(scope, target) {
    return scope === "global" ? "global" : `${scope}:${target}`;
  }

  /** Every stored pause row, cached in memory; pause/resume clear the cache after writing. */
  _pauseRows() {
    if (!this._pauseCache) {
      this._pauseCache = [...this._getSql().exec(
        "SELECT scope, paused_until, reason, created_at FROM dispatch_pause"
      )];
    }
    return this._pauseCache;
  }

  _activePauses(now) {
    return this._pauseRows().filter((row) => Number(row.paused_until) > now);
  }

  /** Reject a pause target the compiled catalog does not know: a typo must not pause nothing. */
  _validatePauseTarget(scope, target) {
    if (scope === "global") return null;
    const catalog = this._dispatchLimits();
    // Own properties only: `constructor`/`toString` resolve through Object.prototype and would
    // otherwise pass as a "known" target (and reserve would write a ledger row under that name).
    if (scope === "provider" && !(catalog?.providers && Object.hasOwn(catalog.providers, target))) {
      return `unknown provider '${target}'`;
    }
    if (
      scope === "route" &&
      !(catalog?.routes_by_id && Object.hasOwn(catalog.routes_by_id, target))
    ) {
      return `unknown route '${target}'`;
    }
    return null;
  }

  async pauseDispatch({ scope, target = null, seconds, reason = "" }, now = Date.now()) {
    const invalid = this._validatePauseTarget(scope, target);
    if (invalid) return { ok: false, error: "unknown_target", detail: invalid };
    const key = LLMSchedulerDO.pauseScopeKey(scope, target);
    const pausedUntil = now + Math.min(seconds, LLMSchedulerDO.PAUSE_MAX_SECONDS) * 1000;
    const sql = this._getSql();
    this._transactionSync(() => {
      // Expired rows are removed lazily here rather than by a scheduled sweep: the table only
      // ever holds a few scopes, and this keeps pausing the only thing that writes it.
      sql.exec("DELETE FROM dispatch_pause WHERE paused_until <= ?", now);
      sql.exec(
        `INSERT INTO dispatch_pause (scope, paused_until, reason, created_at) VALUES (?, ?, ?, ?)
         ON CONFLICT(scope) DO UPDATE SET paused_until = excluded.paused_until,
                                          reason = excluded.reason,
                                          created_at = excluded.created_at`,
        key,
        pausedUntil,
        String(reason || "").slice(0, 200),
        now
      );
    });
    this._pauseCache = null;
    return { ok: true, scope: key, paused_until: pausedUntil };
  }

  async resumeDispatch({ scope, target = null }, now = Date.now()) {
    const key = LLMSchedulerDO.pauseScopeKey(scope, target);
    const sql = this._getSql();
    const existed = this._activePauses(now).some((row) => row.scope === key);
    this._transactionSync(() => {
      sql.exec("DELETE FROM dispatch_pause WHERE scope = ? OR paused_until <= ?", key, now);
    });
    this._pauseCache = null;
    return { ok: true, scope: key, resumed: existed };
  }

  /**
   * Operator repair: clear one route's stored blocked_until cooldown (legacy or packed ledger).
   * The route health ladder entry keeps its rung and failure counts, but a running cooldown ends
   * now so the route takes its single half-open probe and its first success resets the ladder
   * and every backoff signal. No job or config changes. `clearDailyCount` also zeroes the route's
   * daily request count, for a day marked spent that the provider did not spend; if it was spent,
   * the next 429 marks it again. Use it on a blocked route: a call still in flight may later refund
   * one request from the cleared count.
   */
  async unblockRoute(routeId, now = Date.now(), { clearInputLimit = false, clearDailyCount = false } = {}) {
    const invalid = this._validatePauseTarget("route", routeId);
    if (invalid) return { ok: false, error: "unknown_target", detail: invalid };
    return this._transactionSync(() => {
      const previous = Number(this._routeRow(routeId)?.blocked_until) || 0;
      if (previous !== 0) this._updateRoute(routeId, { blocked_until: 0 });
      // A learned size refusal that was wrong (a misread quota 429) otherwise lasts 7 days.
      const rejectedMin = Number(this._routeRow(routeId)?.input_rejected_min) || 0;
      if (clearInputLimit && rejectedMin > 0) {
        this._mutateRoute(routeId, (row) => {
          row.input_rejected_min = 0;
          row.input_rejected_at = 0;
        }, () => this._getSql().exec(
          "UPDATE routes SET input_rejected_min = 0, input_rejected_at = 0 WHERE route_id = ?",
          routeId
        ));
      }
      const dailyCount = Number(this._routeRow(routeId)?.rpd_count) || 0;
      if (clearDailyCount && dailyCount > 0) this._updateRoute(routeId, { rpd_count: 0 });
      let releasedHealthCooldown = false;
      const health = this._routeHealth();
      const entry = health[routeId];
      if (entry && entry.rung > 0 && Number(entry.until) > now) {
        entry.until = now;
        this._txRouteHealthDirty = true;
        releasedHealthCooldown = true;
      }
      const result = {
        ok: true,
        route_id: routeId,
        cleared: previous > now,
        previous_blocked_until: previous || null,
        released_health_cooldown: releasedHealthCooldown,
        cleared_input_rejected_min: clearInputLimit && rejectedMin > 0 ? rejectedMin : null,
        cleared_rpd_count: clearDailyCount && dailyCount > 0 ? dailyCount : null,
      };
      console.info(JSON.stringify({ event: "route_unblock", ...result, now }));
      return result;
    });
  }

  /**
   * The catalog claimDispatchWindow routes against. With no provider/route pause active this is
   * the compiled catalog itself; otherwise a copy whose model_routes_map omits paused routes, so
   * _rankModelsByCapacity and routesEligibleFor skip them without any pause-specific branches.
   * routes_by_id stays whole: in-flight leases on a paused route must still resolve.
   */
  _claimDispatchLimits(now) {
    const catalog = this._dispatchLimits();
    const pausedProviders = new Set();
    const pausedRoutes = new Set();
    for (const row of this._activePauses(now)) {
      if (row.scope.startsWith("provider:")) pausedProviders.add(row.scope.slice(9));
      else if (row.scope.startsWith("route:")) pausedRoutes.add(row.scope.slice(6));
    }
    if (pausedProviders.size === 0 && pausedRoutes.size === 0) return catalog;
    const isPaused = (routeId) =>
      pausedRoutes.has(routeId) ||
      pausedProviders.has(catalog?.routes_by_id?.[routeId]?.provider);
    const modelRoutesMap = {};
    for (const [model, routeIds] of Object.entries(catalog?.model_routes_map || {})) {
      modelRoutesMap[model] = (routeIds || []).filter((routeId) => !isPaused(routeId));
    }
    return { ...catalog, model_routes_map: modelRoutesMap };
  }

  /**
   * Live leased jobs per route and per provider: the calls that are, or are about to be, in flight.
   * An expired lease is a dead bundle (crash/eviction), not a call -- the claim-time reaper uses
   * the same `lease_expires_at` test -- and a global pause skips that reaper, so counting expired
   * leases would hold the drain signal above zero until the pause itself ran out.
   */
  _inFlightCounts(now, dispatchLimits = this._dispatchLimits()) {
    const byRoute = {};
    const byProvider = {};
    for (const row of this._leaseCountsByRoute(now)) {
      if (!row.lease_route_id) continue;
      byRoute[row.lease_route_id] = row.cnt;
      const provider = dispatchLimits?.routes_by_id?.[row.lease_route_id]?.provider;
      if (provider) byProvider[provider] = (byProvider[provider] || 0) + row.cnt;
    }
    return { by_route: byRoute, by_provider: byProvider };
  }

  /**
   * Status for one selection: active pauses, the selection's in-flight count (the drain signal a
   * canary waits on) and, per selected route, how much daily quota is left and when it resets.
   * Read-only.
   */
  async dispatchPauseStatus({ scope = "global", target = null, context = false } = {}, now = Date.now()) {
    const invalid = this._validatePauseTarget(scope, target);
    if (invalid) return { ok: false, error: "unknown_target", detail: invalid };
    const catalog = this._dispatchLimits();
    const inFlight = this._inFlightCounts(now, catalog);
    const selectedRouteIds = Object.keys(catalog?.routes_by_id || {}).filter((routeId) => {
      if (scope === "route") return routeId === target;
      if (scope === "provider") return catalog.routes_by_id[routeId]?.provider === target;
      return true;
    });
    let selectionInFlight;
    if (scope === "route") selectionInFlight = inFlight.by_route[target] || 0;
    else if (scope === "provider") selectionInFlight = inFlight.by_provider[target] || 0;
    else selectionInFlight = Object.values(inFlight.by_route).reduce((sum, n) => sum + n, 0);

    // Daily quota per route is reported only for a provider/route selection: a global status
    // would read every routes row for no caller that needs it.
    const routes = {};
    const providerPools = {};
    if (scope !== "global") {
      // A provider with a shared daily pool needs every one of its routes' counts, not just the
      // selected route's, to report what is left.
      const pooledProviders = new Set(
        selectedRouteIds
          .map((id) => catalog.routes_by_id[id].provider)
          .filter((name) => providerDailyPoolLimit(catalog?.providers?.[name]) !== null)
      );
      const ledgerRouteIds = Object.keys(catalog?.routes_by_id || {}).filter(
        (id) => selectedRouteIds.includes(id) || pooledProviders.has(catalog.routes_by_id[id].provider)
      );
      const ledgers = new Map(
        (this._packed()
          ? ledgerRouteIds.map(id => this._routeRow(id)).filter(Boolean)
          : [...this._getSql().exec(
            `SELECT route_id, rpd_count, rpd_day_key FROM routes
              WHERE route_id IN (${ledgerRouteIds.map(() => "?").join(",") || "''"})`,
            ...ledgerRouteIds
          )]).map((row) => [row.route_id, row])
      );
      for (const providerName of pooledProviders) {
        const pool = this._providerDailyPool(providerName, now, catalog, (catalogRoute) =>
          ledgers.get(catalogRoute.route_id) || null
        );
        const timeZone = catalog.providers[providerName].reset_timezone || "UTC";
        providerPools[providerName] = {
          rpd_limit: pool.limit,
          rpd_used: pool.used,
          rpd_remaining: Math.max(0, pool.limit - pool.used),
          rpd_resets_at: nextZonedMidnightMs(now, timeZone),
        };
      }
      for (const routeId of selectedRouteIds) {
        const catalogRoute = catalog.routes_by_id[routeId];
        const timeZone = catalog?.providers?.[catalogRoute.provider]?.reset_timezone || "UTC";
        const rpdLimit = configuredLimit(catalogRoute.rpd);
        const ledger = ledgers.get(routeId);
        const usedToday =
          ledger && ledger.rpd_day_key === zonedDateKey(now, timeZone)
            ? Number(ledger.rpd_count) || 0
            : 0;
        // The route can serve no more than the smaller of its own ceiling and what is left of its
        // provider's shared pool.
        const poolRemaining = providerPools[catalogRoute.provider]?.rpd_remaining ?? null;
        const routeRemaining = rpdLimit === null ? null : Math.max(0, rpdLimit - usedToday);
        routes[routeId] = {
          provider: catalogRoute.provider,
          in_flight: inFlight.by_route[routeId] || 0,
          rpd_limit: rpdLimit,
          rpd_used: usedToday,
          rpd_remaining:
            routeRemaining === null
              ? poolRemaining
              : poolRemaining === null
                ? routeRemaining
                : Math.min(routeRemaining, poolRemaining),
          rpd_resets_at: nextZonedMidnightMs(now, timeZone),
        };
      }
    }
    return {
      ...(context ? { context: await this._contextStatus(now, selectedRouteIds) } : {}),
      ok: true,
      now,
      selection: LLMSchedulerDO.pauseScopeKey(scope, target),
      in_flight: selectionInFlight,
      pauses: this._activePauses(now),
      routes,
      ...(Object.keys(providerPools).length ? { provider_pools: providerPools } : {}),
    };
  }

  /**
   * Charge out-of-band calls (a canary or probe made directly against the provider) to a route's
   * rpm/rpd ledger, exactly as claimDispatchWindow charges an admitted job, so production pacing
   * accounts for them. Tokens are not reserved: these calls are a few tokens each.
   */
  async reserveRouteRequests(body, now = Date.now()) {
    if (body && Object.hasOwn(body, "operation")) return this._reserveContext(body, now);
    const { route_id: routeId, requests = 1 } = body;
    const invalid = this._validatePauseTarget("route", routeId);
    if (invalid) return { ok: false, error: "unknown_target", detail: invalid };
    // Out-of-band canary/probe reservations are optional bookkeeping. Stop these writes with the
    // other optional operations so they cannot spend the completion reserve near the hard limit.
    if (this._readRowsWrittenToday() >= this._optionalRowStop()) {
      this._logRowBudgetStop("route_probe_reservation");
      return { ok: false, error: "daily_row_budget" };
    }
    const catalog = this._dispatchLimits();
    const catalogRoute = catalog.routes_by_id[routeId];
    return this._transactionSync(() => {
      let merged = {
        ...catalogRoute,
        ...this._getOrCreateRouteLedger(routeId, now, catalogRoute),
        route_id: routeId,
        reset_timezone: catalog?.providers?.[catalogRoute.provider]?.reset_timezone || "UTC",
      };
      for (let i = 0; i < requests; i += 1) {
        merged = this._applyProvisionalReservation(merged, 0, now);
      }
      this._writeRouteLedger(merged);
      return {
        ok: true,
        route_id: routeId,
        rpm_count: merged.rpm_count,
        rpd_count: merged.rpd_count,
        rpd_day_key: merged.rpd_day_key,
      };
    });
  }

  // Reviewed input pilot (#2221): six weekly attempts on one verified free quota scope.
  // No HTTP body or environment flag can widen the server-owned authority.
  static CONTEXT_PROBE_ROUTE_IDS = Object.freeze(["groq_gpt_oss_120b_primary"]);
  // Scheduled scans keep the reviewed 8,192-token request ceiling. The larger value is for
  // explicitly dispatched, budgeted manual measurements on this one verified physical scope.
  static CONTEXT_INPUT_CEILINGS = Object.freeze({ groq_gpt_oss_120b_primary: 8192 });
  static CONTEXT_MANUAL_INPUT_CEILINGS = Object.freeze({ groq_gpt_oss_120b_primary: 16384 });
  static CONTEXT_OUTPUT_ENABLED = false;

  _contextWeek(now) {
    const day = new Date(now);
    day.setUTCHours(0, 0, 0, 0);
    day.setUTCDate(day.getUTCDate() - (day.getUTCDay() + 6) % 7);
    return day.toISOString().slice(0, 10);
  }

  async _contextCatalogDigest() {
    return sha256Hex(canonicalJson(this._dispatchLimits()));
  }

  _contextRemaining(row) {
    return {
      week_start: row.week_start, run_id: row.run_id, deadline_ms: row.deadline_ms,
      remaining_input: 2097152 - row.input_used,
      remaining_output: 131072 - row.output_used,
      remaining_requests: 24 - row.requests_used,
    };
  }

  /** Only verified model/account scopes, with no duplicate physical quota cells.
   * Groq: console.groq.com/docs/rate-limits; Google: ai.google.dev/gemini-api/docs/rate-limits.
   * Other gateways/shared accounts require their own reviewed scope mapping before admission. */
  _contextQuotaScope(route, catalog) {
    if (!["groq", "gemini"].includes(route.provider)) return null;
    const cfg = catalog.providers?.[route.provider];
    if (["rpm", "rpd", "tpm", "tpd"].some(key => Number(cfg?.[key]) > 0)) return null;
    const account = cfg?.accounts?.find(item => item.id === route.account_id);
    if (!account?.api_key_env || !route.upstream_model || !(Number(route.tpm) > 0)) return null;
    if (cfg.accounts.filter(item => item.api_key_env === account.api_key_env).length !== 1) return null;
    const duplicates = Object.values(catalog.routes_by_id).filter(item =>
      item.provider === route.provider && item.account_id === route.account_id &&
      item.upstream_model === route.upstream_model);
    if (duplicates.length !== 1) return null;
    return `${route.provider}:${route.account_id}:${route.upstream_model}`;
  }

  async _contextStatus(now, selectedRouteIds) {
    const rows = [...this._getSql().exec(
      "SELECT * FROM context_probe_weeks WHERE week_start = ?", this._contextWeek(now)
    )];
    const catalog = this._dispatchLimits();
    return {
      enabled: LLMSchedulerDO.CONTEXT_PROBE_ROUTE_IDS.length > 0,
      catalog_digest: await this._contextCatalogDigest(),
      session: rows[0] ? this._contextRemaining(rows[0]) : null,
      manual_session: this._manualContextStatus(now),
      output_enabled: LLMSchedulerDO.CONTEXT_OUTPUT_ENABLED,
      input_ceilings: LLMSchedulerDO.CONTEXT_INPUT_CEILINGS,
      manual_input_ceilings: LLMSchedulerDO.CONTEXT_MANUAL_INPUT_CEILINGS,
      routes: Object.fromEntries(selectedRouteIds.map(id => [id, {
        quota_scope: this._contextQuotaScope(catalog.routes_by_id[id], catalog),
        enabled: LLMSchedulerDO.CONTEXT_PROBE_ROUTE_IDS.includes(id),
      }])),
    };
  }

  _contextRowBudget(cost) {
    return this._readRowsWrittenToday() + cost <= this._optionalRowStop();
  }

  async _reserveContext(body, now) {
    const validation = validateReserveRequest(body);
    if (!validation.valid) return { ok: false, error: validation.error };
    if (LLMSchedulerDO.CONTEXT_PROBE_ROUTE_IDS.length === 0) return { ok: false, error: "disabled" };
    if (body.catalog_digest !== await this._contextCatalogDigest()) {
      return { ok: false, error: "stale_catalog" };
    }
    const week = this._contextWeek(now);
    if (body.operation === "context_manual_start") return this._startManualContext(body, week, now);
    if (body.operation === "context_manual_finish") return this._finishManualContext(body, week, now);
    if (body.operation === "context_manual_admit") return this._admitContext(body, week, now, true);
    if (body.operation === "context_start") return this._startContext(body, week, now);
    return this._admitContext(body, week, now);
  }

  _manualContextStatus(now) {
    const row = [...this._getSql().exec(
      "SELECT * FROM context_manual_weeks WHERE week_start = ?", this._contextWeek(now)
    )][0];
    return row ? this._manualContextRemaining(row) : null;
  }

  _manualContextRemaining(row) {
    const limits = JSON.parse(row.limits_json);
    return { ...this._contextRemaining(row),
      remaining_input: Math.min(2097152 - row.input_used, limits.max_input - row.run_input_used),
      remaining_output: Math.min(131072 - row.output_used, limits.max_output - row.run_output_used),
      remaining_requests: Math.min(24 - row.requests_used, limits.max_requests - row.run_requests_used),
      weekly_input_used: row.input_used, weekly_output_used: row.output_used,
      weekly_requests_used: row.requests_used };
  }

  _startManualContext(body, week, now) {
    const sql = this._getSql();
    const catalog = this._dispatchLimits();
    for (const id of body.route_ids) {
      const route = catalog.routes_by_id[id];
      if (!LLMSchedulerDO.CONTEXT_PROBE_ROUTE_IDS.includes(id) ||
        (body.dimensions.includes("output") && !LLMSchedulerDO.CONTEXT_OUTPUT_ENABLED)) {
        return { ok: false, error: "disabled" };
      }
      if (!route || route.free !== true || route.rpd === 0) return { ok: false, error: "unknown_target" };
      if (!this._contextQuotaScope(route, catalog)) return { ok: false, error: "quota_unknown" };
      if ((body.dimensions.includes("input") && body.per_call_input >
        (LLMSchedulerDO.CONTEXT_MANUAL_INPUT_CEILINGS[id] ??
          LLMSchedulerDO.CONTEXT_INPUT_CEILINGS[id] ?? 524288)) ||
        (!body.dimensions.includes("output") && body.per_call_output > 256)) {
        return { ok: false, error: "budget_exhausted" };
      }
    }
    const { operation, run_id, catalog_digest, ...limits } = body;
    const encoded = canonicalJson(limits);
    const rows = [...sql.exec("SELECT * FROM context_manual_weeks ORDER BY week_start LIMIT 9")];
    const existing = rows.find(row => row.week_start === week);
    if (existing?.run_id === run_id) {
      if (existing.deadline_ms <= now || existing.catalog_digest !== catalog_digest ||
        existing.limits_json !== encoded) return { ok: false, error: "session_expired" };
      return { ok: true, ...this._manualContextRemaining(existing) };
    }
    if (rows.some(row => BigInt(row.run_id) >= BigInt(run_id)) ||
      (existing && existing.deadline_ms > now)) return { ok: false, error: "session_expired" };
    const cutoff = this._contextWeek(now - 7 * 7 * 86400000);
    const stale = rows.filter(row => row.week_start < cutoff);
    const prune = stale[0];
    const attempts = prune ? [...sql.exec(
      "SELECT attempt_id FROM context_manual_attempts WHERE week_start=? LIMIT 25", prune.week_start
    )] : [];
    if (rows.length > 8 || attempts.length > 24 ||
      (!existing && rows.length - (prune ? 1 : 0) >= 8)) return { ok: false, error: "budget_exhausted" };
    if (!this._contextRowBudget(3 + (prune ? 2 * (attempts.length + 1) : 0))) {
      return { ok: false, error: "daily_row_budget" };
    }
    return this._transactionSync(() => {
      for (const item of attempts) sql.exec(
        "DELETE FROM context_manual_attempts WHERE week_start=? AND attempt_id=?",
        prune.week_start, item.attempt_id);
      if (prune) sql.exec("DELETE FROM context_manual_weeks WHERE week_start=?", prune.week_start);
      if (stale.length > 1) return { ok: false, error: "budget_exhausted" };
      if (existing) sql.exec(`UPDATE context_manual_weeks SET run_id=?, catalog_digest=?,
        deadline_ms=?, limits_json=?, run_input_used=0, run_output_used=0, run_requests_used=0
        WHERE week_start=?`, run_id, catalog_digest, now + 3600000, encoded, week);
      else sql.exec(`INSERT INTO context_manual_weeks
        (week_start,run_id,catalog_digest,deadline_ms,limits_json) VALUES (?,?,?,?,?)`,
      week, run_id, catalog_digest, now + 3600000, encoded);
      const row = { ...(existing || { input_used: 0, output_used: 0, requests_used: 0 }),
        week_start: week, run_id, catalog_digest, deadline_ms: now + 3600000, limits_json: encoded,
        run_input_used: 0, run_output_used: 0, run_requests_used: 0 };
      return { ok: true, ...this._manualContextRemaining(row) };
    });
  }

  _finishManualContext(body, week, now) {
    const sql = this._getSql();
    const row = [...sql.exec("SELECT * FROM context_manual_weeks WHERE week_start=?", week)][0];
    if (!row || row.run_id !== body.run_id || row.catalog_digest !== body.catalog_digest) {
      return { ok: false, error: "session_expired" };
    }
    if (row.deadline_ms <= now) return { ok: true, ...this._manualContextRemaining(row) };
    if (!this._contextRowBudget(2)) return { ok: false, error: "daily_row_budget" };
    return this._transactionSync(() => {
      sql.exec("UPDATE context_manual_weeks SET deadline_ms=? WHERE week_start=?", now, week);
      return { ok: true, ...this._manualContextRemaining({ ...row, deadline_ms: now }) };
    });
  }

  _startContext(body, week, now) {
    const sql = this._getSql();
    const rows = [...sql.exec("SELECT * FROM context_probe_weeks ORDER BY week_start LIMIT 9")];
    const existing = rows.find(row => row.week_start === week);
    if (existing) {
      if (existing.run_id !== body.run_id || existing.deadline_ms <= now) {
        return { ok: false, error: "session_expired" };
      }
      if (existing.catalog_digest !== body.catalog_digest) return { ok: false, error: "stale_catalog" };
      return { ok: true, ...this._contextRemaining(existing) };
    }
    // Require increasing run ids; the newest admitted id is a bounded replay watermark.
    // Check before pruning so even a long-idle runner cannot reopen its old run in a new week.
    if (rows.some(row => BigInt(row.run_id) >= BigInt(body.run_id))) {
      return { ok: false, error: "session_expired" };
    }
    const cutoff = this._contextWeek(now - 7 * 7 * 86400000);
    const stale = rows.filter(row => row.week_start < cutoff);
    const prune = stale[0];
    const attempts = prune ? [...sql.exec(
      "SELECT attempt_id FROM context_probe_attempts WHERE week_start = ? LIMIT 25", prune.week_start
    )] : [];
    if (rows.length > 8 || attempts.length > 24) return { ok: false, error: "budget_exhausted" };
    // Index deletes are billed too; include summary/insert/index/accounting writes up front.
    const cost = 3 + (prune ? 2 * (attempts.length + 1) : 0);
    if (!this._contextRowBudget(cost)) return { ok: false, error: "daily_row_budget" };
    return this._transactionSync(() => {
      for (const item of attempts) sql.exec(
        "DELETE FROM context_probe_attempts WHERE week_start = ? AND attempt_id = ?",
        prune.week_start, item.attempt_id
      );
      if (prune) sql.exec("DELETE FROM context_probe_weeks WHERE week_start = ?", prune.week_start);
      if (stale.length > 1 || rows.length - (prune ? 1 : 0) >= 8) {
        return { ok: false, error: "budget_exhausted" };
      }
      const row = { week_start: week, run_id: body.run_id, catalog_digest: body.catalog_digest,
        deadline_ms: now + 3600000, input_used: 0, output_used: 0, requests_used: 0 };
      sql.exec(`INSERT INTO context_probe_weeks
        (week_start, run_id, catalog_digest, deadline_ms) VALUES (?, ?, ?, ?)`,
      week, body.run_id, body.catalog_digest, row.deadline_ms);
      return { ok: true, ...this._contextRemaining(row) };
    });
  }

  _admitContext(body, week, now, manual = false) {
    const sql = this._getSql();
    const weeks = manual ? "context_manual_weeks" : "context_probe_weeks";
    const receipts = manual ? "context_manual_attempts" : "context_probe_attempts";
    const old = [...sql.exec(
      `SELECT * FROM ${receipts} WHERE week_start = ? AND attempt_id = ?`,
      week, body.attempt_id
    )][0];
    if (old) {
      const same = old.week_start === week && old.run_id === body.run_id &&
        ["route_id", "dimension", "request_digest", "input_tokens", "output_tokens"]
          .every(key => old[key] === body[key]);
      return { ok: false, error: same ? "already_consumed" : "attempt_conflict" };
    }
    const row = [...sql.exec(`SELECT * FROM ${weeks} WHERE week_start = ?`, week)][0];
    if (!row || row.run_id !== body.run_id || row.deadline_ms < now + 205000) {
      return { ok: false, error: "session_expired" };
    }
    if (row.catalog_digest !== body.catalog_digest) return { ok: false, error: "stale_catalog" };
    if (manual) {
      const limits = JSON.parse(row.limits_json);
      if (!limits.route_ids.includes(body.route_id) || !limits.dimensions.includes(body.dimension)) {
        return { ok: false, error: "disabled" };
      }
      if (body.input_tokens > limits.per_call_input || body.output_tokens > limits.per_call_output ||
        row.run_requests_used >= limits.max_requests ||
        row.run_input_used + body.input_tokens > limits.max_input ||
        row.run_output_used + body.output_tokens > limits.max_output) {
        return { ok: false, error: "budget_exhausted" };
      }
    }
    const output = body.dimension === "output";
    if (!LLMSchedulerDO.CONTEXT_PROBE_ROUTE_IDS.includes(body.route_id) ||
      (output && !LLMSchedulerDO.CONTEXT_OUTPUT_ENABLED)) return { ok: false, error: "disabled" };
    const inputCeiling = output ? 2048 : (manual
      ? (LLMSchedulerDO.CONTEXT_MANUAL_INPUT_CEILINGS[body.route_id] ??
        LLMSchedulerDO.CONTEXT_INPUT_CEILINGS[body.route_id] ?? 524288)
      : (LLMSchedulerDO.CONTEXT_INPUT_CEILINGS[body.route_id] ?? 524288));
    if (body.input_tokens > inputCeiling ||
      body.output_tokens > (output ? 32768 : 256) ||
      row.input_used + body.input_tokens > 2097152 ||
      row.output_used + body.output_tokens > 131072 || row.requests_used >= 24) {
      return { ok: false, error: "budget_exhausted" };
    }
    const attempts = [...sql.exec(
      `SELECT route_id FROM ${receipts} WHERE week_start = ? LIMIT 25`, week
    )];
    if (attempts.length >= 24 || attempts.filter(item => item.route_id === body.route_id).length >= (manual ? 12 : 6)) {
      return { ok: false, error: "budget_exhausted" };
    }
    const catalog = this._dispatchLimits();
    const route = Object.hasOwn(catalog.routes_by_id, body.route_id)
      ? catalog.routes_by_id[body.route_id] : null;
    if (!route || route.free !== true || route.rpd === 0) return { ok: false, error: "unknown_target" };
    if (!this._contextQuotaScope(route, catalog)) return { ok: false, error: "quota_unknown" };
    const pause = this._activePauses(now).find(item =>
      item.scope === `provider:${route.provider}` && item.paused_until >= now + 205000);
    if (!pause || (this._inFlightCounts(now, catalog).by_provider[route.provider] || 0) !== 0) {
      return { ok: false, error: "pause_not_drained" };
    }
    // No seeded ledger writes until every read-only admission check has passed.
    const prior = this._routeRow(body.route_id);
    const merged = { ...route, ...(prior || { full_token_budget: burstTokenLimit(route),
      token_budget_updated_at: now }), reset_timezone: catalog.providers[route.provider].reset_timezone || "UTC" };
    const job = { input_token_estimate: body.input_tokens, max_output_token_estimate: body.output_tokens };
    const safeAt = earliestSafeStart(merged, job, now, now,
      { inputRatio: 1, contextProbe: true, estimateFloor: 0 });
    if (safeAt === null || safeAt.notBeforeAt > now) {
      return { ok: false, error: "quota_wait", next_eligible_at: safeAt?.notBeforeAt ?? null };
    }
    // New route row/index + ledger + attempt/index + summary + scheduler; overestimate safely.
    if (!this._contextRowBudget(manual ? 12 : 10)) return { ok: false, error: "daily_row_budget" };
    return this._transactionSync(() => {
      const ledger = this._getOrCreateRouteLedger(body.route_id, now, route);
      const reservation = body.input_tokens + body.output_tokens;
      const charged = this._applyProvisionalReservation({ ...merged, ...ledger }, reservation, now);
      charged.provisional_reservation = Number(ledger.provisional_reservation) || 0;
      this._writeRouteLedger(charged);
      sql.exec(`INSERT INTO ${receipts}
        (attempt_id, week_start, run_id, route_id, dimension, request_digest,
         input_tokens, output_tokens, admitted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`,
      body.attempt_id, week, body.run_id, body.route_id, body.dimension, body.request_digest,
      body.input_tokens, body.output_tokens, now);
      sql.exec(`UPDATE ${weeks} SET input_used=input_used+?, output_used=output_used+?,
        requests_used=requests_used+1 WHERE week_start=?`, body.input_tokens, body.output_tokens, week);
      if (manual) sql.exec(`UPDATE ${weeks} SET run_input_used=run_input_used+?,
        run_output_used=run_output_used+?, run_requests_used=run_requests_used+1 WHERE week_start=?`,
      body.input_tokens, body.output_tokens, week);
      return { ok: true, disposition: "new", attempt_id: body.attempt_id };
    });
  }

  // Cloudflare's SQLite-backed Durable Object storage caps bound parameters per query at 100
  // (https://developers.cloudflare.com/durable-objects/platform/limits/) -- chunk any query whose
  // parameter count scales with caller-supplied batch size (e.g. POLL_BATCH_MAX up to 1000) into
  // multiple queries of at most this many ids each.
  static MAX_SQL_BOUND_PARAMS = 100;
  // attempt_usage: values kept per (day, lane, route) cell for usage_today's percentiles. A busy
  // cell sees a few hundred calls a day; past the cap counts stay exact and percentiles describe
  // the day's first calls. Bounds the row at roughly 20 KB.
  static ATTEMPT_USAGE_SAMPLE_CAP = 2000;
  static CALIBRATION_STATS_LIMIT = 200;
  static FILTERED_FAILURE_LIMIT = 1000;
  // A call at or past 600 s counts as slow: 5/6 of the 720 s most routes pin, and kept at 600 s
  // when the slow reasoning routes moved to the 780 s ceiling (review/58 §12.5) so the series
  // stays comparable.
  static SLOW_CALL_MS = 600_000;

  *_chunks(items, size = LLMSchedulerDO.MAX_SQL_BOUND_PARAMS) {
    for (let offset = 0; offset < items.length; offset += size) {
      yield items.slice(offset, offset + size);
    }
  }

  /**
   * Roll scheduler.utc_day forward and zero both daily counters if the stored day differs from
   * `now`'s UTC day (including a DO idle for more than one day, which still rolls forward exactly
   * once here, not once per elapsed day -- both counters only ever mean "since this stored day
   * started"). Shared by enqueueBatch and claimDispatchWindow so both counters -- and every
   * caller relying on scheduler's row -- see one consistent rollover implementation, not two
   * independently-maintained copies. Must be called inside the RPC's own transactionSync.
   * Returns the current (possibly just-reset) scheduler row.
   */
  _rollUtcDayIfNeeded(now) {
    this._transactionNow = now;
    const sql = this._getSql();
    const today = this._currentUtcDay(now);
    const rows = [...sql.exec(
      `SELECT utc_day, bundle_count_today, lease_count_today, jobs_ingested_today,
              ingress_write_units_today, claim_empty_count_today, claim_reason_counts_json,
              rows_written_today, queued_job_count, last_claim_at,
              last_claim_result, last_claim_reason, last_claim_diagnostics_json,
              recovery_stats_json
       FROM scheduler WHERE id = 1`
    )];
    if (rows.length === 0) {
      sql.exec(
        `INSERT INTO scheduler (
          id, utc_day, bundle_count_today, jobs_ingested_today, ingress_write_units_today,
          claim_empty_count_today, claim_reason_counts_json
        ) VALUES (1, ?, 0, 0, 0, 0, '{}')`,
        today
      );
      return {
        utc_day: today,
        bundle_count_today: 0,
        lease_count_today: 0,
        jobs_ingested_today: 0,
        ingress_write_units_today: 0,
        claim_empty_count_today: 0,
        claim_reason_counts_json: "{}",
        rows_written_today: 0,
        queued_job_count: 0,
      };
    }
    const sched = rows[0];
    if (sched.utc_day !== today) {
      sql.exec(
        `UPDATE scheduler SET utc_day = ?, bundle_count_today = 0, jobs_ingested_today = 0,
         ingress_write_units_today = 0, claim_empty_count_today = 0, lease_count_today = 0,
         completed_today = 0, failed_today = 0, retried_today = 0,
         rows_written_today = 0, claim_reason_counts_json = '{}' WHERE id = 1`,
        today
      );
      // Writes before midnight belong to yesterday's platform budget, not today's.
      this._rowsUnflushed = 0;
      return {
        ...sched,
        utc_day: today,
        bundle_count_today: 0,
        lease_count_today: 0,
        jobs_ingested_today: 0,
        ingress_write_units_today: 0,
        claim_empty_count_today: 0,
        claim_reason_counts_json: "{}",
        rows_written_today: 0,
      };
    }
    return sched;
  }

  /**
   * Backfill the queue counter once for an already-deployed scheduler, then leave all ordinary
   * mutations to the explicit deltas folded into scheduler UPDATEs (see _initSchema) and the
   * hourly recountQueuedJobs. The one COUNT(*) is an
   * intentional migration cost, not an RPC-path diagnostic: subsequent snapshots read only the
   * scheduler singleton. Must run before a transaction changes any queued-job state.
   */
  _ensureQueuedJobCounter() {
    const sql = this._getSql();
    const scheduler = [...sql.exec(
      "SELECT queued_job_count_initialized FROM scheduler WHERE id = 1"
    )][0];
    if (scheduler?.queued_job_count_initialized === 1) return;
    const queued = [...sql.exec(
      "SELECT COUNT(*) AS n FROM jobs WHERE state = 'queued'"
    )][0]?.n || 0;
    sql.exec(
      `UPDATE scheduler SET queued_job_count = ?, queued_job_count_initialized = 1
       WHERE id = 1`,
      queued
    );
  }

  async enqueueBatch(jobs, { decisionBatchCanary = false } = {}) {
    const sql = this._getSql();
    const now = Date.now();
    const maxJobsToday = this._maxJobsPerUtcDay();
    const maxIngressWriteUnits = this._maxIngressWriteUnitsPerUtcDay();

    // The whole batch commits or rolls back as one unit -- see review/44 Unit 2 ("one SQLite
    // transaction for the whole batch"). ctx.storage.transactionSync requires its callback to
    // run fully synchronously (no await inside), which this loop already does.
    return this._transactionSync(() => {
      this._ensureMigratedJobModels();
      this._ensureQueuedJobCounter();
      const rowsPerWriteUnit = this._rowsPerIngressWriteUnit();
      const accepted = [];
      const rejected = [];

      const sched = this._rollUtcDayIfNeeded(now);
      // Count schema/day-roll writes from this RPC before reserving capacity for its batch.
      // The method-level tally runs in the wrapper's finally block, too late to protect one
      // atomic batch from crossing the daily stop in a single request.
      this._drainRowCount();
      // Past the enqueue threshold the day's remaining rows are dispatch's: nothing new is
      // admitted (an exact idempotent replay still is -- it writes nothing).
      const rowBudgetClosed = this._rowsWrittenToday(sched) >= this._enqueueRowStop();
      const rowBudgetBase = this._rowsWrittenToday(sched);
      // Shared per-batch writes: purpose-ledger upserts and the scheduler summary update.
      const batchWriteReserve = 64;
      let rowBudgetReserved = 0;
      const canReserveRows = (rows) =>
        rowBudgetBase + rowBudgetReserved + rows + batchWriteReserve < this._enqueueRowStop();
      const maxQueued = this._maxQueuedJobs();
      const queuedNow = Number(sched.queued_job_count) || 0;
      let jobsIngestedToday = sched.jobs_ingested_today;
      let ingressWriteUnits = sched.ingress_write_units_today || 0;
      const ingressReservations = this._ingressPurposeReservations();
      // Resolved once for the whole batch: both the lane-model check and the write-unit charge
      // canonicalize against it, and it is a static catalog for the life of the call.
      const dispatchLimits = this._dispatchLimits();
      const purposeDeltas = new Map();
      let queuedAdded = 0;
      const purposeUsage = new Map(
        [...sql.exec(
          "SELECT purpose, jobs_ingested, write_units FROM ingress_purpose WHERE utc_day = ?",
          sched.utc_day
        )].map((row) => [row.purpose, row])
      );
      const purposeQueuedCounts = new Map();
      const getPurposeQueuedCount = (purposeName, cap) => {
        if (!purposeQueuedCounts.has(purposeName)) {
          const limit = Number.isFinite(cap) && cap > 0 ? Math.floor(cap) : -1;
          const count = limit > 0
            ? this._purposeQueuedCount(sql, purposeName, limit, sched)
            : [...sql.exec(
                "SELECT COUNT(*) AS count FROM jobs WHERE state = 'queued' AND purpose = ?",
                purposeName
              )][0]?.count || 0;
          purposeQueuedCounts.set(purposeName, count);
        }
        return purposeQueuedCounts.get(purposeName);
      };

      let newlyInsertedCount = 0;
      let newlyAdmittedWriteUnits = 0;
      const batchStatsDeltas = Object.create(null);
      const batchDelta = (model, key, amount) => {
        if (!model) return;
        const delta = batchStatsDeltas[model] ||= Object.create(null);
        delta[key] = (delta[key] || 0) + amount;
      };

      for (const job of jobs) {
        // Check idempotency_key FIRST, before the daily cap. A replay of an already-accepted
        // job must still succeed once the cap is reached that day -- it doesn't consume new
        // admission capacity, and rejecting it as daily_cap_exceeded would orphan the caller's
        // retry of a job that was, in fact, already accepted.
        const existing = [...sql.exec(
          "SELECT id, request_digest, state, priority, created_at, queue_models FROM jobs WHERE idempotency_key = ?",
          job.idempotency_key
        )];

        let submittedPolicy;
        try {
          submittedPolicy = typeof job.policy_json === "string"
            ? JSON.parse(job.policy_json) : job.policy_json || {};
        } catch {
          submittedPolicy = {};
        }
        if (!submittedPolicy || typeof submittedPolicy !== "object" || Array.isArray(submittedPolicy)) {
          submittedPolicy = {};
        }
        const karpoModels = ["karpo-9b-fp8", "karpo-12b-fp8"];
        const requestedModels = [
          ...(Array.isArray(submittedPolicy.allowed_models) ? submittedPolicy.allowed_models : []),
          ...(Array.isArray(submittedPolicy.backup_models) ? submittedPolicy.backup_models : []),
        ];
        if (requestedModels.some(model => karpoModels.includes(model))) {
          const replay = existing.length && existing[0].request_digest === job.request_digest;
          const enabled = decisionBatchCanary ? this.env.DECISION_BATCH_KARPO_CANARY_ENABLED
            : this.env.DECISION_BATCH_KARPO_LIVE_ENABLED;
          if (!replay && enabled !== "true") {
            rejected.push({ id: job.id, reason: "decision_batch_disabled" });
            continue;
          }
          if (!karpoPolicyModel(submittedPolicy)) {
            rejected.push({ id: job.id, reason: "invalid_decision_batch_policy" });
            continue;
          }
        }

        if (existing.length > 0) {
          const row = existing[0];
          if (row.request_digest === job.request_digest) {
            // Idempotent replay: return the existing row's canonical id, tagged with the
            // caller's own submitted id so the caller can always match this response back to
            // its own request even when the canonical id differs (e.g. a retry that generated
            // a fresh id locally before learning the original was already accepted).
            accepted.push({ id: row.id, submitted_id: job.id });
          } else if (rowBudgetClosed) {
            this._logRowBudgetStop("enqueue", {
              rows_written_today: rowBudgetBase,
              rejected_batch_size: jobs.length,
            });
            rejected.push({ id: job.id, reason: "daily_row_budget" });
          } else if (row.state === "leased" || row.state === "unknown_attempt") {
            // A genuinely in-flight attempt is the one case superseding cannot safely cover: its
            // lease_token/bundle_id already reference the old payload, and overwriting the row
            // out from under a call that may still be running risks a result racing back against
            // content that no longer matches what was sent. Reject and let the caller retry once
            // this attempt settles.
            rejected.push({ id: job.id, reason: "idempotency_conflict" });
          } else {
            // Same identity (recipe_hash), different content: supersede the stale row rather
            // than reject it.
            //
            // idempotency_key is derived from the job's *recipe*; request_digest hashes the
            // *payload* actually sent. Any change to payload construction -- 2c3b2ab stopped
            // leaking policy-only fields into the literal provider request body -- changes the
            // digest for every job while every key stays identical. Rejecting that as a conflict
            // is indistinguishable from a real double-submission bug, but it produces a
            // permanent one: nothing ever deletes a non-terminal row, so the stale row blocks its
            // own key forever and the caller's real work never gets in. Production hit exactly
            // this on 2026-08-25: 100% of enqueue-batch calls rejected for five days.
            //
            // Safe for every state but the leased one just excluded above:
            //   - queued: nothing has touched this row yet; overwrite outright.
            //   - completed/failed: the old outcome was produced from payload construction we
            //     now know was wrong (the leaked-fields case failed at every provider with
            //     "Extra inputs are not permitted"); superseding is what lets it be tried again
            //     with the corrected request instead of standing as a permanent false failure.
            //   - purge_pending: safe because confirmPurge is itself guarded by
            //     `state = 'purge_pending'` -- if a purge is mid-flight for the OLD payload_key,
            //     supersede's state change here simply makes that confirmPurge a no-op, leaving
            //     this row correctly 'queued' under the NEW payload_key.
            //
            // The old payload_key (and result_key, if terminal) become unreferenced -- this
            // coordinator holds no B2 credentials to delete them (the same split that makes
            // purgePendingBatch two-phase), and they are small, content-addressed JSON blobs, not
            // the append-only audio artifacts the project's storage-reclaim tooling targets. An
            // orphaned KB-scale text blob is an accepted cost of not losing the job.
            const priority = job.priority !== undefined ? job.priority : 1;
            const policyJson = submittedPolicyJson(job);
            const providerIdempotencyKey = job.provider_idempotency_key || null;
            const purpose = this._purposeForJob({ ...job, policy_json: policyJson });
            // The same gate the new-insert path applies below. Superseding consumes no admission
            // budget, which is exactly why it must not be a way around registration: a stale row
            // whose lane has since been removed (or renamed) would otherwise be resurrected into
            // `queued` under a purpose no reservation covers, and dispatched. The caller's remedy
            // is the same either way -- add the `llm_lanes` entry and recompile.
            if (!Object.hasOwn(ingressReservations, purpose)) {
              rejected.push({ id: job.id, reason: "purpose_not_registered", purpose });
              continue;
            }
            const supersedeOffenders = this._modelsOutsideLane(
              { ...job, policy_json: policyJson },
              ingressReservations[purpose],
              dispatchLimits,
              decisionBatchCanary
            );
            const invalidSupersedeRoutePins = routeIdsOutsideModelPool(
              { ...job, policy_json: policyJson }, dispatchLimits
            );
            if (invalidSupersedeRoutePins.length > 0) {
              rejected.push({
                id: job.id,
                reason: "route_id_not_in_model_pool",
                route_ids: invalidSupersedeRoutePins,
              });
              continue;
            }
            if (supersedeOffenders.length > 0) {
              rejected.push({
                id: job.id,
                reason: "model_not_in_lane",
                purpose,
                models: supersedeOffenders,
              });
              continue;
            }
            if (
              this._backupThresholdBelowLaneMinimum(
                { ...job, policy_json: policyJson },
                ingressReservations[purpose]
              )
            ) {
              rejected.push({
                id: job.id,
                reason: "backup_after_attempts_below_lane_minimum",
                purpose,
              });
              continue;
            }
            if (row.state !== "queued" && queuedNow + queuedAdded >= maxQueued) {
              rejected.push({ id: job.id, reason: "queue_full" });
              continue;
            }
            if (row.state !== "queued") {
              const purposeMaxQueued = Number(ingressReservations[purpose]?.max_queued_jobs);
              if (
                Number.isFinite(purposeMaxQueued) &&
                purposeMaxQueued > 0 &&
                getPurposeQueuedCount(purpose, purposeMaxQueued) >= purposeMaxQueued
              ) {
                rejected.push({ id: job.id, reason: "purpose_queue_full" });
                continue;
              }
            }
            const supersedeUnits = this._ingressWriteUnitsFor({
              ...job,
              policy_json: policyJson,
            });
            // Superseding does not consume admission quota, but it rewrites the job indexes and
            // rebuilds its model indexes. Four rows per write unit conservatively bounds that
            // real write load so a stale payload cannot bypass the daily row brake.
            const supersedeRows = 4 * supersedeUnits;
            if (!canReserveRows(supersedeRows)) {
              this._logRowBudgetStop("enqueue_supersede_reservation", {
                rows_written_today: rowBudgetBase,
                rows_reserved_in_batch: rowBudgetReserved,
                supersede_estimated_rows: supersedeRows,
                shared_batch_reserve_rows: batchWriteReserve,
                projected_rows: rowBudgetBase + rowBudgetReserved + supersedeRows + batchWriteReserve,
                batch_size: jobs.length,
              });
              rejected.push({ id: job.id, reason: "daily_row_budget" });
              continue;
            }
            if (row.state !== "queued") queuedAdded += 1;
            // The allowed-model set can itself have changed between the old and new payload, so
            // rebuild the index rather than trust whatever it already held (or didn't -- a
            // completed/failed row has none, since claiming deletes it). Unindex under the OLD
            // key before the UPDATE moves priority/created_at, so the priority trigger and the
            // primary-key deletes both see the key the rows were written with.
            if (row.state === "queued") this._unindexQueuedJob(row);
            // created_at moves with the queue key: a superseded job re-enters the queue as of now,
            // as it always did, and jobs.created_at stays the key its index rows carry.
            const supersededJob = {
              ...job, id: row.id, policy_json: policyJson, priority, created_at: now,
            };
            const queueModels = this._modelsToIndex(supersededJob);
            sql.exec(
              `UPDATE jobs SET
                 request_digest = ?, provider_idempotency_key = ?, state = 'queued',
                 priority = ?, purpose = ?, policy_json = ?, prompt_family = ?,
                 input_token_estimate = ?, max_output_token_estimate = ?, payload_key = ?,
                 result_key = NULL, terminal_reason = NULL, terminal_catalog_digest = NULL,
                 lease_token = NULL, lease_route_id = NULL,
                 lease_expires_at = NULL, bundle_id = NULL, attempts = 0,
                 transient_retry_count = 0, payload_read_failures = 0, queue_models = ?, size_excluded_routes = NULL,
                 quota_excluded_routes = NULL,
                 response_timeout_routes = NULL, busy_ms = 0, route_turns = NULL,
                 decision_batch_mode = ?,
                 created_at = ?, updated_at = ?
               WHERE id = ?`,
              job.request_digest,
              providerIdempotencyKey,
              priority,
              purpose,
              policyJson,
              job.prompt_family,
              job.input_token_estimate,
              job.max_output_token_estimate,
              job.payload_key,
              JSON.stringify(queueModels),
              karpoPolicyModel(submittedPolicy) ? (decisionBatchCanary ? "canary" : "live") : null,
              now,
              now,
              row.id
            );
            this._indexQueuedJobModels(supersededJob, queueModels);
            if (row.state === "queued") {
              for (const model of parseQueueModels(row.queue_models) || []) {
                if (["karpo-9b-fp8", "karpo-12b-fp8"].includes(model)) batchDelta(model, "queued", -1);
              }
            }
            batchDelta(karpoPolicyModel(submittedPolicy), "queued", 1);
            rowBudgetReserved += supersedeRows;
            if (row.state !== "queued" && purposeQueuedCounts.has(purpose)) {
              purposeQueuedCounts.set(purpose, purposeQueuedCounts.get(purpose) + 1);
            }
            // Superseding replaces a row that already existed; it is not new admission and must
            // not consume today's cap, for the same reason an idempotent replay doesn't.
            accepted.push({ id: row.id, submitted_id: job.id, superseded: true });
          }
          continue;
        }

        if (rowBudgetClosed) {
          this._logRowBudgetStop("enqueue", {
            rows_written_today: rowBudgetBase,
            rejected_batch_size: jobs.length,
          });
          rejected.push({ id: job.id, reason: "daily_row_budget" });
          continue;
        }
        // The pending-work cap: a backlog beyond what dispatch can drain in several days only
        // ages, so new work waits in the producer instead of in the DO.
        if (queuedNow + queuedAdded >= maxQueued) {
          rejected.push({ id: job.id, reason: "queue_full" });
          continue;
        }
        // Only a genuinely new job consumes daily admission capacity.
        if (jobsIngestedToday + newlyInsertedCount >= maxJobsToday) {
          rejected.push({ id: job.id, reason: "daily_cap_exceeded" });
          continue;
        }

        // Insert new job
        const priority = job.priority !== undefined ? job.priority : 1;
        const policyJson = submittedPolicyJson(job);
        const providerIdempotencyKey = job.provider_idempotency_key || null;
        const purpose = this._purposeForJob({ ...job, policy_json: policyJson });
        // An unregistered purpose is rejected, never absorbed into unreserved headroom. Falling
        // through was how a new verb/task (a second judge, a new extractor) could quietly start
        // competing with the scheduled production lanes for capacity nobody had budgeted, with no
        // symptom until those lanes started missing their daily quota. The fix is a new
        // `llm_lanes` entry in config/site_config.yml plus `python scripts/compile_llm_lanes.py`.
        if (!Object.hasOwn(ingressReservations, purpose)) {
          rejected.push({ id: job.id, reason: "purpose_not_registered", purpose });
          continue;
        }
        const reservation = ingressReservations[purpose] || {};
        // A registered purpose still may not route outside its own lane -- see
        // `_modelsOutsideLane`. Checked before any budget arithmetic so a job that cannot legally
        // run never consumes the day's admission.
        const offendingModels = this._modelsOutsideLane(
          { ...job, policy_json: policyJson },
          reservation,
          dispatchLimits,
          decisionBatchCanary
        );
        const invalidRoutePins = routeIdsOutsideModelPool(
          { ...job, policy_json: policyJson }, dispatchLimits
        );
        if (invalidRoutePins.length > 0) {
          rejected.push({
            id: job.id,
            reason: "route_id_not_in_model_pool",
            route_ids: invalidRoutePins,
          });
          continue;
        }
        if (offendingModels.length > 0) {
          rejected.push({
            id: job.id,
            reason: "model_not_in_lane",
            purpose,
            models: offendingModels,
          });
          continue;
        }
        if (this._backupThresholdBelowLaneMinimum({ ...job, policy_json: policyJson }, reservation)) {
          rejected.push({
            id: job.id,
            reason: "backup_after_attempts_below_lane_minimum",
            purpose,
          });
          continue;
        }
        const purposeUsageRow = purposeUsage.get(purpose) || {
          jobs_ingested: 0,
          write_units: 0,
        };
        const writeUnits = this._ingressWriteUnitsFor({ ...job, policy_json: policyJson });
        const purposeMaxQueued = Number(reservation.max_queued_jobs);
        if (
          Number.isFinite(purposeMaxQueued) &&
          purposeMaxQueued > 0 &&
          getPurposeQueuedCount(purpose, purposeMaxQueued) >= purposeMaxQueued
        ) {
          rejected.push({ id: job.id, reason: "purpose_queue_full" });
          continue;
        }
        const purposeWriteLimit = Number(reservation.daily_write_units);
        if (
          Number.isFinite(purposeWriteLimit) &&
          purposeWriteLimit >= 0 &&
          purposeUsageRow.write_units + writeUnits > purposeWriteLimit
        ) {
          rejected.push({ id: job.id, reason: "purpose_write_budget_exceeded" });
          continue;
        }
        // A purpose may consume its own reserved write budget plus globally unreserved headroom,
        // but must leave every other configured purpose enough capacity to use its reservation
        // -- except for the part of it the end-of-day schedule releases back to whoever can still
        // run work (`_reservationBorrowFraction`).
        const otherReservations = Object.entries(ingressReservations).reduce(
          (sum, [otherPurpose, config]) => {
            // `_`-prefixed keys are metadata, as in ingressStatus and the reserved-total clamp.
            if (otherPurpose === purpose || otherPurpose.startsWith("_")) return sum;
            const reserved = Number(config?.reserved_write_units);
            if (!Number.isFinite(reserved) || reserved <= 0) return sum;
            return sum + Math.max(0, reserved - (purposeUsage.get(otherPurpose)?.write_units || 0));
          },
          0
        );
        const withheldReservations = this._withheldReservationUnits(otherReservations, now);
        if (
          ingressWriteUnits + newlyAdmittedWriteUnits + writeUnits >
          maxIngressWriteUnits - withheldReservations
        ) {
          rejected.push({ id: job.id, reason: "ingress_write_budget_reserved" });
          continue;
        }

        // Re-check row headroom for every job. Checking only at batch entry allowed one
        // ENQUEUE_BATCH_MAX-sized request to start just below the stop and commit thousands of
        // jobs before the next claim observed the limit.
        const estimatedRows = rowsPerWriteUnit * writeUnits;
        if (!canReserveRows(estimatedRows)) {
          this._logRowBudgetStop("enqueue_batch_reservation", {
            rows_written_today: rowBudgetBase,
            rows_reserved_in_batch: rowBudgetReserved,
            next_job_estimated_rows: estimatedRows,
            shared_batch_reserve_rows: batchWriteReserve,
            projected_rows: rowBudgetBase + rowBudgetReserved + estimatedRows + batchWriteReserve,
            batch_size: jobs.length,
          });
          rejected.push({ id: job.id, reason: "daily_row_budget" });
          continue;
        }

        const queuedJob = { ...job, policy_json: policyJson, priority, created_at: now };
        const queueModels = this._modelsToIndex(queuedJob);
        sql.exec(
          `INSERT INTO jobs (
            id, idempotency_key, request_digest, provider_idempotency_key,
            state, priority, purpose, policy_json, prompt_family,
            input_token_estimate, max_output_token_estimate,
            payload_key, attempts, queue_models, decision_batch_mode, created_at, updated_at
          ) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)`,
          job.id,
          job.idempotency_key,
          job.request_digest,
          providerIdempotencyKey,
          priority,
          purpose,
          policyJson,
          job.prompt_family,
          job.input_token_estimate,
          job.max_output_token_estimate,
          job.payload_key,
          JSON.stringify(queueModels),
          karpoPolicyModel(submittedPolicy) ? (decisionBatchCanary ? "canary" : "live") : null,
          now,
          now
        );
        this._indexQueuedJobModels(queuedJob, queueModels);
        batchDelta(karpoPolicyModel(submittedPolicy), "queued", 1);
        batchDelta(karpoPolicyModel(submittedPolicy), "ingested", 1);

        newlyInsertedCount++;
        queuedAdded += 1;
        newlyAdmittedWriteUnits += writeUnits;
        rowBudgetReserved += estimatedRows;
        purposeUsage.set(purpose, {
          jobs_ingested: purposeUsageRow.jobs_ingested + 1,
          write_units: purposeUsageRow.write_units + writeUnits,
        });
        const delta = purposeDeltas.get(purpose) || { jobs: 0, units: 0 };
        delta.jobs += 1;
        delta.units += writeUnits;
        purposeDeltas.set(purpose, delta);
        if (purposeQueuedCounts.has(purpose)) {
          purposeQueuedCounts.set(purpose, purposeQueuedCounts.get(purpose) + 1);
        }
        accepted.push({ id: job.id, submitted_id: job.id });
      }

      // One ledger upsert per purpose per batch, not per job: admission above reads the
      // in-memory purposeUsage, so the persisted row only needs the batch's net delta (a billed
      // row saved per admitted job). The whole batch is one transaction either way.
      for (const [purpose, delta] of purposeDeltas) {
        sql.exec(
          `INSERT INTO ingress_purpose (utc_day, purpose, jobs_ingested, write_units)
           VALUES (?, ?, ?, ?)
           ON CONFLICT (utc_day, purpose) DO UPDATE SET
             jobs_ingested = jobs_ingested + excluded.jobs_ingested,
             write_units = write_units + excluded.write_units`,
          sched.utc_day,
          purpose,
          delta.jobs,
          delta.units
        );
      }

      if (newlyInsertedCount > 0 || queuedAdded > 0) {
        // The row counter rides on this write too (see _rowsWrittenToday).
        sql.exec(
          `UPDATE scheduler SET jobs_ingested_today = jobs_ingested_today + ?,
           ingress_write_units_today = ingress_write_units_today + ?,
           queued_job_count = queued_job_count + ?,
           rows_written_today = rows_written_today + ? WHERE id = 1`,
          newlyInsertedCount,
          newlyAdmittedWriteUnits,
          queuedAdded,
          this._takeUnflushedRows()
        );
      }

      this._updateDecisionBatchStats(batchStatsDeltas, now);
      return { accepted, rejected };
    });
  }

  /** Apply bounded job-count deltas in the same transaction as their queue transitions. */
  _updateDecisionBatchStats(deltas, now = Date.now()) {
    if (!Object.keys(deltas).length) return;
    const sql = this._getSql();
    const [row] = [...sql.exec("SELECT decision_batch_stats_json FROM scheduler WHERE id=1")];
    const stats = parseJsonObject(row?.decision_batch_stats_json);
    const day = new Date(now).toISOString().slice(0, 10);
    const models = ["karpo-9b-fp8", "karpo-12b-fp8"];
    if (!stats.models || typeof stats.models !== "object") stats.models = {};
    if (stats.utc_day !== day) {
      for (const model of models) {
        if (stats.models[model]) {
          stats.models[model].done = 0;
          stats.models[model].ingested = 0;
        }
      }
      stats.utc_day = day;
    }
    for (const [model, delta] of Object.entries(deltas)) {
      if (!models.includes(model)) throw new Error("invalid decision batch stats model");
      const current = stats.models[model] || { queued: 0, in_flight: 0, done: 0, ingested: 0 };
      for (const key of ["queued", "in_flight", "done", "ingested"]) {
        const next = (Number(current[key]) || 0) + (Number(delta[key]) || 0);
        if (next < 0) throw new Error("decision batch stats underflow");
        current[key] = next;
      }
      stats.models[model] = current;
    }
    sql.exec("UPDATE scheduler SET decision_batch_stats_json=? WHERE id=1", JSON.stringify(stats));
  }

  /**
   * Zero a model's stored queued count when it has no queued job in either claim mode. A job that
   * leaves the queue by a path other than claim or cancel (a sweep failing it) never decrements
   * it, so `/v2/stats` would report phantom work forever.
   */
  _repairDecisionBatchQueuedCount(model, now) {
    const sql = this._getSql();
    const [scheduler] = [...sql.exec("SELECT decision_batch_stats_json FROM scheduler WHERE id=1")];
    const queued = parseJsonObject(scheduler?.decision_batch_stats_json)?.models?.[model]?.queued;
    if (!queued) return;
    const any = this._compactQueueEnabled()
      ? readCompactCandidates(sql, model, 1).length
      : [...sql.exec(`SELECT 1 FROM job_models JOIN jobs ON jobs.id = job_models.job_id
          WHERE job_models.model = ? AND jobs.state = 'queued' LIMIT 1`, model)].length;
    if (!any) this._updateDecisionBatchStats({ [model]: { queued: -queued } }, now);
  }

  /** Claim a FIFO batch for one Karpo model without entering the hosted lease registry. */
  async claimDecisionBatch({ model, mode }, now = Date.now()) {
    const routeByModel = {
      "karpo-9b-fp8": "cloud_run_karpo_9b_fp8",
      "karpo-12b-fp8": "cloud_run_karpo_12b_fp8",
    };
    if (!Object.hasOwn(routeByModel, model) || !["canary", "live"].includes(mode)) {
      throw new Error("invalid decision batch claim");
    }
    const sql = this._getSql();
    return this._transactionSync(() => {
      const fifoPackets = packets => {
        if (!packets.length) return [];
        const rows = [];
        for (const chunk of this._chunks(packets.map(packet => packet.job_id))) {
          const placeholders = chunk.map(() => "?").join(",");
          rows.push(...sql.exec(`SELECT id, priority, created_at FROM jobs
            WHERE id IN (${placeholders})`, ...chunk));
        }
        const byId = new Map(rows.map(row => [row.id, row]));
        if (byId.size !== packets.length) throw new Error("claim member missing");
        return [...packets].sort((a, b) => {
          const left = byId.get(a.job_id), right = byId.get(b.job_id);
          return left.priority - right.priority || left.created_at - right.created_at ||
            (a.job_id < b.job_id ? -1 : a.job_id > b.job_id ? 1 : 0);
        });
      };
      const [current] = [...sql.exec("SELECT * FROM decision_batch_claims WHERE model = ?", model)];
      if (current && !["finished", "failed", "released"].includes(current.phase)) {
        return { status: "claimed", claim: {
          claim_id: current.claim_id, utc_day: current.utc_day, model: current.model,
          mode: current.mode, packets: fifoPackets(JSON.parse(current.packet_bindings_json)),
        } };
      }
      const enabled = mode === "canary" ? this.env.DECISION_BATCH_KARPO_CANARY_ENABLED
        : this.env.DECISION_BATCH_KARPO_LIVE_ENABLED;
      const route = routeByModel[model];
      const paused = this._activePauses(now).some(row =>
        ["global", "provider:cloud_run", `route:${route}`].includes(row.scope));
      if (enabled !== "true" || paused) return { status: "paused" };
      this._ensureMigratedJobModels();
      this._ensureQueuedJobCounter();
      let jobs;
      if (this._compactQueueEnabled()) {
        jobs = [];
        let after = null, scanned = 0;
        const cap = this._maxQueuedJobs();
        while (jobs.length < 256 && scanned < cap) {
          const page = readCompactCandidates(sql, model, Math.min(1000, cap - scanned), after);
          if (!page.length) break;
          jobs.push(...page.filter(row => row.decision_batch_mode === mode).slice(0, 256 - jobs.length));
          scanned += page.length;
          const last = page[page.length - 1];
          after = [last.jm_priority, last.jm_created_at, last.id];
        }
      } else {
        jobs = [...sql.exec(`SELECT jobs.*, job_models.priority AS jm_priority,
              job_models.created_at AS jm_created_at FROM job_models
            JOIN jobs ON jobs.id = job_models.job_id
            WHERE job_models.model = ? AND jobs.state = 'queued' AND jobs.decision_batch_mode = ?
            ORDER BY job_models.priority, job_models.created_at, job_models.job_id LIMIT 256`, model, mode)];
      }
      if (!jobs.length) {
        this._repairDecisionBatchQueuedCount(model, now);
        return { status: "idle" };
      }
      for (const job of jobs) {
        const models = parseQueueModels(job.queue_models);
        const policy = parseJsonObject(job.policy_json);
        if (models?.length !== 1 || models[0] !== model || karpoPolicyModel(policy) !== model) {
          throw new Error("invalid decision batch job policy");
        }
      }
      const claimId = crypto.randomUUID();
      const day = new Date(now).toISOString().slice(0, 10);
      sql.exec("DELETE FROM decision_batch_pages WHERE model=?", model);
      const packets = jobs.map(job => ({ job_id: job.id, request_digest: job.request_digest,
        payload_key: job.payload_key })).sort((a, b) =>
        a.job_id < b.job_id ? -1 : a.job_id > b.job_id ? 1 : 0);
      for (const job of jobs) {
        this._unindexQueuedJob(job);
        sql.exec(`UPDATE jobs SET state='leased', lease_token=?, lease_route_id=?,
          lease_expires_at=NULL, bundle_id=NULL, updated_at=? WHERE id=? AND state='queued'`,
        claimId, route, now, job.id);
      }
      sql.exec("UPDATE scheduler SET queued_job_count = MAX(0, queued_job_count - ?) WHERE id=1", jobs.length);
      this._updateDecisionBatchStats({ [model]: { queued: -jobs.length, in_flight: jobs.length } }, now);
      sql.exec(`INSERT INTO decision_batch_claims
        (model, claim_id, utc_day, mode, phase, packet_bindings_json)
        VALUES (?, ?, ?, ?, 'claimed', ?)
        ON CONFLICT(model) DO UPDATE SET claim_id=excluded.claim_id, utc_day=excluded.utc_day,
          mode=excluded.mode, phase=excluded.phase, packet_bindings_json=excluded.packet_bindings_json,
          attempt_id=NULL, manifest_id=NULL, execution=NULL, last_operation_digest=NULL`,
      model, claimId, day, mode, JSON.stringify(packets));
      return { status: "claimed", claim: { claim_id: claimId, utc_day: day, model, mode,
        packets: fifoPackets(packets) } };
    });
  }

  /**
   * Manual diagnosis of one Karpo model's jobs (never scheduled): counts by state and claim mode,
   * the oldest rows of each group and the stored per-model counters. It scans the jobs table once,
   * so it is exposed only to the bridge token and returns no payloads, keys or policies.
   */
  async inspectDecisionBatchQueue({ model }) {
    if (!["karpo-9b-fp8", "karpo-12b-fp8"].includes(model)) {
      throw new Error("invalid decision batch model");
    }
    const sql = this._getSql();
    // Match the parsed model in either list, as admission does: an escaped spelling of the same
    // name must still match, and a malformed legacy policy simply matches nothing.
    const forModel = `EXISTS (SELECT 1 FROM json_each(
        CASE WHEN json_valid(policy_json) THEN policy_json ELSE '{}' END, '$.allowed_models')
        WHERE value = ?1)
      OR EXISTS (SELECT 1 FROM json_each(
        CASE WHEN json_valid(policy_json) THEN policy_json ELSE '{}' END, '$.backup_models')
        WHERE value = ?1)`;
    const rows = [...sql.exec(`SELECT id, state, decision_batch_mode AS mode, priority, created_at,
        updated_at, lease_route_id, terminal_reason FROM jobs WHERE ${forModel}`, model)];
    const byGroup = new Map();
    for (const row of rows) {
      const key = JSON.stringify([row.state, row.mode, row.terminal_reason]);
      const group = byGroup.get(key) || { state: row.state, mode: row.mode,
        terminal_reason: row.terminal_reason, jobs: 0, oldest_created_at: row.created_at,
        newest_updated_at: row.updated_at };
      group.jobs += 1;
      group.oldest_created_at = Math.min(group.oldest_created_at, row.created_at);
      group.newest_updated_at = Math.max(group.newest_updated_at, row.updated_at);
      byGroup.set(key, group);
    }
    const groups = [...byGroup.values()].sort((a, b) =>
      String(a.state).localeCompare(String(b.state)) || String(a.mode).localeCompare(String(b.mode)));
    const oldest = rows
      .filter(row => !["completed", "failed", "purge_pending"].includes(row.state))
      .sort((a, b) => a.created_at - b.created_at || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0))
      .slice(0, 10)
      .map(({ updated_at: _updated, ...row }) => row);
    const [scheduler] = [...sql.exec("SELECT decision_batch_stats_json FROM scheduler WHERE id=1")];
    const counters = parseJsonObject(scheduler?.decision_batch_stats_json)?.models?.[model] ?? null;
    const [claim] = [...sql.exec(
      "SELECT claim_id, utc_day, mode, phase, attempt_id, execution FROM decision_batch_claims WHERE model = ?",
      model
    )];
    return { model, groups, oldest_open: oldest, counters, claim: claim ?? null };
  }

  /** Return a claim header without exposing its packet evidence or payload locations. */
  async decisionBatchStatus({ model }) {
    if (!["karpo-9b-fp8", "karpo-12b-fp8"].includes(model)) {
      throw new Error("invalid decision batch model");
    }
    const [row] = [...this._getSql().exec(
      "SELECT * FROM decision_batch_claims WHERE model = ?", model
    )];
    if (!row) return { status: "idle" };
    return { status: "claimed", claim: {
      claim_id: row.claim_id, utc_day: row.utc_day, model: row.model, mode: row.mode,
      phase: row.phase, attempt_id: row.attempt_id, manifest_id: row.manifest_id,
      execution: row.execution, packet_count: JSON.parse(row.packet_bindings_json).length,
    } };
  }

  /** Fence a result page before external writes, then record that those writes completed. */
  async stageDecisionBatchPage(operation) {
    const { model, claim_id: claimId, attempt_id: attemptId, manifest_id: manifestId,
      execution, receipt_id: receiptId, offset, packets, complete } = operation || {};
    if (!["karpo-9b-fp8", "karpo-12b-fp8"].includes(model) ||
        typeof claimId !== "string" || typeof attemptId !== "string" ||
        typeof manifestId !== "string" || typeof execution !== "string" ||
        !/^[a-f0-9]{64}$/.test(receiptId || "") || !Number.isInteger(offset) ||
        offset < 0 || offset % 16 || !Array.isArray(packets) || !packets.length ||
        packets.length > 16 || typeof complete !== "boolean") {
      throw new Error("invalid decision batch page");
    }
    const packetsJson = canonicalJson(packets);
    const digest = await sha256Hex(packetsJson);
    const sql = this._getSql();
    return this._transactionSync(() => {
      const [claim] = sql.exec("SELECT * FROM decision_batch_claims WHERE model=?", model);
      if (!claim || claim.claim_id !== claimId || claim.attempt_id !== attemptId ||
          claim.manifest_id !== manifestId || claim.execution !== execution ||
          !["submitted", "finished"].includes(claim.phase)) throw new Error("stale decision batch page");
      const members = JSON.parse(claim.packet_bindings_json);
      const expected = members.slice(offset, offset + 16);
      if (expected.length !== packets.length || packets.some((packet, i) =>
        packet?.job_id !== expected[i].job_id || packet.request_digest !== expected[i].request_digest)) {
        throw new Error("decision batch page membership mismatch");
      }
      const [prior] = sql.exec(`SELECT * FROM decision_batch_pages
        WHERE model=? AND claim_id=? AND page_offset=?`, model, claimId, offset);
      if (prior && (prior.digest !== digest || prior.receipt_id !== receiptId || prior.packets_json !== packetsJson)) {
        throw new Error("conflicting decision batch page");
      }
      if (!prior) {
        if (complete || claim.phase !== "submitted") throw new Error("decision batch page not reserved");
        sql.exec(`INSERT INTO decision_batch_pages
          (model, claim_id, page_offset, receipt_id, digest, packets_json) VALUES (?, ?, ?, ?, ?, ?)`,
        model, claimId, offset, receiptId, digest, packetsJson);
      } else if (complete && !prior.completed) {
        sql.exec(`UPDATE decision_batch_pages SET completed=1
          WHERE model=? AND claim_id=? AND page_offset=?`, model, claimId, offset);
      }
      return { status: prior?.completed ? "replay" : "applied", completed: Boolean(prior?.completed || complete) };
    });
  }

  /** Settle only after every immutable page is durably verified and written. */
  async finishDecisionBatchPages(operation) {
    const { model, claim_id: claimId, receipt_id: receiptId } = operation;
    const sql = this._getSql();
    const [claim] = sql.exec("SELECT * FROM decision_batch_claims WHERE model=?", model);
    if (!claim || claim.claim_id !== claimId) return { status: "stale" };
    const members = JSON.parse(claim.packet_bindings_json);
    const pages = [...sql.exec(`SELECT * FROM decision_batch_pages
      WHERE model=? AND claim_id=? ORDER BY page_offset`, model, claimId)];
    const count = Math.ceil(members.length / 16);
    if (pages.length !== count || pages.some((page, i) =>
      page.page_offset !== i * 16 || !page.completed || page.receipt_id !== receiptId)) {
      throw new Error("decision batch pages incomplete");
    }
    const packets = pages.flatMap(page => JSON.parse(page.packets_json));
    return this._finishDecisionBatch({ ...operation, action: "finish", packets });
  }

  /** Fence the immutable manifest/attempt before submission and record a matched execution. */
  async settleDecisionBatch(operation) {
    const { model, claim_id: claimId, action, attempt_id: attemptId,
      manifest_id: manifestId, execution } = operation || {};
    if (action === "release_unlaunched") return this._releaseDecisionBatch(operation);
    if (action === "finish_failure") return this._failDecisionBatch(operation);
    if (action === "finish") return this._finishDecisionBatch(operation);
    const keys = ["schema_version", "model", "claim_id", "action", "attempt_id", "manifest_id",
      ...(action === "observe_execution" ? ["execution"] : [])];
    if (!["karpo-9b-fp8", "karpo-12b-fp8"].includes(model) ||
        operation.schema_version !== 1 || Object.keys(operation).length !== keys.length ||
        keys.some(key => !Object.hasOwn(operation, key)) ||
        typeof claimId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(claimId) ||
        !["bind_attempt", "observe_execution"].includes(action) ||
        typeof attemptId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(attemptId) ||
        typeof manifestId !== "string" || !/^[a-f0-9]{64}$/.test(manifestId)) {
      throw new Error("invalid decision batch settlement");
    }
    if (action === "bind_attempt" && execution !== undefined) throw new Error("unexpected execution");
    if (action === "observe_execution") {
      const name = model === "karpo-9b-fp8" ? "citypods-karpo-9b-fp8-l4" : "citypods-karpo-12b-fp8-l4";
      const match = typeof execution === "string" && execution.match(
        /^projects\/([a-z0-9-]+)\/locations\/us-east4\/jobs\/([a-z0-9-]+)\/executions\/([a-zA-Z0-9_-]+)$/
      );
      if (!match || match[2] !== name) throw new Error("invalid decision batch execution");
    }
    const digest = await sha256Hex(canonicalJson(operation));
    const sql = this._getSql();
    return this._transactionSync(() => {
      const [row] = [...sql.exec("SELECT * FROM decision_batch_claims WHERE model = ?", model)];
      if (!row || row.claim_id !== claimId) return { status: "stale" };
      if (row.last_operation_digest === digest) return { status: "replay" };
      if (action === "bind_attempt") {
        if (row.attempt_id === attemptId && row.manifest_id === manifestId) {
          return { status: "replay" };
        }
        if (row.attempt_id !== null || row.manifest_id !== null || row.phase !== "claimed") {
          throw new Error("conflicting decision batch attempt");
        }
        sql.exec(`UPDATE decision_batch_claims SET attempt_id=?, manifest_id=?, phase='bound',
          last_operation_digest=? WHERE model=? AND claim_id=?`, attemptId, manifestId, digest, model, claimId);
      } else {
        if (row.attempt_id !== attemptId || row.manifest_id !== manifestId ||
            (row.execution !== null && row.execution !== execution) ||
            !["bound", "submitted"].includes(row.phase)) {
          throw new Error("conflicting decision batch execution");
        }
        if (row.execution === execution) return { status: "replay" };
        sql.exec(`UPDATE decision_batch_claims SET execution=?, phase='submitted',
          last_operation_digest=? WHERE model=? AND claim_id=?`, execution, digest, model, claimId);
      }
      return { status: "applied" };
    });
  }

  async _releaseDecisionBatch(operation) {
    const { model, claim_id: claimId, packets } = operation || {};
    if (!operation || Object.keys(operation).sort().join(",") !==
        "action,claim_id,model,packets,schema_version" || operation.schema_version !== 1 ||
        !["karpo-9b-fp8", "karpo-12b-fp8"].includes(model) ||
        typeof claimId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(claimId) ||
        !packets || typeof packets !== "object" || Array.isArray(packets) ||
        Object.keys(packets).sort().join(",") !== "rejected,retain" ||
        !Array.isArray(packets.retain) || !Array.isArray(packets.rejected) ||
        packets.retain.some(id => typeof id !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(id)) ||
        packets.rejected.some(item => !item || typeof item !== "object" || Array.isArray(item) ||
          Object.keys(item).sort().join(",") !== "job_id,reason" ||
          typeof item.job_id !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(item.job_id) ||
          typeof item.reason !== "string" || !/^[a-z0-9_]{1,80}$/.test(item.reason))) {
      throw new Error("invalid decision batch release");
    }
    const digest = await sha256Hex(canonicalJson(operation));
    const sql = this._getSql();
    return this._transactionSync(() => {
      const [claim] = [...sql.exec("SELECT * FROM decision_batch_claims WHERE model=?", model)];
      if (!claim || claim.claim_id !== claimId) return { status: "stale" };
      if (claim.last_operation_digest === digest) return { status: "replay" };
      // The bridge may release a whole bound claim after checking the admission ledger.
      // Partial changes remain forbidden once the manifest and attempt are fenced.
      const fullBoundRelease = claim.phase === "bound" && claim.execution === null &&
        packets.retain.length === 0 && packets.rejected.length === 0;
      if (!(claim.phase === "claimed" && claim.attempt_id === null) && !fullBoundRelease) {
        throw new Error("decision batch membership is fenced");
      }
      const members = JSON.parse(claim.packet_bindings_json);
      const ids = members.map(member => member.job_id);
      const reject = new Map(packets.rejected.map(item => [item.job_id, item.reason]));
      const retain = new Set(packets.retain);
      if (retain.size !== packets.retain.length || reject.size !== packets.rejected.length ||
          [...retain].some(id => !ids.includes(id) || reject.has(id)) ||
          [...reject.keys()].some(id => !ids.includes(id))) {
        throw new Error("invalid decision batch release membership");
      }
      const jobs = [];
      for (const chunk of this._chunks(ids)) {
        const placeholders = chunk.map(() => "?").join(",");
        jobs.push(...sql.exec(`SELECT * FROM jobs WHERE id IN (${placeholders})`, ...chunk));
      }
      if (jobs.length !== ids.length || jobs.some(job => job.state !== "leased" || job.lease_token !== claimId)) {
        throw new Error("stale decision batch lease");
      }
      jobs.sort((a, b) => a.priority - b.priority || a.created_at - b.created_at ||
        (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
      const eligible = jobs.filter(job => !reject.has(job.id)).map(job => job.id);
      if (JSON.stringify(packets.retain) !== JSON.stringify(eligible.slice(0, retain.size))) {
        throw new Error("decision batch retain must be a FIFO prefix");
      }
      let returned = 0, failed = 0;
      for (const job of jobs) {
        if (retain.has(job.id)) continue;
        if (reject.has(job.id)) {
          sql.exec(`UPDATE jobs SET state='failed', terminal_reason='decision_batch_rejected',
            terminal_diagnostic=?, updated_at=? WHERE id=?`,
          JSON.stringify({ reason: reject.get(job.id) }), Date.now(), job.id);
          failed++;
        } else {
          sql.exec(`UPDATE jobs SET state='queued', lease_token=NULL, lease_route_id=NULL,
            lease_expires_at=NULL, bundle_id=NULL, updated_at=? WHERE id=?`, Date.now(), job.id);
          this._indexQueuedJobModels(job, parseQueueModels(job.queue_models));
          returned++;
        }
      }
      if (returned || failed) sql.exec(`UPDATE scheduler SET queued_job_count=queued_job_count+?,
        failed_today=failed_today+? WHERE id=1`, returned, failed);
      this._updateDecisionBatchStats({ [model]: {
        queued: returned, in_flight: -(returned + failed),
      } });
      const retained = members.filter(member => retain.has(member.job_id));
      sql.exec(`UPDATE decision_batch_claims SET packet_bindings_json=?, phase=?, last_operation_digest=?
        WHERE model=? AND claim_id=?`, JSON.stringify(retained), retained.length ? "claimed" : "released",
      digest, model, claimId);
      return { status: "applied" };
    });
  }

  async _failDecisionBatch(operation) {
    const { model, claim_id: claimId, attempt_id: attemptId, manifest_id: manifestId,
      execution, rejection } = operation || {};
    const rejected = rejection !== undefined;
    const keys = ["schema_version", "model", "claim_id", "action", "attempt_id", "manifest_id",
      rejected ? "rejection" : "execution"];
    if (!operation || Object.keys(operation).length !== keys.length ||
        keys.some(key => !Object.hasOwn(operation, key)) || operation.schema_version !== 1 ||
        !["karpo-9b-fp8", "karpo-12b-fp8"].includes(model) ||
        typeof claimId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(claimId) ||
        typeof attemptId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(attemptId) ||
        typeof manifestId !== "string" || !/^[a-f0-9]{64}$/.test(manifestId) ||
        (rejected ? (!rejection || typeof rejection !== "object" || Array.isArray(rejection) ||
          Object.keys(rejection).join(",") !== "http_status" ||
          ![400, 401, 403, 404, 409, 422].includes(rejection.http_status)) : typeof execution !== "string")) {
      throw new Error("invalid decision batch failure");
    }
    const digest = await sha256Hex(canonicalJson(operation));
    const sql = this._getSql();
    return this._transactionSync(() => {
      const [claim] = [...sql.exec("SELECT * FROM decision_batch_claims WHERE model=?", model)];
      if (!claim || claim.claim_id !== claimId) return { status: "stale" };
      if (claim.last_operation_digest === digest) return { status: "replay" };
      if (claim.attempt_id !== attemptId || claim.manifest_id !== manifestId ||
          (rejected ? claim.phase !== "bound" || claim.execution !== null
            : claim.phase !== "submitted" || claim.execution !== execution)) {
        throw new Error("decision batch failure does not match submitted execution");
      }
      const ids = JSON.parse(claim.packet_bindings_json).map(packet => packet.job_id);
      const jobs = [];
      for (const chunk of this._chunks(ids)) {
        const placeholders = chunk.map(() => "?").join(",");
        jobs.push(...sql.exec(`SELECT * FROM jobs WHERE id IN (${placeholders})`, ...chunk));
      }
      if (jobs.length !== ids.length || jobs.some(job => job.state !== "leased" || job.lease_token !== claimId)) {
        throw new Error("stale decision batch lease");
      }
      let requeued = 0, failed = 0;
      for (const job of jobs) {
        if (Number(job.attempts) + 1 < 2) {
          sql.exec(`UPDATE jobs SET state='queued', attempts=attempts+1, lease_token=NULL,
            lease_route_id=NULL, lease_expires_at=NULL, bundle_id=NULL, updated_at=? WHERE id=?`,
          Date.now(), job.id);
          this._indexQueuedJobModels(job, parseQueueModels(job.queue_models));
          requeued++;
        } else {
          sql.exec(`UPDATE jobs SET state='failed', attempts=attempts+1,
            terminal_reason='decision_batch_attempts_exhausted', updated_at=? WHERE id=?`,
          Date.now(), job.id);
          failed++;
        }
      }
      this._stageSchedulerSet(`queued_job_count=queued_job_count+?, failed_today=failed_today+?,
        retried_today=retried_today+?`, requeued, failed, requeued);
      this._updateDecisionBatchStats({ [model]: {
        queued: requeued, in_flight: -jobs.length,
      } });
      sql.exec(`UPDATE decision_batch_claims SET phase='failed', last_operation_digest=?
        WHERE model=? AND claim_id=?`, digest, model, claimId);
      return { status: "applied" };
    });
  }

  async _finishDecisionBatch(operation) {
    const { model, claim_id: claimId, attempt_id: attemptId, manifest_id: manifestId,
      execution, receipt_id: receiptId, packets } = operation || {};
    const keys = ["schema_version", "model", "claim_id", "action", "attempt_id", "manifest_id",
      "execution", "receipt_id", "packets"];
    if (!operation || Object.keys(operation).length !== keys.length ||
        keys.some(key => !Object.hasOwn(operation, key)) || operation.schema_version !== 1 ||
        !["karpo-9b-fp8", "karpo-12b-fp8"].includes(model) ||
        typeof claimId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(claimId) ||
        typeof attemptId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(attemptId) ||
        typeof manifestId !== "string" || !/^[a-f0-9]{64}$/.test(manifestId) ||
        typeof receiptId !== "string" || !/^[a-f0-9]{64}$/.test(receiptId) ||
        typeof execution !== "string" || !Array.isArray(packets) || !packets.length || packets.length > 256) {
      throw new Error("invalid decision batch finish");
    }
    const digest = await sha256Hex(canonicalJson(operation));
    const sql = this._getSql();
    return this._transactionSync(() => {
      const [claim] = [...sql.exec("SELECT * FROM decision_batch_claims WHERE model=?", model)];
      if (!claim || claim.claim_id !== claimId) return { status: "stale" };
      if (claim.last_operation_digest === digest) return { status: "replay" };
      if (claim.phase !== "submitted" || claim.attempt_id !== attemptId ||
          claim.manifest_id !== manifestId || claim.execution !== execution) {
        throw new Error("decision batch finish does not match submitted execution");
      }
      const members = JSON.parse(claim.packet_bindings_json);
      const expected = new Map(members.map(member => [member.job_id, member.request_digest]));
      if (packets.length !== expected.size || new Set(packets.map(packet => packet?.job_id)).size !== expected.size ||
          packets.some(packet => !packet || expected.get(packet.job_id) !== packet.request_digest ||
            (Object.hasOwn(packet, "output") === Object.hasOwn(packet, "error")))) {
        throw new Error("decision batch packet coverage mismatch");
      }
      const jobs = [];
      for (const chunk of this._chunks(packets.map(packet => packet.job_id))) {
        const placeholders = chunk.map(() => "?").join(",");
        jobs.push(...sql.exec(`SELECT id, state, lease_token FROM jobs WHERE id IN (${placeholders})`,
          ...chunk));
      }
      if (jobs.length !== packets.length || jobs.some(job => job.state !== "leased" || job.lease_token !== claimId)) {
        throw new Error("stale decision batch lease");
      }
      let completed = 0, failed = 0;
      for (const packet of packets) {
        if (Object.hasOwn(packet, "error")) {
          if (typeof packet.error !== "string" || !/^[a-z0-9_]{1,80}$/.test(packet.error)) {
            throw new Error("invalid decision batch packet error");
          }
          sql.exec(`UPDATE jobs SET state='failed', attempts=attempts+1,
            terminal_reason='decision_batch_item_failed', terminal_diagnostic=?, updated_at=? WHERE id=?`,
          JSON.stringify({ reason: packet.error }), Date.now(), packet.job_id);
          failed++;
        } else {
          sql.exec("UPDATE jobs SET state='completed', attempts=attempts+1, result_key=?, updated_at=? WHERE id=?",
            `results/${packet.job_id}/${claimId}.json`, Date.now(), packet.job_id);
          completed++;
        }
      }
      this._stageSchedulerSet("completed_today=completed_today+?, failed_today=failed_today+?", completed, failed);
      this._updateDecisionBatchStats({ [model]: { in_flight: -jobs.length, done: completed } });
      sql.exec("UPDATE decision_batch_claims SET phase='finished', last_operation_digest=? WHERE model=? AND claim_id=?",
        digest, model, claimId);
      return { status: "applied" };
    });
  }

  /**
   * Clone a completed job into the v2 schema-correction namespace. The caller has already
   * written the corrected payload to B2; this transaction only records the new queue row and
   * copies the source job's routing policy and output budget. Keeping the source row untouched
   * lets the caller retry this RPC idempotently and ack the original only after the clone exists.
   */
  async schemaRetry(sourceId, retry) {
    const sql = this._getSql();
    const now = Date.now();
    const maxJobsToday = this._maxJobsPerUtcDay();
    const maxIngressWriteUnits = this._maxIngressWriteUnitsPerUtcDay();

    return this._transactionSync(() => {
      // Derive the correction namespace from the source id rather than the source row. That lets
      // a response-loss retry return the existing correction even after cleanup purged the source.
      const idempotencyKey = `schema-correction-v2:${sourceId}`;

      // A repeated request after the first clone was accepted must return that canonical id,
      // even if the source has since been acked and purged by the caller.
      const existing = [...sql.exec(
        "SELECT id, request_digest FROM jobs WHERE idempotency_key = ?",
        idempotencyKey
      )];
      if (existing.length > 0) {
        if (existing[0].request_digest === retry.corrected_request_digest) {
          return {
            status: "accepted",
            id: existing[0].id,
            idempotency_key: idempotencyKey,
          };
        }
        return { status: "conflict" };
      }

      const sourceRows = [...sql.exec("SELECT * FROM jobs WHERE id = ?", sourceId)];
      if (sourceRows.length === 0) return { status: "not_found" };
      const source = sourceRows[0];

      if (source.state !== "completed") {
        return { status: "invalid_state", state: source.state };
      }

      const sched = this._rollUtcDayIfNeeded(now);
      this._ensureQueuedJobCounter();
      // A correction is new work: past the enqueue row threshold it waits for tomorrow, reported
      // as the daily cap the client already treats as "retry later".
      if (
        sched.jobs_ingested_today >= maxJobsToday ||
        this._rowsWrittenToday(sched) >= this._enqueueRowStop()
      ) {
        if (this._rowsWrittenToday(sched) >= this._enqueueRowStop()) {
          this._logRowBudgetStop("schema_retry", {
            rows_written_today: this._rowsWrittenToday(sched),
          });
        }
        return { status: "daily_cap_exceeded" };
      }

      const purpose = source.purpose || this._purposeForJob(source);
      const reservations = this._ingressPurposeReservations();
      // Same registration gate as enqueueBatch: a schema-correction retry re-admits a job and so
      // must not become a side door for a purpose with no `llm_lanes` entry.
      if (!Object.hasOwn(reservations, purpose)) {
        return { status: "purpose_not_registered" };
      }
      const reservation = reservations[purpose] || {};
      // ...and the same lane route allowlist, for the same reason. A retry re-admits the job
      // against the lane's budget (it consumes today's job count and write units below), so a
      // source whose lane has since dropped the route it names would spend that budget on a
      // route the lane no longer declares. Checked before any budget arithmetic, matching
      // enqueueBatch: a job that cannot legally run must not consume the day's admission.
      if (this._modelsOutsideLane(source, reservation, this._dispatchLimits()).length > 0) {
        return { status: "model_not_in_lane" };
      }
      if (this._backupThresholdBelowLaneMinimum(source, reservation)) {
        return { status: "backup_after_attempts_below_lane_minimum" };
      }
      const purposeUsage = [...sql.exec(
        "SELECT write_units FROM ingress_purpose WHERE utc_day = ? AND purpose = ?",
        sched.utc_day,
        purpose
      )][0]?.write_units || 0;
      // Computed before the write-unit charge (not alongside the INSERT below) so
      // _ingressWriteUnitsFor -> _modelsToIndex -> backupModelsActive sees the SAME
      // schema_retry_count the clone will actually be created with -- otherwise a correction that
      // activates backup-model indexing (schema_retry_count >= 1) would be charged as if it only
      // indexed the primary model, undercounting against the purpose/global write-unit budgets.
      // The corrected payload is not the one the producer counted; size it by estimate again, and
      // sanitize before charging writeUnits so charging and indexing see the exact same policy.
      const clonePolicy = withoutTokenCounts(source.policy_json);
      const nextSchemaRetryCount = (Number(source.schema_retry_count) || 0) + 1;
      const retryJob = {
        ...source,
        policy_json: clonePolicy,
        input_token_estimate: retry.corrected_input_token_estimate,
        max_output_token_estimate: source.max_output_token_estimate,
        attempts: source.attempts,
        schema_retry_count: nextSchemaRetryCount,
      };
      const writeUnits = this._ingressWriteUnitsFor(retryJob);
      const purposeWriteLimit = Number(reservation.daily_write_units);
      if (Number.isFinite(purposeWriteLimit) && purposeWriteLimit >= 0 &&
          purposeUsage + writeUnits > purposeWriteLimit) {
        return { status: "purpose_write_budget_exceeded" };
      }
      const otherReservations = Object.entries(reservations).reduce((sum, [otherPurpose, config]) => {
        if (otherPurpose === purpose || otherPurpose.startsWith("_")) return sum;
        const reserved = Number(config?.reserved_write_units);
        if (!Number.isFinite(reserved) || reserved <= 0) return sum;
        const used = [...sql.exec(
          "SELECT write_units FROM ingress_purpose WHERE utc_day = ? AND purpose = ?",
          sched.utc_day,
          otherPurpose
        )][0]?.write_units || 0;
        return sum + Math.max(0, reserved - used);
      }, 0);
      const withheldReservations = this._withheldReservationUnits(otherReservations, now);
      if (
        (sched.ingress_write_units_today || 0) + writeUnits >
        maxIngressWriteUnits - withheldReservations
      ) {
        return { status: "ingress_write_budget_reserved" };
      }

      const id = crypto.randomUUID();
      // Carry `attempts` and `schema_retry_count` forward from `source` rather than resetting to
      // 0: this is what lets a job that needed a JSON-schema correction (or a chain of them) cross
      // the same backup_after_attempts threshold as a job that failed the same number of times on
      // plain dispatch attempts (backupModelsActive, routes.js) -- otherwise a schema-correction
      // clone would always start over at attempts=0 and could never surface a backup model.
      // (nextSchemaRetryCount and clonePolicy computed above, before the write-unit charge.)
      const queuedClone = {
        id,
        policy_json: clonePolicy,
        priority: source.priority,
        input_token_estimate: retry.corrected_input_token_estimate,
        max_output_token_estimate: source.max_output_token_estimate,
        attempts: source.attempts,
        schema_retry_count: nextSchemaRetryCount,
        created_at: now,
      };
      const queueModels = this._modelsToIndex(queuedClone);
      sql.exec(
        `INSERT INTO jobs (
          id, idempotency_key, request_digest, provider_idempotency_key,
          state, priority, purpose, policy_json, prompt_family,
          input_token_estimate, max_output_token_estimate,
          payload_key, attempts, schema_retry_count, queue_models, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
        id,
        idempotencyKey,
        retry.corrected_request_digest,
        source.provider_idempotency_key,
        source.priority,
        purpose,
        clonePolicy,
        source.prompt_family,
        retry.corrected_input_token_estimate,
        source.max_output_token_estimate,
        retry.corrected_payload_key,
        source.attempts,
        nextSchemaRetryCount,
        JSON.stringify(queueModels),
        now,
        now
      );
      this._indexQueuedJobModels(queuedClone, queueModels);
      // A correction clone is new ingress, not a rescheduling of the source job. Only
      // completion-time requeues of an existing job increment retried_today.
      sql.exec(
        `UPDATE scheduler SET jobs_ingested_today = jobs_ingested_today + 1,
         ingress_write_units_today = ingress_write_units_today + ?,
         queued_job_count = queued_job_count + 1 WHERE id = 1`,
        writeUnits
      );
      sql.exec(
        `INSERT INTO ingress_purpose (utc_day, purpose, jobs_ingested, write_units)
         VALUES (?, ?, 1, ?)
         ON CONFLICT (utc_day, purpose) DO UPDATE SET
           jobs_ingested = jobs_ingested + 1,
           write_units = write_units + excluded.write_units`,
        sched.utc_day,
        purpose,
        writeUnits
      );
      return { status: "accepted", id, idempotency_key: idempotencyKey };
    });
  }

  /** Bounded current-day rate counters; deliberately no scheduler transaction or job reads. */
  async rateFailureStats(now) {
    return this._failureCounters(now, "rate_failures", ["own_rpm", "own_tpm", "unknown_429"], false);
  }

  /**
   * Bounded current-day availability counters, one class per HTTP status so counts are exact: a
   * retired (410 `route_gone`), forbidden or unentitled (403 `route_forbidden`) or missing (404
   * `route_not_found`) route. A reconcile run uses them to pick routes for an immediate
   * independent health check.
   */
  async availabilityFailureStats(now) {
    return this._failureCounters(
      now, "availability_failures", ["route_gone", "route_forbidden", "route_not_found"], false
    );
  }

  _failureCounters(now, kind, classes, withStatus) {
    const utcDay = new Date(now).toISOString().slice(0, 10);
    const routes = Object.keys(this._dispatchLimits()?.routes_by_id || {}).sort();
    const snapshot = { kind, utc_day: utcDay, route_failures: [], truncated: false };
    if (routes.length > 128) return { ...snapshot, truncated: true };
    const sql = this._getSql();
    const packed = this._packed();
    for (const route of routes) {
      for (const failureClass of classes) {
        if (packed) {
          const cell = packed.shard(shardFor(route)).failures[failureKey(utcDay, route, failureClass)];
          if (cell) {
            const row = { utc_day: cell.utc_day, route_id: cell.route_id,
              failure_class: cell.failure_class, count: cell.count };
            if (withStatus) row.last_status = cell.last_status ?? null;
            snapshot.route_failures.push(row);
          }
          continue;
        }
        const rows = [...sql.exec(
          `SELECT utc_day, route_id, failure_class, count${withStatus ? ", last_status" : ""}
           FROM route_failures WHERE utc_day = ? AND route_id = ? AND failure_class = ?`,
          utcDay, route, failureClass
        )];
        snapshot.route_failures.push(...rows);
      }
    }
    return snapshot;
  }

  /**
   * Return the recurring, payload-free scheduler snapshot used by producer workflows. Its SQL
   * reads bounded singleton/configuration state plus one covering index scan of the queued jobs;
   * it must remain safe to call before and after every LLM producer run even when retained job
   * history is large, and its cost is bounded by live queue depth rather than history.
   *
   * Per-lane pending counts come from the queued rows themselves: one grouped read over the
   * partial covering index `idx_jobs_queued_purpose`, stored for PENDING_BREAKDOWN_MS so that
   * repeated stats probes share one index scan, at the cost of one row written when it is rebuilt. The query is skipped when the
   * queue is empty. It is always computed, never gated behind a query parameter, because a null
   * `pending` makes consumers fall back to their own hard-coded tables (review/58 §12.11): that is
   * how retired lanes and a frozen "pending" floor outlived the Worker's real queue. The total
   * (`jobs.by_state.queued`) is the same row sum whenever it was read, so a consumer's total always
   * equals its lane sum even if the maintained counter drifted since the last hourly recount.
   */
  async stats(now) {
    const sql = this._getSql();
    let savedBreakdown = false;
    const snapshot = this._transactionSync(() => {
      this._ensureQueuedJobCounter();
      const one = (query, ...args) => [...sql.exec(query, ...args)][0] || {};
      const scheduler = one(
        `SELECT utc_day, bundle_count_today, lease_count_today, jobs_ingested_today,
                ingress_write_units_today, queued_job_count, rows_written_today,
                next_maintenance_alarm_at, last_claim_at, last_claim_result,
                last_claim_reason, last_empty_claim_diagnostics_json,
                claim_empty_count_today, claim_reason_counts_json,
                completed_today, failed_today, retried_today, hourly_burndown_json,
                catalog_digest, catalog_rescue_cursor, catalog_rescue_complete, recovery_stats_json,
                compact_queue_active, packed_providers_active, packed_state_active, decision_batch_stats_json,
                length(packed_routes_json) AS packed_routes_bytes,
                length(packed_estimates_json) AS packed_estimates_bytes,
                length(packed_leases_json) AS packed_leases_bytes,
                length(packed_providers_json) AS packed_providers_bytes
           FROM scheduler WHERE id = 1`
      );
      // The helper already unwraps the compiled file and returns the purpose-keyed map,
      // matching the operator override's shape and the map used by actual admission.
      const reservations = this._ingressPurposeReservations();
      const ingressPurposes = [...sql.exec(
        "SELECT purpose, jobs_ingested, write_units FROM ingress_purpose WHERE utc_day = ?",
        scheduler.utc_day
      )];
      const completedByPurpose = new Map();
      const callsByPurpose = new Map();
      let totalCallsFromCells = 0;
      const packed = this._packed();
      if (packed) {
        const today = scheduler.utc_day;
        for (let i = 0; i < TELEMETRY_SHARDS; i++) {
          const shardUsage = packed.shard(i)?.usage || {};
          for (const cell of Object.values(shardUsage)) {
            if (cell.utc_day === today && cell.purpose) {
              const calls = Number(cell.calls) || 0;
              callsByPurpose.set(cell.purpose, (callsByPurpose.get(cell.purpose) || 0) + calls);
              totalCallsFromCells += calls;
            }
          }
        }
      } else {
        try {
          for (const row of sql.exec(
            "SELECT purpose, SUM(calls) AS calls FROM attempt_usage WHERE utc_day = ? GROUP BY purpose",
            scheduler.utc_day
          )) {
            const calls = Number(row.calls) || 0;
            callsByPurpose.set(row.purpose, calls);
            totalCallsFromCells += calls;
          }
        } catch {
          // Table or columns may be empty in mock storage
        }
      }

      // Reconcile with scheduler.completed_today:
      // Ingress lanes display successful job completions (matching models and providers views).
      // Attempt usage telemetry tracks raw execution calls (including retried attempts), so distribute
      // scheduler.completed_today across lanes in proportion to their call throughput.
      const authoritativeCompleted = Number(scheduler.completed_today) || 0;
      if (authoritativeCompleted > 0 && totalCallsFromCells > 0) {
        for (const [purpose, calls] of callsByPurpose.entries()) {
          completedByPurpose.set(
            purpose,
            Math.round((calls / totalCallsFromCells) * authoritativeCompleted)
          );
        }
      } else {
        // Fallback when scheduler completed_today is 0 or unset (e.g. test fixtures without scheduler stats)
        for (const [purpose, calls] of callsByPurpose.entries()) {
          completedByPurpose.set(purpose, calls);
        }
      }

      // Deduplicated pending jobs per lane, read from the queued rows through the partial index
      // idx_jobs_queued_purpose. The breakdown is cached in memory for PENDING_BREAKDOWN_MS; the
      // queued total stays current, from the counter's change since the breakdown was read.
      const queuedCount = Number(scheduler.queued_job_count) || 0;
      const pendingByPurpose = new Map();
      const oldestByPurpose = new Map();
      const lowestPriorityByPurpose = new Map();
      const modelsByPurpose = new Map();
      const unknownModelsByPurpose = new Map();
      const unroutableByPurpose = new Map();
      let pendingComplete = false;
      let cachedCount = queuedCount;
      if (queuedCount > 0) {
        const [cacheRow] = [...sql.exec("SELECT stats_pending_json FROM scheduler WHERE id = 1")];
        const cached = parseJsonObject(cacheRow?.stats_pending_json);
        if (cached.at && now - cached.at < PENDING_BREAKDOWN_MS) {
          for (const [p, c] of cached.pending) pendingByPurpose.set(p, c);
          for (const [p, at] of cached.oldest) oldestByPurpose.set(p, at);
          for (const [p, priority] of cached.priority || []) {
            lowestPriorityByPurpose.set(p, priority);
          }
          for (const [p, models] of cached.models) modelsByPurpose.set(p, new Map(models));
          for (const [p, count] of cached.unknown) unknownModelsByPurpose.set(p, count);
          for (const [p, count] of cached.unroutable) unroutableByPurpose.set(p, count);
          cachedCount = cached.count;
          pendingComplete = true;
        } else {
          try {
            // The same queued-row scan `pending` already pays for; MIN(created_at) and the job's
            // recorded queue_models ride along so the health report can age queued work and name
            // its required models without a second scan or a retained-history query.
            for (const row of sql.exec(
              "SELECT purpose, queue_models, MIN(priority) AS lowest_priority, " +
              "COUNT(*) AS pending, MIN(created_at) AS oldest " +
              "FROM jobs WHERE state = 'queued' GROUP BY purpose, queue_models"
            )) {
              const count = Number(row.pending) || 0;
              pendingByPurpose.set(row.purpose, (pendingByPurpose.get(row.purpose) || 0) + count);
              const lowest = Number(row.lowest_priority);
              if (Number.isFinite(lowest)) {
                const previous = lowestPriorityByPurpose.get(row.purpose);
                if (previous == null || lowest < previous) {
                  lowestPriorityByPurpose.set(row.purpose, lowest);
                }
              }
              if (row.oldest != null) {
                const oldest = Number(row.oldest);
                const previous = oldestByPurpose.get(row.purpose);
                if (previous == null || oldest < previous) oldestByPurpose.set(row.purpose, oldest);
              }
              const recorded = parseQueueModels(row.queue_models);
              const models = recorded
                ? recorded.filter((model) => model && model !== UNROUTABLE_QUEUE_MODEL)
                : null;
              if (!models || models.length === 0) {
                if (recorded?.includes(UNROUTABLE_QUEUE_MODEL)) {
                  unroutableByPurpose.set(
                    row.purpose, (unroutableByPurpose.get(row.purpose) || 0) + count
                  );
                } else {
                  unknownModelsByPurpose.set(
                    row.purpose, (unknownModelsByPurpose.get(row.purpose) || 0) + count
                  );
                }
              } else {
                let counts = modelsByPurpose.get(row.purpose);
                if (!counts) modelsByPurpose.set(row.purpose, counts = new Map());
                for (const model of models) counts.set(model, (counts.get(model) || 0) + count);
              }
            }
            // One row per PENDING_BREAKDOWN_MS; skipped once optional writes are stopped.
            savedBreakdown = (Number(scheduler.rows_written_today) || 0) < this._optionalRowStop();
            if (savedBreakdown) sql.exec(
              "UPDATE scheduler SET stats_pending_json = ? WHERE id = 1", JSON.stringify({
              at: now,
              count: queuedCount,
              pending: [...pendingByPurpose],
              oldest: [...oldestByPurpose],
              priority: [...lowestPriorityByPurpose],
              models: [...modelsByPurpose].map(([p, counts]) => [p, [...counts]]),
              unknown: [...unknownModelsByPurpose],
              unroutable: [...unroutableByPurpose],
            }));
            cachedCount = queuedCount;
            pendingComplete = true;
          } catch {
            // Table or index may be missing in lightweight mock storage
          }
        }
      }
      // A drifted counter never overrides the rows read: only its change since then is added.
      const queuedRows = pendingComplete
        ? Math.max(0, [...pendingByPurpose.values()].reduce((sum, count) => sum + count, 0) +
          queuedCount - cachedCount)
        : queuedCount;

      const allPurposes = new Set([
        ...ingressPurposes.map((r) => r.purpose),
        ...completedByPurpose.keys(),
        ...pendingByPurpose.keys(),
        ...Object.keys(reservations),
      ]);
      const ingressMap = new Map(ingressPurposes.map((r) => [r.purpose, r]));
      const ingressByPurpose = [...allPurposes].map((p) => {
        const row = ingressMap.get(p);
        const quotaInfo = reservations[p];
        // Reported in jobs, not write units: `daily_quota` is the lane's own reservation (its
        // ratio share of the day, review/58 §12.11), and `ceiling_jobs` is how far it may grow by
        // borrowing other lanes' unspent reservations later in the UTC day. The old value divided
        // the shared ceiling (`daily_write_units`, the same for every lane) by units per job, so the
        // lanes summed to several times the day's real capacity.
        const perJob = Number(quotaInfo?.write_units_per_job) || 4;
        const jobsOf = (units) => (perJob > 0 ? Math.floor((Number(units) || 0) / perJob) : 0);
        const reservedJobs = jobsOf(quotaInfo?.reserved_write_units);
        const ceilingJobs = jobsOf(quotaInfo?.daily_write_units);
        const ingested = Number(row?.jobs_ingested) || 0;
        const writeUnits = Number(row?.write_units) || 0;
        const completed = completedByPurpose.get(p) || 0;
        const pending = pendingByPurpose.get(p) || 0;
        const oldestPendingAt = oldestByPurpose.get(p) ?? null;
        const queuedModels = [...(modelsByPurpose.get(p) || new Map()).entries()]
          .map(([model, queued]) => ({ model, queued }))
          .sort((left, right) =>
            (right.queued - left.queued) || left.model.localeCompare(right.model)
          );
        // Share of the reservation spent, from the units admission actually charged (3 + models
        // per job, which can differ from the planned `write_units_per_job`); over 100% = borrowing.
        const reservedUnits = Number(quotaInfo?.reserved_write_units) || 0;
        const pct = reservedUnits > 0 ? Math.round((writeUnits / reservedUnits) * 1000) / 10 : 0;
        return {
          purpose: p,
          jobs_ingested: ingested,
          completed,
          pending,
          oldest_pending_at: oldestPendingAt,
          oldest_pending_age_ms: oldestPendingAt == null ? null : Math.max(0, now - oldestPendingAt),
          lowest_priority: lowestPriorityByPurpose.get(p) ?? null,
          queued_models: queuedModels,
          queued_models_unknown: unknownModelsByPurpose.get(p) || 0,
          queued_models_unroutable: unroutableByPurpose.get(p) || 0,
          write_units: writeUnits,
          daily_quota: reservedJobs,
          ceiling_jobs: ceilingJobs,
          percent_used: pct,
          max_queued_jobs: Number(quotaInfo?.max_queued_jobs) || null,
        };
      });
      const reservedJobsTotal = ingressByPurpose.reduce((sum, lane) => sum + lane.daily_quota, 0);
      let burndown = [];
      try {
        const parsed = JSON.parse(scheduler.hourly_burndown_json || "[]");
        if (Array.isArray(parsed)) burndown = parsed;
      } catch {
        // Ignore malformed legacy/manual data rather than fail the lightweight endpoint.
      }
      const activeBundles = [...this._activeBundles().values()];
      const activeCalls = activeBundles.reduce((sum, row) => sum + (row.active_call_count || 0), 0);
      const decisionStats = parseJsonObject(scheduler.decision_batch_stats_json);
      const decisionByModel = {};
      for (const model of ["karpo-9b-fp8", "karpo-12b-fp8"]) {
        const counts = decisionStats.models?.[model] || {};
        const oldest = counts.queued > 0 ? one(
          `SELECT MIN(created_at) AS oldest FROM jobs INDEXED BY idx_jobs_queued_purpose
           WHERE state='queued' AND purpose='judge:anchor' AND queue_models=?`, JSON.stringify([model])
        ).oldest : null;
        const today = decisionStats.utc_day === new Date(now).toISOString().slice(0, 10);
        decisionByModel[model] = { by_purpose: { "judge:anchor": {
          queued: Number(counts.queued) || 0, in_flight: Number(counts.in_flight) || 0,
          done: today ? Number(counts.done) || 0 : 0,
          ingested: today ? Number(counts.ingested) || 0 : 0,
          oldest_queued_age_seconds: oldest == null ? null : Math.max(0, Math.floor((now - oldest) / 1000)),
        } } };
      }

      return {
        now,
        jobs: { by_state: { queued: queuedRows } },
        decision_batches: { by_model: decisionByModel },
        bundles: {
          active: activeBundles.length,
          active_call_count: activeCalls,
          active_expired: activeBundles.filter((row) => row.lease_expires_at <= now).length,
        },
        ingress: {
          enqueue_open: scheduler.rows_written_today < this._enqueueRowStop(),
          reserved_jobs_total: reservedJobsTotal,
          by_purpose: ingressByPurpose,
        },
        burndown,
        // Leased jobs per route/provider (bounded by the in-flight caps) and any operator pause.
        in_flight: this._inFlightCounts(now),
        dispatch_pauses: this._activePauses(now),
        scheduler: {
          utc_day: scheduler.utc_day ?? null,
          bundle_count_today: scheduler.bundle_count_today ?? 0,
          lease_count_today: scheduler.lease_count_today ?? 0,
          ingress_write_units_today: scheduler.ingress_write_units_today ?? 0,
          jobs_ingested_today: scheduler.jobs_ingested_today ?? 0,
          completed_today: scheduler.completed_today ?? 0,
          failed_today: scheduler.failed_today ?? 0,
          retried_today: scheduler.retried_today ?? 0,
          next_maintenance_alarm_at: scheduler.next_maintenance_alarm_at ?? null,
        },
        row_budget: this._rowBudgetSnapshot(scheduler),
        recovery: this._recoveryStatsWithPending(parseJsonObject(scheduler.recovery_stats_json)),
        authority: {
          compact_queue: scheduler.compact_queue_active === 1,
          packed_providers: scheduler.packed_providers_active === 1,
          packed_state: scheduler.packed_state_active === 1,
          // Characters, not bytes: a monitor compares these with the limits in packed_state.js.
          packed_chars: scheduler.packed_state_active === 1 ? {
            routes: scheduler.packed_routes_bytes, estimates: scheduler.packed_estimates_bytes,
            leases: scheduler.packed_leases_bytes, providers: scheduler.packed_providers_bytes,
          } : null,
        },
        claim: this._claimSnapshot(scheduler, now),
        catalog_rescue: {
          digest: scheduler.catalog_digest ?? null,
          cursor: scheduler.catalog_rescue_cursor ?? null,
          complete: scheduler.catalog_rescue_complete === 1,
        },
        model_aliases: this._canonicalModelAliases(),
      };
    });
    if (savedBreakdown) {
      // The save and its accounting row landed after the budget was read above.
      const [row] = [...sql.exec("SELECT rows_written_today, utc_day FROM scheduler WHERE id = 1")];
      snapshot.row_budget = this._rowBudgetSnapshot(row);
      snapshot.ingress.enqueue_open = row.rows_written_today < this._enqueueRowStop();
    }
    return snapshot;
  }

  /**
   * Unified model alias mapping derived from provider_limits.yml (dispatch_limits.json).
   * Combines model_aliases with all route upstream_model and route_id references to
   * ensure dashboard consumers and widgets normalize diverse route identifiers uniformly.
   *
   * Only aliases that can lead somewhere schedulable are listed: a route stood down with
   * `rpd: 0` contributes none of its own names, and a declared alias is dropped once the model it
   * resolves to has no route left that is not stood down. This follows the configuration, not
   * operator pauses, so the list does not flap while a route is paused for a probe.
   */
  _canonicalModelAliases() {
    const catalog = this._dispatchLimits();
    const declared = catalog?.model_aliases || {};
    const liveModels = schedulableSets(catalog).models;
    const resolve = (name) => {
      const seen = new Set();
      let current = name;
      while (Object.hasOwn(declared, current) && !seen.has(current)) {
        seen.add(current);
        current = declared[current];
      }
      return current;
    };
    const aliases = Object.fromEntries(
      Object.entries(declared).filter(([, target]) => liveModels.has(resolve(target)))
    );
    for (const [routeId, route] of Object.entries(catalog?.routes_by_id || {})) {
      const canonical = route.model;
      if (!canonical || isStoodDownRoute(route)) continue;
      if (route.upstream_model && !aliases[route.upstream_model]) {
        aliases[route.upstream_model] = canonical;
      }
      if (!aliases[routeId]) {
        aliases[routeId] = canonical;
      }
    }
    return aliases;
  }

  /**
   * On-demand historical diagnostics for a human operator. This can inspect retained queue
   * history and is intentionally never called by scheduled producer telemetry; use stats()
   * for recurring observation. The HTTP route requires `?detail=1` to reach this method.
   */
  /**
   * Per (lane, route) usage for the current UTC day, from the attempt_usage cells completeBatch
   * folds each call into (one billed row per lane/route per completion, not one per attempt).
   * Percentiles are exact over each cell's first ATTEMPT_USAGE_SAMPLE_CAP calls of the day;
   * counts and sums cover every call.
   *
   * Feeds scripts/llm_budget_monitor.py: estimate drift, output far below the reservation
   * (over-reservation that wastes TPM admission), output above it (reservation too small), and
   * calls near the Worker's response ceiling (a slow route or runaway reasoning).
   */
  _usageToday(sql, today) {
    const packed = this._packed();
    const rows = packed
      ? Array.from({ length: TELEMETRY_SHARDS }, (_, index) => Object.values(packed.shard(index).usage))
        .flat().filter(cell => cell.utc_day === today)
      : [...sql.exec("SELECT * FROM attempt_usage WHERE utc_day = ?", today)];
    return rows
      .map((row) => {
        const outputs = parseNumberList(row.outputs_json).sort((a, b) => a - b);
        const inputRatios = parseNumberList(row.input_ratios_json).sort((a, b) => a - b);
        const ratioAt = (p) => {
          if (!inputRatios.length) return null;
          const index = Math.min(inputRatios.length - 1, Math.ceil(p * inputRatios.length) - 1);
          return inputRatios[index];
        };
        const measuredCalls = Number(row.measured_calls) || 0;
        return {
          purpose: row.purpose,
          route_id: row.route_id,
          calls: Number(row.calls) || 0,
          measured_calls: measuredCalls,
          measured_input_calls: Number(row.measured_input_calls) || 0,
          over_reservation_calls: Number(row.over_reservation_calls) || 0,
          slow_calls: Number(row.slow_calls) || 0,
          max_duration_ms: Number(row.max_duration_ms) || 0,
          input_ratio_p50: ratioAt(0.5),
          input_ratio_p90: ratioAt(0.9),
          input_ratio_max: inputRatios.length ? inputRatios[inputRatios.length - 1] : null,
          output_tokens_p50: outputs[Math.floor((outputs.length - 1) * 0.5)] || 0,
          output_tokens_p90: outputs[Math.floor((outputs.length - 1) * 0.9)] || 0,
          output_tokens_max: outputs[outputs.length - 1] || 0,
          reserved_output_mean: measuredCalls
            ? Math.round((Number(row.reserved_sum) || 0) / measuredCalls)
            : 0,
        };
      })
      .sort((a, b) => b.calls - a.calls);
  }

  /**
   * Fold one completed attempt into its (lane, route) cell for this completeBatch. A result that
   * never reached a provider (no actual_start_at) is not a call and is skipped, as before.
   */
  _foldAttemptUsage(cells, purpose, routeId, result, job) {
    if (result.actual_start_at == null) return;
    const key = `${purpose}\u0000${routeId}`;
    let cell = cells.get(key);
    if (!cell) {
      cell = {
        purpose, route_id: routeId, calls: 0, measured_calls: 0, measured_input_calls: 0,
        reserved_sum: 0, over_reservation_calls: 0, slow_calls: 0, max_duration_ms: 0,
        outputs: [], input_ratios: [],
      };
      cells.set(key, cell);
    }
    cell.calls += 1;
    const duration = result.actual_end_at != null ? result.actual_end_at - result.actual_start_at : 0;
    if (duration >= LLMSchedulerDO.SLOW_CALL_MS) cell.slow_calls += 1;
    cell.max_duration_ms = Math.max(cell.max_duration_ms, duration);
    const estimate = Number(job?.input_token_estimate) || 0;
    if (result.observed_input_tokens != null && estimate > 0) {
      cell.measured_input_calls += 1;
      cell.input_ratios.push(Math.round((Number(result.observed_input_tokens) / estimate) * 1000) / 1000);
    }
    // A call that returned no usage (failed before the provider answered) says nothing about
    // output size: it is counted as a call but kept out of the percentiles and the reservation
    // comparison, or a lane with many such failures would look over-reserved.
    if (result.observed_output_tokens == null) return;
    const output = Number(result.observed_output_tokens) || 0;
    const reserved =
      Number(result.reserved_output_tokens) || Number(job?.max_output_token_estimate) || 0;
    cell.measured_calls += 1;
    cell.outputs.push(output);
    cell.reserved_sum += reserved;
    if (reserved && output > reserved) cell.over_reservation_calls += 1;
  }

  /** Merge this completeBatch's cells into today's attempt_usage rows: one billed row each. */
  _writeAttemptUsage(cells, now) {
    if (cells.size === 0) return;
    const sql = this._getSql();
    const day = new Date(now).toISOString().slice(0, 10);
    const cap = LLMSchedulerDO.ATTEMPT_USAGE_SAMPLE_CAP;
    const packed = this._packed();
    if (packed) {
      for (const cell of cells.values()) {
        const index = shardFor(cell.route_id);
        const shard = packed.shard(index);
        const key = usageKey(day, cell.purpose, cell.route_id);
        shard.usage[key] = foldUsageCell(shard.usage[key], cell, day, cap);
        packed.markShardDirty(index);
      }
      return;
    }
    const append = (stored, added) => {
      const values = parseNumberList(stored);
      return JSON.stringify(values.concat(added.slice(0, Math.max(0, cap - values.length))));
    };
    for (const cell of cells.values()) {
      const [row] = [...sql.exec(
        "SELECT * FROM attempt_usage WHERE utc_day = ? AND purpose = ? AND route_id = ?",
        day,
        cell.purpose,
        cell.route_id
      )];
      sql.exec(
        `INSERT INTO attempt_usage (
           utc_day, purpose, route_id, calls, measured_calls, measured_input_calls, reserved_sum,
           over_reservation_calls, slow_calls, max_duration_ms, outputs_json, input_ratios_json
         ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
         ON CONFLICT (utc_day, purpose, route_id) DO UPDATE SET
           calls = excluded.calls, measured_calls = excluded.measured_calls,
           measured_input_calls = excluded.measured_input_calls,
           reserved_sum = excluded.reserved_sum,
           over_reservation_calls = excluded.over_reservation_calls,
           slow_calls = excluded.slow_calls, max_duration_ms = excluded.max_duration_ms,
           outputs_json = excluded.outputs_json, input_ratios_json = excluded.input_ratios_json`,
        day,
        cell.purpose,
        cell.route_id,
        (Number(row?.calls) || 0) + cell.calls,
        (Number(row?.measured_calls) || 0) + cell.measured_calls,
        (Number(row?.measured_input_calls) || 0) + cell.measured_input_calls,
        (Number(row?.reserved_sum) || 0) + cell.reserved_sum,
        (Number(row?.over_reservation_calls) || 0) + cell.over_reservation_calls,
        (Number(row?.slow_calls) || 0) + cell.slow_calls,
        Math.max(Number(row?.max_duration_ms) || 0, cell.max_duration_ms),
        append(row?.outputs_json, cell.outputs),
        append(row?.input_ratios_json, cell.input_ratios)
      );
    }
  }

  /** Recent bounded input/output calibration cells, with no prompt or payload contents. */
  _calibrationStats(sql) {
    const routes = this._dispatchLimits()?.routes_by_id || {};
    const cells = [];
    const packed = this._packed();
    const estimateRows = packed
      ? Object.values(packed.estimates).sort((a, b) => b.updated_at - a.updated_at)
        .slice(0, LLMSchedulerDO.CALIBRATION_STATS_LIMIT)
      : sql.exec(
        `SELECT key, recent_observed_summary, updated_at FROM estimates
          ORDER BY updated_at DESC LIMIT ?`,
        LLMSchedulerDO.CALIBRATION_STATS_LIMIT
      );
    for (const row of estimateRows) {
      if (row.key.startsWith("pool:")) {
        // Pooled ring (review/55 piece 1): `pool:<tokenizer family>:<prompt family>`. The
        // tokenizer family can itself contain ":" (e.g. "...:free"); the prompt family does not.
        const split = row.key.lastIndexOf(":");
        const tokenizer = row.key.slice("pool:".length, split);
        const family = row.key.slice(split + 1);
        const match = Object.entries(routes).find(
          ([id, candidate]) => (candidate.tokenizer_family || this._modelForRoute(id)) === tokenizer
        );
        if (!match) continue;
        const representative = { ...match[1], route_id: match[0] };
        const pooled = calibrationFor(representative, parseCalibrationSummary(row.recent_observed_summary));
        cells.push({
          route_id: null,
          model: tokenizer,
          prompt_family: family,
          updated_at: row.updated_at,
          input_ratio_samples: pooled.inputRatioSamples,
          input_ratio_p95: pooled.inputRatioP95,
          input_ratio_prior: routeInputTokenRatio(representative),
          input_ratio_effective: pooled.inputRatio,
          input_ratio_admit: pooled.admitRatio,
          input_ratio_pack: pooled.packRatio,
          output_samples: pooled.outputSamples,
          output_reserve_forecast: pooled.outputForecast,
        });
        continue;
      }
      const separator = row.key.indexOf(":");
      if (separator < 1) continue;
      const routeId = row.key.slice(0, separator);
      const route = routes[routeId];
      if (!route) continue;
      const model = this._modelForRoute(routeId);
      const prefix = `${routeId}:${model}:`;
      if (!row.key.startsWith(prefix)) continue;
      const summary = parseCalibrationSummary(row.recent_observed_summary);
      const effective = calibrationFor(route, summary);
      cells.push({
        route_id: routeId,
        model,
        prompt_family: row.key.slice(prefix.length),
        updated_at: row.updated_at,
        input_ratio_samples: effective.inputRatioSamples,
        input_ratio_p95: effective.inputRatioP95,
        input_ratio_prior: routeInputTokenRatio(route),
        input_ratio_effective: effective.inputRatio,
        output_samples: effective.outputSamples,
        output_reserve_forecast: effective.outputForecast,
      });
    }
    return cells;
  }

  /**
   * Every route the DO has a ledger row for, with the live capacity the scheduler ranks on and its
   * leased counts. The routes table is a small, fixed population (one row per route ever touched,
   * bounded by the static catalog), and the lease count seeks the `state` index, so this costs a
   * few hundred rows however much work is queued or retained: it is the cheap part of
   * `detailedStats`, served on its own by `routeInventoryStats`.
   */
  _routeInventory(sql, now) {
    // The two independent reasons a route can be
    // unusable AND the capacity score itself.
    //
    // The first cut of this reported only blocked_until, which is why it could not diagnose the
    // 2026-08-30 stall: _capacityFraction also zeroes a route when its 429 buffer covers the
    // dispatch window, and that path sets no block at all. Every route was scoring 0 while this
    // endpoint cheerfully reported an empty `blocked` list. `capacity` below is the number the
    // scheduler actually ranks on, so a route contributing nothing can never again be invisible
    // here regardless of which guard zeroed it.
    //
    // The routes table holds one row per route ever touched -- a small, fixed population, not a
    // traffic-growing table -- so reading all of it is cheap and `limit` only truncates the
    // listing for display.
    const routeRows = this._packed() ? this._routeRows() : [...sql.exec(
      `SELECT route_id, blocked_until, throttle_streak, payment_required_streak,
              last_provider_status, rpd_count, rpd_day_key, buffer_seconds, buffer_updated_at,
              provisional_reservation, settled_usage, tpd_used, tpd_updated_at,
              prompt_cap_estimate, prompt_cap_at, prompt_cap_tokens, prompt_cap_tokens_at,
              input_accepted_max, input_accepted_at, input_rejected_min, input_rejected_at,
              rpm_count, tpm_reserved, full_token_budget,
              token_budget_updated_at, tpm_window_start, rpm_window_start, rpd_window_start
         FROM routes`
    )];
    const catalog = this._dispatchLimits();
    const windowSeconds = this._dispatchWindowSecondsForStats();
    const leasedByRoute = new Map();
    for (const row of this._leaseCountsByRoute()) {
      if (row.lease_route_id) leasedByRoute.set(row.lease_route_id, row.cnt);
    }
    const leasedByProvider = new Map();
    for (const [routeId, count] of leasedByRoute) {
      const provider = catalog?.routes_by_id?.[routeId]?.provider;
      if (provider) leasedByProvider.set(provider, (leasedByProvider.get(provider) || 0) + count);
    }
    const poolFractions = this._providerDailyFractions(routeRows, now, catalog);
    // The ladder map came with the authority read above (_packed), so listing it costs no read.
    const routeHealth = this._routeHealth();
    const routes = routeRows.map((row) => {
      const catalogRoute = catalog?.routes_by_id?.[row.route_id];
      const merged = catalogRoute
        ? {
          ...catalogRoute,
          ...row,
          reset_timezone:
            catalogRoute.reset_timezone ||
            catalog?.providers?.[catalogRoute.provider]?.reset_timezone ||
            "UTC",
        }
        : row;
      const providerConfig = catalog?.providers?.[catalogRoute?.provider];
      const routeConcurrency = Number(catalogRoute?.concurrency);
      const providerConcurrency = Number(
        providerConfig?.concurrency ?? catalogRoute?.provider_concurrency
      );
      return {
        route_id: row.route_id,
        capacity: catalogRoute
          ? this._capacityFraction(
              merged,
              now,
              windowSeconds,
              poolFractions.get(catalogRoute.provider) ?? 1
            )
          : null,
        provider: catalogRoute?.provider || null,
        in_flight: leasedByRoute.get(row.route_id) || 0,
        route_concurrency: Number.isFinite(routeConcurrency) ? routeConcurrency : null,
        provider_in_flight: catalogRoute?.provider
          ? leasedByProvider.get(catalogRoute.provider) || 0
          : 0,
        provider_concurrency: Number.isFinite(providerConcurrency) ? providerConcurrency : null,
        blocked_until: row.blocked_until,
        // Route health ladder (review/58 WP3b): 0 = healthy; a cooldown end in the past with a
        // rung above 0 is the half-open state (one call at a time until a success).
        health_rung: routeHealth[row.route_id]?.rung ?? 0,
        health_class: routeHealth[row.route_id]?.class || null,
        health_until: routeHealth[row.route_id]?.until || null,
        buffer_seconds: row.buffer_seconds,
        buffer_remaining_seconds: effectiveBufferSeconds(row, now),
        throttle_streak: row.throttle_streak,
        payment_required_streak: row.payment_required_streak,
        last_provider_status: row.last_provider_status,
        // The count belongs to the day named by rpd_day_key. Once the provider's calendar day has
        // moved on it is yesterday's, and the pacing code already treats it as reset (pacing.js
        // earliest-start rule), so a route that has not been called since (a stood-down one never
        // is) reports 0 rather than its last day's total.
        rpd_count: row.rpd_day_key === zonedDateKey(now, routeResetTimezone(merged))
          ? row.rpd_count : 0,
        rpd_day_key: row.rpd_day_key,
        tpd_limit: catalogRoute?.tpd ?? null,
        tpd_used: catalogRoute ? dailyTokenDebt(merged, now) : row.tpd_used,
        prompt_cap_estimate: effectivePromptCap(row, now),
        prompt_cap_tokens: effectiveTokenPromptCap(row, now),
        // Learned input sizes in the provider's tokens (review/55 piece 3); 0 = none/expired.
        input_accepted_max: learnedCeilings(row, now).acceptedMax,
        input_rejected_min: learnedCeilings(row, now).rejectedMin,
        provisional_reservation: row.provisional_reservation,
        in_catalog: Boolean(catalogRoute),
      };
    });
    return {
      routes, leasedByRoute, leasedByProvider,
      providerDailyFractions: poolFractions,
      ledgerRows: routeRows,
    };
  }

  /** Expired leased jobs still sitting in the lease registry (bounded by active leases). */
  _expiredLeaseCount(now) {
    const packed = this._packed();
    if (packed) {
      let count = 0;
      for (const lease of Object.values(packed.leases)) {
        if (DECISION_BATCH_ROUTES.has(lease.lease_route_id)) continue;
        if (lease.lease_expires_at <= now) count += 1;
      }
      return count;
    }
    return Number([...this._getSql().exec(
      `SELECT COUNT(*) AS n FROM jobs
        WHERE state = 'leased' AND ${HOSTED_LEASE_SQL} AND lease_expires_at <= ?`,
      now
    )][0]?.n) || 0;
  }

  /** Today's bounded route-failure cells (route x class; never per-job history). */
  _todayFailureRows(sql, now, limit = 100) {
    const today = new Date(now).toISOString().slice(0, 10);
    const packed = this._packed();
    let rows;
    if (packed) {
      rows = [];
      for (let index = 0; index < TELEMETRY_SHARDS; index++) {
        const shard = packed.shard(index);
        for (const cell of Object.values(shard?.failures || {})) {
          if (cell.utc_day !== today) continue;
          rows.push({
            utc_day: cell.utc_day,
            route_id: cell.route_id,
            failure_class: cell.failure_class,
            count: Number(cell.count) || 0,
            last_status: cell.last_status ?? null,
            last_seen_at: cell.last_seen_at ?? null,
          });
        }
      }
    } else {
      rows = [...sql.exec(
        `SELECT utc_day, route_id, failure_class, count, last_status, last_seen_at
           FROM route_failures WHERE utc_day = ? ORDER BY count DESC LIMIT ?`,
        today, limit + 1
      )];
    }
    rows.sort((left, right) =>
      (Number(right.count) || 0) - (Number(left.count) || 0) ||
      left.route_id.localeCompare(right.route_id) ||
      left.failure_class.localeCompare(right.failure_class)
    );
    return {
      utc_day: today,
      rows: rows.slice(0, limit).map((row) => ({
        utc_day: row.utc_day,
        route_id: row.route_id,
        failure_class: row.failure_class,
        count: Number(row.count) || 0,
        last_status: row.last_status ?? null,
        last_seen_at: row.last_seen_at ?? null,
      })),
      truncated: rows.length > limit,
    };
  }

  /**
   * Categorized health report (`GET /v2/stats?health=1`) for a scheduled remediation agent.
   * Read-only and bounded: it reuses the lightweight `stats()` snapshot, the fixed-size route
   * ledger and today's bounded failure cells; it never scans retained job history.
   */
  async healthStats(now, limit = 20) {
    const base = await this.stats(now);
    const sql = this._getSql();
    const catalog = this._dispatchLimits();
    const inventory = this._routeInventory(sql, now);
    const windowSeconds = this._dispatchWindowSecondsForStats();
    const routeHealth = this._routeHealthConfig().enabled ? this._routeHealth() : {};
    const pauses = base.dispatch_pauses || [];
    const globalPause = pauses.find((pause) => pause.scope === "global") || null;
    const pausedByRoute = new Map();
    const pausedByProvider = new Map();
    for (const pause of pauses) {
      if (pause.scope.startsWith("route:")) pausedByRoute.set(pause.scope.slice(6), pause);
      else if (pause.scope.startsWith("provider:")) pausedByProvider.set(pause.scope.slice(9), pause);
    }
    const ledgerById = new Map((inventory.ledgerRows || []).map((row) => [row.route_id, row]));
    const inventoryById = new Map(inventory.routes.map((row) => [row.route_id, row]));
    const poolFractions = inventory.providerDailyFractions || new Map();
    const providerPools = new Map();
    for (const [providerName, providerConfig] of Object.entries(catalog.providers || {})) {
      const pool = this._providerDailyPool(providerName, now, catalog, (catalogRoute) =>
        ledgerById.get(catalogRoute.route_id) || null
      );
      if (pool) {
        providerPools.set(providerName, {
          limit: pool.limit,
          used: pool.used,
          remaining: Math.max(0, pool.limit - pool.used),
          rpd_resets_at: nextZonedMidnightMs(now, providerConfig?.reset_timezone || "UTC"),
        });
      }
    }
    const catalogRoutes = catalog.routes_by_id || {};
    const routeEntries = [];
    for (const [routeId, catalogRoute] of Object.entries(catalogRoutes)) {
      const inv = inventoryById.get(routeId);
      const ledger = ledgerById.get(routeId) || null;
      const provider = catalogRoute.provider || null;
      // A global pause holds claims for every route but is not a route fault, so each route
      // still reports its own backoff/exhausted/healthy state while the global pause finding
      // explains why work is waiting.
      const paused = pausedByRoute.get(routeId) || pausedByProvider.get(provider) || null;
      const merged = {
        ...catalogRoute,
        ...(ledger || this._freshRouteLedger(catalogRoute, now)),
        route_id: routeId,
        reset_timezone:
          catalogRoute.reset_timezone ||
          catalog.providers?.[provider]?.reset_timezone ||
          "UTC",
      };
      const routeConfig = { ...catalogRoute, reset_timezone: merged.reset_timezone };
      const capacity = inv
        ? inv.capacity
        : this._capacityFraction(merged, now, windowSeconds, poolFractions.get(provider) ?? 1);
      const routeConcurrency = Number(catalogRoute.concurrency);
      const providerConcurrency = Number(
        catalog.providers?.[provider]?.concurrency ?? catalogRoute.provider_concurrency
      );
      routeEntries.push(classifyRoute({
        routeId,
        catalogRoute: routeConfig,
        model: catalogRoute.model || modelForRouteId(routeId, catalog),
        ledger,
        health: routeHealth[routeId] || null,
        capacity,
        inFlight: inv?.in_flight ?? inventory.leasedByRoute.get(routeId) ?? 0,
        providerPool: providerPools.get(provider) || null,
        providerFraction: poolFractions.get(provider) ?? 1,
        paused,
        credentialOk: this._routeCredentialConfigured(catalogRoute, catalog),
        routeConcurrency: Number.isFinite(routeConcurrency) ? routeConcurrency : null,
        providerInFlight: inv?.provider_in_flight ?? 0,
        providerConcurrency: Number.isFinite(providerConcurrency) ? providerConcurrency : null,
        windowSeconds,
        now,
      }));
    }
    const groups = {
      healthy: [], backoff: [], exhausted: [], paused: [], stood_down: [],
      misconfigured: [], half_open: [],
    };
    for (const entry of routeEntries) {
      if (groups[entry.category]) groups[entry.category].push(entry);
    }
    groups.backoff.sort((left, right) =>
      (Number(right.blocked_remaining_seconds) || 0) -
        (Number(left.blocked_remaining_seconds) || 0) ||
      left.route_id.localeCompare(right.route_id)
    );
    for (const key of Object.keys(groups)) {
      if (key === "backoff") continue;
      groups[key].sort((left, right) => left.route_id.localeCompare(right.route_id));
    }
    const counts = {
      total: routeEntries.length,
      healthy: groups.healthy.length,
      backoff: groups.backoff.length,
      exhausted: groups.exhausted.length,
      paused: groups.paused.length,
      stood_down: groups.stood_down.length,
      misconfigured: groups.misconfigured.length,
      half_open: groups.half_open.length,
    };
    const retired = inventory.routes
      .filter((row) => !catalogRoutes[row.route_id])
      .map((row) => ({
        route_id: row.route_id,
        blocked_until: row.blocked_until ?? null,
        last_provider_status: row.last_provider_status ?? null,
        health_rung: row.health_rung ?? 0,
        health_class: row.health_class || null,
        in_flight: row.in_flight ?? 0,
      }))
      .sort((left, right) => left.route_id.localeCompare(right.route_id));
    const recoveryTimes = routeEntries
      .map((entry) => Number(entry.next_auto_recovery_at))
      .filter((value) => Number.isFinite(value) && value > now);
    const limitSize = Math.min(Math.max(Number(limit) || 20, 1), 100);
    const healthyRouteIds = new Set(groups.healthy.map((entry) => entry.route_id));
    const healthyByModel = new Map();
    const addHealthyRoute = (model, routeId) => {
      if (!model) return;
      const canonical = canonicalModelName(model, catalog) || model;
      if (!healthyByModel.has(canonical)) healthyByModel.set(canonical, []);
      const list = healthyByModel.get(canonical);
      if (!list.includes(routeId)) list.push(routeId);
    };
    // A route can serve more than one model pool (`also_serves`), so cover every model pool
    // that lists a healthy route, then fall back to the route's own primary model.
    for (const [model, routeIds] of Object.entries(catalog.model_routes_map || {})) {
      for (const routeId of routeIds || []) {
        if (healthyRouteIds.has(routeId)) addHealthyRoute(model, routeId);
      }
    }
    for (const entry of groups.healthy) addHealthyRoute(entry.model, entry.route_id);
    const lanes = (base.ingress?.by_purpose || [])
      .filter((lane) => Number(lane.pending) > 0)
      .map((lane) => ({
        purpose: lane.purpose,
        queued: Number(lane.pending) || 0,
        oldest_pending_at: lane.oldest_pending_at ?? null,
        oldest_pending_age_ms: lane.oldest_pending_age_ms ?? null,
        lowest_priority: lane.lowest_priority ?? null,
        category: lane.lowest_priority === 0 ? "interactive" : "batch",
        daily_quota: lane.daily_quota ?? null,
        percent_used: lane.percent_used ?? 0,
        models: (lane.queued_models || []).map((item) => {
          const model = String(item.model || "");
          const canonical = canonicalModelName(model, catalog) || model;
          const healthyRoutes = [...(healthyByModel.get(canonical) || [])].sort();
          return {
            model,
            canonical_model: canonical,
            queued: Number(item.queued) || 0,
            healthy_route_serves: healthyRoutes.length > 0,
            healthy_routes: healthyRoutes,
          };
        }),
        models_unknown_jobs: Number(lane.queued_models_unknown) || 0,
        unroutable_jobs: Number(lane.queued_models_unroutable) || 0,
      }))
      .sort((left, right) =>
        (Number(right.oldest_pending_age_ms ?? -1) - Number(left.oldest_pending_age_ms ?? -1)) ||
        (right.queued - left.queued)
      );
    const queuedTotal = Number(base.jobs?.by_state?.queued) || 0;
    const oldestAges = lanes
      .map((lane) => lane.oldest_pending_age_ms)
      .filter((value) => value != null);
    const oldestQueuedAgeMs = oldestAges.length ? Math.max(...oldestAges) : null;
    const maxQueued = this._maxQueuedJobs();
    const maxJobs = this._maxJobsPerUtcDay();
    const today = this._currentUtcDay(now);
    const sameDay = base.scheduler?.utc_day === today;
    const jobsToday = sameDay ? Number(base.scheduler?.jobs_ingested_today) || 0 : 0;
    const unitsToday = sameDay ? Number(base.scheduler?.ingress_write_units_today) || 0 : 0;
    const reservations = this._ingressPurposeReservations();
    const usageToday = new Map(
      (sameDay ? base.ingress?.by_purpose || [] : []).map((lane) => [
        lane.purpose,
        Number(lane.write_units) || 0,
      ])
    );
    const unspentByPurpose = new Map();
    let unspentReservations = 0;
    for (const [purpose, config] of Object.entries(reservations)) {
      if (purpose.startsWith("_")) continue;
      const reserved = Number(config?.reserved_write_units);
      if (!Number.isFinite(reserved) || reserved <= 0) continue;
      const unspent = Math.max(0, reserved - (usageToday.get(purpose) || 0));
      unspentByPurpose.set(purpose, unspent);
      unspentReservations += unspent;
    }
    const ingressReasons = [];
    if (!base.row_budget?.enqueue_open) ingressReasons.push("daily_row_budget");
    if (queuedTotal >= maxQueued) ingressReasons.push("queue_full");
    if (jobsToday >= maxJobs) ingressReasons.push("daily_cap_exceeded");
    let globalReservedReason = false;
    for (const lane of base.ingress?.by_purpose || []) {
      const maxLaneQueued = Number(lane.max_queued_jobs);
      if (Number.isFinite(maxLaneQueued) && maxLaneQueued > 0 &&
          Number(lane.pending) >= maxLaneQueued) {
        ingressReasons.push(`purpose_queue_full:${lane.purpose}`);
      }
      const config = Object.hasOwn(reservations, lane.purpose)
        ? reservations[lane.purpose]
        : null;
      if (!config) continue;
      const daily = Number(config.daily_write_units);
      const used = usageToday.get(lane.purpose) || 0;
      const laneAvailable = Number.isFinite(daily) && daily >= 0 ? daily - used : Infinity;
      const minUnits = Number(config.write_units_per_job) || 4;
      if (laneAvailable < minUnits) {
        ingressReasons.push(`purpose_write_budget_exhausted:${lane.purpose}`);
      }
      const otherUnspent = unspentReservations - (unspentByPurpose.get(lane.purpose) || 0);
      const globalAvailable =
        this._maxIngressWriteUnitsPerUtcDay() -
        this._withheldReservationUnits(otherUnspent, now) -
        unitsToday;
      if (!globalReservedReason && globalAvailable < minUnits) {
        ingressReasons.push("ingress_write_budget_reserved");
        globalReservedReason = true;
      }
    }
    const unconfiguredMap = new Map();
    for (const [providerName, providerConfig] of Object.entries(catalog.providers || {})) {
      for (const account of providerConfig?.accounts || []) {
        if (account?.api_key_env && !this.env?.[account.api_key_env]) {
          unconfiguredMap.set(`${providerName}:${account.id}`, {
            provider: providerName,
            account_id: account.id,
            api_key_env: account.api_key_env,
            routes: [],
          });
        }
      }
    }
    for (const [routeId, catalogRoute] of Object.entries(catalogRoutes)) {
      if (catalogRoute.rpd != null && Number(catalogRoute.rpd) === 0) continue;
      if (this._routeCredentialConfigured(catalogRoute, catalog)) continue;
      const providerConfig = catalog.providers?.[catalogRoute.provider];
      const accounts = providerConfig?.accounts || [];
      const account = catalogRoute.account_id
        ? accounts.find((candidate) => candidate.id === catalogRoute.account_id)
        : accounts[0];
      const key = `${catalogRoute.provider}:${account?.id ?? catalogRoute.account_id ?? "unknown"}`;
      const record = unconfiguredMap.get(key);
      if (record) record.routes.push(routeId);
    }
    const unconfiguredAccounts = [...unconfiguredMap.values()]
      .filter((record) => record.routes.length > 0)
      .map((record) => ({ ...record, routes: record.routes.sort() }))
      .sort((left, right) =>
        `${left.provider}:${left.account_id}`.localeCompare(`${right.provider}:${right.account_id}`)
      );
    const report = finalizeHealthReport({
      now,
      queued: {
        total: queuedTotal,
        oldest_age_ms: oldestQueuedAgeMs,
        lanes: lanes.slice(0, limitSize),
      },
      decision_batches: base.decision_batches || {},
      claim: base.claim || {},
      leases: {
        active_bundles: base.bundles?.active ?? 0,
        active_calls: base.bundles?.active_call_count ?? 0,
        expired_bundles: base.bundles?.active_expired ?? 0,
        expired_leases: this._expiredLeaseCount(now),
        in_flight_by_route: base.in_flight?.by_route || {},
        in_flight_by_provider: base.in_flight?.by_provider || {},
      },
      recovery: base.recovery || {},
      routes: {
        total: counts.total,
        counts,
        next_auto_recovery_at: recoveryTimes.length ? Math.min(...recoveryTimes) : null,
        healthy: groups.healthy,
        backoff: groups.backoff,
        exhausted: groups.exhausted,
        paused: groups.paused,
        stood_down: groups.stood_down,
        misconfigured: groups.misconfigured,
        half_open: groups.half_open,
        retired,
      },
      failures_today: this._todayFailureRows(sql, now, 1000),
      unconfigured_accounts: unconfiguredAccounts,
      dispatch_pauses: pauses,
      row_budget: base.row_budget || {},
      ingress: {
        open: ingressReasons.length === 0,
        enqueue_open: base.row_budget?.enqueue_open ?? false,
        reasons: ingressReasons,
        reserved_jobs_total: base.ingress?.reserved_jobs_total ?? null,
        lanes: (base.ingress?.by_purpose || []).map((lane) => ({
          purpose: lane.purpose,
          jobs_ingested: sameDay ? lane.jobs_ingested : 0,
          completed: sameDay ? lane.completed : 0,
          pending: lane.pending,
          daily_quota: lane.daily_quota,
          percent_used: sameDay ? lane.percent_used : 0,
          write_units: usageToday.get(lane.purpose) || 0,
          max_queued_jobs: lane.max_queued_jobs ?? null,
        })),
      },
      scheduler: base.scheduler || {},
      authority: base.authority || {},
      catalog_rescue: base.catalog_rescue || {},
    });
    for (const key of [
      "healthy", "backoff", "exhausted", "paused", "stood_down",
      "misconfigured", "half_open", "retired",
    ]) {
      report.routes[key] = report.routes[key].slice(0, limitSize);
    }
    return report;
  }

  /**
   * The route inventory alone (`GET /v2/stats?routes=1`): what a caller that needs a route's
   * capacity, daily token use or block state should read instead of the detailed snapshot, whose
   * cost grows with every job the DO retains (2026-10-13: an evaluation polling the detailed
   * snapshot before each request read 4.65 million rows in three hours and exhausted the free
   * tier's 5,000,000 daily rows, so the Worker refused every call until the reset).
   */
  async routeInventoryStats(now, limit = 20) {
    const { routes } = this._routeInventory(this._getSql(), now);
    return {
      now,
      routes: {
        total: routes.length,
        all: routes.slice(0, limit),
      },
    };
  }

  /** Minimum seconds between recomputations of one detailed snapshot (repeat calls get the copy). */
  _detailedStatsCacheSeconds() {
    return this._envInt("DETAILED_STATS_CACHE_SECONDS", 300);
  }

  /** Most detailed snapshots computed per UTC day; past it a caller gets the last copy or a 429. */
  _detailedStatsMaxPerUtcDay() {
    return this._envInt("DETAILED_STATS_MAX_PER_UTC_DAY", 24);
  }

  /**
   * `detailedStats` behind a cost guard. The snapshot scans every retained job and every queued
   * job, about 80,000 rows read in production, so an unmetered caller can spend the day's whole
   * read allowance. A copy younger than the cache window is returned as is; a new computation is
   * allowed only while the day's allowance lasts, after which the last copy is returned marked
   * `budget_exhausted` (or HTTP 429 when there is none). The counters live in memory: a DO that is
   * evicted starts a fresh day's count, which only ever errs toward allowing a few more.
   */
  async detailedStatsGuarded(now, limit = 20, { failureClasses = null, utcDay = null } = {}) {
    const day = new Date(now).toISOString().slice(0, 10);
    if (this._detailedStatsDay !== day) {
      this._detailedStatsDay = day;
      this._detailedStatsComputed = 0;
    }
    this._detailedStatsCache ??= new Map();
    const key = JSON.stringify([limit, failureClasses || [], utcDay]);
    const hit = this._detailedStatsCache.get(key);
    const meta = (extra) => ({
      age_ms: hit ? now - hit.at : 0,
      computed_today: this._detailedStatsComputed,
      max_per_day: this._detailedStatsMaxPerUtcDay(),
      ...extra,
    });
    if (hit && now - hit.at < this._detailedStatsCacheSeconds() * 1000) {
      return { ...(await hit.payload), cached: meta({}) };
    }
    if (this._detailedStatsComputed >= this._detailedStatsMaxPerUtcDay()) {
      if (hit) return { ...(await hit.payload), cached: meta({ budget_exhausted: true }) };
      return {
        ok: false,
        error: "detail_stats_budget_exhausted",
        detail:
          "the detailed snapshot's daily computation allowance is spent; use /v2/stats?routes=1 " +
          "for route capacity or the default /v2/stats for counters",
      };
    }
    this._detailedStatsComputed += 1;
    // The in-flight computation is what is cached, so concurrent callers (the 2026-10-13 evaluation
    // sent them in pairs) share one scan; a failed one is dropped so it is not served as a copy.
    const computing = this.detailedStats(now, limit, { failureClasses, utcDay });
    this._detailedStatsCache.set(key, { at: now, payload: computing });
    try {
      return await computing;
    } catch (error) {
      if (this._detailedStatsCache.get(key)?.payload === computing) {
        this._detailedStatsCache.delete(key);
      }
      throw error;
    }
  }

  /** `utcDay` picks which day's per-route failures and usage to return (kept for
   * ATTEMPT_RETENTION_DAYS); queue and route state are always current. */
  async detailedStats(now, limit = 20, { failureClasses = null, utcDay = null } = {}) {
    this._transactionSync(() => this._ensureQueuedJobCounter());
    const sql = this._getSql();
    const one = (query, ...args) => [...sql.exec(query, ...args)][0] || {};

    const states = {};
    for (const row of sql.exec("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state")) {
      states[row.state] = row.n;
    }

    // The stranding check. A queued job with no job_models row can never be selected by
    // claimDispatchWindow, so `queued` above would look healthy while nothing is claimable.
    // Without the legacy job_id index, look each queued job's rows up by the primary key its
    // recorded queue_models implies. A NULL list after that index is retired is itself a defect
    // and counts as unindexed.
    const compactQueue = this._compactQueueEnabled();
    const unindexed = compactQueue ? one(
      `SELECT COUNT(*) AS n FROM jobs j WHERE j.state = 'queued'
         AND (NOT EXISTS (SELECT 1 FROM compact_queue q WHERE q.model_set = j.queue_models
           AND q.priority = j.priority AND q.created_at = j.created_at AND q.job_id = j.id)
         OR CASE WHEN json_valid(j.queue_models) THEN
           CASE WHEN json_type(j.queue_models) = 'array' AND json_array_length(j.queue_models) > 0
             THEN EXISTS (SELECT 1 FROM json_each(j.queue_models) m WHERE NOT EXISTS (
               SELECT 1 FROM compact_groups g WHERE g.model = m.value AND g.model_set = j.queue_models
             )) ELSE 1 END
           ELSE 1 END)`
    ).n : this._hasLegacyJobModelsIndex()
      ? one(
        `SELECT COUNT(*) AS n FROM jobs WHERE state = 'queued'
           AND NOT EXISTS (SELECT 1 FROM job_models WHERE job_models.job_id = jobs.id)`
      ).n
      : one(
        `SELECT COUNT(*) AS n FROM jobs j WHERE j.state = 'queued'
           AND NOT EXISTS (
             SELECT 1 FROM json_each(j.queue_models) q
             JOIN job_models m ON m.model = q.value AND m.priority = j.priority
               AND m.created_at = j.created_at AND m.job_id = j.id
           )`
      ).n;

    const oldestQueued = one(
      "SELECT MIN(created_at) AS t FROM jobs WHERE state = 'queued'"
    ).t;

    // What the scheduler actually ranks over: queued work grouped by the model it can run on.
    const queuedByModel = compactQueue ? [...sql.exec(
      `SELECT g.model AS model, COUNT(*) AS queued
         FROM compact_groups g JOIN compact_queue q ON q.model_set = g.model_set
         JOIN jobs j ON j.id = q.job_id WHERE j.state = 'queued'
        GROUP BY g.model ORDER BY queued DESC LIMIT ?`, limit
    )] : [...sql.exec(
      `SELECT m.model AS model, COUNT(*) AS queued
         FROM job_models m JOIN jobs j ON j.id = m.job_id
        WHERE j.state = 'queued'
        GROUP BY m.model ORDER BY queued DESC LIMIT ?`,
      limit
    )];

    const { routes, leasedByRoute, leasedByProvider } = this._routeInventory(sql, now);
    // Surface the ones that cannot currently take work first -- that is what an operator is
    // looking for -- then the rest, so a healthy fleet still reads as healthy.
    const zeroCapacity = routes.filter((r) => r.capacity === 0 || r.capacity === null);
    const blockedRoutes = routes
      .filter((r) => Number(r.blocked_until) > now)
      .sort((a, b) => b.blocked_until - a.blocked_until)
      .slice(0, limit);

    // Which declared accounts this deployment actually holds a key for. Purely informational
    // (see _routeCredentialConfigured on why it must never gate dispatch), but it is the only
    // place an operator can see that a route is configured against a secret that was never set --
    // otherwise those jobs just churn through their retry budget as generic "retryable_error".
    const dispatchLimitsForStats = this._dispatchLimits();
    const unconfiguredAccounts = [];
    for (const [provider, cfg] of Object.entries(dispatchLimitsForStats?.providers || {})) {
      for (const account of cfg?.accounts || []) {
        if (account?.api_key_env && !this.env?.[account.api_key_env]) {
          unconfiguredAccounts.push(`${provider}:${account.id} (${account.api_key_env})`);
        }
      }
    }

    const scheduler = one("SELECT * FROM scheduler WHERE id = 1");
    const lastClaimDiagnostics = parseJsonObject(scheduler.last_claim_diagnostics_json);

    const statsDay = utcDay || new Date(now).toISOString().slice(0, 10);
    // A caller that names failure classes (the budget monitor) gets every row of those classes,
    // up to FILTERED_FAILURE_LIMIT, so unrelated high-count rows cannot push them past `limit`.
    const classes = Array.isArray(failureClasses) && failureClasses.length ? failureClasses : null;
    const failureLimit = classes ? LLMSchedulerDO.FILTERED_FAILURE_LIMIT : limit;
    const packedState = this._packed();
    const routeFailures = packedState
      ? Array.from({ length: TELEMETRY_SHARDS }, (_, index) => Object.values(packedState.shard(index).failures))
        .flat()
        .filter(cell => cell.utc_day === statsDay && (!classes || classes.includes(cell.failure_class)))
        .sort((a, b) => b.count - a.count)
        .slice(0, failureLimit)
        .map(({ utc_day, route_id, failure_class, count, last_status, last_seen_at, last_max_tokens_sent,
          last_output_tokens, max_output_tokens }) => ({ utc_day, route_id, failure_class, count, last_status,
          last_seen_at, last_max_tokens_sent, last_output_tokens, max_output_tokens }))
      : [...sql.exec(
      `SELECT utc_day, route_id, failure_class, count, last_status, last_seen_at,
              last_max_tokens_sent, last_output_tokens, max_output_tokens
         FROM route_failures
        WHERE utc_day = ?${classes ? ` AND failure_class IN (${classes.map(() => "?").join(",")})` : ""}
        ORDER BY count DESC
        LIMIT ?`,
      statsDay,
      ...(classes || []),
      failureLimit
    )];

    return {
      now,
      jobs: {
        by_state: states,
        queued_without_model_index: unindexed,
        oldest_queued_age_ms: oldestQueued == null ? null : now - oldestQueued,
      },
      queued_by_model: queuedByModel,
      unconfigured_accounts: unconfiguredAccounts,
      routes: {
        total: routes.length,
        // A route here contributes nothing to dispatch. If this covers every route, the
        // scheduler has nothing to rank and will claim nothing, however much work is queued.
        zero_capacity_count: zeroCapacity.length,
        zero_capacity: zeroCapacity.slice(0, limit),
        blocked: blockedRoutes,
        all: routes.slice(0, limit),
      },
      route_failures: routeFailures,
      stats_day: statsDay,
      usage_today: this._usageToday(sql, statsDay),
      calibration: this._calibrationStats(sql),
      bundles: (() => {
        const active = [...this._activeBundles().values()];
        return {
          active: active.length,
          active_call_count: active.reduce((sum, row) => sum + (row.active_call_count || 0), 0),
          active_expired: active.filter((row) => row.lease_expires_at <= now).length,
        };
      })(),
      scheduler: {
        utc_day: scheduler.utc_day ?? null,
        bundle_count_today: scheduler.bundle_count_today ?? 0,
          lease_count_today: scheduler.lease_count_today ?? 0,
          ingress_write_units_today: scheduler.ingress_write_units_today ?? 0,
        jobs_ingested_today: scheduler.jobs_ingested_today ?? 0,
        next_maintenance_alarm_at: scheduler.next_maintenance_alarm_at ?? null,
      },
      row_budget: this._rowBudgetSnapshot(scheduler),
      claim: {
        ...this._claimSnapshot(scheduler, now),
        last_diagnostics: this._schedulableDiagnostics(lastClaimDiagnostics, now),
      },
      in_flight: {
        by_route: Object.fromEntries(leasedByRoute),
        by_provider: Object.fromEntries(leasedByProvider),
      },
    };
  }

  async pollBatch(ids) {
    this._ensureMigratedJobModels();
    if (!ids || ids.length === 0) {
      return { statuses: [], missing: [] };
    }

    const sql = this._getSql();
    // A completed job's `lease_route_id` is left untouched by completeBatch's success UPDATE (it
    // only rewrites `state`/`result_key`/`updated_at`), so it still names the physical route the
    // job actually completed on -- including a backup route a primary-pinned job escalated to.
    // Without returning the model that route serves, the client falls back to whichever model it
    // guessed at enqueue time (JobHandle.model, set from allowed_models[0]), which is always the
    // PRIMARY model regardless of which one actually produced the response.
    const dispatchLimits = this._dispatchLimits();
    const statuses = [];
    for (const chunk of this._chunks(ids)) {
      const placeholders = chunk.map(() => "?").join(",");
      const rows = [...sql.exec(
        `SELECT id, state, result_key, payload_key, attempts, lease_route_id,
                terminal_reason, terminal_catalog_digest, terminal_diagnostic, purpose,
                input_token_estimate, max_output_token_estimate, busy_ms,
                response_timeout_routes, size_excluded_routes FROM jobs
         WHERE id IN (${placeholders})`,
        ...chunk
      )];
      for (const row of rows) {
        statuses.push({
          id: row.id,
          state: row.state,
          result_key: row.state === "completed" ? row.result_key : null,
          // Returned for completed jobs so a consumer that has durably persisted the result can
          // delete exactly the B2 objects THIS row references before retireConsumed.
          // Also for failed jobs (P6): the client deletes exactly this payload, after recording
          // the terminal failure, and fences the failed-row retirement on it.
          payload_key: row.state === "completed" || row.state === "failed" ? row.payload_key : null,
          error: row.state === "failed" ? "job_failed" : null,
          terminal_reason: row.state === "failed" ? row.terminal_reason : null,
          terminal_catalog_digest: row.state === "failed" ? row.terminal_catalog_digest : null,
          terminal_diagnostic: row.state === "failed" && row.terminal_diagnostic
            ? JSON.parse(row.terminal_diagnostic) : null,
          attempts: row.attempts,
          model:
            row.state === "completed"
              ? modelForRouteId(row.lease_route_id, dispatchLimits)
              : null,
          route_id: row.state === "completed" ? row.lease_route_id : null,
          // Outcome facts for the producer's packet record, only once the job is settled.
          ...(row.state === "completed" || row.state === "failed" ? {
            purpose: row.purpose || null,
            input_token_estimate: row.input_token_estimate,
            max_output_token_estimate: row.max_output_token_estimate,
            busy_ms: row.busy_ms,
            response_timeout_routes: row.response_timeout_routes
              ? JSON.parse(row.response_timeout_routes) : null,
            size_excluded_routes: row.size_excluded_routes
              ? JSON.parse(row.size_excluded_routes) : null,
          } : {}),
        });
      }
    }

    // Explicit absence distinguishes a missing row from a partial/legacy response. This is
    // computed from the same primary-key reads: no tombstones, counters, or row writes.
    const found = new Set(statuses.map((status) => status.id));
    return { statuses, missing: [...new Set(ids)].filter((id) => !found.has(id)) };
  }

  /** Return a bounded, keyset-paginated feed of v2 terminal work.
   *
   * The client owns request payload/result interpretation, while the coordinator is authoritative
   * for lifecycle state.  This feed lets the reaper ask for only rows that became terminal since
   * its last cursor instead of downloading every client-side pending record merely to learn that
   * it is still queued.  `updated_at,id` is a stable keyset cursor; a row updated at the same
   * millisecond cannot be skipped by a timestamp-only cursor.
   */
  async terminalFeed(cursor, limit = 500) {
    const sql = this._getSql();
    const afterUpdatedAt = Number(cursor?.updated_at) || 0;
    const afterId = typeof cursor?.id === "string" ? cursor.id : "";
    // Query completed and failed states with two separate seeks against idx_jobs_state_updated_id
    // using row-value tuple comparison (updated_at, id) > (?, ?). This guarantees a pure index
    // range seek with NO temp B-tree, whereas `state IN ('completed', 'failed') ORDER BY updated_at`
    // forces SQLite to scan and sort the entire terminal history in memory.
    const completedRows = [...sql.exec(
      `SELECT id, state, result_key, updated_at, terminal_reason, terminal_catalog_digest FROM jobs
       WHERE state = 'completed' AND (updated_at, id) > (?, ?)
       ORDER BY state ASC, updated_at ASC, id ASC LIMIT ?`,
      afterUpdatedAt,
      afterId,
      limit
    )];
    const failedRows = [...sql.exec(
      `SELECT id, state, result_key, updated_at, terminal_reason, terminal_catalog_digest FROM jobs
       WHERE state = 'failed' AND (updated_at, id) > (?, ?)
       ORDER BY state ASC, updated_at ASC, id ASC LIMIT ?`,
      afterUpdatedAt,
      afterId,
      limit
    )];
    const merged = mergeSortedRows(
      completedRows,
      failedRows,
      limit,
      (left, right) => left.updated_at - right.updated_at || left.id.localeCompare(right.id)
    );
    const last = merged.at(-1);
    return {
      terminals: merged.map((row) => ({
        id: row.id,
        state: row.state,
        result_key: row.result_key,
        updated_at: row.updated_at,
        terminal_reason: row.state === "failed" ? row.terminal_reason : null,
        terminal_catalog_digest: row.state === "failed" ? row.terminal_catalog_digest : null,
      })),
      cursor: last
        ? { updated_at: last.updated_at, id: last.id }
        : { updated_at: afterUpdatedAt, id: afterId },
    };
  }

  /** Cancel queued work before it reaches a provider.  Leased/unknown attempts are intentionally
   * left alone: their provider call may already be running and only completeBatch can fence it. */
  async cancelBatch(jobIds) {
    if (!jobIds || jobIds.length === 0) return { cancelled: [], in_flight: [], not_found: [] };
    const sql = this._getSql();
    // Past the optional threshold a cancel is deferred: report every job as still in flight so
    // the caller keeps it and retries after the reset.
    if (this._readRowsWrittenToday() >= this._optionalRowStop()) {
      this._logRowBudgetStop("cancel");
      return { cancelled: [], in_flight: [...jobIds], not_found: [] };
    }
    return this._transactionSync(() => {
      this._ensureQueuedJobCounter();
      const cancelled = [];
      const inFlight = [];
      const found = new Set();
      let cancelledQueued = 0;
      const batchStatsDeltas = Object.create(null);
      for (const chunk of this._chunks(jobIds)) {
        const placeholders = chunk.map(() => "?").join(",");
        const rows = [...sql.exec(
          `SELECT id, state, priority, created_at, queue_models FROM jobs WHERE id IN (${placeholders})`,
          ...chunk
        )];
        for (const row of rows) {
          found.add(row.id);
          if (["leased", "unknown_attempt"].includes(row.state)) {
            inFlight.push(row.id);
            continue;
          }
          if (row.state === "purge_pending") {
            cancelled.push(row.id);
            continue;
          }
          if (row.state === "queued") {
            this._unindexQueuedJob(row);
            for (const model of parseQueueModels(row.queue_models) || []) {
              if (["karpo-9b-fp8", "karpo-12b-fp8"].includes(model)) {
                const delta = batchStatsDeltas[model] ||= { queued: 0 };
                delta.queued--;
              }
            }
          }
          sql.exec(
            "UPDATE jobs SET state = 'purge_pending', updated_at = ? WHERE id = ?",
            Date.now(),
            row.id
          );
          if (row.state === "queued") cancelledQueued += 1;
          cancelled.push(row.id);
        }
      }
      if (cancelledQueued > 0) {
        sql.exec(
          "UPDATE scheduler SET queued_job_count = MAX(0, queued_job_count - ?) WHERE id = 1",
          cancelledQueued
        );
      }
      this._updateDecisionBatchStats(batchStatsDeltas);
      return { cancelled, in_flight: inFlight, not_found: jobIds.filter((id) => !found.has(id)) };
    });
  }

  /**
   * review/44's unknown-attempt resolution endpoint. No job ever enters 'unknown_attempt', and
   * since 2026-10-07 the DO keeps no per-attempt journal (attempt_usage aggregates by lane and
   * route), so no attempt id is resolvable here: every id is reported not_found. The executor's
   * attempt_outcome log line carries per-attempt detail.
   */
  async resolveUnknownBatch(attemptIds) {
    return { resolved: [], not_found: [...(attemptIds || [])] };
  }

  // ---------------------------------------------------------------------------------------
  // Phase 2: route ledger, admission/pacing (Unit 4), attempt fencing and retry authorization,
  // completion settlement and calibration (Units 5 and 7).
  // ---------------------------------------------------------------------------------------

  // ---------------------------------------------------------------------------------------
  // Packed authority (routes, estimates, leases on the scheduler row; usage and failures in
  // route-hashed telemetry shards). Every accessor below has a legacy-table twin: exactly one is
  // authoritative per committed transaction, selected by scheduler.packed_state_active.
  // ---------------------------------------------------------------------------------------

  // ---------------------------------------------------------------------------------------
  // Route health ladder (review/58 WP3b; see route_health.js). The map is loaded by the authority
  // read in _packed() and written by the accounting UPDATE, so it costs no statement of its own.
  // ---------------------------------------------------------------------------------------

  _routeHealthConfig() {
    return routeHealthConfig((name, fallback) => this._envInt(name, fallback));
  }

  /** The ladder map: per transaction a mutable copy, outside one a read-only view. */
  _routeHealth() {
    const inTransaction = Array.isArray(this._txSchedulerSets);
    if (inTransaction && this._txRouteHealth) return this._txRouteHealth;
    this._packed();
    const map = parseRouteHealth(inTransaction ? this._txRouteHealthRaw : this._readRouteHealthRaw);
    if (inTransaction) this._txRouteHealth = map;
    return map;
  }

  /**
   * Fold one settled attempt into the route's ladder. `healthClass` is null for a success or an
   * untracked failure. Sets the route's blocked_until on a rung change, flags the map for the
   * accounting UPDATE, and logs a `route_health` event on every rung change and reset.
   */
  _settleRouteHealth(routeId, outcome, healthClass, now, detail = {}) {
    const config = this._routeHealthConfig();
    if (!config.enabled || !routeId) return;
    const map = this._routeHealth();
    if (outcome === "success") {
      const cleared = recordRouteHealthSuccess(map, routeId);
      if (!cleared) return; // a healthy route's success touches nothing
      this._txRouteHealthDirty = true;
      if (cleared.rung > 0) {
        console.info(JSON.stringify(routeHealthEvent("reset", routeId, cleared, now)));
      }
      return;
    }
    if (!healthClass) return;
    const { escalated, changed, entry, previousRung } =
      recordRouteHealthFailure(map, routeId, healthClass, now, config, detail.startedAt);
    if (!changed) return;
    this._txRouteHealthDirty = true;
    if (!escalated) return;
    // The existing cooldown mechanism: the claim, the capacity ranking and the stats views all
    // already treat a route with blocked_until in the future as unavailable.
    this._updateRoute(routeId, { maxBlockedUntil: entry.until });
    console.warn(JSON.stringify(routeHealthEvent("escalate", routeId, entry, now, {
      previous_rung: previousRung, failure_class: detail.failureClass ?? null,
      provider_status_code: detail.status ?? null, job_id: detail.jobId ?? null,
    })));
  }

  /** The transaction's packed view, or null while the legacy tables are authoritative. Outside a
   * transaction a fresh, never-flushed view is returned for read-only RPCs. */
  _packed() {
    if (this._txCutoverStaged) throw new Error("packed state access after cutover was staged");
    const inTransaction = Array.isArray(this._txSchedulerSets);
    if (inTransaction && this._txPacked !== undefined) return this._txPacked;
    // Read-only RPCs share one parsed view until the next transaction commits or rolls back.
    if (!inTransaction && this._readView !== undefined) return this._readView;
    const sql = this._getSql();
    // route_health_json rides this authority read (both modes run it), so the route health ladder
    // costs no extra statement on a claim, a completion or the route stats view.
    const [row] = [...sql.exec(
      `SELECT packed_state_active, packed_routes_json, packed_estimates_json, packed_leases_json,
              route_health_json
         FROM scheduler WHERE id = 1`
    )];
    if (inTransaction) this._txRouteHealthRaw = row?.route_health_json;
    else this._readRouteHealthRaw = row?.route_health_json;
    if (!row || ![0, 1].includes(row.packed_state_active)) throw new Error("invalid packed state authority");
    const packed = row.packed_state_active === 0 ? null : new PackedTx(row, index => {
      const [shard] = [...sql.exec("SELECT json FROM packed_telemetry WHERE shard = ?", index)];
      return shard ? shard.json : null;
    });
    if (inTransaction) this._txPacked = packed;
    else this._readView = packed;
    return packed;
  }

  _flushPackedState(sql, packed, sets) {
    sets.push(...packed.schedulerSets());
    const today = this._currentUtcDay(this._transactionNow);
    const { writes, evicted } = packed.shardWrites(today);
    for (const [index, text] of writes) {
      sql.exec(
        `INSERT INTO packed_telemetry (shard, json) VALUES (?, ?)
         ON CONFLICT (shard) DO UPDATE SET json = excluded.json`, index, text
      );
    }
    if (evicted > 0 || packed.estimatesEvicted) {
      console.warn(JSON.stringify({ event: "packed_telemetry_evicted", cells: evicted,
        estimates: packed.estimatesEvicted || 0 }));
    }
  }

  /** Run `packedFn(row)` on the packed route row, or `legacyFn()` (the original SQL) otherwise. */
  _mutateRoute(routeId, packedFn, legacyFn) {
    const packed = this._packed();
    if (!packed) return legacyFn();
    const row = packed.routes[routeId];
    if (!row) return;
    packedFn(row);
    packed.markDirty("routes");
  }

  // Lease registry: the slim {bundle_id, lease_route_id, lease_expires_at} view of every leased
  // job, so active-call counts, route concurrency, expiry and bundle completion never scan jobs.
  // Legacy mode keeps the indexed jobs queries, so these are no-ops there.

  _leaseSet(job, leaseExpiresAt, routeId, bundleId) {
    const packed = this._packed();
    if (!packed) return;
    if (!Object.hasOwn(packed.leases, job.id) &&
        Object.keys(packed.leases).length >= PACKED_LEASES_MAX_ENTRIES) {
      throw new Error("packed lease registry full");
    }
    packed.leases[job.id] = { bundle_id: bundleId ?? null, lease_route_id: routeId, lease_expires_at: leaseExpiresAt };
    packed.markDirty("leases");
  }

  _leaseDelete(jobId) {
    const packed = this._packed();
    if (packed && Object.hasOwn(packed.leases, jobId)) {
      delete packed.leases[jobId];
      packed.markDirty("leases");
    }
  }

  /** Count of leased jobs, optionally only those still unexpired. */
  _leaseCount(now = null) {
    const packed = this._packed();
    if (packed) {
      return Object.values(packed.leases).filter(l => !DECISION_BATCH_ROUTES.has(l.lease_route_id) &&
        (now === null || l.lease_expires_at > now)).length;
    }
    return Number([...this._getSql().exec(now === null
      ? `SELECT COUNT(*) AS n FROM jobs WHERE state='leased' AND ${HOSTED_LEASE_SQL}`
      : `SELECT COUNT(*) AS n FROM jobs WHERE state='leased' AND ${HOSTED_LEASE_SQL} AND lease_expires_at > ?`, ...(now === null ? [] : [now]))][0]?.n) || 0;
  }

  /** [{lease_route_id, cnt}] for leased jobs, only unexpired ones when `now` is given. */
  _leaseCountsByRoute(now = null) {
    const packed = this._packed();
    if (packed) {
      const counts = new Map();
      for (const lease of Object.values(packed.leases)) {
        if (DECISION_BATCH_ROUTES.has(lease.lease_route_id)) continue;
        if (now !== null && !(lease.lease_expires_at > now)) continue;
        counts.set(lease.lease_route_id, (counts.get(lease.lease_route_id) || 0) + 1);
      }
      return [...counts].map(([lease_route_id, cnt]) => ({ lease_route_id, cnt }));
    }
    return [...this._getSql().exec(now === null
      ? `SELECT lease_route_id, COUNT(*) AS cnt FROM jobs WHERE state='leased' AND ${HOSTED_LEASE_SQL} GROUP BY lease_route_id`
      : `SELECT lease_route_id, COUNT(*) AS cnt FROM jobs
          WHERE state = 'leased' AND ${HOSTED_LEASE_SQL} AND lease_expires_at > ? GROUP BY lease_route_id`, ...(now === null ? [] : [now]))];
  }

  /** Full job rows whose lease expired before `now`. */
  _expiredLeasedJobs(now) {
    const packed = this._packed();
    if (!packed) {
      return [...this._getSql().exec(`SELECT * FROM jobs WHERE state='leased' AND ${HOSTED_LEASE_SQL} AND lease_expires_at < ?`, now)];
    }
    const rows = [];
    for (const [id, lease] of Object.entries(packed.leases)) {
      if (DECISION_BATCH_ROUTES.has(lease.lease_route_id)) continue;
      if (!(lease.lease_expires_at < now)) continue;
      const [job] = [...this._getSql().exec("SELECT * FROM jobs WHERE id = ?", id)];
      // A registry entry whose job is no longer leased is stale: drop it rather than requeue.
      if (job?.state === "leased") rows.push(job);
      else this._leaseDelete(id);
    }
    return rows;
  }

  _leasedBundleIds() {
    const packed = this._packed();
    if (packed) return new Set(Object.values(packed.leases).map(l => l.bundle_id).filter(Boolean));
    return new Set([...this._getSql().exec(
      "SELECT DISTINCT bundle_id FROM jobs WHERE state='leased' AND bundle_id IS NOT NULL"
    )].map(row => row.bundle_id));
  }

  _leasedInBundle(bundleId) {
    const packed = this._packed();
    if (packed) return Object.values(packed.leases).filter(l => l.bundle_id === bundleId).length;
    return [...this._getSql().exec(
      "SELECT COUNT(*) as n FROM jobs WHERE bundle_id = ? AND state = 'leased'", bundleId
    )][0]?.n || 0;
  }

  _routeRow(routeId) {
    const packed = this._packed();
    if (packed) {
      const row = packed.routes[routeId];
      return row ? { ...row } : undefined;
    }
    return [...this._getSql().exec("SELECT * FROM routes WHERE route_id = ?", routeId)][0];
  }

  _routeRows() {
    const packed = this._packed();
    if (packed) return Object.values(packed.routes).map(row => ({ ...row }));
    return [...this._getSql().exec("SELECT * FROM routes")];
  }

  /** Apply `set` (see applyRouteSet) to a route's ledger row. */
  _updateRoute(routeId, set) {
    const packed = this._packed();
    if (packed) {
      const row = packed.routes[routeId];
      if (!row) return;
      applyRouteSet(row, set);
      packed.markDirty("routes");
      return;
    }
    const { sql, params } = legacyRouteUpdate(routeId, set);
    this._getSql().exec(sql, ...params);
  }

  _estimateRow(key) {
    const packed = this._packed();
    if (packed) {
      const row = packed.estimates[key];
      return row ? { ...row } : undefined;
    }
    return [...this._getSql().exec("SELECT * FROM estimates WHERE key = ?", key)][0];
  }

  _insertEstimate(key, marginTokens, sampleCount, summary, now) {
    const packed = this._packed();
    if (packed) {
      packed.estimates[key] = {
        key, margin_tokens: marginTokens, sample_count: sampleCount,
        recent_observed_summary: summary, updated_at: now,
      };
      packed.markDirty("estimates");
      return;
    }
    this._getSql().exec(
      `INSERT INTO estimates (key, margin_tokens, sample_count, recent_observed_summary, updated_at)
       VALUES (?, ?, ?, ?, ?)`, key, marginTokens, sampleCount, summary, now
    );
  }

  /** `margin` is raised to at least `marginFloor` when given; sample_count is set or incremented. */
  _updateEstimate(key, { marginFloor = null, sampleCount = null, addSample = false, summary, now }) {
    const packed = this._packed();
    if (packed) {
      const row = packed.estimates[key];
      if (!row) return;
      if (marginFloor !== null) row.margin_tokens = Math.max(row.margin_tokens, marginFloor);
      if (addSample) row.sample_count += 1;
      else if (sampleCount !== null) row.sample_count = sampleCount;
      row.recent_observed_summary = summary;
      row.updated_at = now;
      packed.markDirty("estimates");
      return;
    }
    const sets = [];
    const params = [];
    if (marginFloor !== null) { sets.push("margin_tokens = MAX(margin_tokens, ?)"); params.push(marginFloor); }
    if (addSample) sets.push("sample_count = sample_count + 1");
    else if (sampleCount !== null) { sets.push("sample_count = ?"); params.push(sampleCount); }
    sets.push("recent_observed_summary = ?", "updated_at = ?");
    this._getSql().exec(`UPDATE estimates SET ${sets.join(", ")} WHERE key = ?`, ...params, summary, now, key);
  }

  /**
   * Increment bounded per-class failure telemetry (Initiative 20 / review/45 §20.7).
   * Keyed by (utc_day, route_id, failure_class) so it can never grow with traffic.
   */
  _recordRouteFailure(sql, now, routeId, failureClass, lastStatus, detail = null, batch = null) {
    if (!routeId || !failureClass) return;
    const packed = this._packed();
    if (packed) {
      const index = shardFor(routeId);
      const shard = packed.shard(index);
      const day = new Date(now).toISOString().slice(0, 10);
      const key = failureKey(day, routeId, failureClass);
      shard.failures[key] = foldFailureCell(shard.failures[key], {
        now, routeId, failureClass, status: lastStatus, detail,
        count: batch?.count ?? 1, maxOutput: batch ? batch.maxOutput : undefined,
      });
      packed.markShardDirty(index);
      return;
    }
    const utcDay = new Date(now).toISOString().slice(0, 10);
    const sent = Number(detail?.sentMaxTokens);
    const output = Number(detail?.outputTokens);
    sql.exec(
      `INSERT INTO route_failures (
         utc_day, route_id, failure_class, count, last_status, last_seen_at,
         last_max_tokens_sent, last_output_tokens, max_output_tokens
       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(utc_day, route_id, failure_class) DO UPDATE SET
         count = count + excluded.count,
         last_status = excluded.last_status,
         last_seen_at = excluded.last_seen_at,
         last_max_tokens_sent = COALESCE(excluded.last_max_tokens_sent, last_max_tokens_sent),
         last_output_tokens = COALESCE(excluded.last_output_tokens, last_output_tokens),
         max_output_tokens = MAX(COALESCE(max_output_tokens, 0), COALESCE(excluded.max_output_tokens, 0))`,
      utcDay,
      routeId,
      failureClass,
      batch?.count ?? 1,
      lastStatus != null ? Number(lastStatus) : null,
      now,
      Number.isFinite(sent) && sent > 0 ? sent : null,
      Number.isFinite(output) && output >= 0 && detail?.outputTokens != null ? output : null,
      batch ? batch.maxOutput :
        Number.isFinite(output) && output >= 0 && detail?.outputTokens != null ? output : null
    );
  }

  /** Read a route's live ledger row, seeding a fresh one (full token budget, no prior usage) the
   * first time this route is ever touched. `catalogRoute` supplies the static tpm limit used to
   * size the seed budget; it is not persisted (the catalog itself is not per-DO state). */
  _getOrCreateRouteLedger(routeId, now, catalogRoute) {
    const packed = this._packed();
    if (packed) {
      const existing = packed.routes[routeId];
      if (existing) return { ...existing };
      const seedBudget = (Number(catalogRoute?.tpm) || 0) * FULL_TOKEN_BUDGET_WINDOWS;
      const created = newRouteRow(routeId, seedBudget, now);
      packed.routes[routeId] = created;
      packed.markDirty("routes");
      return { ...created };
    }
    return getOrCreateRouteLedger(this._getSql(), routeId, now, catalogRoute);
  }

  /** Read a provider's live ledger row, seeding a fresh one the first time this provider is touched. */
  _getOrCreateProviderLedger(providerName, now, providerCfg) {
    const sql = this._getSql();
    const packed = this._providerPackedStateForTransaction();
    if (packed) {
      if (Object.hasOwn(packed, providerName)) return { ...packed[providerName] };
      const created = {
        provider: providerName, tpm_window_start: 0, tpm_reserved: 0,
        full_token_budget: (Number(providerCfg?.tpm) || 0) * FULL_TOKEN_BUDGET_WINDOWS,
        token_budget_updated_at: now,
      };
      packed[providerName] = created;
      this._txPackedProvidersDirty = true;
      return { ...created };
    }
    const rows = [...sql.exec("SELECT * FROM providers WHERE provider = ?", providerName)];
    if (rows.length > 0) return rows[0];
    const tpm = Number(providerCfg?.tpm) || 0;
    const seedBudget = tpm * FULL_TOKEN_BUDGET_WINDOWS;
    sql.exec(
      `INSERT INTO providers (
        provider, tpm_window_start, tpm_reserved, full_token_budget, token_budget_updated_at
      ) VALUES (?, 0, 0, ?, ?)`,
      providerName,
      seedBudget,
      now
    );
    return {
      provider: providerName,
      tpm_window_start: 0,
      tpm_reserved: 0,
      full_token_budget: seedBudget,
      token_budget_updated_at: now,
    };
  }

  /** Read packed provider authority only inside the synchronous transaction that uses it. */
  _providerPackedStateForTransaction() {
    if (!Array.isArray(this._txSchedulerSets)) throw new Error("provider state requires a transaction");
    if (this._txCutoverStaged) throw new Error("provider access after cutover was staged");
    if (this._txPackedProviders !== undefined) return this._txPackedProviders;
    const [row] = [...this._getSql().exec(
      "SELECT packed_providers_active, packed_providers_json FROM scheduler WHERE id = 1"
    )];
    if (!row || ![0, 1].includes(row.packed_providers_active)) {
      throw new Error("invalid provider ledger authority");
    }
    if (!row.packed_providers_active) return (this._txPackedProviders = null);
    if (typeof row.packed_providers_json !== "string" ||
        new TextEncoder().encode(row.packed_providers_json).length > 128 * 1024) {
      throw new Error("invalid packed provider data size");
    }
    const data = JSON.parse(row.packed_providers_json);
    if (!data || typeof data !== "object" || Array.isArray(data)) {
      throw new Error("invalid packed provider data");
    }
    const state = Object.create(null);
    for (const [provider, value] of Object.entries(data)) {
      if (!value || typeof value !== "object" || Array.isArray(value) || value.provider !== provider ||
          ["tpm_window_start", "tpm_reserved", "full_token_budget", "token_budget_updated_at"]
            .some(key => typeof value[key] !== "number" || !Number.isFinite(value[key]))) {
        throw new Error("invalid packed provider ledger");
      }
      state[provider] = value;
    }
    this._txPackedProviders = state;
    return state;
  }

  /** Canonical models with a policy-eligible configured route that fits the job's structural
   * bounds. Full-catalog checks ignore live pause/cooldown/quota state. Missing routes are omitted
   * so old and new impossible work gets a typed structural terminal disposition. Already-declared
   * backups activate immediately only when no active primary structurally fits (review/48 §8.5). */
  _modelsForQueuedJob(job, dispatchLimits = this._dispatchLimits()) {
    let policy;
    try {
      policy = typeof job.policy_json === "string" ? JSON.parse(job.policy_json) : job.policy_json;
    } catch {
      return [];
    }
    // The full catalog also permits structural fallback without fabricating provider attempts.
    // Pass live route sizing so backup models stay indexed when a live cap (e.g. prompt_cap_estimate)
    // rejects the primary even though counted input fits its static ceiling.
    const sizingFor = this._sizingResolver(
      Date.now(),
      (route) => ({ ...route, ...this._routeRow(route.route_id) }),
      new Map()
    );
    const allowedModels = modelsForJob(job, policy, dispatchLimits, sizingFor);
    const allowPaid = Boolean(policy?.allow_paid);
    const inputTokens = job.input_token_estimate || 0;
    const outputTokens = job.max_output_token_estimate || 0;
    const routesByModel = dispatchLimits?.model_routes_map || {};
    const catalog = dispatchLimits?.routes_by_id || {};

    const turned = turnedRouteIds(job);
    const quotaExcluded = quotaExcludedRoutes(job);
    const models = new Set();
    for (const rawModel of allowedModels) {
      if (typeof rawModel !== "string" || rawModel.trim() === "") continue;
      const canonical = canonicalModelName(rawModel.trim(), dispatchLimits);
      const routeIds = routesByModel[canonical];
      if (!Array.isArray(routeIds) || routeIds.length === 0) continue;
      const fitsSomeConfiguredRoute = routeIds.some((routeId) => {
        const route = catalog[routeId];
        if (!route) return false;
        // A route that already rejected this job for size can no longer take it, so a model all of
        // whose routes did is not an index entry for it.
        if (turned.has(routeId)) return false;
        if (quotaExcluded.has(routeId)) return false;
        if (!allowPaid && !route.free && route.dispatch_mode !== "cloud_run_batch") return false;
        // Index by context capability only. The claim path has live calibration and accepted
        // sizes; a static ceiling here can hide a route that has actually served this input.
        const ratio = countedInputRatio(job, { ...route, route_id: routeId }, dispatchLimits);
        return routeFitsContext(route, inputTokens, outputTokens, {
          skipSizeGate: true,
          ...(ratio == null ? {} : { inputRatio: ratio, admitRatio: ratio }),
        });
      });
      if (fitsSomeConfiguredRoute) models.add(canonical);
    }
    return [...models];
  }

  _modelsToIndex(job) {
    const models = this._modelsForQueuedJob(job);
    return models.length > 0 ? models : [UNROUTABLE_QUEUE_MODEL];
  }

  /** The queue format is selected durably, and cached only within the current transaction. */
  _compactQueueEnabled() {
    if (this._txCutoverStaged) throw new Error("queue access after cutover was staged");
    if (Array.isArray(this._txSchedulerSets) && this._txCompactQueue !== undefined) {
      return this._txCompactQueue;
    }
    const [row] = [...this._getSql().exec("SELECT compact_queue_active FROM scheduler WHERE id = 1")];
    if (!row || ![0, 1].includes(row.compact_queue_active)) {
      throw new Error("invalid compact queue authority");
    }
    const active = row.compact_queue_active === 1;
    if (Array.isArray(this._txSchedulerSets)) this._txCompactQueue = active;
    return active;
  }

  /**
   * Validate a drained pause and reserve space for in-flight and other migration work. The caller
   * must use this within an otherwise untouched synchronous transaction, then stage its switch
   * last. Account-wide usage outside this object must also be checked by the operator.
   */
  _compactMigrationContext(now, reserveOtherWrites) {
    if (!Array.isArray(this._txSchedulerSets) || this._txSchedulerSets.length ||
        this._txPackedProvidersDirty || this._txCompactQueue !== undefined || this._txPacked !== undefined) {
      throw new Error("cutover requires an otherwise untouched transaction");
    }
    if (!Number.isSafeInteger(now) || !Number.isSafeInteger(reserveOtherWrites) || reserveOtherWrites < 0) {
      throw new Error("invalid cutover limits");
    }
    const sql = this._getSql();
    const [pause] = [...sql.exec(
      "SELECT paused_until, created_at FROM dispatch_pause WHERE scope = 'global'"
    )];
    if (!pause || !Number.isSafeInteger(pause.created_at) || !Number.isSafeInteger(pause.paused_until) ||
        pause.created_at > now - 900_000 || pause.paused_until < now + 60_000) {
      throw new Error("cutover requires a drained global pause with at least one minute remaining");
    }
    const [scheduler] = [...sql.exec("SELECT * FROM scheduler WHERE id = 1")];
    if (!scheduler) throw new Error("cutover requires a scheduler row");
    const triggers = [...sql.exec(
      `SELECT name FROM sqlite_master WHERE type='trigger'
       AND tbl_name IN ('providers', 'job_models', 'scheduler', 'compact_queue', 'compact_groups') LIMIT 1`
    )];
    if (triggers.length) throw new Error("unsupported trigger on migration source table");
    const modelColumns = [...sql.exec("PRAGMA table_info(job_models)")];
    const modelNames = modelColumns.map(row => row.name).sort();
    const modelKey = modelColumns.filter(row => row.pk > 0).sort((a, b) => a.pk - b.pk).map(row => row.name);
    if (JSON.stringify(modelNames) !== JSON.stringify(["created_at", "job_id", "model", "priority"]) ||
        JSON.stringify(modelKey) !== JSON.stringify(["model", "priority", "created_at", "job_id"])) {
      throw new Error("unsupported model-index migration schema");
    }
    this._drainRowCount();
    if (this._rowsUnflushed) throw new Error("cutover requires an otherwise untouched transaction");
    const activeLeases = Number([...sql.exec(`SELECT COUNT(*) AS n FROM jobs WHERE state='leased' AND ${HOSTED_LEASE_SQL}`)][0].n);
    const reserve = activeLeases * ROWS_PER_LEASE_WORST + this._activeBundles().size * ROWS_PER_BUNDLE;
    // Workerd bills schema rows too: reserve for DDL, day rollover and accounting in addition
    // to the data rows counted by the individual migration planners.
    const available = Math.floor(
      this._enqueueRowStop() - this._rowsWrittenToday(scheduler) - reserve - reserveOtherWrites - 16
    );
    if (available < 1) throw new Error("cutover write reserve unavailable");
    return { sql, scheduler, pause, reserve, available };
  }

  _assertMigrationPauseMargin(pause) {
    if (pause.paused_until < Date.now() + 60_000) {
      throw new Error("global pause is too close to expiry for migration");
    }
  }

  _assertProviderMigrationSchema(sql) {
    const columns = [...sql.exec("PRAGMA table_info(providers)")];
    const actual = columns.map(row => row.name).sort();
    const primaryKey = columns.filter(row => row.pk > 0).sort((a, b) => a.pk - b.pk).map(row => row.name);
    const expected = ["provider", "tpm_window_start", "tpm_reserved", "full_token_budget",
      "token_budget_updated_at"].sort();
    if (JSON.stringify(actual) !== JSON.stringify(expected) || JSON.stringify(primaryKey) !== '["provider"]') {
      throw new Error("unsupported provider migration schema");
    }
    // providers is a rowid table: reserve its table row and every index entry on each mutation.
    return 1 + [...sql.exec("PRAGMA index_list(providers)")].length;
  }

  _assertCompactMigrationSchema(sql, active) {
    const entries = [...sql.exec(`SELECT type, name, sql FROM sqlite_master WHERE name IN (
      'compact_queue', 'compact_groups', 'trg_compact_priority_sync', 'trg_jobs_priority_sync')`)];
    const objects = new Map(entries.map(row => [`${row.type}:${row.name}`, row]));
    const legacyTrigger = objects.get("trigger:trg_jobs_priority_sync");
    const compactTrigger = objects.get("trigger:trg_compact_priority_sync");
    if (!active) {
      if (!legacyTrigger || !/job_models/i.test(legacyTrigger.sql) || !/queue_models/i.test(legacyTrigger.sql) ||
          compactTrigger || objects.has("table:compact_queue") || objects.has("table:compact_groups")) {
        throw new Error("unsupported compact cutover schema");
      }
      return;
    }
    if (legacyTrigger || !compactTrigger || !/compact_queue/i.test(compactTrigger.sql)) {
      throw new Error("unsupported compact rollback trigger");
    }
    for (const [name, columns, key] of [
      ["compact_queue", ["created_at", "job_id", "model_set", "priority"],
        ["model_set", "priority", "created_at", "job_id"]],
      ["compact_groups", ["model", "model_set"], ["model", "model_set"]],
    ]) {
      const table = objects.get(`table:${name}`);
      if (!table || !/WITHOUT\s+ROWID/i.test(table.sql)) throw new Error("unsupported compact rollback schema");
      const info = [...sql.exec(`PRAGMA table_info(${name})`)];
      const names = info.map(row => row.name).sort();
      const primary = info.filter(row => row.pk > 0).sort((a, b) => a.pk - b.pk).map(row => row.name);
      if (JSON.stringify(names) !== JSON.stringify(columns) || JSON.stringify(primary) !== JSON.stringify(key)) {
        throw new Error("unsupported compact rollback schema");
      }
    }
  }

  /**
   * Switch every hot ledger to packed authority in the caller's ONE synchronous transaction, after
   * a drained global pause (>= 15 minutes old, >= 1 minute left): the compact model-set queue, the
   * provider ledger, and the packed routes, estimates, leases, usage and failure counters. Any
   * throw rolls the whole move back. This is the only way authority changes; it is reachable only
   * through the guarded operator RPC (packedCutover).
   */
  _stagePackedCutover(now, { maxJobs, maxModelRows, maxGroups, maxProviders, maxStateRows, reserveOtherWrites }) {
    if (!Number.isSafeInteger(maxProviders) || maxProviders < 1 || maxProviders >= Number.MAX_SAFE_INTEGER ||
        !Number.isSafeInteger(maxStateRows) || maxStateRows < 1) {
      throw new Error("invalid cutover limits");
    }
    const { sql, scheduler, pause, reserve, available } = this._compactMigrationContext(now, reserveOtherWrites);
    if (scheduler.compact_queue_active !== 0 || scheduler.packed_providers_active !== 0 ||
        scheduler.packed_state_active !== 0) {
      throw new Error("cutover requires legacy queue, provider and state authority");
    }
    this._assertCompactMigrationSchema(sql, false);
    this._assertProviderMigrationSchema(sql);
    const providers = [...sql.exec("SELECT * FROM providers LIMIT ?", maxProviders + 1)];
    if (providers.length > maxProviders) throw new Error("cutover provider limit exceeded");
    const packed = Object.create(null);
    for (const row of providers) {
      if (typeof row.provider !== "string" || !row.provider || Object.hasOwn(packed, row.provider) ||
          ["tpm_window_start", "tpm_reserved", "full_token_budget", "token_budget_updated_at"]
            .some(key => typeof row[key] !== "number" || !Number.isFinite(row[key]))) {
        throw new Error("invalid legacy provider ledger");
      }
      packed[row.provider] = row;
    }
    const serialized = JSON.stringify(packed);
    const providerBytes = byteLength(serialized);
    if (providerBytes > 128 * 1024) throw new Error("packed provider data exceeds safety limit");
    // Account for every existing scheduler field, including obsolete columns. Keep a substantial
    // margin below Cloudflare's row limit for SQLite record encoding and concurrent future growth.
    let schedulerBytes = 16 * Object.keys(scheduler).length;
    for (const [key, value] of Object.entries(scheduler)) {
      if (key === "packed_providers_json") schedulerBytes += providerBytes;
      else if (typeof value === "string") schedulerBytes += byteLength(value);
      else if (value instanceof ArrayBuffer) schedulerBytes += value.byteLength;
      else if (value !== null && typeof value !== "number") throw new Error("invalid scheduler value");
      else schedulerBytes += 8;
    }
    const statePlan = planPackedMigration(sql, { maxRows: maxStateRows, schedulerBytes, maxWrites: available });
    const plan = planCompactMigration(sql, { maxJobs, maxModelRows, maxGroups,
      maxWrites: available - statePlan.expectedWrites });
    this._assertMigrationPauseMargin(pause);
    buildCompactMigration(sql, plan);
    buildPackedMigration(sql, statePlan);
    sql.exec("DROP TRIGGER trg_jobs_priority_sync");
    this._assertMigrationPauseMargin(pause);
    this._stageSchedulerSet("compact_queue_active = 1, compact_group_cursor_json = NULL, " +
      "packed_providers_active = 1, packed_providers_json = ?", serialized);
    const activation = packedActivationSets(statePlan);
    this._stageSchedulerSet(activation.assignment, ...activation.params);
    this._txCutoverStaged = true;
    return { jobs: plan.jobs.length, groups: plan.groups.size, providers: providers.length,
      leases: statePlan.leases, state_rows: statePlan.counts,
      planned_queue_writes: plan.expectedWrites, planned_state_writes: statePlan.expectedWrites,
      provider_bytes: providerBytes, scheduler_bytes: schedulerBytes,
      reserved_inflight_writes: reserve, reserved_other_writes: reserveOtherWrites };
  }

  /** Reconstruct every legacy authority from the packed rows, in one transaction while paused. */
  _stagePackedRollback(now, { maxJobs, maxModelRows, maxGroups, maxProviders, maxStateRows, reserveOtherWrites }) {
    if (!Number.isSafeInteger(maxProviders) || maxProviders < 1 || maxProviders >= Number.MAX_SAFE_INTEGER ||
        !Number.isSafeInteger(maxStateRows) || maxStateRows < 1) {
      throw new Error("invalid cutover limits");
    }
    const { sql, scheduler, pause, reserve, available } = this._compactMigrationContext(now, reserveOtherWrites);
    if (scheduler.compact_queue_active !== 1 || scheduler.packed_providers_active !== 1 ||
        scheduler.packed_state_active !== 1) {
      throw new Error("rollback requires compact queue, packed provider and packed state authority");
    }
    this._assertCompactMigrationSchema(sql, true);
    const providerWriteMultiplier = this._assertProviderMigrationSchema(sql);
    if (typeof scheduler.packed_providers_json !== "string" ||
        byteLength(scheduler.packed_providers_json) > 128 * 1024) {
      throw new Error("invalid packed provider data size");
    }
    const packed = JSON.parse(scheduler.packed_providers_json);
    if (!packed || typeof packed !== "object" || Array.isArray(packed)) {
      throw new Error("invalid packed provider data");
    }
    const providers = Object.entries(packed);
    const oldProviders = [...sql.exec("SELECT provider FROM providers LIMIT ?", maxProviders + 1)];
    if (providers.length > maxProviders || oldProviders.length > maxProviders) {
      throw new Error("rollback provider limit exceeded");
    }
    for (const [provider, row] of providers) {
      if (!provider || !row || typeof row !== "object" || Array.isArray(row) || row.provider !== provider ||
          ["tpm_window_start", "tpm_reserved", "full_token_budget", "token_budget_updated_at"]
            .some(key => typeof row[key] !== "number" || !Number.isFinite(row[key]))) {
        throw new Error("invalid packed provider ledger");
      }
    }
    // WITHOUT ROWID's primary key is the table itself; every other index may add a write.
    const modelWriteMultiplier = 1 + [...sql.exec("PRAGMA index_list(job_models)")]
      .filter(index => index.origin !== "pk").length;
    const providerWrites = providerWriteMultiplier * (oldProviders.length + providers.length);
    const statePlan = planPackedRollback(sql, scheduler, { maxRows: maxStateRows,
      maxWrites: available - providerWrites });
    const modelBudget = Math.floor((available - providerWrites - statePlan.expectedWrites) / modelWriteMultiplier);
    if (modelBudget < 1) throw new Error("rollback write reserve unavailable");
    const plan = planCompactRollback(sql, {
      maxJobs, maxModelRows, maxGroups, maxWrites: modelBudget,
    });
    this._assertMigrationPauseMargin(pause);
    buildCompactRollback(sql, plan);
    buildPackedRollback(sql, statePlan);
    sql.exec("DELETE FROM providers");
    for (const [provider, row] of providers) {
      sql.exec(`INSERT INTO providers (provider, tpm_window_start, tpm_reserved, full_token_budget,
        token_budget_updated_at) VALUES (?, ?, ?, ?, ?)`, provider, row.tpm_window_start,
        row.tpm_reserved, row.full_token_budget, row.token_budget_updated_at);
    }
    sql.exec("DROP TRIGGER trg_compact_priority_sync");
    sql.exec("DROP TABLE compact_queue");
    sql.exec("DROP TABLE compact_groups");
    sql.exec(JOB_PRIORITY_SYNC_TRIGGER);
    this._assertMigrationPauseMargin(pause);
    this._stageSchedulerSet("compact_queue_active = 0, compact_group_cursor_json = NULL, " +
      "packed_providers_active = 0, packed_providers_json = '{}'");
    this._stageSchedulerSet(PACKED_ROLLBACK_SETS.assignment);
    this._txCutoverStaged = true;
    return { jobs: plan.jobs, old_model_rows: plan.oldRows, new_model_rows: plan.rows.length,
      providers: providers.length,
      planned_data_writes: plan.expectedWrites * modelWriteMultiplier + providerWrites + statePlan.expectedWrites,
      planned_state_writes: statePlan.expectedWrites,
      model_write_multiplier: modelWriteMultiplier, provider_write_multiplier: providerWriteMultiplier,
      reserved_inflight_writes: reserve, reserved_other_writes: reserveOtherWrites };
  }

  /**
   * Write `job`'s job_models rows under (model, job.priority, job.created_at, job.id). The caller
   * computes `models` with _modelsToIndex BEFORE writing the job row, and records
   * JSON.stringify(models) as jobs.queue_models in that same statement, so the list costs no
   * extra billed row and _unindexQueuedJob can later delete by primary key.
   */
  _indexQueuedJobModels(job, models) {
    const sql = this._getSql();
    if (this._compactQueueEnabled()) {
      indexCompactJob(sql, job, models);
      return;
    }
    // Preserve one sentinel for an unrouteable policy at INDEX time. It is never present in
    // model_routes_map, so claimDispatchWindow's per-model scan never reads it -- a job here is
    // invisible to every claim regardless of live route state, not merely paused, until
    // _reconcileUnroutableJobs (below) periodically re-checks it against the current catalog.
    for (const model of models) {
      sql.exec(
        `INSERT OR IGNORE INTO job_models (job_id, model, priority, created_at)
         VALUES (?, ?, ?, ?)`,
        job.id,
        model,
        job.priority,
        job.created_at
      );
    }
  }

  /**
   * Delete a queued job's job_models rows. `job` needs id, priority, created_at and queue_models.
   * Each delete is a primary-key seek; job_models has no job_id index to delete by.
   */
  _unindexQueuedJob(job) {
    const sql = this._getSql();
    if (this._compactQueueEnabled()) {
      unindexCompactJob(sql, job);
      return;
    }
    const models = parseQueueModels(job.queue_models);
    if (models === null) {
      // Queued before queue_models existed. LEGACY_JOB_MODELS_INDEX serves this until
      // _retireLegacyJobModelsIndex sees no such job queued; after that it is only reachable
      // through a direct Data Studio edit, and is correct (if a scan) either way.
      sql.exec("DELETE FROM job_models WHERE job_id = ?", job.id);
      return;
    }
    for (const model of models) {
      sql.exec(
        `DELETE FROM job_models
         WHERE model = ? AND priority = ? AND created_at = ? AND job_id = ?`,
        model,
        job.priority,
        job.created_at,
        job.id
      );
    }
  }

  /** Billed rows to reserve per admitted ingress write unit: more while the legacy job_id index
   * still adds an entry to every job_models insert (write_budget.js). */
  _rowsPerIngressWriteUnit() {
    return this._hasLegacyJobModelsIndex()
      ? ROWS_PER_INGRESS_WRITE_UNIT_LEGACY_INDEX
      : ROWS_PER_INGRESS_WRITE_UNIT;
  }

  _hasLegacyJobModelsIndex() {
    return [...this._getSql().exec(
      "SELECT 1 AS present FROM sqlite_master WHERE type = 'index' AND name = ?",
      LEGACY_JOB_MODELS_INDEX
    )].length > 0;
  }

  /**
   * Drop the pre-2026-10-07 (job_id, model) index once every queued job records its queue key.
   * Jobs leased or terminal at deploy carry no index rows, and every path that requeues one
   * records queue_models, so the set of legacy queued jobs only shrinks. Reads queued jobs by the
   * state index until it finds one; runs at schema init and with the hourly recount.
   */
  _retireLegacyJobModelsIndex() {
    if (!this._hasLegacyJobModelsIndex()) return false;
    const sql = this._getSql();
    const legacy = [...sql.exec(
      "SELECT id FROM jobs WHERE state = 'queued' AND queue_models IS NULL LIMIT 1"
    )];
    if (legacy.length > 0) return false;
    sql.exec(`DROP INDEX IF EXISTS ${LEGACY_JOB_MODELS_INDEX}`);
    console.info(JSON.stringify({ event: "legacy_job_models_index_retired" }));
    return true;
  }

  /** Every route configured for any of `job`'s allowed models, per the current catalog -- used
   * only to attribute a genuinely unroutable job's failure (every one of these rejected it via
   * routeFitsContext), never to select a route for dispatch. */
  _routesForUnroutableJob(job, dispatchLimits) {
    let policy;
    try {
      policy = typeof job.policy_json === "string" ? JSON.parse(job.policy_json) : job.policy_json;
    } catch {
      return [];
    }
    const routesByModel = dispatchLimits?.model_routes_map || {};
    const routeIds = new Set();
    for (const rawModel of modelsForJob(job, policy, dispatchLimits)) {
      if (typeof rawModel !== "string" || rawModel.trim() === "") continue;
      const canonical = canonicalModelName(rawModel.trim(), dispatchLimits);
      for (const routeId of routesByModel[canonical] || []) routeIds.add(routeId);
    }
    return [...routeIds];
  }

  /** Hash only configured identity and structural admission fields, independent of live ledger.
   * Runs before the SQL transaction; the same immutable catalog is used throughout the pass. */
  async _structuralCatalogDigest(catalog) {
    // Production's compiled import cannot change within this isolate. Overrides may mutate.
    if (catalog === DISPATCH_LIMITS && this._staticCatalogDigest) return this._staticCatalogDigest;
    const fields = ["provider", "account_id", "upstream_model", "free", "input_context_limit",
      "output_context_limit", "hard_input_ceiling", "hard_input_ceiling_tolerance", "input_token_ratio", "tpm"];
    const serialized = JSON.stringify({
      // Force one bounded reconciliation of old queue indexes after indexing semantics change.
      index_version: 3,
      aliases: Object.entries(catalog.model_aliases || {}).sort(([a], [b]) => a.localeCompare(b)),
      routing: Object.entries(catalog.model_routing || {}).sort(([a], [b]) => a.localeCompare(b))
        .map(([model, targets]) => [model, [...targets]]),
      models: Object.entries(catalog.model_routes_map || {}).sort(([a], [b]) => a.localeCompare(b))
        .map(([model, ids]) => [model, [...ids].sort()]),
      routes: Object.entries(catalog.routes_by_id || {}).sort(([a], [b]) => a.localeCompare(b))
        .map(([id, route]) => [id, fields.map(field => route[field] ?? null)]),
    });
    if (this._catalogDigestSource === serialized) {
      if (catalog === DISPATCH_LIMITS) this._staticCatalogDigest = this._catalogDigestValue;
      return this._catalogDigestValue;
    }
    const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(serialized));
    const digest = [...new Uint8Array(hash)].map(byte => byte.toString(16).padStart(2, "0")).join("");
    this._catalogDigestSource = serialized;
    this._catalogDigestValue = digest;
    if (catalog === DISPATCH_LIMITS) this._staticCatalogDigest = digest;
    return digest;
  }

  /**
   * The next queued job for one model in dispatch order, or null. The stranded-job probe needs to
   * see the queue of a model the capacity ranking dropped entirely, so it cannot reuse the claim's
   * candidate read; this costs one indexed row in whichever queue representation is in use.
   */
  _queuedHeadForModel(sql, model) {
    if (this._compactQueueEnabled()) {
      const [row] = readCompactCandidates(sql, model, 1);
      return row || null;
    }
    const [row] = [...sql.exec(
      `SELECT jobs.* FROM job_models JOIN jobs ON jobs.id = job_models.job_id
        WHERE job_models.model = ? AND jobs.state = 'queued'
        ORDER BY job_models.priority ASC, job_models.created_at ASC, job_models.job_id ASC
        LIMIT 1`,
      model
    )];
    return row || null;
  }

  /**
   * Retire queued jobs whose own lane no longer declares any of the models the job asks for.
   *
   * Ingress already rejects such a row (`_modelsOutsideLane`); one stamped before the lane dropped
   * its model stays queued forever because the model still has live catalog routes, so
   * `_reconcileUnroutableJobs` correctly leaves it alone while no claim may spend that lane's
   * budget on it. Failing it lets the producer rebuild the work under the lane's current models
   * (2026-11-30: 26 judge:sibling Gemma jobs, a model that lane dropped on 2026-11-13).
   *
   * Bounded three ways, because routine claim ticks must not pay for a queue scan: at most once an
   * hour; by the write budget it finds (`RETIREMENT_ROWS_PER_JOB` each), so near the row stop it
   * stops instead of spending capacity reserved for in-flight completions; and by a keyset page
   * over `(updated_at, id)` that advances past rows which stay queued -- an unordered or
   * fixed-prefix page would re-read the same rows forever and never reach the ones behind them.
   * The cursor resets when a page comes back short. The row is read whole
   * (`SELECT *`) because `modelsForJob` decides backup models from `attempts`/`schema_retry_count`
   * and excludes routes by size, so a projection would judge a job admission would dispatch.
   */
  _reconcileRetiredLaneModels(sql, now, digest, rowStop = this._enqueueRowStop()) {
    if (!this._maintenanceDue("retired_lane_at", now, 3_600_000)) return 0;
    const page = Math.min(RETIRED_LANE_SCAN_LIMIT, Math.max(0, Math.floor(
      (rowStop - this._readRowsWrittenToday()) / RETIREMENT_ROWS_PER_JOB
    )));
    if (page === 0) return 0;
    const reservations = this._ingressPurposeReservations();
    const dispatchLimits = this._dispatchLimits();
    const after = this._maintenanceState().retired_lane_cursor || null;
    const rows = [...sql.exec(
      `SELECT * FROM jobs WHERE state = 'queued'
        ${after ? "AND (updated_at, id) > (?, ?)" : ""}
        ORDER BY updated_at ASC, id ASC LIMIT ?`,
      ...(after ? [after.updated_at, after.id] : []),
      page
    )];
    const last = rows[rows.length - 1];
    this._saveMaintenance({ retired_lane_cursor: !last || rows.length < page
      ? null
      : { updated_at: last.updated_at, id: last.id } });
    let failed = 0;
    for (const job of rows) {
      // Decision-batch jobs are routed by claimDecisionBatch, not by a lane's model list, and
      // admission exempts them (_modelsOutsideLane). Retiring them here failed every queued Karpo
      // job within the hour, before the next karpo-tick could claim it (2026-12-07).
      if (karpoPolicyModel(jobPolicy(job))) continue;
      const declared = reservations?.[job.purpose];
      const declaredModels = [
        ...(Array.isArray(declared?.models) ? declared.models : []),
        ...(Array.isArray(declared?.backup_models) ? declared.backup_models : []),
      ].filter((model) => typeof model === "string" && model.trim() !== "");
      if (declaredModels.length === 0) continue;
      const allowed = new Set(
        declaredModels.map((model) => canonicalModelName(model.trim(), dispatchLimits))
      );
      const requested = modelsForJob(job, jobPolicy(job), dispatchLimits);
      if (requested.length === 0) continue;
      if (requested.some((model) => allowed.has(canonicalModelName(model, dispatchLimits)))) {
        continue;
      }
      // Read as 'queued' in this same transaction, so the transition is safe unconditionally.
      sql.exec(
        `UPDATE jobs SET state='failed', terminal_reason='retired_lane_model',
         terminal_catalog_digest=?, updated_at=? WHERE id=? AND state='queued'`,
        digest, now, job.id
      );
      this._unindexQueuedJob(job);
      failed += 1;
    }
    if (failed > 0) {
      console.warn(JSON.stringify({ event: "claim_failed_retired_lane_jobs", failed }));
    }
    return failed;
  }

  /**
   * Turn on (or complete) the backups of queued jobs whose primary routes are all down. Backups otherwise wait for
   * `backup_after_attempts` failed calls (routes.js backupModelsActive), and a job nothing can claim
   * never makes one, so it sat beside healthy backups until the dead provider returned (2026-12-26:
   * about 400 chapter-locator jobs). The job also takes its lane's current backup list, which may
   * name a model added after it was queued (and drops one the lane removed). Primaries stay allowed and are used again on recovery.
   * A paused route means wait, so a model with one is left alone. Bounded: every five minutes, one
   * keyset page per down model, and only what the row budget affords.
   */
  _activateBackupsForDownPrimaries(sql, now, claimLimits, rowStop = this._enqueueRowStop()) {
    if (!this._maintenanceDue("down_sweep_at", now, DOWN_PRIMARY_SWEEP_MS)) return 0;
    const catalog = this._dispatchLimits();
    const health = this._routeHealth();
    const isDown = (routeId) => {
      if ((health[routeId]?.rung || 0) >= DOWN_ROUTE_RUNG) return true;
      return this._routeGone(routeId, now);
    };
    const routesOf = (source, model) => source.model_routes_map?.[canonicalModelName(model, catalog)] || [];
    const downModel = (model) => {
      const routeIds = routesOf(catalog, model);
      const live = routeIds.filter((id) => Number(catalog.routes_by_id?.[id]?.rpd ?? 1) !== 0);
      return live.length > 0 && live.every(isDown) &&
        routesOf(claimLimits, model).length === routeIds.length;
    };
    const downModels = Object.keys(catalog.model_routes_map || {}).filter(downModel);
    const saved = this._maintenanceState();
    const cursors = new Map(
      Object.entries(saved.down_cursors || {}).filter(([model]) => downModels.includes(model))
    );
    // A model that goes down ends the longer wait: its queue has not been read.
    const downKey = downModels.join("\n");
    if (saved.down_idle?.key === downKey &&
        now - saved.down_idle.since < DOWN_PRIMARY_IDLE_SWEEP_MS) return 0;
    if (downModels.length === 0) return 0;
    const pass = saved.down_pass?.key === downKey
      ? { ...saved.down_pass, read: new Set(saved.down_pass.read) }
      : { key: downKey, read: new Set(), activated: false };
    const reservations = this._ingressPurposeReservations();
    // Earlier maintenance in this transaction may hold writes the total does not include yet.
    this._drainRowCount();
    let rowsLeft = rowStop - this._readRowsWrittenToday();
    const done = new Set();
    for (const downed of downModels) {
      if (rowsLeft <= BACKUP_ACTIVATION_BASE_ROWS) break;
      const after = cursors.get(downed) || null;
      const rows = this._queuedJobsForModel(sql, downed, DOWN_PRIMARY_SCAN_LIMIT, after);
      let last = null;
      for (const { jm_priority, jm_created_at, ...job } of rows) {
        if (rowsLeft <= BACKUP_ACTIVATION_BASE_ROWS) break;
        last = [jm_priority, jm_created_at, job.id];
        if (done.has(job.id)) continue;
        const policy = jobPolicy(job);
        const laneBackups = reservations?.[job.purpose]?.backup_models;
        if (!Array.isArray(laneBackups) || laneBackups.length === 0) continue;
        // Backups already on still miss a lane model the job's producer left out: large locator
        // packets named Kimi and Beam but not DeepSeek (2026-12-27).
        const named = new Set(
          [...(policy.allowed_models || []), ...(policy.backup_models || [])]
            .map((model) => canonicalModelName(model, catalog))
        );
        const missing = laneBackups.some((model) => !named.has(canonicalModelName(model, catalog)));
        if (backupModelsActive(job, policy) && !missing) continue;
        const primaries = modelsForJob(job, { ...policy, backup_models: [] }, catalog);
        if (primaries.length === 0 || !primaries.every(downModel)) continue;
        // Keep a backup the job already names while the lane still permits it.
        const permitted = new Set(
          [...(reservations[job.purpose].models || []), ...laneBackups]
            .map((model) => canonicalModelName(model, catalog))
        );
        const laneNames = new Set(laneBackups.map((model) => canonicalModelName(model, catalog)));
        const kept = (policy.backup_models || []).filter((model) => {
          const name = canonicalModelName(model, catalog);
          return permitted.has(name) && !laneNames.has(name);
        });
        const policyJson = JSON.stringify({
          ...policy,
          backup_models: [...laneBackups, ...kept],
          backup_after_attempts: policy.backup_after_attempts ??
            reservations[job.purpose].backup_after_attempts,
          primaries_down: true,
        });
        const models = this._modelsForQueuedJob({ ...job, policy_json: policyJson }, catalog);
        // Nothing to move to: every backup that fits is down or paused too.
        if (!models.some((model) => !downModel(model) && routesOf(claimLimits, model).length > 0)) {
          continue;
        }
        const oldCount = parseQueueModels(job.queue_models)?.length ??
          (policy.allowed_models?.length || 0) + (policy.backup_models?.length || 0) + 1;
        const cost = BACKUP_ACTIVATION_BASE_ROWS + 2 * oldCount + 2 * models.length;
        if (cost >= rowsLeft) {
          rowsLeft = 0;
          break;
        }
        this._unindexQueuedJob(job);
        sql.exec(
          "UPDATE jobs SET policy_json=?, queue_models=? WHERE id=? AND state='queued'",
          policyJson, JSON.stringify(models), job.id
        );
        this._indexQueuedJobModels(job, models);
        done.add(job.id);
        rowsLeft -= cost;
      }
      // Start over once the end of the queue is reached.
      if (!last || (rows.length < DOWN_PRIMARY_SCAN_LIMIT && last[2] === rows.at(-1).id)) {
        cursors.delete(downed);
        pass.read.add(downed);
      } else {
        cursors.set(downed, last);
      }
    }
    pass.activated ||= done.size > 0;
    const complete = downModels.every((model) => pass.read.has(model));
    this._saveMaintenance({
      down_cursors: Object.fromEntries(cursors),
      down_pass: complete ? null : { ...pass, read: [...pass.read] },
      down_idle: complete && !pass.activated ? { key: downKey, since: now } : null,
    });
    if (done.size > 0) {
      console.warn(JSON.stringify({
        event: "backups_activated_primaries_down", jobs: done.size, models: downModels,
      }));
    }
    return done.size;
  }

  /** Up to `limit` queued jobs indexed under `model`, after the (priority, created_at, id) key. */
  _queuedJobsForModel(sql, model, limit, after = null) {
    if (this._compactQueueEnabled()) return readCompactCandidates(sql, model, limit, after);
    return [...sql.exec(
      `SELECT jobs.*, job_models.priority AS jm_priority, job_models.created_at AS jm_created_at
       FROM job_models JOIN jobs ON jobs.id = job_models.job_id
       WHERE job_models.model = ? AND jobs.state = 'queued'
       ${after ? "AND (job_models.priority, job_models.created_at, job_models.job_id) > (?, ?, ?)" : ""}
       ORDER BY job_models.priority, job_models.created_at, job_models.job_id LIMIT ?`,
      model, ...(after || []), limit
    )];
  }

  /** One bounded rescue pass, including legacy model indexes, on first deploy/catalog change.
   * Between passes only the existing sentinel is checked, catching impossible new/requeued work.
   * The keyset and sentinel queries each read at most the existing per-tick ceiling. SQL cursors
   * are consumed synchronously; all mutations and progress ride on lifecycle accounting. */
  _reconcileUnroutableJobs(sql, now, dispatchLimits, digest, rowStop = this._enqueueRowStop()) {
    const limit = this._maxUnroutableReconcilePerTick();
    this._drainRowCount();
    const written = this._readRowsWrittenToday();
    if (limit <= 0 || written + 1 >= rowStop) return { reindexed: 0, failed: 0 };
    const [scheduler] = [...sql.exec(
      "SELECT catalog_digest, catalog_rescue_cursor, catalog_rescue_complete FROM scheduler WHERE id=1"
    )];
    const changed = scheduler.catalog_digest !== digest;
    const scanning = changed || !scheduler.catalog_rescue_complete;
    // Reuse the terminal-history index. A fixed upper key makes each pass finite while new
    // arrivals/requeues are indexed under the current catalog. Repair does not alter updated_at.
    let cursor = null;
    if (scanning && !changed && scheduler.catalog_rescue_cursor) {
      try {
        const parsed = JSON.parse(scheduler.catalog_rescue_cursor);
        const validKey = key => Array.isArray(key) && key.length === 2 &&
          Number.isSafeInteger(key[0]) && typeof key[1] === "string";
        if (validKey(parsed.after) && validKey(parsed.through)) cursor = parsed;
      } catch { /* A legacy/malformed cursor starts a fresh bounded pass. */ }
    }
    if (scanning && !cursor) {
      const [last] = [...sql.exec(
        `SELECT updated_at, id FROM jobs WHERE state='queued'
         ORDER BY updated_at DESC, id DESC LIMIT ?`, 1
      )];
      cursor = { after: [-1, ""], through: last ? [last.updated_at, last.id] : [-1, ""] };
    }
    const rows = scanning ? [...sql.exec(
      `SELECT * FROM jobs WHERE state='queued' AND (updated_at, id) > (?, ?)
       AND (updated_at, id) <= (?, ?) ORDER BY updated_at, id LIMIT ?`,
      ...cursor.after, ...cursor.through, limit
    )] : this._compactQueueEnabled() ? readCompactCandidates(sql, "__unroutable__", limit)
      .map(({ jm_priority, jm_created_at, ...job }) => job) : [...sql.exec(
      `SELECT jobs.* FROM job_models JOIN jobs ON jobs.id=job_models.job_id
       WHERE job_models.model='__unroutable__' AND jobs.state='queued'
       ORDER BY job_models.priority, job_models.created_at LIMIT ?`, limit
    )];
    const plans = rows.map(job => {
      const models = this._modelsForQueuedJob(job, dispatchLimits);
      const routes = this._routesForUnroutableJob(job, dispatchLimits);
      const oldModels = parseQueueModels(job.queue_models);
      const same = models.length > 0 && oldModels && JSON.stringify([...oldModels].sort()) ===
        JSON.stringify([...models].sort());
      // Reserve both index versions, job state/index writes and per-route failure cells. Legacy
      // indexes have at most one row per declared model plus the sentinel, served by job_id.
      const policy = jobPolicy(job);
      const oldCount = oldModels?.length ??
        ((policy.allowed_models?.length || 0) + (policy.backup_models?.length || 0) + 1);
      const writes = same ? 0 : 5 + 2 * oldCount + 2 * models.length + 2 * routes.length;
      return { job, models, routes, same, writes };
    });
    const worstWrites = 1 + plans.reduce((sum, plan) => sum + plan.writes, 0);
    if (written + worstWrites >= rowStop) return { reindexed: 0, failed: 0 };
    let reindexed = 0;
    let failed = 0;
    for (const { job, models, routes, same } of plans) {
      if (same) continue;
      this._unindexQueuedJob(job);
      if (models.length > 0) {
        sql.exec("UPDATE jobs SET queue_models=? WHERE id=?", JSON.stringify(models), job.id);
        this._indexQueuedJobModels(job, models);
        reindexed += 1;
      } else {
        sql.exec(
          `UPDATE jobs SET state='failed', terminal_reason=?, terminal_catalog_digest=?,
           updated_at=? WHERE id=? AND state='queued'`,
          timedOutOrInvalid(job) ? "split_required"
            : quotaExcludedRoutes(job).size > 0
              ? (job.purpose === "topic-tags:tagger"
                ? "tag_quota_recovery_exhausted" : "quota_recovery_exhausted")
            : routes.length ? "unadmissible" : "route_retired", digest, now, job.id
        );
        for (const routeId of routes) {
          this._recordRouteFailure(sql, now, routeId, "job_unroutable", null);
        }
        failed += 1;
      }
    }
    if (scanning) {
      const last = rows.at(-1);
      if (last) cursor.after = [last.updated_at, last.id];
      this._stageSchedulerSet(
        "catalog_digest=?, catalog_rescue_cursor=?, catalog_rescue_complete=?",
        digest, JSON.stringify(cursor), rows.length < limit ? 1 : 0
      );
    }
    return { reindexed, failed };
  }

  /**
   * Delete one bounded batch of aged-out per-day telemetry cells (attempt_usage, route_failures).
   * Bundles need no retention: a finished bundle leaves scheduler.active_bundles_json when its
   * last job settles, and an expired one when the next claim reaps its lease.
   *
   * Each delete is by primary key from a key list gathered by a LIMIT-ed primary-key prefix seek,
   * rather than `DELETE ... LIMIT` (which requires a SQLite compile-time option that is not
   * guaranteed to be enabled) or an unbounded delete.
   */
  _pruneTerminalRecords(now) {
    const sql = this._getSql();
    const attemptLimit = this._maxAttemptPrunePerTick();
    let attemptUsageDeleted = 0;
    let routeFailuresDeleted = 0;

    if (attemptLimit > 0) {
      const cutoff = now - this._attemptRetentionMs();
      const cutoffDay = new Date(cutoff).toISOString().slice(0, 10);
      const packed = this._packed();
      if (packed) {
        // Reading every shard costs a row each, and nothing ages out faster than a day: look at most
        // every ten minutes.
        if (!this._maintenanceDue("packed_prune_at", now, 600_000, { queuedOnly: false })) {
          return { attemptUsageDeleted, routeFailuresDeleted };
        }
        // Both counters are pruned against one shared budget, oldest day first within each shard.
        let remaining = attemptLimit;
        for (let index = 0; index < TELEMETRY_SHARDS && remaining > 0; index++) {
          const pruned = pruneShard(packed.shard(index), cutoffDay, remaining);
          const deleted = pruned.usage + pruned.failures;
          if (deleted === 0) continue;
          packed.markShardDirty(index);
          remaining -= deleted;
          attemptUsageDeleted += pruned.usage;
          routeFailuresDeleted += pruned.failures;
        }
        return { attemptUsageDeleted, routeFailuresDeleted };
      }
      // A handful of lane/route cells per day; a primary-key prefix seek by utc_day.
      const staleUsage = [...sql.exec(
        `SELECT utc_day, purpose, route_id FROM attempt_usage
         WHERE utc_day < ? ORDER BY utc_day ASC LIMIT ?`,
        cutoffDay,
        attemptLimit
      )];
      for (const row of staleUsage) {
        sql.exec(
          "DELETE FROM attempt_usage WHERE utc_day = ? AND purpose = ? AND route_id = ?",
          row.utc_day,
          row.purpose,
          row.route_id
        );
        attemptUsageDeleted += 1;
      }

      // review/45 §20.7: Prune route_failures older than ATTEMPT_RETENTION_DAYS using
      // the existing _maxAttemptPrunePerTick budget idiom.
      const staleFailures = [...sql.exec(
        `SELECT utc_day, route_id, failure_class FROM route_failures
         WHERE utc_day < ? ORDER BY utc_day ASC LIMIT ?`,
        cutoffDay,
        attemptLimit
      )];
      for (const row of staleFailures) {
        sql.exec(
          `DELETE FROM route_failures WHERE utc_day = ? AND route_id = ? AND failure_class = ?`,
          row.utc_day,
          row.route_id,
          row.failure_class
        );
        routeFailuresDeleted += 1;
      }
    }

    return { attemptUsageDeleted, routeFailuresDeleted };
  }

  _freshRouteLedger(catalogRoute, now) {
    const burst = burstTokenLimit(catalogRoute);
    return {
      rpm_window_start: 0,
      rpm_count: 0,
      rpd_window_start: 0,
      rpd_day_key: "",
      rpd_count: 0,
      tpd_used: 0,
      input_window_json: "[]",
      tpm_window_start: 0,
      tpm_reserved: 0,
      full_token_budget: burst,
      token_budget_updated_at: now,
      blocked_until: null,
      buffer_seconds: 0,
      buffer_updated_at: 0,
    };
  }

  /**
   * Whether this deployment actually holds the API key the route's account needs.
   *
   * A route whose secret is absent cannot possibly succeed, but it was still ranked and claimed:
   * `resolveProviderCredentials` then threw "missing secret X" inside the executor, which
   * `attemptProviderCall` caught as a generic `retryable_error`, so every job routed there churned
   * through its whole retry budget before failing -- and the operator surface said "retryable
   * error", never "that key is not set".
   *
   * DIAGNOSTIC ONLY -- deliberately NOT used to gate ranking. Gating dispatch on secret presence
   * would mean that if the DO's `env` ever failed to expose provider secrets the way this assumes,
   * every route in the catalog would silently drop out of the ranking with no blocked_until and no
   * error: the exact failure shape as the `rpd: null` coercion this same review had to fix, and
   * not worth re-creating for a convenience. `stats()` reports it so an operator can SEE which
   * accounts are unconfigured, and a missing secret still surfaces per-attempt via
   * resolveProviderCredentials -- it is now merely visible rather than silent.
   */
  _routeCredentialConfigured(catalogRoute, dispatchLimits) {
    const providerCfg = dispatchLimits?.providers?.[catalogRoute?.provider];
    const accounts = providerCfg?.accounts || [];
    if (accounts.length === 0) return true; // nothing declared to check against
    const account = catalogRoute?.account_id
      ? accounts.find((candidate) => candidate.id === catalogRoute.account_id)
      : accounts[0];
    const envName = account?.api_key_env;
    if (!envName) return false;
    return Boolean(this.env?.[envName]);
  }

  /**
   * The shared daily pool of a provider that declares one (provider `rpd`): `{ limit, used }`, or
   * null. `used` sums every route ledger's count for today, so it reflects each way a route's
   * daily count moves. `ledgerFor(catalogRoute)` returns a route's live ledger (a claim passes its
   * merged, in-progress ledgers so it sees its own earlier admissions).
   */
  _providerDailyPool(providerName, now, dispatchLimits, ledgerFor) {
    const providerCfg = dispatchLimits?.providers?.[providerName];
    const limit = providerDailyPoolLimit(providerCfg);
    if (limit === null) return null;
    const ledgers = Object.values(dispatchLimits?.routes_by_id || {})
      .filter((candidate) => candidate.provider === providerName)
      .map(ledgerFor);
    return { limit, used: providerDailyUsed(ledgers, now, providerCfg?.reset_timezone || "UTC") };
  }

  /**
   * The shared minute window of a provider that declares one (provider `rpm`), or null: each of
   * its routes' live RPM windows, which pacing.js sums against the provider limit. `ledgerFor` as
   * in `_providerDailyPool`.
   */
  _providerMinutePool(providerName, dispatchLimits, ledgerFor) {
    const providerCfg = dispatchLimits?.providers?.[providerName];
    const limit = Number(providerCfg?.rpm);
    if (!Number.isFinite(limit) || limit <= 0) return null;
    const windows = Object.values(dispatchLimits?.routes_by_id || {})
      .filter((candidate) => candidate.provider === providerName)
      .map(ledgerFor)
      .filter(Boolean)
      .map((ledger) => ({ start: ledger.rpm_window_start, count: ledger.rpm_count }));
    return { limit, windowMs: rpmWindowDurationMs(providerCfg), windows };
  }

  /** Remaining share (0..1) of each pooled provider's daily request pool, for ranking and stats. */
  _providerDailyFractions(ledgerRows, now, dispatchLimits) {
    const byRoute = new Map(ledgerRows.map((row) => [row.route_id, row]));
    const fractions = new Map();
    for (const providerName of Object.keys(dispatchLimits?.providers || {})) {
      const pool = this._providerDailyPool(providerName, now, dispatchLimits, (catalogRoute) =>
        byRoute.get(catalogRoute.route_id) || null
      );
      if (pool) fractions.set(providerName, Math.max(0, Math.min(1, (pool.limit - pool.used) / pool.limit)));
    }
    return fractions;
  }

  _capacityFraction(route, now, windowSeconds, providerDailyFraction = 1) {
    if (Number(route.blocked_until) > now) return 0;
    // Decayed, not stored: a stored buffer never expires on its own, and the only code that
    // cleared it required a success this very check makes unreachable (see effectiveBufferSeconds).
    if (effectiveBufferSeconds(route, now) * 1000 >= windowSeconds * 1000) return 0;

    const windowFraction = (limit, windowStart, count, durationMs) => {
      // `limit === null` means the route declares no limit on this axis -- unlimited, full score.
      // It is NOT the same as an explicit 0. See configuredLimit() on why these must not be
      // collapsed by Number().
      if (limit === null) return 1;
      // rpd: 0 is the repository's explicit "paused/exhausted" convention, not an unlimited
      // route. Other absent limits do not constrain this coarse, route-ranking score.
      if (limit === 0) return 0;
      if (!Number.isFinite(limit) || limit < 0) return 1;
      if (!Number.isFinite(windowStart) || now - windowStart >= durationMs) return 1;
      return Math.max(0, Math.min(1, (limit - Math.max(0, count || 0)) / limit));
    };

    const rpmFraction = windowFraction(
      configuredLimit(route.rpm),
      route.rpm_window_start,
      route.rpm_count,
      rpmWindowDurationMs(route)
    );
    // rpd is keyed on the provider's calendar day: a stale key means the provider already reset,
    // so the route is at full daily capacity regardless of how recently we last used it.
    const rpdLimit = configuredLimit(route.rpd);
    let rpdFraction;
    if (rpdLimit === null) rpdFraction = 1; // no daily limit declared -- unlimited on this axis
    else if (rpdLimit === 0) rpdFraction = 0; // repository convention: paused/exhausted
    else if (!Number.isFinite(rpdLimit) || rpdLimit < 0) rpdFraction = 1;
    else if (route.rpd_day_key !== zonedDateKey(now, routeResetTimezone(route))) rpdFraction = 1;
    else
      rpdFraction = Math.max(
        0,
        Math.min(1, (rpdLimit - Math.max(0, route.rpd_count || 0)) / rpdLimit)
      );
    const tpm = Number(route.tpm);
    const burst = burstTokenLimit(route);
    const tokenFraction =
      Number.isFinite(tpm) && tpm > 0 && burst > 0
        ? Math.max(0, Math.min(1, availableTokenCredit(route, now) / burst))
        : 1;
    const tpd = Number(route.tpd);
    const tpdFraction = tpd > 0 ? Math.max(0, (tpd - dailyTokenDebt(route, now)) / tpd) : 1;
    return Math.min(rpmFraction, rpdFraction, tokenFraction, tpdFraction, providerDailyFraction);
  }

  /** Read the small route ledger once, rank model pools by their aggregate free fraction, and
   * retain a route-level score for preferring the best account inside the chosen model. */
  _rankModelsByCapacity(now, windowSeconds, dispatchLimits) {
    const ledgers = this._packed()
      ? new Map(this._routeRows().map(row => [row.route_id, row]))
      : readRouteLedgers(this._getSql());
    const catalog = dispatchLimits?.routes_by_id || {};
    const poolFractions = this._providerDailyFractions([...ledgers.values()], now, dispatchLimits);
    return Object.entries(dispatchLimits?.model_routes_map || {})
      .map(([model, routeIds]) => {
        const routes = routeIds
          .map((routeId) => {
            const catalogRoute = catalog[routeId];
            if (!catalogRoute) return null;
            const route = {
              ...catalogRoute,
              ...(ledgers.get(routeId) || this._freshRouteLedger(catalogRoute, now)),
              route_id: routeId,
              model,
              // Daily quotas roll on the provider's clock; the pure pacing helpers only see the
              // route object, so carry the provider's reset timezone onto it.
              reset_timezone:
                dispatchLimits?.providers?.[catalogRoute.provider]?.reset_timezone || "UTC",
            };
            return {
              route,
              score: this._capacityFraction(
                route,
                now,
                windowSeconds,
                poolFractions.get(catalogRoute.provider) ?? 1
              ),
            };
          })
          .filter(Boolean)
          .sort(
            (left, right) =>
              right.score - left.score || left.route.route_id.localeCompare(right.route.route_id)
          );
        // Daily request capacity is the common unit across providers. Weighting avoids a tiny
        // fallback account counting as much as a high-volume primary account; a paused rpd: 0
        // route has no configured capacity weight at all, while a 402-blocked normal route keeps
        // its weight and therefore correctly pulls the model's available percentage down.
        //
        // `configuredLimit`, not `Number()` (CodeRabbit, 2026-09-13): `Number(null) === 0`, so a
        // route with no rpd configured -- unlimited on that axis, per _capacityFraction's own
        // treatment of the same field -- was silently weighted zero here instead. Any model whose
        // every route declares no rpd (several NVIDIA/DeepSeek/zai routes have neither rpd nor
        // rpm; deepseek/deepseek-v4-pro and moonshotai/kimi-k3 are two full examples) got
        // `totalWeight === 0`, forcing `score` to the hardcoded 0 branch below and dropping the
        // model out of ranking entirely via the `score > 0` filter -- not merely under-weighted,
        // but invisible to dispatch no matter how available its routes actually were.
        const routeWeight = (route) => {
          const rpd = configuredLimit(route.rpd);
          if (rpd !== null) return Math.max(0, rpd);
          const rpm = configuredLimit(route.rpm);
          if (rpm !== null) return Math.max(0, rpm) * 1440;
          const tpm = configuredLimit(route.tpm);
          if (tpm !== null) return Math.max(0, tpm) * 1440;
          // No rate signal on any axis (11 routes today: several NVIDIA/OpenRouter/zai paid
          // legs). Present but minimal rather than a fabricated "big" number this project has
          // already had to revert once this session for asserting an unmeasured capacity.
          return 1;
        };
        const totalWeight = routes.reduce((sum, entry) => sum + routeWeight(entry.route), 0);
        const score =
          totalWeight === 0
            ? 0
            : routes.reduce((sum, entry) => sum + entry.score * routeWeight(entry.route), 0) /
              totalWeight;
        return {
          model,
          score,
          routeScores: new Map(routes.map((entry) => [entry.route.route_id, entry.score])),
        };
      })
      .filter((entry) => entry.score > 0)
      .sort((left, right) => right.score - left.score || left.model.localeCompare(right.model));
  }

  /**
   * Calls the dispatcher could hold right now: every route the ranking scores above zero (not
   * paused, cooling, blocked or out of quota) contributes its concurrency -- or, unlimited, what
   * the active bundles could place on it -- capped per provider and by MAX_IN_FLIGHT_LLM_CALLS.
   * A half-open laddered route counts one. A ceiling before per-job size fit and `yields_to`.
   */
  _admissibleCalls(modelPlans, dispatchLimits, routeHealth, now, limits) {
    const byProvider = new Map();
    const seen = new Set();
    for (const plan of modelPlans) {
      for (const [routeId, score] of plan.routeScores) {
        if (!(score > 0) || seen.has(routeId)) continue;
        seen.add(routeId);
        const route = dispatchLimits?.routes_by_id?.[routeId];
        if (!route) continue;
        const concurrency = Number(route.concurrency);
        const halfOpen = Number(routeHealth?.[routeId]?.rung) > 0;
        const cap = halfOpen ? 1 : Number.isFinite(concurrency) && concurrency > 0
          ? concurrency
          : limits.maxActiveBundles *
            (route.max_jobs_per_bundle || limits.maxJobsPerRoutePerBundle);
        const key = route.provider || `route:${routeId}`;
        byProvider.set(key, (byProvider.get(key) || 0) + cap);
      }
    }
    let total = 0;
    for (const [provider, sum] of byProvider) {
      const providerConcurrency = Number(
        dispatchLimits?.providers?.[provider]?.concurrency ??
          Object.values(dispatchLimits?.routes_by_id || {})
            .find(route => route.provider === provider)?.provider_concurrency
      );
      total += Number.isFinite(providerConcurrency) && providerConcurrency > 0
        ? Math.min(sum, providerConcurrency) : sum;
    }
    return Math.min(limits.maxInFlightCalls, total);
  }

  /**
   * Advance a route's ledger forward to account for one newly-admitted reservation taking effect
   * at `notBeforeAt`, mirroring pacing.js's earliestSafeStart read-side logic on the write side.
   * Returns the updated merged route object so the caller's in-memory lane-sequencing state (and
   * its ledger cache) stays consistent. Pure: the caller persists the final ledger once per claim
   * with _writeRouteLedger -- a bundle that admits several jobs on one route used to rewrite the
   * same routes row once per job (one billed row each).
   */
  _applyProvisionalReservation(mergedRoute, reservation, notBeforeAt, lease = null) {
    const tpm = Number(mergedRoute.tpm) || 0;

    let rpmWindowStart = mergedRoute.rpm_window_start;
    let rpmCount = mergedRoute.rpm_count;
    if (
      !Number.isFinite(rpmWindowStart) ||
      notBeforeAt - rpmWindowStart >= rpmWindowDurationMs(mergedRoute)
    ) {
      rpmWindowStart = notBeforeAt;
      rpmCount = 1;
    } else {
      rpmCount += 1;
    }

    // Daily quotas roll on the provider's own calendar day, not 24h after our first request.
    // Anchoring on first use held a route exhausted well past the provider's actual reset --
    // ~14 hours for Gemini's midnight-America/Los_Angeles rollover -- and because an exhausted
    // route scores 0 in _capacityFraction, its whole model drops out of the ranking.
    const rpdDayKey = zonedDateKey(notBeforeAt, routeResetTimezone(mergedRoute));
    let rpdWindowStart = mergedRoute.rpd_window_start;
    let rpdCount = mergedRoute.rpd_count;
    if (mergedRoute.rpd_day_key !== rpdDayKey) {
      rpdWindowStart = notBeforeAt;
      rpdCount = 1;
    } else {
      rpdCount += 1;
    }

    const mode = quotaAccountingMode(mergedRoute);
    // Legacy inert counters retained for stats compatibility; admission uses the unified ledger.
    let tpmWindowStart = mergedRoute.tpm_window_start;
    let tpmReserved = mergedRoute.tpm_reserved;
    if (tpm > 0 && reservation <= tpm) {
      if (!Number.isFinite(tpmWindowStart) || notBeforeAt - tpmWindowStart >= tpmWindowSpanMs(mergedRoute)) {
        tpmWindowStart = notBeforeAt;
        tpmReserved = reservation;
      } else {
        tpmReserved += reservation;
      }
    }

    let fullTokenBudget = mergedRoute.full_token_budget;
    let tokenBudgetUpdatedAt = mergedRoute.token_budget_updated_at;
    if (tpm > 0) {
      const availableAt = availableTokenCredit(mergedRoute, notBeforeAt);
      fullTokenBudget = Math.max(0, availableAt - reservation);
      tokenBudgetUpdatedAt = notBeforeAt;
    }

    const provisionalReservation = (mergedRoute.provisional_reservation || 0) + reservation;
    const inputWindowJson = mode === "rolling"
      ? JSON.stringify([
          ...inputWindow(mergedRoute).filter((e) => e.at > notBeforeAt - tpmWindowSpanMs(mergedRoute)),
          { at: notBeforeAt, tokens: reservation,
            ...(lease ? { lease_token: lease.token, scheduled_at: notBeforeAt } : {}) },
        ])
      : "[]";

    return {
      ...mergedRoute,
      rpm_window_start: rpmWindowStart,
      rpm_count: rpmCount,
      rpd_window_start: rpdWindowStart,
      rpd_day_key: rpdDayKey,
      rpd_count: rpdCount,
      tpd_used: Number(mergedRoute.tpd) > 0
        ? dailyTokenDebt(mergedRoute, notBeforeAt) + reservation : 0,
      tpd_updated_at: notBeforeAt,
      input_window_json: inputWindowJson,
      tpm_window_start: tpmWindowStart,
      tpm_reserved: tpmReserved,
      full_token_budget: fullTokenBudget,
      token_budget_updated_at: tokenBudgetUpdatedAt,
      provisional_reservation: provisionalReservation,
    };
  }

  /** Persist a route's claim-side ledger (the fields _applyProvisionalReservation advances). */
  _writeRouteLedger(route) {
    const packed = this._packed();
    if (packed) {
      const row = packed.routes[route.route_id];
      if (!row) return;
      for (const column of CLAIM_ROUTE_COLUMNS) row[column] = route[column];
      packed.markDirty("routes");
      return;
    }
    writeRouteClaim(this._getSql(), route);
  }

  /** Persist a provider's shared token ledger (the fields _applyProviderProvisionalReservation
   * advances). */
  _writeProviderLedger(providerLedger) {
    const packed = this._providerPackedStateForTransaction();
    if (packed) {
      if (!Object.hasOwn(packed, providerLedger.provider)) throw new Error("missing packed provider ledger");
      if (["tpm_window_start", "tpm_reserved", "full_token_budget", "token_budget_updated_at"]
        .some(key => typeof providerLedger[key] !== "number" || !Number.isFinite(providerLedger[key]))) {
        throw new Error("invalid packed provider ledger");
      }
      packed[providerLedger.provider] = { ...providerLedger };
      this._txPackedProvidersDirty = true;
      return;
    }
    this._getSql().exec(
      `UPDATE providers SET
        tpm_window_start=?, tpm_reserved=?, full_token_budget=?, token_budget_updated_at=?
       WHERE provider=?`,
      providerLedger.tpm_window_start,
      providerLedger.tpm_reserved,
      providerLedger.full_token_budget,
      providerLedger.token_budget_updated_at,
      providerLedger.provider
    );
  }

  /** Advance a provider's shared token ledger forward to account for an admitted reservation.
   * Pure, like _applyProvisionalReservation: persisted once per claim by _writeProviderLedger. */
  _applyProviderProvisionalReservation(providerLedger, providerCfg, reservation, notBeforeAt) {
    const tpm = Number(providerCfg?.tpm) || 0;
    if (tpm <= 0) return providerLedger;

    let tpmWindowStart = providerLedger.tpm_window_start;
    let tpmReserved = providerLedger.tpm_reserved;
    if (reservation <= tpm) {
      if (!Number.isFinite(tpmWindowStart) || notBeforeAt - tpmWindowStart >= 60_000) {
        tpmWindowStart = notBeforeAt;
        tpmReserved = reservation;
      } else {
        tpmReserved += reservation;
      }
    }

    let fullTokenBudget = providerLedger.full_token_budget;
    let tokenBudgetUpdatedAt = providerLedger.token_budget_updated_at;
    const elapsedMs = Math.max(0, notBeforeAt - (tokenBudgetUpdatedAt || 0));
    const refilled = Math.min(
      tpm * FULL_TOKEN_BUDGET_WINDOWS,
      (fullTokenBudget || 0) + (elapsedMs * tpm) / 60_000
    );
    fullTokenBudget = Math.max(0, refilled - reservation);
    tokenBudgetUpdatedAt = notBeforeAt;

    return {
      ...providerLedger,
      tpm_window_start: tpmWindowStart,
      tpm_reserved: tpmReserved,
      full_token_budget: fullTokenBudget,
      token_budget_updated_at: tokenBudgetUpdatedAt,
    };
  }

  /** Whether this packet alone takes most of a Gemini route's per-minute input token quota. */
  _nearlyFillsTokenQuota(job, routeId, model, catalog) {
    const route = routeFromCatalog(routeId, catalog, model);
    const tpm = Number(route?.tpm);
    if (route?.provider !== "gemini" || !(tpm > 0)) return false;
    const { countedTokens, inputRatio } = this._jobCalibration(route, job);
    const tokens = countedTokens ?? scaledInputTokens(job.input_token_estimate || 0, inputRatio);
    return tokens >= LARGE_PACKET_TPM_SHARE * tpm;
  }

  /** `_calibration` for one job: its producer-counted tokens for this route's model, when it
   * sent them, replace both learned input ratios (they are estimates of that same number). */
  _jobCalibration(route, job, cache = null) {
    const calibration = this._calibration(route, job.prompt_family, cache);
    const limits = this._dispatchLimits();
    if (this._tokenCountAdmissionEnabled()) {
      const rawCountedTokens = countedInputTokens(job, route, limits);
      // Gate on: a counted size replaces the ratio entirely (review/69 section 3.2). The learned
      // tokenizer offset is added ONCE here for every size gate, reservation and refusal; the raw
      // producer count stays unchanged.
      if (rawCountedTokens != null) {
        const model = canonicalModelName(this._modelForRoute(route.route_id), limits);
        const offsetKey = `offset:${model}`;
        let tokenizerOffset = cache?.get(offsetKey);
        if (tokenizerOffset === undefined) {
          tokenizerOffset = this._tokenizerOffsetForModel(model);
          cache?.set(offsetKey, tokenizerOffset);
        }
        return {
          ...calibration,
          rawCountedTokens,
          countedTokens: rawCountedTokens + tokenizerOffset,
          tokenizerOffset,
          tokenCountAdmission: true,
        };
      }
      return { ...calibration, rawCountedTokens: null, countedTokens: null,
        tokenizerOffset: 0, tokenCountAdmission: false };
    }
    const ratio = countedInputRatio(job, route, limits);
    return ratio == null ? calibration : { ...calibration, inputRatio: ratio, admitRatio: ratio };
  }

  _tokenizerOffsetKey(model) {
    return `tokenizer-offset:${model}`;
  }

  /** Learned high-water positive tokenizer under-count for one canonical model, in provider tokens. */
  _tokenizerOffsetForModel(model, now = Date.now()) {
    if (!model) return 0;
    const row = this._estimateRow(this._tokenizerOffsetKey(model));
    return tokenizerOffsetFor(row?.recent_observed_summary, now);
  }

  /** Record a verified provider prompt-token excess over the raw tokenizer count. */
  _recordTokenizerOffset(model, delta, now = Date.now()) {
    if (!model || delta > MAX_TOKENIZER_OFFSET) return;
    const key = this._tokenizerOffsetKey(model);
    const existing = this._estimateRow(key);
    if (!existing) {
      const summary = recordTokenizerOffsetSample(null, delta, now);
      this._insertEstimate(key, 0, parseTokenizerOffsetSummary(summary).length, summary, now);
      return;
    }
    const current = tokenizerOffsetFor(existing.recent_observed_summary, now);
    if (delta <= current && parseTokenizerOffsetSummary(existing.recent_observed_summary).length) {
      return;
    }
    const summary = recordTokenizerOffsetSample(existing.recent_observed_summary, delta, now);
    const samples = parseTokenizerOffsetSummary(summary).length;
    this._updateEstimate(key, { sampleCount: samples, summary, now });
  }

  /**
   * Learn a positive tokenizer offset from verified provider evidence only. Success uses
   * `usage.prompt_tokens`; a size failure uses the provider-reported input/requested count, or
   * the lower bound `limit + 1 - counted` when only the limit is reported. Never guesses.
   */
  _learnTokenizerOffset(job, result, catalogRoute, now) {
    if (!catalogRoute || !job?.lease_route_id) return;
    const limits = this._dispatchLimits();
    const route = { ...catalogRoute, route_id: job.lease_route_id };
    const rawCount = countedInputTokens(job, route, limits);
    if (!(rawCount > 0)) return;
    const model = canonicalModelName(this._modelForRoute(job.lease_route_id), limits);
    if (!model) return;
    let reported = null;
    if (result.outcome === "success") {
      const observed = Number(result.observed_input_tokens);
      if (result.observed_input_tokens != null && Number.isFinite(observed) && observed > 0) {
        reported = Math.round(observed);
      }
    } else {
      const requested =
        result.provider_reported_input_tokens ?? result.requested_input_tokens ??
        result.reported_input_tokens;
      if (requested != null && Number.isFinite(Number(requested)) && Number(requested) > 0) {
        reported = Math.round(Number(requested));
      } else {
        const limit =
          result.limit_input_tokens ?? result.limit_tokens ?? result.provider_limit_tokens;
        if (limit != null && Number.isFinite(Number(limit)) && Number(limit) > 0) {
          reported = Math.round(Number(limit)) + 1;
        }
      }
    }
    if (reported == null) return;
    const delta = reported - rawCount;
    if (delta > 0) this._recordTokenizerOffset(model, delta, now);
  }

  /** Calibrated input ratio and output forecast for one route/model/prompt family (see
   * calibration.js). `cache` is an optional per-claim Map so a claim that weighs the same route
   * for several jobs of one family reads its estimates row once. */
  _calibration(route, promptFamily, cache = null) {
    // Pooled by (tokenizer family, prompt family), exactly as _calibrateEstimate writes it: every
    // route serving a model shares one tokenizer, so its observations are pooled instead of split
    // across routes (review/55 piece 1). The tokenizer family is the route's `tokenizer_family` if
    // the catalog names one, else the route's PRIMARY model. Until the pooled ring has the
    // percentile gate's worth of samples, the route's older per-route ring is used if it has more.
    const model = this._modelForRoute(route.route_id);
    const key = this._estimatesKey(route, model, promptFamily);
    const cacheKey = `${key}|${route.route_id}`;
    if (cache?.has(cacheKey)) return cache.get(cacheKey);
    let summary = parseCalibrationSummary(this._estimateRow(key)?.recent_observed_summary);
    if (summary.r.length < CALIBRATION_FULL_SAMPLES) {
      const legacy = this._estimateRow(`${route.route_id}:${model}:${promptFamily}`);
      const older = parseCalibrationSummary(legacy?.recent_observed_summary);
      if (older.r.length > summary.r.length) summary = older;
    }
    let result = calibrationFor(route, summary);
    if (admitsOnEstimate(route, this._dispatchLimits())) {
      result = { ...result, inputRatio: 1, admitRatio: 1, packRatio: 1 };
    }
    cache?.set(cacheKey, result);
    return result;
  }

  /** The `estimates` key a route's observations for a prompt family are pooled under. */
  _estimatesKey(route, model, promptFamily) {
    const tokenizer = String(route?.tokenizer_family || model || route?.route_id || "");
    return `pool:${tokenizer}:${promptFamily}`;
  }

  /**
   * Read-only producer preflight (`GET /v2/calibration`): the input ratio the claim will use for
   * this route and prompt family, so a producer can size jobs to the Worker's own ceiling check.
   * One estimates row read; writes nothing. Null for a route the catalog does not know.
   */
  /**
   * Read-only producer preflight for PACKING (`GET /v2/calibration?model=`): the largest chars/4
   * input estimate a packet may carry and still be admissible on the SMALLEST free route of the
   * model, from each route's tightest size limit (configured ceiling, learned refusal, context
   * window) over its p95 packing ratio. Null `pack_ceiling_input_estimate` when no route states a
   * limit. Selects only (no ledger row is created for a route that has none).
   */
  async packingCeiling(model, promptFamily, outputBudget = 0) {
    const limits = this._dispatchLimits();
    const canonical = canonicalModelName(String(model || ""), limits);
    const routeIds = limits?.model_routes_map?.[canonical];
    if (!Array.isArray(routeIds) || routeIds.length === 0) return null;
    const sql = this._getSql();
    const now = Date.now();
    const family = String(promptFamily || "");
    const output = Number.isFinite(Number(outputBudget)) && Number(outputBudget) > 0
      ? Math.round(Number(outputBudget)) : 0;
    const routes = [];
    const countedAdmission = this._tokenCountAdmissionEnabled();
    const feedback = String(canonical).startsWith("google/gemma-4-")
      ? gemmaPackingStatus(this._estimateRow(`gemma-size:${canonical}:${family}`)?.recent_observed_summary)
      : null;
    let ceiling = null;
    let tokenCeiling = null;
    for (const routeId of routeIds) {
      const stored = limits.routes_by_id?.[routeId];
      // Only an explicit zero daily quota pauses a route; null means unspecified (unlimited).
      if (!stored || !stored.free || (stored.rpd != null && Number(stored.rpd) === 0)) continue;
      const { route, calibration, limit: normalLimit } = this._packingRouteLimit(
        routeId, canonical, family, now, output
      );
      let limit = normalLimit;
      if (stored.provider === "gemini" && feedback?.input_estimate_target != null) {
        limit = limit == null ? feedback.input_estimate_target
          : Math.min(limit, feedback.input_estimate_target);
      }
      const rawCap = effectivePromptCap(route, now);
      const tokenLimit = packingInputLimit(route, 1, now,
        countedAdmission ? effectiveTokenPromptCap(route, now) || null : null,
        output);
      routes.push({
        route_id: routeId,
        model: canonical,
        pack_ratio: calibration.packRatio,
        input_estimate_limit: limit,
        // The same limit in the provider's tokens, for a producer that counts with the model's
        // tokenizer. `raw_estimate_cap` is a learned cap on the chars/4 estimate, if any.
        token_limit: tokenLimit,
        token_cap: countedAdmission ? (effectiveTokenPromptCap(route, now) || null) : null,
        raw_estimate_cap: rawCap > 0 ? rawCap : null,
        input_context_limit: Number(route.input_context_limit) || null,
        output_context_limit: Number(route.output_context_limit) || null,
        // The route's daily request allowance (null = none stated), so a producer can mix packet
        // sizes in proportion to the calls available at each size.
        daily_requests: configuredLimit(stored.rpd) ??
          (configuredLimit(stored.rpm) !== null ? configuredLimit(stored.rpm) * 1440 : null),
      });
      if (limit != null) ceiling = ceiling == null ? limit : Math.min(ceiling, limit);
      if (tokenLimit != null) {
        tokenCeiling = tokenCeiling == null ? tokenLimit : Math.min(tokenCeiling, tokenLimit);
      }
    }
    return {
      model: canonical,
      prompt_family: family,
      output_budget: output,
      counted_admission: countedAdmission,
      pack_ceiling_input_estimate: ceiling,
      pack_ceiling_token_limit: tokenCeiling,
      tokenizer_offset: this._tokenizerOffsetForModel(canonical, now),
      ...(feedback ? { size_feedback: feedback } : {}),
      routes,
    };
  }

  _packingRouteLimit(routeId, model, family, now, outputBudget = 0) {
    const stored = this._dispatchLimits().routes_by_id[routeId];
    const full = this._routeRow(routeId) || {};
    const row = {
      input_accepted_max: full.input_accepted_max, input_accepted_at: full.input_accepted_at,
      input_rejected_min: full.input_rejected_min, input_rejected_at: full.input_rejected_at,
      prompt_cap_estimate: full.prompt_cap_estimate, prompt_cap_at: full.prompt_cap_at,
      prompt_cap_tokens: full.prompt_cap_tokens, prompt_cap_tokens_at: full.prompt_cap_tokens_at,
    };
    const route = { ...stored, ...row, route_id: routeId, model };
    const calibration = this._calibration(route, family);
    let limit = packingInputLimit(route, calibration.packRatio, now, null, outputBudget);
    const promptCap = effectivePromptCap(route, now);
    if (promptCap > 0) limit = limit == null ? promptCap : Math.min(limit, promptCap);
    return { route, calibration, limit };
  }

  async calibrationStatus(routeId, promptFamily) {
    const stored = this._dispatchLimits()?.routes_by_id?.[routeId];
    if (!stored) return null;
    const model = this._modelForRoute(routeId);
    const route = { ...stored, route_id: routeId, model };
    const effective = this._calibration(route, String(promptFamily || ""));
    return {
      route_id: routeId,
      model,
      prompt_family: String(promptFamily || ""),
      input_ratio_prior: routeInputTokenRatio(route),
      input_ratio_p95: effective.inputRatioP95,
      input_ratio_samples: effective.inputRatioSamples,
      input_ratio_effective: effective.inputRatio,
      input_ratio_admit: effective.admitRatio,
      input_ratio_pack: effective.packRatio,
      tokenizer_offset: this._tokenizerOffsetForModel(
        canonicalModelName(model, this._dispatchLimits())
      ),
      hard_input_ceiling: Number(route.hard_input_ceiling) || null,
      hard_input_ceiling_tolerance: Number(route.hard_input_ceiling_tolerance) || 0,
    };
  }

  /**
   * The claim section of stats() and detailedStats(): the persisted outcome plus this instance's
   * not-yet-persisted idle repeats (EMPTY_CLAIM_REFRESH_MS), so both responses agree. last_at is
   * the latest claim this instance saw, persisted or not.
   */
  _claimSnapshot(scheduler, now) {
    const reasonCounts = parseJsonObject(scheduler.claim_reason_counts_json);
    const pending = this._pendingEmptyClaimsFor(scheduler.utc_day);
    for (const [reason, count] of Object.entries(pending?.reasons || {})) {
      reasonCounts[reason] = (Number(reasonCounts[reason]) || 0) + count;
    }
    return {
      // P5: idle claim outcomes and recovery checks are sampled, not exact -- persisted on a
      // reason change, any claim or work, or every EMPTY_CLAIM_REFRESH_MS. Nothing in admission
      // reads these fields; they are diagnostics, and after an eviction they may lag.
      sampled: true,
      idle_refresh_ms: EMPTY_CLAIM_REFRESH_MS,
      last_at: Math.max(Number(scheduler.last_claim_at) || 0, Number(pending?.last_at) || 0) || null,
      last_result: scheduler.last_claim_result || null,
      last_reason: scheduler.last_claim_reason || null,
      empty_count_today: (Number(scheduler.claim_empty_count_today) || 0) + (pending?.empty || 0),
      reason_counts_today: reasonCounts,
      // Why the last empty claim found nothing to dispatch: rejection counts, and for the routes
      // that refused on capacity, the limit that did it and how long its start was pushed out.
      last_empty_diagnostics: this._schedulableDiagnostics(
        parseJsonObject(scheduler.last_empty_claim_diagnostics_json), now
      ),
    };
  }

  /**
   * A stored claim diagnostics object limited to what can be scheduled now. The persisted copy is
   * written by the claim that last came up empty (or claimed), so it can name a route that was
   * stood down (`rpd: 0`), deleted or paused since: a model whose only route is stood down never
   * gets a claim that clears its scan cursor, and its stored position would otherwise be reported
   * indefinitely. Aggregate rejection counts stay as recorded; they name no route.
   */
  _schedulableDiagnostics(diagnostics, now) {
    if (!diagnostics || typeof diagnostics !== "object") return diagnostics;
    const live = schedulableSets(this._claimDispatchLimits(now));
    const out = { ...diagnostics };
    if (out.candidate_frontiers) out.candidate_frontiers = pickKeys(out.candidate_frontiers, live.models);
    if (out.routes && typeof out.routes === "object") {
      out.routes = {
        ...out.routes,
        route_concurrency: pickKeys(out.routes.route_concurrency, live.routes),
        route_capacity: pickKeys(out.routes.route_capacity, live.routes),
        route_health: pickKeys(out.routes.route_health, live.routes),
        provider_concurrency: pickKeys(out.routes.provider_concurrency, live.providers),
      };
    }
    return out;
  }

  /** Recovery stats plus this instance's idle checks not yet persisted (P5). */
  _recoveryStatsWithPending(stats) {
    const pending = this._pendingIdleRecoveryChecks || 0;
    if (pending === 0) return stats;
    return {
      ...stats,
      checks: (Number(stats.checks) || 0) + pending,
      checks_without_work: (Number(stats.checks_without_work) || 0) + pending,
      last_check_at: this._pendingIdleRecoveryAt ?? stats.last_check_at,
    };
  }

  /** Empty claims not yet persisted (EMPTY_CLAIM_REFRESH_MS), for today's scheduler row only. */
  _pendingEmptyClaimsFor(utcDay) {
    const pending = this._pendingEmptyClaims;
    return pending && pending.utc_day === utcDay ? pending : null;
  }

  _recordClaimOutcome(
    now, result, reason, diagnostics, bundlesClaimed = 0, leasesClaimed = 0, queuedDelta = 0
  ) {
    const sql = this._getSql();
    const row = [...sql.exec(
      `SELECT utc_day, claim_empty_count_today, claim_reason_counts_json, last_claim_at,
              last_claim_result, last_claim_reason
         FROM scheduler WHERE id = 1`
    )][0] || {};
    const pending = this._pendingEmptyClaimsFor(row.utc_day);
    // Coalesce only if this transaction does not already need a scheduler write for recovery.
    // Otherwise persist the claim count on that same row and avoid losing it on eviction.
    if (
      !this._txRecoveryStaged &&
      result === "empty" &&
      queuedDelta === 0 &&
      row.last_claim_result === "empty" &&
      row.last_claim_reason === reason &&
      now - (Number(row.last_claim_at) || 0) < EMPTY_CLAIM_REFRESH_MS
    ) {
      const next = pending || { utc_day: row.utc_day, empty: 0, reasons: {}, last_at: null };
      next.empty += 1;
      next.reasons[reason] = (next.reasons[reason] || 0) + 1;
      next.last_at = now;
      this._pendingEmptyClaims = next;
      return false;
    }
    const reasonCounts = parseJsonObject(row.claim_reason_counts_json);
    for (const [pendingReason, count] of Object.entries(pending?.reasons || {})) {
      reasonCounts[pendingReason] = (Number(reasonCounts[pendingReason]) || 0) + count;
    }
    reasonCounts[reason] = (Number(reasonCounts[reason]) || 0) + 1;
    const emptyCount = (Number(row.claim_empty_count_today) || 0) + (pending?.empty || 0);
    // Rides on this transaction's accounting UPDATE: the claim outcome costs no row of its own.
    const diagnosticsJson = JSON.stringify(diagnostics);
    this._stageSchedulerSet(
      `last_claim_at=?, last_claim_result=?, last_claim_reason=?,
       last_claim_diagnostics_json=?,
       last_empty_claim_diagnostics_json = CASE WHEN ? = 'empty' THEN ?
         ELSE last_empty_claim_diagnostics_json END,
       claim_empty_count_today=?, claim_reason_counts_json=?,
       bundle_count_today = bundle_count_today + ?,
       lease_count_today = lease_count_today + ?,
       queued_job_count = MAX(0, queued_job_count + ?)`,
      now,
      result,
      reason,
      diagnosticsJson,
      result,
      diagnosticsJson,
      result === "empty" ? emptyCount + 1 : emptyCount,
      JSON.stringify(reasonCounts),
      bundlesClaimed,
      leasesClaimed,
      queuedDelta
    );
    this._pendingEmptyClaims = null;
    return true;
  }

  static EMPTY_CLAIM_RESULT = { bundle_id: null, execution_token: null, jobs: [] };

  /** review/44 Unit 4: fenced, capacity-ranked admission and pacing in one SQLite transaction. */
  async claimDispatchWindow(now, windowSeconds) {
    const sql = this._getSql();
    const structuralCatalog = this._dispatchLimits();
    const structuralDigest = await this._structuralCatalogDigest(structuralCatalog);
    // A global pause ends the tick before any statement runs -- not even the day roll or the
    // lease reaper -- so a paused deployment writes zero rows per tick. Expired leases are simply
    // reaped by the first tick after the pause ends.
    const globalPause = this._activePauses(now).find((row) => row.scope === "global");
    if (globalPause) {
      return {
        ...LLMSchedulerDO.EMPTY_CLAIM_RESULT,
        claim_result: "empty",
        claim_reason: "dispatch_paused",
        claim_diagnostics: { paused_until: globalPause.paused_until, reason: globalPause.reason },
      };
    }
    // Provider/route pauses: the same catalog minus the paused routes (see _claimDispatchLimits).
    const dispatchLimits = this._claimDispatchLimits(now);

    return this._transactionSync(() => {
      this._ensureMigratedJobModels();
      this._ensureQueuedJobCounter();
      const maxBundlesPerDay = this._maxBundlesPerUtcDay();
      const maxActiveBundles = this._maxActiveBundles();
      const maxInFlightCalls = this._maxInFlightLlmCalls();
      const maxBundleJobs = this._maxBundleJobs();
      const maxJobsPerModelClaim = this._maxJobsPerModelClaim();
      const candidateLookahead = Math.max(maxJobsPerModelClaim, this._candidateLookahead());
      const maxConcurrentLanes = this._maxConcurrentRouteLanes();
      const maxJobsPerRoutePerBundle = this._maxJobsPerRoutePerBundle();
      const estimateFloor = this._estimateFloor();
      const callDurationCeilingMs = this._callDurationCeilingMs();
      const leaseDurationMs = this._leaseDurationMs();
      const strandAfterMs = this._routeStrandAfterSeconds() * 1000;
      const EMPTY = LLMSchedulerDO.EMPTY_CLAIM_RESULT;
      const diagnostics = {
        at: now,
        active_bundles: 0,
        orphan_bundles_reaped: 0,
        drained_jobs: 0,
        oversize_failed_jobs: 0,
        retired_lane_model_failed_jobs: 0,
        backups_activated_jobs: 0,
        unroutable_reindexed: 0,
        unroutable_failed: 0,
        stranded_failed: 0,
        in_flight_calls: 0,
        candidate_jobs: 0,
        chosen_jobs: 0,
        rejections: {
          route_lane_limit: 0,
          route_bundle_limit: 0,
          route_concurrency: 0,
          provider_concurrency: 0,
          route_capacity: 0,
          dispatch_window_capacity: 0,
          route_yield: 0,
          route_health: 0,
        },
        routes: {
          route_concurrency: {},
          provider_concurrency: {},
          route_capacity: {},
          route_health: {},
        },
      };
      // Expired leases this tick returns to queued (set below); folded into the claim snapshot's
      // queued_job_count delta so the counter costs no extra billed row.
      let reapedToQueued = 0;
      // Leases this claim returns to queued, which the stored counter does not include yet.
      this._claimRecovered = 0;
      // Jobs failed as stranded this tick. A job indexed under several models is read once per
      // model, so this also keeps the failure (and its counter bookkeeping) to one per job.
      const strandedJobIds = new Set();
      const recordEmpty = (reason, extra = {}) => {
        const snapshot = {
          ...diagnostics, ...extra,
          candidate_frontiers: Object.fromEntries(this._claimFrontier || []),
        };
        // Leases reaped this tick went back to queued; no new leases.
        this._recordClaimOutcome(now, "empty", reason, snapshot, 0, 0, reapedToQueued);
        return { ...EMPTY, claim_result: "empty", claim_reason: reason, claim_diagnostics: snapshot };
      };
      const recordClaimed = (jobs) => {
        diagnostics.chosen_jobs = jobs;
        diagnostics.candidate_frontiers = Object.fromEntries(this._claimFrontier || []);
        // The bundle, lease and queued counters ride on the same scheduler UPDATE: one billed
        // row per claim.
        this._recordClaimOutcome(
          now, "claimed", "claimed", diagnostics, 1, jobs, reapedToQueued - jobs
        );
      };

      const sched = this._rollUtcDayIfNeeded(now);
      if (this._claimFrontier === null) {
        const saved = parseJsonObject(sched.last_claim_diagnostics_json).candidate_frontiers;
        this._claimFrontier = new Map(Object.entries(saved || {}).filter(([model, key]) =>
          structuralCatalog.model_routes_map?.[model] && key &&
          Number.isFinite(key.priority) && Number.isFinite(key.created_at) &&
          typeof key.job_id === "string"));
      }
      // A model with no schedulable route keeps no scan cursor: with every route stood down
      // (`rpd: 0`), deleted or under an operator pause, nothing visits the model to clear its
      // position, so it would be stored and reported on every claim indefinitely. Dropping it only
      // restarts that model's scan at the head of its queue when a route returns, which is what
      // "reached the end" already does. `dispatchLimits` omits operator-paused routes.
      const schedulableModels = schedulableSets(dispatchLimits).models;
      for (const model of [...this._claimFrontier.keys()]) {
        if (!schedulableModels.has(model)) this._claimFrontier.delete(model);
      }
      const rowsToday = this._rowsWrittenToday(sched);
      const activeBundleCount = this._activeBundles().size;
      const activeLeasedJobs = this._leaseCount();
      const leasesRemaining = Math.max(
        0,
        this._maxLeasesPerUtcDay() - (Number(sched.lease_count_today) || 0)
      );
      const nextBundleJobs = Math.min(this._maxBundleJobs(), leasesRemaining);
      const inFlightReserveRows =
        activeLeasedJobs * ROWS_PER_LEASE_WORST + activeBundleCount * ROWS_PER_BUNDLE;
      const nextBundleReserveRows = nextBundleJobs > 0
        ? ROWS_PER_BUNDLE + nextBundleJobs * ROWS_PER_LEASE_WORST
        : 0;
      const projectedRowsWithClaim =
        rowsToday + inFlightReserveRows + nextBundleReserveRows;
      const accountSafeStop = this._accountRowsStop();
      const rowBudgetDetails = {
        rows_written_today: rowsToday,
        account_safe_stop: accountSafeStop,
        account_reserve_rows: DO_ROWS_WRITTEN_PLATFORM_LIMIT - accountSafeStop,
        active_leased_jobs: activeLeasedJobs,
        active_bundles: activeBundleCount,
        in_flight_reserve_rows: inFlightReserveRows,
        next_bundle_reserve_rows: nextBundleReserveRows,
        projected_rows_with_claim: projectedRowsWithClaim,
      };
      // The daily brake. Past the claim threshold no new lease is claimed, and the empty result
      // is not recorded -- every row left belongs to completing what is already in flight. The
      // transaction wrapper persists any pending writes atomically. An idle braked tick has
      // no pending writes and remains write-free.
      if (
        rowsToday >= this._claimRowStop() ||
        projectedRowsWithClaim >= accountSafeStop
      ) {
        this._logRowBudgetStop("claim_admission", {
          ...rowBudgetDetails,
          claim_row_stop: this._claimRowStop(),
          claim_stop_reached: rowsToday >= this._claimRowStop(),
        });
        return {
          ...EMPTY,
          claim_result: "empty",
          claim_reason: "daily_row_budget",
          claim_diagnostics: {
            ...diagnostics,
            ...rowBudgetDetails,
            claim_row_stop: this._claimRowStop(),
          },
        };
      }
      if (sched.bundle_count_today >= maxBundlesPerDay) {
        return recordEmpty("daily_bundle_limit", {
          bundles_today: sched.bundle_count_today,
          max_bundles_per_day: maxBundlesPerDay,
        });
      }
      // The dispatch half of the DO row-write budget (write_budget.js): each lease costs up to
      // ~40 billed rows through retirement. Bundles alone did not bound it -- 1,400 bundles of up to
      // 6 jobs could write ~336k rows against the account's 100,000/day.
      const maxLeasesPerDay = this._maxLeasesPerUtcDay();
      if (leasesRemaining <= 0) {
        return recordEmpty("daily_lease_limit", {
          leases_today: Number(sched.lease_count_today) || 0,
          max_leases_per_day: maxLeasesPerDay,
        });
      }
      const bundleJobLimit = Math.min(maxBundleJobs, leasesRemaining);

      // Reap bundles whose lease expired without ever reaching completeBatch -- an executor
      // crash, a CPU/wall-clock eviction mid-tick, or an uncaught error before the final
      // completeBatch RPC all leave a bundle stuck 'active' forever otherwise, since nothing
      // else in this file ever moves a bundle out of 'active'. Left unreaped, each one
      // permanently consumes one of MAX_ACTIVE_BUNDLES's slots -- once that many accumulate,
      // every future claimDispatchWindow call returns EMPTY at the very next check below,
      // regardless of how many jobs are queued, with no error anywhere to signal why. Mirrors
      // the same lease-timeout requeue this DO already does per-job on a `deferred_late`
      // completeBatch outcome, just applied at the bundle level, before that outcome can ever
      // be reported.
      // An expired bundle is dropped outright: nothing reads it, and a late completeBatch for it
      // fails the execution-token check exactly as it did against an 'expired' row.
      const recovery = parseJsonObject(sched.recovery_stats_json);
      const configuredRecoveryMinutes = Number(this.env.RECOVERY_INTERVAL_MINUTES ?? 0);
      // Invalid direct DO configuration fails safe to the existing immediate-recovery behavior.
      const recoveryInterval = Number.isInteger(configuredRecoveryMinutes) &&
        configuredRecoveryMinutes >= 0 && configuredRecoveryMinutes <= 1440
        ? configuredRecoveryMinutes * 60_000 : 0;
      const lastRecovery = Number(recovery.last_check_at);
      const recoveryDue = recoveryInterval === 0 || recovery.last_check_at == null ||
        !Number.isFinite(lastRecovery) || now < lastRecovery || now - lastRecovery >= recoveryInterval;
      if (recoveryDue) {
        let expiredBundleCount = 0;
        for (const [bundleId, bundle] of this._activeBundles()) {
          if (bundle.lease_expires_at < now) {
            this._deleteActiveBundle(bundleId);
            expiredBundleCount += 1;
          }
        }
        const expiredJobs = this._expiredLeasedJobs(now);
        reapedToQueued = expiredJobs.length;
        this._claimRecovered = expiredJobs.length;
        if (expiredJobs.length > 0) {
          // Give the route back what these dead leases were holding. completeBatch is the only
          // other place provisional_reservation is ever decremented, and by definition it never
          // ran for these -- so without this every crashed or evicted bundle permanently consumed
          // a slice of its route's token capacity. That leak is silent and cumulative: the route
          // stays unblocked and simply scores lower every time, until it stops being ranked at all.
          const reservationsByRoute = new Map();
          for (const job of expiredJobs) {
            if (!job.lease_route_id || !(Number(job.token_reservation) > 0)) continue;
            reservationsByRoute.set(job.lease_route_id,
              (reservationsByRoute.get(job.lease_route_id) || 0) + Number(job.token_reservation));
          }
          for (const [routeId, reservation] of reservationsByRoute) {
            this._updateRoute(routeId, { releaseReservation: reservation });
          }
          // One UPDATE per job (the same billed rows as one multi-row UPDATE): each records the
          // queue key it is re-indexed under. Selected above in this transaction, so by id is
          // exactly the set the old `state='leased' AND lease_expires_at < ?` UPDATE matched.
          for (const job of expiredJobs) {
            const queueModels = this._modelsToIndex(job);
            sql.exec(
              `UPDATE jobs SET state='queued', lease_token=NULL, lease_route_id=NULL,
                                lease_expires_at=NULL, bundle_id=NULL, token_reservation=0,
                                queue_models=?, updated_at=?
               WHERE id = ?`,
              JSON.stringify(queueModels),
              now,
              job.id
            );
            this._indexQueuedJobModels(job, queueModels);
            this._leaseDelete(job.id);
          }
        }

        // A completed/requeued bundle is normally deleted by completeBatch. If the executor
        // stopped after settling its last job but before that final delete, its active row would
        // consume a bundle slot until lease expiry. The transaction makes this check atomic with
        // claims and completions; only bundles with no leased jobs are safe to remove.
        const leasedBundleIds = this._leasedBundleIds();
        for (const bundleId of [...this._activeBundles().keys()]) {
          if (leasedBundleIds.has(bundleId)) continue;
          this._deleteActiveBundle(bundleId);
          diagnostics.orphan_bundles_reaped += 1;
        }
        const recoveryCount = (key) => Math.max(0, Number(recovery[key]) || 0);
        const recovered = expiredJobs.length;
        const orphaned = diagnostics.orphan_bundles_reaped;
        const useful = recovered > 0 || expiredBundleCount > 0 || orphaned > 0;
        // P5: an idle sweep (immediate-recovery policy, nothing expired) would otherwise write the
        // scheduler row every tick just to bump a diagnostic counter. Hold such checks in memory
        // and persist them with the next useful sweep, claim outcome change or 10-minute refresh.
        // The counters are therefore sampled: an instance eviction loses at most the held checks.
        const pending = this._pendingIdleRecoveryChecks || 0;
        const heldIdle = !useful && recoveryInterval === 0 && recovery.last_check_at != null &&
          Number.isFinite(lastRecovery) && now >= lastRecovery &&
          now - lastRecovery < EMPTY_CLAIM_REFRESH_MS;
        if (heldIdle) {
          this._pendingIdleRecoveryChecks = pending + 1;
          this._pendingIdleRecoveryAt = now;
        } else {
          this._pendingIdleRecoveryChecks = 0;
          this._pendingIdleRecoveryAt = null;
          this._stageSchedulerSet("recovery_stats_json = ?", JSON.stringify({
            checks: recoveryCount("checks") + 1 + pending,
            checks_with_work: recoveryCount("checks_with_work") + Number(useful),
            checks_without_work: recoveryCount("checks_without_work") + Number(!useful) + pending,
            jobs_requeued: recoveryCount("jobs_requeued") + recovered,
            expired_bundles: recoveryCount("expired_bundles") + expiredBundleCount,
            orphan_bundles: recoveryCount("orphan_bundles") + orphaned,
            last_check_at: now,
            last_jobs_requeued: recovered,
            last_work_at: useful ? now : recovery.last_work_at ?? null,
          }));
          this._txRecoveryStaged = true;
        }
      }

      // Retention runs right after the expire-sweep, so a bundle this tick just marked
      // 'expired' is eligible on a later tick once it ages out. Bounded per tick; see
      // _pruneTerminalRecords.
      // Retention pruning is deferrable: past the enqueue threshold it waits for tomorrow.
      if (rowsToday < this._enqueueRowStop()) this._pruneTerminalRecords(now);

      // Same deferrability as retention pruning: a job stuck under __unroutable__ has already
      // waited indefinitely (see _reconcileUnroutableJobs), so one more day is never the
      // difference that matters, and normal admission always wins the row budget over cleanup.
      // Deliberately the FULL catalog (`_dispatchLimits()`), not the pause-filtered
      // `dispatchLimits` this claim admits against: `_claimDispatchLimits` drops a paused route's
      // id from `model_routes_map` entirely, and a size-fit check run against that filtered map
      // would misread a route that is merely cooling down as structurally too small, permanently
      // failing a job that only needed to wait -- the exact bug this whole sweep exists to fix.
      // A job whose lane dropped its model is stranded the same way, only outside
      // `__unroutable__`: the model still has live catalog routes, so the sweep below leaves it
      // alone, while admission would reject the row today. Retire it so the producer rebuilds the
      // work under the lane's current models (2026-11-30: 26 judge:sibling Gemma jobs).
      if (rowsToday < this._enqueueRowStop()) {
        const retiredLaneModels = this._reconcileRetiredLaneModels(
          sql, now, structuralDigest,
          Math.min(this._enqueueRowStop(), accountSafeStop -
            inFlightReserveRows - nextBundleReserveRows)
        );
        diagnostics.retired_lane_model_failed_jobs = retiredLaneModels;
        reapedToQueued -= retiredLaneModels;
      }

      if (rowsToday < this._enqueueRowStop()) {
        diagnostics.backups_activated_jobs = this._activateBackupsForDownPrimaries(
          sql, now, dispatchLimits,
          Math.min(this._enqueueRowStop(), accountSafeStop -
            inFlightReserveRows - nextBundleReserveRows)
        );
      }

      if (rowsToday < this._enqueueRowStop()) {
        const { reindexed, failed } = this._reconcileUnroutableJobs(
          sql,
          now,
          structuralCatalog,
          structuralDigest,
          Math.min(this._enqueueRowStop(), accountSafeStop -
            inFlightReserveRows - nextBundleReserveRows)
        );
        diagnostics.unroutable_reindexed = reindexed;
        diagnostics.unroutable_failed = failed;
        // Each failure here removes one row this tier's own queued_job_count already counted;
        // a reindex only moves a row between models and leaves the total unchanged.
        reapedToQueued -= failed;
      }

      const activeBundles = [...this._activeBundles().values()];
      diagnostics.active_bundles = activeBundles.length;
      if (activeBundles.length >= maxActiveBundles) {
        return recordEmpty("active_bundle_limit", { max_active_bundles: maxActiveBundles });
      }
      const inFlightCalls = activeBundles.reduce((sum, b) => sum + b.active_call_count, 0);
      diagnostics.in_flight_calls = inFlightCalls;
      if (inFlightCalls >= maxInFlightCalls) {
        return recordEmpty("in_flight_call_limit", { max_in_flight_calls: maxInFlightCalls });
      }

      const inFlightByRoute = new Map();
      const inFlightByProvider = new Map();
      const leasedRows = this._leaseCountsByRoute();
      for (const row of leasedRows) {
        if (!row.lease_route_id) continue;
        inFlightByRoute.set(row.lease_route_id, row.cnt);
        const catRoute = dispatchLimits.routes_by_id?.[row.lease_route_id];
        if (catRoute?.provider) {
          const prev = inFlightByProvider.get(catRoute.provider) || 0;
          inFlightByProvider.set(catRoute.provider, prev + row.cnt);
        }
      }

      const ledgerCache = new Map();
      const getMergedRoute = (route) => {
        if (!ledgerCache.has(route.route_id)) {
          const ledger = this._getOrCreateRouteLedger(route.route_id, now, route);
          ledgerCache.set(route.route_id, {
            ...route,
            ...ledger,
            reset_timezone:
              dispatchLimits?.providers?.[route.provider]?.reset_timezone || "UTC",
          });
        }
        return ledgerCache.get(route.route_id);
      };

      const providerLedgerCache = new Map();
      // Ledgers advanced by this claim, written once each just before the bundle row (P1).
      const dirtyRoutes = new Set();
      const dirtyProviders = new Set();
      const getMergedProvider = (providerName, providerCfg) => {
        if (!providerLedgerCache.has(providerName)) {
          const pLedger = this._getOrCreateProviderLedger(providerName, now, providerCfg);
          providerLedgerCache.set(providerName, pLedger);
        }
        return providerLedgerCache.get(providerName);
      };

      const calibrationCache = new Map();
      const sizingFor = this._sizingResolver(now, getMergedRoute, calibrationCache);
      const capacityOptions = (route, job) => {
        const providerCfg = dispatchLimits.providers?.[route.provider];
        const providerLedger = route.provider
          ? getMergedProvider(route.provider, providerCfg)
          : null;
        const cal = this._jobCalibration(route, job, calibrationCache);
        const { inputRatio, admitRatio, outputForecast } = cal;
        return {
          estimateFloor,
          inputRatio,
          admitRatio,
          countedTokens: cal.countedTokens ?? null,
          tokenCountAdmission: Boolean(cal.tokenCountAdmission),
          outputForecast,
          callDurationCeilingMs,
          providerConfig: providerCfg,
          providerLedger,
          providerDaily: route.provider
            ? this._providerDailyPool(route.provider, now, dispatchLimits, getMergedRoute)
            : null,
          providerMinute: route.provider
            ? this._providerMinutePool(route.provider, dispatchLimits, getMergedRoute)
            : null,
          reasoningLevel: this._laneReasoningLevel(job.purpose, route),
        };
      };

      // Fail one job back to its producer as stranded (`_routeStrandAfterSeconds`), keeping the
      // per-tick accounting in one place: the update, its index removal, the queued-counter delta
      // and the audit line all belong together.
      const failStranded = (job, routeIds) => {
        sql.exec(
          `UPDATE jobs SET state='failed', terminal_reason=?, terminal_catalog_digest=?,
           updated_at=? WHERE id=? AND state='queued'`,
          "route_stranded", structuralDigest, now, job.id
        );
        this._unindexQueuedJob(job);
        reapedToQueued -= 1;
        strandedJobIds.add(job.id);
        diagnostics.stranded_failed += 1;
        console.warn(
          JSON.stringify({
            event: "claim_failed_route_stranded",
            job: job.id,
            refused_for_seconds: Math.floor((now - Number(job.stranded_since)) / 1000),
            routes: routeIds,
          })
        );
      };

      const chosen = [];
      const chosenJobIds = new Set();
      const seenRoutes = new Set();
      const provisionalRoutes = new Map();
      const drainCandidates = [];
      const drainJobIds = new Set();
      // Jobs too large for every route that can serve them now, even with the ceiling tolerance.
      const unlearnedJobIds = new Set(); // jobs tried past learned ceilings (review/78 §4.1)
      const oversizeJobs = [];
      const oversizeJobIds = new Set();
      // Queued jobs this claim read that no route would take at all: job id -> the model index it
      // was read under. No rejection counter sees them, so they are reported on their own.
      const noRouteJobs = new Map();
      const modelPlans = this._rankModelsByCapacity(now, windowSeconds, dispatchLimits);
      // Route health ladder (review/58 WP3b): its map came with this claim's authority read.
      const routeHealth = this._routeHealthConfig().enabled ? this._routeHealth() : null;
      const healthGate = (route, extraInFlight) => routeHealth
        ? routeHealthGate(routeHealth[route.route_id], now,
          (inFlightByRoute.get(route.route_id) || 0) + extraInFlight)
        : null;
      // Every route the ladder is cooling, listed even when its blocked_until has already taken it
      // out of the ranking (so an empty claim still says why); the route loop adds probe holds.
      for (const [routeId, entry] of Object.entries(routeHealth || {})) {
        if (routeHealthGate(entry, now, 0) === "cooling") {
          diagnostics.routes.route_health[routeId] = "cooling";
        }
      }
      // review/58 section 9 "in-flight / admissible": computed from the ranking just made, so it
      // costs no read. Measured before this claim's own admissions.
      diagnostics.admissible_calls = this._admissibleCalls(
        modelPlans, dispatchLimits, routeHealth, now,
        { maxInFlightCalls, maxActiveBundles, maxJobsPerRoutePerBundle }
      );
      const modelPlansByModel = new Map(modelPlans.map((plan) => [plan.model, plan]));
      // `yields_to` (review/53 PR1): a route that yields steps aside while any named route's model
      // has queued work, so BeatAPI's free chat routes never take the single-flight account window
      // from JEV. An ordering rule only, like a pause: it never enters routesEligibleFor or the
      // structural fit, so a job whose only routes yield is held, never failed as unroutable.
      // One indexed single-row read per named model per claim (review/47 read budget).
      const queuedByModel = new Map();
      const hasQueued = (model) => {
        if (!queuedByModel.has(model)) {
          let queued;
          if (this._compactQueueEnabled()) {
            queued = false;
            for (const group of sql.exec("SELECT model_set FROM compact_groups WHERE model = ?", model)) {
              if ([...sql.exec("SELECT 1 FROM compact_queue WHERE model_set = ? LIMIT 1", group.model_set)].length) {
                queued = true;
                break;
              }
            }
          } else {
            queued = [...sql.exec("SELECT 1 AS queued FROM job_models WHERE model = ? LIMIT 1", model)].length > 0;
          }
          queuedByModel.set(model, queued);
        }
        return queuedByModel.get(model);
      };
      const yieldsNow = (route) => {
        const targets = Array.isArray(route.yields_to) ? route.yields_to : [];
        for (const targetId of targets) {
          const model = dispatchLimits.routes_by_id?.[targetId]?.model;
          if (!model) continue;
          if (hasQueued(model)) return true;
        }
        return false;
      };
      // Why a route cannot take any further call this tick, whatever the job; null when it can.
      const closedReason = (routeId) => {
        const route = dispatchLimits.routes_by_id?.[routeId];
        if (!route) return null;
        if (!seenRoutes.has(routeId) && seenRoutes.size >= maxConcurrentLanes) {
          return "route_lane_limit";
        }
        const inBundle = chosen.filter((entry) => entry.route.route_id === routeId).length;
        if (inBundle >= (route.max_jobs_per_bundle || maxJobsPerRoutePerBundle)) {
          return "route_bundle_limit";
        }
        const concurrency = Number(route.concurrency);
        if (concurrency > 0 && (inFlightByRoute.get(routeId) || 0) + inBundle >= concurrency) {
          return "route_concurrency";
        }
        const providerConcurrency = Number(
          dispatchLimits.providers?.[route.provider]?.concurrency ?? route.provider_concurrency
        );
        if (providerConcurrency > 0 && (inFlightByProvider.get(route.provider) || 0) +
            chosen.filter((entry) => entry.route.provider === route.provider).length >=
            providerConcurrency) {
          return "provider_concurrency";
        }
        return null;
      };
      // The time is saved only once a busy model is actually met, so a claim with none writes
      // nothing for it.
      const lastBusyRead = Number(this._maintenanceState().busy_read_at);
      const readBusy = !lastBusyRead || now - lastBusyRead >= BUSY_MODEL_READ_MS;
      let busyReadSaved = false;
      const skippedBusy = {};
      for (const modelPlan of modelPlans) {
        if (chosen.length >= bundleJobLimit) break;
        // A model none of whose routes can take a call is not read at all: its queued jobs are
        // indexed under every model they may use, so any that can go elsewhere are read there.
        // Reading them every tick was most of the day's row reads (2026-12-27). Health cooldowns
        // are not treated as closed: the stranded check below needs those jobs read. Every
        // BUSY_MODEL_READ_MS they are read anyway, because a job waiting on a busy route ends its
        // stranding timer only when read.
        const closed = [...modelPlan.routeScores]
          .filter(([, score]) => score > 0)
          .map(([routeId]) => [routeId, closedReason(routeId)]);
        const allClosed = closed.length > 0 && closed.every(([, reason]) => reason);
        if (allClosed && readBusy && !busyReadSaved) {
          this._saveMaintenance({ busy_read_at: now });
          busyReadSaved = true;
        }
        if (allClosed && !readBusy) {
          if (!hasQueued(modelPlan.model)) continue;
          // Read again, a job ends any stranding timer older than this (_strandInterval).
          skippedBusy[modelPlan.model] = now;
          for (const [routeId, reason] of closed) {
            diagnostics.rejections[reason] += 1;
            const byName = reason === "route_concurrency" ? diagnostics.routes.route_concurrency
              : reason === "provider_concurrency" ? diagnostics.routes.provider_concurrency : null;
            const name = reason === "provider_concurrency"
              ? dispatchLimits.routes_by_id[routeId].provider : routeId;
            if (byName) byName[name] = (byName[name] || 0) + 1;
          }
          diagnostics.models_skipped_busy = (diagnostics.models_skipped_busy || 0) + 1;
          continue;
        }
        // Head-of-line guard. Reading only the oldest maxJobsPerModelClaim entries let a few jobs
        // too large for every route that currently has capacity (e.g. 10-14k-token Gemma batches
        // while the 10k-ceiling AI Studio routes were the only Gemma legs with headroom) block
        // the whole model every tick, with hundreds of servable jobs queued behind them. When the
        // model's available routes all carry a size ceiling, read a bounded lookahead instead and
        // let the exact, calibrated per-job check below (routeHasCapacityFor) decide each row;
        // maxJobsPerModelClaim then caps jobs ACCEPTED for this model, not rows read. No size
        // filter in SQL: a static-ratio prefilter could disagree with the learned ratio and
        // re-create the stall it exists to prevent.
        const ceilingBound = this._modelIsCeilingBound(modelPlan, dispatchLimits);
        const headLimit = ceilingBound ? candidateLookahead : maxJobsPerModelClaim;
        let candidateKeys = [];
        const readCandidates = (after, limit) => {
          const rows = this._compactQueueEnabled() ? readCompactCandidates(
            sql, modelPlan.model, limit, after ? [after.priority, after.created_at, after.job_id] : null
          ) : [...sql.exec(
            `SELECT jobs.*, job_models.priority AS jm_priority, job_models.created_at AS jm_created_at
               FROM job_models
               JOIN jobs ON jobs.id = job_models.job_id
              WHERE job_models.model = ? AND jobs.state = 'queued'
                ${after ? "AND (job_models.priority, job_models.created_at, job_models.job_id) > (?, ?, ?)" : ""}
              ORDER BY job_models.priority ASC, job_models.created_at ASC, job_models.job_id ASC
              LIMIT ?`,
            modelPlan.model,
            ...(after ? [after.priority, after.created_at, after.job_id] : []),
            limit
          )];
          candidateKeys = rows.map((row) => ({
            priority: row.jm_priority,
            created_at: row.jm_created_at,
            job_id: row.id,
          }));
          for (const row of rows) {
            delete row.jm_priority;
            delete row.jm_created_at;
          }
          return rows;
        };
        let candidates = readCandidates(null, headLimit);
        const oversizeAtStart = oversizeJobs.length;
        let acceptedForModel = 0;
        let extended = false;

        // A stuck head. The oldest rows can all be jobs this tick's free routes cannot take (too
        // big for the idle routes, the roomy routes busy), which hid every placeable job behind
        // them: the claim re-read the same four rows each tick and dispatched nothing while the
        // Google Gemma routes idled (2026-10-18). While the model allowance is unfilled, read on
        // from a per-model frontier that advances each stuck tick (a deterministic keyset over the
        // queue order, so it walks the whole queue and wraps), up to the lookahead's worth of extra
        // rows. The head is still read first every tick, so oldest-first service is unchanged.
        for (;;) {
        for (const job of candidates) {
          if (chosen.length >= bundleJobLimit) break;
          if (acceptedForModel >= maxJobsPerModelClaim) break;
          if (chosenJobIds.has(job.id)) continue;
          diagnostics.candidate_jobs += 1;
          // The capacity-ranked model index is a bounded way to *find* work, not permission to
          // force that discovery model onto the job. A job is indexed under every explicit
          // alternate; once found, rank all of its eligible routes. Otherwise the first tied
          // model alphabetically (usually Gemini) claims the whole bundle and a later Llama
          // alternate is never considered, even when fewer than maxBundleJobs are available.
          // Stable sort preserves the caller's allowed_models order when live capacity ties.
          const sizeBand = (route) =>
            this._routeSizeBand(getMergedRoute(route), job.prompt_family, calibrationCache, now);
          let jobRoutes = routesEligibleFor(
            job, dispatchLimits, this._dispatchLimits(), sizingFor
          );
          // Refused everywhere by learned ceilings alone: they come from other jobs, so this job
          // gets its own try against the configured limits (review/78 §4.1).
          let unlearned = false;
          if (jobRoutes.length === 0 && this._exceedsEveryLiveCeiling(
            job,
            routesEligibleFor(job, structuralCatalog, structuralCatalog,
              (route, candidate) => ({ ...sizingFor(route, candidate), skipSizeGate: true })
            ).map(getMergedRoute),
            calibrationCache
          )) {
            jobRoutes = routesEligibleFor(job, dispatchLimits, this._dispatchLimits(),
              (route, candidate) => {
                const sizing = sizingFor(route, candidate);
                return { ...sizing, route: withoutLearnedCeilings(sizing.route || route) };
              });
            unlearned = jobRoutes.length > 0;
          }
          const asGated = (route) => (unlearned ? withoutLearnedCeilings(route) : route);
          const eligibleRoutes = this._preferredModelRoutes(job, jobRoutes, dispatchLimits, (route) =>
            this._routeGone(route.route_id, now) ||
            Boolean(healthGate(route, chosen.filter((c) => c.route.route_id === route.route_id).length))
          ).sort((left, right) => {
            const leftPlan = modelPlansByModel.get(left.model);
            const rightPlan = modelPlansByModel.get(right.model);
            return (
              // Free before paid, ahead of any capacity signal. `allow_paid` is permission to
              // spend when nothing free will do, not a preference for spending: without this
              // term a paid route with more headroom outranks a partly-consumed free one and
              // silently bills for work a free route could have taken. The loop below stops at
              // the first route with capacity, so paid is reached only once every free route is
              // exhausted. (v1's selectRouteForModel additionally waits for a free route to
              // reset unless that would miss the job's deadline; v2 has no deadline concept
              // here, so it elevates as soon as free capacity runs out.)
              Number(Boolean(right.free)) - Number(Boolean(left.free)) ||
              // Then primary before backup (`tier: "backup"`, provider_limits.yml): a backup
              // route is spill capacity, taken only after every primary route in the pool has
              // been tried. BeatAPI's free chat routes share one single-flight window with JEV
              // (review/49 section 4c), so an idle one must not outrank a busy primary on raw
              // headroom.
              Number(right.tier !== "backup") - Number(left.tier !== "backup") ||
              // Then the smallest route class this job fits, so larger routes' calls stay free
              // for the packets only they can take. A route with no capacity is passed over by
              // the loop below, so this never makes a job wait for a spent route.
              sizeBand(left) - sizeBand(right) ||
              (rightPlan?.score || 0) - (leftPlan?.score || 0) ||
              (rightPlan?.routeScores.get(right.route_id) || 0) -
                (leftPlan?.routeScores.get(left.route_id) || 0)
            );
          });
          if (eligibleRoutes.length === 0 && !this._isCloudBatchOnly(job, structuralCatalog)) {
            noRouteJobs.set(job.id, modelPlan.model);
          }
          // Spread over lanes only within one cost, tier and size class: an unused larger route
          // must not jump ahead of a smaller one that still has capacity.
          const routeOrder = [...eligibleRoutes].sort((left, right) =>
            Number(Boolean(right.free)) - Number(Boolean(left.free)) ||
            Number(right.tier !== "backup") - Number(left.tier !== "backup") ||
            sizeBand(left) - sizeBand(right) ||
            Number(seenRoutes.has(left.route_id)) - Number(seenRoutes.has(right.route_id))
          );
          // Routes this job fits that refused it only because they are blocked or at a cap. The
          // stranding check after this loop needs that set to cover *all* of them: a job held back
          // by the bundle's lane or concurrency budget is backlog, not a stranded job.
          const blockedRouteIds = new Set();
          let deferredForBusyness = false;
          for (const route of routeOrder) {
            if (yieldsNow(route)) {
              diagnostics.rejections.route_yield += 1;
              deferredForBusyness = true;
              continue;
            }
            const isNewLane = !seenRoutes.has(route.route_id);
            if (isNewLane && seenRoutes.size >= maxConcurrentLanes) {
              diagnostics.rejections.route_lane_limit += 1;
              deferredForBusyness = true;
              continue;
            }
            const countInBundle = chosen.filter(
              (entry) => entry.route.route_id === route.route_id
            ).length;
            if (countInBundle >= (route.max_jobs_per_bundle || maxJobsPerRoutePerBundle)) {
              diagnostics.rejections.route_bundle_limit += 1;
              deferredForBusyness = true;
              continue;
            }

            const routeConcurrency = Number(route.concurrency);
            if (Number.isFinite(routeConcurrency) && routeConcurrency > 0) {
              const curInFlight = (inFlightByRoute.get(route.route_id) || 0) + countInBundle;
              if (curInFlight >= routeConcurrency) {
                diagnostics.rejections.route_concurrency += 1;
                diagnostics.routes.route_concurrency[route.route_id] =
                  (diagnostics.routes.route_concurrency[route.route_id] || 0) + 1;
                continue;
              }
            }

            const providerCfg = dispatchLimits.providers?.[route.provider];
            const providerConcurrency = Number(
              providerCfg?.concurrency ?? route.provider_concurrency
            );
            if (Number.isFinite(providerConcurrency) && providerConcurrency > 0) {
              const curProviderInFlight =
                (inFlightByProvider.get(route.provider) || 0) +
                chosen.filter((entry) => entry.route.provider === route.provider).length;
              if (curProviderInFlight >= providerConcurrency) {
                diagnostics.rejections.provider_concurrency += 1;
                diagnostics.routes.provider_concurrency[route.provider] =
                  (diagnostics.routes.provider_concurrency[route.provider] || 0) + 1;
                continue;
              }
            }

            // A laddered route: skipped while it cools, then one call at a time until a success
            // resets it (half-open), so a returning route never takes a whole bundle at once.
            const gated = healthGate(route, countInBundle);
            if (gated) {
              diagnostics.rejections.route_health += 1;
              diagnostics.routes.route_health[route.route_id] = gated;
              blockedRouteIds.add(route.route_id);
              continue;
            }

            const ledgered = provisionalRoutes.get(route.route_id) || getMergedRoute(route);
            const merged = asGated(ledgered);
            const options = capacityOptions(route, job);
            const gate = {};
            if (!routeHasCapacityFor(merged, job, now, windowSeconds, { ...options, gate })) {
              diagnostics.rejections.route_capacity += 1;
              blockedRouteIds.add(route.route_id);
              // Which limit refused (or pushed the start past the window), per route, so an
              // empty claim says why an idle route took nothing.
              const label = gate.reason || `wait:${gate.binding || "other"}`;
              const byRoute = (diagnostics.routes.route_capacity[route.route_id] ||= {
                gates: {},
                max_wait_ms: 0,
              });
              byRoute.gates[label] = (byRoute.gates[label] || 0) + 1;
              byRoute.max_wait_ms = Math.max(byRoute.max_wait_ms, gate.wait_ms || 0);
              // A near miss over the route's ceiling, within its tolerance: kept aside and tried
              // only if this claim finds nothing else to dispatch (see the drain pass below).
              if (
                !drainJobIds.has(job.id) &&
                routeHasCapacityFor(merged, job, now, windowSeconds, {
                  ...options,
                  ceilingTolerance: true,
                })
              ) {
                drainCandidates.push({ job, route, unlearned });
                drainJobIds.add(job.id);
              }
              continue;
            }
            chosen.push({ job, route });
            if (unlearned) unlearnedJobIds.add(job.id);
            chosenJobIds.add(job.id);
            seenRoutes.add(route.route_id);
            const waitResult = computeRouteLaneWait(merged, job, now, now, options);
            if (waitResult !== null) {
              provisionalRoutes.set(
                route.route_id,
                this._applyProvisionalReservation(ledgered, waitResult.reservation, waitResult.not_before_at)
              );
            }
            acceptedForModel += 1;
            break;
          }
          // Stranded: every route this job fits is blocked, cooling or at its cap, so waiting
          // cannot start it and only a route changing can. Left queued it holds a lookahead slot
          // forever (2026-11: 26 single-model Gemma jobs sat here for weeks while their producer
          // believed they were still being worked). A chosen or drained job is leased, and the
          // lease clears the interval, so those are skipped here.
          if (
            strandAfterMs > 0 &&
            !chosenJobIds.has(job.id) &&
            !drainJobIds.has(job.id) &&
            !strandedJobIds.has(job.id)
          ) {
            const refused = !deferredForBusyness && eligibleRoutes.length > 0 &&
              blockedRouteIds.size === eligibleRoutes.length;
            if (
              this._strandInterval(job, now, refused) >= strandAfterMs &&
              strandedJobIds.size < maxBundleJobs
            ) {
              failStranded(job, [...blockedRouteIds]);
            }
          }
          // Decided per job, not by the model's ceilingBound: an uncapped route that scores live
          // for the model may still be ineligible for this job (e.g. its context limit is too small).
          if (
            !chosenJobIds.has(job.id) &&
            !drainJobIds.has(job.id) &&
            !strandedJobIds.has(job.id) &&
            !oversizeJobIds.has(job.id)
          ) {
            // The routes the job fits by context window alone (the size gate is what
            // _exceedsEveryLiveCeiling then applies, with learned values), merged with their ledgers.
            const structuralRoutes = routesEligibleFor(
              job, structuralCatalog, structuralCatalog,
              (route, candidate) => ({ ...sizingFor(route, candidate), skipSizeGate: true })
            )
              .map(getMergedRoute);
            if (this._exceedsEveryLiveCeiling(
              job, structuralRoutes.map(withoutLearnedCeilings), calibrationCache
            )) {
              // A job indexed under several models can be read once per model; fail it once.
              oversizeJobs.push({ job, eligibleRoutes: structuralRoutes });
              oversizeJobIds.add(job.id);
            }
          }
        }
        if (
          extended ||
          acceptedForModel >= maxJobsPerModelClaim ||
          // Jobs over every live route's ceiling leave the queue (failed below), so the next tick's
          // head is fresh without reading on.
          oversizeJobs.length > oversizeAtStart ||
          chosen.length >= bundleJobLimit ||
          candidates.length < headLimit
        ) {
          break;
        }
        const headEnd = candidateKeys[candidateKeys.length - 1];
        const frontier = this._claimFrontier.get(modelPlan.model);
        const startAfter =
          frontier &&
          (frontier.priority > headEnd.priority ||
            (frontier.priority === headEnd.priority &&
              (frontier.created_at > headEnd.created_at ||
                (frontier.created_at === headEnd.created_at && frontier.job_id > headEnd.job_id))))
            ? frontier
            : headEnd;
        // A ceiling-bound model's head already spans the lookahead, so its extension is one more
        // lookahead's worth; otherwise the extension tops the head up to the lookahead.
        const extraLimit = ceilingBound ? candidateLookahead : Math.max(0, candidateLookahead - headLimit);
        const extra = readCandidates(startAfter, extraLimit);
        extended = true;
        diagnostics.extended_scans = (diagnostics.extended_scans || 0) + 1;
        if (extra.length < extraLimit) {
          this._claimFrontier.delete(modelPlan.model); // reached the end: start over next time
        } else {
          this._claimFrontier.set(modelPlan.model, candidateKeys[candidateKeys.length - 1]);
        }
        if (extra.length === 0) break;
        candidates = extra;
        }
      }

      // Jobs failed as oversize below are reported by their own counter.
      for (const jobId of oversizeJobIds) noRouteJobs.delete(jobId);
      if (noRouteJobs.size > 0) {
        const byModel = {};
        for (const model of noRouteJobs.values()) byModel[model] = (byModel[model] || 0) + 1;
        diagnostics.no_eligible_route = {
          jobs: noRouteJobs.size,
          by_model: byModel,
          sample_job_ids: [...noRouteJobs.keys()].slice(0, 5),
        };
      }

      // A job over every live route's ceiling even with its tolerance can never be claimed while
      // that holds, and left queued it holds a slot in the bounded lookahead above on every tick:
      // on 2026-09-26 the oldest 32 Gemma prelabeler batches (sized at the catalog's 1.4 ratio
      // before producers used the learned one) sat there after the drain pass had taken the near
      // misses, so the ~300 fitting jobs behind them were never read. Fail them instead. The
      // producer sees a terminal failure and re-plans the work at today's learned ratio, which
      // splits it into batches that fit.
      for (const { job, eligibleRoutes } of oversizeJobs) {
        // Read as 'queued' inside this same transaction, so the transition is safe unconditionally.
        sql.exec(
          `UPDATE jobs SET state='failed', terminal_reason=?,
           terminal_catalog_digest=?, updated_at=? WHERE id=?`,
          timedOutOrInvalid(job) ? "split_required"
            : quotaExcludedRoutes(job).size > 0
              ? (job.purpose === "topic-tags:tagger"
                ? "tag_quota_recovery_exhausted" : "quota_recovery_exhausted") : "unadmissible",
          structuralDigest, now, job.id
        );
        this._unindexQueuedJob(job);
        for (const route of eligibleRoutes) {
          if (Number.isFinite(hardInputCeilingLimit(route))) {
            this._recordRouteFailure(sql, now, route.route_id, "input_over_route_ceiling", null);
          }
        }
        // The scheduler's queued counter is settled from this delta when the claim is recorded.
        reapedToQueued -= 1;
        diagnostics.oversize_failed_jobs += 1;
      }
      if (diagnostics.oversize_failed_jobs > 0) {
        console.warn(
          JSON.stringify({
            event: "claim_failed_oversize_jobs",
            jobs: oversizeJobs.map(({ job }) => job.id),
            failed: diagnostics.oversize_failed_jobs,
          })
        );
      }

      if (Object.keys(skippedBusy).length > 0) {
        this._saveMaintenance({
          busy_skipped_at: { ...this._maintenanceState().busy_skipped_at, ...skippedBusy },
        });
      }

      // A model whose every route has no capacity is filtered out of the ranking above
      // (`score > 0`), so its jobs are never read and the check inside the loop can never see them.
      // That is the other half of the 2026-11-30 stranding: a stood-down leg (`rpd: 0`) plus a
      // blocked fallback leaves a model unranked indefinitely, not just for one day. Probe only the
      // head of each unranked model -- one indexed row each -- on its own hourly cadence. It must
      // not also require this claim to have found no candidates at all: any other lane with work
      // would then postpone the probe indefinitely, which is the failure it exists to end.
      if (
        strandAfterMs > 0 &&
        strandedJobIds.size < maxBundleJobs &&
        this._maintenanceDue("strand_probe_at", now, 3_600_000)
      ) {
        const rankedModels = new Set(modelPlans.map((plan) => plan.model));
        const cappedModels = Object.keys(dispatchLimits.model_routes_map || {})
          .filter((model) => !rankedModels.has(model))
          .sort();
        for (const model of cappedModels) {
          if (strandedJobIds.size >= maxBundleJobs) break;
          const job = this._queuedHeadForModel(sql, model);
          if (!job || strandedJobIds.has(job.id)) continue;
          const routes = routesEligibleFor(job, dispatchLimits, structuralCatalog, sizingFor);
          // No eligible route at all is the unroutable sweep's case, not this one.
          if (routes.length === 0) continue;
          const refused = routes.every(
            (route) => healthGate(route, 0) ||
              !routeHasCapacityFor(getMergedRoute(route), job, now, windowSeconds,
                capacityOptions(route, job))
          );
          if (this._strandInterval(job, now, refused) >= strandAfterMs) {
            failStranded(job, routes.map((route) => route.route_id));
          }
        }
      }

      // Drain pass. Nothing else is dispatchable, so try the near misses rather than leave them
      // stranded at the head of the queue (2026-09-25: 32 such Gemma batches filled the lookahead
      // for hours). At most one per route per claim: a provider input-limit rejection stands the
      // route down, which bounds the cost of a wrong guess to one call.
      if (chosen.length === 0 && drainCandidates.length > 0) {
        const drainedByProvider = new Map();
        for (const { job, route, unlearned } of drainCandidates) {
          if (chosen.length >= bundleJobLimit) break;
          if (seenRoutes.has(route.route_id)) continue;
          if (seenRoutes.size >= maxConcurrentLanes) break;
          if (healthGate(route, 0)) continue;
          const providerCfg = dispatchLimits.providers?.[route.provider];
          const providerConcurrency = Number(
            providerCfg?.concurrency ?? route.provider_concurrency
          );
          const providerDrained = drainedByProvider.get(route.provider) || 0;
          if (
            Number.isFinite(providerConcurrency) &&
            providerConcurrency > 0 &&
            (inFlightByProvider.get(route.provider) || 0) + providerDrained >= providerConcurrency
          ) {
            continue;
          }
          chosen.push({ job, route, drain: true });
          if (unlearned) unlearnedJobIds.add(job.id);
          chosenJobIds.add(job.id);
          seenRoutes.add(route.route_id);
          drainedByProvider.set(route.provider, providerDrained + 1);
        }
        diagnostics.drained_jobs = chosen.length;
      }

      if (chosen.length === 0) {
        // This branch is taken on nearly every tick. Read the delta-maintained singleton rather
        // than probing queued jobs: the exact classification remains constant-cost even when the
        // backlog is much larger than the 1,000-row cap that previously bounded this query. Leases
        // this tick's sweep just requeued are not in the stored count yet (recordEmpty applies
        // them), so add them here or the tick would report no_queued_work with work queued.
        const storedQueued = [...sql.exec(
          "SELECT queued_job_count FROM scheduler WHERE id = 1"
        )][0]?.queued_job_count || 0;
        const queuedCount = Math.max(0, storedQueued + reapedToQueued);
        const concurrencyRejected =
          diagnostics.rejections.route_concurrency + diagnostics.rejections.provider_concurrency;
        const otherRejected =
          diagnostics.rejections.route_lane_limit +
          diagnostics.rejections.route_bundle_limit +
          diagnostics.rejections.route_capacity;
        const reason =
          queuedCount === 0
            ? "no_queued_work"
            : diagnostics.candidate_jobs === 0 && concurrencyRejected + otherRejected === 0
              ? "no_ranked_candidates"
              : concurrencyRejected > 0 && otherRejected === 0
                ? "concurrency_limit"
                : concurrencyRejected > 0
                  ? "mixed_admission_limits"
                  : diagnostics.rejections.route_capacity > 0
                    ? "route_capacity"
                    : "no_eligible_route";
        return recordEmpty(reason, { queued_jobs: queuedCount });
      }

      // Sequence each route lane independently, in selection order. A job chosen above can still
      // fall out here if an earlier job in the SAME lane pushed the lane's cumulative time past
      // the window deadline -- the eligibility passes above checked each route independently, not
      // lane-sequenced; this final pass is the authoritative one (Unit 4 step 4/6).
      const byRoute = new Map();
      const drainedJobIds = new Set();
      for (const { job, route, drain } of chosen) {
        if (!byRoute.has(route.route_id)) byRoute.set(route.route_id, { route, jobs: [] });
        byRoute.get(route.route_id).jobs.push(job);
        if (drain) drainedJobIds.add(job.id);
      }

      const bundleId = crypto.randomUUID();
      const leaseExpiresAt = now + leaseDurationMs;
      const dispatchWindowEnd = now + windowSeconds * 1000;
      const resultJobs = [];

      for (const { route, jobs: routeJobs } of byRoute.values()) {
        let laneTime = now;
        let workingRoute = getMergedRoute(route);
        const providerCfg = dispatchLimits.providers?.[route.provider];
        for (const job of routeJobs) {
          const cal = this._jobCalibration(route, job, calibrationCache);
          const { inputRatio, admitRatio, outputForecast } = cal;
          const providerLedger = route.provider
            ? getMergedProvider(route.provider, providerCfg)
            : null;
          const laneRoute = unlearnedJobIds.has(job.id)
            ? withoutLearnedCeilings(workingRoute) : workingRoute;
          const waitResult = computeRouteLaneWait(laneRoute, job, laneTime, now, {
            estimateFloor,
            inputRatio,
            admitRatio,
            countedTokens: cal.countedTokens ?? null,
            tokenCountAdmission: Boolean(cal.tokenCountAdmission),
            outputForecast,
            providerConfig: providerCfg,
            providerLedger,
            providerDaily: route.provider
              ? this._providerDailyPool(route.provider, now, dispatchLimits, getMergedRoute)
              : null,
            providerMinute: route.provider
              ? this._providerMinutePool(route.provider, dispatchLimits, getMergedRoute)
              : null,
            ceilingTolerance: drainedJobIds.has(job.id),
            reasoningLevel: this._laneReasoningLevel(job.purpose, route),
          });
          if (waitResult === null) {
            diagnostics.rejections.dispatch_window_capacity += 1;
            continue; // exceeds this route's burst capacity outright
          }
          if (waitResult.not_before_at + callDurationCeilingMs > dispatchWindowEnd) {
            diagnostics.rejections.dispatch_window_capacity += 1;
            continue;
          }

          const leaseToken = crypto.randomUUID();

          workingRoute = this._applyProvisionalReservation(
            workingRoute,
            waitResult.reservation,
            waitResult.not_before_at,
            { token: leaseToken, expiresAt: leaseExpiresAt }
          );
          ledgerCache.set(route.route_id, workingRoute);
          dirtyRoutes.add(route.route_id);

          this._leaseSet(job, leaseExpiresAt, route.route_id, bundleId);
          sql.exec(
            `UPDATE jobs SET state='leased', lease_token=?, lease_route_id=?, lease_expires_at=?,
                              bundle_id=?, token_reservation=?, attempts = attempts + 1,
                              stranded_since=NULL,
                              reservation_rpm_window_start=?, reservation_rpd_day_key=?,
                              reservation_tpm_window_start=?, updated_at=? WHERE id=?`,
            leaseToken,
            route.route_id,
            leaseExpiresAt,
            bundleId,
            // Persisted so the expire-sweep can release exactly what this lease is holding. The
            // amount previously lived only in the claim response and the completeBatch result, so
            // a bundle that died before reporting leaked its reservation onto the route forever.
            waitResult.reservation,
            // The route's window identity as of THIS claim (post-_applyProvisionalReservation,
            // i.e. what the route row now actually says) -- so a later non-consuming refund in
            // completeBatch can tell whether the route's current window is still this one, or has
            // since rolled over, before decrementing rpm_count/rpd_count/tpm_reserved (CodeRabbit,
            // 2026-09-13: refunding into whatever window happens to be current could otherwise
            // undercount a newer reservation that has nothing to do with this one).
            workingRoute.rpm_window_start,
            workingRoute.rpd_day_key,
            workingRoute.tpm_window_start,
            now,
            job.id
          );
          // Keep the model index queue-only: a completed historical backlog must never make a
          // later model lookup walk terminal rows before it reaches current work.
          this._unindexQueuedJob(job);

          if (route.provider && providerCfg?.tpm) {
            let pWorking = getMergedProvider(route.provider, providerCfg);
            pWorking = this._applyProviderProvisionalReservation(
              pWorking,
              providerCfg,
              waitResult.reservation,
              waitResult.not_before_at
            );
            providerLedgerCache.set(route.provider, pWorking);
            dirtyProviders.add(route.provider);
          }

          resultJobs.push({
            id: job.id,
            request_digest: job.request_digest,
            payload_key: job.payload_key,
            lease_token: leaseToken,
            // The executor's attempt fence: a provider call starts only if it can finish before
            // this lease can be reaped (see attemptProviderCall in index.js).
            lease_expires_at: leaseExpiresAt,
            route_id: route.route_id,
            // For per-lane request shaping at send time (reasoning level, output budget): the
            // lane comes from the job's own policy and costs no extra row reads or writes.
            purpose: this._purposeForJob(job),
            prompt_family: job.prompt_family,
            attempt_ordinal: Number(job.attempts || 0) + 1,
            // Review/69: for a counted job these executor-facing sizes ARE the count,
            // so TPM-window math downstream cannot inflate them by a ratio again.
            admitted_input_estimate: cal.tokenCountAdmission && cal.countedTokens != null
              ? cal.countedTokens
              : scaledInputTokens(job.input_token_estimate, admitRatio),
            reserved_input_estimate: cal.tokenCountAdmission && cal.countedTokens != null
              ? cal.countedTokens
              : scaledInputTokens(job.input_token_estimate, inputRatio),
            input_token_estimate: Number(job.input_token_estimate || 0),
            reserved_output_tokens: outputReserveFor(job, outputForecast),
            token_reservation: waitResult.reservation,
            wait_ms: waitResult.wait_ms,
            not_before_at: waitResult.not_before_at,
            min_inter_request_gap_ms: waitResult.min_inter_request_gap_ms,
          });
          laneTime = waitResult.not_before_at + waitResult.min_inter_request_gap_ms;
        }
      }

      if (resultJobs.length === 0) {
        return recordEmpty("dispatch_window_capacity");
      }

      for (const routeId of dirtyRoutes) this._writeRouteLedger(ledgerCache.get(routeId));
      for (const provider of dirtyProviders) {
        this._writeProviderLedger(providerLedgerCache.get(provider));
      }

      const executionToken = crypto.randomUUID();
      this._setActiveBundle(bundleId, bundleEntry({
        execution_token: executionToken,
        lease_expires_at: leaseExpiresAt,
        active_call_count: resultJobs.length,
        dispatch_window_end: dispatchWindowEnd,
        created_at: now,
      }));
      recordClaimed(resultJobs.length);

      return {
        bundle_id: bundleId,
        execution_token: executionToken,
        jobs: resultJobs,
        claim_result: "claimed",
        claim_reason: "claimed",
        claim_diagnostics: diagnostics,
      };
    });
  }

  /**
   * Read-only lease check, kept only for an executor deployed before 2026-10-07 that is still
   * finishing a bundle when this version takes over; the current executor never calls it.
   *
   * It used to insert a 'started' attempt row and bump jobs.attempts before every provider call:
   * four billed rows per attempt with its accounting, ~19% of a job's lifecycle. The claim now
   * counts the attempt in the UPDATE that already leases the job, a granted 429 retry counts its
   * own, and the executor fences locally on the lease deadline it is handed: a call starts only
   * if it can finish before the lease can be reaped, which the dispatch window, response ceiling
   * and lease duration already guarantee (validateConfig).
   */
  async attemptStarted(jobId, leaseToken) {
    const sql = this._getSql();
    const rows = [...sql.exec("SELECT lease_token, state FROM jobs WHERE id = ?", jobId)];
    return { fenced: rows.length > 0 && rows[0].lease_token === leaseToken && rows[0].state === "leased" };
  }

  /**
   * "Timeout and 429 behavior": a first 429 asks for authorization before any retry. Bounded by
   * MAX_429_RETRIES (via jobs.attempts, counted at claim and by each granted retry) and by the
   * bundle's own deadline -- an authorized
   * retry that wouldn't fit before the dispatch window or lease expires is declined, not granted
   * late.
   */
  async authorizeRetry(jobId, leaseToken, attemptId, now, retryAfterSeconds, failureClass = "unknown_429", tokenQuota = null) {
    const sql = this._getSql();
    return this._transactionSync(() => {
      const jobRows = [...sql.exec(
        "SELECT lease_token, lease_route_id, bundle_id, state, attempts, token_reservation, " +
        "input_token_estimate FROM jobs WHERE id = ?",
        jobId
      )];
      if (jobRows.length === 0 || jobRows[0].lease_token !== leaseToken || jobRows[0].state !== "leased") {
        return { authorized: false, retry_not_before: null };
      }
      const job = jobRows[0];

      const routeId = job.lease_route_id;
      this._recordRouteFailure(sql, now, routeId, failureClass, 429);

      // Quota and rate feedback must update the route even when this job has spent its in-window
      // retry allowance (for example after earlier 503 retries). Otherwise a daily-exhausted route
      // or a Retry-After backoff is ignored and hammered on every claim (2027-01-01:
      // gemini_3_8_flash_primary took 17 own_rpd 429s before 08:00 UTC on jobs with attempts>=2).
      // payment_required stays left to completeBatch so its streak is not incremented twice.
      const retryAllowed = job.attempts <= this._max429Retries();
      const alwaysUpdateFeedback =
        failureClass === "own_tpm" ||
        failureClass === "own_rpd" ||
        failureClass === "own_tpd" ||
        failureClass === "own_rpm" ||
        failureClass === "unknown_429";
      if (!retryAllowed && !alwaysUpdateFeedback) {
        return { authorized: false, retry_not_before: null };
      }

      const bundle = this._activeBundles().get(job.bundle_id);
      if (!bundle) {
        return { authorized: false, retry_not_before: null };
      }

      const ledger = this._getOrCreateRouteLedger(routeId, now, {});
      const dispatchLimits = this._dispatchLimits();
      const route = dispatchLimits?.routes_by_id?.[routeId];

      switch (failureClass) {
        case "own_tpd": {
          const tpd = Number(route?.tpd) || 0;
          const limit = Number(tokenQuota?.limit);
          const used = Number(tokenQuota?.used);
          const remaining = limit > 0 && Number.isFinite(used) && used >= 0
            ? Math.max(0, limit - used) : 0;
          const retryMs = Math.max(0, Number(retryAfterSeconds) || 0) * 1000;
          this._updateRoute(routeId, {
            tpd_used: Math.max(0, tpd - remaining), tpd_updated_at: now, last_provider_status: 429,
            last_failure_class: failureClass, maxBlockedUntil: now + retryMs,
          });
          return { authorized: false, retry_not_before: null };
        }
        case "own_rpd": {
          // A provider that declares a shared daily pool (provider `rpd`) is telling us the POOL
          // is spent when it answers a daily-window 429, so the route's count is raised to the
          // pool size: the derived pool total then blocks every sibling route until the reset.
          const rpd = Math.max(
            route?.rpd || 0,
            providerDailyPoolLimit(dispatchLimits?.providers?.[route?.provider]) || 0
          );
          const tz = routeResetTimezone(route);
          const dayKey = zonedDateKey(now, tz);
          const midnightMs = nextZonedMidnightMs(now, tz);
          const retryMs = Math.max(0, Number(retryAfterSeconds) || 0) * 1000;
          // A provider with a shared daily pool can answer a 429 on another axis with a long
          // Retry-After, and spending this pool on one is expensive and was wrong on 2026-12-02:
          // OrcaRouter answered at 09:48Z with a wait pointing at its reset while our own three
          // routes had 4 of 800 requests used, and the resulting `rpd_count 800/800` blocked GLM,
          // DeepSeek V4 Flash and HY3 until midnight -- a fresh one-token request answered 200 in
          // between. Where the ledger is known it is the stronger fact: spend the day only when
          // our own share of the pool is at its limit. Otherwise take a bounded retry and leave
          // the day's ledger alone, the same shape as the reset-straggler path below. Providers
          // without a shared pool (Gemini's per-model daily quota) are unchanged: their message
          // names the daily metric, so no header corroboration applies.
          const poolLimit = providerDailyPoolLimit(dispatchLimits?.providers?.[route?.provider]);
          if (poolLimit !== null) {
            const routeLedgers = new Map(this._routeRows().map((row) => [row.route_id, row]));
            const pool = this._providerDailyPool(route.provider, now, dispatchLimits,
              (catalogRoute) => routeLedgers.get(catalogRoute.route_id) || null);
            if (pool &&
                !orcaDailyWindowCorroborated({ now, retryAfterSeconds, providerPool: pool })) {
              this._updateRoute(routeId, {
                last_provider_status: 429,
                last_failure_class: failureClass,
                maxBlockedUntil: now + Math.min(retryMs || DAY_ROLL_RETRY_GRACE_MS,
                  DAY_ROLL_RETRY_GRACE_MS),
              });
              return { authorized: false, retry_not_before: null };
            }
          }
          // A daily 429 that lands moments after the reset is the PREVIOUS window's answer: the
          // request was already in flight when the day rolled, and the provider computed
          // `retry-after` against the window it had just closed. Raising the pool counter to its
          // limit there blocks every sibling route for a full day on zero real usage (2026-11-30:
          // OrcaRouter answered at 00:00:00.5 UTC and `rpd_count` became 800 for the new day with
          // 12 claims run). Inside the grace window honour the provider's own retry target, capped,
          // and leave the day's ledger alone so the pool stays usable; a 429 later in the day still
          // spends it.
          if (midnightMs - now > DAY_MS - DAY_ROLL_RETRY_GRACE_MS) {
            this._updateRoute(routeId, {
              last_provider_status: 429,
              last_failure_class: failureClass,
              maxBlockedUntil: now + Math.min(retryMs || DAY_ROLL_RETRY_GRACE_MS,
                DAY_ROLL_RETRY_GRACE_MS),
            });
            return { authorized: false, retry_not_before: null };
          }
          this._updateRoute(routeId, {
            rpd_count: rpd, rpd_day_key: dayKey, last_provider_status: 429,
            last_failure_class: failureClass, maxBlockedUntil: midnightMs,
          });
          // Daily quota exhausted: do not retry in-window; requeue immediately so siblings can serve.
          return { authorized: false, retry_not_before: null };
        }
        case "own_tpm": {
          const tpm = route?.tpm || 0;
          if (route?.provider === "gemini") {
            // Evidence for tuning tpm_window_margin_seconds (no DO rows): what the ledger believed
            // when the provider refused. Compare `ledger_window_tokens` with the provider's limit.
            const windowEntries = inputWindow(ledger).filter(
              (e) => e.at > now - tpmWindowSpanMs(route)
            );
            console.info(JSON.stringify({
              event: "own_tpm_observed",
              job_id: jobId,
              lease_token: leaseToken,
              attempt_id: attemptId,
              route_id: routeId,
              tpm,
              job_reservation: Number(job.token_reservation) || 0,
              job_input_estimate: Number(job.input_token_estimate) || 0,
              ledger_window_tokens: windowEntries.reduce((sum, e) => sum + e.tokens, 0),
              ledger_window_calls: windowEntries.length,
              ledger_pending_calls: windowEntries.filter((e) => e.lease_token).length,
              newest_entry_age_ms: windowEntries.length
                ? now - Math.max(...windowEntries.map((e) => e.scheduled_at ?? e.at)) : null,
              oldest_entry_age_ms: windowEntries.length
                ? now - Math.min(...windowEntries.map((e) => e.scheduled_at ?? e.at)) : null,
              window_margin_ms: tpmWindowSpanMs(route) - 60_000,
            }));
          }
          const retrySeconds = Number(retryAfterSeconds);
          const providerDelay = Number.isFinite(retrySeconds) && retrySeconds > 0
            ? Math.ceil(retrySeconds * 1000) + 1000 : 0;
          const blockedUntil = providerDelay > 0
            ? now + providerDelay
            : now + tpmWindowSpanMs(route);
          const burst = burstTokenLimit(route);
          const update = {
            full_token_budget: 0, token_budget_updated_at: now, tpm_reserved: tpm, tpm_window_start: now,
            last_provider_status: 429, last_failure_class: failureClass, maxBlockedUntil: blockedUntil,
          };
          if (quotaAccountingMode(route) === "rolling") {
            update.input_window_json = JSON.stringify([{ at: now, tokens: Math.max(burst, tpm) }]);
          }
          this._updateRoute(routeId, update);
          // Token budget exhausted: do not retry in-window.
          return { authorized: false, retry_not_before: null };
        }
        case "upstream_capacity": {
          const streak = (ledger.upstream_capacity_streak || 0) + 1;
          const blockedUntil = this._upstreamCapacityBlockedUntil(streak, now, true);
          // Clearing throttle_streak/buffer_seconds here is not housekeeping -- it is the
          // conclusion this classification licenses. The provider just told us its own pool is
          // saturated, which is positive evidence our pacing is NOT the problem, so any own-rate
          // penalty still on the row is stale and must go. Without this, penalties accrued before
          // the classifier existed never clear, because the only other reset path requires a
          // success and these routes rarely get one: observed live 2026-09-09 on
          // openrouter_google_gemma_4_31b_it_free, carrying throttle_streak=465 and
          // buffer_seconds=60 while every one of that day's 19 failures classified
          // upstream_capacity. (That route then succeeded on the 3rd attempt of an endurance
          // probe, confirming it was merely busy, never rate-limited by us.)
          this._updateRoute(routeId, {
            upstream_capacity_streak: streak, last_provider_status: 429, last_failure_class: failureClass,
            throttle_streak: 0, buffer_seconds: 0, buffer_updated_at: 0, maxBlockedUntil: blockedUntil,
          });
          return { authorized: false, retry_not_before: null };
        }
        case "gateway_limit": {
          const streak = (ledger.upstream_capacity_streak || 0) + 1;
          const blockedUntil = this._upstreamCapacityBlockedUntil(streak, now);
          const provider = route?.provider;
          if (provider) {
            for (const [otherRouteId, otherRoute] of Object.entries(dispatchLimits?.routes_by_id || {})) {
              if (otherRoute.provider === provider) {
                this._getOrCreateRouteLedger(otherRouteId, now, {});
                this._updateRoute(otherRouteId, {
                  upstream_capacity_streak: streak, last_provider_status: 429,
                  last_failure_class: failureClass, maxBlockedUntil: blockedUntil,
                });
              }
            }
          } else {
            this._updateRoute(routeId, {
              upstream_capacity_streak: streak, last_provider_status: 429,
              last_failure_class: failureClass, maxBlockedUntil: blockedUntil,
            });
          }
          return { authorized: false, retry_not_before: null };
        }
        case "payment_required": {
          // A billing state (zero-provisioned-limit, insufficient-budget) does not clear on a
          // retry cadence -- it must reach the day -> week -> month cooldown ladder, same as a
          // direct HTTP 402 does in completeBatch, not the short own_rpm-shaped backoff the
          // default branch below would otherwise give it (CodeRabbit, 2026-09-13: these two
          // classification rules can both fire on a 429, and this switch had no case for them).
          const newStreak = (ledger.payment_required_streak || 0) + 1;
          this._updateRoute(routeId, {
            payment_required_streak: newStreak, blocked_until: paymentRequiredBackoffUntil(newStreak, now),
            last_provider_status: 429, last_failure_class: failureClass,
          });
          return { authorized: false, retry_not_before: null };
        }
        case "free_prompt_cap":
        case "request_defect":
        case "route_input_limit":
        case "content_policy_violation": {
          // A request defect, input limit, or policy violation cannot succeed by retrying
          // unchanged on the same route. Refuse in-batch retry immediately.
          this._updateRoute(routeId, { last_provider_status: 429, last_failure_class: failureClass });
          return { authorized: false, retry_not_before: null };
        }
        case "own_rpm":
        case "unknown_429":
        default: {
          const newStreak = (ledger.throttle_streak || 0) + 1;
          const maxBufferSeconds = this._maxRouteBufferSeconds();
          const rawRetryAfterSeconds = Number(retryAfterSeconds);
          // A provider-supplied Retry-After is an authoritative floor, not a backoff suggestion.
          let retryAfterSec =
            Number.isFinite(rawRetryAfterSeconds) && rawRetryAfterSeconds > 0
              ? rawRetryAfterSeconds
              : null;
          if (route?.retry_after_trustworthy === false && route?.observed_recovery_seconds) {
            const observedSec = Number(route.observed_recovery_seconds);
            if (Number.isFinite(observedSec) && observedSec > 0) {
              retryAfterSec =
                retryAfterSec !== null ? Math.max(retryAfterSec, observedSec) : observedSec;
            }
          }
          const addedBufferSeconds = retryAfterSec !== null
            ? Math.min(maxBufferSeconds, retryAfterSec)
            : this._max429BackoffMs() / 1000;
          const newBufferSeconds = Math.min(
            maxBufferSeconds,
            effectiveBufferSeconds(ledger, now) + addedBufferSeconds
          );
          this._updateRoute(routeId, {
            throttle_streak: newStreak, last_provider_status: 429, last_failure_class: failureClass,
            buffer_seconds: newBufferSeconds, buffer_updated_at: now,
            maxBlockedUntil: retryAfterSec !== null ? now + Math.ceil(retryAfterSec * 1000) : 0,
          });

          if (!retryAllowed) {
            return { authorized: false, retry_not_before: null };
          }

          const baseBackoffMs = retryAfterSec !== null
            ? retryAfterSec * 1000
            : Math.min(this._max429BackoffMs(), newStreak * 1000);
          const backoffMs = retryAfterSec !== null
            ? Math.ceil(baseBackoffMs + Math.random() * Math.min(1000, baseBackoffMs * 0.1))
            : Math.round(baseBackoffMs * (0.5 + Math.random()));
          const retryNotBefore = now + backoffMs;
          const deadline = Math.min(bundle.dispatch_window_end, bundle.lease_expires_at);
          if (retryNotBefore >= deadline) {
            return { authorized: false, retry_not_before: null };
          }

          // The retry is a new attempt; count it here, since the executor no longer reports
          // attempt starts. A retry that then never starts is given back by completeBatch.
          sql.exec("UPDATE jobs SET attempts = attempts + 1 WHERE id = ?", jobId);
          return { authorized: true, retry_not_before: retryNotBefore };
        }
      }
    });
  }

  /**
   * review/44 Unit 5 + Unit 7 (calibration folded in). Stale (bundle not found, or a mismatched
   * execution_token from a superseded/expired bundle) completions are silently ignored -- see
   * "Timeout and 429 behavior" on why a late executor must never be allowed to settle a
   * lease/bundle another attempt already reaped.
   */
  async completeBatch(bundleId, executionToken, results) {
    return this._completeResults(bundleId, executionToken, results, false);
  }

  /**
   * review/58 WP4 (early_release.js): settle some of a bundle's jobs while its other calls still
   * run. Each result is settled exactly as completeBatch settles it; the bundle then counts that
   * many fewer active calls, and the settled jobs' leases (route and provider in-flight) are gone.
   * Refused, writing nothing, when the switch is off, when the bundle has used its partial
   * allowance, or for a stale bundle; the executor then sends those results with its final
   * completeBatch.
   */
  async completePartial(bundleId, executionToken, results) {
    return this._completeResults(bundleId, executionToken, results, true);
  }

  _earlyReleaseConfig() {
    return earlyReleaseConfig((name, fallback) => this._envInt(name, fallback));
  }

  /**
   * The bundle map plus today's billed rows and partial-flush rows, from the one scheduler-row
   * read the bundle lookup already makes (a partial reads nothing more than completeBatch does).
   * First read of the transaction only.
   */
  _activeBundlesWithRowCount(now) {
    const [row] = [...this._getSql().exec(
      `SELECT active_bundles_json, utc_day, rows_written_today, early_release_json
       FROM scheduler WHERE id = 1`
    )];
    const bundles = new Map(Object.entries(parseJsonObject(row?.active_bundles_json)));
    if (this._txSchedulerSets) this._txBundles = bundles;
    const ledger = parseJsonObject(row?.early_release_json);
    const today = this._currentUtcDay(now);
    return {
      bundles,
      today,
      rowsToday: this._rowsWrittenToday(row),
      partialRowsToday: ledger.utc_day === today ? Math.max(0, Number(ledger.partial_rows) || 0) : 0,
    };
  }

  _completeResults(bundleId, executionToken, results, partial) {
    const sql = this._getSql();
    return this._transactionSync(() => {
      const rowsView = partial
        ? this._activeBundlesWithRowCount(Date.now())
        : { bundles: this._activeBundles() };
      const { bundles } = rowsView;
      const bundle = bundles.get(bundleId);
      if (!bundle || bundle.execution_token !== executionToken) {
        return { accepted: false, reason: "stale_bundle" }; // stale completion; no-op
      }
      const early = this._earlyReleaseConfig();
      const partialFlushes = Number(bundle.partial_flushes) || 0;
      if (partial && !early.enabled) return { accepted: false, reason: "disabled" };
      if (partial && partialFlushes >= early.maxCommits - 1) {
        return { accepted: false, reason: "commit_cap" };
      }
      // Row budget (review/58 section 8): a partial costs one or two extra rows. It is refused,
      // writing nothing, once the day's partial rows reach their prorated daily budget, or while
      // the day's rows are ahead of the row-pace line (early_release.js). The final
      // completeBatch is never refused for rows here.
      const refusal = partial ? partialRefusal({ ...rowsView, config: early, nowMs: Date.now() }) : null;
      if (refusal) return { accepted: false, reason: refusal };
      // Jobs an earlier commit of this bundle already processed: skipped entirely, usage included,
      // so a retried partial or a final that repeats a partial's job settles nothing twice.
      const processed = new Set(
        Array.isArray(bundle.settled_job_ids) ? bundle.settled_job_ids.map(String) : []
      );
      let duplicateCount = 0;

      this._ensureQueuedJobCounter();
      const now = Date.now();
      let settledCount = 0;
      let requeuedCount = 0;
      let completedCount = 0;
      let failedCount = 0;
      const failureCells = new Map();

      // Success settlements, folded per route and written once (P1): a bundle whose jobs share a
      // route used to rewrite that routes row once per success. Any non-success write to a route
      // flushes its pending successes first, so statement order -- and therefore the final
      // backoff state (a later failure's blocked_until must survive an earlier success's reset)
      // -- is exactly what per-job writes produced.
      const pendingSuccess = new Map();
      const flushSuccess = (routeId) => {
        const pending = pendingSuccess.get(routeId);
        if (!pending) return;
        pendingSuccess.delete(routeId);
        // tpm_reserved is adjusted only by settlements whose claim-time window is still the
        // route's current one; each settlement recorded its window, so pick that window's sum.
        const current = this._routeRow(routeId);
        const windowDelta = current ? (pending.windowDeltas.get(current.tpm_window_start) ?? 0) : 0;
        const dayDelta = pending.dailyDelta;
        const catalogRoute = this._dispatchLimits()?.routes_by_id?.[routeId];
        let inputWindowJson = current?.input_window_json || "[]";
        for (const { job, result } of pending.inputSettlements) {
          inputWindowJson = settleInputWindow(
            { ...catalogRoute, input_window_json: inputWindowJson }, job, result, now
          );
        }
        const packedRoutes = this._packed();
        const rolling = quotaAccountingMode(catalogRoute) === "rolling";
        // A provider that counts its minute from the END of a successful call (BeatAPI): move the
        // route's RPM window there and fill it. Zero leaves the claim-time window alone.
        const completedAt = pending.completedAt;
        const minuteCount = completedAt
          ? Number(this._dispatchLimits()?.providers?.[catalogRoute.provider]?.rpm) || 1
          : 0;
        if (packedRoutes) {
          const row = packedRoutes.routes[routeId];
          if (row) {
            const keepOwnTpm = rolling && row.last_failure_class === "own_tpm" &&
              row.blocked_until != null && row.blocked_until > now;
            const raiseAccepted = pending.maxObservedInput > 0 &&
              (pending.maxObservedInput > row.input_accepted_max ||
                now - row.input_accepted_at > LEARNED_CEILING_TTL_MS / 2);
            Object.assign(row, {
              provisional_reservation: Math.max(0, row.provisional_reservation - pending.reservation),
              settled_usage: row.settled_usage + pending.settledUsage,
              tpd_used: Math.max(0, row.tpd_used - dayDelta),
              tpm_reserved: Math.max(0, row.tpm_reserved - windowDelta),
              full_token_budget: row.full_token_budget + pending.budgetDelta,
              throttle_streak: 0, buffer_seconds: 0, buffer_updated_at: 0,
              payment_required_streak: 0, upstream_capacity_streak: 0,
              last_failure_class: keepOwnTpm ? row.last_failure_class : "",
              blocked_until: keepOwnTpm ? row.blocked_until : null,
              last_provider_status: pending.lastStatus,
              input_window_json: rolling ? inputWindowJson : row.input_window_json,
              input_accepted_at: raiseAccepted ? now : row.input_accepted_at,
              input_accepted_max: raiseAccepted ? pending.maxObservedInput : row.input_accepted_max,
              ...(completedAt > (row.rpm_window_start || 0)
                ? { rpm_window_start: completedAt, rpm_count: minuteCount } : {}),
            });
            packedRoutes.markDirty("routes");
          }
        } else sql.exec(
          `UPDATE routes SET
             provisional_reservation = MAX(0, provisional_reservation - ?),
             settled_usage = settled_usage + ?,
             tpd_used = MAX(0, tpd_used - ?),
             tpm_reserved = MAX(0, tpm_reserved - ?),
             full_token_budget = full_token_budget + ?,
             throttle_streak = 0, buffer_seconds = 0, buffer_updated_at = 0,
             payment_required_streak = 0, upstream_capacity_streak = 0,
             last_failure_class = CASE
               WHEN ? AND last_failure_class = 'own_tpm' AND blocked_until > ?
               THEN last_failure_class ELSE '' END,
             blocked_until = CASE
               WHEN ? AND last_failure_class = 'own_tpm' AND blocked_until > ?
               THEN blocked_until ELSE NULL END,
             last_provider_status = ?,
             input_window_json = CASE WHEN ? THEN ? ELSE input_window_json END,
             input_accepted_at = CASE
               WHEN ? > 0 AND (? > input_accepted_max OR ? - input_accepted_at > ?) THEN ?
               ELSE input_accepted_at END,
             input_accepted_max = CASE
               WHEN ? > 0 AND (? > input_accepted_max OR ? - input_accepted_at > ?) THEN ?
               ELSE input_accepted_max END,
             rpm_count = CASE WHEN ? > COALESCE(rpm_window_start, 0) THEN ? ELSE rpm_count END,
             rpm_window_start = CASE
               WHEN ? > COALESCE(rpm_window_start, 0) THEN ? ELSE rpm_window_start END
           WHERE route_id = ?`,
          pending.reservation,
          pending.settledUsage,
          dayDelta,
          windowDelta,
          pending.budgetDelta,
          rolling ? 1 : 0, now,
          rolling ? 1 : 0, now,
          pending.lastStatus,
          rolling ? 1 : 0, inputWindowJson,
          // Raise-only high-water mark of accepted input (provider tokens); re-seeded from the
          // current observation once the stored one is older than half the TTL, so a route that
          // stops seeing large inputs does not keep an old maximum alive forever.
          pending.maxObservedInput, pending.maxObservedInput, now, LEARNED_CEILING_TTL_MS / 2, now,
          pending.maxObservedInput, pending.maxObservedInput, now, LEARNED_CEILING_TTL_MS / 2,
          pending.maxObservedInput,
          completedAt, minuteCount, completedAt, completedAt,
          routeId
        );
      };

      const usageCells = new Map();
      for (const result of results || []) {
        const resultJobId = String(result?.job_id);
        if (processed.has(resultJobId)) {
          duplicateCount += 1;
          continue; // this bundle already settled this job (review/58 WP4)
        }
        // Every reported call counts toward usage, including a stale/duplicate completion whose
        // lease has moved on: the provider was still called.
        const jobRows = [...sql.exec("SELECT * FROM jobs WHERE id = ?", result.job_id)];
        const attemptRouteId = (jobRows.length > 0 ? jobRows[0].lease_route_id : null) || "unknown";
        const attemptPurpose = jobRows.length > 0 ? this._purposeForJob(jobRows[0]) : "unknown";
        this._foldAttemptUsage(usageCells, attemptPurpose, attemptRouteId, result, jobRows[0]);
        if (result.outcome !== "success") {
          // The per-attempt record a failure used to leave in the attempts table, as a log line
          // (Workers Logs) instead of three billed rows.
          console.warn(JSON.stringify({
            event: "attempt_outcome",
            job_id: result.job_id,
            attempt_id: result.attempt_id,
            route_id: attemptRouteId,
            purpose: attemptPurpose,
            outcome: result.outcome,
            provider_status_code: result.provider_status_code ?? null,
            failure_class: result.failure_class ?? null,
            gateway_correlation_id: result.gateway_correlation_id ?? null,
            actual_start_at: result.actual_start_at ?? null,
            actual_end_at: result.actual_end_at ?? null,
          }));
        }

        if (jobRows.length === 0 || jobRows[0].lease_token !== result.lease_token ||
            jobRows[0].state !== "leased") {
          continue; // stale/duplicate completion for an already-settled job
        }
        // Recorded only once the result settles its job: a stale result must not hide a later
        // valid one for the same job.
        processed.add(resultJobId);
        // The claim (or a granted 429 retry) counted this attempt before it started. A result
        // that never reached a provider (deferred_late, unreadable payload, unknown route) gives
        // it back, in the job UPDATE below, so backup-model and retry thresholds count calls.
        const uncountedAttempt = result.actual_start_at == null ? 1 : 0;
        // A 429 retry whose authorization was granted but never started (TPM budget or shared
        // deadline) still reached the provider on the earlier attempt, so keep uncountedAttempt
        // at 0 for provider-contact checks while refunding the unused retry's attempt increment.
        const attemptRefund = (uncountedAttempt || result.unused_retry_authorization === true)
          ? 1 : 0;
        const job = attemptRefund
          ? { ...jobRows[0], attempts: Math.max(0, (Number(jobRows[0].attempts) || 0) - 1) }
          : jobRows[0];
        // Provider time this attempt used, for the producer's packet record (review/78 §8.1).
        const busyMs = Number.isFinite(result.actual_start_at) && Number.isFinite(result.actual_end_at)
          ? Math.max(0, Math.round(result.actual_end_at - result.actual_start_at)) : 0;

        // Whether a job is retried depends on the routes that still owe it a turn (review/78 §4.1).
        // The counted ceilings below bound only calls that never reached a provider; a job with
        // backups gets at least `backup_after_attempts` of them.
        const backupPolicy = jobPolicy(job);
        const backupAfterAttempts =
          Array.isArray(backupPolicy?.backup_models) &&
          backupPolicy.backup_models.length > 0 &&
          Number.isInteger(backupPolicy?.backup_after_attempts) &&
          backupPolicy.backup_after_attempts > 0
            ? backupPolicy.backup_after_attempts
            : 0;
        const _retryCeiling = (base) =>
          backupAfterAttempts > 0 ? backupAfterAttempts + base : base;

        // A structured reply that was empty or not JSON (review/48 R10) is also the route's
        // problem, not the job's: same budget, same escalating per-route cooldown (reset by the
        // route's next success), so the job moves to another route while this one stands down.
        const isUpstreamClass =
          result.failure_class === "upstream_capacity" ||
          result.failure_class === "gateway_limit" ||
          result.failure_class === "structured_output_empty" ||
          result.failure_class === "structured_output_invalid";
        // The reply stopped at its output-token limit (finish_reason "length"): the job's own
        // shape -- a budget or route output cap too small for this reply -- not the route's
        // health. It adds the refusing route to size_excluded_routes so a smaller-output route
        // (e.g. NVIDIA's 4096 cap) is not retried while a larger sibling stays eligible, and does
        // NOT cool the route down; it is counted in route_failures so the budget monitor sees it.
        const isOutputBudgetExhausted = result.failure_class === "output_budget_exhausted";
        const isFinal5xx =
          result.outcome === "retryable_error" &&
          Number.isInteger(result.provider_status_code) &&
          result.provider_status_code >= 500 &&
          result.provider_status_code <= 599 &&
          !isUpstreamClass;
        // A 400 only ever arrives as `retryable_error` when the dispatcher read the body and found
        // the provider blaming its own upstream (see gateway.js's upstreamCapacityFailure). The DO
        // never sees payloads, so the pair (retryable_error, 400) is the whole signal here. The
        // route is unreachable rather than the job defective, so it gets the 5xx treatment: one
        // durable retry from the shared budget, and the route stood down so sibling jobs are not
        // admitted onto a model that would destroy them in turn.
        const isContentPolicyViolation = result.failure_class === "content_policy_violation";
        const isUpstreamCapacityFailure =
          result.outcome === "retryable_error" &&
          result.provider_status_code === 400 &&
          !isContentPolicyViolation;
        const isDeadlineAbort = result.failure_class === "provider_response_timeout" &&
          result.provider_status_code == null;
        const isGatewayTimeout = result.failure_class === "server_error" &&
          [504, 524].includes(result.provider_status_code);
        const isResponseTimeout = result.outcome === "retryable_error" &&
          (isDeadlineAbort || isGatewayTimeout) && Number.isFinite(result.actual_start_at) &&
          typeof job.lease_route_id === "string";
        const isTransientRouteFailure =
          isFinal5xx || isUpstreamCapacityFailure || isResponseTimeout;
        const nextTransientRetryCount = (job.transient_retry_count || 0) + 1;
        const timeoutCounts = responseTimeoutCounts(job);
        const nextRouteTimeoutCount = isResponseTimeout
          ? Math.min(2, (timeoutCounts.get(job.lease_route_id) || 0) + 1) : 0;
        if (isResponseTimeout) timeoutCounts.set(job.lease_route_id, nextRouteTimeoutCount);
        const nextResponseTimeoutRoutes = isResponseTimeout
          ? JSON.stringify(Object.fromEntries(timeoutCounts))
          : (job.response_timeout_routes ?? null);
        const isPromptCap = result.failure_class === "free_prompt_cap";
        // A provider "input too long" answer is about THIS job's size against THIS route's limit.
        // It excludes the route for the job (below) and requeues it onto a sibling route of the
        // same model; it neither stands the route down for other (smaller) jobs nor spends the
        // transient 5xx budget. The learned per-route ceiling that keeps similar jobs away is
        // recorded by the route-ceiling tracker, not by quarantining the route.
        const isSizeRejection = result.failure_class === "route_input_limit";
        const isRouteInputLimit = isSizeRejection || isPromptCap;
        const isRouteExcluded =
          isRouteInputLimit || isContentPolicyViolation || isOutputBudgetExhausted;
        // The route's model is retired (410 -- classify.js rule 8). Not this job's fault, so it
        // draws on the larger upstream budget and the route itself is stood down for hours.
        const isRouteUnavailable = result.failure_class === "route_unavailable";
        const blockedUntil = isTransientRouteFailure
          ? this._5xxBlockedUntil(
              isResponseTimeout ? nextRouteTimeoutCount : nextTransientRetryCount, now
            )
          : null;
        const sizeExcluded = isRouteExcluded
          ? new Set([...sizeExcludedRoutes(job), job.lease_route_id].filter(Boolean))
          : null;
        const nextSizeExcludedRoutes = sizeExcluded
          ? JSON.stringify([...sizeExcluded])
          : (job.size_excluded_routes ?? null);
        // A Google TPM refusal does not prove oversize. Move this packet off the refusing
        // project without spending its 5xx allowance or teaching a global size ceiling. Allow
        // cross-model recovery for tagging; other purposes retain the single-model Gemma rule.
        const catalog = this._dispatchLimits();
        const leasedRoute = catalog.routes_by_id?.[job.lease_route_id];
        const leasedModel = modelForRouteId(job.lease_route_id, catalog);
        const declaredModels = new Set(
          (Array.isArray(backupPolicy.allowed_models) ? backupPolicy.allowed_models : [])
            .filter((model) => typeof model === "string")
            .map((model) => canonicalModelName(model, catalog))
        );
        const isTokenQuotaRefusal =
          (result.outcome === "retryable_error" || result.outcome === "terminal_error") &&
          uncountedAttempt === 0 && result.provider_status_code === 429 &&
          result.failure_class === "own_tpm" && Boolean(leasedRoute);
        const alwaysExcludes = isTokenQuotaRefusal &&
          ((leasedRoute.provider === "gemini" &&
            String(leasedModel || "").startsWith("google/gemma-4-") &&
            declaredModels.size === 1 && declaredModels.has(leasedModel) &&
            (!Array.isArray(backupPolicy.backup_models) || backupPolicy.backup_models.length === 0)) ||
           job.purpose === "topic-tags:tagger");
        // A packet that nearly fills a Gemini route's minute can be refused every time although it
        // sizes under the limit, and TPM refusals use no retry: one 236k-token packet was sent to
        // a 250k route 740 times, holding the route a minute each time (2026-12-27). It leaves that
        // route, but only while another one can still take it.
        const nearlyFillsQuota = isTokenQuotaRefusal && !alwaysExcludes &&
          this._nearlyFillsTokenQuota(job, job.lease_route_id, leasedModel, catalog);
        const quotaExcluded = quotaExcludedRoutes(job);
        if (alwaysExcludes || nearlyFillsQuota) quotaExcluded.add(job.lease_route_id);
        // Full catalog, not the pause-filtered claim catalog or live ledger. An exhausted daily
        // quota or busy overflow slot means waiting in queue, not a terminal recovery failure.
        const quotaRoutesLeft = alwaysExcludes || nearlyFillsQuota ? routesEligibleFor(
          { ...job, quota_excluded_routes: JSON.stringify([...quotaExcluded]) }, catalog, catalog,
          // Learned ceilings only steer, so a route one rules out is still left to try.
          this._sizingResolver(now, route => withoutLearnedCeilings({
            ...route, ...this._getOrCreateRouteLedger(route.route_id, now, route),
          }), new Map())
        ).length : 0;
        const isQuotaRejection = alwaysExcludes || (nearlyFillsQuota && quotaRoutesLeft > 0);
        const nextQuotaExcludedRoutes = isQuotaRejection
          ? JSON.stringify([...quotaExcluded]) : (job.quota_excluded_routes ?? null);
        // Which of this job's route turns the failure uses up (review/78 §4.1). Capacity, rate
        // limits, gateway limits, payment and a withdrawn route are the provider's state, not a
        // verdict on the job: it waits, however long, and those never use a turn.
        const status = result.provider_status_code;
        const failedCall = result.outcome === "retryable_error" || result.outcome === "terminal_error";
        const reachedProvider = uncountedAttempt === 0 && failedCall;
        const isInvalidReply = result.failure_class === "structured_output_empty" ||
          result.failure_class === "structured_output_invalid";
        const isRequestDefect = result.failure_class === "request_defect" || (!result.failure_class &&
          Number.isInteger(status) && status >= 400 && status < 500 &&
          ![402, 429].includes(status) && !isUpstreamCapacityFailure);
        const isProviderWait = failedCall && !isRouteExcluded && !isResponseTimeout &&
          !isInvalidReply && !isRequestDefect &&
          (result.failure_class === "upstream_capacity" || result.failure_class === "gateway_limit" ||
            isUpstreamCapacityFailure || isRouteUnavailable || status === 429 || status === 402);
        // A request this route cannot take never reaches the provider, but it is still the
        // route's one try: another route, with another request shape, may take the job.
        const turnKind = result.failure_class === "request_unbuildable" ? "defect"
          : isResponseTimeout ? "timeout"
          : isRouteExcluded ? "size"
          : !reachedProvider || isProviderWait || isQuotaRejection ? null
          : isInvalidReply ? "invalid"
          : isRequestDefect ? "defect"
          : "server_error";
        const turns = routeTurns(job);
        const hadDefect = [...turns.values()].some((counts) => counts.defect > 0);
        if (job.lease_route_id &&
            (["invalid", "defect", "server_error"].includes(turnKind) || isContentPolicyViolation)) {
          const counts = { ...turns.get(job.lease_route_id) };
          const key = isContentPolicyViolation ? "policy" : turnKind;
          counts[key] = (counts[key] || 0) + 1;
          turns.set(job.lease_route_id, counts);
        }
        // A provider wait uses no turn, but the route has had its first try: it must not go on
        // holding back a timed-out sibling's second one.
        if (job.lease_route_id && reachedProvider && isProviderWait && !turns.has(job.lease_route_id)) {
          turns.set(job.lease_route_id, { tried: 1 });
        }
        const nextRouteTurns = turns.size > 0 ? JSON.stringify(Object.fromEntries(turns)) : null;
        const afterFailure = {
          ...job,
          size_excluded_routes: nextSizeExcludedRoutes,
          quota_excluded_routes: nextQuotaExcludedRoutes,
          response_timeout_routes: nextResponseTimeoutRoutes,
          route_turns: nextRouteTurns,
        };
        // Full catalog at its configured limits, not the pause-filtered claim catalog, live ledger
        // or learned ceilings: a route that is busy, paused or out of quota still has its turn.
        const turnRoutesLeft = turnKind && job.lease_route_id
          ? this._routesOwingATurn(afterFailure, catalog, now).length : 0;
        // What is left are calls that never reached a provider (an unreadable payload, an unknown
        // route, a transport failure): nothing to move on from, so they keep a bounded budget.
        const isUpstreamCapacity = result.failure_class === "upstream_capacity";
        const isUnreadablePayload = result.failure_class === "payload_unreadable";
        const shouldRetryUnsent =
          (isUnreadablePayload &&
            (job.payload_read_failures || 0) < MAX_PAYLOAD_READ_RETRIES) ||
          (isUpstreamClass &&
            job.transient_retry_count < _retryCeiling(this._maxUpstreamCapacityRetries())) ||
          (isTransientRouteFailure &&
            job.transient_retry_count < _retryCeiling(this._max5xxRetries()));
        const shouldRequeue = turnKind
          ? turnRoutesLeft > 0
          : isQuotaRejection ? quotaRoutesLeft > 0
          : isProviderWait || shouldRetryUnsent;

        // Route health ladder class (review/58 WP3b, route_health.js): only a call that reached
        // the provider counts. A 4xx with no class is the request_defect the failure cells below
        // record; a 429 is pacing, not route health (an upstream_capacity 429 still counts).
        // A job's second request defect is evidently the job's, so it does not count against the
        // route: trying every route must not stand healthy ones down.
        const healthClass = reachedProvider ? healthClassFor({
          isResponseTimeout,
          // Checked after the timeout class, so a gateway 504/524 counts as a timeout only.
          isCapacity: result.failure_class === "upstream_capacity" || isUpstreamCapacityFailure ||
            isFinal5xx,
          isDefect: isRequestDefect && !hadDefect,
        }) : null;

        if (result.outcome === "retryable_error" || result.outcome === "terminal_error") {
          if (result.provider_status_code !== 429) {
            const failureClass =
              result.failure_class ||
              (result.provider_status_code === 402
                ? "payment_required"
                : isUpstreamCapacityFailure
                  ? "upstream_capacity"
                  : isFinal5xx
                    ? "server_error"
                    : (Number.isInteger(result.provider_status_code) &&
                       result.provider_status_code >= 400 &&
                       result.provider_status_code < 500)
                      ? "request_defect"
                      : "server_error");
            const routeId = job.lease_route_id || attemptRouteId;
            if (routeId && failureClass) {
              const detail = isOutputBudgetExhausted ? {
                sentMaxTokens: result.requested_max_tokens,
                outputTokens: result.observed_output_tokens,
              } : null;
              const key = JSON.stringify([routeId, failureClass]);
              failureCells.set(key, foldFailureCell(failureCells.get(key), {
                now, routeId, failureClass, status: result.provider_status_code, detail,
              }));
              // Telemetry only: these statuses are classed upstream_capacity (404) or
              // route_unavailable (401/403/410), which cannot say how many of the day's failures
              // were which status. A per-status cell lets the daily reconcile count them.
              const statusClass = { 404: "route_not_found", 410: "route_gone", 403: "route_forbidden" }[
                result.provider_status_code
              ];
              if (statusClass) {
                const extra = JSON.stringify([routeId, statusClass]);
                failureCells.set(extra, foldFailureCell(failureCells.get(extra), {
                  now, routeId, failureClass: statusClass, status: result.provider_status_code,
                  detail: null,
                }));
              }
            }
          }
        }

        let newState;
        switch (result.outcome) {
          case "success":
            newState = "completed";
            break;
          case "deferred_late":
            newState = "queued";
            break;
          case "retryable_error":
            // Final 5xx responses and confirmed response timeouts share a bounded, minute-scale
            // retry allowance, independent of any unobserved Gateway retry sequence.
            // Ambiguous transport and B2-write failures still surface as failed.
            newState = shouldRequeue ? "queued" : "failed";
            break;
          case "terminal_error":
            // review/45 §20.6: a job whose terminal outcome carries provider_status_code === 429
            // must requeue under the transient budget instead of failing.
            newState = shouldRequeue ? "queued" : "failed";
            break;
          default:
            continue; // unrecognized outcome; leave the job's state untouched
        }

        if (result.outcome === "deferred_late") {
          const queueModels = this._modelsToIndex(job);
          sql.exec(
            `UPDATE jobs SET state='queued', lease_token=NULL, lease_route_id=NULL,
                              lease_expires_at=NULL, bundle_id=NULL, queue_models=?,
                              attempts = MAX(0, attempts - ?), updated_at=?
             WHERE id=?`,
            JSON.stringify(queueModels),
            attemptRefund,
            now,
            result.job_id
          );
          this._indexQueuedJobModels(job, queueModels);
          requeuedCount += 1;
        } else if (shouldRequeue) {
          // Must go through this branch, not the generic UPDATE below: claiming a job deletes its
          // job_models index rows, so a requeue that only rewrites `state` leaves the job queued
          // with no index row and holding a stale lease -- claimDispatchWindow can never select it
          // again, stranding it silently.
          const queueModels = this._modelsToIndex({
            ...job,
            size_excluded_routes: nextSizeExcludedRoutes,
            quota_excluded_routes: nextQuotaExcludedRoutes,
            response_timeout_routes: nextResponseTimeoutRoutes,
            route_turns: nextRouteTurns,
          });
          sql.exec(
            `UPDATE jobs SET state='queued', lease_token=NULL, lease_route_id=NULL,
                             lease_expires_at=NULL, bundle_id=NULL, transient_retry_count=?,
                             queue_models=?, size_excluded_routes=?, quota_excluded_routes=?,
                             response_timeout_routes=?, route_turns=?,
                             payload_read_failures = payload_read_failures + ?,
                             attempts = MAX(0, attempts - ?), busy_ms = busy_ms + ?, updated_at=?
             WHERE id=?`,
            // Job-local exclusions have a finite route bound, and a capacity refusal is the
            // provider's, not the job's: both preserve the transient budget.
            isRouteExcluded || isQuotaRejection || isResponseTimeout || isUpstreamCapacity ||
              (isRouteUnavailable && uncountedAttempt) || isUnreadablePayload ||
              turnKind === "invalid" || turnKind === "defect"
              ? (job.transient_retry_count || 0) : nextTransientRetryCount,
            JSON.stringify(queueModels),
            nextSizeExcludedRoutes,
            nextQuotaExcludedRoutes,
            nextResponseTimeoutRoutes,
            nextRouteTurns,
            isUnreadablePayload ? 1 : 0,
            attemptRefund,
            busyMs,
            now,
            result.job_id
          );
          this._indexQueuedJobModels(job, queueModels);
          requeuedCount += 1;
        } else if (result.outcome === "success") {
          sql.exec(
            "UPDATE jobs SET state=?, result_key=?, busy_ms = busy_ms + ?, updated_at=? WHERE id=?",
            newState,
            result.result_key ?? null,
            busyMs,
            now,
            result.job_id
          );
        } else {
          sql.exec(
            `UPDATE jobs SET state=?, attempts = MAX(0, attempts - ?), busy_ms = busy_ms + ?,
                             updated_at=?,
                             terminal_reason = COALESCE(?, terminal_reason), terminal_diagnostic=?,
                             size_excluded_routes=?, quota_excluded_routes=?,
                             response_timeout_routes=?, route_turns=?
             WHERE id=?`,
            newState,
            attemptRefund,
            busyMs,
            now,
            newState !== "failed" ? null
              : isQuotaRejection || isSizeRejection && quotaExcluded.size > 0
                ? (job.purpose === "topic-tags:tagger"
                    ? "tag_quota_recovery_exhausted" : "quota_recovery_exhausted")
                // Every route had its turn and smaller packets could help (review/78 §4.1).
                : turnKind && splitWorthy(afterFailure) ? "split_required"
                : isContentPolicyViolation ? "content_policy_violation"
                : /^[a-z0-9_]{1,60}$/.test(result.failure_class || "")
                  ? `provider_${result.failure_class}` : null,
            newState === "failed" ? JSON.stringify({
              outcome: result.outcome,
              status: Number.isInteger(result.provider_status_code)
                ? result.provider_status_code : null,
              failure_class: /^[a-z0-9_]{1,60}$/.test(result.failure_class || "")
                ? result.failure_class : null,
              route_id: job.lease_route_id || null,
              model: leasedModel || null,
              attempts: job.attempts,
            }) : null,
            nextSizeExcludedRoutes,
            nextQuotaExcludedRoutes,
            nextResponseTimeoutRoutes,
            nextRouteTurns,
            result.job_id
          );
        }
        this._leaseDelete(result.job_id);
        settledCount += 1;
        if (newState === "completed") completedCount += 1;
        if (newState === "failed") failedCount += 1;

        // Settle the route's provisional reservation and decay its throttle state on success.
        // Window identities stay at claim time for refunds. Google's input ledger separately
        // keeps pending leases charged and settles them at response end, so payload/gateway
        // delays cannot release a reservation before the provider has consumed it.
        if (job.lease_route_id) {
          const observedTotal =
            result.observed_input_tokens != null && result.observed_output_tokens != null
              ? result.observed_input_tokens + result.observed_output_tokens
              : null;
          // Prefer the amount actually persisted at claim time: it is what was added to
          // provisional_reservation, so releasing anything else drifts the two apart.
          const reservation =
            Number(job.token_reservation) > 0
              ? Number(job.token_reservation)
              : (result.token_reservation ?? observedTotal ?? 0);
          // A request the provider never served consumed none of OUR quota, so the rpm/rpd slot
          // and the token budget it reserved at claim time must be given back -- otherwise a
          // route that is merely upstream-saturated bleeds its own daily allowance one rejected
          // request at a time. Observed live 2026-09-09: openrouter_google_gemma_4_31b_it_free
          // had burned 75 rpd slots against 19 `upstream_capacity` rejections and zero completions.
          //
          // Deliberately excludes own_rpm / own_rpd / own_tpm (those rejections are proof we DID
          // reach our limit, so the counters are correct and must stand) and unknown_429 (we
          // cannot show it was not ours, so we stay conservative and keep the charge).
          // A 2xx content filter reports a served response and can consume input tokens, unlike
          // an explicit policy 4xx. Settle observed usage (or the reservation if unknown).
          const nonConsuming = result.outcome === "deferred_late" ||
            (!isResponseTimeout &&
              !(isContentPolicyViolation && status >= 200 && status < 300) &&
              (isPromptCap || NON_CONSUMING_FAILURE_CLASSES.has(result.failure_class || "")));
          const settledUsage = nonConsuming ? 0 : (observedTotal ?? reservation);
          // A success folds release, settle-to-actual and the backoff reset into ONE routes
          // UPDATE per route per batch (flushSuccess; each statement on the same row is a
          // separate billed row).
          if (result.outcome !== "success") {
            flushSuccess(job.lease_route_id);
            // A reply the provider served and measured (a length-truncated route_max reply, an
            // empty or invalid structured reply) consumed real tokens, often more than the
            // reservation. Settle the token bucket to that measure, as a success does, so the
            // next claim does not see capacity the call already used; the reply is still not
            // stored.
            const servedRoute = this._dispatchLimits()?.routes_by_id?.[job.lease_route_id];
            const servedDelta =
              !nonConsuming && observedTotal != null && Number(servedRoute?.tpm) > 0
                ? reservation - observedTotal
                : 0;
            const rollingRoute = quotaAccountingMode(servedRoute) === "rolling";
            const servedRow = rollingRoute ? this._routeRow(job.lease_route_id) : null;
            const inputLedger = servedRow ? { input_window_json: servedRow.input_window_json } : null;
            const inputWindowJson = inputLedger
              ? settleInputWindow(
                  { ...servedRoute, ...inputLedger }, job, result, now, nonConsuming
                )
              : "[]";
            const tpdRelease = nonConsuming ? reservation : observedTotal != null ? reservation - observedTotal : 0;
            const filterWindowDelta = isContentPolicyViolation && !nonConsuming &&
              Number(servedRoute?.tpm) > 0 ? servedDelta : 0;
            this._mutateRoute(job.lease_route_id, row => {
              row.provisional_reservation = Math.max(0, row.provisional_reservation - reservation);
              row.settled_usage += settledUsage;
              row.tpd_used = Math.max(0, row.tpd_used - tpdRelease);
              row.full_token_budget += servedDelta;
              if (row.tpm_window_start === job.reservation_tpm_window_start) {
                row.tpm_reserved = Math.max(0, row.tpm_reserved - filterWindowDelta);
              }
              if (inputLedger) row.input_window_json = inputWindowJson;
            }, () => sql.exec(
              `UPDATE routes SET
                 provisional_reservation = MAX(0, provisional_reservation - ?),
                 settled_usage = settled_usage + ?,
                 tpd_used = MAX(0, tpd_used - ?),
                 full_token_budget = full_token_budget + ?,
                 tpm_reserved = CASE WHEN tpm_window_start = ? THEN MAX(0, tpm_reserved - ?)
                                     ELSE tpm_reserved END,
                 input_window_json = CASE WHEN ? THEN ? ELSE input_window_json END
               WHERE route_id = ?`,
              reservation,
              settledUsage,
              tpdRelease,
              servedDelta,
              job.reservation_tpm_window_start,
              filterWindowDelta,
              inputLedger ? 1 : 0, inputWindowJson,
              job.lease_route_id
            ));
          }
          if (nonConsuming && result.outcome !== "success") {
            const catalogRoute = this._dispatchLimits()?.routes_by_id?.[job.lease_route_id];
            // Uncapped refill (2026-09-13 redesign, see pacing.js) -- refunding a reservation
            // that was never consumed no longer clamps at `tpm * FULL_TOKEN_BUDGET_WINDOWS`; it
            // just gives the tokens back, same as ordinary refill.
            if (Number(catalogRoute?.tpm) > 0) {
              // Refund each windowed counter only when the route's CURRENT window is still the
              // one this reservation actually counted against at claim time -- claimDispatchWindow
              // persists that identity onto the job row. A route can roll its rpm/rpd/tpm window
              // between claim and this refund (a slow provider call spanning a window boundary is
              // enough), and unconditionally decrementing would then undercount a NEWER
              // reservation with nothing to do with this one (CodeRabbit, 2026-09-13). No such
              // risk for full_token_budget: it is a continuously-refilling bucket, not a
              // discrete window-keyed counter, so giving tokens back is always correct regardless
              // of how much time has passed.
              this._mutateRoute(job.lease_route_id, row => {
                if (row.rpm_window_start === job.reservation_rpm_window_start) {
                  row.rpm_count = Math.max(0, row.rpm_count - 1);
                }
                if (row.rpd_day_key === job.reservation_rpd_day_key) {
                  row.rpd_count = Math.max(0, row.rpd_count - 1);
                }
                if (row.tpm_window_start === job.reservation_tpm_window_start) {
                  row.tpm_reserved = Math.max(0, row.tpm_reserved - reservation);
                }
                row.full_token_budget += reservation;
              }, () => sql.exec(
                `UPDATE routes SET
                   rpm_count = CASE WHEN rpm_window_start = ? THEN MAX(0, rpm_count - 1) ELSE rpm_count END,
                   rpd_count = CASE WHEN rpd_day_key = ? THEN MAX(0, rpd_count - 1) ELSE rpd_count END,
                   tpm_reserved = CASE WHEN tpm_window_start = ? THEN MAX(0, tpm_reserved - ?) ELSE tpm_reserved END,
                   full_token_budget = full_token_budget + ?
                 WHERE route_id = ?`,
                job.reservation_rpm_window_start,
                job.reservation_rpd_day_key,
                job.reservation_tpm_window_start,
                reservation,
                reservation,
                job.lease_route_id
              ));
            } else {
              this._mutateRoute(job.lease_route_id, row => {
                row.rpm_count = Math.max(0, row.rpm_count - 1);
                row.rpd_count = Math.max(0, row.rpd_count - 1);
              }, () => sql.exec(
                `UPDATE routes SET
                   rpm_count = MAX(0, rpm_count - 1),
                   rpd_count = MAX(0, rpd_count - 1)
                 WHERE route_id = ?`,
                job.lease_route_id
              ));
            }
          }

          if (result.outcome === "success") {
            // The whole success settlement, accumulated for flushSuccess, in order of meaning:
            //  1. release the claim-time provisional reservation and record settled usage;
            //  2. settle the reservation to what the provider actually counted. The reservation
            //     is a forecast (calibration.js); without this a job that reserved 15k and used 5k
            //     kept the route's token bucket 10k short. A positive delta refunds, a negative one
            //     debits. _applyProvisionalReservation adds a reservation to the rolling per-minute
            //     window only when it fits in one window (reservation <= tpm), so the window is
            //     adjusted only for reservations it holds, and only while it is still that window;
            //  3. a successful call proves the route healthy -- clear every backoff signal.
            const catalogRoute = this._dispatchLimits()?.routes_by_id?.[job.lease_route_id];
            const routeTpm = Number(catalogRoute?.tpm);
            const delta =
              routeTpm > 0 && observedTotal != null ? reservation - observedTotal : 0;
            this._learnTokenizerOffset(job, result, catalogRoute, now);
            let pending = pendingSuccess.get(job.lease_route_id);
            if (!pending) {
              pending = { reservation: 0, settledUsage: 0, budgetDelta: 0,
                windowDeltas: new Map(), dailyDelta: 0, maxObservedInput: 0,
                completedAt: 0, inputSettlements: [] };
              pendingSuccess.set(job.lease_route_id, pending);
            }
            if (quotaAccountingMode(catalogRoute) === "rolling") {
              pending.inputSettlements.push({ job, result });
            }
            pending.reservation += reservation;
            pending.settledUsage += settledUsage;
            pending.budgetDelta += delta;
            pending.dailyDelta += observedTotal != null ? reservation - observedTotal : 0;
            pending.lastStatus = result.provider_status_code ?? 200;
            const providerCfg = this._dispatchLimits()?.providers?.[catalogRoute?.provider];
            if (providerCfg?.rpm_counted_from === "completion") {
              const endedAt = Number.isFinite(result.actual_end_at) ? result.actual_end_at : now;
              pending.completedAt = Math.max(pending.completedAt, Math.min(endedAt, now));
            }
            pending.maxObservedInput = Math.max(
              pending.maxObservedInput,
              Number(result.observed_input_tokens) || 0
            );
            if (routeTpm > 0 && delta !== 0) {
              const w = job.reservation_tpm_window_start;
              pending.windowDeltas.set(w, (pending.windowDeltas.get(w) ?? 0) + delta);
            }
          } else if (
            result.provider_status_code === 402 ||
            result.failure_class === "payment_required"
          ) {
            // Payment required / provider quota exhausted -- a billing-layer signal no amount of
            // rpm/rpd/tpm pacing fixes, so force the route unavailable via blocked_until (see
            // pacing.js's paymentRequiredBackoffUntil) instead of letting every future tick keep
            // re-attempting and re-failing against it. Also fires for a 429 the classifier reads
            // as payment_required (zero-provisioned-limit, insufficient-budget) -- authorizeRetry
            // already sets this same cooldown on the attempt that discovered it, but a job whose
            // very first attempt already exceeded its 429 retry budget skips authorizeRetry
            // entirely, so this path is the only one that would otherwise catch it (CodeRabbit,
            // 2026-09-13).
            const ledger = this._getOrCreateRouteLedger(job.lease_route_id, now, {});
            const newStreak = (ledger.payment_required_streak || 0) + 1;
            this._updateRoute(job.lease_route_id, {
              payment_required_streak: newStreak, blocked_until: paymentRequiredBackoffUntil(newStreak, now),
              last_provider_status: result.provider_status_code ?? 429,
            });
          } else if (isRouteUnavailable) {
            // A retired model or invalid credential does not come back on a 5xx minute scale.
            // Block the route for ROUTE_UNAVAILABLE_BLOCK_SECONDS so sibling jobs stop being
            // admitted onto it; once the block lapses a single attempt re-probes it.
            const blockedUntil = now + this._routeUnavailableBlockMs();
            const catalogRoute = this._dispatchLimits()?.routes_by_id?.[job.lease_route_id];
            const provider = catalogRoute?.provider;
            const accountId = catalogRoute?.account_id;
            const isAccountScope =
              result.scope === "account" ||
              result.provider_status_code === 401 ||
              result.provider_status_code === 403;

            if (isAccountScope && provider) {
              for (const [otherRouteId, otherRoute] of Object.entries(
                this._dispatchLimits()?.routes_by_id || {}
              )) {
                if (
                  otherRoute.provider === provider &&
                  (!accountId || otherRoute.account_id === accountId)
                ) {
                  this._getOrCreateRouteLedger(otherRouteId, now, {});
                  this._updateRoute(otherRouteId, {
                    maxBlockedUntil: blockedUntil, last_provider_status: result.provider_status_code ?? null,
                    last_failure_class: result.failure_class,
                  });
                }
              }
            } else {
              this._updateRoute(job.lease_route_id, {
                maxBlockedUntil: blockedUntil, last_provider_status: result.provider_status_code ?? null,
                last_failure_class: result.failure_class,
              });
            }
          } else if (isPromptCap) {
            // A rejected size is an upper bound, not an exact published limit. Keep short
            // traffic alive and stop admitting this size or larger on the affected route.
            // Review/69: with the gate on, a counted refusal writes the provider-token cap;
            // uncounted (and gate-off) refusals keep the legacy raw-estimate cap.
            const leaseRoute = this._dispatchLimits()?.routes_by_id?.[job.lease_route_id];
            this._learnTokenizerOffset(job, result, leaseRoute, now);
            const countedCap = this._tokenCountAdmissionEnabled() && leaseRoute
              ? this._jobCalibration({ ...leaseRoute, route_id: job.lease_route_id }, job)
                  .countedTokens : null;
            if (countedCap != null) {
              const tokenCapValue = Math.max(1, countedCap - 1);
              this._mutateRoute(job.lease_route_id, row => {
                const keep = row.prompt_cap_tokens > 0 &&
                  now - row.prompt_cap_tokens_at <= LEARNED_CEILING_TTL_MS &&
                  row.prompt_cap_tokens <= tokenCapValue;
                if (!keep) {
                  row.prompt_cap_tokens = tokenCapValue;
                  row.prompt_cap_tokens_at = now;
                }
                row.last_provider_status = result.provider_status_code;
                row.last_failure_class = result.failure_class;
              }, () => sql.exec(
                `UPDATE routes SET
                   prompt_cap_tokens_at = CASE
                     WHEN prompt_cap_tokens > 0 AND ? - prompt_cap_tokens_at <= ?
                       AND prompt_cap_tokens <= ?
                     THEN prompt_cap_tokens_at ELSE ? END,
                   prompt_cap_tokens = CASE
                     WHEN prompt_cap_tokens > 0 AND ? - prompt_cap_tokens_at <= ?
                       AND prompt_cap_tokens <= ?
                     THEN prompt_cap_tokens ELSE ? END,
                   last_provider_status = ?, last_failure_class = ? WHERE route_id = ?`,
                now, LEARNED_CEILING_TTL_MS, tokenCapValue, now,
                now, LEARNED_CEILING_TTL_MS, tokenCapValue,
                tokenCapValue, result.provider_status_code,
                result.failure_class, job.lease_route_id
              ));
            } else {
            const cap = Math.max(1, Number(job.input_token_estimate) - 1);
            this._mutateRoute(job.lease_route_id, row => {
              const keepExisting = row.prompt_cap_estimate > 0 &&
                now - row.prompt_cap_at <= LEARNED_CEILING_TTL_MS &&
                row.prompt_cap_estimate <= cap;
              if (!keepExisting) {
                row.prompt_cap_estimate = cap;
                row.prompt_cap_at = now;
              }
              row.last_provider_status = result.provider_status_code;
              row.last_failure_class = result.failure_class;
            }, () => sql.exec(
              `UPDATE routes SET
                 prompt_cap_at = CASE
                   WHEN prompt_cap_estimate > 0 AND ? - prompt_cap_at <= ?
                     AND prompt_cap_estimate <= ?
                   THEN prompt_cap_at ELSE ? END,
                 prompt_cap_estimate = CASE
                   WHEN prompt_cap_estimate > 0 AND ? - prompt_cap_at <= ?
                   THEN MIN(prompt_cap_estimate, ?) ELSE ? END,
                 last_provider_status = ?, last_failure_class = ? WHERE route_id = ?`,
              now, LEARNED_CEILING_TTL_MS, cap, now,
              now, LEARNED_CEILING_TTL_MS, cap, cap,
              result.provider_status_code, result.failure_class, job.lease_route_id
            ));
            }
          } else if (isRouteInputLimit) {
            // The route stays selectable for every other job: this job carries its own exclusion
            // (jobs.size_excluded_routes), so a rejection of one large packet no longer stands the
            // route down for the small ones behind it.
            const rejectedRoute = this._dispatchLimits()?.routes_by_id?.[job.lease_route_id];
            this._learnTokenizerOffset(job, result, rejectedRoute, now);
            const rejectedCal = rejectedRoute
              ? this._jobCalibration(
                  { ...rejectedRoute, route_id: job.lease_route_id }, job)
              : null;
            // Review/69: a counted refusal records the count itself (provider tokens);
            // the scaled estimate is the uncounted/gate-off fallback.
            const rejectedInput = rejectedCal?.tokenCountAdmission
              && rejectedCal.countedTokens != null
              ? rejectedCal.countedTokens
              : rejectedRoute
                ? scaledInputTokens(job.input_token_estimate, rejectedCal.inputRatio)
                : Number(job.input_token_estimate) || 0;
            this._mutateRoute(job.lease_route_id, row => {
              row.last_provider_status = result.provider_status_code ?? null;
              row.last_failure_class = result.failure_class;
              row.input_rejected_min = row.input_rejected_min > 0 && now - row.input_rejected_at <= LEARNED_CEILING_TTL_MS
                ? Math.min(row.input_rejected_min, rejectedInput) : rejectedInput;
              row.input_rejected_at = now;
            }, () => sql.exec(
              `UPDATE routes SET last_provider_status = ?, last_failure_class = ?,
                 input_rejected_min = CASE
                   WHEN input_rejected_min > 0 AND ? - input_rejected_at <= ?
                   THEN MIN(input_rejected_min, ?) ELSE ? END,
                 input_rejected_at = ?
               WHERE route_id = ?`,
              result.provider_status_code ?? null,
              result.failure_class,
              now, LEARNED_CEILING_TTL_MS, rejectedInput, rejectedInput, now,
              job.lease_route_id
            ));
          } else if (isTransientRouteFailure && !isUpstreamClass) {
            // A final HTTP failure or our confirmed response deadline: temporarily remove only
            // this route from capacity ranking so other accounts can drain while it recovers.
            this._updateRoute(job.lease_route_id, {
              maxBlockedUntil: blockedUntil, last_provider_status: result.provider_status_code ?? null,
            });
          } else if (isUpstreamClass) {
            // The 404 function-not-found shape is upstream capacity too, but uses this branch so
            // it gets the upstream-capacity retry budget/cooldown rather than the shorter 5xx
            // budget. The other shape -- a 2xx carrying no usable completion (c7a1a6c: "a 2xx
            // with no completion is not a success") -- reaches here as well. Without this branch
            // either saturated route could be reselected on the very next tick and burn through
            // the retry budget back to back instead of backing off between attempts.
            const ledger = this._getOrCreateRouteLedger(job.lease_route_id, now, {});
            // A saturated route already cooling down is not escalated again: authorizeRetry just
            // advanced the ladder for this very call (it hands the declined 429 back here), and
            // calls in flight when the cooldown began would otherwise each climb a rung too.
            const alreadyCooling =
              result.failure_class === "upstream_capacity" &&
              Number(ledger.blocked_until) > now;
            const streak = (ledger.upstream_capacity_streak || 0) + (alreadyCooling ? 0 : 1);
            const failedRoute = this._dispatchLimits().routes_by_id?.[job.lease_route_id];
            // A location refusal (#2672, classify.js) follows the invocation's Cloudflare location,
            // not the route: the same seconds-scale Google cooldown, never the saturated ladder.
            // Consecutive refusals still climb the route health ladder (capacity class) below.
            const googleAvailability = failedRoute?.provider === "gemini" &&
              ([500, 503].includes(result.provider_status_code) ||
                result.rule_id === GOOGLE_LOCATION_RULE_ID);
            const nextBlock = googleAvailability
              ? this._googleGemmaAvailabilityBlockedUntil(streak, now, result.retry_after_seconds)
              : this._upstreamCapacityBlockedUntil(
                  streak, now, result.failure_class === "upstream_capacity"
                );
            this._updateRoute(job.lease_route_id, {
              upstream_capacity_streak: streak,
              maxBlockedUntil: alreadyCooling
                ? (googleAvailability && Number.isFinite(result.retry_after_seconds) &&
                    result.retry_after_seconds > 0 ? now + result.retry_after_seconds * 1000 : 0)
                : nextBlock,
              last_provider_status: result.provider_status_code ?? null,
            });
          } else if (result.provider_status_code != null) {
            this._updateRoute(job.lease_route_id, { last_provider_status: result.provider_status_code });
          }

          // The route health ladder, after the class-specific cooldowns above: it only ever
          // lengthens a route's blocked_until, and a success clears both together.
          this._settleRouteHealth(job.lease_route_id, result.outcome, healthClass, now, {
            failureClass: result.failure_class, status, jobId: job.id,
            startedAt: result.actual_start_at,
          });

          // Unit 7 calibration, now a bounded recent window of input ratios and output sizes
          // (calibration.js) rather than a never-decreasing total.
          if (result.outcome === "success") this._recordGemmaPacking(job, result, now);
          if (observedTotal != null) {
            this._calibrateEstimate(job.lease_route_id, job.prompt_family, observedTotal, now, {
              jobId: job.id,
              inputEstimate: job.input_token_estimate,
              observedInput: result.observed_input_tokens,
              observedOutput: result.observed_output_tokens,
            });
          }
        }
      }

      for (const routeId of [...pendingSuccess.keys()]) flushSuccess(routeId);
      for (const cell of failureCells.values()) {
        this._recordRouteFailure(sql, now, cell.route_id, cell.failure_class, cell.last_status,
          { sentMaxTokens: cell.last_max_tokens_sent, outputTokens: cell.last_output_tokens },
          { count: cell.count, maxOutput: cell.max_output_tokens });
      }
      this._writeAttemptUsage(usageCells, now);

      if (requeuedCount > 0 || completedCount > 0 || failedCount > 0) {
        // One scheduler write per completeBatch, not per requeued job (see the queued-counter
        // note in _initSchema).
        this._stageSchedulerSet(
          `queued_job_count = queued_job_count + ?,
           completed_today = completed_today + ?, failed_today = failed_today + ?,
           retried_today = retried_today + ?`,
          requeuedCount,
          completedCount,
          failedCount,
          requeuedCount
        );
      }

      let bundleClosed = false;
      if (settledCount > 0) {
        if (this._leasedInBundle(bundleId) === 0) {
          // Removed, not marked 'completed' (P3): nothing reads a finished bundle. A late
          // duplicate completeBatch for it fails the execution-token check and no-ops -- every
          // job's lease was already settled. Written by this transaction's accounting UPDATE.
          this._deleteActiveBundle(bundleId);
          bundleClosed = true;
        }
      }
      // review/58 WP4: a bundle that stays open counts only its unsettled calls, and remembers
      // which jobs it has reported. Rides the accounting UPDATE (active_bundles_json): no extra
      // billed row. With the switch off a final completeBatch leaves the entry as it always did.
      const reported = processed.size - (Array.isArray(bundle.settled_job_ids)
        ? new Set(bundle.settled_job_ids.map(String)).size : 0);
      if (!bundleClosed && reported > 0 && (partial || early.enabled)) {
        this._setActiveBundle(bundleId, {
          ...bundle,
          active_call_count: Math.max(0, (Number(bundle.active_call_count) || 0) - settledCount),
          settled_job_ids: [...processed].slice(-SETTLED_JOB_IDS_MAX),
          partial_flushes: partialFlushes + (partial ? 1 : 0),
        });
      }
      // Charge the day's partial-row ledger the worst case for a partial that wrote (on the same
      // accounting row). A retried partial that only repeated settled jobs wrote nothing.
      if (partial && reported > 0) {
        this._stageSchedulerSet("early_release_json = ?", JSON.stringify({
          utc_day: rowsView.today,
          partial_rows: rowsView.partialRowsToday + PARTIAL_ROWS_WORST,
        }));
      }
      return {
        accepted: true,
        settled: settledCount,
        duplicates: duplicateCount,
        bundle_closed: bundleClosed,
      };
    });
  }

  /** Correlate only within a live, lease-validated job generation. No payload/ledger scans. */
  _recordGemmaPacking(job, result, now) {
    const catalog = this._dispatchLimits();
    const route = catalog.routes_by_id?.[job.lease_route_id];
    const model = this._modelForRoute(job.lease_route_id);
    const input = result.observed_input_tokens;
    const output = result.observed_output_tokens;
    if (!Number.isFinite(output) || output < 0) return;
    if (!String(model).startsWith("google/gemma-4-") || !Number.isFinite(input) || input <= 0 ||
        !Number.isFinite(job.input_token_estimate) || job.input_token_estimate < 200) return;
    const policy = jobPolicy(job);
    const models = new Set((Array.isArray(policy.allowed_models) ? policy.allowed_models : [])
      .filter(m => typeof m === "string")
      .map(m => canonicalModelName(m, catalog)));
    if (models.size !== 1 || !models.has(model) || policy.backup_models?.length) return;
    const googleRoutes = [...new Set([
      ...quotaExcludedRoutes(job), ...sizeExcludedRoutes(job),
    ])].filter(id =>
      catalog.routes_by_id?.[id]?.provider === "gemini" && this._modelForRoute(id) === model);
    const recovered = route?.provider === "nvidia" && googleRoutes.length > 0;
    if (route?.provider !== "gemini" && !recovered) return;
    const key = `gemma-size:${model}:${job.prompt_family}`;
    const prior = this._estimateRow(key)?.recent_observed_summary;
    let baseline = null;
    if (recovered && input + output > GEMMA_COMBINED_TARGET &&
        gemmaPackingStatus(prior).input_estimate_target == null) {
      for (const id of catalog.model_routes_map?.[model] || []) {
        const candidate = catalog.routes_by_id[id];
        if (!candidate || candidate.provider !== "gemini" || !candidate.free ||
            (candidate.rpd != null && Number(candidate.rpd) === 0)) continue;
        const limit = this._packingRouteLimit(id, model, job.prompt_family, now).limit;
        if (limit != null) baseline = baseline == null ? limit : Math.min(baseline, limit);
      }
    }
    const state = recordGemmaPacking(prior, {
      id: `${job.id}:${job.request_digest}`,
      estimate: job.input_token_estimate,
      input, output,
      overflow: recovered && input + output > GEMMA_COMBINED_TARGET,
    }, baseline);
    if (this._estimateRow(key)) {
      this._updateEstimate(key, { sampleCount: state.samples.length, summary: JSON.stringify(state), now });
    } else {
      this._insertEstimate(key, 0, state.samples.length, JSON.stringify(state), now);
    }
    if (recovered) console.info(JSON.stringify({
      event: "gemma_correlated_size_outcome", job_id: job.id, request_digest: job.request_digest,
      model, prompt_family: job.prompt_family, google_route_ids: googleRoutes,
      route_id: job.lease_route_id, actual_start_at: result.actual_start_at,
      actual_end_at: result.actual_end_at,
      input_token_estimate: job.input_token_estimate, observed_input_tokens: input,
      observed_output_tokens: output, observed_total_tokens: input + output,
      correlated_size_overflow: input + output > GEMMA_COMBINED_TARGET,
      input_estimate_target: state.target,
    }));
  }

  /** Unit 7: never decrease an existing margin; insert the configured floor as the first
   * observation for a route:model:prompt_family key. `model` is looked up from the route's own
   * lease, since jobs does not itself store the resolved model name. */
  _calibrateEstimate(routeId, promptFamily, observedTotal, now, sample = {}) {
    const sql = this._getSql();
    const model = this._modelForRoute(routeId);
    const key = this._estimatesKey(
      { ...(this._dispatchLimits()?.routes_by_id?.[routeId] || {}), route_id: routeId },
      model,
      promptFamily
    );
    const existing = this._estimateRow(key);
    const parsed = parseCalibrationSummary(existing?.recent_observed_summary);
    // Once the window is full, persist only a deterministic 1-in-CALIBRATION_SAMPLE_EVERY sample
    // (by job id): each estimates UPDATE is a billed row per completion, and a full 32-sample
    // p95 window stays representative when refreshed at a quarter of the rate. The window is
    // filled at full rate first, so new routes/prompt families still converge quickly.
    if (
      existing &&
      parsed.r.length >= CALIBRATION_WINDOW &&
      parsed.o.length >= CALIBRATION_WINDOW &&
      sampleBucket(sample.jobId, CALIBRATION_SAMPLE_EVERY) !== 0
    ) {
      return;
    }
    const summary = JSON.stringify(recordCalibrationSample(parsed, sample));
    // margin_tokens stays a high-water mark for diagnostics only; admission no longer reads it.
    if (!existing) {
      this._insertEstimate(key, Math.max(observedTotal, this._estimateFloor()), 1, summary, now);
      return;
    }
    this._updateEstimate(key, { marginFloor: observedTotal, addSample: true, summary, now });
  }

  _modelForRoute(routeId) {
    const catalog = this._dispatchLimits();
    const primary = modelForRouteId(routeId, catalog);
    if (primary) return primary;
    const modelRoutesMap = catalog?.model_routes_map || {};
    for (const [model, routeIds] of Object.entries(modelRoutesMap)) {
      if (Array.isArray(routeIds) && routeIds.includes(routeId)) {
        return model;
      }
    }
    return catalog?.routes_by_id?.[routeId]?.model || catalog?.routes_by_id?.[routeId]?.upstream_model || routeId;
  }

  // ---------------------------------------------------------------------------------------
  // B2-only payload storage and bounded cleanup.
  // ---------------------------------------------------------------------------------------

  /** At most `limit` terminal (completed/failed) jobs older than COMPLETED_RETENTION_DAYS,
   * transitioned to purge_pending so the caller (executor Worker, which already holds B2
   * credentials) can delete their B2 payload/result keys and then confirm via confirmPurge. Never
   * performs an unbounded scan -- bounded by `limit`, same discipline as pollBatch's chunking. */
  /**
   * Exact queued-count recount, called hourly by the scheduled cleanup (index.js): heals any
   * transition the explicit deltas miss and direct Data Studio edits. Deliberately NOT on a
   * per-tick path -- it reads one index entry per queued job, so it scales with queue depth.
   * Writes one row, and only when the stored count has drifted.
   */
  async recountQueuedJobs() {
    const sql = this._getSql();
    if (this._readRowsWrittenToday() >= this._enqueueRowStop()) {
      this._logRowBudgetStop("queued_recount");
      return { queued: null, skipped: true };
    }
    return this._transactionSync(() => {
      this._ensureQueuedJobCounter();
      this._retireLegacyJobModelsIndex();
      const actual = [...sql.exec("SELECT COUNT(*) AS n FROM jobs WHERE state = 'queued'")][0]?.n || 0;
      const scheduler = [...sql.exec(
        `SELECT queued_job_count, jobs_ingested_today, completed_today, failed_today,
                retried_today, hourly_burndown_json, compact_group_cursor_json, recovery_stats_json
           FROM scheduler WHERE id = 1`
      )][0] || {};
      // The cached pending breakdown adds the counter's change since it was read, so a repair of
      // the counter must not read as a change in the queue.
      if (Number(scheduler.queued_job_count) !== Number(actual)) {
        sql.exec("UPDATE scheduler SET stats_pending_json = '{}' WHERE id = 1");
      }
      const hour = Math.floor(Date.now() / 3_600_000) * 3_600_000;
      let history = [];
      try {
        const parsed = JSON.parse(scheduler.hourly_burndown_json || "[]");
        if (Array.isArray(parsed)) history = parsed;
      } catch {
        history = [];
      }
      const point = {
        timestamp: hour,
        queued: actual,
        completed: Number(scheduler.completed_today) || 0,
        ingested: Number(scheduler.jobs_ingested_today) || 0,
        failed: Number(scheduler.failed_today) || 0,
        retried: Number(scheduler.retried_today) || 0,
      };
      const latest = history[history.length - 1];
      let nextHistory = history;
      if (latest?.timestamp !== hour) {
        nextHistory = [...history, point].slice(-24);
      }
      const historyJson = JSON.stringify(nextHistory);
      sql.exec(
        `UPDATE scheduler SET queued_job_count = ?,
         hourly_burndown_json = ?
         WHERE id = 1 AND (queued_job_count <> ? OR hourly_burndown_json <> ?)`,
        actual,
        historyJson,
        actual,
        historyJson
      );
      let compactGroups = null;
      if (this._compactQueueEnabled()) {
        let after = null;
        try {
          const cursor = JSON.parse(scheduler.compact_group_cursor_json || "null");
          const valid = key => Array.isArray(key) && key.length === 2 &&
            key.every(value => typeof value === "string");
          if (cursor && typeof cursor === "object" && valid(cursor.after) && valid(cursor.through)) {
            after = cursor;
          }
        } catch { /* Treat malformed operator-edited cursor as a fresh pass. */ }
        // Extra indexes add billed writes; unknown triggers could add unbounded side effects.
        const triggers = [...sql.exec(
          "SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='compact_groups' LIMIT 1"
        )];
        const multiplier = 1 + [...sql.exec("PRAGMA index_list(compact_groups)")]
          .filter(index => index.origin !== "pk").length;
        this._drainRowCount();
        const remaining = Math.floor(this._enqueueRowStop() - this._readRowsWrittenToday() - 1);
        const limit = Math.min(64, Math.floor(remaining / multiplier));
        if (!triggers.length && limit > 0) {
          compactGroups = pruneEmptyCompactGroups(sql, limit, after);
          const next = compactGroups.next === null ? null : JSON.stringify(compactGroups.next);
          if (next !== (scheduler.compact_group_cursor_json || null)) {
            this._stageSchedulerSet("compact_group_cursor_json = ?", next);
          }
        }
      }
      return { queued: actual, burndown_sampled: nextHistory !== history, compact_groups: compactGroups };
    });
  }

  async purgePendingBatch(limit) {
    const sql = this._getSql();
    // Cleanup is deferrable: past the enqueue threshold the backlog waits for tomorrow.
    if (this._readRowsWrittenToday() >= this._enqueueRowStop()) {
      this._logRowBudgetStop("retention_cleanup");
      return { jobs: [] };
    }
    const retentionDays = this._envInt("COMPLETED_RETENTION_DAYS", 38);
    const cutoff = Date.now() - retentionDays * 86_400_000;
    return this._transactionSync(() => {
      // Rows ALREADY in purge_pending come first, and are re-listed on every call until
      // confirmPurge actually removes them. Two ways a job gets there without this pass having
      // put it there: ackResults promoted it (the client consumed its result), or an earlier
      // cleanup run marked it and then died before confirmPurge -- a crash this method's own
      // idempotency contract promises to recover from. Selecting only completed/failed, as this
      // did originally, stranded both cases in purge_pending forever with their B2 objects
      // orphaned, because nothing else ever queries that state.
      const carriedOver = [...sql.exec(
        `SELECT id, payload_key, result_key FROM jobs
         WHERE state = 'purge_pending'
         ORDER BY updated_at ASC LIMIT ?`,
        limit
      )];

      const remaining = limit - carriedOver.length;
      let newlyEligible = [];
      if (remaining > 0) {
        // Query each terminal state independently so idx_jobs_state_updated_id can satisfy both
        // the age range and the per-state ordering. The old combined IN + ORDER BY query used a
        // temp B-tree and read the entire terminal history before returning this small batch.
        const completed = [...sql.exec(
          `SELECT id, payload_key, result_key, updated_at FROM jobs
           WHERE state = 'completed' AND updated_at < ?
           ORDER BY updated_at ASC, id ASC LIMIT ?`,
          cutoff,
          remaining
        )];
        const failed = [...sql.exec(
          `SELECT id, payload_key, result_key, updated_at FROM jobs
           WHERE state = 'failed' AND updated_at < ?
           ORDER BY updated_at ASC, id ASC LIMIT ?`,
          cutoff,
          remaining
        )];
        newlyEligible = mergeSortedRows(
          completed,
          failed,
          remaining,
          (left, right) => left.updated_at - right.updated_at || left.id.localeCompare(right.id)
        );
      }

      if (newlyEligible.length > 0) {
        const now = Date.now();
        for (const chunk of this._chunks(newlyEligible.map((r) => r.id))) {
          const placeholders = chunk.map(() => "?").join(",");
          sql.exec(
            `UPDATE jobs SET state='purge_pending', updated_at=? WHERE id IN (${placeholders})`,
            now,
            ...chunk
          );
        }
      }

      const rows = [...carriedOver, ...newlyEligible];
      if (rows.length === 0) return { jobs: [] };
      return {
        jobs: rows.map((r) => ({ id: r.id, payload_key: r.payload_key, result_key: r.result_key })),
      };
    });
  }

  /**
   * Consumption ack: the client has fetched these jobs' results, validated them, and durably
   * written them to the deferred registry (see write_deferred in citypods/compute/llm_deferred.py),
   * so neither the SQLite row nor the B2 payload/result objects are needed any more.
   *
   * Moves them straight to 'purge_pending', short-circuiting the COMPLETED_RETENTION_DAYS timer
   * that would otherwise hold a consumed job for 38 days; the executor's existing cleanup pass
   * then deletes the B2 keys and calls confirmPurge exactly as it does for aged-out jobs. This is
   * the trigger review/44's "Consumption ack" section describes -- retention by age remains only
   * as the backstop for a job that is never acked (a client that died between fetch and ack).
   *
   * Only a job in 'completed' is eligible. A 'failed' job is deliberately NOT ackable: the sweep's
   * schema-correction path still reads it, and a client must never be able to retire a job whose
   * result it could not validate. Unknown/ineligible ids are reported back rather than silently
   * ignored, so a caller can tell an accepted ack from a no-op.
   */
  async ackResults(jobIds) {
    if (!jobIds || jobIds.length === 0) return { acked: [], ignored: [] };
    const sql = this._getSql();
    // Optional: the client already persisted these results; refusing only defers the row's
    // release to retention cleanup.
    if (this._readRowsWrittenToday() >= this._optionalRowStop()) {
      this._logRowBudgetStop("result_ack");
      return { acked: [], ignored: [...jobIds] };
    }
    return this._transactionSync(() => {
      const acked = [];
      for (const chunk of this._chunks(jobIds)) {
        const placeholders = chunk.map(() => "?").join(",");
        const eligible = [...sql.exec(
          `SELECT id FROM jobs WHERE id IN (${placeholders}) AND +state = 'completed'`,
          ...chunk
        )].map((row) => row.id);
        if (eligible.length === 0) continue;
        for (const eligibleChunk of this._chunks(eligible)) {
          const marks = eligibleChunk.map(() => "?").join(",");
          sql.exec(
            `UPDATE jobs SET state='purge_pending', updated_at=? WHERE id IN (${marks})`,
            Date.now(),
            ...eligibleChunk
          );
          acked.push(...eligibleChunk);
        }
      }
      const ackedSet = new Set(acked);
      return { acked, ignored: jobIds.filter((id) => !ackedSet.has(id)) };
    });
  }

  /**
   * Consumption-based retirement (tier 3): delete the rows of COMPLETED jobs whose result the
   * caller has durably persisted AND whose B2 payload/result objects it has already deleted.
   * One billed row per job, versus ack (state change, 2) + cleanup's confirmPurge (1) plus two
   * Worker-side B2 delete subrequests on the plain-ack path.
   *
   * Safety is by consumption, never by age: a row is removed only when it is still `completed`
   * AND its result_key equals the one the caller consumed. A job superseded by an idempotent
   * replay after the caller's poll (queued again, or re-completed with a new result_key) is left
   * untouched, so a late retire can never delete work nobody has read. Jobs that are queued,
   * leased, or unknown are ignored. An item with `state: "failed"` (P6) retires a FAILED job the
   * same way: its terminal failure was recorded durably client-side, its payload deleted, and the
   * row goes only while still `failed` with the same `payload_key`. Schema correction needs a
   * `completed` source, so it never reads a failed row.
   */
  async retireConsumed(items) {
    if (!Array.isArray(items) || items.length === 0) return { retired: [], ignored: [] };
    const sql = this._getSql();
    if (this._readRowsWrittenToday() >= this._optionalRowStop()) {
      this._logRowBudgetStop("result_retire");
      return { retired: [], ignored: items.map((item) => item.id) };
    }
    return this._transactionSync(() => {
      const retired = [];
      const ignored = [];
      const wanted = new Map(items.map((item) => [item.id, item]));
      for (const chunk of this._chunks([...wanted.keys()])) {
        const placeholders = chunk.map(() => "?").join(",");
        // `+state` keeps the planner on the primary-key lookup; completed and failed rows are
        // distinguished per item below.
        const rows = [...sql.exec(
          `SELECT id, state, result_key, payload_key FROM jobs WHERE id IN (${placeholders})
             AND +state IN ('completed', 'failed')`,
          ...chunk
        )];
        const matchedCompleted = [];
        const matchedFailed = [];
        for (const row of rows) {
          const item = wanted.get(row.id);
          if (item.state === "failed") {
            // P6: a failed job whose terminal failure the caller recorded and whose payload it
            // deleted. Fenced on the payload_key it consumed; a job superseded after the poll is
            // queued/leased again (or re-enqueued with a new payload) and is left untouched.
            if (row.state === "failed" && row.payload_key && row.payload_key === item.payload_key) {
              matchedFailed.push(row.id);
            }
          } else if (row.state === "completed" && row.result_key && row.result_key === item.result_key) {
            matchedCompleted.push(row.id);
          }
        }
        for (const [state, matched] of [["completed", matchedCompleted], ["failed", matchedFailed]]) {
          for (const deleteChunk of this._chunks(matched)) {
            const marks = deleteChunk.map(() => "?").join(",");
            sql.exec(
              `DELETE FROM jobs WHERE id IN (${marks}) AND +state = '${state}'`,
              ...deleteChunk
            );
            retired.push(...deleteChunk);
          }
        }
      }
      const retiredSet = new Set(retired);
      for (const id of wanted.keys()) if (!retiredSet.has(id)) ignored.push(id);
      return { retired, ignored };
    });
  }

  /**
   * Consumer-reported rejection of a completed raw streamed reply (review/75). When the Worker
   * stores a raw `.sse` stream without parsing every delta frame, empty or invalid JSON replies
   * are only caught once the consumer assembles them. This requeues (or fails once its upstream
   * retry budget is exhausted) only if the row is still `completed` with the exact `result_key`,
   * and counts the failure against the route just like completeBatch's `replyProblem` path.
   */
  async rejectResult({ id, result_key: resultKey, failure_class: failureClass }) {
    const sql = this._getSql();
    const now = Date.now();
    return this._transactionSync(() => {
      const rows = [...sql.exec("SELECT * FROM jobs WHERE id = ?", id)];
      if (rows.length === 0) return { status: "ignored", reason: "not_found" };
      const job = rows[0];
      if (job.state !== "completed" || !job.result_key || job.result_key !== resultKey) {
        return { status: "ignored", reason: "stale" };
      }

      const routeId = job.lease_route_id || null;
      if (routeId) {
        this._recordRouteFailure(sql, now, routeId, failureClass, 200);
        const ledger = this._getOrCreateRouteLedger(routeId, now, {});
        const streak = (ledger.upstream_capacity_streak || 0) + 1;
        const nextBlock = this._upstreamCapacityBlockedUntil(streak, now, false);
        this._updateRoute(routeId, {
          upstream_capacity_streak: streak,
          maxBlockedUntil: nextBlock,
          last_provider_status: 200,
          last_failure_class: failureClass,
        });
      }

      const catalog = this._dispatchLimits();
      const turns = routeTurns(job);
      if (routeId) {
        const counts = { ...turns.get(routeId) };
        counts.invalid = (counts.invalid || 0) + 1;
        turns.set(routeId, counts);
      }
      const nextRouteTurns = turns.size > 0 ? JSON.stringify(Object.fromEntries(turns)) : null;
      const afterFailure = { ...job, route_turns: nextRouteTurns };
      // With no route on record there is no turn to use, so a bounded count stands in.
      const shouldRequeue = routeId
        ? this._routesOwingATurn(afterFailure, catalog, now).length > 0
        : (job.transient_retry_count || 0) < this._maxUpstreamCapacityRetries();

      if (shouldRequeue) {
        const nextTransientRetryCount = (job.transient_retry_count || 0) + 1;
        const queueModels = this._modelsToIndex(afterFailure);
        sql.exec(
          `UPDATE jobs SET state='queued', result_key=NULL, lease_token=NULL, lease_route_id=NULL,
                           lease_expires_at=NULL, bundle_id=NULL, transient_retry_count=?,
                           route_turns=?, queue_models=?, updated_at=?
           WHERE id=? AND state='completed' AND result_key=?`,
          nextTransientRetryCount,
          nextRouteTurns,
          JSON.stringify(queueModels),
          now,
          id,
          resultKey
        );
        this._indexQueuedJobModels(job, queueModels);
        this._stageSchedulerSet(
          "queued_job_count = queued_job_count + ?, retried_today = retried_today + ?, " +
          "completed_today = MAX(0, completed_today - 1)",
          1,
          1
        );
        return { status: "requeued", id, failure_class: failureClass };
      }

      const leasedModel = routeId ? modelForRouteId(routeId, catalog) : null;
      const terminalReason = routeId ? "split_required" : `provider_${failureClass}`;
      const diagnostic = JSON.stringify({
        outcome: "retryable_error",
        status: 200,
        failure_class: failureClass,
        route_id: routeId,
        model: leasedModel || null,
        attempts: job.attempts,
      });
      sql.exec(
        `UPDATE jobs SET state='failed', result_key=NULL, terminal_reason=?, route_turns=?,
                         terminal_diagnostic=?, updated_at=?
         WHERE id=? AND state='completed' AND result_key=?`,
        terminalReason,
        nextRouteTurns,
        diagnostic,
        now,
        id,
        resultKey
      );
      this._stageSchedulerSet(
        "failed_today = failed_today + ?, completed_today = MAX(0, completed_today - 1)",
        1
      );
      return { status: "failed", id, failure_class: failureClass, terminal_reason: terminalReason };
    });
  }

  /** Removes the SQLite rows for jobs whose B2 keys the caller has already deleted. Idempotent: a
   * crash after the B2 deletes but before this call merely repeats it on the next cleanup run. */
  async confirmPurge(jobIds) {
    if (!jobIds || jobIds.length === 0) return { purged: 0 };
    const sql = this._getSql();
    return this._transactionSync(() => {
      let purged = 0;
      for (const chunk of this._chunks(jobIds)) {
        const placeholders = chunk.map(() => "?").join(",");
        // No job_models delete: a purge_pending job was unindexed when it left 'queued' (cancel,
        // claim, or a failure path), and job_models has no job_id index to delete by.
        sql.exec(
          `DELETE FROM jobs WHERE id IN (${placeholders}) AND +state = 'purge_pending'`,
          ...chunk
        );
        purged += chunk.length;
      }
      return { purged };
    });
  }

  /** For the orphan sweep: which of these preassigned job ids were never actually accepted by
   * enqueueBatch. The executor deletes an orphaned B2 payload key only after confirming this. */
  async confirmNeverAccepted(jobIds) {
    if (!jobIds || jobIds.length === 0) return { neverAccepted: [] };
    const sql = this._getSql();
    const existingIds = new Set();
    for (const chunk of this._chunks(jobIds)) {
      const placeholders = chunk.map(() => "?").join(",");
      const rows = [...sql.exec(`SELECT id FROM jobs WHERE id IN (${placeholders})`, ...chunk)];
      for (const row of rows) existingIds.add(row.id);
    }
    return { neverAccepted: jobIds.filter((id) => !existingIds.has(id)) };
  }
}

// Every public async RPC tallies the rows its statements wrote once it finishes (see _getSql and
// _drainRowCount). Wrapping on the prototype keeps these real class methods -- Workers RPC only
// exposes prototype methods -- and covers any RPC added later without a per-method call.
for (const name of Object.getOwnPropertyNames(LLMSchedulerDO.prototype)) {
  if (name === "constructor" || name.startsWith("_")) continue;
  const descriptor = Object.getOwnPropertyDescriptor(LLMSchedulerDO.prototype, name);
  const original = descriptor?.value;
  if (typeof original !== "function" || original.constructor?.name !== "AsyncFunction") continue;
  Object.defineProperty(LLMSchedulerDO.prototype, name, {
    ...descriptor,
    value: {
      async [name](...args) {
        this._assertSchemaReady();
        return this._rowLogContext.run({ rows: 0 }, async () => {
          try {
            return await original.apply(this, args);
          } finally {
            this._drainRowCount();
            const rowsWritten = this._rowLogContext.getStore().rows + (this._rowsSinceLog || 0);
            this._rowsSinceLog = 0;
            const rowsRead = this._rowLogContext.getStore().read || 0;
            // Reads have their own daily limit, so a call that only read much is logged too.
            if (rowsWritten > 0 || rowsRead >= LOG_ROWS_READ_FROM) {
              let rowsWrittenToday = null;
              try {
                rowsWrittenToday = this._readRowsWrittenToday();
              } catch {
                // Preserve the RPC result if telemetry cannot read the scheduler row.
              }
              this._drainRowCount();
              console.log(JSON.stringify({
                event: "do_row_write_budget",
                rpc_method: name,
                rows_read: rowsRead,
                rows_written_delta: rowsWritten,
                rows_written_today: rowsWrittenToday,
                enqueue_stop: this._enqueueRowStop(),
                claim_stop: this._claimRowStop(),
                optional_stop: this._optionalRowStop(),
                account_safe_stop: this._accountRowsStop(),
              }));
            }
          }
        });
      },
    }[name],
  });
}
