import {
  normalizeProviderBody,
  parseRetryAfterSeconds,
  upstreamCapacityFailure,
} from "./gateway.js";
import { routeInputTokenRatio, scaledInputTokens } from "./calibration.js";

/** Explicit per-request demand above a token quota cannot be repaired by waiting. */
function requestExceedsTokenQuota(msg) {
  const limit = /limit\s*[:=]?\s*(\d[\d,]*)/.exec(msg);
  const requested = /requested\s*[:=]?\s*(\d[\d,]*)/.exec(msg);
  const number = (match) => Number(match?.[1]?.replaceAll(",", ""));
  return Boolean(limit && requested && number(limit) > 0 && number(requested) > number(limit));
}

/** Bounded Google quota facts for logs. Message amounts are not per-request measurements. */
export function googleQuotaDiagnostics(rawBody) {
  const body = normalizeProviderBody(rawBody);
  const error = body?.error && typeof body.error === "object" ? body.error : body;
  const message = typeof error?.message === "string" ? error.message.slice(0, 8192) : "";
  const amount = (label) => {
    const match = new RegExp(`\\b${label}\\s*[:=]?\\s*(\\d[\\d,]*(?:\\.\\d+)?)`, "i").exec(message);
    const value = match ? Number(match[1].replaceAll(",", "")) : NaN;
    return Number.isFinite(value) && value >= 0 ? value : null;
  };
  const metric = (value) => typeof value === "string" &&
    /^generativelanguage\.googleapis\.com\/[a-z0-9_]{1,128}$/.test(value) ? value : null;
  const quotaId = (value) => typeof value === "string" &&
    /^GenerateContent[A-Za-z0-9-]{1,160}$/.test(value) ? value : null;
  const violations = [];
  for (const detail of (Array.isArray(error?.details) ? error.details.slice(0, 8) : [])) {
    for (const item of (Array.isArray(detail?.violations) ? detail.violations.slice(0, 4) : [])) {
      const value = Number(item?.quotaValue);
      const dimensions = item?.quotaDimensions;
      violations.push({
        metric: metric(item?.quotaMetric),
        quota_id: quotaId(item?.quotaId),
        quota_value: item?.quotaValue != null && Number.isFinite(value) && value >= 0
          ? value : null,
        model: typeof dimensions?.model === "string" &&
          /^(?:gemma|gemini)-[a-zA-Z0-9._-]{1,100}$/.test(dimensions.model)
          ? dimensions.model : null,
        location: typeof dimensions?.location === "string" &&
          /^(?:global|[a-z]+-[a-z]+[0-9]+)$/.test(dimensions.location)
          ? dimensions.location : null,
      });
      if (violations.length === 4) break;
    }
    if (violations.length === 4) break;
  }
  const messageMetric = message.match(/generativelanguage\.googleapis\.com\/[a-z0-9_]{1,128}/);
  return {
    message_metric: metric(messageMetric?.[0]),
    message_limit: amount("limit"),
    message_requested: amount("requested"),
    message_used: amount("used"),
    violations,
  };
}

// Share of a Gemini route's complete per-minute token quota allowance at or above which an
// input_token_count / inputtokensperminute 429 is classified as route_input_limit (oversize
// request) rather than an accumulated-pacing exhaustion (own_tpm). Require the request alone to
// meet or exceed the full allowance (1.0) so sub-quota requests affected by prior window usage
// remain retryable.
export const GEMINI_OVERSIZE_FRACTION = 1.0;

export function isGeminiOversizeInput({
  msg, quotaText, route, inputTokens, providerInputTokens = null,
}) {
  const isInputTokenQuota =
    msg.includes("input_token_count") ||
    msg.includes("inputtokensperminute") ||
    (typeof quotaText === "string" && (
      quotaText.includes("input_token_count") ||
      quotaText.includes("inputtokensperminute")
    ));
  if (!isInputTokenQuota) return false;

  const tpm = Number(route?.tpm);
  const metricLimitMatch = msg.match(
    /(?:input_token_count|inputtokensperminute)[,\s]*(?:exceeded)?[,\s]*limit[:\s]+['"]?(\d+)['"]?/i
  );
  const reportedLimit =
    metricLimitMatch && Number(metricLimitMatch[1]) > 0
      ? Number(metricLimitMatch[1])
      : null;
  // Use the provider's complete input-token allowance (reported limit or route TPM), never a
  // smaller configured admission ceiling.
  const quotaAllowance =
    reportedLimit ?? (Number.isFinite(tpm) && tpm > 0 ? tpm : null);
  if (!quotaAllowance) return false;

  // The claim's own provider-unit size (counted, or the learned ratio) when the caller has it. The
  // static route ratio is only a fallback: it overstated Flash Lite sizes about twofold.
  const scaled =
    Number(providerInputTokens) > 0
      ? Number(providerInputTokens)
      : Number.isFinite(Number(inputTokens)) && Number(inputTokens) > 0
        ? scaledInputTokens(Number(inputTokens), routeInputTokenRatio(route))
        : 0;
  return scaled > GEMINI_OVERSIZE_FRACTION * quotaAllowance;
}

/** OrcaRouter's own name for the free tier's per-request prompt-cap refusal. */
const ORCA_PROMPT_CAP_REASON = "err_free_prompt_cap";

/** Every OrcaRouter free-tier refusal, capacity and size alike, carries this code. */
function isOrcaFreeLimited(body, msg) {
  return body?.error?.code === "free_rate_limited" || String(msg || "").includes("free_rate_limited");
}

/**
 * The per-request input ceiling learned from this route's own cap refusals, in the RAW input
 * estimate units the admission gate compares (0 = none learned). Deliberately not
 * `hard_input_ceiling`: that is the admission ceiling, and a job admitted over it by tolerance has
 * not been refused for its size.
 */
function orcaPromptCeiling(route) {
  return Number(route?.prompt_cap_estimate) || 0;
}

/**
 * Whether a provider message describes a SIZE refusal. Requiring real size wording -- a size noun
 * with "too long/large", a "prompt/context/input length" phrase, or an exceeded maximum -- keeps a
 * message that merely mentions a prompt (a cache miss, a rejected prompt, a rate limit on prompt
 * traffic) from being read as this job's size and failed terminally.
 */
function looksLikeSizeRefusal(msg) {
  const text = String(msg || "");
  const namesSize = /\b(?:prompt|context|input|tokens?)\b/i.test(text);
  if (namesSize && /\btoo (?:long|large|big)\b/i.test(text)) return true;
  return /\b(?:prompt|context|input)\s+(?:length|size|window)\b/i.test(text) ||
    /\b(?:max(?:imum)?)\s+(?:prompt|context|input)\b/i.test(text) ||
    /\bexceed(?:s|ed)?\s+(?:the\s+)?(?:prompt|context|input)\b/i.test(text);
}

/**
 * How far a daily-window 429's Retry-After may sit from the provider's next reset and still be read
 * as pointing at that reset. The provider computes it on its own clock moments before we read it, so
 * seconds of skew are expected and hours are not.
 */
export const ORCA_RESET_ALIGNMENT_TOLERANCE_MS = 15 * 60_000;

/** Epoch ms of the first 00:00 UTC after `now`. OrcaRouter's reset timezone is UTC. */
export function nextUtcMidnightMs(now) {
  const date = new Date(now);
  return Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate() + 1);
}

