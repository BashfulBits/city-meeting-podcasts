/**
 * Route catalog selection for LLM Dispatch v2.
 *
 * Pure extraction of the retired v1 Worker's (llm-dispatch-proxy) model-alias-resolution and
 * route-eligibility pattern (per review/44 Phase 1's "extract only pure route-catalog selection
 * and response-normalization helpers from v1; do not fork provider credential logic without
 * tests") -- adapted here for v2's own claimDispatchWindow admission pass rather than v1's
 * single-job selectRouteForModel. dispatch_limits.json is compiled by
 * scripts/compile_llm_limits.py from the same config/provider_limits.yml v1 uses, and written to
 * this Worker's own src/ directory (not imported across Worker directories) so v2 has no
 * build-time dependency on v1's directory continuing to exist past its Phase 3 retirement.
 */

import {
  effectivePromptCap, effectiveTokenPromptCap, inputSizeRefusal, outputReserveFor,
  routeInputTokenRatio, scaledInputTokens,
} from "./calibration.js";

/** Follow model_aliases until a non-aliased (canonical) model name is reached. */
export function canonicalModelName(model, dispatchLimits) {
  let current = model;
  const seen = new Set();
  const aliases = dispatchLimits?.model_aliases || {};
  while (typeof aliases[current] === "string" && !seen.has(current)) {
    seen.add(current);
    current = aliases[current];
  }
  return current;
}

/** Look up one route by id, attaching the canonical model name it was selected under. */
export function routeFromCatalog(routeId, dispatchLimits, model) {
  const stored = dispatchLimits?.routes_by_id?.[routeId];
  return stored ? { ...stored, route_id: routeId, model } : null;
}

// Reverse of model_routes_map (model -> [route_ids]), built lazily and cached per dispatchLimits
// object identity -- there can be more than one live catalog object in a test process (a real
// DISPATCH_LIMITS import plus a per-test DISPATCH_LIMITS_OVERRIDE), so a single module-level cache
// would leak a stale mapping across them. A WeakMap key means a discarded test catalog's entry is
// GC'd for free, and a keyless plain object is never accidentally cached against `undefined`.
const _routeModelCache = new WeakMap();

/**
 * The canonical model a given `route_id` serves. `routes_by_id` entries carry no `model` field of
 * their own (confirmed against the real compiled catalog) -- `model_routes_map` is the only place
 * that association exists, and only in the model -> routes direction, so this builds the reverse
 * map once per catalog rather than scanning it on every call.
 */
export function modelForRouteId(routeId, dispatchLimits) {
  if (!routeId || !dispatchLimits) return null;
  // A route can sit in several pools (`also_serves` in config/provider_limits.yml), so the pool
  // scan below is ambiguous for it. The compiler records each route's primary model explicitly;
  // prefer that, and keep the scan only for catalogs compiled before the field existed.
  const primary = dispatchLimits.routes_by_id?.[routeId]?.model;
  if (typeof primary === "string" && primary) return primary;
  let cache = _routeModelCache.get(dispatchLimits);
  if (!cache) {
    cache = new Map();
    for (const [model, routeIds] of Object.entries(dispatchLimits.model_routes_map || {})) {
      if (!Array.isArray(routeIds)) continue;
      for (const id of routeIds) {
        if (!cache.has(id)) cache.set(id, model);
      }
    }
    _routeModelCache.set(dispatchLimits, cache);
  }
  return cache.get(routeId) ?? null;
}

/**
 * Check a request against one route's context ceilings.
 *
 * `input_context_limit` is the route's effective total context window. The provider still gets a
 * separate `output_context_limit` guard because a model can expose a smaller output maximum than
 * its total window (for example, Airforce's Mistral Medium route).
 *
 * `hard_input_ceiling` is an optional, measured per-request input ceiling (e.g. Google Gemma's
 * 16k TPM token bucket). Requests exceeding it must never be admitted to this route and must fall
 * through to alternative routes (e.g. NVIDIA NIM).
 *
 * The size test is `inputSizeRefusal` (calibration.js), the same gate the pacing check applies.
 * `sizing` carries the live inputs of that gate -- `{ inputRatio, admitRatio, route, now }` (or
 * `{ skipSizeGate: true }` for a context-window-only check): the
 * calibrated ratios and the route as merged with its ledger (learned accepted/rejected sizes). A
 * caller with no live data (enqueue-time indexing, structural checks) omits it and gets the
 * catalog's configured ceiling and prior ratio, as before.
 */
