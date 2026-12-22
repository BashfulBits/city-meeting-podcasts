import test from "node:test";
import assert from "node:assert/strict";
import {
  classifyProviderFailure, FAILURE_SIGNATURES, googleQuotaDiagnostics,
} from "../src/classify.js";
import { upstreamEmptyCompletion } from "../src/gateway.js";

test("classifyProviderFailure handles HTTP 402 as payment_required", () => {
  const res = classifyProviderFailure({
    status: 402,
    body: { error: "insufficient credits" },
    headers: null,
    route: { provider: "openrouter", route_id: "openrouter/free" },
  });
  assert.equal(res.failure_class, "payment_required");
  assert.equal(res.rule_id, "http-402");
  assert.equal(res.scope, "route");
});

test("classifyProviderFailure handles HTTP 5xx as server_error", () => {
  const res = classifyProviderFailure({
    status: 503,
    body: { error: "bad gateway" },
    headers: { "retry-after": "30" },
    route: { provider: "groq", route_id: "groq/llama" },
  });
  assert.equal(res.failure_class, "server_error");
  assert.equal(res.rule_id, "http-5xx");
  assert.equal(res.retry_after_seconds, 30);
  assert.equal(res.scope, "route");
});

test("classifyProviderFailure recognizes provider overload details in 503/504 responses", () => {
  const gemini = classifyProviderFailure({
    status: 503,
    body: {
      error: {
        status: "UNAVAILABLE",
        message: "This model is currently experiencing high demand.",
      },
    },
    headers: null,
    route: { provider: "gemini", route_id: "gemini/gemma" },
  });
  assert.equal(gemini.failure_class, "upstream_capacity");
  assert.equal(gemini.rule_id, "provider-5xx-capacity");

  const timeout = classifyProviderFailure({
    status: 504,
    body: "error code: 504",
    headers: null,
    route: { provider: "sambanova", route_id: "sambanova/gemma" },
  });
  assert.equal(timeout.failure_class, "upstream_capacity");
  assert.equal(timeout.rule_id, "http-504-timeout");
});

test("classifyProviderFailure recognizes an input limit in a provider 500", () => {
  const result = classifyProviderFailure({
    status: 500,
    body: { error: { message: "The input token limit was exceeded for this model." } },
    headers: null,
    route: { provider: "gemini", route_id: "gemini/gemma" },
  });
  assert.equal(result.failure_class, "route_input_limit");
  assert.equal(result.rule_id, "provider-input-limit");
});

test("classifyProviderFailure reads HTTP 529 overloaded as upstream_capacity (2026-11-19)", () => {
  // NVIDIA's MiniMax answers "Service temporarily overloaded" with 529 at every prompt size;
  // repeated calls get through, so it must retry as capacity, never terminate as server_error.
  const res = classifyProviderFailure({
    status: 529,
    body: { message: "Service temporarily overloaded", type: "Overloaded", code: 529 },
    headers: null,
    route: { provider: "nvidia", route_id: "nvidia_minimaxai_minimax_m3_1_flash" },
  });
  assert.equal(res.failure_class, "upstream_capacity");
  assert.equal(res.rule_id, "http-529-overloaded");
});

test("classifyProviderFailure handles HTTP 400 upstream capacity as upstream_capacity", () => {
  const res = classifyProviderFailure({
    status: 400,
    body: {
      error: {
        type: "server_error",
        message: "Error from provider (Console): Upstream request failed: Model is unavailable.",
      },
    },
    headers: null,
    route: { provider: "opencode", route_id: "opencode/zen" },
  });
  assert.equal(res.failure_class, "upstream_capacity");
  assert.equal(res.rule_id, "upstream-400-body");
  assert.equal(res.scope, "route");
});

test("classifyProviderFailure handles NVIDIA missing-function 404 as upstream_capacity", () => {
  const res = classifyProviderFailure({
    status: 404,
    body: {
      status: 404,
      title: "Not Found",
      detail: "Function id 'abc' version 'null': Specified function is not found",
    },
    headers: null,
    route: { provider: "nvidia", route_id: "nvidia/nemotron" },
  });
  assert.equal(res.failure_class, "upstream_capacity");
  assert.equal(res.rule_id, "upstream-function-not-found");
  assert.equal(res.scope, "route");
});

test("classifyProviderFailure handles OpenCode MissingSessionID 400 as upstream_capacity", () => {
  const res = classifyProviderFailure({
    status: 400,
    body: {
      type: "error",
      error: {
        type: "MissingSessionID",
        message: "Error from provider (Console): OpenCode's free tier can only be used in OpenCode",
      },
    },
    headers: null,
    route: { provider: "opencode", route_id: "opencode/deepseek-v4-flash-free" },
  });
  assert.equal(res.failure_class, "upstream_capacity");
  assert.equal(res.rule_id, "upstream-400-body");
  assert.equal(res.scope, "route");
});

test("classifyProviderFailure leaves bare OpenCode MissingSessionID 400 as request_defect", () => {
  const res = classifyProviderFailure({
    status: 400,
    body: {
      type: "error",
      error: {
        type: "MissingSessionID",
        message: "Missing session ID in request headers",
      },
    },
    headers: null,
    route: { provider: "opencode", route_id: "opencode/deepseek-v4-flash-free" },
  });
  assert.equal(res.failure_class, "request_defect");
  assert.equal(res.scope, "route");
});