/**
 * Whether an OrcaRouter `free_rate_limited` 429 is evidence the provider's SHARED daily pool is
 * spent. `own_rpd` is the most expensive class in the classifier: the coordinator raises the
 * route's counter to the whole pool, which stands every sibling route of the provider down until
 * the next reset, so one wrong read costs a day of three routes' work.
 *
 * Two independent facts can corroborate it:
 *  - our own share of the pool, when the caller knows it (the Durable Object does): it must actually
 *    be at its limit. This is the stronger fact and vetoes an aligned wait when our ledger is
 *    nearly empty -- the 2026-12-02 case, where 4 of 800 requests had been made;
 *  - otherwise the Retry-After must land on the provider's next 00:00 UTC reset, which is how
 *    OrcaRouter reports a genuinely spent pool (2026-11-09: three routes, `retry-after: 29174` at
 *    15:53 UTC).
 *
 * A long Retry-After alone is not corroboration: a capacity or prompt refusal can carry one too.
 */
export function orcaDailyWindowCorroborated({ now = Date.now(), retryAfterSeconds, providerPool = null }) {
  const limit = Number(providerPool?.limit);
  const used = Number(providerPool?.used);
  if (Number.isFinite(limit) && limit > 0 && Number.isFinite(used)) return used >= limit;
  const seconds = Number(retryAfterSeconds);
  if (!Number.isFinite(seconds) || seconds <= 0) return false;
  return Math.abs(now + seconds * 1000 - nextUtcMidnightMs(now)) <=
    ORCA_RESET_ALIGNMENT_TOLERANCE_MS;
}

/**
 * Ordered rule table for HTTP 429 responses. First match wins.
 * Each rule is data: { rule_id, provider, failure_class, match }.
 * `provider: null` applies to any provider.
 */