export function routeFitsContext(route, inputTokens, outputTokens, sizing = null) {
  // The caller passes the job's raw chars/4 estimate; every limit below is in the provider's own
  // tokenizer units, so scale by the route's measured ratio first (calibration.js).
  const inputRatio = Number.isFinite(sizing?.inputRatio)
    ? sizing.inputRatio
    : routeInputTokenRatio(route);
  const admit = Number.isFinite(sizing?.admitRatio)
    ? Math.min(sizing.admitRatio, inputRatio)
    : inputRatio;
  const rawEstimate = inputTokens;
  // Review/69: with the gate on and a counted size, the count IS the input size
  // in provider tokens. No ratio is formed; the raw prompt cap does not apply.
  const counted = sizing?.tokenCountAdmission && Number.isFinite(sizing?.countedTokens)
    && sizing.countedTokens > 0 ? sizing.countedTokens : null;
  inputTokens = counted != null ? counted : scaledInputTokens(inputTokens, admit);
  const contextLimit = route.input_context_limit || 32768;
  const outputLimit = route.output_context_limit || 1024;
  const effectiveRoute = sizing?.route || route;
  if (!sizing?.skipSizeGate && counted != null) {
    const tokenCap = effectiveTokenPromptCap(effectiveRoute, sizing?.now);
    if (tokenCap > 0 && counted > tokenCap) return false;
  } else if (!sizing?.skipSizeGate) {
    const promptCap = effectivePromptCap(effectiveRoute, sizing?.now);
    if (promptCap > 0 && rawEstimate > promptCap) return false;
  }
  // Tolerant here: this coarse filter only decides which routes a claim may consider. Whether
  // a near miss is actually tried is the claim's drain-pass decision (earliestSafeStart).
  if (
    !sizing?.skipSizeGate &&
    inputSizeRefusal(sizing?.route || route, counted != null ? counted : rawEstimate, {
      inputRatio: counted != null ? 1 : inputRatio,
      admitRatio: counted != null ? 1 : sizing?.admitRatio,
      now: sizing?.now,
      tolerant: true,
      reasoningLevel: sizing?.reasoningLevel ?? null,
      counted: counted != null,
      // The same reservation pacing books (the measured forecast, never above max_tokens): the
      // full max_tokens here refused jobs that pacing and the oversize check both accepted, so
      // they stayed queued for good.
      outputReserve: outputReserveFor(
        { max_output_token_estimate: outputTokens }, sizing?.outputForecast
      ),
    })
  ) {
    return false;
  }
  return (
    inputTokens <= contextLimit &&
    outputTokens <= outputLimit &&
    inputTokens + outputTokens <= contextLimit
  );
}

/** Parse a job's `policy_json` (string or already-parsed object), never throwing. */
export function jobPolicy(job) {
  try {
    return typeof job.policy_json === "string" ? JSON.parse(job.policy_json) : job.policy_json || {};
  } catch {
    return {};
  }
}

/** Whether the provider charges a request's chars/4 against its limit, not its real tokens. */
export function admitsOnEstimate(route, dispatchLimits) {
  return Boolean(
    route?.admits_on_estimate || dispatchLimits?.routes_by_id?.[route?.route_id]?.admits_on_estimate
  );
}

/**
 * The ratio of the producer's real token count for this job on this route's model
 * (`policy.input_tokens_by_model`, from the model's own tokenizer) to its chars/4 estimate, or
 * null when it sent none. With it the size gates and token accounting use the count itself
 * instead of the learned ratio. Producer data, so an implausible ratio is ignored.
 */