test("classifyProviderFailure handles CF AI Gateway error as gateway_limit with provider scope", () => {
  const resWithHeader = classifyProviderFailure({
    status: 429,
    body: { message: "rate limited by gateway" },
    headers: { "cf-aig-error": "rate_limit" },
    route: { provider: "groq", route_id: "groq/llama" },
  });
  assert.equal(resWithHeader.failure_class, "gateway_limit");
  assert.equal(resWithHeader.rule_id, "cf-aig");
  assert.equal(resWithHeader.scope, "provider");

  // 429 without rate limit headers and without error object
  const resBare429 = classifyProviderFailure({
    status: 429,
    body: "Too many requests to gateway",
    headers: {},
    route: { provider: "groq", route_id: "groq/llama" },
  });
  assert.equal(resBare429.failure_class, "gateway_limit");
  assert.equal(resBare429.rule_id, "cf-aig");
  assert.equal(resBare429.scope, "provider");

  // 429 with empty provider payload field (e.g. { message: "" }) must not be classified as gateway_limit
  const resEmptyPayload = classifyProviderFailure({
    status: 429,
    body: { message: "" },
    headers: {},
    route: { provider: "groq", route_id: "groq/llama" },
  });
  assert.notEqual(resEmptyPayload.failure_class, "gateway_limit");
  assert.notEqual(resEmptyPayload.scope, "provider");
  assert.equal(resEmptyPayload.scope, "route");
});

test("classifyProviderFailure matches gemini-rpd", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        message: "Resource exhausted: quota exceeded for GenerateRequestsPerDayPerProjectPerModel",
        status: "RESOURCE_EXHAUSTED",
      },
    },
    headers: null,
    route: { provider: "gemini", route_id: "gemini/flash" },
  });
  assert.equal(res.failure_class, "own_rpd");
  assert.equal(res.rule_id, "gemini-rpd");
  assert.equal(res.scope, "route");
});

test("classifyProviderFailure reads Gemini QuotaFailure RPD details", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: [
      {
        error: {
          code: 429,
          message:
            "Quota exceeded for metric: " +
            "generativelanguage.googleapis.com/generate_content_free_tier_requests, " +
            "limit: 20, model: gemini-3.5-flash. Please retry in 30.36s.",
          status: "RESOURCE_EXHAUSTED",
          details: [
            {
              "@type": "type.googleapis.com/google.rpc.QuotaFailure",
              violations: [
                {
                  quotaMetric:
                    "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                  quotaId: "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                },
              ],
            },
            {
              "@type": "type.googleapis.com/google.rpc.RetryInfo",
              retryDelay: "30s",
            },
          ],
        },
      },
    ],
    headers: null,
    route: { provider: "gemini", route_id: "gemini/flash" },
  });
  assert.equal(res.failure_class, "own_rpd");
  assert.equal(res.rule_id, "gemini-rpd");
  assert.equal(res.retry_after_seconds, 30);
});

test("classifyProviderFailure matches gemini-tpm", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        message: "Resource exhausted: InputTokensPerMinute exceeded",
      },
    },
    headers: null,
    route: { provider: "gemini", route_id: "gemini/flash" },
  });
  assert.equal(res.failure_class, "own_tpm");
  assert.equal(res.rule_id, "gemini-tpm");
});

test("classifyProviderFailure matches gemini-rpm", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        message: "Quota exceeded: requests per minute exceeded",
      },
    },
    headers: null,
    route: { provider: "gemini", route_id: "gemini/flash" },
  });
  assert.equal(res.failure_class, "own_rpm");
  assert.equal(res.rule_id, "gemini-rpm");
});

test("classifyProviderFailure matches gemini-resource-exhausted fallback", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        status: "RESOURCE_EXHAUSTED",
        message: "Some generic exhaustion message with no known metric",
      },
    },
    headers: null,
    route: { provider: "gemini", route_id: "gemini/flash" },
  });
  assert.equal(res.failure_class, "own_rpm");
  assert.equal(res.rule_id, "gemini-resource-exhausted");
});

test("ordering test: gemini-rpd wins over gemini-resource-exhausted", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        status: "RESOURCE_EXHAUSTED",
        message: "Quota exceeded: requests per day limit reached",
      },
    },
    headers: null,
    route: { provider: "gemini", route_id: "gemini/flash" },
  });
  assert.equal(res.failure_class, "own_rpd");
  assert.equal(res.rule_id, "gemini-rpd");
});

test("classifyProviderFailure matches groq-tpd", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: "rate_limit_exceeded",
        message: "Rate limit reached for model on tokens per day (TPD): limit 500000",
      },
    },
    headers: null,
    route: { provider: "groq", route_id: "groq/llama" },
  });
  assert.equal(res.failure_class, "own_tpd");
  assert.equal(res.rule_id, "groq-tpd");
});

test("classifyProviderFailure matches groq-rate-limit", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: "rate_limit_exceeded",
        message: "Rate limit reached for model on RPM: limit 30",
      },
    },
    headers: null,
    route: { provider: "groq", route_id: "groq/llama" },
  });
  assert.equal(res.failure_class, "own_rpm");
  assert.equal(res.rule_id, "groq-rate-limit");
});

test("classifyProviderFailure matches airforce-guaranteed-response", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        message: "Queue full. Your next guaranteed response is in 45 seconds.",
      },
    },
    headers: null,
    route: { provider: "airforce", route_id: "airforce/chat" },
  });
  assert.equal(res.failure_class, "upstream_capacity");
  assert.equal(res.rule_id, "airforce-guaranteed-response");
  assert.equal(res.retry_after_seconds, 45);
});

test("classifyProviderFailure matches opencode-server-error", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        type: "server_error",
        message: "Upstream rate limited",
      },
    },
    headers: null,
    route: { provider: "opencode", route_id: "opencode/free" },
  });
  assert.equal(res.failure_class, "upstream_capacity");
  assert.equal(res.rule_id, "opencode-server-error");
});