export const FAILURE_SIGNATURES = [
  {
    rule_id: "gemini-rpd",
    provider: "gemini",
    failure_class: "own_rpd",
    match: ({ msg, quotaText }) =>
      msg.includes("perday") ||
      msg.includes("requests per day") ||
      msg.includes("generaterequestsperdayper") ||
      quotaText.includes("generaterequestsperdayper") ||
      quotaText.includes("generate_content_free_tier_requests"),
  },
  {
    rule_id: "gemini-input-quota-oversize",
    provider: "gemini",
    failure_class: "route_input_limit",
    match: ({ msg, quotaText, route, inputTokens, providerInputTokens }) =>
      isGeminiOversizeInput({ msg, quotaText, route, inputTokens, providerInputTokens }),
  },
  {
    rule_id: "gemini-tpm",
    provider: "gemini",
    failure_class: "own_tpm",
    match: ({ msg }) =>
      msg.includes("inputtokensperminute") ||
      msg.includes("tokens per minute") ||
      // Real observed shape (2026-09-13): the human-readable message never spells out "tokens
      // per minute" -- it names the machine quota metric instead, e.g. "Quota exceeded for
      // metric: generativelanguage.googleapis.com/generate_content_free_tier_input_token_count,
      // limit: 16000, model: gemma-4-26b". Ordered before gemini-resource-exhausted's generic
      // RESOURCE_EXHAUSTED->own_rpm fallback, which this would otherwise fall into --
      // mislabeling a genuine per-model token quota as a request-count one.
      msg.includes("input_token_count") ||
      msg.includes("output_token_count"),
  },
  {
    rule_id: "gemini-rpm",
    provider: "gemini",
    failure_class: "own_rpm",
    match: ({ msg }) =>
      msg.includes("requests per minute") ||
      msg.includes("generaterequestsperminuteper"),
  },
  {
    rule_id: "gemini-resource-exhausted",
    provider: "gemini",
    failure_class: "own_rpm",
    match: ({ body }) => body?.error?.status === "RESOURCE_EXHAUSTED",
  },
  {
    rule_id: "groq-tpd",
    provider: "groq",
    failure_class: "own_tpd",
    match: ({ msg }) =>
      msg.includes("tokens per day"),
  },
  {
    rule_id: "groq-rpd",
    provider: "groq",
    failure_class: "own_rpd",
    match: ({ msg }) => msg.includes("requests per day"),
  },
  {
    rule_id: "groq-rate-limit",
    provider: "groq",
    failure_class: "own_rpm",
    match: ({ body }) => body?.error?.code === "rate_limit_exceeded",
  },
  {
    rule_id: "airforce-guaranteed-response",
    provider: "airforce",
    failure_class: "upstream_capacity",
    match: ({ msg }) => msg.includes("guaranteed response"),
  },
  {
    rule_id: "opencode-server-error",
    provider: "opencode",
    failure_class: "upstream_capacity",
    match: ({ body, msg }) => {
      const errType = String(body?.error?.type || "").toLowerCase();
      return (
        errType === "server_error" ||
        msg.includes("free tier can only be used in opencode")
      );
    },
  },
  {
    rule_id: "openrouter-upstream",
    provider: "openrouter",
    failure_class: "upstream_capacity",
    match: ({ body, msg }) => {
      const meta = body?.error?.metadata;
      return (
        msg.includes("provider returned error") ||
        meta?.limit_source === "upstream_provider_shared_pool" ||
        (typeof meta?.raw === "string" && meta.raw.toLowerCase().includes("upstream"))
      );
    },
  },
  {
    // OrcaRouter free-tier per-request prompt cap, read from evidence about THIS REQUEST'S SIZE:
    // the explicit metadata reason, size language in the message, or an input at/above the route's
    // known ceiling. Waiting cannot clear any of those, so the class is request_defect (this job's
    // size), never the day's quota. Deliberately independent of Retry-After: the provider attaches
    // its wait header to cap-shaped 429s too, and requiring that header's ABSENCE is what read one
    // as `orcarouter-daily-window` on 2026-12-02 -- the pool counter jumped to 800/800 and GLM,
    // DeepSeek V4 Flash and HY3 stood down until midnight while a fresh request answered 200.
    rule_id: "orcarouter-prompt-cap-size",
    provider: "orcarouter",
    failure_class: "request_defect",
    match: ({ body, msg, route, inputTokens }) => {
      if (!isOrcaFreeLimited(body, msg)) return false;
      if (body?.error?.metadata?.reason === ORCA_PROMPT_CAP_REASON) return true;
      if (looksLikeSizeRefusal(msg)) return true;
      // The learned cap is stored in the same raw estimate the admission gate compares, so it must
      // not be scaled into provider tokens here; `>` matches that gate. Scaling it would read an
      // ordinary rate 429 as this job's size whenever a route's input_token_ratio is not 1.
      const ceiling = orcaPromptCeiling(route);
      return ceiling > 0 && Number(inputTokens) > ceiling;
    },
  },
  {
    // OrcaRouter free-tier daily rate window: a spent shared pool answered with
    // `free_rate_limited` and a Retry-After that lands on the provider's next 00:00 UTC reset
    // (2026-11-09: DeepSeek, HY3 and GLM each answered `retry-after: 29174` at 15:53 UTC).
    // A long Retry-After by itself is not that fact, and this class is expensive -- see
    // `orcaDailyWindowCorroborated`: where the caller knows our own share of the pool, that share
    // must be at its limit; otherwise the wait must point at the reset.
    rule_id: "orcarouter-daily-window",
    provider: "orcarouter",
    failure_class: "own_rpd",
    match: ({ body, msg, retryAfterSeconds, now }) =>
      isOrcaFreeLimited(body, msg) &&
      Number(retryAfterSeconds) > 120 &&
      orcaDailyWindowCorroborated({ now, retryAfterSeconds }),
  },
  {
    // OrcaRouter free-tier minute rate window: Retry-After seconds in the minute bucket (<= 120s).
    rule_id: "orcarouter-minute-window",
    provider: "orcarouter",
    failure_class: "own_rpm",
    match: ({ body, msg, retryAfterSeconds }) =>
      isOrcaFreeLimited(body, msg) &&
      Number(retryAfterSeconds) > 0 && Number(retryAfterSeconds) <= 120,
  },
  {
    // The original free-tier cap signal: `free_rate_limited` with no wait at all. Time cannot clear
    // a size rejection and the provider offered no window to wait for, so it is this job's size.
    rule_id: "orcarouter-prompt-cap",
    provider: "orcarouter",
    failure_class: "request_defect",
    match: ({ body, msg, headers }) =>
      isOrcaFreeLimited(body, msg) && !headers?.get("retry-after"),
  },
  {
    // A `free_rate_limited` readable as neither window: a long Retry-After that does not point at
    // the reset, and (where the caller knows the ledger) a pool far from its limit. Retry on the
    // bounded per-route buffer instead of spending the shared pool for the day; if the wait was
    // real the next answer repeats and the buffer grows with the throttle streak.
    rule_id: "orcarouter-unconfirmed-wait",
    provider: "orcarouter",
    failure_class: "own_rpm",
    // The class decides how the coordinator blocks the route; an unbounded wait would park it for
    // hours on a signal we cannot corroborate, so report at most the route buffer's span.
    retry_after_cap_seconds: 120,
    match: ({ body, msg }) => isOrcaFreeLimited(body, msg),
  },
  {
    // A rate-limit header whose LIMIT (not "remaining") is literally 0 means the provider has
    // provisioned this account no allowance at all -- an account/billing state, not pacing. No
    // amount of backoff inside the window recovers it, so it belongs on the day -> week -> month
    // cooldown ladder rather than buying a 60-second buffer and retrying forever.
    //
    // This is how Mistral actually reports it, and the message gives nothing away:
    //   429 {"message":"Rate limit exceeded","type":"rate_limited","code":"1300"}
    //   x-ratelimit-limit-req-minute: 0
    //   x-ratelimit-remaining-req-minute: 0
    // Confirmed live 2026-09-09 while /v1/models still returned 200, so credentials were valid.
    // Ordered before rate-limit rules, which would otherwise read the response as ordinary
    // pacing exhaustion and keep hammering a route that has no provisioned quota.
    rule_id: "zero-provisioned-limit",
    provider: null,
    failure_class: "payment_required",
    match: ({ headers }) => {
      if (!headers) return false;
      for (const [name, value] of headers.entries ? headers.entries() : Object.entries(headers)) {
        const key = String(name).toLowerCase();
        if (!key.startsWith("x-ratelimit-limit") && !key.startsWith("ratelimit-limit")) continue;
        const parsed = Number(String(value).trim());
        if (Number.isFinite(parsed) && parsed === 0) return true;
      }
      return false;
    },
  },
  {
    rule_id: "openai-shaped-rate-limit",
    provider: null,
    failure_class: "own_rpm",
    match: ({ body }) =>
      body?.error?.type === "rate_limit_exceeded" ||
      body?.error?.code === "rate_limit_exceeded" ||
      body?.type === "rate_limited" ||
      body?.code === "1300",
  },
  {
    rule_id: "remaining-zero-header",
    provider: null,
    failure_class: "own_rpm",
    match: ({ headers }) =>
      headers?.get("x-ratelimit-remaining-requests") === "0" ||
      headers?.get("x-ratelimit-remaining-req-minute") === "0",
  },
  {
    rule_id: "remaining-tokens-zero-header",
    provider: null,
    failure_class: "own_tpm",
    match: ({ headers }) =>
      headers?.get("x-ratelimit-remaining-tokens") === "0",
  },
  {
    // A monthly/prepaid allowance being exhausted is a BILLING signal, not a pacing one -- no
    // amount of backoff inside the window recovers it, so it must reach paymentRequiredBackoffUntil's
    // day -> week -> month cooldown ladder rather than buying a 60-second buffer. Mistral reports
    // account-wide monthly token metering this way; it is the signal that replaced the inert
    // `monthly_tpm: 0` stopgap in config/provider_limits.yml.
    // NOT "quota exceeded" alone (CodeRabbit, 2026-09-13): that bare phrase is how many
    // providers word an ordinary RPM/RPD/TPM 429, not just a billing one -- Gemini's own RPD/TPM
    // messages say exactly that ("Resource exhausted: quota exceeded for
    // GenerateRequestsPerDayPerProjectPerModel"). Those are already caught by earlier,
    // provider-scoped rules (gemini-rpd/gemini-tpm), but a PROVIDER-AGNOSTIC match on the bare
    // phrase would catch an ordinary rate 429 from any OTHER provider too, routing it onto the
    // day/week/month payment_required cooldown ladder instead of the correct short-lived
    // own_rpm/own_rpd/own_tpm backoff. Require an explicit billing/credit/monthly signal.
    rule_id: "insufficient-budget",
    provider: null,
    failure_class: "payment_required",
    match: ({ msg }) =>
      msg.includes("insufficient budget") ||
      msg.includes("insufficient credit") ||
      msg.includes("insufficient balance") ||
      msg.includes("insufficient funds") ||
      msg.includes("monthly limit") ||
      msg.includes("monthly quota") ||
      msg.includes("out of credits") ||
      msg.includes("no credits") ||
      msg.includes("billing"),
  },
  {
    rule_id: "overloaded",
    provider: null,
    failure_class: "upstream_capacity",
    match: ({ msg }) => {
      const patterns = [
        "overloaded",
        "no capacity",
        "capacity",
        "try again later",
        "temporarily unavailable",
        "model is unavailable",
        "upstream",
        "server busy",
        "all providers",
        "no available provider",
        "service unavailable",
      ];
      return patterns.some((p) => msg.includes(p));
    },
  },
  {
    rule_id: "concurrency",
    provider: null,
    failure_class: "upstream_capacity",
    match: ({ msg }) =>
      msg.includes("concurrent") || msg.includes("too many concurrent requests"),
  },
];

