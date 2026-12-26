/**
 * Cloudflare Worker for LLM Dispatch v2 (Ingress and Coordinator).
 * Pure validate-then-DO-RPC pass-through with zero B2 I/O on ingress.
 */

import DISPATCH_LIMITS from "./dispatch_limits.json" with { type: "json" };
import INGRESS_RESERVATIONS from "./ingress_reservations.json" with { type: "json" };
import { withTuning } from "./tuning.js";
import { LLMSchedulerDO } from "./coordinator.js";
import {
  validateEnqueueBatchRequest,
  validatePollBatchRequest,
  validateRetireBatchRequest,
  validateRejectResultRequest,
  validateResolveUnknownBatchRequest,
  validateSchemaRetryRequest,
  validatePauseRequest,
  validateResumeRequest,
  validateReserveRequest,
  canonicalJson,
  decisionBatchRequestDigest,
  sha256Hex,
} from "./protocol.js";
import { B2Client } from "./b2.js";
import { createBundleSettler, earlyReleaseConfigFromEnv } from "./early_release.js";
import { handlePlacedEgress } from "./placed_egress.js";
import { handleStreamHop } from "./stream_hop.js";
import { callAiGateway, upstreamCapacityFailure } from "./gateway.js";
import { apiShapeFor } from "./api_shapes.js";
import {
  gatewayNetworkFacts, networkProbeAllowed, observeBundleNetwork,
} from "./network_diagnostics.js";
import { classifyProviderFailure, GOOGLE_LOCATION_RULE_ID, googleQuotaDiagnostics } from "./classify.js";
import { parseProviderInputFacts } from "./calibration.js";
import { runProducerTriggers } from "./producer_trigger.js";
import {
  DO_ROWS_ACCOUNT_RESERVE as DO_ROWS_ACCOUNT_RESERVE_DEFAULT,
  DO_ROWS_WRITTEN_PLATFORM_LIMIT,
  ROWS_PER_INGRESS_WRITE_UNIT_LEGACY_INDEX,
} from "./write_budget.js";

export { LLMSchedulerDO };

// Cloudflare: simultaneous connections waiting for response headers per invocation (Free and Paid).
const MAX_INVOCATION_CONNECTIONS = 6;
const KARPO_CANARY_DIGESTS = {
  "karpo-9b-fp8": {
    smoke: { count: 2, digest: "6f713aceb69cb808651bb265294d855af0b729faaa10b61d031b06c544dc7b51" },
    envelope: { count: 128, digest: "a10133e476c08d2a5f78903ac8cbb288156fe052682945d59fa71c00f2e89ba2" },
  },
  "karpo-12b-fp8": {
    smoke: { count: 2, digest: "2da044ed1da954890e8e3f7a9c0735e1fd57dd1f853184a9fe677651512421f0" },
    envelope: { count: 128, digest: "f0fd1cfecd7f39b20c7a0174a2341031c12890f89ecbf463b01d9d0692365bb4" },
  },
};

/** One Karpo answer: a yes/no probability, or a grade's expected level with its distribution. */
function validDecisionAnswer(answer) {
  const within = (value, max) => typeof value === "number" && Number.isFinite(value) &&
    value >= 0 && value <= max;
  if (!answer || typeof answer !== "object" || Array.isArray(answer)) return false;
  const fields = Object.keys(answer).sort().join(",");
  if (fields === "noul") return within(answer.noul, 1);
  const levels = answer.probabilities;
  if (fields !== "probabilities,score" || !levels || typeof levels !== "object" ||
      Array.isArray(levels)) return false;
  const values = Object.values(levels);
  return values.length > 1 && values.length <= 32 && values.every(value => within(value, 1)) &&
    within(answer.score, values.length - 1);
}

function jsonResponse(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      ...extraHeaders,
    },
  });
}

function errorResponse(status, error, detail) {
  return jsonResponse({ error, detail }, status);
}

/**
 * Render a thrown value into a single string safe to pass as console.error's/errorResponse's
 * message. Cloudflare Workers Logs only reliably captures console.error's first STRING
 * argument -- an Error object passed as a second argument (the natural `console.error("x
 * failed", err)` pattern) is dropped from the exported log entirely, with no way to recover it
 * short of a code change (confirmed against a live 2026-08-18 coordinator_error incident: the
 * DO's own RPC trace showed outcome "ok" while the caller's catch block fired, and the deployed
 * logs carried nothing beyond the literal "enqueueBatch failed" call-site string, even after
 * adding a custom Logs field). Folding the real message/stack into the string argument, and
 * into the HTTP response body callers already log/print, means the actual cause survives
 * without needing dashboard access at all.
 */
function describeError(err) {
  if (err instanceof Error) {
    return `${err.name}: ${err.message}${err.stack ? `\n${err.stack}` : ""}`;
  }
  try {
    return String(err);
  } catch {
    return "unknown error (not stringifiable)";
  }
}

/** Fail fast when a deployment configuration would violate scheduler safety bounds. */
export function validateConfig(env) {
  const dispatchWindow = Number(env.DISPATCH_WINDOW_SECONDS || 25);
  const maxResponse = Number(env.MAX_RESPONSE_SECONDS || 720);
  const finalizationReserve = Number(env.FINALIZATION_RESERVE_SECONDS || 90);
  const leaseDuration = Number(env.LEASE_DURATION_SECONDS || 840);
  const cronLimit = Number(env.CRON_EXECUTION_LIMIT_SECONDS || 900);
  const cronTick = Number(env.CRON_TICK_SECONDS || 60);
  const maxBundlesPerDay = Number(env.MAX_BUNDLES_PER_UTC_DAY || 1000);
  const maxBundleJobs = Number(env.MAX_BUNDLE_JOBS || 4);
  const maxJobsPerModelClaim = Number(env.MAX_JOBS_PER_MODEL_CLAIM || maxBundleJobs);
  const maxConcurrentLanes = Number(env.MAX_CONCURRENT_ROUTE_LANES || 5);
  const maxJobsPerDay = Number(env.MAX_JOBS_PER_UTC_DAY || 5000);
  // Same fallback as the coordinator's _maxIngressWriteUnitsPerUtcDay, so an unset budget is judged
  // exactly as it would be enforced (and fails the row-budget check below).
  const maxIngressWriteUnits = Number(env.MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY || maxJobsPerDay * 4);
  const max5xxRetries = Number(env.MAX_5XX_RETRIES || 1);
  const max5xxBackoffSeconds = Number(env.MAX_5XX_BACKOFF_SECONDS || 300);
  const recoveryMinutes = Number(env.RECOVERY_INTERVAL_MINUTES ?? 0);
  if (!Number.isInteger(recoveryMinutes) || recoveryMinutes < 0 || recoveryMinutes > 1440) {
    throw new Error("Invalid config: RECOVERY_INTERVAL_MINUTES must be an integer from 0 to 1440");
  }

  if (dispatchWindow + maxResponse + finalizationReserve > leaseDuration) {
    throw new Error(
      `Invalid config: DISPATCH_WINDOW_SECONDS (${dispatchWindow}) + MAX_RESPONSE_SECONDS (${maxResponse}) + ` +
      `FINALIZATION_RESERVE_SECONDS (${finalizationReserve}) must be <= LEASE_DURATION_SECONDS (${leaseDuration})`
    );
  }

  // The bounded B2 result write runs after the call, inside the finalization reserve; the commit
  // needs the rest (review/58 §12.5). Checked when set; the compiled tuning always sets it.
  const resultWriteTimeout = Number(env.RESULT_WRITE_TIMEOUT_SECONDS);
  if (
    env.RESULT_WRITE_TIMEOUT_SECONDS !== undefined &&
    (!(resultWriteTimeout > 0) || resultWriteTimeout >= finalizationReserve)
  ) {
    throw new Error(
      `Invalid config: RESULT_WRITE_TIMEOUT_SECONDS (${resultWriteTimeout}) must be > 0 and < ` +
      `FINALIZATION_RESERVE_SECONDS (${finalizationReserve})`
    );
  }

  if (leaseDuration >= cronLimit) {
    throw new Error(
      `Invalid config: LEASE_DURATION_SECONDS (${leaseDuration}) must be < CRON_EXECUTION_LIMIT_SECONDS (${cronLimit})`
    );
  }

  const ticksPerDay = Math.floor(86400 / cronTick);
  if (maxBundlesPerDay >= ticksPerDay) {
    throw new Error(
      `Invalid config: MAX_BUNDLES_PER_UTC_DAY (${maxBundlesPerDay}) must be < implied ticks per day (${ticksPerDay})`
    );
  }

  if (
    !Number.isInteger(maxJobsPerModelClaim) ||
    maxJobsPerModelClaim < 1 ||
    maxJobsPerModelClaim > maxBundleJobs
  ) {
    throw new Error(
      `Invalid config: MAX_JOBS_PER_MODEL_CLAIM (${maxJobsPerModelClaim}) must be an integer ` +
      `from 1 to MAX_BUNDLE_JOBS (${maxBundleJobs})`
    );
  }

  // The account-wide DO row-write budget (Free plan: 100,000 billed rows/day) is enforced at
  // runtime against the rows the coordinator actually writes. Configured thresholds remain
  // ordered upper bounds; the coordinator clamps them to the account reserve and also projects
  // the remaining cost of active leases before admitting another bundle.
  const enqueueRowStop = Number(env.DO_ROWS_ENQUEUE_STOP ?? 90000);
  const claimRowStop = Number(env.DO_ROWS_CLAIM_STOP ?? 97000);
  const optionalRowStop = Number(env.DO_ROWS_OPTIONAL_STOP ?? 99000);
  const accountReserveRows = Number(
    env.DO_ROWS_ACCOUNT_RESERVE ?? DO_ROWS_ACCOUNT_RESERVE_DEFAULT
  );
  if (
    !Number.isInteger(accountReserveRows) ||
    accountReserveRows < 1 ||
    accountReserveRows >= DO_ROWS_WRITTEN_PLATFORM_LIMIT
  ) {
    throw new Error(
      `Invalid config: DO_ROWS_ACCOUNT_RESERVE (${accountReserveRows}) must be a positive ` +
      `integer below ${DO_ROWS_WRITTEN_PLATFORM_LIMIT}`
    );
  }
  const accountSafeStop = DO_ROWS_WRITTEN_PLATFORM_LIMIT - accountReserveRows;
  if (
    ![enqueueRowStop, claimRowStop, optionalRowStop].every(Number.isInteger) ||
    !(enqueueRowStop > 0 && enqueueRowStop <= claimRowStop && claimRowStop <= optionalRowStop) ||
    optionalRowStop >= DO_ROWS_WRITTEN_PLATFORM_LIMIT
  ) {
    throw new Error(
      `Invalid config: DO_ROWS_ENQUEUE_STOP (${enqueueRowStop}) <= DO_ROWS_CLAIM_STOP ` +
      `(${claimRowStop}) <= DO_ROWS_OPTIONAL_STOP (${optionalRowStop}) must hold, all positive ` +
      `integers below the platform's ${DO_ROWS_WRITTEN_PLATFORM_LIMIT} rows/day`
    );
  }
  if (enqueueRowStop > accountSafeStop) {
    throw new Error(
      `Invalid config: DO_ROWS_ENQUEUE_STOP (${enqueueRowStop}) must not exceed the account ` +
      `safety stop (${accountSafeStop})`
    );
  }
  // A full day of admitted ingress must fit under the enqueue threshold on its own. The schema is
  // not visible here, so assume a coordinator still carrying the legacy job_id index.
  const rowsPerUnit = ROWS_PER_INGRESS_WRITE_UNIT_LEGACY_INDEX;
  if (rowsPerUnit * maxIngressWriteUnits > enqueueRowStop) {
    throw new Error(
      `Invalid config: MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY (${maxIngressWriteUnits}) can write up ` +
      `to ${rowsPerUnit * maxIngressWriteUnits} rows, past DO_ROWS_ENQUEUE_STOP ` +
      `(${enqueueRowStop})`
    );
  }
  const maxQueuedJobs = Number(env.MAX_QUEUED_JOBS ?? 20000);
  if (!Number.isInteger(maxQueuedJobs) || maxQueuedJobs < 1 || maxQueuedJobs > 100000) {
    throw new Error("Invalid config: MAX_QUEUED_JOBS must be an integer from 1 to 100000");
  }
  // A blast-radius backstop only, not the working limit; unset means the bundle ceiling itself.
  const maxLeasesPerDay = Number(env.MAX_LEASES_PER_UTC_DAY || maxBundlesPerDay * maxBundleJobs);
  if (
    !Number.isInteger(maxLeasesPerDay) ||
    maxLeasesPerDay < 1 ||
    maxLeasesPerDay > maxBundlesPerDay * maxBundleJobs
  ) {
    throw new Error(
      `Invalid config: MAX_LEASES_PER_UTC_DAY (${maxLeasesPerDay}) must be an integer from 1 to ` +
      `MAX_BUNDLES_PER_UTC_DAY x MAX_BUNDLE_JOBS (${maxBundlesPerDay * maxBundleJobs})`
    );
  }

  const candidateLookahead = Number(env.MAX_CANDIDATE_LOOKAHEAD || 32);
  if (
    !Number.isInteger(candidateLookahead) ||
    candidateLookahead < maxJobsPerModelClaim ||
    candidateLookahead > 256
  ) {
    throw new Error(
      `Invalid config: MAX_CANDIDATE_LOOKAHEAD (${candidateLookahead}) must be an integer from ` +
      `MAX_JOBS_PER_MODEL_CLAIM (${maxJobsPerModelClaim}) to 256 -- it bounds the rows one ` +
      "claim may read per model when looking past queue-head jobs no available route can take"
    );
  }

  if (maxConcurrentLanes > MAX_INVOCATION_CONNECTIONS) {
    throw new Error(
      `Invalid config: MAX_CONCURRENT_ROUTE_LANES (${maxConcurrentLanes}) must not exceed Cloudflare's ` +
      "fixed 6-simultaneous-connection-per-invocation limit (same on Free and Paid)"
    );
  }

  // AI Gateway has already exhausted its own configured fast retry series before the scheduler
  // sees a final 5xx. Keep the durable fallback intentionally small so it cannot multiply calls.
  if (!Number.isInteger(max5xxRetries) || max5xxRetries < 0 || max5xxRetries > 2) {
    throw new Error("Invalid config: MAX_5XX_RETRIES must be an integer from 0 to 2");
  }
  if (
    !Number.isInteger(max5xxBackoffSeconds) ||
    max5xxBackoffSeconds < 60 ||
    max5xxBackoffSeconds > 300
  ) {
    throw new Error("Invalid config: MAX_5XX_BACKOFF_SECONDS must be an integer from 60 to 300");
  }

  // The ingress budget is stated in pessimistic durable-object write units rather than raw job
  // count.  A queued job writes its job row, one or more model-index rows, and its purpose
  // ledger; dispatch/cleanup writes remain outside this admission cap.  Keep ingress itself under
  // 40% of the included 100k daily write limit so the lifecycle has explicit headroom.
  const maxIngressWriteBudget = 40_000;
  if (!Number.isInteger(maxIngressWriteUnits) || maxIngressWriteUnits < 1 || maxIngressWriteUnits > maxIngressWriteBudget) {
    throw new Error(
      `Invalid config: MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY (${maxIngressWriteUnits}) must be an integer from 1 to ${maxIngressWriteBudget}`
    );
  }
  if (!Number.isInteger(maxJobsPerDay) || maxJobsPerDay < 1 || maxJobsPerDay > 20_000) {
    throw new Error("Invalid config: MAX_JOBS_PER_UTC_DAY must be an integer from 1 to 20000");
  }
  // Per-purpose ingress budgets. The compiled map (from config/site_config.yml's `llm_lanes`) is
  // the source of truth; INGRESS_PURPOSE_RESERVATIONS remains only as an incident-time operator
  // override. Validate whichever one will actually be in force, and fail the deploy rather than
  // degrade to "no purpose has a reservation" -- an empty map is exactly the state that let the
  // production lanes silently lose the capacity reserved for them.
  let reservations = INGRESS_RESERVATIONS.reservations;
  if (env.INGRESS_PURPOSE_RESERVATIONS) {
    try {
      reservations = JSON.parse(env.INGRESS_PURPOSE_RESERVATIONS);
    } catch {
      throw new Error("Invalid config: INGRESS_PURPOSE_RESERVATIONS must be JSON");
    }
  }
  if (!reservations || typeof reservations !== "object" || Array.isArray(reservations)) {
    throw new Error("Invalid config: ingress purpose reservations must be an object");
  }
  if (Object.keys(reservations).length === 0) {
    throw new Error(
      "Invalid config: ingress purpose reservations are empty; every dispatching purpose needs " +
      "an llm_lanes entry (recompile with scripts/compile_llm_lanes.py)"
    );
  }
  const reserved = Object.entries(reservations).reduce((sum, [purpose, config]) => {
    const value = Number(config?.reserved_write_units || 0);
    if (!Number.isFinite(value) || value < 0 || !Number.isInteger(value)) {
      throw new Error("Invalid config: reservation write units must be non-negative integers");
    }
    const daily = Number(config?.daily_write_units);
    // A lane with no daily ceiling can consume the whole shared pool, which is the same
    // unbounded-lane problem the registry exists to prevent -- require it explicitly.
    if (!Number.isInteger(daily) || daily < value) {
      throw new Error(
        `Invalid config: reservation for ${purpose} must declare an integer daily_write_units ` +
        "of at least its reserved_write_units"
      );
    }
    return sum + value;
  }, 0);
  // The coordinator admits at most min(MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY, reserved), review/58
  // section 12.11 (effectiveIngressWriteUnits). The checks above bound the configured guard, which
  // is never below that, so they also hold for the clamped budget.
  if (reserved > maxIngressWriteUnits) {
    throw new Error("Invalid config: ingress reservations exceed the global write budget");
  }

  const estimatedCallDurationCeiling = Number(env.ESTIMATED_CALL_DURATION_CEILING_SECONDS || 20);
  if (estimatedCallDurationCeiling >= dispatchWindow) {
    throw new Error(
      `Invalid config: ESTIMATED_CALL_DURATION_CEILING_SECONDS (${estimatedCallDurationCeiling}) ` +
      `must be < DISPATCH_WINDOW_SECONDS (${dispatchWindow})`
    );
  }

  // Retention/cleanup bounds. A zero per-tick prune cap is a deliberate emergency pause, but a
  // zero or negative retention window would delete today's telemetry cells as they are written.
  for (const name of ["ATTEMPT_RETENTION_DAYS"]) {
    if (env[name] === undefined) continue;
    const days = Number(env[name]);
    if (!Number.isInteger(days) || days < 1) {
      throw new Error(`Invalid config: ${name} must be an integer of at least 1`);
    }
  }
  for (const name of ["MAX_ATTEMPT_PRUNE_PER_TICK", "PURGE_BATCH_LIMIT"]) {
    if (env[name] === undefined) continue;
    const value = Number(env[name]);
    if (!Number.isInteger(value) || value < 0) {
      throw new Error(`Invalid config: ${name} must be a non-negative integer`);
    }
  }
  // Divisors of 60 only: getUTCMinutes() % intervalMinutes === 0 does not fire evenly spaced
  // ticks for a non-divisor (e.g. 7 fires at :00,:07,...,:56, then :00 again -- a 4-minute gap,
  // not 7). Every other value in [1, 60] repeats an identical, evenly-spaced pattern every hour.
  const cleanupInterval = Number(env.CLEANUP_INTERVAL_MINUTES ?? 10);
  if (
    !Number.isInteger(cleanupInterval) ||
    cleanupInterval < 1 ||
    cleanupInterval > 60 ||
    60 % cleanupInterval !== 0
  ) {
    throw new Error(
      "Invalid config: CLEANUP_INTERVAL_MINUTES must be a positive divisor of 60 (1-60)"
    );
  }

  // Cleanup deletes up to two B2 keys (payload + result) per purged job, in the same Worker
  // invocation as claimDispatchWindow's own dispatch traffic (see runScheduledDispatch, which
  // costs up to MAX_BUNDLE_JOBS * 2 B2 subrequests: one payload GET and one result PUT per job).
  // Both must fit Cloudflare's fixed 50-subrequest-per-invocation Free-plan ceiling (identical on
  // Paid; see review/44's "Cloudflare connection and subrequest limits"). A PURGE_BATCH_LIMIT
  // sized only against job count, with no regard for the two-keys-per-job cost or dispatch's own
  // share of the same budget, is exactly the "size every bounded knob against its real ceiling,
  // not an assumed one" mistake the 2026-08-27 rows-read incident was about, just against a
  // different budget (Worker subrequests, not DO rows read).
  const purgeBatchLimit = Number(env.PURGE_BATCH_LIMIT ?? 15);
  const purgeSubrequests = purgeBatchLimit * 2;
  const dispatchSubrequests = maxBundleJobs * 2;
  if (purgeSubrequests + dispatchSubrequests > 40) {
    throw new Error(
      `Invalid config: PURGE_BATCH_LIMIT (${purgeBatchLimit}) costs up to ${purgeSubrequests} B2 ` +
      `subrequests per cleanup tick, which together with MAX_BUNDLE_JOBS (${maxBundleJobs})'s own ` +
      `up to ${dispatchSubrequests} leaves no headroom under Cloudflare's 50-subrequest-per-invocation ceiling`
    );
  }

  // Fail closed at deploy time, not per-request: an unset BEARER_TOKEN must never silently
  // disable auth (see hasValidBearer below).
  if (!env.BEARER_TOKEN) {
    throw new Error("Invalid config: BEARER_TOKEN must be set");
  }
}