test("classifyProviderFailure matches openrouter-upstream", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        message: "Provider returned error",
        metadata: {
          limit_source: "upstream_provider_shared_pool",
          raw: "google/gemma is temporarily rate-limited upstream",
        },
      },
    },
    headers: null,
    route: { provider: "openrouter", route_id: "openrouter/free" },
  });
  assert.equal(res.failure_class, "upstream_capacity");
  assert.equal(res.rule_id, "openrouter-upstream");
});

test("classifyProviderFailure matches openai-shaped-rate-limit", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        type: "rate_limit_exceeded",
        message: "Rate limit reached",
      },
    },
    headers: null,
    route: { provider: "mistral", route_id: "mistral/large" },
  });
  assert.equal(res.failure_class, "own_rpm");
  assert.equal(res.rule_id, "openai-shaped-rate-limit");
});

test("classifyProviderFailure matches remaining-zero-header", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: { error: { message: "Slow down" } },
    headers: { "x-ratelimit-remaining-requests": "0" },
    route: { provider: "cerebras", route_id: "cerebras/llama" },
  });
  assert.equal(res.failure_class, "own_rpm");
  assert.equal(res.rule_id, "remaining-zero-header");

  const resMinute = classifyProviderFailure({
    status: 429,
    body: { error: { message: "Slow down" } },
    headers: { "x-ratelimit-remaining-req-minute": "0" },
    route: { provider: "mistral", route_id: "mistral/devstral" },
  });
  assert.equal(resMinute.failure_class, "own_rpm");
  assert.equal(resMinute.rule_id, "remaining-zero-header");
});

test("classifyProviderFailure matches remaining-tokens-zero-header", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: { error: { message: "Slow down" } },
    headers: { "x-ratelimit-remaining-tokens": "0" },
    route: { provider: "cerebras", route_id: "cerebras/llama" },
  });
  assert.equal(res.failure_class, "own_tpm");
  assert.equal(res.rule_id, "remaining-tokens-zero-header");
});

test("classifyProviderFailure matches overloaded", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        message: "The server is currently overloaded. Please try again later.",
      },
    },
    headers: null,
    route: { provider: "nvidia", route_id: "nvidia/deepseek" },
  });
  assert.equal(res.failure_class, "upstream_capacity");
  assert.equal(res.rule_id, "overloaded");
});

test("classifyProviderFailure matches concurrency", () => {
  const res = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        message: "Too many concurrent requests on model",
      },
    },
    headers: null,
    route: { provider: "kilo", route_id: "kilo/free" },
  });
  assert.equal(res.failure_class, "upstream_capacity");
  assert.equal(res.rule_id, "concurrency");
});

test("classifyProviderFailure handles unmatched-429 and route-default-upstream", () => {
  // Unmatched without default
  const resUnmatched = classifyProviderFailure({
    status: 429,
    body: { error: { message: "Unknown limit error xyz" } },
    headers: { "retry-after": "60" },
    route: { provider: "unknown_provider", route_id: "unknown/model" },
  });
  assert.equal(resUnmatched.failure_class, "unknown_429");
  assert.equal(resUnmatched.rule_id, "unmatched-429");
  assert.equal(resUnmatched.retry_after_seconds, 60);

  // Unmatched with route-level upstream default
  const resRouteDefault = classifyProviderFailure({
    status: 429,
    body: { error: { message: "Unknown limit error xyz" } },
    headers: null,
    route: {
      provider: "unknown_provider",
      route_id: "unknown/model",
      upstream_429_default: "upstream_capacity",
    },
  });
  assert.equal(resRouteDefault.failure_class, "upstream_capacity");
  assert.equal(resRouteDefault.rule_id, "route-default-upstream");
});

test("classifyProviderFailure handles generic 4xx as request_defect", () => {
  const res = classifyProviderFailure({
    status: 422,
    body: { error: { message: "Invalid parameter: temperature" } },
    headers: null,
    route: { provider: "gemini", route_id: "gemini/unknown" },
  });
  assert.equal(res.failure_class, "request_defect");
  assert.equal(res.rule_id, "http-4xx");
  assert.equal(res.scope, "route");
});

test("a 410 for a retired model is route_unavailable", () => {
  const res = classifyProviderFailure({
    status: 410,
    body: { error: { message: "The model deepseek-ai/deepseek-v4-pro-0813 has reached its end of life" } },
    headers: null,
    route: { provider: "nvidia", route_id: "nvidia_retired" },
  });
  assert.equal(res.failure_class, "route_unavailable");
  assert.equal(res.rule_id, "http-410-model-retired");
});

test("a 404 is a transient upstream fault, never a six-hour retirement block", () => {
  // 2026-09-23: NVIDIA's Nemotron 3 Ultra backend answered 404 directly and through OpenRouter and
  // Kilo while it was down, then served normally within the hour.
  for (const [provider, body] of [
    ["nvidia", ""],
    [
      "openrouter",
      { error: { message: "Provider returned error", code: 404, metadata: { raw: "", provider_name: "Nvidia" } } },
    ],
    ["gemini", { error: { message: "Model not found" } }],
  ]) {
    const res = classifyProviderFailure({ status: 404, body, headers: null, route: { provider } });
    assert.equal(res.failure_class, "upstream_capacity", provider);
  }
});

test("FAILURE_SIGNATURES has at least 13 rules", () => {
  assert.ok(FAILURE_SIGNATURES.length >= 13);
  const ids = new Set(FAILURE_SIGNATURES.map((r) => r.rule_id));
  assert.equal(ids.size, FAILURE_SIGNATURES.length, "all rule_id values must be unique");
});

