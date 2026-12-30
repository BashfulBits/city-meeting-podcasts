/**
 * Worker health report (`GET /v2/stats?health=1`).
 *
 * Categorizes the routes the scheduler can use and the jobs it cannot move, and turns each
 * problem into concrete next actions for a scheduled remediation agent. It is read-only and
 * uses only data the coordinator already keeps:
 *
 *   - the lightweight `stats()` snapshot (scheduler singleton, live queue depth, pauses, row
 *     budget, recovery counters, decision-batch counters, claim diagnostics);
 *   - the route ledger rows and route-health map, both bounded by the static catalog;
 *   - today's bounded `route_failures` cells (route x class, never per-job history).
 *
 * It never calls `detailedStats()` or scans retained jobs/queued jobs beyond the live queued
 * rows `stats()` already reads for per-lane pending counts.
 */

import {
  availableTokenCredit,
  burstTokenLimit,
  dailyTokenDebt,
  effectiveBufferSeconds,
  nextZonedMidnightMs,
  routeResetTimezone,
  rpmWindowDurationMs,
  zonedDateKey,
} from "./pacing.js";

export const HEALTH_REPORT_VERSION = 1;
export const QUEUED_WARN_MS = 30 * 60_000;
export const QUEUED_ERROR_MS = 2 * 60 * 60_000;
export const DECISION_BATCH_WARN_SECONDS = 30 * 60;
export const MAINTENANCE_ALARM_OVERDUE_MS = 5 * 60_000;

export const FAILURE_FINDING_THRESHOLDS = Object.freeze({
  route_gone: 1,
  route_forbidden: 1,
  route_not_found: 1,
  own_rpm: 20,
  own_tpm: 20,
  unknown_429: 20,
  provider_response_timeout: 1,
  job_unroutable: 1,
  input_over_route_ceiling: 1,
});

const AVAILABILITY_CLASSES = new Set(["route_gone", "route_forbidden", "route_not_found"]);
const RATE_CLASSES = new Set(["own_rpm", "own_tpm", "unknown_429"]);

function configuredLimit(value) {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function action(fields) {
  const out = {
    kind: fields.kind,
    description: fields.description,
    safe_to_automate: Boolean(fields.safe_to_automate),
  };
  if (fields.request !== undefined) out.request = fields.request;
  if (fields.preconditions !== undefined) out.preconditions = fields.preconditions;
  if (fields.wait_until !== undefined) out.wait_until = fields.wait_until;
  if (fields.verify !== undefined) out.verify = fields.verify;
  return out;
}

/** Stable key for an action object so identical actions collapse regardless of key order. */
function stableJson(value) {
  if (Array.isArray(value)) return `[${value.map(stableJson).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value).sort()
      .map((key) => `${JSON.stringify(key)}:${stableJson(value[key])}`)
      .join(",")}}`;
  }
  return JSON.stringify(value ?? null);
}

/** Only an exact action object is a duplicate; different safety notes or preconditions stay. */
function actionIdentity(item) {
  return stableJson(item);
}

/** Keep only the first copy of an action shared by overlapping findings. */
function collapseDuplicateActions(findings) {
  const owners = new Map();
  for (const finding of findings) {
    if (!Array.isArray(finding.actions)) continue;
    const kept = [];
    const sharedWith = new Set();
    for (const item of finding.actions) {
      const key = actionIdentity(item);
      const owner = owners.get(key);
      if (owner !== undefined) {
        if (owner !== finding.code) sharedWith.add(owner);
        continue;
      }
      owners.set(key, finding.code);
      kept.push(item);
    }
    finding.actions = kept;
    if (sharedWith.size > 0) {
      finding.shared_actions_with = [...sharedWith].sort();
    } else {
      delete finding.shared_actions_with;
    }
  }
  return findings;
}

function exhaustionReason({ catalogRoute, route, ledger, now, providerPool, providerFraction }) {
  if (providerPool && Number(providerPool.remaining) <= 0) {
    return {
      reason: "provider_daily_quota_exhausted",
      resetsAt: providerPool.rpd_resets_at ?? null,
    };
  }
  const timeZone = routeResetTimezone(route);
  const rpdLimit = configuredLimit(catalogRoute.rpd);
  const rpdUsed = ledger && ledger.rpd_day_key === zonedDateKey(now, timeZone)
    ? Number(ledger.rpd_count) || 0
    : 0;
  if (rpdLimit !== null && rpdLimit > 0 && rpdUsed >= rpdLimit) {
    return { reason: "rpd_exhausted", resetsAt: nextZonedMidnightMs(now, timeZone) };
  }
  const rpmLimit = configuredLimit(catalogRoute.rpm);
  const windowMs = rpmWindowDurationMs(route);
  const windowStart = Number(ledger?.rpm_window_start) || 0;
  const rpmCount = Number(ledger?.rpm_count) || 0;
  if (
    rpmLimit !== null && rpmLimit > 0 && windowStart > 0 &&
    now - windowStart < windowMs && rpmCount >= rpmLimit
  ) {
    return { reason: "rpm_exhausted", resetsAt: windowStart + windowMs };
  }
  const tpd = Number(catalogRoute.tpd);
  if (Number.isFinite(tpd) && tpd > 0 && dailyTokenDebt(route, now) >= tpd) {
    return { reason: "tpd_exhausted", resetsAt: null };
  }
  const tpm = Number(catalogRoute.tpm);
  const tokenCredit = Number.isFinite(tpm) && tpm > 0 ? availableTokenCredit(route, now) : 1;
  if (tpm > 0 && tokenCredit <= 0) {
    const needed = Math.max(0, burstTokenLimit(route) - tokenCredit);
    return {
      reason: "tpm_exhausted",
      resetsAt: now + Math.max(1, Math.ceil((needed / tpm) * 60_000)),
    };
  }
  if (providerFraction === 0) {
    return { reason: "provider_daily_quota_exhausted", resetsAt: null };
  }
  return { reason: "zero_capacity", resetsAt: null };
}

