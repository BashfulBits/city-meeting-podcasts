/**
 * Learned output-token cap for one physical route (GH#3459).
 *
 * A reply that cannot finish inside the route's response deadline needs a smaller output cap.
 * Only sustained, length-plausible timeouts lower the cap:
 *
 * - Deadline timeouts (own abort, or a gateway 504/524 that ran at least 80% of its limit).
 * - The current cap cannot fit at the route's median successful tokens/s over the prior 7 days
 *   (cap / median_tps > 0.9 x route deadline). A fast route's rare stall is ignored.
 * - 3 counted timeouts inside 72 h, with a 24 h cooldown between cap changes.
 *
 * Each step lowers the effective send cap by 15%, down to min(16,384, configured cap). The floor
 * never raises a configured cap. A learned cap expires after 7 quiet days, and 3 full-cap
 * successes completed inside 60% of the deadline raise it by 15% (toward the configured cap).
 */

/** The most output a route_max job is sent, whatever the route allows. */
export const MAX_OUTPUT_CAP = 65536;
export const OUTPUT_CAP_STEP = 0.15;
export const OUTPUT_CAP_FLOOR = 16_384;
export const OUTPUT_CAP_TTL_MS = 7 * 24 * 60 * 60 * 1000;
export const OUTPUT_CAP_WINDOW_MS = 72 * 60 * 60 * 1000;
export const OUTPUT_CAP_MIN_TIMEOUTS = 3;
export const OUTPUT_CAP_COOLDOWN_MS = 24 * 60 * 60 * 1000;
export const OUTPUT_TIMEOUT_NEAR_DEADLINE = 0.8;
export const OUTPUT_CAP_SPEED_FRACTION = 0.9;
export const OUTPUT_SPEED_WINDOW_MS = 7 * 24 * 60 * 60 * 1000;
export const OUTPUT_SPEED_MIN_SAMPLES = 10;
export const OUTPUT_SPEED_SAMPLE_CAP = 32;
export const OUTPUT_SPEED_MIN_OUTPUT_TOKENS = 2000;
export const OUTPUT_SPEED_MIN_DURATION_MS = 5000;
export const OUTPUT_CAP_RECOVERY_SUCCESSES = 3;
export const OUTPUT_CAP_RECOVERY_FULL_FRACTION = 0.9;
export const OUTPUT_CAP_RECOVERY_DEADLINE_FRACTION = 0.6;
export const OUTPUT_CAP_EVIDENCE_CAP = 24;
export const OUTPUT_CAP_SEEN_CAP = 64;

export const OUTPUT_CAP_FIELDS = Object.freeze([
  "output_cap_learned", "output_cap_at", "output_cap_evidence_json",
  "output_cap_seen_json", "output_cap_speed_json", "output_cap_ok_streak",
]);

/** The cap a route_max job may send from configuration alone, or 0 when it has no cap. */
export function configuredOutputCap(route) {
  const raw = Number(route?.output_context_limit) || 0;
  if (raw <= 0) return 0;
  return Math.min(raw, MAX_OUTPUT_CAP);
}