test("a zero PROVISIONED limit is billing, not pacing", () => {
  // Mistral reports an account with no allowance as a plain 429 whose message gives nothing away;
  // the only tell is `x-ratelimit-limit-req-minute: 0` -- the limit, not the remaining. Read as
  // own_rpm it bought a 60s buffer and retried forever against a route that can never serve a
  // request. Confirmed live 2026-09-09 while /v1/models still returned 200.
  const headers = new Map([
    ["x-ratelimit-limit-req-minute", "0"],
    ["x-ratelimit-remaining-req-minute", "0"],
  ]);
  const result = classifyProviderFailure({
    status: 429,
    body: { message: "Rate limit exceeded", type: "rate_limited", code: "1300" },
    headers,
    route: { provider: "mistral" },
  });
  assert.equal(result.failure_class, "payment_required");
  assert.equal(result.rule_id, "zero-provisioned-limit");
});

test("an ordinary exhausted limit is still pacing, not billing", () => {
  const headers = new Map([
    ["x-ratelimit-limit-requests", "1000"],
    ["x-ratelimit-remaining-requests", "0"],
  ]);
  const result = classifyProviderFailure({
    status: 429,
    body: { error: { message: "slow down" } },
    headers,
    route: { provider: "groq" },
  });
  assert.equal(result.failure_class, "own_rpm");
  assert.equal(result.rule_id, "remaining-zero-header");
});

test("a bare RateLimit-Limit: 0 (no x- prefix) is still read as zero-provisioned, not gateway_limit", () => {
  // Some providers emit the newer, unprefixed standard header instead of the older de facto
  // X-RateLimit-* convention. Before hasRateLimitHeader recognized it, this shape fell through to
  // the generic AI-Gateway heuristic (isAig429: no known rate-limit header + no body `error` key)
  // and was misclassified gateway_limit -- which fans out a cooldown to every sibling route on the
  // provider, not just the one whose own zero allowance was actually the problem.
  const headers = new Map([["ratelimit-limit", "0"]]);
  const result = classifyProviderFailure({
    status: 429,
    body: { message: "Rate limit exceeded" },
    headers,
    route: { provider: "mistral" },
  });
  assert.equal(result.failure_class, "payment_required");
  assert.equal(result.rule_id, "zero-provisioned-limit");
});

test("a bare 'quota exceeded' 429 from a non-gemini provider stays own_rpm, not billing", () => {
  // insufficient-budget used to match the bare phrase "quota exceeded" for any provider. Gemini's
  // own RPD/TPM messages say exactly that ("Resource exhausted: quota exceeded for
  // GenerateRequestsPerDayPerProjectPerModel"), and are correctly caught by earlier, gemini-scoped
  // rules -- but a provider-agnostic match would have routed an ordinary rate 429 from any OTHER
  // provider onto the day/week/month payment_required cooldown ladder instead of the correct
  // short-lived own_rpm backoff.
  const result = classifyProviderFailure({
    status: 429,
    body: { error: { message: "quota exceeded, please slow down" } },
    headers: null,
    route: { provider: "some-other-provider" },
  });
  assert.notEqual(result.failure_class, "payment_required");
});

test("a size-status daily token quota is own_rpd, not own_tpm", () => {
  // "tokens per day"/"(tpd)" used to be lumped into the same branch as the per-minute cases,
  // applying own_tpm's ~60s bucket-wait pacing to a quota that only resets on the provider's
  // calendar day -- matching the existing groq-tpd rule's own_rpd classification for the same
  // axis elsewhere in this file.
  const result = classifyProviderFailure({
    status: 413,
    body: { error: { message: "Request too large: exceeds tokens per day (TPD) limit" } },
    headers: null,
    route: { provider: "groq" },
  });
  assert.equal(result.failure_class, "own_rpd");
  assert.equal(result.rule_id, "size-status-daily-rate-limit");
});

test("a 2xx carrying no completion is upstream capacity, never a success", () => {
  // Airforce returns HTTP 200 with no `choices` and an error whose own code says 503. response.ok
  // is true for it, so the executor stored that error object in B2 as the job's RESULT and settled
  // the job completed -- a permanently wrong answer no retry would revisit -- while the success
  // path cleared every backoff signal, keeping a route that served nothing ranked as healthy.
  assert.equal(
    upstreamEmptyCompletion(200, {
      error: { message: "No content was returned", type: "upstream_unavailable", code: "503" },
    }),
    true
  );
  assert.equal(upstreamEmptyCompletion(200, { choices: [] }), true);
  assert.equal(upstreamEmptyCompletion(200, {}), true);
  assert.equal(upstreamEmptyCompletion(200, null), true);
  assert.equal(upstreamEmptyCompletion(429, { choices: [{ message: {} }] }), false);
  assert.equal(
    upstreamEmptyCompletion(200, { choices: [{ message: { content: "hi" } }] }),
    false
  );
});

test("gemini's array-wrapped error body is unwrapped before classification", () => {
  // Confirmed live 2026-09-13 during an endurance ceiling probe: Gemini's OpenAI-compatible
  // endpoint wraps its error body in a JSON ARRAY, not a bare object. This genuine, real quota
  // exhaustion on gemma-4-26b/31b (a per-model token quota -- nothing to do with Cloudflare's AI
  // Gateway, since the probe calls Gemini directly) was falling through every dict-shaped check
  // and landing on the isAig429 fallback as gateway_limit -- which in production incorrectly
  // cools down every OTHER Gemini route sharing the account, not just the exhausted model.
  const body = [
    {
      error: {
        code: 429,
        message:
          "You exceeded your current quota, please check your plan and billing details. " +
          "Quota exceeded for metric: generativelanguage.googleapis.com/" +
          "generate_content_free_tier_input_token_count, limit: 16000, model: gemma-4-26b\n" +
          "Please retry in 31.44s.",
        status: "RESOURCE_EXHAUSTED",
      },
    },
  ];
  const result = classifyProviderFailure({
    status: 429,
    body,
    headers: new Map(),
    route: { provider: "gemini" },
  });
  assert.equal(result.failure_class, "own_tpm");
  assert.equal(result.rule_id, "gemini-tpm");
  assert.equal(result.retry_after_seconds, 32);
});