function countedPair(job, route, dispatchLimits) {
  const counts = jobPolicy(job).input_tokens_by_model;
  if (!counts || typeof counts !== "object") return null;
  // The physical route's primary model names the tokenizer, whichever pool the job came through.
  // A provider that admits on the producer's chars/4 estimate has no use for a token count.
  if (admitsOnEstimate(route, dispatchLimits)) return null;
  const name = modelForRouteId(route?.route_id, dispatchLimits) || route?.model || "";
  const model = canonicalModelName(name, dispatchLimits);
  const count = Object.hasOwn(counts, model) ? Number(counts[model]) : NaN;
  const estimate = Number(job?.input_token_estimate);
  if (!(count > 0 && estimate > 0)) return null;
  const ratio = count / estimate;
  return ratio >= 0.25 && ratio <= 8 ? { count, estimate } : null;
}

export function countedInputRatio(job, route, dispatchLimits) {
  const pair = countedPair(job, route, dispatchLimits);
  return pair == null ? null : pair.count / pair.estimate;
}

/**
 * The producer's real token count for this job on this route's model, in provider tokens,
 * or null when it sent none (review/69). Same plausibility guard as the ratio form.
 */
export function countedInputTokens(job, route, dispatchLimits) {
  const pair = countedPair(job, route, dispatchLimits);
  return pair == null ? null : pair.count;
}

/** `policy_json` without the producer's token counts, for a job whose payload has changed. */
export function withoutTokenCounts(policyJson) {
  const { input_tokens_by_model: counts, ...policy } = jobPolicy({ policy_json: policyJson });
  return counts === undefined ? policyJson : JSON.stringify(policy);
}

/** `sizing` for `routeFitsContext` with the job's counted ratio, when it has one. */
function countedSizing(job, route, dispatchLimits, sizing) {
  const ratio = countedInputRatio(job, route, dispatchLimits);
  return ratio == null ? sizing : { ...sizing, inputRatio: ratio, admitRatio: ratio };
}

/** Route ids that rejected this job's input size (`jobs.size_excluded_routes`, a JSON array). */
export function sizeExcludedRoutes(job) {
  return excludedRoutes(job?.size_excluded_routes);
}

/** Google TPM refusals for this packet, not evidence of an input-size limit. */
export function quotaExcludedRoutes(job) {
  return excludedRoutes(job?.quota_excluded_routes);
}

/** Settled response deadlines per physical route; two deadlines exhaust that route for a job. */
export function responseTimeoutCounts(job) {
  try {
    const raw = job?.response_timeout_routes;
    const parsed = typeof raw === "string" ? JSON.parse(raw) : raw;
    return new Map(Object.entries(parsed && !Array.isArray(parsed) ? parsed : {})
      .filter(([id, count]) => id && Number.isInteger(count) && count > 0)
      .map(([id, count]) => [id, Math.min(2, count)]));
  } catch {
    return new Map();
  }
}

export function timeoutExcludedRoutes(job) {
  return new Set([...responseTimeoutCounts(job)].filter(([, count]) => count >= 2)
    .map(([id]) => id));
}

/** Failures of one kind on one route that use up its turn for a job (review/78 §4.1). Size
 * refusals and response timeouts keep their own columns (one refusal; two timeouts). */
export const ROUTE_TURN_LIMITS = Object.freeze({ invalid: 1, defect: 1, server_error: 3 });

/** `jobs.route_turns`: `{route_id: {invalid, defect, server_error, policy}}`. */
export function routeTurns(job) {
  try {
    const raw = job?.route_turns;
    const parsed = typeof raw === "string" ? JSON.parse(raw) : raw;
    return new Map(Object.entries(parsed && !Array.isArray(parsed) ? parsed : {})
      .filter(([id, counts]) => id && counts && typeof counts === "object"));
  } catch {
    return new Map();
  }
}

/** Routes this job has finished with: refused for size, timed out twice, or failed it
 * ROUTE_TURN_LIMITS times. Quota refusals are tracked separately (quotaExcludedRoutes). */