/**
 * Categorize one catalog route from its catalog entry, ledger row, health-ladder entry and
 * current pause/credential state. No I/O: every value comes from the caller's bounded reads.
 */
export function classifyRoute({
  routeId,
  catalogRoute,
  model,
  ledger,
  health,
  capacity,
  inFlight = 0,
  providerPool = null,
  providerFraction = 1,
  paused = null,
  credentialOk = true,
  routeConcurrency = null,
  providerInFlight = 0,
  providerConcurrency = null,
  windowSeconds = null,
  now,
}) {
  const route = ledger ? { ...catalogRoute, ...ledger } : { ...catalogRoute };
  route.route_id = routeId;
  route.reset_timezone = routeResetTimezone(catalogRoute);
  const timeZone = routeResetTimezone(route);
  const rpdLimit = configuredLimit(catalogRoute.rpd);
  const rpdUsed = ledger && ledger.rpd_day_key === zonedDateKey(now, timeZone)
    ? Number(ledger.rpd_count) || 0
    : 0;
  const rpdResetsAt = nextZonedMidnightMs(now, timeZone);
  const rpmLimit = configuredLimit(catalogRoute.rpm);
  const rpmCount = Number(ledger?.rpm_count) || 0;
  const rpmWindowStart = Number(ledger?.rpm_window_start) || 0;
  const rpmWindowMs = rpmWindowDurationMs(route);
  const rpmActive = rpmLimit !== null && rpmLimit > 0 && rpmWindowStart > 0 &&
    now - rpmWindowStart < rpmWindowMs;
  const rpmResetsAt = rpmActive ? rpmWindowStart + rpmWindowMs : null;
  const tpdLimit = configuredLimit(catalogRoute.tpd);
  const tpdDebt = Number.isFinite(Number(catalogRoute.tpd)) && Number(catalogRoute.tpd) > 0
    ? dailyTokenDebt(route, now)
    : Number(ledger?.tpd_used) || 0;
  const bufferRemaining = ledger ? effectiveBufferSeconds(ledger, now) : 0;
  const bufferBlocks = bufferRemaining > 0 &&
    (windowSeconds == null || bufferRemaining * 1000 >= windowSeconds * 1000);
  const blockedUntil = Number(ledger?.blocked_until) || null;
  const blockedRemaining = blockedUntil !== null && blockedUntil > now
    ? Math.ceil((blockedUntil - now) / 1000)
    : 0;
  const lastStatus = ledger?.last_provider_status ?? null;
  const paymentStreak = Number(ledger?.payment_required_streak) || 0;
  const healthRung = Number(health?.rung) || 0;
  const healthUntil = health?.until != null ? Number(health.until) : null;
  const healthClass = health?.class || null;

  let category = "healthy";
  let reason = null;
  let resetsAt = null;
  let nextAutoRecoveryAt = null;

  if (rpdLimit === 0) {
    category = "stood_down";
    reason = "route_paused_config";
  } else if (paused) {
    category = "paused";
    const scopeKind = paused.scope === "global" ? "global" : paused.scope.split(":")[0];
    reason = `dispatch_pause_${scopeKind}`;
    nextAutoRecoveryAt = Number(paused.paused_until) || null;
  } else if (!credentialOk) {
    category = "misconfigured";
    reason = "missing_api_key";
  } else if (blockedUntil !== null && blockedUntil > now) {
    category = "backoff";
    if (healthRung > 0 && healthUntil !== null && now < healthUntil) {
      reason = `health_ladder_${healthClass || "unknown"}`;
    } else if (lastStatus === 410) {
      reason = "route_gone";
    } else if (lastStatus === 403) {
      reason = "route_forbidden";
    } else if (lastStatus === 404) {
      reason = "route_not_found";
    } else if (lastStatus === 402 || paymentStreak > 0) {
      reason = "payment_required";
    } else if (Number(lastStatus) >= 500) {
      reason = "provider_server_error";
    } else if (lastStatus === 429) {
      reason = "rate_limited_cooldown";
    } else {
      reason = "route_cooldown";
    }
    nextAutoRecoveryAt = blockedUntil;
  } else if (healthRung > 0 && healthUntil !== null && now < healthUntil) {
    category = "backoff";
    reason = `health_ladder_${healthClass || "unknown"}`;
    nextAutoRecoveryAt = healthUntil;
  } else if (capacity === 0 && bufferBlocks) {
    category = "backoff";
    reason = "rate_limit_buffer";
    nextAutoRecoveryAt = now + Math.ceil(bufferRemaining * 1000);
  } else if (capacity === 0) {
    category = "exhausted";
    const exhausted = exhaustionReason({
      catalogRoute, route, ledger, now, providerPool, providerFraction,
    });
    reason = exhausted.reason;
    resetsAt = exhausted.resetsAt;
    nextAutoRecoveryAt = resetsAt;
  } else if (healthRung > 0) {
    category = "half_open";
    reason = inFlight > 0 ? "health_ladder_probe_in_flight" : "health_ladder_half_open";
  }

  return {
    route_id: routeId,
    model: model || catalogRoute.model || null,
    provider: catalogRoute.provider || null,
    category,
    reason,
    capacity: Number.isFinite(capacity) ? capacity : null,
    in_flight: inFlight,
    route_concurrency: routeConcurrency,
    provider_in_flight: providerInFlight,
    provider_concurrency: providerConcurrency,
    blocked_until: blockedUntil,
    blocked_remaining_seconds: blockedRemaining,
    buffer_seconds: Number(ledger?.buffer_seconds) || 0,
    buffer_remaining_seconds: Math.round(bufferRemaining),
    throttle_streak: Number(ledger?.throttle_streak) || 0,
    payment_required_streak: paymentStreak,
    last_provider_status: lastStatus,
    rpd_limit: rpdLimit,
    rpd_used: rpdUsed,
    rpd_remaining: rpdLimit !== null && rpdLimit > 0 ? Math.max(0, rpdLimit - rpdUsed) : null,
    rpd_resets_at: rpdLimit !== null && rpdLimit > 0 ? rpdResetsAt : null,
    rpm_limit: rpmLimit,
    rpm_used: rpmCount,
    rpm_resets_at: rpmActive ? rpmResetsAt : null,
    tpd_limit: tpdLimit,
    tpd_debt: Math.round(tpdDebt),
    health_rung: healthRung,
    health_class: healthClass,
    health_until: healthUntil,
    health_half_open: healthRung > 0 && (healthUntil === null || healthUntil <= now),
    health_failures: health
      ? {
        timeout: Number(health.timeout) || 0,
        capacity: Number(health.capacity) || 0,
        defect: Number(health.defect) || 0,
      }
      : null,
    credential_ok: credentialOk,
    paused: paused
      ? {
        scope: paused.scope,
        paused_until: paused.paused_until,
        remaining_seconds: Math.max(0, Math.ceil((Number(paused.paused_until) - now) / 1000)),
        reason: paused.reason || "",
      }
      : null,
    provider_pool: providerPool
      ? {
        limit: providerPool.limit,
        used: providerPool.used,
        remaining: providerPool.remaining,
        rpd_resets_at: providerPool.rpd_resets_at ?? null,
      }
      : null,
    resets_at: resetsAt,
    next_auto_recovery_at: nextAutoRecoveryAt,
  };
}