test("gemini's input_token_count quota metric is own_tpm, not the generic resource-exhausted fallback", () => {
  const result = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        message: "Quota exceeded for metric: .../generate_content_free_tier_input_token_count, limit: 16000",
        status: "RESOURCE_EXHAUSTED",
      },
    },
    headers: new Map(),
    route: { provider: "gemini" },
  });
  assert.equal(result.failure_class, "own_tpm");
  assert.equal(result.rule_id, "gemini-tpm");
});

test("orcarouter free-tier prompt cap is request_defect when Retry-After is absent", () => {
  const result = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: "free_rate_limited",
        message: "Rate limit exceeded",
      },
    },
    headers: new Map(),
    route: { provider: "orcarouter" },
  });
  assert.equal(result.failure_class, "request_defect");
  assert.equal(result.rule_id, "orcarouter-prompt-cap");
});

test("orcarouter free-tier rate limits with Retry-After map to own_rpm and own_rpd", () => {
  const body = {
    error: {
      code: "free_rate_limited",
      message: "Rate limit exceeded",
    },
  };
  const now = Date.UTC(2026, 11, 2, 12, 0, 0);

  // Minute window (<= 120s)
  const headersRpm = new Map([["retry-after", "45"]]);
  const resRpm = classifyProviderFailure({
    status: 429,
    body,
    headers: headersRpm,
    route: { provider: "orcarouter" },
    now,
  });
  assert.equal(resRpm.failure_class, "own_rpm");
  assert.equal(resRpm.rule_id, "orcarouter-minute-window");

  // Daily window (> 120s) whose wait lands on the provider's next 00:00 UTC reset.
  const headersRpd = new Map([["retry-after", "43200"]]);
  const resRpd = classifyProviderFailure({
    status: 429,
    body,
    headers: headersRpd,
    route: { provider: "orcarouter" },
    now,
  });
  assert.equal(resRpd.failure_class, "own_rpd");
  assert.equal(resRpd.rule_id, "orcarouter-daily-window");
});

test("a long OrcaRouter Retry-After that misses the reset does not spend the shared pool", () => {
  // 2026-12-02 09:48:50 UTC: one 429 carrying a long wait was read as the daily window, so
  // `own_rpd` raised `rpd_count` to 800/800 and stood GLM, DeepSeek V4 Flash and HY3 down until
  // midnight, while OrcaRouter answered a fresh one-token request with 200 at 18:04Z.
  const now = Date.UTC(2026, 11, 2, 9, 48, 50);
  const result = classifyProviderFailure({
    status: 429,
    headers: new Map([["retry-after", "3600"]]),
    body: { error: { code: "free_rate_limited", message: "Rate limit exceeded" } },
    route: { provider: "orcarouter" },
    now,
  });
  assert.equal(result.failure_class, "own_rpm");
  assert.equal(result.rule_id, "orcarouter-unconfirmed-wait");
});

test("an OrcaRouter daily window whose message mentions a prompt is not a size refusal", () => {
  // The cap rule briefly matched any message containing "prompt", so a daily-window 429 that
  // happened to name one (a cache miss, prompt traffic) was read as this job's size: the job failed
  // terminally and the route's learned cap was narrowed. Only real size wording may match.
  const now = Date.UTC(2026, 11, 2, 12, 0, 0);
  for (const message of ["Prompt cache miss", "Rate limit exceeded for prompt traffic"]) {
    const result = classifyProviderFailure({
      status: 429,
      now,
      headers: new Map([["retry-after", "43200"]]),
      body: { error: { code: "free_rate_limited", message } },
      route: { provider: "orcarouter" },
    });
    assert.equal(result.failure_class, "own_rpd", message);
    assert.equal(result.rule_id, "orcarouter-daily-window", message);
  }
});

test("an OrcaRouter cap 429 is this job's size whatever Retry-After it carries", () => {
  const headers = new Map([["retry-after", "43200"]]);
  const now = Date.UTC(2026, 11, 2, 9, 48, 50);

  const byMessage = classifyProviderFailure({
    status: 429, headers, now,
    body: { error: { code: "free_rate_limited", message: "Prompt is too long for the free tier" } },
    route: { provider: "orcarouter" },
  });
  assert.equal(byMessage.failure_class, "request_defect");
  assert.equal(byMessage.rule_id, "orcarouter-prompt-cap-size");

  // An input at the route's known ceiling is a size refusal too, even without size language.
  const bySize = classifyProviderFailure({
    status: 429, headers, now,
    body: { error: { code: "free_rate_limited", message: "Rate limit exceeded" } },
    route: { provider: "orcarouter", prompt_cap_estimate: 100_000 },
    inputTokens: 120_000,
  });
  assert.equal(bySize.failure_class, "request_defect");
  assert.equal(bySize.rule_id, "orcarouter-prompt-cap-size");
});


test("Orca prompt caps use metadata regardless of localized text or Retry-After", () => {
  for (const status of [400, 429]) {
    const result = classifyProviderFailure({ status,
      route: { provider: "orcarouter" }, headers: { "retry-after": "30" },
      body: { error: { code: "free_rate_limited", message: "localized",
        metadata: { reason: "err_free_prompt_cap", retryable: false } } } });
    assert.equal(result.failure_class, "free_prompt_cap");
    assert.equal(result.retry_after_seconds, null);
  }
});