function normalizeHeaders(headers) {
  if (!headers) {
    return {
      get: () => null,
      has: () => false,
      entries: () => [],
    };
  }
  if (typeof headers.get === "function") {
    return headers;
  }
  const lowerMap = new Map();
  for (const [k, v] of Object.entries(headers)) {
    lowerMap.set(String(k).toLowerCase(), String(v));
  }
  return {
    get: (name) => lowerMap.get(String(name).toLowerCase()) ?? null,
    has: (name) => lowerMap.has(String(name).toLowerCase()),
    entries: () => lowerMap.entries(),
  };
}

function hasRateLimitHeader(normHeaders) {
  if (normHeaders.get("retry-after") !== null) return true;
  if (normHeaders.get("x-ratelimit-remaining-requests") !== null) return true;
  if (normHeaders.get("x-ratelimit-remaining-tokens") !== null) return true;
  if (normHeaders.get("x-ratelimit-reset-requests") !== null) return true;
  if (normHeaders.get("x-ratelimit-reset-tokens") !== null) return true;
  if (normHeaders.get("x-ratelimit-limit-requests") !== null) return true;
  if (normHeaders.get("x-ratelimit-limit-tokens") !== null) return true;
  if (typeof normHeaders.entries === "function") {
    for (const [k] of normHeaders.entries()) {
      // Some providers emit the newer, unprefixed standard header (RateLimit-Limit) rather than
      // the older de facto X-RateLimit-* convention. Missing it here meant a 429 using the bare
      // form fell through to isAig429 as if it carried no rate-limit information at all,
      // misclassifying it gateway_limit before a more specific provider signature (e.g.
      // zero-provisioned-limit) ever got a chance to match in FAILURE_SIGNATURES.
      const key = String(k).toLowerCase();
      if (key.startsWith("x-ratelimit-") || key.startsWith("ratelimit-")) {
        return true;
      }
    }
  }
  return false;
}

function providerFailureMessage(body) {
  return String(
    body?.error?.message ||
      body?.error?.detail ||
      body?.message ||
      body?.detail ||
      (typeof body === "string" ? body : "") ||
      ""
  ).toLowerCase();
}