export function turnedRouteIds(job) {
  const turned = new Set([...sizeExcludedRoutes(job), ...timeoutExcludedRoutes(job)]);
  for (const [id, counts] of routeTurns(job)) {
    if (Object.entries(ROUTE_TURN_LIMITS).some(([kind, limit]) => counts[kind] >= limit)) {
      turned.add(id);
    }
  }
  return turned;
}

/** Whether smaller packets could help a job whose routes are all used up: something about its size
 * or its reply failed, not only the provider refusing its content or its request. */
export function splitWorthy(job) {
  const turns = routeTurns(job);
  return responseTimeoutCounts(job).size > 0 ||
    [...turns.values()].some((counts) => counts.invalid > 0) ||
    [...sizeExcludedRoutes(job)].some((id) => !turns.get(id)?.policy);
}

function excludedRoutes(raw) {
  if (!raw) return new Set();
  try {
    const parsed = typeof raw === "string" ? JSON.parse(raw) : raw;
    return new Set(Array.isArray(parsed) ? parsed.filter((id) => typeof id === "string") : []);
  } catch {
    return new Set();
  }
}

/** Physical pins may only narrow the job's declared logical model pool. */
export function routeIdsOutsideModelPool(job, dispatchLimits) {
  const policy = jobPolicy(job);
  if (policy?.allowed_route_ids === undefined) return [];
  const pins = policy.allowed_route_ids;
  if (!Array.isArray(pins) || pins.length === 0 || pins.some((id) => typeof id !== "string" || !id.trim())) {
    return ["<invalid-allowed-route-ids>"];
  }
  if (new Set(pins).size !== pins.length) return ["<duplicate-allowed-route-id>"];
  const models = [
    ...(Array.isArray(policy.allowed_models) ? policy.allowed_models : []),
    ...(Array.isArray(policy.backup_models) ? policy.backup_models : []),
  ];
  const poolRouteIds = new Set();
  for (const rawModel of models) {
    if (typeof rawModel !== "string" || !rawModel.trim()) continue;
    const canonical = canonicalModelName(rawModel.trim(), dispatchLimits);
    for (const routeId of dispatchLimits.model_routes_map?.[canonical] || []) {
      poolRouteIds.add(routeId);
    }
  }
  return pins.filter((routeId) => !poolRouteIds.has(routeId));
}

/**
 * Whether `policy.backup_models` should be folded into a job's eligible model list right now.
 *
 * Three independent triggers. The third, `policy.primaries_down`, is set by the coordinator. The
 * other two mirror `LaneConfig.backup_models`/`backup_after_attempts`
 * (citypods/compute/llm_lanes.py): (a) `job.attempts` (a durable, cross-lease dispatch counter,
 * counted by each claim and granted 429 retry in coordinator.js) has reached the configured threshold without a
 * successful response, or (b) `job.schema_retry_count` is at least 1 -- this job is itself a
 * schema-correction clone (see `schemaRetry`), which is already evidence of one confirmed
 * structural JSON-output failure on the model that produced it, a different failure class from
 * ordinary capacity/latency retries.
 */
export function backupModelsActive(job, policy) {
  const backupModels = Array.isArray(policy?.backup_models) ? policy.backup_models : [];
  const threshold = policy?.backup_after_attempts;
  if (backupModels.length === 0 || !Number.isInteger(threshold) || threshold <= 0) return false;
  // Set by the coordinator once every primary route is down (_activateBackupsForDownPrimaries).
  if (policy.primaries_down === true) return true;
  const attempts = Number.isInteger(job.attempts) ? job.attempts : 0;
  const schemaRetryCount = Number.isInteger(job.schema_retry_count) ? job.schema_retry_count : 0;
  return attempts >= threshold || schemaRetryCount >= 1;
}