test("Groq TPD imports token usage from the observed quota error", () => {
  const result = classifyProviderFailure({ status: 429, route: { provider: "groq" },
    body: { error: { message: "tokens per day (TPD): Limit 200000, Used 199659, Requested 1089. " +
      "Please try again in 5m23.135999999s." } } });
  assert.equal(result.failure_class, "own_tpd");
  assert.deepEqual(result.token_quota, { limit: 200000, used: 199659 });
});

test("HTTP 401 invalid credentials classifies as route_unavailable with account scope", () => {
  const result = classifyProviderFailure({
    status: 401,
    route: { provider: "sambanova", route_id: "sambanova_gemma_4_31b_it_primary" },
    body: {
      error: {
        message: "Incorrect API key provided: b04441*****f4e2.",
        type: "authentication_error",
        code: "invalid_api_key",
      },
    },
  });
  assert.equal(result.failure_class, "route_unavailable");
  assert.equal(result.rule_id, "http-401-invalid-credentials");
  assert.equal(result.scope, "account");
});

test("HTTP 403 forbidden classifies as route_unavailable with account scope", () => {
  const result = classifyProviderFailure({
    status: 403,
    route: { provider: "gemini", route_id: "gemini_flash" },
    body: { error: { message: "Forbidden" } },
  });
  assert.equal(result.failure_class, "route_unavailable");
  assert.equal(result.rule_id, "http-403-forbidden");
  assert.equal(result.scope, "account");
});

test("explicit authentication error body classifies as route_unavailable", () => {
  const result = classifyProviderFailure({
    status: 400,
    route: { provider: "sambanova", route_id: "sambanova_gemma" },
    body: { error: { code: "invalid_api_key", message: "Invalid API key" } },
  });
  assert.equal(result.failure_class, "route_unavailable");
  assert.equal(result.rule_id, "auth-credential-invalid");
  assert.equal(result.scope, "account");
});


test("one request larger than the whole minute quota is a size rejection, not pacing", () => {
  // Groq: no "Used" figure and Requested > Limit means no amount of waiting admits this request.
  const result = classifyProviderFailure({
    status: 413,
    body: { error: { message: "Request too large for model `x` on tokens per minute (TPM): " +
      "Limit 8000, Requested 9500, please reduce your message size and try again." } },
    headers: null,
    route: { provider: "groq" },
  });
  assert.equal(result.failure_class, "route_input_limit");
  assert.equal(result.rule_id, "size-status-request-exceeds-tpm");
});

test("a request over the quota is a size rejection even when some of the bucket is used", () => {
  const result = classifyProviderFailure({
    status: 413,
    body: { error: { message: "Request too large on tokens per minute (TPM): " +
      "Limit 8000, Used 1000, Requested 9500." } },
    headers: null,
    route: { provider: "groq" },
  });
  assert.equal(result.failure_class, "route_input_limit");
});

test("a minute bucket that is merely full stays own_tpm", () => {
  const result = classifyProviderFailure({
    status: 413,
    body: { error: { message: "Request too large on tokens per minute (TPM): " +
      "Limit 8000, Used 7000, Requested 2000." } },
    headers: null,
    route: { provider: "groq" },
  });
  assert.equal(result.failure_class, "own_tpm");
});

test("Google 429 separates an impossible request from a temporarily full token window", () => {
  for (const metric of ["tokens per minute (TPM)", "input_token_count"]) {
    for (const [requested, expected] of [["17,000", "route_input_limit"], ["2,000", "own_tpm"]]) {
      const result = classifyProviderFailure({
        status: 429,
        body: { error: { status: "RESOURCE_EXHAUSTED",
          message: `Quota exceeded for ${metric}: ` +
            `Limit 16,000, Used 15,000, Requested ${requested}`,
          details: [{ "@type": "type.googleapis.com/google.rpc.RetryInfo", retryDelay: "90s" }],
        } },
        route: { provider: "gemini" },
      });
      assert.equal(result.failure_class, expected);
      assert.equal(result.retry_after_seconds, 90);
    }
  }
  const result = classifyProviderFailure({
    status: 429,
    body: { error: { message: "Quota exceeded for input_token_count, limit: 16000" } },
    route: { provider: "gemini" },
  });
  assert.equal(result.failure_class, "own_tpm", "a limit alone does not prove request size");
});

test("stray commas do not hide explicit quota numbers on size or rate statuses", () => {
  for (const status of [400, 413, 429]) {
    const result = classifyProviderFailure({ status, route: { provider: "gemini" },
      body: { error: { message: "tokens per minute limit, used 7000, " +
        "limit 8,000, requested, requested 9,500" } },
    });
    assert.equal(result.failure_class, "route_input_limit");
  }
});


const GOOGLE_INPUT_QUOTA_MESSAGE = "Quota exceeded for metric: " +
  "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count, " +
  "limit: 16000, model: gemma-4-31b Please retry in 32.154473808s.";

test("Google's limit-only TPM message does not assert a requested packet size", () => {
  const body = [{ error: { message: GOOGLE_INPUT_QUOTA_MESSAGE } }];
  const cls = classifyProviderFailure({
    status: 429, body, headers: {}, route: { provider: "gemini" },
  });
  assert.equal(cls.failure_class, "own_tpm");
  assert.equal(cls.retry_after_seconds, 33);
  const facts = googleQuotaDiagnostics(body);
  assert.equal(facts.message_limit, 16000);
  assert.equal(facts.message_requested, null);
  assert.equal(facts.message_used, null);
  assert.equal(facts.message_metric,
    "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count");
  assert.deepEqual(facts.violations, []);
});