function providerQuotaText(body) {
  const details = body?.error?.details;
  if (!Array.isArray(details)) return "";
  const values = [];
  for (const detail of details) {
    if (!detail || typeof detail !== "object") continue;
    for (const key of ["@type", "quotaMetric", "quotaId"]) {
      if (detail[key]) values.push(String(detail[key]));
    }
    if (!Array.isArray(detail.violations)) continue;
    for (const violation of detail.violations) {
      if (!violation || typeof violation !== "object") continue;
      for (const key of ["quotaMetric", "quotaId"]) {
        if (violation[key]) values.push(String(violation[key]));
      }
    }
  }
  return values.join(" ").toLowerCase();
}

function isInputLimitMessage(msg) {
  return (
    (msg.includes("input") &&
      (msg.includes("token") || msg.includes("context") || msg.includes("length")) &&
      (msg.includes("limit") || msg.includes("exceed") || msg.includes("too large"))) ||
    msg.includes("context window") ||
    msg.includes("maximum input")
  );
}

function isProviderCapacityMessage(body, msg) {
  const status = String(body?.error?.status || body?.status || "").toLowerCase();
  return (
    status === "unavailable" ||
    msg.includes("high demand") ||
    msg.includes("overloaded") ||
    msg.includes("temporarily unavailable") ||
    msg.includes("try again later") ||
    msg.includes("service unavailable")
  );
}

/**
 * Classify a provider failure response into the shared taxonomy plus the v2-only
 * route_input_limit class.
 * Pure function with zero caller side effects.
 *
 * @param {{status:number, body:any, headers:Headers|Object|null, route:{provider:string,route_id:string,
 *          upstream_429_default?:string}}} input
 * @returns {{failure_class:string, rule_id:string, retry_after_seconds:number|null,
 *            scope:"route"|"provider"|"account"}}
 */
// Share of a systemone route's hard_input_ceiling at or above which its processing_failed 503 is
// read as an oversize request (review/53 PR1).
export const SYSTEMONE_OVERSIZE_FRACTION = 0.85;

function isSystemoneProcessingFailed(body) {
  const code = body?.code ?? body?.error?.code;
  return code === "processing_failed";
}

// The `code` values Gemini Decision 1 uses for a content block (measured 2026-11-12, review/49).
export const DECISIONS_SAFETY_CODES = Object.freeze([
  "safety",
  "prohibited_content",
  "blocklist",
  "image_safety",
  "content_blocked",
]);

/**
 * Google's refusal of one request by where it reached Google from (issue #2672):
 *   400 {"error":{"message":"User location is not supported for the API use.","code":"invalid_request"}}
 * on /v1beta/decisions, and the same message with status FAILED_PRECONDITION on the OpenAI-compatible
 * chat path. On 2026-11-13 every Google request the AI Gateway logged from its HKG colo (14) got it
 * and no request from any other colo did: it follows the Cloudflare location the scheduled
 * invocation ran in, not the key or the model. The next invocation usually runs elsewhere, so it is
 * upstream capacity on a short Google cooldown (coordinator.js), never a withdrawn model's six-hour
 * route_unavailable block nor this job's request_defect.
 */
export const GOOGLE_LOCATION_RULE_ID = "google-location-unsupported";

export function isGoogleLocationRefusal(status, body, route) {
  if (status !== 400 || route?.provider !== "gemini") return false;
  const msg = providerFailureMessage(body);
  const details = body?.error?.details;
  if (
    msg.includes("generative ai prohibited use policy") ||
    msg.includes("prohibited words") ||
    msg.includes("prohibited_content") ||
    (Array.isArray(details) &&
      details.some(
        (d) =>
          String(d?.reason || d?.metadata?.reason || "").toUpperCase() ===
          "PROHIBITED_CONTENT"
      ))
  ) {
    return false;
  }
  return msg.includes("user location is not supported");
}

function decisionsErrorCodes(body) {
  const codes = [];
  const push = (value) => {
    if (typeof value === "string" && value) codes.push(value.toLowerCase());
  };
  push(body?.code);
  push(body?.reason);
  push(body?.error?.code);
  push(body?.error?.reason);
  push(body?.error?.status);
  const details = body?.error?.details;
  if (Array.isArray(details)) {
    for (const detail of details) push(detail?.reason);
  }
  return codes;
}

/**
 * A Gemini Decision 1 HTTP 400 read by its body, or null to fall through to the generic rules.
 * Safety blocks -> content_policy_violation (this packet's content, not the route's health: the
 * producer splits the packet to isolate the item). Size limits -> route_input_limit.
 * Quotas -> own_tpm / own_rpd / own_rpm. A bad key -> route_unavailable (account). A model the key
 * cannot use -> route_unavailable (route). A refusal of the request's location (#2672) ->
 * upstream_capacity (route, short cooldown). Retry-after is added by the caller.
 */
