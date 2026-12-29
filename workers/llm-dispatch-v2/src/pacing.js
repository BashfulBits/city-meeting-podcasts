/**
 * Route capacity and pacing math for LLM Dispatch v2 (review/44 Unit 4).
 *
 * Pure functions over a `routes` ledger row (routes table) plus a route's static catalog limits
 * (rpm/rpd/tpm from dispatch_limits.json) -- unit-testable without a DO transaction around them,
 * per Unit 4's explicit instruction. Nothing here reads or writes SQLite; callers
 * (coordinator.js) pass in the current ledger row and persist whatever these functions decide.
 *
 * Rate model, one fixed-window counter per limit (RPM, RPD), reset when the window has fully
 * elapsed since it started -- not a true sliding log, which would need one row per request; a
 * fixed window is the standard cheap approximation and is only ever conservative in the direction
 * of blocking slightly early at a window boundary, never in the direction of over-admitting.
 *
 * TPM is a token *bucket*, not a third fixed window: `full_token_budget` refills continuously at
 * `tpm` tokens per 60s, WITHOUT an upper cap (see the 2026-09-13 redesign note below) -- a job
 * whose reservation exceeds what is available right now simply waits longer, for as long as it
 * takes for that many tokens to accrue.
 *
 * SIZE ADMISSIBILITY -- can this job go on this route AT ALL, regardless of waiting -- is answered
 * by a SEPARATE, single, input-only fact: `route.hard_input_ceiling` (see earliestSafeStart). This
 * used to also be gated by an absolute `reservation > tpm * FULL_TOKEN_BUDGET_WINDOWS` cutoff --
 * a single hardcoded multiplier (5) applied identically to every route as a stand-in for a fact
 * this project now measures directly per route, and it was wrong in both directions at once:
 * Gemini/Gemma enforce `tpm` as a hard per-request ceiling with NO burst room at all (confirmed
 * live, 2026-09 -- a single request over the real usable window fails outright no matter how idle
 * the account is, and that real ceiling can sit AT OR EVEN BELOW `tpm` -- ratio ~1x, occasionally
 * measured a little under 1x from estimation noise), while NVIDIA's measured single-request
 * ceiling ran ~6-7x its configured `tpm` (234k-249k tokens against a configured 36k-40k) -- MORE
 * burst room than the old flat 5x already assumed, including for the one provider it was
 * originally calibrated from. Retired 2026-09-13: `hard_input_ceiling` already measures exactly
 * what that multiplier was trying to guess, per route, so a second, cruder, tpm-derived
 * admissibility gate that could disagree with it served no purpose. A route with no
 * `hard_input_ceiling` set gets NO extra admissibility restriction here beyond
 * `input_context_limit` (a separate, earlier filter -- see routes.js); it simply waits, however
 * long the bucket needs, once admitted.
 */

import {
  effectivePromptCap,
  effectiveTokenPromptCap,
  inputSizeRefusal,
  outputReserveFor,
  routeInputTokenRatio,
  scaledInputTokens,
} from "./calibration.js";

const MS_PER_MINUTE = 60_000;
const MS_PER_DAY = 24 * 60 * 60_000;
// Retained ONLY for the provider-level shared budget below (a distinct, unmeasured mechanism --
// no equivalent per-provider ceiling has ever been measured, so that budget keeps its original
// bounded-burst assumption rather than inheriting the route-level redesign above).
export const FULL_TOKEN_BUDGET_WINDOWS = 5;

/**
 * Optional, provider-specific addition to the normal RPM spacing. It is a request-start safety
 * margin for providers whose clocks can reject an exactly-on-the-minute request; it is not a
 * response-time delay.
 */
export function requestStartMarginMs(route) {
  const seconds = Number(route?.request_start_margin_seconds);
  if (!Number.isFinite(seconds) || seconds <= 0) return 0;
  return Math.ceil(seconds * 1000);
}

/**
 * Optional per-route margin added to the TOKEN-per-minute window (`tpm_window_margin_seconds`).
 *
 * Adds headroom beyond the provider's minute. Google pending reservations stay charged until
 * their lease deadline, then completion re-anchors them at response end (a conservative upper
 * bound on arrival). Legacy entries and explicitly reserved probes retain their scheduled start.
 * The margin remains useful for clock/transport uncertainty, but is not the sole guard against
 * delayed starts. Unlike `request_start_margin_seconds` it leaves RPM spacing alone.
 */