test("quota diagnostics separate structured dimensions and message amounts", () => {
  const body = { error: {
    message: "Limit: 16,000, Requested: 17,100, Used: 2,000.", details: [
    { "@type": "type.googleapis.com/google.rpc.QuotaFailure", violations: [{
      quotaMetric: "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count",
      quotaId: "GenerateContentInputTokensPerModelPerMinute-FreeTier",
      quotaValue: "16000",
      quotaDimensions: { model: "gemma-4-31b", location: "global", project: "PRIVATE_PROJECT" },
    }] },
  ] } };
  const facts = googleQuotaDiagnostics(body);
  assert.deepEqual([facts.message_limit, facts.message_requested, facts.message_used],
    [16000, 17100, 2000]);
  assert.equal(facts.violations[0].quota_value, 16000);
  assert.equal(facts.violations[0].quota_id,
    "GenerateContentInputTokensPerModelPerMinute-FreeTier");
  assert.equal(facts.violations[0].model, "gemma-4-31b");
  assert.equal(JSON.stringify(facts).includes("PRIVATE_PROJECT"), false);
  body.error.details[0].violations[0].quotaId = "GenerateContentInputTokensPerModelPerDay-FreeTier";
  assert.equal(googleQuotaDiagnostics(body).violations[0].quota_id,
    "GenerateContentInputTokensPerModelPerDay-FreeTier");
});

test("quota diagnostic output is bounded and excludes unrestricted provider fields", () => {
  const item = {
    quotaMetric: "PRIVATE_SECRET", quotaId: "PRIVATE_SECRET", quotaValue: "Infinity",
    quotaDimensions: { model: "PRIVATE_SECRET", location: "PRIVATE_SECRET", key: "PRIVATE_SECRET" },
  };
  const body = { error: { message: "PRIVATE_SECRET", details: Array(20).fill({
    violations: Array(20).fill(item), authorization: "PRIVATE_SECRET",
  }) } };
  const facts = googleQuotaDiagnostics(body);
  assert.equal(facts.violations.length, 4);
  assert.equal(JSON.stringify(facts).includes("PRIVATE_SECRET"), false);
  assert.deepEqual(facts.violations[0], {
    metric: null, quota_id: null, quota_value: null, model: null, location: null,
  });
  for (const malformed of [null, [], "PRIVATE_SECRET", { error: { details: [null, {}] } }]) {
    assert.doesNotThrow(() => googleQuotaDiagnostics(malformed));
  }
});


test("Google Gemma INTERNAL uses durable capacity recovery without changing other 500s", () => {
  const body = [{ error: { status: "INTERNAL", message: "Internal error encountered." } }];
  const route = { provider: "gemini", upstream_model: "gemma-4-31b-it" };
  const classify = (changes = {}) => classifyProviderFailure({
    status: 500, body, headers: { "retry-after": "120" }, route, ...changes,
  });
  assert.equal(classify().failure_class, "upstream_capacity");
  assert.equal(classify().retry_after_seconds, 120);
  assert.equal(classify({ route: { ...route, provider: "nvidia" } }).failure_class, "server_error");
  assert.equal(classify({ body: { error: { message: "input token limit exceeded" } } })
    .failure_class, "route_input_limit");
});

test("gemini 429 with input_token_count exceeding limit is route_input_limit", () => {
  const route = {
    provider: "gemini",
    hard_input_ceiling: 218875,
    tpm: 225000,
    input_token_ratio: 2.15,
  };
  // input_token_estimate = 120000, scaled = 120000 * 2.15 = 258000 >= quotaLimit (250000)
  const result = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: 429,
        message:
          "Resource exhausted: quota exceeded for " +
          "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count, " +
          "limit: 250000, model: gemini-3.5-flash-lite",
        status: "RESOURCE_EXHAUSTED",
      },
    },
    headers: null,
    route,
    inputTokens: 120000,
  });
  assert.equal(result.failure_class, "route_input_limit");
  assert.equal(result.rule_id, "gemini-input-quota-oversize");
});

test("gemini 429 parses exceeded-limit form when input exceeds reported limit", () => {
  const route = {
    provider: "gemini",
    tpm: 16000,
    input_token_ratio: 1.0,
  };
  // input_token_estimate = 12000 > 10000 reported limit (even though < 16000 route TPM)
  const result = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: 429,
        message: "Resource exhausted: InputTokensPerMinute exceeded, limit: 10000",
        status: "RESOURCE_EXHAUSTED",
      },
    },
    headers: null,
    route,
    inputTokens: 12000,
  });
  assert.equal(result.failure_class, "route_input_limit");
  assert.equal(result.rule_id, "gemini-input-quota-oversize");
});

test("gemini 429 for sub-quota input with prior window usage stays own_tpm", () => {
  const route = {
    provider: "gemini",
    tpm: 10000,
    input_token_ratio: 1,
  };
  // input_token_estimate = 8000 < 10000 quota allowance
  const result = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: 429,
        message: "Resource exhausted: InputTokensPerMinute exceeded, limit: 10000",
        status: "RESOURCE_EXHAUSTED",
      },
    },
    headers: null,
    route,
    inputTokens: 8000,
  });
  assert.equal(result.failure_class, "own_tpm");
  assert.equal(result.rule_id, "gemini-tpm");
});