export function classifyDecisions400(body) {
  const codes = decisionsErrorCodes(body);
  const msg = providerFailureMessage(body);
  // Checked before the "not supported" model rule below, which it would otherwise fall into.
  if (isGoogleLocationRefusal(400, body, { provider: "gemini" })) {
    return { failure_class: "upstream_capacity", rule_id: GOOGLE_LOCATION_RULE_ID, scope: "route" };
  }
  if (codes.some((code) => DECISIONS_SAFETY_CODES.includes(code))) {
    return { failure_class: "content_policy_violation", rule_id: "decisions-safety-block", scope: "route" };
  }
  const quota =
    codes.includes("resource_exhausted") ||
    msg.includes("quota") ||
    msg.includes("rate limit") ||
    msg.includes("per minute") ||
    msg.includes("per day");
  if (quota) {
    if (msg.includes("per day") || msg.includes("perday") || msg.includes("daily")) {
      return { failure_class: "own_rpd", rule_id: "decisions-quota-daily", scope: "route" };
    }
    if (msg.includes("token")) {
      // One request above the per-minute token quota never fits by waiting.
      if (requestExceedsTokenQuota(msg)) {
        return { failure_class: "route_input_limit", rule_id: "decisions-request-over-tpm", scope: "route" };
      }
      return { failure_class: "own_tpm", rule_id: "decisions-quota-tokens", scope: "route" };
    }
    return { failure_class: "own_rpm", rule_id: "decisions-quota-requests", scope: "route" };
  }
  if (
    isInputLimitMessage(msg) ||
    msg.includes("too many questions") ||
    (msg.includes("questions") && (msg.includes("at most") || msg.includes("maximum") || msg.includes("exceed")))
  ) {
    return { failure_class: "route_input_limit", rule_id: "decisions-input-limit", scope: "route" };
  }
  if (
    codes.includes("api_key_invalid") ||
    msg.includes("api key not valid") ||
    msg.includes("api key expired") ||
    msg.includes("invalid api key")
  ) {
    return { failure_class: "route_unavailable", rule_id: "decisions-key-invalid", scope: "account" };
  }
  if (
    msg.includes("not available") ||
    msg.includes("not found") ||
    msg.includes("not supported") ||
    msg.includes("permission") ||
    codes.includes("permission_denied") ||
    codes.includes("not_found")
  ) {
    return { failure_class: "route_unavailable", rule_id: "decisions-model-unavailable", scope: "route" };
  }
  return null;
}