export function tpmWindowMarginMs(route) {
  const seconds = Number(route?.tpm_window_margin_seconds);
  if (!Number.isFinite(seconds) || seconds <= 0) return 0;
  return Math.ceil(seconds * 1000);
}

/** Length of the route's token window (60s plus its margin): reservations age out after it. */
export function tpmWindowSpanMs(route) {
  return MS_PER_MINUTE + tpmWindowMarginMs(route);
}

/** Length of the route's RPM accounting window, including any start-time safety margin. */
export function rpmWindowDurationMs(route) {
  return MS_PER_MINUTE + requestStartMarginMs(route);
}

/** ceil(60000 / rpm), plus any configured start margin: the minimum spacing between two
 * requests on the same route, evenly paced so that no sliding 60s window can ever see more than
 * `rpm` requests, regardless of how the fixed-window counter below happens to be aligned. */
export function minInterRequestGapMs(route) {
  const rpm = Number(route?.rpm);
  if (!Number.isFinite(rpm) || rpm <= 0) return 0;
  return Math.ceil(MS_PER_MINUTE / rpm) + requestStartMarginMs(route);
}

/**
 * Calendar date in a provider's own reset timezone, as `YYYY-MM-DD`.
 *
 * A daily quota resets on the provider's clock, not 24 hours after we first used it. Gemini's free
 * tier rolls at midnight America/Los_Angeles; treating it as a rolling 24h window anchored on our
 * first request holds a route exhausted for up to a further ~14 hours after the provider has
 * already refilled it. The retired v1 Worker (`llm-dispatch-proxy`'s zonedDateKey/routeResetTimezone) keyed
 * on this; v2 shipped without it, which is the divergence this restores. Duplicated rather than
 * shared, per this repo's convention of each Worker directory being self-contained.
 */
export function zonedDateKey(ms, timeZone = "UTC") {
  const date = new Date(ms);
  try {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(date);
    const y = parts.find((p) => p.type === "year")?.value;
    const m = parts.find((p) => p.type === "month")?.value;
    const d = parts.find((p) => p.type === "day")?.value;
    if (y && m && d) return `${y}-${m}-${d}`;
  } catch {
    // Invalid timezone string -- fall through to UTC rather than throwing inside the scheduler.
  }
  return date.toISOString().slice(0, 10);
}

/** The provider's reset timezone for a route, defaulting to UTC. */
export function routeResetTimezone(route) {
  return route?.reset_timezone || "UTC";
}

/**
 * When a route's daily quota next allows a request, keyed on the provider's calendar day.
 *
 * A stale day key means the provider has already rolled over, so the route is ready now.
 *
 * `limit <= 0` returns `now`, matching the fixedWindowReadyAt behaviour this replaces. Note that
 * `_capacityFraction` reads `rpd: 0` as the repository's "paused" convention and scores it 0, so
 * the two disagree -- that predates this change and is deliberately left alone rather than
 * quietly altered while fixing timezones. In practice a paused route is dropped from the ranking
 * before pacing is consulted.
 */
export function dailyQuotaReadyAt(route, now) {
  const limit = Number(route?.rpd);
  if (!Number.isFinite(limit) || limit <= 0) return now;
  const tz = routeResetTimezone(route);
  if (route?.rpd_day_key !== zonedDateKey(now, tz)) return now; // provider already reset
  if ((Number(route?.rpd_count) || 0) < limit) return now;
  return nextZonedMidnightMs(now, tz);
}

/**
 * A provider-wide daily request pool (provider `rpd` in provider_limits.yml): one allowance shared
 * by EVERY route of the provider, for providers whose free tier is a single account-level limit
 * rather than a per-model one (OrcaRouter's 800/day). Returns the positive limit, or null when the
 * provider declares no pool. A provider `rpd` of 0 is not the per-route "paused" convention and is
 * rejected at compile time, so anything not a positive finite number means "no pool" here.
 */
export function providerDailyPoolLimit(providerConfig, route) {
  const limit = Number(providerConfig?.rpd ?? route?.provider_rpd);
  return Number.isFinite(limit) && limit > 0 ? limit : null;
}