function pauseResumeAction(pause) {
  if (pause.scope === "global") {
    return action({
      kind: "worker_api",
      description: "Resume global dispatch only if the pause is stale or no longer intended.",
      request: { method: "POST", path: "/v2/dispatch:resume", body: { scope: "global" } },
      preconditions: ["The pause reason is unknown/stale or the operator confirms it is no longer needed."],
      safe_to_automate: false,
      verify: "GET /v2/dispatch:pause-status?scope=global shows no global pause; the next claim tick can run.",
    });
  }
  const provider = pause.scope.startsWith("provider:");
  const target = provider
    ? pause.scope.slice("provider:".length)
    : pause.scope.slice("route:".length);
  const scope = provider ? "provider" : "route";
  return action({
    kind: "worker_api",
    description: `Resume paused ${pause.scope} only if the pause is stale or no longer intended.`,
    request: {
      method: "POST",
      path: "/v2/dispatch:resume",
      body: { scope, target },
    },
    preconditions: ["The pause reason is unknown/stale or the operator confirms it is no longer needed."],
    safe_to_automate: false,
    verify: `GET /v2/dispatch:pause-status?scope=${scope}&target=${encodeURIComponent(target)} shows the pause gone and in-flight work drains normally.`,
  });
}

function actionsForEmptyClaim(report, now) {
  const claim = report.claim || {};
  const reason = claim.last_reason;
  const actions = [];
  const nextMidnight = nextZonedMidnightMs(now, "UTC");
  if (reason === "daily_row_budget") {
    actions.push(action({
      kind: "wait",
      description: "Row-write budget stopped claims; wait for the UTC day rollover.",
      wait_until: nextMidnight,
      safe_to_automate: true,
      verify: "GET /v2/stats?health=1 shows row_budget.claims_open true on the new UTC day.",
    }));
  } else if (reason === "daily_bundle_limit" || reason === "daily_lease_limit") {
    actions.push(action({
      kind: "wait",
      description: `Daily ${reason === "daily_bundle_limit" ? "bundle" : "lease"} cap reached; wait for the UTC day rollover (or raise the configured cap deliberately).`,
      wait_until: nextMidnight,
      safe_to_automate: true,
      verify: "GET /v2/stats?health=1 shows bundles/leases claiming on the new UTC day.",
    }));
  } else if (reason === "active_bundle_limit" || reason === "in_flight_call_limit") {
    actions.push(action({
      kind: "wait",
      description: "Active bundles/calls are at their configured ceiling; wait for in-flight work to complete or reduce pressure from producers.",
      safe_to_automate: true,
      verify: "GET /v2/stats?health=1 shows active bundles below the limit and queued work claims.",
    }));
  } else if (reason === "no_eligible_route") {
    actions.push(action({
      kind: "inspect",
      description: "The latest empty claim found queued work with no eligible route. Read the queued lanes and route reasons in this report, and run the daily no-route report (`llm-no-route-report` workflow) to group jobs by refusal reason; then fix lane/catalog config or wait for routes to recover.",
      preconditions: ["Read-only diagnosis first; do not cancel jobs or change config without the grouped reasons."],
      safe_to_automate: true,
      verify: "GET /v2/stats?health=1 no longer reports empty claims with queued work, and queued lanes drain.",
    }));
  } else if (reason === "dispatch_window_capacity") {
    actions.push(action({
      kind: "wait",
      description: "Queued work could not fit the dispatch window. Wait for in-flight work/backoff to clear; inspect routes.backoff/exhausted if it persists.",
      safe_to_automate: true,
      verify: "GET /v2/stats?health=1 shows a claim tick claiming work and queued age falling.",
    }));
  } else if (reason === "dispatch_paused") {
    actions.push(action({
      kind: "wait",
      description: "A dispatch pause is holding claims; resolve the active pause finding (resume only if unintended).",
      safe_to_automate: true,
      verify: "GET /v2/dispatch:pause-status?scope=global shows no global pause.",
    }));
  }
  actions.push(action({
    kind: "verify",
    description: "Inspect the claim diagnostics and route lists in this report before changing anything; they name the binding rejection/gate.",
    safe_to_automate: true,
    verify: "GET /v2/stats?health=1 shows last_claim_reason and rejections moving off the failing gate after a fix or wait.",
  }));
  return actions;
}