export function classifyProviderFailure({
  status, body, headers, route, inputTokens = null, providerInputTokens = null, now = Date.now(),
}) {
  // Gemini's OpenAI-compatible endpoint wraps its error body in a JSON ARRAY -- `[{"error": {...}}]`
  // -- not a bare object. Every check below (`body.error`, upstreamCapacityFailure, the
  // FAILURE_SIGNATURES message extraction) assumes a bare object; against the unwrapped array,
  // `body.error` is `undefined` on the array itself, so a completely genuine Gemini 429 (a real
  // quota exhaustion, confirmed live 2026-09-13: "You exceeded your current quota... Quota
  // exceeded for metric: generate_content_free_tier_input_token_count, limit: 16000") fell
  // through to the `isAig429` heuristic and was misclassified `gateway_limit` -- which, in
  // production, incorrectly cools down every OTHER route on the same provider
  // (authorizeRetry's `gateway_limit` case fans out to every sibling route), not just the one
  // model whose own quota was actually exhausted.
  const normalizedBody = normalizeProviderBody(body);
  const normHeaders = normalizeHeaders(headers);
  const retryAfterSeconds = parseRetryAfterSeconds({ headers: normHeaders }, normalizedBody);
  body = normalizedBody;

  // 1. HTTP 402 -> payment_required
  if (status === 402) {
    return {
      failure_class: "payment_required",
      rule_id: "http-402",
      retry_after_seconds: retryAfterSeconds,
      scope: "route",
    };
  }

  // 2. Use actionable provider details before the generic 5xx fallback. These classes let the
  // coordinator try another route without adding a provider call or a durable diagnostic row.
  if (status >= 500 && status <= 599) {
    // JEV (api_shape systemone) answers an oversized request with a misleading
    // `503 {"code":"processing_failed","retryable":true}` (measured 2026-09-30, review/49 section 7).
    // Near the route's ceiling that is this job's size, which no retry can fix: fail the job so the
    // producer re-packs it smaller. Well below the ceiling it is ordinary upstream capacity.
    if (route?.api_shape === "systemone" && isSystemoneProcessingFailed(body)) {
      const ceiling = Number(route.hard_input_ceiling);
      const scaled =
        Number.isFinite(Number(inputTokens)) && Number(inputTokens) > 0
          ? scaledInputTokens(Number(inputTokens), routeInputTokenRatio(route))
          : 0;
      const oversize = Number.isFinite(ceiling) && ceiling > 0 && scaled >= SYSTEMONE_OVERSIZE_FRACTION * ceiling;
      return {
        failure_class: oversize ? "request_defect" : "upstream_capacity",
        rule_id: oversize ? "systemone-oversize-503" : "systemone-processing-503",
        retry_after_seconds: retryAfterSeconds,
        scope: "route",
      };
    }
    const msg = providerFailureMessage(body);
    if (isInputLimitMessage(msg)) {
      return {
        failure_class: "route_input_limit",
        rule_id: "provider-input-limit",
        retry_after_seconds: retryAfterSeconds,
        scope: "route",
      };
    }
    // Observed Google INTERNAL failures are availability failures, not malformed packets.
    // Gateway retries are disabled on these routes; use the bounded durable upstream budget.
    if (status === 500 && route?.provider === "gemini" &&
        /^gemma-4-/.test(String(route.upstream_model || "")) &&
        String(body?.error?.status || "").toUpperCase() === "INTERNAL" &&
        msg === "internal error encountered.") {
      return {
        failure_class: "upstream_capacity",
        rule_id: "google-gemma-internal",
        retry_after_seconds: retryAfterSeconds,
        scope: "route",
      };
    }
    // 529 is "overloaded" by definition (NVIDIA: {"message":"Service temporarily overloaded",
    // "type":"Overloaded","code":529}, 2026-11-19); it is capacity, never a server defect.
    if (status === 504 || status === 529 ||
        (status === 503 && isProviderCapacityMessage(body, msg))) {
      return {
        failure_class: "upstream_capacity",
        rule_id: status === 504 ? "http-504-timeout"
          : status === 529 ? "http-529-overloaded" : "provider-5xx-capacity",
        retry_after_seconds: retryAfterSeconds,
        scope: "route",
      };
    }
    return {
      failure_class: "server_error",
      rule_id: "http-5xx",
      retry_after_seconds: retryAfterSeconds,
      scope: "route",
    };
  }

  // 2b. Gemini Decision 1 (api_shape decisions, review/58 WP9) answers limits, key problems and
  // safety blocks all as HTTP 400. Only a safety block (or a request the endpoint rejects for its
  // own content) is this job's defect; a limit or quota is pacing, and a model or key the endpoint
  // will not serve is the route's availability -- never a per-job request_defect (the generic
  // 4xx fallback below), which would fail every queued job on a route-wide problem.
  // gateway.js reports a quota 400 from this endpoint as 429 (api_shapes normalizeStatus), so the
  // same reading applies to both statuses; a 429 it cannot read walks the signatures below.
  // 2a. Google refused the request for the location it arrived from (issue #2672): any Gemini
  // route, either API shape. Before 2b (whose "not supported" rule reads it as a withdrawn model)
  // and before the generic 4xx fallback (which failed the job as request_defect).
  if (isGoogleLocationRefusal(status, body, route)) {
    return {
      failure_class: "upstream_capacity",
      rule_id: GOOGLE_LOCATION_RULE_ID,
      retry_after_seconds: retryAfterSeconds,
      scope: "route",
    };
  }

  if ((status === 400 || status === 429) && route?.api_shape === "decisions") {
    const decision = classifyDecisions400(body);
    if (decision) return { ...decision, retry_after_seconds: retryAfterSeconds };
  }

  // 3. Provider-side capacity errors that are misreported as client errors -> upstream_capacity
  if (status === 404 && upstreamCapacityFailure(status, body)) {
    return {
      failure_class: "upstream_capacity",
      rule_id: "upstream-function-not-found",
      retry_after_seconds: retryAfterSeconds,
      scope: "route",
    };
  }
  if (status === 400 && upstreamCapacityFailure(status, body)) {
    return {
      failure_class: "upstream_capacity",
      rule_id: "upstream-400-body",
      retry_after_seconds: retryAfterSeconds,
      scope: "route",
    };
  }

  if (status === 400) {
    const msg = providerFailureMessage(body);
    const details = body?.error?.details;
    const isProhibited =
      msg.includes("generative ai prohibited use policy") ||
      msg.includes("prohibited words") ||
      msg.includes("prohibited_content") ||
      (Array.isArray(details) &&
        details.some(
          (d) =>
            String(d?.reason || d?.metadata?.reason || "").toUpperCase() ===
            "PROHIBITED_CONTENT"
        ));
    if (isProhibited) {
      return {
        failure_class: "content_policy_violation",
        rule_id:
          route?.provider === "gemini"
            ? "google-prohibited-content"
            : "content-policy-violation",
        retry_after_seconds: retryAfterSeconds,
        scope: "route",
      };
    }
  }

  // 4. Cloudflare AI Gateway rate limit or rejection
  const hasCfAigError = normHeaders.has("cf-aig-error");
  const hasProviderPayload =
    Boolean(body) &&
    typeof body === "object" &&
    ("error" in body || "message" in body || "detail" in body || "code" in body);
  const isAig429 =
    status === 429 &&
    !hasRateLimitHeader(normHeaders) &&
    !hasProviderPayload;

  if (hasCfAigError || isAig429) {
    return {
      failure_class: "gateway_limit",
      rule_id: "cf-aig",
      retry_after_seconds: retryAfterSeconds,
      scope: "provider",
    };
  }

  if ((status === 400 || status === 429) && route?.provider === "orcarouter" &&
      body?.error?.metadata?.reason === "err_free_prompt_cap") {
    return { failure_class: "free_prompt_cap", rule_id: "orcarouter-free-prompt-cap",
      retry_after_seconds: null, scope: "route" };
  }

  // 5. HTTP 429 -> walk FAILURE_SIGNATURES
  if (status === 429) {
    const msg = providerFailureMessage(body);
    const routeProvider = route?.provider || "";

    const matchContext = {
      status,
      body,
      headers: normHeaders,
      msg,
      quotaText: providerQuotaText(body),
      route,
      inputTokens,
      providerInputTokens,
      retryAfterSeconds,
      now,
    };

    for (const rule of FAILURE_SIGNATURES) {
      if (rule.provider !== null && rule.provider !== routeProvider) {
        continue;
      }
      if (rule.match(matchContext)) {
        const cap = Number(rule.retry_after_cap_seconds);
        const ruleRetryAfter = Number.isFinite(cap) && cap > 0
          ? Math.min(Number(retryAfterSeconds) > 0 ? Number(retryAfterSeconds) : cap, cap)
          : retryAfterSeconds;
        if (rule.failure_class === "own_tpm" && requestExceedsTokenQuota(msg)) {
          return {
            failure_class: "route_input_limit",
            rule_id: "size-status-request-exceeds-tpm",
            retry_after_seconds: retryAfterSeconds,
            scope: "route",
          };
        }
        return {
          failure_class: rule.failure_class,
          rule_id: rule.rule_id,
          retry_after_seconds: ruleRetryAfter,
          scope: "route",
          ...(rule.failure_class === "own_tpd" ? {
            token_quota: (() => {
              const match = msg.match(/limit:?\s*([\d.]+),\s*used:?\s*([\d.]+)/i);
              return match ? { limit: Number(match[1]), used: Number(match[2]) } : null;
            })(),
          } : {}),
        };
      }
    }

    // 6. HTTP 429 unmatched -> check route default or unmatched-429
    if (route?.upstream_429_default === "upstream_capacity") {
      return {
        failure_class: "upstream_capacity",
        rule_id: "route-default-upstream",
        retry_after_seconds: retryAfterSeconds,
        scope: "route",
      };
    }

    return {
      failure_class: "unknown_429",
      rule_id: "unmatched-429",
      retry_after_seconds: retryAfterSeconds,
      scope: "route",
    };
  }

  // 7. A "too large" status whose body actually reports a RATE limit, not a size limit.
  //
  // Groq returns HTTP 413 for a per-minute token throttle, with the limit named in the message:
  //   413 {"error":{"message":"Request too large for model `openai/gpt-oss-120b` in organization
  //        `org_...` service tier `on_demand` on tokens per minute (TPM): Limit 8..."}}
  // Confirmed live 2026-09-09 against both Groq routes: the same model accepted ~3,600 input
  // tokens seconds earlier, so this is a throughput ceiling that clears on its own, not a defect
  // in the request. Classified as request_defect it failed the job terminally -- the exact class
  // of avoidable loss this initiative exists to remove. A plain 413 with no rate-limit language
  // IS a genuine oversized request and still falls through to request_defect below.
  if (status === 413 || status === 400) {
    const rawMsg =
      body?.error?.message ||
      body?.message ||
      body?.detail ||
      (typeof body === "string" ? body : "");
    const msg = String(rawMsg || "").toLowerCase();
    if (msg) {
      if (
        msg.includes("tokens per minute") ||
        msg.includes("token per minute") ||
        msg.includes("(tpm)") ||
        msg.includes("(itpm)")
      ) {
        // "Limit L, Requested R" with R > L: ONE request larger than the whole minute quota,
        // whatever is already "Used". No amount of waiting admits it on this route, so it is a
        // size rejection (the job moves to a sibling route), not pacing. With R <= L the bucket
        // was merely full, which clears on its own.
        if (requestExceedsTokenQuota(msg)) {
          return {
            failure_class: "route_input_limit",
            rule_id: "size-status-request-exceeds-tpm",
            retry_after_seconds: retryAfterSeconds,
            scope: "route",
          };
        }
        return {
          failure_class: "own_tpm",
          rule_id: "size-status-token-rate-limit",
          retry_after_seconds: retryAfterSeconds,
          scope: "route",
        };
      }
      if (msg.includes("requests per minute") || msg.includes("(rpm)")) {
        return {
          failure_class: "own_rpm",
          rule_id: "size-status-request-rate-limit",
          retry_after_seconds: retryAfterSeconds,
          scope: "route",
        };
      }
      // A daily quota resets on the provider's own calendar day, not a minute-scale bucket --
      // own_tpm's pacing would retry every ~60s for the rest of the day for nothing. Matches the
      // existing groq-tpd rule's own_rpd classification for the same axis (CodeRabbit,
      // 2026-09-13: this branch originally lumped "tokens per day" in with the per-minute cases
      // above).
      if (
        msg.includes("requests per day") ||
        msg.includes("(rpd)") ||
        msg.includes("tokens per day") ||
        msg.includes("(tpd)")
      ) {
        return {
          failure_class: "own_rpd",
          rule_id: "size-status-daily-rate-limit",
          retry_after_seconds: retryAfterSeconds,
          scope: "route",
        };
      }
    }
  }

  // 8. HTTP 410 Gone -> route_unavailable: the provider has retired this upstream model (NVIDIA's
  //    deepseek-v4-pro-0813 and gpt-oss-120b, 2026-09-21/22). The coordinator requeues the job
  //    and stands the whole route down for hours.
  //
  //    A 404 is deliberately NOT treated the same way. On 2026-09-23 NVIDIA's Nemotron 3 Ultra
  //    backend went down and answered 404 after 17-600s waits -- directly and through OpenRouter
  //    and Kilo ("Provider returned error", provider_name "Nvidia") -- and reading that as "model
  //    retired" blocked all three routes for six hours while the model came back within the hour.
  //    A 404 from a chat-completions endpoint is far more often a transient upstream fault than a
  //    retirement, so it takes the upstream-capacity path below: requeue on the upstream budget
  //    and an escalating 15s-5min route cooldown. A truly retired model that answers 404 costs one
  //    attempt per cooldown until the jobs exhaust that budget, rather than a false six-hour stall.
  if (status === 410) {
    return {
      failure_class: "route_unavailable",
      rule_id: "http-410-model-retired",
      retry_after_seconds: retryAfterSeconds,
      scope: "route",
    };
  }
  if (status === 404) {
    return {
      failure_class: "upstream_capacity",
      rule_id: "http-404-upstream",
      retry_after_seconds: retryAfterSeconds,
      scope: "route",
    };
  }



  // 9. HTTP 401 Unauthorized or HTTP 403 Forbidden -> route_unavailable: the provider or gateway
  //    has rejected the API key or authentication token (e.g. SambaNova #2027). A credential
  //    error is never this job's fault and retrying immediately fails identically. Classifying
  //    it as route_unavailable ensures the coordinator refunds reserved capacity, stands down
  //    the affected provider/account routes for hours, and requeues the job so healthy candidate
  //    providers can drain it.
  if (status === 401) {
    return {
      failure_class: "route_unavailable",
      rule_id: "http-401-invalid-credentials",
      retry_after_seconds: retryAfterSeconds,
      scope: "account",
    };
  }
  if (status === 403) {
    return {
      failure_class: "route_unavailable",
      rule_id: "http-403-forbidden",
      retry_after_seconds: retryAfterSeconds,
      scope: "account",
    };
  }

  // Also catch explicit authentication error payloads regardless of HTTP status code.
  const rawMsg = providerFailureMessage(body);
  const errCode = String(body?.error?.code || body?.code || "").toLowerCase();
  const errType = String(body?.error?.type || body?.type || "").toLowerCase();
  if (
    errCode === "invalid_api_key" ||
    errType === "authentication_error" ||
    rawMsg.includes("incorrect api key") ||
    rawMsg.includes("invalid api key") ||
    rawMsg.includes("invalid token")
  ) {
    return {
      failure_class: "route_unavailable",
      rule_id: "auth-credential-invalid",
      retry_after_seconds: retryAfterSeconds,
      scope: "account",
    };
  }

  // 10. Any other status -> request_defect
  return {
    failure_class: "request_defect",
    rule_id: "http-4xx",
    retry_after_seconds: retryAfterSeconds,
    scope: "route",
  };
}