/**
 * Requests already counted today against the shared pool: the sum of every route ledger's
 * rpd_count whose day key is today in the provider's reset timezone. Derived from the per-route
 * ledgers rather than stored separately, so every existing way a route's daily count moves
 * (admission, refunds, out-of-band reservations, a provider 429) moves the pool with it, and there
 * is no second counter to drift or migrate.
 */
export function providerDailyUsed(routeLedgers, now, timeZone = "UTC") {
  const day = zonedDateKey(now, timeZone);
  let used = 0;
  for (const ledger of routeLedgers) {
    if (ledger?.rpd_day_key === day) used += Math.max(0, Number(ledger.rpd_count) || 0);
  }
  return used;
}

/** When the shared pool next admits a request: now while it has room, else the next midnight. */
export function providerDailyQuotaReadyAt(pool, route, now) {
  const limit = Number(pool?.limit);
  if (!Number.isFinite(limit) || limit <= 0) return now;
  if ((Number(pool?.used) || 0) < limit) return now;
  return nextZonedMidnightMs(now, routeResetTimezone(route));
}

/** Epoch ms of the next midnight in `timeZone`, found by probing forward one hour at a time. */
export function nextZonedMidnightMs(now, timeZone = "UTC") {
  const today = zonedDateKey(now, timeZone);
  // A day is at most 25 hours across a DST fall-back, so 26 probes always cross the boundary.
  for (let hour = 1; hour <= 26; hour += 1) {
    const probe = now + hour * 3_600_000;
    if (zonedDateKey(probe, timeZone) !== today) {
      // Narrow to the minute so the route is not held for up to an extra hour.
      let lo = probe - 3_600_000;
      let hi = probe;
      while (hi - lo > 60_000) {
        const mid = lo + Math.floor((hi - lo) / 2);
        if (zonedDateKey(mid, timeZone) === today) lo = mid;
        else hi = mid;
      }
      return hi;
    }
  }
  return now + MS_PER_DAY;
}

/**
 * A provider-wide requests-per-minute limit (provider `rpm` in provider_limits.yml): one minute
 * allowance shared by EVERY route of the provider (BeatAPI: one successful call a minute per
 * account, whichever model). `pool.windows` holds each sibling route's live RPM window as
 * `{start, count}`; returns when enough of them have expired to leave room for one more request.
 *
 * A window starting after `now` is a claim's reservation that replaced that route's previous
 * window, whose calls may still be inside the minute and are no longer on record. It therefore
 * counts as the whole limit: exact for a limit of 1, and on the safe side above it.
 */
export function providerMinuteReadyAt(pool, now) {
  const limit = Number(pool?.limit);
  if (!Number.isFinite(limit) || limit <= 0) return now;
  const windowMs = Number(pool.windowMs) || MS_PER_MINUTE;
  const live = (pool.windows || [])
    .filter((w) => Number(w.count) > 0 && now - Number(w.start) < windowMs)
    .map((w) => ({
      start: Number(w.start),
      count: Number(w.start) > now ? Math.max(limit, Number(w.count)) : Number(w.count),
    }))
    .sort((a, b) => a.start - b.start);
  let used = live.reduce((sum, w) => sum + w.count, 0);
  for (const w of live) {
    if (used < limit) break;
    used -= w.count;
    if (used < limit) return w.start + windowMs;
  }
  return now;
}

/** Used tokens in Groq's continuously refilling TPD bucket, including reservations. */
export function dailyTokenDebt(route, now) {
  const tpd = Number(route?.tpd);
  const used = Number(route?.tpd_used) || 0;
  const updatedAt = Number(route?.tpd_updated_at) || now;
  return tpd > 0 ? Math.max(0, used - Math.max(0, now - updatedAt) * tpd / MS_PER_DAY) : 0;
}

export function inputWindow(route) {
  try {
    const entries = JSON.parse(route?.input_window_json || "[]");
    return Array.isArray(entries)
      ? entries.filter((e) => Number.isFinite(e.at) && Number.isFinite(e.tokens) && e.tokens > 0)
          .sort((a, b) => a.at - b.at)
      : [];
  } catch { return []; }
}