async function hasValidBearer(request, env) {
  // Exactly one accepted variable name, matching the requirement validateConfig() enforces at
  // startup -- a deployment can never reach this function with BEARER_TOKEN unset.
  const expectedToken = env.BEARER_TOKEN;
  if (!expectedToken) {
    return false; // Fail closed: refuse all traffic until the secret is configured.
  }

  const authHeader = request.headers.get("authorization") || "";
  if (!authHeader.startsWith("Bearer ")) {
    return false;
  }
  const token = authHeader.slice(7).trim();
  if (!token) return false;

  const expectedEncoder = new TextEncoder().encode(expectedToken);
  const tokenEncoder = new TextEncoder().encode(token);

  // Hash both unconditionally, and fold the length difference into the diff accumulator below,
  // rather than returning early on a byteLength mismatch -- an early return leaks the expected
  // token's exact length to a timing attacker (the retired v1 Worker's approach).
  const expectedHash = await crypto.subtle.digest("SHA-256", expectedEncoder);
  const tokenHash = await crypto.subtle.digest("SHA-256", tokenEncoder);

  const left = new Uint8Array(expectedHash);
  const right = new Uint8Array(tokenHash);
  let diff = expectedEncoder.byteLength ^ tokenEncoder.byteLength;
  for (let i = 0; i < left.length; i++) {
    diff |= left[i] ^ (right[i] || 0);
  }
  return diff === 0;
}

async function readDecisionBatchJson(request) {
  const limit = 2 * 1024 * 1024;
  const declared = Number(request.headers.get("content-length"));
  if (Number.isFinite(declared) && declared > limit) throw new Error("decision batch body too large");
  if (!request.body) throw new Error("missing decision batch body");
  const reader = request.body.getReader();
  const chunks = [];
  let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > limit) throw new Error("decision batch body too large");
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
}

function getCoordinator(env) {
  if (env.LLM_SCHEDULER?.getByName) {
    return env.LLM_SCHEDULER.getByName("global-v2");
  }
  if (env.LLM_SCHEDULER?.idFromName) {
    const id = env.LLM_SCHEDULER.idFromName("global-v2");
    return env.LLM_SCHEDULER.get(id);
  }
  return env.LLM_SCHEDULER;
}