export function buildFindings(report) {
  const findings = [];
  const now = report.now;
  const queued = Number(report.queued?.total) || 0;
  const oldestQueuedAgeMs = report.queued?.oldest_age_ms ?? null;
  const counts = report.routes?.counts || {};
  const routeLists = report.routes || {};
  const pauses = Array.isArray(report.dispatch_pauses) ? report.dispatch_pauses : [];
  const globalPause = pauses.find((pause) => pause.scope === "global") || null;
  const otherPauses = pauses.filter((pause) => pause.scope !== "global");
  const expiredBundles = Number(report.leases?.expired_bundles) || 0;
  const expiredLeases = Number(report.leases?.expired_leases) || 0;

  if (globalPause) {
    const until = Number(globalPause.paused_until) || now;
    findings.push({
      code: "global_dispatch_paused",
      severity: queued > 0 ? "warning" : "info",
      summary: `Global dispatch pause is active until ${new Date(until).toISOString()} (${Math.max(0, Math.ceil((until - now) / 1000))} s left).`,
      evidence: {
        scope: globalPause.scope,
        paused_until: until,
        reason: globalPause.reason || "",
        queued_jobs: queued,
      },
      actions: [
        action({
          kind: "wait",
          description: "If the pause was set on purpose (probe, canary or maintenance), wait for it to expire; dispatch resumes automatically.",
          wait_until: until,
          safe_to_automate: true,
          verify: "GET /v2/stats?health=1 shows no dispatch_pauses and queued jobs begin claiming.",
        }),
        pauseResumeAction(globalPause),
      ],
    });
  }

  if (otherPauses.length > 0) {
    findings.push({
      code: "routes_paused_by_operator",
      severity: queued > 0 ? "warning" : "info",
      summary: `${otherPauses.length} provider/route pause(s) are active; affected routes cannot take work.`,
      evidence: {
        pauses: otherPauses.map((pause) => ({
          scope: pause.scope,
          paused_until: pause.paused_until,
          remaining_seconds: Math.max(0, Math.ceil((Number(pause.paused_until) - now) / 1000)),
          reason: pause.reason || "",
        })),
      },
      actions: [
        ...otherPauses.slice(0, 5).map((pause) => pauseResumeAction(pause)),
        action({
          kind: "wait",
          description: "Operator pauses expire on their own within an hour; wait if the pause is intentional.",
          safe_to_automate: true,
          verify: "GET /v2/stats?health=1 shows dispatch_pauses empty or only intended entries.",
        }),
      ],
    });
  }

  const rowBudget = report.row_budget;
  if (rowBudget && (!rowBudget.claims_open || !rowBudget.enqueue_open)) {
    const claimsClosed = !rowBudget.claims_open;
    const nextMidnight = nextZonedMidnightMs(now, "UTC");
    findings.push({
      code: "row_budget_exhausted",
      severity: claimsClosed && queued > 0 ? "error" : "warning",
      summary: claimsClosed
        ? `DO row-write budget stopped claims at ${rowBudget.rows_written_today} rows (claim stop ${rowBudget.claim_stop}); queued work waits for the UTC day rollover.`
        : `DO row-write budget closed enqueue at ${rowBudget.rows_written_today} rows (enqueue stop ${rowBudget.enqueue_stop}).`,
      evidence: {
        rows_written_today: rowBudget.rows_written_today,
        enqueue_stop: rowBudget.enqueue_stop,
        claim_stop: rowBudget.claim_stop,
        optional_stop: rowBudget.optional_stop,
        account_safe_stop: rowBudget.account_safe_stop,
        enqueue_open: rowBudget.enqueue_open,
        claims_open: rowBudget.claims_open,
        queued_jobs: queued,
      },
      actions: [
        action({
          kind: "wait",
          description: "Wait for the UTC day rollover; the row budget resets at 00:00 UTC.",
          wait_until: nextMidnight,
          safe_to_automate: true,
          verify: "GET /v2/stats?health=1 shows row_budget.enqueue_open and claims_open true after 00:00 UTC.",
        }),
        action({
          kind: "worker_api",
          description: "If Cloudflare's platform logs show more rows were written today than the DO's estimate (for example after an eviction), raise the estimate with the observed minimum; never lower it.",
          request: {
            method: "POST",
            path: "/v2/row-budget:reconcile",
            body: {
              utc_day: new Date(now).toISOString().slice(0, 10),
              minimum_rows_written: rowBudget.rows_written_today,
              observed_through_at: now,
              reason: "Worker health report: reconcile row budget from platform logs",
            },
          },
          preconditions: [
            "Only use a real platform observation from today's Cloudflare dashboard/logs.",
            "Replace minimum_rows_written with the observed total; the coordinator only raises today's estimate.",
            "Do not call this without evidence; a wrong raise closes the day for dispatch.",
          ],
          safe_to_automate: false,
          verify: "GET /v2/stats?health=1 shows the intended rows_written_today and claims_open/enqueue_open state.",
        }),
      ],
    });
  }

  const ingressReasons = (report.ingress?.reasons || []).filter((item) => item !== "daily_row_budget");
  if (ingressReasons.length > 0) {
    findings.push({
      code: "ingress_limits_reached",
      severity: "warning",
      summary: `New LLM jobs cannot be admitted: ${ingressReasons.join(", ")}.`,
      evidence: {
        reasons: ingressReasons,
        queued_jobs: queued,
        lanes: (report.ingress?.lanes || []).filter((lane) =>
          ingressReasons.some((item) => item.endsWith(`:${lane.purpose}`))
        ).slice(0, 10),
      },
      actions: [
        action({
          kind: "wait",
          description: "Daily admission caps and queue-full conditions clear at the UTC day rollover or as lanes drain.",
          wait_until: nextZonedMidnightMs(now, "UTC"),
          safe_to_automate: true,
          verify: "GET /v2/ingress-status shows open true after the queue drains or the day rolls.",
        }),
        action({
          kind: "config",
          description: "If a purpose is consistently out of budget, adjust its `llm_lanes` entry in config/site_config.yml (daily_write_units, reserved_write_units, max_queued_jobs), run python scripts/compile_llm_lanes.py, and redeploy the Worker deliberately.",
          preconditions: ["Only after confirming the lane's real demand and capacity; a config PR is required."],
          safe_to_automate: false,
          verify: "GET /v2/stats?health=1 shows ingress.open true and the affected lane below its budget.",
        }),
      ],
    });
  }

  if (queued > 0 && Number(counts.total) > 0 && Number(counts.healthy) === 0) {
    const nextRecovery = routeLists.next_auto_recovery_at ?? null;
    findings.push({
      code: "no_healthy_routes_with_queued_work",
      severity: "error",
      summary: `No route is healthy while ${queued} job(s) wait: ${counts.backoff ?? 0} backoff, ${counts.exhausted ?? 0} exhausted, ${counts.half_open ?? 0} half-open, ${counts.paused ?? 0} paused, ${counts.misconfigured ?? 0} misconfigured, ${counts.stood_down ?? 0} stood down.`,
      evidence: {
        queued_jobs: queued,
        route_counts: counts,
        next_auto_recovery_at: nextRecovery,
        backoff_routes: (routeLists.backoff || []).slice(0, 10).map((route) => ({
          route_id: route.route_id, reason: route.reason,
          blocked_until: route.blocked_until, resets_at: route.resets_at,
        })),
        exhausted_routes: (routeLists.exhausted || []).slice(0, 10).map((route) => ({
          route_id: route.route_id, reason: route.reason, resets_at: route.resets_at,
        })),
        misconfigured_routes: (routeLists.misconfigured || []).map((route) => route.route_id).slice(0, 10),
      },
      actions: [
        ...(Number(nextRecovery) > now ? [action({
          kind: "wait",
          description: "Wait for the earliest automatic recovery listed in next_auto_recovery_at (cooldown end, quota reset, or buffer decay), then re-check health.",
          wait_until: Number(nextRecovery),
          safe_to_automate: true,
          verify: "GET /v2/stats?health=1 shows at least one healthy route and queued work claiming.",
        })] : []),
        action({
          kind: "inspect",
          description: "If no automatic recovery applies, check the backoff/exhausted/misconfigured route findings (missing keys, retired routes, quota limits) and fix the cause before unblocking.",
          safe_to_automate: true,
          verify: "GET /v2/stats?health=1 shows routes.healthy > 0 with the same or fewer queued jobs.",
        }),
      ],
    });
  }

  if (queued > 0 && oldestQueuedAgeMs != null && oldestQueuedAgeMs >= QUEUED_WARN_MS) {
    const severity = oldestQueuedAgeMs >= QUEUED_ERROR_MS ? "error" : "warning";
    const topLanes = (report.queued?.lanes || []).slice(0, 5);
    findings.push({
      code: "queued_jobs_stuck",
      severity,
      summary: `${queued} queued job(s); the oldest has waited ${(oldestQueuedAgeMs / 60000).toFixed(1)} minutes${topLanes.length ? ` (oldest lane: ${topLanes[0].purpose})` : ""}.`,
      evidence: {
        queued_jobs: queued,
        oldest_age_ms: oldestQueuedAgeMs,
        lanes: topLanes,
        last_claim_result: report.claim?.last_result ?? null,
        last_claim_reason: report.claim?.last_reason ?? null,
        empty_count_today: report.claim?.empty_count_today ?? 0,
        reason_counts_today: report.claim?.reason_counts_today ?? {},
      },
      actions: actionsForEmptyClaim(report, now),
    });
  }

  if (queued > 0 && report.claim?.last_result === "empty") {
    findings.push({
      code: "claims_empty_with_queue",
      severity: "warning",
      summary: `The latest claim was empty (${report.claim.last_reason || "unknown reason"}) while ${queued} job(s) are queued.`,
      evidence: {
        last_claim_at: report.claim.last_at,
        last_claim_reason: report.claim.last_reason,
        empty_count_today: report.claim.empty_count_today,
        reason_counts_today: report.claim.reason_counts_today,
        rejections: report.claim.last_empty_diagnostics?.rejections ?? {},
        route_health: report.claim.last_empty_diagnostics?.routes?.route_health ?? {},
        route_capacity: report.claim.last_empty_diagnostics?.routes?.route_capacity ?? {},
        route_concurrency: report.claim.last_empty_diagnostics?.routes?.route_concurrency ?? {},
        candidate_frontiers: report.claim.last_empty_diagnostics?.candidate_frontiers ?? {},
      },
      actions: actionsForEmptyClaim(report, now),
    });
  }

  if (expiredBundles > 0 || expiredLeases > 0) {
    const claimsOpen = Boolean(rowBudget?.claims_open);
    findings.push({
      code: "expired_leases_or_bundles",
      severity: "warning",
      summary: `${expiredBundles} expired active bundle(s) and ${expiredLeases} expired leased job(s) are waiting for the claim reaper.`,
      evidence: {
        expired_bundles: expiredBundles,
        expired_leases: expiredLeases,
        active_bundles: report.leases?.active_bundles ?? 0,
        active_calls: report.leases?.active_calls ?? 0,
        recovery: report.recovery ?? {},
      },
      actions: [
        action({
          kind: "wait",
          description: claimsOpen && !globalPause
            ? "The next claim tick reaps expired bundles and requeues expired leases; wait for it to run."
            : "Claims are paused or budget-stopped, so reap waits for those gates to clear (see pause/row-budget findings).",
          wait_until: claimsOpen && !globalPause ? now + 60_000 : undefined,
          safe_to_automate: true,
          verify: "GET /v2/stats?health=1 shows expired_bundles and expired_leases at 0 and recovery.last_jobs_requeued advancing.",
        }),
        action({
          kind: "inspect",
          description: "If expired leases persist while claims are open, inspect the Worker's scheduled cron/logs and recovery counters for repeated claim errors.",
          safe_to_automate: true,
          verify: "Scheduled Worker invocations complete and recovery checks advance.",
        }),
      ],
    });
  }

  const stuckBatches = [];
  for (const [model, info] of Object.entries(report.decision_batches?.by_model || {})) {
    const purpose = info?.by_purpose?.["judge:anchor"] || {};
    const age = Number(purpose.oldest_queued_age_seconds);
    if (Number(purpose.queued) > 0 && Number.isFinite(age) && age >= DECISION_BATCH_WARN_SECONDS) {
      stuckBatches.push({
        model,
        queued: Number(purpose.queued),
        oldest_queued_age_seconds: age,
        in_flight: Number(purpose.in_flight) || 0,
      });
    }
  }
  if (stuckBatches.length > 0) {
    findings.push({
      code: "decision_batches_stuck",
      severity: "warning",
      summary: `${stuckBatches.length} decision-batch model queue(s) have queued jobs older than ${DECISION_BATCH_WARN_SECONDS / 60} minutes.`,
      evidence: { models: stuckBatches },
      actions: [
        action({
          kind: "inspect",
          description: "Decision-batch (Karpo) work is claimed by the separate decision-batch bridge/cron, not the normal LLM claim loop. Inspect the decision-batch workflow logs and Worker cron health; do not confuse it with normal route dispatch.",
          safe_to_automate: true,
          verify: "GET /v2/stats?health=1 shows decision_batches queued ages falling and in-flight work advancing.",
        }),
      ],
    });
  }

  if ((report.unconfigured_accounts || []).length > 0) {
    const envNames = [...new Set(report.unconfigured_accounts.map((item) => item.api_key_env).filter(Boolean))];
    const secretHint = envNames.length > 0
      ? envNames.map((name) => `\`${name}\``).join(", ")
      : "the missing environment variable";
    findings.push({
      code: "missing_api_keys",
      severity: "error",
      summary: `${report.unconfigured_accounts.length} provider account(s) have no API key in the Worker environment; routes using them fail every call.`,
      evidence: {
        accounts: report.unconfigured_accounts,
        misconfigured_routes: (routeLists.misconfigured || []).map((route) => route.route_id).slice(0, 20),
      },
      actions: [
        action({
          kind: "human",
          description: `Set the missing Cloudflare Worker secret(s) ${secretHint} (use wrangler secret put <ENV> in workers/llm-dispatch-v2, or the Cloudflare dashboard), or correct api_key_env in config/provider_limits.yml if the variable was renamed.`,
          preconditions: ["Requires maintainer access to Cloudflare secrets; never paste secret values into issues or chat."],
          safe_to_automate: false,
          verify: "GET /v2/stats?health=1 shows unconfigured_accounts empty and those routes no longer misconfigured.",
        }),
        action({
          kind: "config",
          description: "If an account is retired, remove or stand down its routes in config/provider_limits.yml, run python scripts/compile_llm_limits.py, and merge/deploy the Worker.",
          preconditions: ["A config PR is required; keep lane references consistent."],
          safe_to_automate: false,
          verify: "The route is stood down or removed and no longer appears in misconfigured routes.",
        }),
      ],
    });
  }

  // A 401 is the provider refusing our key: no cooldown or probe fixes it, and every route on the
  // account stays down until the owner replaces it (Kilo, 2026-12-30: reported only as a cooldown).
  const rejectedKeys = [...(routeLists.backoff || []), ...(routeLists.half_open || [])]
    .filter((route) => route.last_provider_status === 401);
  if (rejectedKeys.length > 0) {
    const providers = [...new Set(rejectedKeys.map((route) => route.provider))].sort();
    findings.push({
      code: "rejected_api_keys",
      severity: "error",
      summary: `${providers.join(", ")} rejected the API key (401); ${rejectedKeys.length} route(s) are down until it is replaced.`,
      evidence: {
        providers,
        routes: rejectedKeys.map((route) => route.route_id).slice(0, 20),
      },
      actions: [
        action({
          kind: "human",
          description: "Create a new API key with the provider, then set it as the Cloudflare Worker secret (wrangler secret put <ENV> in workers/llm-dispatch-v2) and the GitHub Actions secret.",
          preconditions: ["Requires the provider account; never paste secret values into issues or chat."],
          safe_to_automate: false,
          verify: "GET /v2/stats?health=1 shows the provider's routes healthy after a probe succeeds.",
        }),
      ],
    });
  }

  const blockedByReason = new Map();
  for (const route of routeLists.backoff || []) {
    if (!route.reason || route.reason.startsWith("health_ladder_") || route.reason === "rate_limit_buffer") continue;
    if (!blockedByReason.has(route.reason)) blockedByReason.set(route.reason, []);
    blockedByReason.get(route.reason).push(route);
  }
  for (const [reason, routes] of blockedByReason.entries()) {
    const until = routes.reduce((earliest, route) => {
      const value = Number(route.blocked_until) || null;
      if (value === null) return earliest;
      return earliest === null || value < earliest ? value : earliest;
    }, null);
    const actions = [];
    if (reason === "route_gone" || reason === "route_not_found" || reason === "route_forbidden") {
      actions.push(action({
        kind: "config",
        description: `Verify the route's model/upstream id and account entitlement for ${reason}. Update config/provider_limits.yml (or retire the route), run python scripts/compile_llm_limits.py, and merge/deploy.`,
        preconditions: ["Confirm the provider's current catalog/account state before changing config."],
        safe_to_automate: false,
        verify: `GET /v2/stats?health=1 no longer shows ${reason} for these routes after a probe succeeds.`,
      }));
      for (const route of routes.slice(0, 5)) {
        actions.push(action({
          kind: "worker_api",
          description: `After ${route.route_id} is fixed and deployed, clear its stale cooldown (or wait for blocked_until to expire).`,
          request: {
            method: "POST",
            path: "/v2/routes:unblock",
            body: { route_id: route.route_id, confirm: `unblock-${route.route_id}` },
          },
          preconditions: [
            `Only after route ${route.route_id}'s config/credential fault is fixed and deployed.`,
            "The endpoint keeps the health ladder entry so one half-open probe runs.",
          ],
          safe_to_automate: false,
          verify: "POST /v2/routes:unblock returns ok and GET /v2/stats?health=1 shows the route half-open or healthy.",
        }));
      }
      if (routes.length > 5) {
        actions.push(action({
          kind: "worker_api",
          description: `Repeat POST /v2/routes:unblock for the remaining ${routes.length - 5} route(s) in evidence.routes after each is fixed and deployed.`,
          safe_to_automate: false,
          verify: "GET /v2/stats?health=1 no longer lists the fixed routes in backoff.",
        }));
      }
    } else if (reason === "payment_required") {
      actions.push(action({
        kind: "human",
        description: "Check the provider account's billing/credits or pause/remove the route from lanes until the account is funded; a payment-required block can last hours.",
        preconditions: ["Requires provider account access; do not keep sending jobs to an unfunded account."],
        safe_to_automate: false,
        verify: "The provider answers a probe or canary successfully and the route returns healthy.",
      }));
    } else if (reason === "provider_server_error" || reason === "rate_limited_cooldown") {
      actions.push(action({
        kind: "wait",
        description: `Wait for the route cooldown to expire${until ? ` at ${new Date(until).toISOString()}` : ""}; the claim skips it meanwhile.`,
        wait_until: until ?? undefined,
        safe_to_automate: true,
        verify: "GET /v2/stats?health=1 shows the route healthy or half-open and the next probe succeeding.",
      }));
    } else {
      actions.push(action({
        kind: "wait",
        description: "Wait for blocked_until to pass, or inspect the route's last_provider_status and failure counters before changing it.",
        wait_until: until ?? undefined,
        safe_to_automate: true,
        verify: "GET /v2/stats?health=1 shows the route healthy after its cooldown.",
      }));
    }
    findings.push({
      code: `route_cooldown_${reason}`,
      severity: "warning",
      summary: `${routes.length} route(s) are in cooldown for ${reason}${until ? ` until ${new Date(until).toISOString()}` : ""}.`,
      evidence: {
        reason,
        routes: routes.slice(0, 10).map((route) => ({
          route_id: route.route_id,
          model: route.model,
          provider: route.provider,
          blocked_until: route.blocked_until,
          last_provider_status: route.last_provider_status,
          health_rung: route.health_rung,
          health_class: route.health_class,
        })),
      },
      actions,
    });
  }

  const ladderRoutes = (routeLists.backoff || []).filter((route) =>
    route.reason && route.reason.startsWith("health_ladder_")
  );
  if (ladderRoutes.length > 0) {
    const classes = {};
    for (const route of ladderRoutes) {
      const cls = route.health_class || "unknown";
      classes[cls] = (classes[cls] || 0) + 1;
    }
    findings.push({
      code: "routes_health_ladder",
      severity: "info",
      summary: `${ladderRoutes.length} route(s) are cooling on the health ladder (${Object.entries(classes).map(([key, count]) => `${key}: ${count}`).join(", ")}); they recover automatically after a half-open probe.`,
      evidence: {
        classes,
        routes: ladderRoutes.slice(0, 10).map((route) => ({
          route_id: route.route_id,
          health_class: route.health_class,
          rung: route.health_rung,
          until: route.health_until,
          consecutive: route.health_failures,
        })),
      },
      actions: [
        action({
          kind: "wait",
          description: "Wait for the cooldown and the single half-open probe; a success resets the route automatically. Only intervene if the same class keeps returning (then verify route config or remove the route from the lane).",
          safe_to_automate: true,
          verify: "GET /v2/stats?health=1 shows the route healthy and health_rung 0 after a probe succeeds.",
        }),
      ],
    });
  }

  const failureRows = report.failures_today?.rows || [];
  const failuresByClass = new Map();
  for (const row of failureRows) {
    const cls = String(row.failure_class || "");
    const threshold = FAILURE_FINDING_THRESHOLDS[cls];
    if (threshold === undefined || Number(row.count) < threshold) continue;
    if (!failuresByClass.has(cls)) failuresByClass.set(cls, []);
    failuresByClass.get(cls).push(row);
  }
  for (const [cls, rows] of failuresByClass.entries()) {
    const routes = rows.slice(0, 10).map((row) => ({
      route_id: row.route_id, count: Number(row.count) || 0, last_status: row.last_status ?? null,
    }));
    let finding;
    if (AVAILABILITY_CLASSES.has(cls)) {
      finding = {
        code: `route_availability_failures_${cls}`,
        severity: "warning",
        summary: `Today's route failures report ${rows.reduce((sum, row) => sum + Number(row.count || 0), 0)} ${cls} responses.`,
        evidence: { utc_day: report.failures_today?.utc_day, failure_class: cls, routes },
        actions: [
          action({
            kind: "config",
            description: "Reconcile the provider catalog: match each route to the provider's current model/availability, update or retire it in config/provider_limits.yml, run python scripts/compile_llm_limits.py, and merge/deploy. After the fix, unblock stale route cooldowns.",
            preconditions: ["Confirm the provider's current catalog before editing; route retirements are config PRs."],
            safe_to_automate: false,
            verify: "The next UTC day has no new availability failures for the route and a probe/canary succeeds.",
          }),
        ],
      };
    } else if (RATE_CLASSES.has(cls)) {
      finding = {
        code: `rate_limit_failures_${cls}`,
        severity: "warning",
        summary: `Today's route failures report ${rows.reduce((sum, row) => sum + Number(row.count || 0), 0)} ${cls} responses (our own rate limits or unknown 429s).`,
        evidence: { utc_day: report.failures_today?.utc_day, failure_class: cls, routes },
        actions: [
          action({
            kind: "config",
            description: "Reduce pressure on the affected route: lower the lane's batch size/concurrency or correct the route's rpm/tpm in config/provider_limits.yml; run the token-budget monitor for lane detail.",
            preconditions: ["Check whether the limit is our own pacing or the provider's real free-tier limit before changing config."],
            safe_to_automate: false,
            verify: "Today's failure count for this class stops growing and usage/claims stay healthy.",
          }),
        ],
      };
    } else if (cls === "provider_response_timeout") {
      finding = {
        code: `response_timeouts_${cls}`,
        severity: "warning",
        summary: `Today's route failures report ${rows.reduce((sum, row) => sum + Number(row.count || 0), 0)} provider response timeout(s); each held its route slot for the deadline.`,
        evidence: { utc_day: report.failures_today?.utc_day, failure_class: cls, routes },
        actions: [
          action({
            kind: "config",
            description: "Inspect the token-budget monitor and the route's response_timeout_seconds/reasoning settings; prefer a faster route for the lane or lower reasoning if the model reasons without end.",
            preconditions: ["Read the token-budget monitor before changing timeouts/reasoning."],
            safe_to_automate: false,
            verify: "The next UTC day has no new timeouts for the route and slow-call counts fall.",
          }),
        ],
      };
    } else {
      finding = {
        code: `unroutable_or_oversize_jobs_${cls}`,
        severity: "warning",
        summary: `Today's route failures report ${rows.reduce((sum, row) => sum + Number(row.count || 0), 0)} ${cls} failure(s); queued jobs were failed back to producers or refused by size/policy.`,
        evidence: { utc_day: report.failures_today?.utc_day, failure_class: cls, routes },
        actions: [
          action({
            kind: "inspect",
            description: "Run the daily no-route report (`llm-no-route-report` workflow) and inspect the job terminal reason; adjust lane packet sizing, allowed models or route ceilings from that evidence.",
            preconditions: ["Use the grouped reasons; one job can increment counters for several routes."],
            safe_to_automate: true,
            verify: "The next day's failure count for this class falls and queued jobs drain.",
          }),
        ],
      };
    }
    findings.push(finding);
  }

  if (queued > 0 && report.catalog_rescue && report.catalog_rescue.complete === false) {
    findings.push({
      code: "catalog_rescue_incomplete",
      severity: "warning",
      summary: "The catalog rescue pass has not completed while queued jobs may still be indexed against a stale catalog.",
      evidence: {
        digest: report.catalog_rescue.digest ?? null,
        cursor: report.catalog_rescue.cursor ?? null,
        complete: false,
        queued_jobs: queued,
      },
      actions: [
        action({
          kind: "wait",
          description: "Wait for the claim/recovery tick to finish re-indexing queued jobs against the current catalog; if claims are blocked, resolve the pause or row-budget finding first.",
          safe_to_automate: true,
          verify: "GET /v2/stats?health=1 shows catalog_rescue.complete true and queued work claimed.",
        }),
      ],
    });
  }

  const alarmAt = Number(report.scheduler?.next_maintenance_alarm_at);
  if (Number.isFinite(alarmAt) && alarmAt > 0 && now - alarmAt > MAINTENANCE_ALARM_OVERDUE_MS) {
    findings.push({
      code: "maintenance_alarm_overdue",
      severity: "warning",
      summary: `The Worker's next maintenance alarm was due ${Math.round((now - alarmAt) / 60000)} minutes ago; scheduled maintenance/claims may not be running.`,
      evidence: {
        next_maintenance_alarm_at: alarmAt,
        utc_day: report.scheduler?.utc_day ?? null,
        last_claim_at: report.claim?.last_at ?? null,
      },
      actions: [
        action({
          kind: "human",
          description: "Check the Cloudflare Worker scheduled trigger and Workers Logs for the last scheduled invocation; verify the deployment's cron configuration and any Worker error logs.",
          preconditions: ["Requires Cloudflare dashboard access or deployment logs."],
          safe_to_automate: false,
          verify: "GET /v2/stats?health=1 shows next_maintenance_alarm_at in the future and scheduled_claim log lines resuming.",
        }),
      ],
    });
  }

  if ((counts.backoff || 0) + (counts.exhausted || 0) + (counts.half_open || 0) > 0 && Number(counts.healthy) > 0) {
    findings.push({
      code: "routes_degraded",
      severity: "info",
      summary: `${(counts.backoff || 0) + (counts.exhausted || 0) + (counts.half_open || 0)} route(s) are backoff/exhausted/half-open while ${counts.healthy} route(s) are healthy; review routes.backoff/exhausted if queues grow.`,
      evidence: {
        route_counts: counts,
        backoff: (routeLists.backoff || []).slice(0, 10).map((route) => ({
          route_id: route.route_id, reason: route.reason,
          blocked_until: route.blocked_until, resets_at: route.resets_at,
        })),
        exhausted: (routeLists.exhausted || []).slice(0, 10).map((route) => ({
          route_id: route.route_id, reason: route.reason, resets_at: route.resets_at,
        })),
      },
      actions: [
        action({
          kind: "inspect",
          description: "Use routes.backoff and routes.exhausted to watch whether degraded routes recover; act only on route-specific findings or if healthy capacity disappears.",
          safe_to_automate: true,
          verify: "GET /v2/stats?health=1 shows degraded route counts falling or stable while healthy routes remain available.",
        }),
      ],
    });
  }

  const rank = { error: 0, warning: 1, info: 2 };
  findings.sort((left, right) => (rank[left.severity] - rank[right.severity]) ||
    left.code.localeCompare(right.code));
  return collapseDuplicateActions(findings);
}