/**
 * Settle a lease-tagged rolling-window reservation at request start/arrival time. Any consuming
 * attempt that reached the provider charges the provider-reported input+output usage (or its
 * reservation when usage is missing); a non-consuming refusal removes the pending reservation.
 */
export function settleInputWindow(route, job, result, now, nonConsuming = false) {
  const entries = inputWindow(route).filter((entry) => entry.lease_token !== job.lease_token);
  const reachedProvider =
    Number.isFinite(Number(result.actual_start_at)) && Number(result.actual_start_at) > 0;
  // A reached provider's 500/503 may still have consumed the input on its rate-limit window even
  // when the failed attempt is refunded as non-consuming.
  const isServer5xx = [500, 503].includes(Number(result.provider_status_code));
  if (reachedProvider && (!nonConsuming || isServer5xx)) {
    const input = Number(result.observed_input_tokens);
    const output = Number(result.observed_output_tokens);
    const hasInput = result.observed_input_tokens != null && Number.isFinite(input) && input >= 0;
    const hasOutput = result.observed_output_tokens != null && Number.isFinite(output) && output >= 0;
    const tokens = hasInput && hasOutput
      ? input + output
      : hasInput
        ? input
        : Number(job.token_reservation || result.token_reservation) || 0;
    if (tokens > 0) {
      entries.push({ at: Number(result.actual_start_at), tokens });
    }
  } else if (!reachedProvider && !nonConsuming) {
    // Keep a consuming failure that never reached the provider charged at its reservation.
    const reservation = Number(job.token_reservation || result.token_reservation) || 0;
    if (reservation > 0) entries.push({ at: now, tokens: reservation });
  }
  return JSON.stringify(entries.filter((entry) => entry.at > now - tpmWindowSpanMs(route)));
}

function fixedWindowReadyAt(windowStart, count, limit, windowMs, now) {
  if (!Number.isFinite(limit) || limit <= 0) return now; // unlimited / unconfigured
  if (!Number.isFinite(windowStart) || now - windowStart >= windowMs) return now; // stale/fresh window
  if (count < limit) return now; // headroom in the current window
  return windowStart + windowMs; // window full; wait for the next one
}

/** The maximum credit this route can hold after idle time (reviewed evidence, default tpm). */
export function burstTokenLimit(route) {
  const burst = Number(route?.burst_tokens);
  if (Number.isFinite(burst) && burst > 0) return burst;
  const tpm = Number(route?.tpm);
  return Number.isFinite(tpm) && tpm > 0 ? tpm : 0;
}

/** Provider-token quota mode: rolling window or refill bucket. Provider identity selects neither. */
export function quotaAccountingMode(route) {
  return route?.quota_accounting === "rolling" ? "rolling" : "refill";
}

/**
 * What a rolling window may hold once another call of `used` tokens is in it. `burst_tokens` sizes
 * ONE request, so an empty window admits up to it; calls sharing a minute are held to `tpm`, the
 * provider's per-minute limit. Summing calls up to the burst sent 320k tokens a minute to Gemini
 * routes limited to 250k, and most Flash Lite calls came back 429 (2026-12-27).
 */
export function rollingWindowLimit(route, used) {
  const burst = burstTokenLimit(route);
  return used > 0 ? Math.min(burst, Number(route?.tpm)) : burst;
}

/** Available provider-token credit right now, without mutating anything. */
export function availableTokenCredit(route, now) {
  const tpm = Number(route?.tpm);
  if (!Number.isFinite(tpm) || tpm <= 0) return Number.POSITIVE_INFINITY;
  const burst = burstTokenLimit(route);
  if (quotaAccountingMode(route) === "rolling") {
    const span = tpmWindowSpanMs(route);
    const used = inputWindow(route)
      .filter((entry) => entry.at > now - span)
      .reduce((sum, entry) => sum + entry.tokens, 0);
    return Math.max(0, rollingWindowLimit(route, used) - used);
  }
  const updatedAt = Number(route?.token_budget_updated_at) || 0;
  const elapsedMs = Math.max(0, now - updatedAt);
  const refilled = (Number(route?.full_token_budget) || 0) + (elapsedMs * tpm) / MS_PER_MINUTE;
  return Math.min(burst, Math.max(0, refilled));
}