test("gemini 429 exactly equal to quota allowance stays own_tpm", () => {
  const route = {
    provider: "gemini",
    tpm: 16000,
    input_token_ratio: 2.0,
  };
  // input_token_estimate = 8000, scaled = 8000 * 2.0 = 16000 == quota allowance (16000)
  const result = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: 429,
        message:
          "Resource exhausted: quota exceeded for " +
          "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count, " +
          "limit: 16000, model: gemma-4-26b",
        status: "RESOURCE_EXHAUSTED",
      },
    },
    headers: null,
    route,
    inputTokens: 8000,
  });
  assert.equal(result.failure_class, "own_tpm");
  assert.equal(result.rule_id, "gemini-tpm");
});

test("gemini 429 does not confuse RPM limit with input token quota in either order", () => {
  const route = {
    provider: "gemini",
    tpm: 16000,
    input_token_ratio: 2.0,
  };
  // Scaled = 4000 * 2.0 = 8000 (> 15 RPM limit, but < 16000 TPM limit) -> must stay own_tpm

  // Order 1: InputTokensPerMinute first
  const res1 = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: 429,
        message: "InputTokensPerMinute exceeded, requests per minute limit: 15",
        status: "RESOURCE_EXHAUSTED",
      },
    },
    headers: null,
    route,
    inputTokens: 4000,
  });
  assert.equal(res1.failure_class, "own_tpm");
  assert.equal(res1.rule_id, "gemini-tpm");

  // Order 2: requests per minute limit first
  const res2 = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: 429,
        message: "requests per minute limit: 15, InputTokensPerMinute exceeded",
        status: "RESOURCE_EXHAUSTED",
      },
    },
    headers: null,
    route,
    inputTokens: 4000,
  });
  assert.equal(res2.failure_class, "own_tpm");
  assert.equal(res2.rule_id, "gemini-tpm");
});

test("gemini 429 uses reported limit across comma when larger than configured tpm", () => {
  const route = {
    provider: "gemini",
    tpm: 225000,
    input_token_ratio: 1.0,
  };
  // Scaled 240000 exceeds route TPM (225000), but fits reported limit (250000) -> own_tpm
  const result = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: 429,
        message:
          "Resource exhausted: quota exceeded for " +
          "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count, " +
          "limit: 250000, model: gemini-3.5-flash-lite",
        status: "RESOURCE_EXHAUSTED",
      },
    },
    headers: null,
    route,
    inputTokens: 240000,
  });
  assert.equal(result.failure_class, "own_tpm");
  assert.equal(result.rule_id, "gemini-tpm");
});

test("gemini 429 uses reported limit across comma when smaller than configured tpm", () => {
  const route = {
    provider: "gemini",
    tpm: 30000,
    input_token_ratio: 1.0,
  };
  // Scaled 20000 fits route TPM (30000), but exceeds reported limit (16000) -> route_input_limit
  const result = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: 429,
        message:
          "Resource exhausted: quota exceeded for " +
          "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count, " +
          "limit: 16000, model: gemma-4-26b",
        status: "RESOURCE_EXHAUSTED",
      },
    },
    headers: null,
    route,
    inputTokens: 20000,
  });
  assert.equal(result.failure_class, "route_input_limit");
  assert.equal(result.rule_id, "gemini-input-quota-oversize");
});

test("gemini 429 with input_token_count below limit stays own_tpm", () => {
  const route = {
    provider: "gemini",
    hard_input_ceiling: 218875,
    tpm: 225000,
    input_token_ratio: 2.15,
  };
  // input_token_estimate = 10000, scaled = 21500 < effectiveLimit (225000)
  const result = classifyProviderFailure({
    status: 429,
    body: {
      error: {
        code: 429,
        message:
          "Resource exhausted: quota exceeded for " +
          "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count, " +
          "limit: 250000, model: gemini-3.5-flash-lite",
        status: "RESOURCE_EXHAUSTED",
      },
    },
    headers: null,
    route,
    inputTokens: 10000,
  });
  assert.equal(result.failure_class, "own_tpm");
  assert.equal(result.rule_id, "gemini-tpm");
});

test("HTTP 400 with Generative AI Prohibited Use policy is content_policy_violation", () => {
  const result = classifyProviderFailure({
    status: 400,
    body: {
      error: {
        code: 400,
        message:
          "User location is not supported for the API use or request contains prohibited words " +
          "under Generative AI Prohibited Use policy.",
        status: "INVALID_ARGUMENT",
      },
    },
    headers: null,
    route: { provider: "gemini" },
  });
  assert.equal(result.failure_class, "content_policy_violation");
  assert.equal(result.rule_id, "google-prohibited-content");
});

test("HTTP 400 with PROHIBITED_CONTENT details is content_policy_violation", () => {
  const result = classifyProviderFailure({
    status: 400,
    body: {
      error: {
        code: 400,
        message: "Invalid argument",
        status: "INVALID_ARGUMENT",
        details: [
          {
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            reason: "PROHIBITED_CONTENT",
            domain: "googleapis.com",
          },
        ],
      },
    },
    headers: null,
    route: { provider: "gemini" },
  });
  assert.equal(result.failure_class, "content_policy_violation");
  assert.equal(result.rule_id, "google-prohibited-content");
});


test("a Gemini input quota 429 is sized by the claim's estimate, not the static ratio", () => {
  const route = { provider: "gemini", tpm: 225000, input_token_ratio: 2.15 };
  const body = {
    error: {
      status: "RESOURCE_EXHAUSTED",
      message: "Quota exceeded for metric: generativelanguage.googleapis.com/" +
        "generate_content_free_tier_input_token_count, limit: 250000, model: gemini-x",
    },
  };
  const classify = (providerInputTokens) => classifyProviderFailure({
    status: 429, body, headers: {}, route, inputTokens: 120000, providerInputTokens,
  }).failure_class;
  assert.equal(classify(null), "route_input_limit");
  assert.equal(classify(118000), "own_tpm");
  assert.equal(classify(260000), "route_input_limit");
});