export function finalizeHealthReport(report) {
  const findings = buildFindings(report);
  const errorFindings = findings.filter((finding) => finding.severity === "error").length;
  const warningFindings = findings.filter((finding) => finding.severity === "warning").length;
  const status = errorFindings > 0
    ? "critical"
    : warningFindings > 0
      ? "degraded"
      : "healthy";
  return {
    health_version: HEALTH_REPORT_VERSION,
    ...report,
    status,
    summary: {
      status,
      queued_jobs: report.queued?.total ?? 0,
      oldest_queued_age_ms: report.queued?.oldest_age_ms ?? null,
      routes_total: report.routes?.counts?.total ?? 0,
      healthy_routes: report.routes?.counts?.healthy ?? 0,
      backoff_routes: report.routes?.counts?.backoff ?? 0,
      exhausted_routes: report.routes?.counts?.exhausted ?? 0,
      half_open_routes: report.routes?.counts?.half_open ?? 0,
      paused_routes: report.routes?.counts?.paused ?? 0,
      misconfigured_routes: report.routes?.counts?.misconfigured ?? 0,
      stood_down_routes: report.routes?.counts?.stood_down ?? 0,
      error_findings: errorFindings,
      warning_findings: warningFindings,
      next_auto_recovery_at: report.routes?.next_auto_recovery_at ?? null,
    },
    findings,
  };
}