export const availableTokenBudget = availableTokenCredit;

/**
 * A route's 429 buffer, decayed for the time elapsed since it was last raised.
 *
 * `buffer_seconds` is a backoff, so it has to be able to expire on its own. Stored as a bare
 * number and compared straight against the dispatch window, it was a permanent kill switch
 * instead: _capacityFraction scores a route 0 once buffer_seconds >= DISPATCH_WINDOW_SECONDS
 * (25 when this was written; 30 in config/dispatch_tuning.yml now), and a single 429 adds MAX_429_BACKOFF_SECONDS (60) at once. The only code that ever
 * cleared it ran on a *successful* completeBatch for that route -- unreachable, because a
 * zero-capacity route is never ranked, so never claimed, so never succeeds. One 429 therefore
 * removed a route from v2's ranking forever, with no blocked_until and no error to show for it.
 * Observed 2026-08-30: 15,833 queued jobs, every route silently at zero, zero bundles claimed.
 *
 * Decaying at one second per second gives the backoff its intended meaning -- a 60-second buffer
 * stops gating the route after ~35 seconds (when it falls under a 25-second window; ~30 seconds
 * under today's 30-second window) and is
 * fully spent after 60 -- and makes recovery unattended.
 */
export function effectiveBufferSeconds(route, now) {
  const stored = Number(route?.buffer_seconds);
  if (!Number.isFinite(stored) || stored <= 0) return 0;
  const updatedAt = Number(route?.buffer_updated_at) || 0;
  // A row written before buffer_updated_at existed has 0 here; treating that as "fully elapsed"
  // is the right migration, since those are exactly the routes stuck from the old behaviour.
  if (updatedAt <= 0) return 0;
  const elapsedSeconds = Math.max(0, (now - updatedAt) / 1000);
  return Math.max(0, stored - elapsedSeconds);
}

/**
 * The token reservation this job must carry on this route, in the PROVIDER's token units: the
 * raw chars/4 input estimate scaled by the route's input ratio, plus the calibrated output
 * forecast (never more than the request's own max_tokens), and never below the configured floor.
 * `inputRatio` / `outputForecast` come from calibration.js's calibrationFor (a DB read the caller
 * does); omitted, they fall back to the route's static prior and the full max_tokens.
 */
export function reservationFor(job, { estimateFloor = 0, inputRatio, outputForecast = null,
                                     route, countedTokens = null } = {}) {
  const ratio = Number.isFinite(inputRatio) ? inputRatio : routeInputTokenRatio(route);
  // Review/69: a counted job's input part IS its count (provider tokens).
  const input = Number.isFinite(countedTokens) && countedTokens > 0
    ? countedTokens : scaledInputTokens(job.input_token_estimate, ratio);
  return Math.max(
    input + outputReserveFor(job, outputForecast),
    estimateFloor
  );
}

/**
 * The earliest time (ms epoch) this job could safely start on this route, honoring every
 * ledger constraint, not before `earliestCandidateTime` (the lane's own cumulative time, or `now`
 * for a first-pass eligibility check). Returns null if the job's reservation permanently exceeds
 * what this route's token bucket could ever hold (terminally unserviceable here, not just "not
 * yet" -- see the module docstring).
 */