export async function handleRequest(request, env) {
  const url = new URL(request.url);
  const path = url.pathname;

  if ((request.method === "GET" || request.method === "HEAD") && path === "/healthz") {
    return jsonResponse({ ok: true });
  }

  const batchEndpoints = new Set([
    "/v2/decision-batches:seed-canary", "/v2/decision-batches:claim",
    "/v2/decision-batches:status", "/v2/decision-batches:settle",
    "/v2/decision-batches:inspect",
  ]);
  if (batchEndpoints.has(path)) {
    if (request.method !== "POST") return errorResponse(405, "method_not_allowed", "POST required");
    const bridgeAuth = await hasValidBearer(request, { BEARER_TOKEN: env.DECISION_BATCH_BRIDGE_TOKEN });
    const producerAuth = await hasValidBearer(request, env);
    if (!bridgeAuth || producerAuth) return errorResponse(401, "unauthorized", "Invalid bridge token");
    let body;
    try { body = await readDecisionBatchJson(request); } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }
    if (path.endsWith(":seed-canary")) {
      if (env.DECISION_BATCH_KARPO_CANARY_ENABLED !== "true") {
        return errorResponse(503, "canary_disabled", "Decision batch canary is disabled");
      }
      if (!body || typeof body !== "object" || Array.isArray(body) ||
          !["digests,model,offset,packets,schema_version,stage",
            "digests,model,offset,packets,schema_version,stage,variant"]
            .includes(Object.keys(body).sort().join(",")) ||
          (Object.hasOwn(body, "variant") &&
            (typeof body.variant !== "string" || !/^[a-z0-9]{1,16}$/.test(body.variant))) ||
          body.schema_version !== 1 || !Object.hasOwn(KARPO_CANARY_DIGESTS, body.model) ||
          !["smoke", "envelope"].includes(body.stage) || !Array.isArray(body.packets) ||
          !Array.isArray(body.digests) || !Number.isInteger(body.offset) || body.offset < 0 || body.offset % 16) {
        return errorResponse(400, "invalid_request", "Invalid decision batch canary request");
      }
      const expected = KARPO_CANARY_DIGESTS[body.model][body.stage];
      if (body.digests.length !== expected.count || body.offset >= expected.count ||
          body.packets.length !== Math.min(16, expected.count - body.offset) ||
          body.digests.some(value => typeof value !== "string" || !/^[a-f0-9]{64}$/.test(value))) {
        return errorResponse(400, "invalid_request", "Incorrect canary packet count");
      }
      try {
        const digests = await Promise.all(body.packets.map(packet => sha256Hex(canonicalJson(packet))));
        if (await sha256Hex(canonicalJson(body.digests)) !== expected.digest ||
            digests.some((digest, index) => digest !== body.digests[body.offset + index])) {
          return errorResponse(400, "invalid_request", "Unrecognized canary fixture");
        }
        const b2 = b2ClientFromEnv(env);
        if (!b2) return errorResponse(503, "storage_unavailable", "Batch payload storage unavailable");
        const route = body.model === "karpo-9b-fp8" ? "cloud_run_karpo_9b_fp8" : "cloud_run_karpo_12b_fp8";
        const jobs = [];
        for (let index = 0; index < body.packets.length; index++) {
          const payload = body.packets[index];
          // A variant gives a repeat run of the same fixtures its own job ids; without one the ids
          // are unchanged, so earlier canary rows keep replaying as no-ops.
          const seedName = `${body.model}:${body.stage}:${body.offset + index}` +
            (body.variant ? `:${body.variant}` : "");
          const id = `karpo-canary-${(await sha256Hex(seedName)).slice(0, 32)}`;
          const key = `payloads/${id}/request.json`;
          await b2.putJson(key, canonicalJson(payload));
          jobs.push({ id, idempotency_key: id, request_digest: await decisionBatchRequestDigest(payload, route),
            policy_json: JSON.stringify({ purpose: "judge:anchor", allowed_models: [body.model],
              allowed_route_ids: [route], allow_paid: false }), prompt_family: "judge",
            input_token_estimate: Math.ceil(canonicalJson(payload.systemone).length / 4),
            max_output_token_estimate: 1, payload_key: key, priority: 1 });
        }
        return jsonResponse(await getCoordinator(env).enqueueBatch(jobs, { decisionBatchCanary: true }));
      } catch {
        return errorResponse(503, "retryable_error", "Unable to seed decision batch canary");
      }
    }
    if (path.endsWith(":settle")) {
      const action = body?.action;
      if (!["bind_attempt", "observe_execution", "release_unlaunched", "finish", "finish_page",
        "finish_pages", "finish_failure"].includes(action)) {
        return errorResponse(503, "not_ready", "Decision batch settlement is not yet enabled");
      }
      if (action === "finish_pages") {
        const fields = ["schema_version", "model", "claim_id", "action", "attempt_id", "manifest_id",
          "execution", "receipt_id"];
        if (!body || Object.keys(body).length !== fields.length || fields.some(key => !Object.hasOwn(body, key)) ||
            body.schema_version !== 1 || !["karpo-9b-fp8", "karpo-12b-fp8"].includes(body.model) ||
            !/^[A-Za-z0-9_-]{1,128}$/.test(body.claim_id || "") ||
            !/^[A-Za-z0-9_-]{1,128}$/.test(body.attempt_id || "") ||
            !/^[a-f0-9]{64}$/.test(body.manifest_id || "") ||
            !/^[a-f0-9]{64}$/.test(body.receipt_id || "") || typeof body.execution !== "string") {
          return errorResponse(400, "invalid_request", "Invalid decision batch finish");
        }
        try { return jsonResponse(await getCoordinator(env).finishDecisionBatchPages(body)); }
        catch { return errorResponse(409, "settlement_conflict", "Decision batch pages incomplete"); }
      }
      if (action === "finish" || action === "finish_page") {
        const fields = ["schema_version", "model", "claim_id", "action", "attempt_id", "manifest_id",
          "execution", "receipt_id", "packets", ...(action === "finish_page" ? ["offset"] : [])];
        const id = value => typeof value === "string" && /^[A-Za-z0-9_-]{1,128}$/.test(value);
        const hash = value => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);
        const jobName = body?.model === "karpo-9b-fp8" ? "citypods-karpo-9b-fp8-l4"
          : body?.model === "karpo-12b-fp8" ? "citypods-karpo-12b-fp8-l4" : null;
        if (!body || typeof body !== "object" || Array.isArray(body) ||
            Object.keys(body).length !== fields.length || fields.some(key => !Object.hasOwn(body, key)) ||
            body.schema_version !== 1 || !jobName || !id(body.claim_id) || !id(body.attempt_id) ||
            !hash(body.manifest_id) || !hash(body.receipt_id) || typeof body.execution !== "string" ||
            !/^projects\/[a-z0-9-]+\/locations\/us-east4\/jobs\/citypods-karpo-(9b|12b)-fp8-l4\/executions\/[A-Za-z0-9_-]+$/.test(body.execution) ||
            body.execution.split("/")[5] !== jobName || !Array.isArray(body.packets) ||
            !body.packets.length || body.packets.length > 16 ||
            (action === "finish_page" && (!Number.isInteger(body.offset) || body.offset < 0 || body.offset % 16)) ||
            new Set(body.packets.map(packet => packet?.job_id)).size !== body.packets.length ||
            body.packets.some(packet => {
              if (!packet || typeof packet !== "object" || Array.isArray(packet) ||
                  !id(packet.job_id) || !hash(packet.request_digest)) return true;
              if (Object.hasOwn(packet, "error")) return Object.keys(packet).sort().join(",") !==
                "error,job_id,request_digest" || typeof packet.error !== "string" ||
                !/^[a-z0-9_]{1,80}$/.test(packet.error);
              if (Object.keys(packet).sort().join(",") !== "job_id,output,request_digest" ||
                  !packet.output || Object.keys(packet.output).join(",") !== "answers") return true;
              const answers = packet.output.answers;
              return !answers || typeof answers !== "object" || Array.isArray(answers) ||
                !Object.keys(answers).length || Object.entries(answers).some(([qid, answer]) =>
                  !qid || qid.length > 512 || !validDecisionAnswer(answer));
            })) return errorResponse(400, "invalid_request", "Invalid decision batch finish");
        const coordinator = getCoordinator(env);
        try {
          const status = await coordinator.decisionBatchStatus({ model: body.model });
          const claim = status.claim;
          if (!claim || claim.claim_id !== body.claim_id) return jsonResponse({ status: "stale" });
          if (claim.phase === "finished" && action === "finish") return jsonResponse(await coordinator.settleDecisionBatch(body));
          if (!(["submitted", "finished"].includes(claim.phase) && action === "finish_page") && claim.phase !== "submitted" ||
              claim.attempt_id !== body.attempt_id ||
              claim.manifest_id !== body.manifest_id || claim.execution !== body.execution ||
              (action === "finish" && claim.packet_count !== body.packets.length)) {
            return errorResponse(409, "settlement_conflict", "Decision batch fence mismatch");
          }
          if (action === "finish_page") {
            const staged = await coordinator.stageDecisionBatchPage({ ...body, complete: false });
            if (staged.completed) return jsonResponse(staged);
          }
          const exported = await coordinator.claimDecisionBatch({ model: body.model, mode: claim.mode });
          if (exported.claim?.claim_id !== body.claim_id) return jsonResponse({ status: "stale" });
          const members = new Map(exported.claim.packets.map(packet => [packet.job_id, packet]));
          const b2 = b2ClientFromEnv(env);
          if (!b2) return errorResponse(503, "storage_unavailable", "Batch payload storage unavailable");
          const route = body.model === "karpo-9b-fp8" ? "cloud_run_karpo_9b_fp8" : "cloud_run_karpo_12b_fp8";
          for (const packet of body.packets) {
            const member = members.get(packet.job_id);
            if (!member || member.request_digest !== packet.request_digest) {
              return errorResponse(400, "invalid_request", "Decision batch packet mismatch");
            }
            const input = await b2.getJson(member.payload_key);
            if (!input || await decisionBatchRequestDigest(input, route) !== packet.request_digest) {
              return errorResponse(400, "invalid_request", "Decision batch request digest mismatch");
            }
            const expected = Object.keys(input.karpo?.rows_by_qid || {}).sort();
            if (!expected.length || (packet.output &&
                JSON.stringify(Object.keys(packet.output.answers).sort()) !== JSON.stringify(expected))) {
              return errorResponse(400, "invalid_request", "Decision batch question coverage mismatch");
            }
          }
          for (const packet of body.packets) {
            if (packet.output) await b2.putJson(`results/${packet.job_id}/${body.claim_id}.json`,
              canonicalJson(packet.output));
          }
          if (action === "finish_page") {
            return jsonResponse(await coordinator.stageDecisionBatchPage({ ...body, complete: true }));
          }
          return jsonResponse(await coordinator.settleDecisionBatch(body));
        } catch {
          return errorResponse(503, "retryable_error", "Unable to settle decision batch");
        }
      }
      if (action === "release_unlaunched") {
        const fields = ["schema_version", "model", "claim_id", "action", "packets"];
        const packets = body?.packets;
        const id = value => typeof value === "string" && /^[A-Za-z0-9_-]{1,128}$/.test(value);
        if (!body || typeof body !== "object" || Array.isArray(body) ||
            Object.keys(body).length !== fields.length || fields.some(key => !Object.hasOwn(body, key)) ||
            body.schema_version !== 1 || !["karpo-9b-fp8", "karpo-12b-fp8"].includes(body.model) ||
            !id(body.claim_id) || !packets || typeof packets !== "object" || Array.isArray(packets) ||
            Object.keys(packets).sort().join(",") !== "rejected,retain" ||
            !Array.isArray(packets.retain) || !Array.isArray(packets.rejected) ||
            packets.retain.length + packets.rejected.length > 256 || packets.retain.some(value => !id(value)) ||
            packets.rejected.some(item => !item || typeof item !== "object" || Array.isArray(item) ||
              Object.keys(item).sort().join(",") !== "job_id,reason" || !id(item.job_id) ||
              typeof item.reason !== "string" || !/^[a-z0-9_]{1,80}$/.test(item.reason))) {
          return errorResponse(400, "invalid_request", "Invalid decision batch release");
        }
        try { return jsonResponse(await getCoordinator(env).settleDecisionBatch(body)); }
        catch { return errorResponse(409, "settlement_conflict", "Decision batch release refused"); }
      }
      const isRejection = action === "finish_failure" && body?.rejection !== undefined;
      const fields = ["schema_version", "model", "claim_id", "action", "attempt_id", "manifest_id",
        ...(isRejection ? ["rejection"] :
          ["observe_execution", "finish_failure"].includes(action) ? ["execution"] : [])];
      const executionJob = body?.model === "karpo-9b-fp8" ? "citypods-karpo-9b-fp8-l4"
        : body?.model === "karpo-12b-fp8" ? "citypods-karpo-12b-fp8-l4" : null;
      if (!body || typeof body !== "object" || Array.isArray(body) ||
          Object.keys(body).length !== fields.length || fields.some(key => !Object.hasOwn(body, key)) ||
          body.schema_version !== 1 || !["karpo-9b-fp8", "karpo-12b-fp8"].includes(body.model) ||
          typeof body.claim_id !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(body.claim_id) ||
          typeof body.attempt_id !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(body.attempt_id) ||
          typeof body.manifest_id !== "string" || !/^[a-f0-9]{64}$/.test(body.manifest_id) ||
          (isRejection && (!body.rejection || typeof body.rejection !== "object" ||
            Array.isArray(body.rejection) || Object.keys(body.rejection).join(",") !== "http_status" ||
            ![400, 401, 403, 404, 409, 422].includes(body.rejection.http_status))) ||
          (!isRejection && ["observe_execution", "finish_failure"].includes(action) && (typeof body.execution !== "string" ||
            !/^projects\/[a-z0-9-]+\/locations\/us-east4\/jobs\/citypods-karpo-(9b|12b)-fp8-l4\/executions\/[A-Za-z0-9_-]+$/.test(body.execution) ||
            body.execution.split("/")[5] !== executionJob))) {
        return errorResponse(400, "invalid_request", "Invalid decision batch settlement");
      }
      try { return jsonResponse(await getCoordinator(env).settleDecisionBatch(body)); }
      catch { return errorResponse(409, "settlement_conflict", "Decision batch settlement refused"); }
    }
    const allowed = path.endsWith(":claim") ? ["schema_version", "model", "mode", "offset"] : ["schema_version", "model"];
    if (!body || typeof body !== "object" || Array.isArray(body) ||
        Object.keys(body).length !== allowed.length || allowed.some(key => !Object.hasOwn(body, key)) ||
        body.schema_version !== 1 || !["karpo-9b-fp8", "karpo-12b-fp8"].includes(body.model) ||
        (path.endsWith(":claim") && (!["canary", "live"].includes(body.mode) ||
          !Number.isInteger(body.offset) || body.offset < 0 || body.offset % 16))) {
      return errorResponse(400, "invalid_request", "Invalid decision batch request");
    }
    const coordinator = getCoordinator(env);
    try {
      if (path.endsWith(":status")) return jsonResponse(await coordinator.decisionBatchStatus(body));
      if (path.endsWith(":inspect")) return jsonResponse(await coordinator.inspectDecisionBatchQueue(body));
      const result = await coordinator.claimDecisionBatch(body);
      if (result.status !== "claimed") return jsonResponse(result);
      const b2 = b2ClientFromEnv(env);
      if (!b2) return errorResponse(503, "storage_unavailable", "Batch payload storage unavailable");
      const total = result.claim.packets.length;
      if (body.offset >= total) return errorResponse(400, "invalid_request", "Invalid claim page");
      // One flaky Backblaze read must not fail the whole claim page (the bridge retries nothing and
      // the claim then sits unlaunched), so each payload gets a few attempts. A 404 is not
      // retried: it is a real missing payload and is reported with its job id and key.
      const readPayload = async (packet) => {
        let last;
        for (let attempt = 1; attempt <= 3; attempt++) {
          try {
            const payload = await b2.getJson(packet.payload_key);
            if (payload === null) {
              throw new Error(`missing batch payload job=${packet.job_id} key=${packet.payload_key}`);
            }
            return payload;
          } catch (err) {
            last = err;
            if (String(err?.message).startsWith("missing batch payload")) break;
            await new Promise((resolve) => setTimeout(resolve, 250 * attempt));
          }
        }
        throw last;
      };
      const page = result.claim.packets.slice(body.offset, body.offset + 16);
      const payloads = await Promise.all(page.map(readPayload));
      const packets = page.map((packet, i) => ({
        job_id: packet.job_id, request_digest: packet.request_digest, payload: payloads[i],
      }));
      return jsonResponse({ status: "claimed", claim: { ...result.claim, packets }, offset: body.offset, total });
    } catch (err) {
      const detail = describeError(err);
      console.error(`decision batch ${path.split(":").pop()} failed: ${detail}`);
      return errorResponse(503, "retryable_error", `Unable to export decision batch: ${detail.split("\n")[0]}`);
    }
  }

  const isAuth = await hasValidBearer(request, env);
  if (!isAuth) {
    return errorResponse(401, "unauthorized", "Invalid or missing Bearer token");
  }

  const coordinator = getCoordinator(env);

  // The default probe is the bounded recurring snapshot used by producer workflows. Historical
  // queue diagnosis is deliberate opt-in: it can inspect retained work and must never become a
  // scheduled telemetry dependency again.
  if (request.method === "GET" && path === "/v2/stats") {
    const detailed = url.searchParams.get("detail") === "1";
    const counterOnly = url.searchParams.get("rate_failures") === "1";
    const availabilityOnly = url.searchParams.get("availability_failures") === "1";
    const routesOnly = url.searchParams.get("routes") === "1";
    // Reads every queued job: for the daily no-route report only.
    const noRouteOnly = url.searchParams.get("no_route") === "1";
    const healthOnly = url.searchParams.get("health") === "1";
    const modes = [
      counterOnly, availabilityOnly, detailed, routesOnly, noRouteOnly, healthOnly,
    ];
    if (modes.filter(Boolean).length > 1) {
      return errorResponse(400, "invalid_request", "stats modes conflict");
    }
    // Health lists every route category by default (the catalog is small); other modes keep
    // their existing display default of 20.
    const limit = Math.min(
      Math.max(Number(url.searchParams.get("limit")) || (healthOnly ? 100 : 20), 1), 100
    );
    // `failure_class=a,b` restricts route_failures to those classes (at most 10 names).
    const failureClasses = (url.searchParams.get("failure_class") || "")
      .split(",")
      .map((name) => name.trim())
      .filter((name) => /^[a-z0-9_]{1,64}$/.test(name))
      .slice(0, 10);
    try {
      const snapshot = counterOnly
        ? await coordinator.rateFailureStats(Date.now())
        : availabilityOnly
        ? await coordinator.availabilityFailureStats(Date.now())
        : routesOnly
        ? await coordinator.routeInventoryStats(Date.now(), limit)
        : noRouteOnly
        ? await coordinator.noRouteReport(Date.now())
        : healthOnly
        ? await coordinator.healthStats(Date.now(), limit)
        : detailed
        ? await coordinator.detailedStatsGuarded(Date.now(), limit, { failureClasses })
        : await coordinator.stats(Date.now());
      if (snapshot?.ok === false) {
        return errorResponse(429, snapshot.error, snapshot.detail);
      }
      return jsonResponse(snapshot, 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`stats failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  // Authenticated operator repair; the coordinator enforces same-day, monotone bounds.
  if (request.method === "POST" && path === "/v2/row-budget:reconcile") {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return errorResponse(400, "bad_request", "An observation object is required");
    }
    try {
      const result = await coordinator.reconcileRowBudget(body, Date.now());
      return result.ok ? jsonResponse(result) : errorResponse(400, result.error, result.detail);
    } catch (err) {
      return errorResponse(500, "coordinator_error", describeError(err));
    }
  }

  // Guarded operator moves between legacy and packed authority. The coordinator refuses unless a
  // drained global pause is in effect; the explicit confirmation guards against a stray request.
  if (path === "/v2/packed-state" && (request.method === "GET" || request.method === "POST")) {
    try {
      if (request.method === "GET") return jsonResponse(await coordinator.packedAuthority());
      let body;
      try {
        body = await request.json();
      } catch {
        return errorResponse(400, "invalid_json", "Request body must be valid JSON");
      }
      if (!body || (body.action !== "cutover" && body.action !== "rollback") ||
          body.confirm !== `packed-state-${body.action}`) {
        return errorResponse(400, "bad_request", "action and matching confirm are required");
      }
      const result = body.action === "cutover"
        ? await coordinator.packedCutover(body.limits, Date.now())
        : await coordinator.packedRollback(body.limits, Date.now());
      return result.ok ? jsonResponse(result) : errorResponse(409, result.error, result.detail);
    } catch (err) {
      return errorResponse(500, "coordinator_error", describeError(err));
    }
  }

  // Producer preflight: is ingress open for this purpose right now? Read-only; enqueue-batch
  // re-checks every condition.
  if (request.method === "GET" && path === "/v2/ingress-status") {
    try {
      const status = await coordinator.ingressStatus(url.searchParams.get("purpose") || null, Date.now());
      return jsonResponse(status, 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`ingress-status failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  // Producer preflight: the input ratio the claim applies to a route and prompt family.
  if (request.method === "GET" && path === "/v2/calibration" && url.searchParams.has("model")) {
    // Packing preflight: the largest input a packet may carry for the smallest route of a model,
    // with an optional output budget reserved inside its context and burst limits.
    const model = url.searchParams.get("model") || "";
    const promptFamily = url.searchParams.get("prompt_family") || "";
    if (!/^[A-Za-z0-9_.:\/-]{1,128}$/.test(model) || promptFamily.length > 128) {
      return errorResponse(400, "bad_request", "model and prompt_family are required");
    }
    const outputRaw = url.searchParams.get("output_budget");
    let outputBudget = 0;
    if (outputRaw !== null && outputRaw !== "") {
      if (!/^\d{1,7}$/.test(outputRaw)) {
        return errorResponse(400, "bad_request", "output_budget must be a non-negative integer");
      }
      outputBudget = Number(outputRaw);
    }
    try {
      const status = await coordinator.packingCeiling(model, promptFamily, outputBudget);
      if (!status) return errorResponse(404, "unknown_model", `Unknown model ${model}`);
      return jsonResponse(status, 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`packing ceiling failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }
  if (request.method === "GET" && path === "/v2/calibration") {
    const routeId = url.searchParams.get("route_id") || "";
    const promptFamily = url.searchParams.get("prompt_family") || "";
    if (!/^[A-Za-z0-9_.:-]{1,128}$/.test(routeId) || promptFamily.length > 128) {
      return errorResponse(400, "bad_request", "route_id and prompt_family are required");
    }
    try {
      const status = await coordinator.calibrationStatus(routeId, promptFamily);
      if (!status) return errorResponse(404, "unknown_route", `Unknown route_id ${routeId}`);
      return jsonResponse(status, 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`calibration failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  // Operator route repair: clear one route's stored cooldown after a dead upstream or a corrected
  // route. The explicit confirm guards against a stray request; the route health ladder stays, so
  // a laddered route still takes its single half-open probe first. `clear_input_limit: true` also
  // drops the route's learned input-size refusal.
  if (request.method === "POST" && path === "/v2/routes:unblock") {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }
    if (!body || typeof body !== "object" || Array.isArray(body) ||
        typeof body.route_id !== "string" || !/^[A-Za-z0-9_.:-]{1,128}$/.test(body.route_id) ||
        body.confirm !== `unblock-${body.route_id}`) {
      return errorResponse(400, "bad_request", "route_id and matching confirm are required");
    }
    try {
      const result = await coordinator.unblockRoute(body.route_id, Date.now(), {
        clearInputLimit: body.clear_input_limit === true,
      });
      return result.ok ? jsonResponse(result, 200)
        : errorResponse(400, result.error, result.detail);
    } catch (err) {
      const detail = describeError(err);
      console.error(`route unblock failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  // Probe evidence for learned output caps (GH#3459): the provider-catalog probe reports
  // output-axis timeout attempts; the coordinator applies the sustained/speed/floor rule.
  if (request.method === "POST" && path === "/v2/routes:output-timeout") {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }
    const events = body?.events;
    if (!Array.isArray(events) || events.length === 0 || events.length > 50) {
      return errorResponse(400, "bad_request", "events must be an array of 1 to 50 timeout events");
    }
    const invalid = events.findIndex((event) => {
      if (!event || typeof event !== "object" || Array.isArray(event)) return true;
      if (typeof event.route_id !== "string" || !/^[A-Za-z0-9_.:-]{1,128}$/.test(event.route_id)) return true;
      const duration = Number(event.duration_ms);
      if (!Number.isFinite(duration) || duration <= 0) return true;
      if (event.timeout_ms != null && (!Number.isFinite(Number(event.timeout_ms)) ||
          Number(event.timeout_ms) <= 0)) return true;
      if (event.occurred_at_ms != null && (!Number.isFinite(Number(event.occurred_at_ms)) ||
          Number(event.occurred_at_ms) <= 0)) return true;
      if (event.event_id != null && (typeof event.event_id !== "string" ||
          event.event_id.length > 128)) return true;
      if (event.source != null && (typeof event.source !== "string" || event.source.length > 32)) {
        return true;
      }
      return false;
    });
    if (invalid >= 0) {
      return errorResponse(400, "bad_request", `events[${invalid}] is invalid`);
    }
    try {
      const result = await coordinator.recordOutputTimeouts(events, Date.now());
      return result.ok ? jsonResponse(result, 200)
        : errorResponse(400, result.error, result.detail);
    } catch (err) {
      const detail = describeError(err);
      console.error(`output-timeout failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  // Operator dispatch pause (see LLMSchedulerDO's "Dispatch pause" block). A probe pauses one
  // provider or route, waits for pause-status `in_flight` to reach 0, runs, reserves what it
  // spent against the route's ledger, and resumes; every pause also expires by itself.
  const pauseHandlers = {
    "/v2/dispatch:pause": [validatePauseRequest, (body) => coordinator.pauseDispatch(body, Date.now())],
    "/v2/dispatch:resume": [validateResumeRequest, (body) => coordinator.resumeDispatch(body, Date.now())],
    "/v2/dispatch:reserve": [
      validateReserveRequest,
      (body) => coordinator.reserveRouteRequests(body, Date.now()),
    ],
  };
  if (request.method === "POST" && Object.hasOwn(pauseHandlers, path)) {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }
    const [validate, run] = pauseHandlers[path];
    const validation = validate(body);
    if (!validation.valid) {
      return errorResponse(400, validation.error, validation.detail);
    }
    try {
      const result = await run(body);
      return result.ok ? jsonResponse(result, 200) : errorResponse(400, result.error, result.detail);
    } catch (err) {
      const detail = describeError(err);
      console.error(`${path} failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  if (request.method === "GET" && path === "/v2/dispatch:pause-status") {
    const selection = {
      scope: url.searchParams.get("scope") || "global",
      target: url.searchParams.get("target"),
    };
    const validation = validateResumeRequest(selection.scope === "global" ? { scope: "global" } : selection);
    if (!validation.valid) {
      return errorResponse(400, validation.error, validation.detail);
    }
    try {
      const context = url.searchParams.get("context");
      if (context !== null && context !== "1") {
        return errorResponse(400, "bad_request", "context must be 1 when supplied");
      }
      const status = await coordinator.dispatchPauseStatus(
        { ...selection, ...(context === "1" ? { context: true } : {}) }, Date.now()
      );
      return status.ok ? jsonResponse(status, 200) : errorResponse(400, status.error, status.detail);
    } catch (err) {
      const detail = describeError(err);
      console.error(`dispatchPauseStatus failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  if (request.method === "POST" && path === "/v2/jobs:enqueue-batch") {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }

    const maxBatch = Number(env.ENQUEUE_BATCH_MAX || 1000);
    const validation = validateEnqueueBatchRequest(body, maxBatch);
    if (!validation.valid) {
      return errorResponse(400, validation.error, validation.detail);
    }

    const preparedJobs = body.jobs.map((rawJob) => ({
      id: rawJob.id || crypto.randomUUID(),
      idempotency_key: rawJob.idempotency_key,
      request_digest: rawJob.request_digest,
      provider_idempotency_key: rawJob.provider_idempotency_key || null,
      // rawJob.policy_json is the documented field (see Unit 2's EnqueueJobInput); a caller
      // that sends it as an object rather than a pre-serialized string must still have it
      // persisted, not silently dropped by falling through to an unrelated `.policy` field
      // that appears nowhere else in this protocol.
      policy_json:
        typeof rawJob.policy_json === "string"
          ? rawJob.policy_json
          : JSON.stringify(rawJob.policy_json ?? {}),
      prompt_family: rawJob.prompt_family,
      input_token_estimate: Number(rawJob.input_token_estimate || 0),
      max_output_token_estimate: Number(rawJob.max_output_token_estimate || 0),
      payload_key: rawJob.payload_key,
      priority: rawJob.priority !== undefined ? rawJob.priority : 1,
    }));

    try {
      const result = await coordinator.enqueueBatch(preparedJobs);
      return jsonResponse(result, 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`enqueueBatch failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  if (request.method === "POST" && path === "/v2/jobs:poll-batch") {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }

    const maxBatch = Number(env.POLL_BATCH_MAX || 1000);
    const validation = validatePollBatchRequest(body, maxBatch);
    if (!validation.valid) {
      return errorResponse(400, validation.error, validation.detail);
    }

    try {
      const result = await coordinator.pollBatch(body.ids);
      return jsonResponse(result, 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`pollBatch failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  if (request.method === "POST" && path === "/v2/jobs:ack-batch") {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }

    // Same {ids: [...]} shape and batch ceiling as poll-batch -- an ack always follows a poll, so
    // it is never larger than the poll that produced it.
    const maxBatch = Number(env.POLL_BATCH_MAX || 1000);
    const validation = validatePollBatchRequest(body, maxBatch);
    if (!validation.valid) {
      return errorResponse(400, validation.error, validation.detail);
    }

    try {
      const result = await coordinator.ackResults(body.ids);
      return jsonResponse(result, 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`ackResults failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  if (request.method === "POST" && path === "/v2/jobs:retire-batch") {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }
    const maxBatch = Number(env.POLL_BATCH_MAX || 1000);
    const validation = validateRetireBatchRequest(body, maxBatch);
    if (!validation.valid) {
      return errorResponse(400, validation.error, validation.detail);
    }
    try {
      const result = await coordinator.retireConsumed(
        body.items.map((item) => item.state === "failed"
          ? { id: item.id, state: "failed", payload_key: item.payload_key }
          : { id: item.id, result_key: item.result_key })
      );
      return jsonResponse(result, 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`retireConsumed failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  if (request.method === "POST" && path === "/v2/jobs:reject-result") {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }
    const validation = validateRejectResultRequest(body);
    if (!validation.valid) {
      return errorResponse(400, validation.error, validation.detail);
    }
    try {
      const result = await coordinator.rejectResult({
        id: body.id.trim(),
        result_key: body.result_key.trim(),
        failure_class: body.failure_class,
      });
      return jsonResponse(result, 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`rejectResult failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  if (request.method === "POST" && path === "/v2/jobs:cancel-batch") {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }
    const maxBatch = Number(env.POLL_BATCH_MAX || 1000);
    const validation = validatePollBatchRequest(body, maxBatch);
    if (!validation.valid) {
      return errorResponse(400, validation.error, validation.detail);
    }
    try {
      return jsonResponse(await coordinator.cancelBatch(body.ids), 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`cancelBatch failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  if (request.method === "POST" && path === "/v2/jobs:terminal-feed") {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }
    const cursor = body?.cursor;
    const limit = Math.min(Math.max(Number(body?.limit) || 500, 1), Number(env.POLL_BATCH_MAX || 1000));
    if (
      cursor !== undefined &&
      (!cursor || typeof cursor !== "object" || Array.isArray(cursor) ||
       !Number.isFinite(Number(cursor.updated_at)) || typeof cursor.id !== "string")
    ) {
      return errorResponse(400, "invalid_request", "cursor must contain updated_at and id");
    }
    try {
      return jsonResponse(await coordinator.terminalFeed(cursor, limit), 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`terminalFeed failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  const schemaRetryMatch = path.match(/^\/v2\/jobs\/([^/]+):schema-retry$/);
  if (request.method === "POST" && schemaRetryMatch) {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }

    const validation = validateSchemaRetryRequest(body);
    if (!validation.valid) {
      return errorResponse(400, validation.error, validation.detail);
    }

    let sourceId;
    try {
      sourceId = decodeURIComponent(schemaRetryMatch[1]);
    } catch {
      return errorResponse(400, "invalid_request", "Job id is not valid URL encoding");
    }

    try {
      const result = await coordinator.schemaRetry(sourceId, {
        corrected_payload_key: body.corrected_payload_key,
        corrected_request_digest: body.corrected_request_digest,
        corrected_input_token_estimate: body.corrected_input_token_estimate,
      });
      if (result.status === "not_found") {
        return errorResponse(404, "not_found", `Job not found: ${sourceId}`);
      }
      if (result.status === "invalid_state") {
        return errorResponse(409, "invalid_state", `Job is not completed: ${result.state}`);
      }
      if (result.status === "conflict") {
        return errorResponse(409, "idempotency_conflict", "Schema-retry key has a different payload");
      }
      if (result.status === "daily_cap_exceeded") {
        return errorResponse(429, "daily_cap_exceeded", "Daily job admission cap exceeded");
      }
      // These four were already returned by coordinator.schemaRetry() but fell through to a
      // misleading 200 with id/idempotency_key both undefined (they share the same admission
      // gates as enqueueBatch, which -- unlike this single-job endpoint -- reports rejections in
      // a per-job array rather than the HTTP status, so there was no existing precedent to copy).
      if (result.status === "purpose_not_registered") {
        return errorResponse(422, "purpose_not_registered", "Source job's purpose has no llm_lanes entry");
      }
      if (result.status === "model_not_in_lane") {
        return errorResponse(422, "model_not_in_lane", "Source job names a model outside its lane");
      }
      if (result.status === "backup_after_attempts_below_lane_minimum") {
        return errorResponse(
          422,
          "backup_after_attempts_below_lane_minimum",
          "Source job's backup_after_attempts is below its lane's configured minimum"
        );
      }
      if (result.status === "purpose_write_budget_exceeded") {
        return errorResponse(429, "purpose_write_budget_exceeded", "Purpose's daily write-unit budget exceeded");
      }
      if (result.status === "ingress_write_budget_reserved") {
        return errorResponse(429, "ingress_write_budget_reserved", "Global ingress write-unit budget exceeded");
      }
      return jsonResponse({ id: result.id, idempotency_key: result.idempotency_key }, 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`schemaRetry failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  if (request.method === "POST" && path === "/v2/jobs:resolve-unknown-batch") {
    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "invalid_json", "Request body must be valid JSON");
    }

    const validation = validateResolveUnknownBatchRequest(body);
    if (!validation.valid) {
      return errorResponse(400, validation.error, validation.detail);
    }

    try {
      const result = await coordinator.resolveUnknownBatch(body.attempt_ids);
      return jsonResponse(result, 200);
    } catch (err) {
      const detail = describeError(err);
      console.error(`resolveUnknownBatch failed: ${detail}`);
      return errorResponse(500, "coordinator_error", detail);
    }
  }

  return errorResponse(404, "not_found", `Unknown endpoint: ${path}`);
}

function sleepUntil(targetTime) {
  const delayMs = Math.max(0, targetTime - Date.now());
  return new Promise((resolve) => setTimeout(resolve, delayMs));
}

/**
 * No route is currently confirmed to support a client-supplied provider-side idempotency key
 * (see review/44's "no binding shortcut" note). This function is the single place a future
 * per-provider opt-in would be wired in (e.g. a `supports_idempotency_key` flag compiled into
 * dispatch_limits.json's provider block); it only decides whether the job's provider
 * idempotency key is sent.
 */
function routeSupportsProviderIdempotency(route, dispatchLimits) {
  return Boolean(dispatchLimits.providers?.[route.provider]?.supports_idempotency_key);
}

function b2ClientFromEnv(env) {
  if (!env.B2_ENDPOINT || !env.B2_KEY_ID || !env.B2_APP_KEY || !env.B2_BUCKET) return null;
  return new B2Client({
    endpoint: env.B2_ENDPOINT,
    bucket: env.B2_BUCKET,
    keyId: env.B2_KEY_ID,
    appKey: env.B2_APP_KEY,
  });
}

/** A lane's configured reasoning level for this route's model (compiled from llm_lanes). */
function laneReasoningLevel(purpose, route) {
  const lane = purpose ? INGRESS_RESERVATIONS.reservations?.[purpose] : null;
  return lane?.reasoning?.[route?.model] || null;
}

function routeForId(routeId, dispatchLimits) {
  const stored = dispatchLimits.routes_by_id?.[routeId];
  return stored ? { ...stored, route_id: routeId } : null;
}

function baseAttemptResult(job, attemptId, actualStartAt, actualEndAt, outcome) {
  return {
    job_id: job.id,
    lease_token: job.lease_token,
    attempt_id: attemptId,
    planned_at: job.not_before_at,
    actual_start_at: actualStartAt,
    actual_end_at: actualEndAt,
    observed_input_tokens: null,
    observed_output_tokens: null,
    reserved_output_tokens: Number(job.reserved_output_tokens) || 0,
    outcome,
    provider_status_code: null,
    gateway_correlation_id: null,
    result_key: null,
  };
}

/**
 * The response timeout for one call on `route` (review/58 B2): the route's optional
 * `response_timeout_seconds`, never above the global ceiling `globalMs` (MAX_RESPONSE_SECONDS).
 * The compiler already rejects a value above the ceiling; this clamp keeps a wrong compiled
 * config from lengthening a call past the lease arithmetic validateConfig proved. Anything that
 * is not a positive finite number means the global value.
 */
export function effectiveResponseMs(route, globalMs) {
  const seconds = Number(route?.response_timeout_seconds);
  if (!Number.isFinite(seconds) || seconds <= 0) return globalMs;
  return Math.min(globalMs, Math.round(seconds * 1000));
}

/**
 * How long the B2 result write after a successful call may take (review/58 §12.5). The write
 * runs after the provider call, inside FINALIZATION_RESERVE_SECONDS; unbounded, one slow PUT
 * (125 s observed) could outlive the lease at the 780 s response ceiling.
 */
export function resultWriteTimeoutMs(env) {
  const seconds = Number(env?.RESULT_WRITE_TIMEOUT_SECONDS || 30);
  return Number.isFinite(seconds) && seconds > 0 ? Math.round(seconds * 1000) : 30_000;
}

/**
 * Whether a call starting now can finish before the DO may reap this job's lease. The DO reaps
 * only leases past lease_expires_at, so this local check is the attempt fence: no DO round trip
 * or billed row per attempt. validateConfig already keeps the dispatch window plus the response
 * ceiling inside the lease, so it fails only on a misconfigured override or a stalled invocation.
 * `settleMs` is the bounded result write that follows a success (review/58 §12.5): a call that
 * starts late must still leave that write inside the lease, or a recovery tick could reap the
 * job while its result is being stored.
 */
export function leaseCoversCall(job, now, maxResponseMs, settleMs = 0) {
  const leaseExpiresAt = Number(job.lease_expires_at);
  // No deadline means no fence: decline rather than risk a call the DO may already have reaped.
  return Number.isFinite(leaseExpiresAt) && now + maxResponseMs + settleMs <= leaseExpiresAt;
}

/**
 * The lease deadline for each claimed job. A coordinator deployed before 2026-10-07 returns no
 * lease_expires_at; it set the lease to `claimNow` (the `now` this executor passed to the claim)
 * plus LEASE_DURATION_SECONDS, so that exact value is reconstructed rather than left unfenced.
 */
export function withLeaseDeadlines(jobs, claimNow, leaseDurationMs) {
  return jobs.map((job) => (Number.isFinite(Number(job.lease_expires_at))
    ? job
    : { ...job, lease_expires_at: claimNow + leaseDurationMs }));
}

/** One log per executor call, before batch settlement. No payload or free-form errors. */
function logGemmaAttempt({
  job, route, attemptId, actualStartAt, actualEndAt, response = null, failureClass = null,
}) {
  if (route.provider !== "gemini" || !/^gemma-4-/.test(String(route.upstream_model || ""))) return;
  const shape = apiShapeFor(route);
  const classification = response && !response.ok ? classifyProviderFailure({
    status: response.status, body: response.body, headers: response.headers, route,
    inputTokens: job.input_token_estimate,
    providerInputTokens: job.admitted_input_estimate,
  }) : null;
  const usage = response ? shape.observedTokens(response.body) : null;
  const reportedCached = response?.body?.usage?.prompt_tokens_details?.cached_tokens;
  const cachedInput = Number.isFinite(reportedCached) && reportedCached >= 0 &&
    Number.isFinite(usage?.input) && reportedCached <= usage.input ? reportedCached : null;
  const problem = response?.ok
    ? shape.contentFiltered?.(response.body) ? "content_policy_violation"
      : shape.emptyCompletion(response.status, response.body) ? "empty_completion"
      : shape.lengthTruncated(response.body) ? "output_budget_exhausted"
        : response.rawStream || response.isStreamTail ? null : shape.replyProblem(job.payload, response.body)
    : null;
  console.info(JSON.stringify({
    event: "gemma_provider_attempt",
    bundle_id: job.diagnostic_bundle_id ?? null,
    provider_account_id: /^[a-zA-Z0-9_-]{1,64}$/.test(route.account_id || "")
      ? route.account_id : null,
    ...gatewayNetworkFacts(response),
    job_id: job.id,
    request_digest: job.request_digest ?? null,
    lease_token: job.lease_token,
    attempt_id: attemptId,
    attempt_ordinal: job.attempt_ordinal ?? null,
    route_id: job.route_id ?? route.route_id ?? null,
    model: route.upstream_model,
    purpose: job.purpose ?? null,
    prompt_family: job.prompt_family ?? null,
    actual_start_at: actualStartAt,
    actual_end_at: actualEndAt,
    input_token_estimate: job.input_token_estimate ?? null,
    admitted_input_estimate: job.admitted_input_estimate ?? null,
    reserved_input_estimate: job.reserved_input_estimate ?? null,
    provider_status_code: response?.status ?? null,
    gateway_correlation_id: response?.correlationId ?? null,
    uses_gateway: response?.usesGateway ?? null,
    configured_gateway_max_attempts: response?.gatewayMaxAttempts ?? null,
    requested_max_tokens: response?.sentMaxTokens ?? null,
    observed_input_tokens: usage?.input ?? null,
    observed_output_tokens: usage?.output ?? null,
    observed_cached_input_tokens: cachedInput,
    observed_uncached_input_tokens: cachedInput == null ? null : usage.input - cachedInput,
    failure_class: classification?.failure_class ??
      (response ? null : failureClass || "server_error"),
    response_problem: problem,
    retry_after_seconds: classification?.retry_after_seconds ?? null,
    quota: response && !response.ok ? googleQuotaDiagnostics(response.body) : null,
  }));
}

/**
 * One provider call for one job, already paced by the caller. Returns exactly one of:
 * `{ retry429: true, actualStartAt, actualEndAt, correlationId }` (caller decides whether/how to
 * retry) or `{ result }` (a terminal AttemptResult ready for completeBatch, covering success,
 * transport failure, every non-429 HTTP status, and `deferred_late` when the lease can no
 * longer cover the call -- see leaseCoversCall).
 */
export async function attemptProviderCall({ env, b2, route, dispatchLimits, job, attemptId, idempotencyKey, maxResponseMs }) {
  if (!leaseCoversCall(job, Date.now(), maxResponseMs, resultWriteTimeoutMs(env))) {
    return { result: baseAttemptResult(job, attemptId, null, null, "deferred_late") };
  }

  let actualStartAt = null;
  const controller = new AbortController();
  const settleTimeoutMs = resultWriteTimeoutMs(env);
  // Streamed calls wait for the hop's B2 PUT before returning; add the bounded write window so a
  // slow upload after a valid provider reply cannot trigger provider_response_timeout.
  const outerTimeoutMs =
    (route.stream_response ?? dispatchLimits.providers?.[route.provider]?.stream_response) === true
      ? maxResponseMs + settleTimeoutMs
      : maxResponseMs;
  const timeout = setTimeout(() => controller.abort(), outerTimeoutMs);
  let response;
  let requestStarted = false;
  try {
    response = await callAiGateway({
      env,
      route,
      payload: job.payload,
      dispatchLimits,
      idempotencyKey,
      signal: controller.signal,
      streamResultKey:
        job.id && job.lease_token ? `results/${job.id}/${job.lease_token}.sse` : null,
      streamPutTimeoutMs: settleTimeoutMs,
      onRequestStart: () => {
        requestStarted = true;
        actualStartAt = Date.now();
      },
      shaping: {
        inputTokens: job.input_token_estimate || 0,
        reasoningLevel: laneReasoningLevel(job.purpose, route),
      },
    });
  } catch (err) {
    // Only our own deadline establishes a response timeout. DNS/TLS errors and preparation
    // failures remain ambiguous, and must not inherit a new retry policy from a generic catch.
    const failureClass = requestStarted && controller.signal.aborted
      ? "provider_response_timeout" : "server_error";
    if (requestStarted) {
      logGemmaAttempt({
        job, route, attemptId, actualStartAt, actualEndAt: Date.now(), failureClass,
      });
    }
    if (err?.b2WriteFailed) {
      return {
        result: {
          ...baseAttemptResult(
            job, attemptId, requestStarted ? actualStartAt : null, Date.now(), "retryable_error"
          ),
          observed_input_tokens: err.usage?.input ?? null,
          observed_output_tokens: err.usage?.output ?? null,
          provider_status_code: err.status ?? null,
          gateway_correlation_id: err.correlationId ?? null,
          failure_class: "server_error",
        },
      };
    }
    return {
      result: {
        ...baseAttemptResult(
          job, attemptId, requestStarted ? actualStartAt : null, Date.now(), "retryable_error"
        ),
        failure_class: failureClass,
      },
    };
  } finally {
    clearTimeout(timeout);
  }
  const actualEndAt = Date.now();
  logGemmaAttempt({ job, route, attemptId, actualStartAt, actualEndAt, response });

  if (response.status === 429) {
    const cls = classifyProviderFailure({
      status: 429,
      body: response.body,
      headers: response.headers,
      route,
      inputTokens: job.input_token_estimate,
      providerInputTokens: job.admitted_input_estimate,
    });
    const facts = parseProviderInputFacts(
      typeof response.body === "string" ? response.body : JSON.stringify(response.body ?? "")
    );
    return {
      retry429: true,
      actualStartAt,
      actualEndAt,
      correlationId: response.correlationId,
      retryAfterSeconds: cls.retry_after_seconds ?? response.retryAfterSeconds,
      failureClass: cls.failure_class,
      ruleId: cls.rule_id,
      tokenQuota: cls.token_quota ?? null,
      ...facts,
    };
  }

  // Every reply check below is the route's API shape's (chat today; JEV's systemone, review/53).
  const shape = apiShapeFor(route);
  const observedTokens = (body) => shape.observedTokens(body);

  // HTTP success can still carry a content-filter refusal. Exclude this route for the job
  // before checking for empty structured output, including on unstructured requests.
  if (response.ok && shape.contentFiltered?.(response.body)) {
    const usage = observedTokens(response.body);
    return {
      result: {
        ...baseAttemptResult(job, attemptId, actualStartAt, actualEndAt, "retryable_error"),
        observed_input_tokens: usage.input,
        observed_output_tokens: usage.output,
        provider_status_code: response.status,
        gateway_correlation_id: response.correlationId,
        failure_class: "content_policy_violation",
      },
    };
  }

  if (shape.emptyCompletion(response.status, response.body)) {
    // A 2xx carrying no completion. Never settle this as success: doing so stores a non-answer as
    // the job's durable result AND clears the route's backoff, so a provider serving nothing looks
    // healthy. Retryable, and classified as the provider's problem rather than the job's.
    const cls = classifyProviderFailure({
      status: response.status,
      body: response.body,
      headers: response.headers,
      route,
    });
    return {
      result: {
        ...baseAttemptResult(job, attemptId, actualStartAt, actualEndAt, "retryable_error"),
        provider_status_code: response.status,
        gateway_correlation_id: response.correlationId,
        failure_class: "upstream_capacity",
        classify_rule_id: cls.rule_id,
      },
    };
  }

  if (response.ok && shape.lengthTruncated(response.body)) {
    // The reply stopped at its output-token limit: whatever it holds is cut off. Never stored as a
    // result; retried, and counted per route as output_budget_exhausted so the token-budget
    // monitor can tell a too-small lane budget from a model reasoning without end.
    const usage = observedTokens(response.body);
    return {
      result: {
        ...baseAttemptResult(job, attemptId, actualStartAt, actualEndAt, "retryable_error"),
        observed_input_tokens: usage.input,
        observed_output_tokens: usage.output,
        // What the request asked for, beside what came back: a reply that stopped at the cap sent
        // is the model running on; one that stopped below it is the provider's own lower limit.
        requested_max_tokens: response.sentMaxTokens ?? null,
        provider_status_code: response.status,
        gateway_correlation_id: response.correlationId,
        failure_class: "output_budget_exhausted",
      },
    };
  }

  // Raw streamed replies carry no assembled content here; the consumer checks replyProblem after
  // assembling the stored `.sse` object and reports bad replies via /v2/jobs:reject-result.
  const structuredProblem =
    response.ok && !response.rawStream && !response.isStreamTail
      ? shape.replyProblem(job.payload, response.body)
      : null;
  if (structuredProblem) {
    // A 200 whose content is empty or not JSON, on a request that must return JSON (review/48
    // R10). Never settle it as success: that stores a non-answer and clears the route's backoff,
    // which is how NVIDIA's deepseek-v4.1-flash failed silently. The coordinator treats it as an
    // upstream-class failure -- the job retries (on another route while this one cools down) and
    // the class is counted in route_failures, so a route whose method is wrong shows up.
    const usage = observedTokens(response.body);
    return {
      result: {
        ...baseAttemptResult(job, attemptId, actualStartAt, actualEndAt, "retryable_error"),
        observed_input_tokens: usage.input,
        observed_output_tokens: usage.output,
        provider_status_code: response.status,
        gateway_correlation_id: response.correlationId,
        failure_class: structuredProblem,
      },
    };
  }

  if (response.ok) {
    const usage = observedTokens(response.body);
    if (response.rawStreamStored && response.resultKey) {
      return {
        result: {
          ...baseAttemptResult(job, attemptId, actualStartAt, actualEndAt, "success"),
          observed_input_tokens: usage.input,
          observed_output_tokens: usage.output,
          provider_status_code: response.status,
          gateway_correlation_id: response.correlationId,
          result_key: response.resultKey,
        },
      };
    }
    const resultKey = response.rawStream
      ? `results/${job.id}/${job.lease_token}.sse`
      : `results/${job.id}/${job.lease_token}.json`;
    try {
      if (response.rawStream) {
        await b2.putBytes(
          resultKey,
          response.rawStream,
          "text/event-stream; charset=utf-8",
          { timeoutMs: resultWriteTimeoutMs(env) }
        );
      } else {
        await b2.putJson(resultKey, response.body, { timeoutMs: resultWriteTimeoutMs(env) });
      }
      return {
        result: {
          ...baseAttemptResult(job, attemptId, actualStartAt, actualEndAt, "success"),
          observed_input_tokens: usage.input,
          observed_output_tokens: usage.output,
          provider_status_code: response.status,
          gateway_correlation_id: response.correlationId,
          result_key: resultKey,
        },
      };
    } catch (err) {
      console.error(`scheduled: failed to write result for job ${job.id}`, err);
      return {
        result: {
          ...baseAttemptResult(job, attemptId, actualStartAt, actualEndAt, "retryable_error"),
          observed_input_tokens: usage.input,
          observed_output_tokens: usage.output,
          provider_status_code: response.status,
          gateway_correlation_id: response.correlationId,
          failure_class: "server_error",
        },
      };
    }
  }

  const cls = classifyProviderFailure({
    status: response.status,
    body: response.body,
    headers: response.headers,
    route,
    inputTokens: job.input_token_estimate,
    providerInputTokens: job.admitted_input_estimate,
  });
  const providerInputFacts = parseProviderInputFacts(
    typeof response.body === "string" ? response.body : JSON.stringify(response.body ?? "")
  );

  return {
    result: {
      ...baseAttemptResult(
        job,
        attemptId,
        actualStartAt,
        actualEndAt,
        // 402 joins the 5xx band as retryable: it is a route-level budget signal, not a defect
        // in this job, and the coordinator blocks the whole route on it (see completeBatch).
        // Failing the job that happened to discover the exhausted budget burns one recoverable
        // job per cooldown lapse; v1's dispatcher makes the same call for the same reason.
        //
        // A 400 joins it only when the body says the provider failed (upstreamCapacityFailure).
        // This Worker is the only layer that sees response bodies -- the DO holds job rows and
        // never a payload -- so the sniffing happens here and completeBatch keys off the pair
        // (retryable_error, 400) alone.
        // A 5xx is retryable unless classify read it as this job's own defect (JEV's oversize
        // 503, which no retry can fix) or as a route input limit (handled by the coordinator).
        (response.status >= 500 &&
          cls.failure_class !== "route_input_limit" &&
          cls.failure_class !== "request_defect") ||
        response.status === 402 ||
        // A 410 (model retired) or 404 (upstream fault) is the route's problem, not this job's;
        // the coordinator requeues it (classify.js rule 8).
        cls.failure_class === "route_unavailable" ||
        cls.failure_class === "content_policy_violation" ||
        (response.status === 404 && cls.failure_class === "upstream_capacity") ||
        // Google refused this request for where it arrived from (issue #2672): not the job's
        // fault, and a later invocation from another location is served.
        cls.rule_id === GOOGLE_LOCATION_RULE_ID ||
        upstreamCapacityFailure(response.status, response.body)
          ? "retryable_error"
          : "terminal_error"
      ),
      provider_status_code: response.status,
      gateway_correlation_id: response.correlationId,
      failure_class: cls.failure_class,
      retry_after_seconds: cls.retry_after_seconds ?? null,
      rule_id: cls.rule_id,
      scope: cls.scope,
      ...providerInputFacts,
    },
  };
}

function estimatedInputTokens(job) {
  return Number(
    job.reserved_input_estimate || job.token_reservation || job.input_token_estimate || 0
  );
}

function recordActualStart(laneState, ts) {
  if (!Number.isFinite(ts)) return;
  laneState.predecessorActualStart =
    laneState.predecessorActualStart === null
      ? ts
      : Math.max(laneState.predecessorActualStart, ts);
}

function extendRetryBarrier(laneState, ts) {
  if (!Number.isFinite(ts)) return;
  laneState.retryBarrier =
    laneState.retryBarrier === null
      ? ts
      : Math.max(laneState.retryBarrier, ts);
}

function startTargetTime(laneState, minTargetTime, gapMs) {
  let targetTime = minTargetTime;
  if (laneState.predecessorActualStart !== null && gapMs > 0) {
    targetTime = Math.max(targetTime, laneState.predecessorActualStart + gapMs);
  }
  if (laneState.retryBarrier !== null) {
    targetTime = Math.max(targetTime, laneState.retryBarrier);
  }
  return targetTime;
}

/**
 * Barrier-aware wait used before payload loading (does not hold the route's start lock so a slow
 * B2 read cannot stall sibling fan-out jobs).
 */
async function waitForStartWindow({ laneState, minTargetTime, gapMs, bundleDeadline }) {
  for (;;) {
    const targetTime = startTargetTime(laneState, minTargetTime, gapMs);
    const now = Date.now();
    if (targetTime > bundleDeadline || now > bundleDeadline) return false;
    if (targetTime <= now) return true;
    await sleepUntil(targetTime);
  }
}

/**
 * Serialize start admission per route so concurrent fan-out jobs and retries honor both the
 * latest shared retryBarrier and min_inter_request_gap_ms between actual provider-call starts,
 * while leaving HTTP response handling concurrent.
 */
async function admitAttemptStart({ laneState, minTargetTime, gapMs, bundleDeadline }) {
  const previous = laneState.admissionChain;
  let release;
  laneState.admissionChain = new Promise((resolve) => { release = resolve; });
  await previous;
  try {
    for (;;) {
      const targetTime = startTargetTime(laneState, minTargetTime, gapMs);
      const now = Date.now();
      if (targetTime > bundleDeadline || now > bundleDeadline) return false;
      if (targetTime > now) {
        await sleepUntil(targetTime);
        // Re-read retryBarrier and predecessorActualStart in case a sibling updated them while
        // we slept.
        continue;
      }
      recordActualStart(laneState, now);
      return true;
    }
  } finally {
    release();
  }
}

/**
 * One job's full lifecycle within its lane: pace, read its payload, then attempt/retry until a
 * terminal AttemptResult exists. Every 429 loops back through authorizeRetry, which itself
 * enforces MAX_429_RETRIES (see coordinator.js) -- this loop does not separately bound attempts;
 * it simply keeps retrying for as long as the DO keeps authorizing.
 */
async function dispatchOneJob({ env, coordinator, b2, dispatchLimits, job, laneState, bundleDeadline, maxResponseMs, attemptLog = [] }) {
  const gapMs = Number(job.min_inter_request_gap_ms || 0);
  const estimatedInput = estimatedInputTokens(job);
  let initialBudgetHeld = true;
  const releaseInitialBudget = () => {
    if (!initialBudgetHeld) return;
    initialBudgetHeld = false;
    laneState.reservedInputTokens = Math.max(0, laneState.reservedInputTokens - estimatedInput);
  };

  let nextMinTarget = laneState.receivedAt + job.wait_ms;
  if (!(await waitForStartWindow({ laneState, minTargetTime: nextMinTarget, gapMs, bundleDeadline }))) {
    releaseInitialBudget();
    return baseAttemptResult(job, crypto.randomUUID(), null, null, "deferred_late");
  }

  let payload;
  try {
    payload = await b2.getJson(job.payload_key);
  } catch (err) {
    console.error(`scheduled: failed to read payload for job ${job.id}`, err);
    releaseInitialBudget();
    recordActualStart(laneState, Date.now());
    return baseAttemptResult(job, crypto.randomUUID(), null, null, "retryable_error");
  }
  if (payload === null) {
    console.error(`scheduled: payload missing for job ${job.id} at ${job.payload_key}`);
    releaseInitialBudget();
    recordActualStart(laneState, Date.now());
    return baseAttemptResult(job, crypto.randomUUID(), null, null, "terminal_error");
  }

  const catalogRoute = routeForId(job.route_id, dispatchLimits);
  if (!catalogRoute) {
    console.error(`scheduled: unknown route ${job.route_id} for job ${job.id}`);
    releaseInitialBudget();
    recordActualStart(laneState, Date.now());
    return baseAttemptResult(job, crypto.randomUUID(), null, null, "terminal_error");
  }
  // The claim attaches the route's active learned output cap (GH#3459); sends use the min.
  const route = {
    ...catalogRoute,
    output_cap_learned: Number(job.output_cap_learned) || 0,
  };
  if (route.dispatch_mode === "cloud_run_batch") {
    console.error(`scheduled: batch route ${job.route_id} cannot use hosted execution`);
    releaseInitialBudget();
    recordActualStart(laneState, Date.now());
    return baseAttemptResult(job, crypto.randomUUID(), null, null, "retryable_error");
  }
  const idempotencyKey = routeSupportsProviderIdempotency(route, dispatchLimits)
    ? job.provider_idempotency_key || null
    : null;
  const jobWithPayload = { ...job, payload };
  // Same bound for every attempt of this job, including in-window 429/5xx retries.
  const routeMaxResponseMs = effectiveResponseMs(route, maxResponseMs);
  const routeTpm = Number(route?.tpm || 0);
  let inWindow5xxRetries = 0;
  const max5xxInWindowRetries = 4;
  let lastFailureResult = null;
  let pendingRetryTokens = 0;
  let pendingSupersededAttempt = null;
  let pendingUnusedRetryAuth = false;

  for (;;) {
    const admitted = await admitAttemptStart({
      laneState,
      minTargetTime: nextMinTarget,
      gapMs,
      bundleDeadline,
    });
    if (!admitted) {
      if (pendingRetryTokens > 0) {
        laneState.reservedInputTokens = Math.max(0, laneState.reservedInputTokens - pendingRetryTokens);
        pendingRetryTokens = 0;
      }
      if (lastFailureResult) {
        return pendingUnusedRetryAuth
          ? { ...lastFailureResult, unused_retry_authorization: true }
          : lastFailureResult;
      }
      releaseInitialBudget();
      return baseAttemptResult(job, crypto.randomUUID(), null, null, "deferred_late");
    }
    if (pendingSupersededAttempt) {
      attemptLog.push(pendingSupersededAttempt); // superseded attempt, telemetry only
      pendingSupersededAttempt = null;
    }
    initialBudgetHeld = false;
    pendingRetryTokens = 0;
    pendingUnusedRetryAuth = false;

    const attemptId = crypto.randomUUID();
    const outcome = await attemptProviderCall({
      env,
      b2,
      route,
      dispatchLimits,
      job: jobWithPayload,
      attemptId,
      idempotencyKey,
      maxResponseMs: routeMaxResponseMs,
    });

    const canFitInTpmWindow =
      routeTpm <= 0 || laneState.reservedInputTokens + estimatedInput <= routeTpm;

    if (outcome.result) {
      const isGoogle5xx =
        route?.provider === "gemini" &&
        outcome.result.outcome === "retryable_error" &&
        Number.isInteger(outcome.result.provider_status_code) &&
        [500, 503].includes(outcome.result.provider_status_code);

      // An in-window retry consumes another prompt reservation in the provider's rolling 60s
      // arrival window. Count sibling jobs on the same route too so concurrent retries cannot
      // collectively exceed the route's TPM allowance and trigger a 429 refusal.
      if (isGoogle5xx && inWindow5xxRetries < max5xxInWindowRetries && canFitInTpmWindow) {
        // Paced backoff capped at 5 seconds per maintainer contract
        const baseMs = Math.min(5000, 1000 * 2 ** inWindow5xxRetries);
        const backoffMs = Math.min(5000, Math.round(baseMs * (0.8 + Math.random() * 0.4)));
        if (Date.now() + backoffMs + 2000 < bundleDeadline) {
          inWindow5xxRetries += 1;
          if (jobWithPayload.attempt_ordinal != null) jobWithPayload.attempt_ordinal += 1;
          recordActualStart(laneState, outcome.result.actual_start_at);
          pendingSupersededAttempt = { job, result: outcome.result };
          lastFailureResult = outcome.result;
          // Reserve synchronously before sleeping so siblings cannot double-book the remaining TPM.
          if (routeTpm > 0) {
            laneState.reservedInputTokens += estimatedInput;
            pendingRetryTokens = estimatedInput;
          }
          nextMinTarget = Date.now() + backoffMs;
          await sleepUntil(nextMinTarget);
          continue;
        }
      }

      recordActualStart(laneState, outcome.result.actual_start_at);
      return outcome.result;
    }

    // 429: ask the DO whether (and when) a retry is authorized.
    recordActualStart(laneState, outcome.actualStartAt);
    const failureResult = {
      ...baseAttemptResult(
        job,
        attemptId,
        outcome.actualStartAt,
        outcome.actualEndAt,
        "terminal_error"
      ),
      provider_status_code: 429,
      gateway_correlation_id: outcome.correlationId,
      failure_class: outcome.failureClass,
      rule_id: outcome.ruleId,
      requested_input_tokens: outcome.requested_input_tokens ?? null,
      limit_input_tokens: outcome.limit_input_tokens ?? null,
    };
    const auth = await coordinator.authorizeRetry(
      job.id,
      job.lease_token,
      attemptId,
      Date.now(),
      outcome.retryAfterSeconds,
      outcome.failureClass,
      outcome.tokenQuota
    );
    if (!auth.authorized) {
      return failureResult;
    }
    // Always publish the authorized retry delay to siblings before deciding whether this job
    // itself can retry, so jobs that skip due to TPM budget or deadline do not hide the barrier.
    extendRetryBarrier(laneState, auth.retry_not_before);
    // authorizeRetry already incremented jobs.attempts for this granted retry; if the deadline or
    // shared TPM budget prevents starting it, mark it unused so completeBatch refunds the increment.
    const canFit429Retry =
      routeTpm <= 0 || laneState.reservedInputTokens + estimatedInput <= routeTpm;
    if (auth.retry_not_before > bundleDeadline || !canFit429Retry) {
      return { ...failureResult, unused_retry_authorization: true };
    }
    if (jobWithPayload.attempt_ordinal != null) jobWithPayload.attempt_ordinal += 1;
    pendingSupersededAttempt = {
      job,
      result: {
        ...baseAttemptResult(job, attemptId, outcome.actualStartAt, outcome.actualEndAt, "retryable_error"),
        provider_status_code: 429,
        failure_class: outcome.failureClass,
      },
    };
    lastFailureResult = failureResult;
    pendingUnusedRetryAuth = true;
    if (routeTpm > 0) {
      laneState.reservedInputTokens += estimatedInput;
      pendingRetryTokens = estimatedInput;
    }
    nextMinTarget = auth.retry_not_before;
    await sleepUntil(nextMinTarget);
    // Loop: re-attempt with a fresh attempt_id, still bounded by the DO's own retry count.
  }
}

/**
 * review/44 Unit 6: claim one paced dispatch window, run each route lane independently and
 * just-in-time (no B2 access before a job's own wait_ms elapses, no bulk pre-fetch -- see the
 * unit's own "do not" guardrails), and report every attempt in one completeBatch call.
 */
async function runScheduledDispatch(env, scheduledTime, releaseCleanup = () => {}) {
  const b2 = b2ClientFromEnv(env);
  if (!b2) {
    console.error("scheduled: B2 credentials not configured; cannot execute claimed plan");
    return;
  }

  const coordinator = getCoordinator(env);
  const dispatchLimits = env.DISPATCH_LIMITS_OVERRIDE || DISPATCH_LIMITS;
  const dispatchWindowSeconds = Number(env.DISPATCH_WINDOW_SECONDS || 25);

  const claimNow = Date.now();
  const plan = await coordinator.claimDispatchWindow(claimNow, dispatchWindowSeconds);
  if (!plan.jobs || plan.jobs.length === 0) {
    // Keep empty cron ticks explainable in Workers Logs. The DO also persists this snapshot for
    // /v2/stats, but the log puts the reason next to the scheduled invocation that observed it.
    console.log(JSON.stringify({
      event: "scheduled_claim_empty",
      reason: plan.claim_reason || "unknown",
      diagnostics: plan.claim_diagnostics || {},
    }));
    return; // no B2 access, no further DO calls
  }

  // review/58 WP1a: one line per claimed tick, from the claim response alone (no extra DO call).
  // in_flight_calls and active_bundles are the DO's counts BEFORE this bundle was added;
  // admissible_calls (review/58 WP3b) is the in-flight ceiling the routes allowed at that moment,
  // so in_flight_calls_before / admissible_calls is section 9's "in-flight / admissible".
  const claimDiagnostics = plan.claim_diagnostics || {};
  console.info(JSON.stringify({
    event: "scheduled_claim",
    bundle_id: plan.bundle_id,
    claimed_jobs: plan.jobs.length,
    route_ids: [...new Set(plan.jobs.map((job) => job.route_id))],
    in_flight_calls_before: claimDiagnostics.in_flight_calls ?? null,
    admissible_calls: claimDiagnostics.admissible_calls ?? null,
    active_bundles_before: claimDiagnostics.active_bundles ?? null,
    candidate_jobs: claimDiagnostics.candidate_jobs ?? null,
    no_eligible_route: claimDiagnostics.no_eligible_route ?? null,
  }));

  const receivedAt = Date.now(); // wait_ms is relative to THIS instant, not plan-build time
  const bundleDeadline = receivedAt + dispatchWindowSeconds * 1000;
  const maxResponseMs = Number(env.MAX_RESPONSE_SECONDS || 720) * 1000;

  // The invocation's sixth connection is shared by the Gemma network probe (never on a cleanup
  // tick) and cleanup (only on one), so at most one of them uses it. With fewer than six lanes it
  // is free at once; with six it opens when the first lane settles and closes its connection.
  let openSlot;
  const slotFree = new Promise((resolve) => { openSlot = resolve; });
  const releaseSlot = () => { openSlot(); releaseCleanup(); };

  const googleGemmaRoutes = plan.jobs.map(job => routeForId(job.route_id, dispatchLimits))
    .filter(route => route?.provider === "gemini" && /^gemma-4-/.test(route.upstream_model || ""));
  // One bounded diagnostic set per qualifying bundle, concurrently with inference. No R2/DO writes.
  // The probe IP is NOT the AI Gateway-to-Google IP; bundle ID joins it to individual attempts.
  const networkObservation = googleGemmaRoutes.length === 0 ? Promise.resolve() :
    (networkProbeAllowed(env, plan.jobs.length, scheduledTime)
      ? slotFree.then(() => observeBundleNetwork())
      : Promise.resolve({ probe_status: "skipped_budget" }))
      .then(facts => console.info(JSON.stringify({
        event: "gemma_execution_network", bundle_id: plan.bundle_id,
        observed_at: Date.now(), network_path: "worker_to_cloudflare_trace_and_aws", ...facts,
      })));

  const lanes = new Map();
  const leaseDurationMs = Number(env.LEASE_DURATION_SECONDS || 840) * 1000;
  for (const job of withLeaseDeadlines(plan.jobs, claimNow, leaseDurationMs)) {
    // A route that takes several jobs per bundle runs them concurrently, one lane per job, each
    // still waiting for its own planned start. Other routes keep one sequential lane.
    const fanOut = routeForId(job.route_id, dispatchLimits)?.max_jobs_per_bundle > 1;
    const lane = fanOut ? `${job.route_id} ${job.id}` : job.route_id;
    if (!lanes.has(lane)) lanes.set(lane, []);
    lanes.get(lane).push({ ...job, diagnostic_bundle_id: plan.bundle_id });
  }
  if (lanes.size < MAX_INVOCATION_CONNECTIONS) releaseSlot();
  // Shared by a route's lanes, so a 429 retry barrier, start spacing, and TPM budget cover all
  // concurrent siblings on that route.
  const laneStates = new Map();
  for (const laneJobs of lanes.values()) {
    const routeId = laneJobs[0].route_id;
    if (!laneStates.has(routeId)) {
      laneStates.set(routeId, {
        receivedAt,
        predecessorActualStart: null,
        retryBarrier: null,
        admissionChain: Promise.resolve(),
        reservedInputTokens: 0,
      });
    }
    const state = laneStates.get(routeId);
    for (const job of laneJobs) state.reservedInputTokens += estimatedInputTokens(job);
  }

  const results = [];
  const attemptLog = []; // superseded attempts (in-window retries), for bundle_completed only
  // review/58 WP4: each job's final result is handed to the settler, which commits settled
  // results early through partial completions (early_release.js) and sends the rest with the
  // final completeBatch. EARLY_SLOT_RELEASE_ENABLED 0 restores the single commit.
  const settler = createBundleSettler({
    coordinator,
    bundleId: plan.bundle_id,
    executionToken: plan.execution_token,
    totalJobs: plan.jobs.length,
    laneCount: lanes.size,
    startAt: receivedAt,
    config: earlyReleaseConfigFromEnv(env),
    maxConnections: MAX_INVOCATION_CONNECTIONS,
    onError: (err, { final = false } = {}) => {
      console.error(
        `scheduled: ${final ? "completeBatch" : "completePartial"} failed for bundle ` +
        `${plan.bundle_id}: ${describeError(err)}`
      );
    },
  });
  // Promise.allSettled over independent lanes -- safe without a separate concurrency limiter
  // because claimDispatchWindow already caps distinct routes at MAX_CONCURRENT_ROUTE_LANES (see
  // Unit 4/Unit 6's own guardrail on why this constant exists).
  await Promise.allSettled(
    [...lanes.entries()].map(async ([, laneJobs]) => {
      const laneState = laneStates.get(laneJobs[0].route_id);
      try {
      for (const job of laneJobs) {
        let result;
        try {
          result = await dispatchOneJob({
            env,
            coordinator,
            b2,
            dispatchLimits,
            job,
            laneState,
            bundleDeadline,
            maxResponseMs,
            attemptLog,
          });
        } catch (err) {
          // An unexpected exception here must still produce a completeBatch result -- letting it
          // propagate would leave this settlement "rejected" (swallowed by Promise.allSettled
          // below) with nothing pushed for this job, stranding it `leased` with no diagnostic
          // trace until the lease-expiry sweep eventually reaps it.
          console.error(`scheduled: unexpected error dispatching job ${job.id}`, err);
          result = baseAttemptResult(job, crypto.randomUUID(), null, null, "retryable_error");
          recordActualStart(laneState, Date.now());
        }
        if (result !== null) {
          results.push(result);
          settler.settle(result);
        }
      }
      } finally {
        releaseSlot();
        settler.laneClosed();
      }
    })
  );

  await networkObservation;
  const commit = await settler.finish();
  logBundleCompleted({
    plan, results, attemptLog, claimNow, commitAt: commit.commitAt, commitOk: commit.commitOk,
    dispatchLimits, maxResponseMs, releases: commit.releases, partialFlushes: commit.partialFlushes,
    commits: commit.commits, partialRefused: commit.partialRefused,
  });
}

/**
 * review/58 WP1a: one line per bundle once its calls settle, covering every call on every route
 * (successful non-Gemma calls are logged nowhere else). `hold_ms` is how long the call's slot
 * stayed held after the call ended: until the commit that released it (review/58 WP4), named by
 * `released_by` ("partial" or "final"). A superseded in-window attempt reports its job's release.
 * No payload, response or error text.
 */
function logBundleCompleted({
  plan, results, attemptLog = [], claimNow, commitAt, commitOk, dispatchLimits, maxResponseMs,
  releases = new Map(), partialFlushes = 0, commits = 1, partialRefused = null,
}) {
  const jobsById = new Map(plan.jobs.map((job) => [job.id, job]));
  const attempts = [
    ...attemptLog.map(({ result }) => ({ result, final: false })),
    ...results.map((result) => ({ result, final: true })),
  ];
  console.info(JSON.stringify({
    event: "bundle_completed",
    bundle_id: plan.bundle_id,
    bundle_duration_ms: commitAt - claimNow,
    commit_ok: commitOk,
    partial_flushes: partialFlushes,
    commits,
    partial_refused: partialRefused,
    calls: attempts.map(({ result, final }) => {
      const job = jobsById.get(result.job_id);
      const started = Number.isFinite(result.actual_start_at) ? result.actual_start_at : null;
      const ended = Number.isFinite(result.actual_end_at) ? result.actual_end_at : null;
      const release = releases.get(result.job_id);
      const releasedAt = Number.isFinite(release?.releasedAt) ? release.releasedAt : commitAt;
      return {
        route_id: job?.route_id ?? null,
        purpose: job?.purpose ?? null,
        final,
        outcome: result.outcome,
        failure_class: result.failure_class ?? null,
        provider_status_code: result.provider_status_code ?? null,
        call_duration_ms: started !== null && ended !== null ? ended - started : null,
        // The timeout this call ran under: the route's own value, capped by the global one.
        response_timeout_ms: job
          ? effectiveResponseMs(routeForId(job.route_id, dispatchLimits), maxResponseMs)
          : null,
        hold_ms: ended !== null ? Math.max(0, releasedAt - ended) : null,
        released_by: release?.releasedBy ?? "final",
      };
    }),
  }));
}


/**
 * review/44's B2-only payload lifecycle: the DO owns the job rows but holds no B2 credentials,
 * so retiring a terminal job is a two-phase handshake -- purgePendingBatch moves a bounded batch
 * to 'purge_pending' and hands back their keys, this Worker deletes those keys, then confirmPurge
 * drops the rows. Both DO methods have existed (and been tested) since Phase 2 but nothing ever
 * called them, so `jobs` and its B2 objects grew without bound.
 *
 * Crash-safe by construction: a failure after the B2 deletes but before confirmPurge simply
 * repeats on the next run (confirmPurge is idempotent), and a key that is already gone deletes
 * cleanly. A job is only ever eligible once it is terminal AND older than
 * COMPLETED_RETENTION_DAYS, so this can never delete a result a client has not had the chance
 * to read.
 */
async function runScheduledCleanup(env, scheduledTime, dispatchSlotFree = Promise.resolve()) {
  const intervalMinutes = Number(env.CLEANUP_INTERVAL_MINUTES || 10);
  if (!Number.isFinite(intervalMinutes) || intervalMinutes <= 0) return;
  // Cloudflare always supplies scheduledTime for a real cron firing. Without it we cannot know
  // where in the cadence we are, so skip rather than run this on every single tick.
  if (!Number.isFinite(scheduledTime)) return;
  if (new Date(scheduledTime).getUTCMinutes() % intervalMinutes !== 0) return;

  // Every connection cleanup opens (coordinator RPCs included) waits until dispatch has a free
  // slot -- see runScheduledDispatch.
  await dispatchSlotFree;

  const coordinator = getCoordinator(env);
  // Hourly exact recount of the queued-job counter (maintained by explicit deltas, not triggers).
  if (new Date(scheduledTime).getUTCMinutes() === 0) {
    try {
      await coordinator.recountQueuedJobs();
    } catch (err) {
      console.error(`scheduled: recountQueuedJobs failed: ${describeError(err)}`);
    }
  }
  const b2 = b2ClientFromEnv(env);
  if (!b2) return;
  // Matches validateConfig's default and its subrequest-budget bound (2 B2 deletes per job).
  const limit = Number(env.PURGE_BATCH_LIMIT || 15);

  let pending;
  try {
    pending = await coordinator.purgePendingBatch(limit);
  } catch (err) {
    console.error(`scheduled: purgePendingBatch failed: ${describeError(err)}`);
    return;
  }
  const jobs = pending?.jobs || [];
  if (jobs.length === 0) return;

  const purgedIds = [];
  for (const job of jobs) {
    const keys = [job.payload_key, job.result_key].filter(Boolean);
    try {
      // Sequential, not Promise.all: cleanup holds one connection at a time (see above).
      for (const key of keys) await b2.delete(key);
      purgedIds.push(job.id);
    } catch (err) {
      // Leave this job in 'purge_pending' and retry it next run rather than confirming a purge
      // whose B2 objects are still present -- dropping the row is what would orphan them.
      console.error(`scheduled: B2 delete failed for job ${job.id}: ${describeError(err)}`);
    }
  }
  if (purgedIds.length === 0) return;
  try {
    await coordinator.confirmPurge(purgedIds);
  } catch (err) {
    console.error(`scheduled: confirmPurge failed: ${describeError(err)}`);
  }
}


export default {
  async fetch(request, rawEnv, ctx) {
    const env = withTuning(rawEnv);
    try {
      validateConfig(env);
    } catch (err) {
      return errorResponse(500, "configuration_error", err.message);
    }
    // review/58 §12.12 (#2682): the private placed-egress hop (src/placed_egress.js).
    const egress = await handlePlacedEgress(request, env);
    if (egress) return egress;
    // review/75: isolated streamed-call hop (src/stream_hop.js) over the same self-binding.
    const streamHop = await handleStreamHop(request, env, { b2Factory: b2ClientFromEnv });
    if (streamHop) return streamHop;
    return handleRequest(request, env, ctx);
  },

  async scheduled(event, rawEnv, ctx) {
    const env = withTuning(rawEnv);
    // review/58 WP6b: fire due producer workflows. Detached, never throws, never awaited here.
    ctx.waitUntil(runProducerTriggers(env, event?.scheduledTime));
    try {
      validateConfig(env);
    } catch (err) {
      console.error("scheduled: configuration_error", err);
      return;
    }
    // Both run detached via ctx.waitUntil with no caller left to catch a rejection -- an
    // uncaught throw inside either (e.g. the claimDispatchWindow DO RPC, called unguarded below)
    // becomes an unhandled rejection, which Cloudflare surfaces as a bare `outcome: "exception"`
    // with the cron pattern as the message and no other detail (confirmed against production
    // 2026-08-28: an occurrence of exactly this shape, right after this schema/retention work
    // deployed, carried nothing beyond "* * * * *" -- the real cause was never recoverable from
    // that log entry). Catch and log with full detail here, matching describeError's existing use
    // everywhere else in this file, rather than adding yet another incident where the actual
    // error was thrown away by the runtime's own reporting.
    let releaseCleanup;
    const dispatchSlotFree = new Promise((resolve) => { releaseCleanup = resolve; });
    ctx.waitUntil(
      runScheduledDispatch(env, event?.scheduledTime, releaseCleanup)
        .catch((err) => {
          console.error(`scheduled: runScheduledDispatch failed: ${describeError(err)}`);
        })
        .finally(releaseCleanup)
    );
    ctx.waitUntil(
      runScheduledCleanup(env, event?.scheduledTime, dispatchSlotFree).catch((err) => {
        console.error(`scheduled: runScheduledCleanup failed: ${describeError(err)}`);
      })
    );
  },
};