function parseJsonArray(raw) {
  if (Array.isArray(raw)) return raw;
  if (typeof raw !== "string" || raw.trim() === "") return [];
  try {
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

/** Counted timeout evidence: [{at, source, id?}], validated and in time order. */
export function parseOutputCapEvidence(raw) {
  const out = [];
  for (const item of parseJsonArray(raw)) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const at = Number(item.at);
    if (!Number.isFinite(at) || at <= 0) continue;
    const source = typeof item.source === "string" && item.source ? item.source.slice(0, 32)
      : "worker";
    const id = typeof item.id === "string" && item.id ? item.id.slice(0, 128) : null;
    out.push(id ? { at, source, id } : { at, source });
  }
  return out.sort((a, b) => a.at - b.at).slice(-OUTPUT_CAP_EVIDENCE_CAP);
}

/** Processed timeout event IDs kept for the 72 h retry window: [[id, atMs], ...]. */
export function parseOutputSeen(raw) {
  const out = [];
  for (const item of parseJsonArray(raw)) {
    if (!Array.isArray(item) || item.length < 2) continue;
    const id = typeof item[0] === "string" ? item[0].slice(0, 128) : "";
    const at = Number(item[1]);
    if (!id || !Number.isFinite(at) || at <= 0) continue;
    out.push([id, at]);
  }
  return out.sort((a, b) => a[1] - b[1]);
}

function recentOutputSeen(route, now) {
  return parseOutputSeen(route?.output_cap_seen_json)
    .filter(([, at]) => now - at <= OUTPUT_CAP_WINDOW_MS && at <= now)
    .slice(-OUTPUT_CAP_SEEN_CAP);
}

/** Success speed samples: [[tokens_per_second, atMs], ...], validated. */
export function parseOutputSpeeds(raw) {
  const out = [];
  for (const item of parseJsonArray(raw)) {
    if (!Array.isArray(item) || item.length < 2) continue;
    const tps = Number(item[0]);
    const at = Number(item[1]);
    if (!Number.isFinite(tps) || tps <= 0 || !Number.isFinite(at) || at <= 0) continue;
    out.push([Math.round(tps * 10) / 10, at]);
  }
  return out.sort((a, b) => a[1] - b[1]).slice(-OUTPUT_SPEED_SAMPLE_CAP);
}

/** The active learned cap, or 0 when unset or older than the quiet TTL. */
export function activeLearnedOutputCap(route, now = Date.now(), ttlMs = OUTPUT_CAP_TTL_MS) {
  const learned = Number(route?.output_cap_learned) || 0;
  if (!(learned > 0)) return 0;
  const at = Number(route?.output_cap_at) || 0;
  const evidence = parseOutputCapEvidence(route?.output_cap_evidence_json);
  const lastEvidence = evidence.length ? evidence[evidence.length - 1].at : 0;
  if (now - Math.max(at, lastEvidence) > ttlMs) return 0;
  return Math.round(learned);
}

/** Effective output limit for admission and stats (configured limit, tightened by the learned cap). */
export function effectiveOutputLimit(route, now = Date.now()) {
  const configured = Number(route?.output_context_limit) || 1024;
  const learned = activeLearnedOutputCap(route, now);
  return learned > 0 ? Math.min(configured, learned) : configured;
}

/** Effective route_max send cap for a route that may carry a learned cap from the claim. */
export function outputCapForSend(route) {
  const configured = configuredOutputCap(route);
  if (!configured) return 0;
  const learned = Number(route?.output_cap_learned) || 0;
  return learned > 0 ? Math.min(configured, learned) : configured;
}

/** Median tokens/s over the prior 7 days, or 0 below the minimum sample count. */
export function medianOutputSpeed(route, now = Date.now()) {
  const samples = parseOutputSpeeds(route?.output_cap_speed_json)
    .filter(([, at]) => now - at <= OUTPUT_SPEED_WINDOW_MS && at <= now)
    .map(([tps]) => tps)
    .sort((a, b) => a - b);
  if (samples.length < OUTPUT_SPEED_MIN_SAMPLES) return 0;
  const mid = Math.floor(samples.length / 2);
  return samples.length % 2 ? samples[mid] : (samples[mid - 1] + samples[mid]) / 2;
}

/** Whether one timeout is length-related enough to count as cap evidence. */
export function classifyOutputTimeout(route, {
  configuredCap, deadlineMs, durationMs, timeoutMs = null, nowMs = Date.now(),
}) {
  const cap = Number(configuredCap) || 0;
  if (!(cap > 0)) return { counted: false, reason: "no_output_cap" };
  const limitMs = Number(timeoutMs) > 0 ? Number(timeoutMs) : Number(deadlineMs);
  if (!(limitMs > 0) || !(Number(durationMs) >= OUTPUT_TIMEOUT_NEAR_DEADLINE * limitMs)) {
    return { counted: false, reason: "near_deadline" };
  }
  const learned = activeLearnedOutputCap(route, nowMs);
  const effective = learned > 0 ? Math.min(cap, learned) : cap;
  const tps = medianOutputSpeed(route, nowMs);
  if (!(tps > 0)) return { counted: false, reason: "insufficient_speed_samples", effective };
  if (!(effective / tps > OUTPUT_CAP_SPEED_FRACTION * (Number(deadlineMs) / 1000))) {
    return { counted: false, reason: "speed_feasible", effective };
  }
  return { counted: true, reason: "counted", effective };
}

/**
 * Fold one timeout event into a route's output-cap fields. Returns `{changed, counted, lowered,
 * reason, fields}`; `fields` holds only the OUTPUT_CAP_FIELDS that changed.
 */
export function applyOutputTimeout(route, {
  configuredCap,
  deadlineMs,
  durationMs,
  nowMs = Date.now(),
  occurredAtMs = null,
  timeoutMs = null,
  source = "worker",
  eventId = null,
}) {
  const cap = Number(configuredCap) || 0;
  const now = Number.isFinite(Number(nowMs)) ? Number(nowMs) : Date.now();
  const occurred = Number(occurredAtMs) > 0 ? Math.min(now, Number(occurredAtMs)) : now;
  if (now - occurred > OUTPUT_CAP_WINDOW_MS) {
    return { changed: false, counted: false, lowered: false, reason: "stale", fields: {} };
  }
  const evidence = parseOutputCapEvidence(route?.output_cap_evidence_json)
    .filter(item => now - item.at <= OUTPUT_CAP_WINDOW_MS);
  const seen = recentOutputSeen(route, now);
  if (eventId && (
    seen.some(([id]) => id === eventId) || evidence.some(item => item.id === eventId)
  )) {
    return { changed: false, counted: false, lowered: false, reason: "duplicate", fields: {} };
  }
  const verdict = classifyOutputTimeout(route, {
    configuredCap: cap, deadlineMs, durationMs, timeoutMs, nowMs: now,
  });
  if (!verdict.counted) {
    return {
      changed: false, counted: false, lowered: false, reason: verdict.reason, fields: {},
    };
  }
  const entry = { at: occurred, source: String(source).slice(0, 32) };
  if (eventId) entry.id = String(eventId).slice(0, 128);
  evidence.push(entry);
  while (evidence.length > OUTPUT_CAP_EVIDENCE_CAP) evidence.shift();
  const active = activeLearnedOutputCap(route, now);
  const fields = {
    output_cap_evidence_json: JSON.stringify(evidence),
    output_cap_ok_streak: 0,
  };
  if (eventId) {
    seen.push([entry.id, occurred]);
    while (seen.length > OUTPUT_CAP_SEEN_CAP) seen.shift();
    fields.output_cap_seen_json = JSON.stringify(seen);
  }
  if ((Number(route?.output_cap_learned) || 0) > 0 && active === 0) {
    // An expired cap must not reactivate when fresh evidence arrives.
    fields.output_cap_learned = 0;
    fields.output_cap_at = 0;
  }
  const lastChange = Number(route?.output_cap_at) || 0;
  if (active > 0 && lastChange > 0 && now - lastChange < OUTPUT_CAP_COOLDOWN_MS) {
    return { changed: true, counted: true, lowered: false, reason: "cooldown", fields,
      learnedCap: active, effectiveCap: Math.min(cap, active) };
  }
  const floor = Math.min(OUTPUT_CAP_FLOOR, cap);
  const old = active > 0 ? Math.min(cap, active) : cap;
  if (old <= floor) {
    return { changed: true, counted: true, lowered: false, reason: "floor", fields,
      learnedCap: active, effectiveCap: old };
  }
  if (evidence.length < OUTPUT_CAP_MIN_TIMEOUTS) {
    return { changed: true, counted: true, lowered: false, reason: "insufficient_events", fields,
      learnedCap: active, effectiveCap: old };
  }
  const next = Math.max(floor, Math.floor(old * (1 - OUTPUT_CAP_STEP)));
  if (next >= old) {
    return { changed: true, counted: true, lowered: false, reason: "floor", fields,
      learnedCap: active, effectiveCap: old };
  }
  return {
    changed: true, counted: true, lowered: true, reason: "lowered",
    fields: {
      ...fields,
      output_cap_learned: next,
      output_cap_at: now,
      output_cap_evidence_json: "[]",
      output_cap_ok_streak: 0,
    },
    learnedCap: next,
    effectiveCap: next,
  };
}

/**
 * Fold one successful call into a route's output-cap fields: record its speed sample and,
 * when the call filled 90% of the active learned cap inside 60% of the deadline, raise the cap
 * one step after 3 such successes. Expired learned caps are cleared lazily.
 */
export function applyOutputSuccess(route, {
  configuredCap, deadlineMs, outputTokens, durationMs, nowMs = Date.now(),
}) {
  const cap = Number(configuredCap) || 0;
  if (!(cap > 0)) return { changed: false, raised: false, fields: {} };
  const fields = {};
  const speeds = parseOutputSpeeds(route?.output_cap_speed_json)
    .filter(([, at]) => nowMs - at <= OUTPUT_SPEED_WINDOW_MS && at <= nowMs);
  const output = Number(outputTokens);
  const duration = Number(durationMs);
  if (Number.isFinite(output) && Number.isFinite(duration) &&
      output >= OUTPUT_SPEED_MIN_OUTPUT_TOKENS && duration >= OUTPUT_SPEED_MIN_DURATION_MS) {
    speeds.push([Math.round((output / (duration / 1000)) * 10) / 10, nowMs]);
    while (speeds.length > OUTPUT_SPEED_SAMPLE_CAP) speeds.shift();
    fields.output_cap_speed_json = JSON.stringify(speeds);
  }
  const stored = Number(route?.output_cap_learned) || 0;
  const active = activeLearnedOutputCap(route, nowMs);
  if (stored > 0 && active === 0) {
    fields.output_cap_learned = 0;
    fields.output_cap_at = Number(route?.output_cap_at) || 0;
    fields.output_cap_evidence_json = "[]";
    fields.output_cap_seen_json = "[]";
    fields.output_cap_ok_streak = 0;
    return { changed: true, raised: false, fields };
  }
  let raised = false;
  const deadline = Number(deadlineMs);
  const lastChange = Number(route?.output_cap_at) || 0;
  const inCooldown = lastChange > 0 && nowMs - lastChange < OUTPUT_CAP_COOLDOWN_MS;
  if (active > 0 && Number.isFinite(output) && Number.isFinite(duration) && deadline > 0 &&
      output >= OUTPUT_CAP_RECOVERY_FULL_FRACTION * Math.min(cap, active) &&
      duration <= OUTPUT_CAP_RECOVERY_DEADLINE_FRACTION * deadline) {
    const streak = (Number(route?.output_cap_ok_streak) || 0) + 1;
    if (streak >= OUTPUT_CAP_RECOVERY_SUCCESSES && !inCooldown) {
      const next = Math.min(cap, Math.round(Math.min(cap, active) * (1 + OUTPUT_CAP_STEP)));
      fields.output_cap_learned = next >= cap ? 0 : next;
      fields.output_cap_at = nowMs;
      fields.output_cap_evidence_json = "[]";
      fields.output_cap_ok_streak = 0;
      raised = true;
    } else {
      fields.output_cap_ok_streak = streak;
    }
  }
  return { changed: true, raised, fields };
}