export function earliestSafeStart(route, job, earliestCandidateTime, now, options = {}) {
  // rpd: 0 is an explicit paused route, not an unlimited quota. Keep this guard here as well as
  // in routesEligibleFor so any future caller of the pacing primitive fails closed.
  // `options.gate` (diagnostics only): receives why the route cannot take the job (`reason`, for a
  // permanent no) or which limit sets the start time (`binding`). It never changes the result.
  const gate = options?.gate;
  const refuse = (reason) => {
    if (gate) gate.reason = reason;
    return null;
  };
  if (route?.rpd != null && Number(route.rpd) === 0) return refuse("route_paused");

  const inputRatio = Number.isFinite(options?.inputRatio)
    ? options.inputRatio
    : routeInputTokenRatio(route);
  const reservation = reservationFor(job, { ...options, inputRatio, route });
  const tpm = Number(route?.tpm);
  // ONE absolute admissibility gate (2026-09-13 redesign, see module docstring): does this
  // route's own measured per-request ceiling admit this job's INPUT, at all -- not a timing
  // question, and not compared against `reservation` (which also carries the output-token
  // budget), as in the Python scheduler's `select_route` (`llm_scheduler.py`). With
  // `options.ceilingTolerance` (the claim's drain pass, only when nothing else is dispatchable) it
  // also allows the route's optional `hard_input_ceiling_tolerance` above the ceiling, since the
  // scaled input here uses a learned ratio producers can only approximate.
  // `input_context_limit` is a separate, coarser, earlier filter (routes.js); a route with no
  // `hard_input_ceiling` measured gets no extra restriction here at all -- it simply waits,
  // however long, once admitted.
  // Compared in the provider's units: the ceiling was measured against real provider token
  // counts, while the job carries a tokenizer-agnostic chars/4 estimate (see calibration.js).
  const countedTokens = options?.tokenCountAdmission
    && Number.isFinite(options?.countedTokens) && options.countedTokens > 0
    ? options.countedTokens : null;
  const inputEstimate = countedTokens != null
    ? countedTokens : scaledInputTokens(job?.input_token_estimate, inputRatio);
  // The size gates (configured ceiling, learned bounds, the per-minute input quota) use the lower
  // ADMISSION ratio; the reservation, the rolling input window and TPM accounting keep the
  // conservative one (review/55 piece 2). Never above the conservative estimate.
  const admitRatio = Number.isFinite(options?.admitRatio)
    ? Math.min(options.admitRatio, inputRatio)
    : inputRatio;
  const admitEstimate = countedTokens != null
    ? countedTokens : scaledInputTokens(job?.input_token_estimate, admitRatio);
  const tolerant = Boolean(options?.ceilingTolerance);
  // Observed provider behavior (review/55 piece 3). At or above the smallest size this route has
  // refused, skip it -- except in the claim's drain pass (`ceilingTolerance`, only when nothing
  // else is dispatchable), which re-tests it so a refusal can never strand a job for the whole
  // TTL. At or below the largest size it has accepted, a conservative configured ceiling is not
  // allowed to reject the job.
  if (!options.contextProbe) {
    const refusal = inputSizeRefusal(route,
      countedTokens != null ? countedTokens : job?.input_token_estimate, {
      inputRatio: countedTokens != null ? 1 : inputRatio,
      admitRatio: countedTokens != null ? 1 : options?.admitRatio,
      now,
      tolerant,
      reasoningLevel: options?.reasoningLevel ?? null,
      counted: countedTokens != null,
      outputReserve: outputReserveFor(job, options?.outputForecast),
    });
    if (refusal) return refuse(refusal);
  }

  if (!options.contextProbe && countedTokens != null) {
    const tokenCap = effectiveTokenPromptCap(route, now);
    if (tokenCap > 0 && countedTokens > tokenCap) return refuse("over_prompt_cap");
  } else if (!options.contextProbe) {
    const promptCap = effectivePromptCap(route, now);
    if (promptCap > 0 && Number(job?.input_token_estimate) > promptCap) {
      return refuse("over_prompt_cap");
    }
  }
  const tpd = Number(route?.tpd);
  if (tpd > 0 && reservation > tpd) return refuse("reservation_over_daily_tokens");
  let notBeforeAt = Math.max(earliestCandidateTime, now);
  // Raise the start time to `at`, remembering which limit did it (diagnostics only).
  const push = (name, at) => {
    if (at > notBeforeAt) {
      notBeforeAt = at;
      if (gate) gate.binding = name;
    }
  };
  if (tpd > 0) {
    const deficit = dailyTokenDebt(route, now) + reservation - tpd;
    if (deficit > 0) push("daily_tokens", now + Math.ceil(deficit * MS_PER_DAY / tpd));
  }
  // RPM: a one-minute accounting window, with an optional provider-specific start-time margin.
  push(
    "requests_per_minute",
    fixedWindowReadyAt(
      route?.rpm_window_start,
      route?.rpm_count,
      route?.rpm,
      rpmWindowDurationMs(route),
      now
    )
  );

  // Provider-wide RPM. `options.providerMinute` is supplied by the coordinator only for providers
  // that declare one.
  if (options?.providerMinute) {
    push("provider_requests_per_minute", providerMinuteReadyAt(options.providerMinute, now));
  }

  // RPD: the provider's calendar day in its own reset timezone, not a rolling 24h window.
  push("requests_per_day", dailyQuotaReadyAt(route, now));
  // Provider-wide RPD: one daily pool shared by all of the provider's routes. `options.providerDaily`
  // ({ limit, used }) is supplied by the coordinator only for providers that declare a pool.
  if (options?.providerDaily) {
    push(
      "provider_requests_per_day",
      providerDailyQuotaReadyAt(options.providerDaily, route, now)
    );
  }

  // Unified provider-token quota ledger. One code path for rolling windows and refill buckets;
  // provider identity never selects the mode. Admission requires reservation <= credit.
  if (Number.isFinite(tpm) && tpm > 0) {
    const burst = burstTokenLimit(route);
    if (reservation > burst) return refuse("reservation_over_burst");
    if (quotaAccountingMode(route) === "rolling") {
      const span = tpmWindowSpanMs(route);
      const target = Math.max(notBeforeAt, now);
      const recent = inputWindow(route).filter((entry) => entry.at > target - span);
      let used = recent.reduce((sum, entry) => sum + entry.tokens, 0);
      for (const entry of recent) {
        if (used + reservation <= rollingWindowLimit(route, used)) break;
        push("input_window", entry.at + span);
        used -= entry.tokens;
      }
    } else {
      const availableNow = availableTokenCredit(route, now);
      const creditAtTarget = Math.min(
        burst,
        availableNow + Math.max(0, notBeforeAt - now) * (tpm / MS_PER_MINUTE)
      );
      if (creditAtTarget < reservation) {
        const deficit = reservation - availableNow;
        const refillMs = Math.ceil((deficit * MS_PER_MINUTE) / tpm);
        push("tpm_bucket", now + Math.max(0, refillMs));
      }
    }
  }

  // Provider-level TPM: shared refillable token bucket across all routes for this provider.
  const providerTpm = Number(options?.providerConfig?.tpm ?? route?.provider_tpm);
  const providerLedger = options?.providerLedger;
  if (Number.isFinite(providerTpm) && providerTpm > 0 && providerLedger) {
    if (reservation > providerTpm * FULL_TOKEN_BUDGET_WINDOWS) {
      return refuse("reservation_over_provider_tokens");
    }
    const pWindowReserved = Number(providerLedger?.tpm_reserved) || 0;
    const pWindowStale =
      !Number.isFinite(providerLedger?.tpm_window_start) ||
      now - providerLedger.tpm_window_start >= MS_PER_MINUTE;
    const pEffectiveWindowReserved = pWindowStale ? 0 : pWindowReserved;
    if (reservation <= providerTpm && pEffectiveWindowReserved + reservation > providerTpm) {
      const pStart = pWindowStale ? now : providerLedger.tpm_window_start;
      push("provider_tpm_window", pStart + MS_PER_MINUTE);
    }

    const pCap = providerTpm * FULL_TOKEN_BUDGET_WINDOWS;
    const pUpdatedAt = Number(providerLedger?.token_budget_updated_at) || 0;
    const pElapsedMs = Math.max(0, now - pUpdatedAt);
    const pRefilled =
      (Number(providerLedger?.full_token_budget) || 0) + (pElapsedMs * providerTpm) / MS_PER_MINUTE;
    const pAvailableNow = Math.min(pCap, pRefilled);
    const pAvailableAtNotBefore =
      pAvailableNow + Math.max(0, notBeforeAt - now) * (providerTpm / MS_PER_MINUTE);
    if (pAvailableAtNotBefore < reservation) {
      const pDeficit = reservation - pAvailableNow;
      const pRefillMs = Math.ceil((pDeficit * MS_PER_MINUTE) / providerTpm);
      push("provider_tpm_bucket", now + Math.max(0, pRefillMs));
    }
  }

  // Route buffer: an additive delay accrued from repeated 429s. Uses what is still *owed* rather
  // than the stored figure -- the stored one never shrinks, so this pushed every future dispatch
  // a full buffer beyond `now` forever, which is the same permanent stall as the capacity check
  // and had to be fixed in both places to matter (see effectiveBufferSeconds).
  const bufferMs = effectiveBufferSeconds(route, now) * 1000;
  if (bufferMs > 0) push("penalty_buffer", now + bufferMs);

  // Explicit block from a severe/repeated throttle.
  if (Number.isFinite(route?.blocked_until)) push("route_blocked", route.blocked_until);

  return { notBeforeAt, reservation };
}