function expandModelRouting(models, structuralCatalog) {
  const routing = structuralCatalog?.model_routing;
  if (!routing || typeof routing !== "object") return models;
  const out = [];
  const seen = new Set();
  for (const rawModel of models) {
    if (typeof rawModel !== "string" || !rawModel.trim()) continue;
    const trimmed = rawModel.trim();
    const canonical = canonicalModelName(trimmed, structuralCatalog);
    if (!seen.has(canonical)) {
      seen.add(canonical);
      out.push(trimmed);
    }
  }
  for (const rawModel of models) {
    if (typeof rawModel !== "string" || !rawModel.trim()) continue;
    const canonical = canonicalModelName(rawModel.trim(), structuralCatalog);
    const targets = routing[canonical];
    if (!Array.isArray(targets)) continue;
    for (const target of targets) {
      if (typeof target !== "string" || !target.trim()) continue;
      const trimmedTarget = target.trim();
      const targetCanonical = canonicalModelName(trimmedTarget, structuralCatalog);
      if (!seen.has(targetCanonical)) {
        seen.add(targetCanonical);
        out.push(trimmedTarget);
      }
    }
  }
  return out;
}

/** Every model a job may use. Structural fallback uses the full configured catalog, never
 * admission's pause-filtered catalog or live quota/health state. Omitting the catalog retains
 * the original attempts/schema-only behavior for callers that cannot establish structural fit. */
export function modelsForJob(job, policy, structuralCatalog = null, sizingFor = null) {
  const allowedModels = Array.isArray(policy?.allowed_models) ? policy.allowed_models : [];
  const backupModels = Array.isArray(policy?.backup_models) ? policy.backup_models : [];
  if (backupModelsActive(job, policy)) {
    return expandModelRouting([...allowedModels, ...backupModels], structuralCatalog);
  }
  const threshold = policy?.backup_after_attempts;
  if (!structuralCatalog || backupModels.length === 0 ||
      !Number.isInteger(threshold) || threshold <= 0) {
    return expandModelRouting(allowedModels, structuralCatalog);
  }
  const turned = turnedRouteIds(job);
  const allowedRouteIds = Array.isArray(policy?.allowed_route_ids)
    ? new Set(policy.allowed_route_ids)
    : null;
  const primaryFits = allowedModels.some((rawModel) => {
    if (typeof rawModel !== "string" || !rawModel.trim()) return false;
    const canonical = canonicalModelName(rawModel.trim(), structuralCatalog);
    return (structuralCatalog.model_routes_map?.[canonical] || []).some((routeId) => {
      if (allowedRouteIds && !allowedRouteIds.has(routeId)) return false;
      if (turned.has(routeId)) return false;
      const route = structuralCatalog.routes_by_id?.[routeId];
      return (
        route &&
        // A paused (rpd: 0) primary normally still holds backups back, so the job waits for it.
        // Once another primary has used its turn, the alternative would be failing the job.
        !(turned.size > 0 && route.rpd != null && Number(route.rpd) === 0) &&
        (policy.allow_paid || route.free || route.dispatch_mode === "cloud_run_batch") &&
        routeFitsContext(
          route,
          job.input_token_estimate || 0,
          job.max_output_token_estimate || 0,
          // The structural caller skips the size gate to collect routes; deciding whether the
          // primary fits (and so whether backups activate) must still apply it.
          countedSizing(job, { ...route, route_id: routeId }, structuralCatalog, sizingFor
            ? { ...sizingFor({ ...route, route_id: route.route_id ?? routeId }, job), skipSizeGate: false }
            : null)
        )
      );
    });
  });
  return expandModelRouting(
    primaryFits ? allowedModels : [...allowedModels, ...backupModels],
    structuralCatalog
  );
}

/**
 * Every route a job's stored policy (policy_json: { allowed_models, allowed_route_ids,
 * allow_paid, backup_models, backup_after_attempts }) can legally reach. `allowed_route_ids`, when
 * present, intersects the logical model pool and can only narrow it; it never adds a route.
 * Routes are also filtered for combined input/output context-window compatibility -- capacity/
 * pacing eligibility (RPM/TPM/buffer/blocked_until) is a separate live-ledger check, see pacing.js.
 *
 * Returns routes in model_routes_map's own catalog order (config/provider_limits.yml's authored
 * order, e.g. "high-capacity workhorses" listed first) with no additional ranking -- Unit 4's
 * admission passes take the first route with capacity, so catalog order alone determines
 * preference among otherwise-equal candidates. This intentionally does not replicate v1's
 * rankRoutes(): v1 ranks against its own R2-based ledger, which v2 does not share.
 *
 * `sizingFor(route, job)` (optional) supplies the live size-gate inputs for a route -- see
 * routeFitsContext -- so the claim filters on the same calibrated, learned sizes as the pacing
 * check. Without it the filter uses the catalog's configured values.
 */