/**
 * Eligibility check used while filling admission passes 1/2 -- does this job have ANY safe start
 * inside the dispatch window on this route? `callDurationCeilingMs` is a conservative upper bound
 * on how long the provider call itself might take, so a job whose safe start is technically
 * before the window's end but would still plausibly be running past it is excluded up front
 * rather than discovered as deferred_late only after being chosen.
 */
export function routeHasCapacityFor(route, job, now, windowSeconds, options = {}) {
  const result = earliestSafeStart(route, job, now, now, options);
  if (result === null) return false;
  const callDurationCeilingMs = Math.max(0, options.callDurationCeilingMs || 0);
  const fits = result.notBeforeAt + callDurationCeilingMs <= now + windowSeconds * 1000;
  // Diagnostics only: how long past `now` the route's start is, when it misses this window.
  if (!fits && options.gate) options.gate.wait_ms = Math.max(0, result.notBeforeAt - now);
  return fits;
}

/**
 * The full per-job lane-sequencing result used once a job has actually been chosen (Unit 4 step
 * 6): wait_ms is relative to `now` at claim time -- the executor (Unit 6) re-applies it relative
 * to its own RPC-response-receipt instant, never assuming claim time and receipt are the same
 * moment.
 */
export function computeRouteLaneWait(route, job, laneTime, now, options = {}) {
  const result = earliestSafeStart(route, job, laneTime, now, options);
  if (result === null) return null;
  return {
    wait_ms: Math.max(0, result.notBeforeAt - now),
    not_before_at: result.notBeforeAt,
    reservation: result.reservation,
    min_inter_request_gap_ms: minInterRequestGapMs(route),
  };
}