export function routesEligibleFor(
  job,
  dispatchLimits,
  structuralCatalog = dispatchLimits,
  sizingFor = null
) {
  const eligible = routesWithATurnLeft(job, dispatchLimits, structuralCatalog, sizingFor);
  // A route that timed out once waits until every other route has had a first try. Judged on the
  // full catalog, so a route that is only paused right now still holds the second try back.
  const timeouts = responseTimeoutCounts(job);
  if (!eligible.some((route) => timeouts.has(route.route_id))) return eligible;
  const turns = routeTurns(job);
  // A learned ceiling only steers, so a route it rules out is still owed its first try. A
  // configured one does not: a route the packet cannot fit is never tried, so it must not hold the
  // second try back, even for a caller that lists routes by context window alone. When it did, the
  // oversize check saw only the small route and failed the job `unadmissible` (2026-12-27).
  const configuredOnly = sizingFor && ((route, candidate) => {
    const sizing = sizingFor(route, candidate);
    return { ...sizing, skipSizeGate: false, route: withoutLearnedCeilings(sizing?.route || route) };
  });
  const pool = routesWithATurnLeft(job, structuralCatalog, structuralCatalog, configuredOnly);
  return pool.some((route) => !timeouts.has(route.route_id) && !turns.has(route.route_id))
    ? eligible.filter((route) => !timeouts.has(route.route_id))
    : eligible;
}

/** A route without what it has learned from refusals, leaving only its configured limits. */
export function withoutLearnedCeilings(route) {
  return { ...route, prompt_cap_estimate: 0, prompt_cap_tokens: 0, input_rejected_min: 0 };
}

function routesWithATurnLeft(job, dispatchLimits, structuralCatalog, sizingFor) {
  const policy = jobPolicy(job);
  const modelsToConsider = modelsForJob(job, policy, structuralCatalog, sizingFor);
  const allowPaid = Boolean(policy?.allow_paid);
  const allowedRouteIds = policy?.allowed_route_ids === undefined
    ? null
    : new Set(Array.isArray(policy.allowed_route_ids)
      ? policy.allowed_route_ids.filter((id) => typeof id === "string" && id.trim())
      : []);
  const inputTokens = job.input_token_estimate || 0;
  const outputTokens = job.max_output_token_estimate || 0;
  const turned = turnedRouteIds(job);
  const quotaExcluded = quotaExcludedRoutes(job);

  const seenRouteIds = new Set();
  const eligible = [];
  for (const rawModel of modelsToConsider) {
    const canonical = canonicalModelName(rawModel, dispatchLimits);
    const routeIds = dispatchLimits.model_routes_map?.[canonical] || [];
    for (const routeId of routeIds) {
      if (allowedRouteIds && !allowedRouteIds.has(routeId)) continue;
      if (seenRouteIds.has(routeId)) continue;
      // A route that has had its turn is not retried for this job (it stays eligible for every
      // other job).
      if (turned.has(routeId)) continue;
      if (quotaExcluded.has(routeId)) continue;
      const route = routeFromCatalog(routeId, dispatchLimits, canonical);
      if (!route) continue;
      if (route.dispatch_mode === "cloud_run_batch") continue;
      // An explicit rpd: 0 is the catalog's paused-route convention. Filter it before the
      // free/paid admission decision; otherwise a paused free route can outrank a paid sibling,
      // and the final pacing check treats zero as immediately ready.
      if (route.rpd != null && Number(route.rpd) === 0) continue;
      if (!allowPaid && !route.free) continue;
      const sizing = countedSizing(job, route, dispatchLimits, sizingFor?.(route, job) ?? null);
      if (!routeFitsContext(route, inputTokens, outputTokens, sizing)) continue;
      seenRouteIds.add(routeId);
      eligible.push(route);
    }
  }
  return eligible;
}