/**
 * Escalating cooldown for a route whose most recent attempt came back HTTP 402 (payment
 * required / provider-side quota exhausted at the billing layer) -- a distinct signal from 429:
 * 429 means "too fast," handled above by buffer_seconds/throttle_streak; 402 means "no budget
 * left until some future reset," which no amount of pacing fixes. Forces the route fully
 * unavailable via `blocked_until` (the same "explicit block from a severe/repeated throttle"
 * mechanism earliestSafeStart already applies above) until whichever calendar boundary the
 * current streak has earned: first occurrence assumes a same-day quota reset might simply fix
 * it, escalating through a week and then a month for a streak that keeps recurring after each
 * cooldown expires -- i.e., a real billing problem, not a transient blip -- and stays pinned to
 * "start of next month" for any further streak past that, rather than escalating indefinitely.
 *
 * `streak` is the count AFTER this occurrence (the caller increments before calling this); a
 * success resets it back to 0 elsewhere (coordinator.js), so streak only ever grows across
 * consecutive 402s with no successful call between them.
 */
export function paymentRequiredBackoffUntil(streak, now) {
  const d = new Date(now);
  const dayOffset = (n) => Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + n);
  // Intended shape: a day, then a week, then "start of next month" for anything beyond. The raw
  // calendar values are NOT inherently ordered, so they are combined into a strictly increasing
  // ladder below rather than returned directly:
  //   - on a Sunday, "next Monday" IS tomorrow, so rung 2 would equal rung 1;
  //   - near a month end, "start of next month" can fall BEFORE next Monday, so rung 3 would
  //     regress below rung 2.
  // Either way a further 402 would buy no extra cooldown, which is the opposite of an escalation.
  const daysUntilNextMonday = ((8 - d.getUTCDay()) % 7) || 7;
  const rungs = [
    dayOffset(1),
    dayOffset(daysUntilNextMonday > 1 ? daysUntilNextMonday : daysUntilNextMonday + 7),
    Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1),
  ];
  const target = Math.min(Math.max(Number(streak) || 1, 1), rungs.length);
  let value = rungs[0];
  for (let i = 1; i < target; i += 1) {
    value = Math.max(rungs[i], value + 86_400_000); // at least a day beyond the previous rung
  }
  return value;
}
