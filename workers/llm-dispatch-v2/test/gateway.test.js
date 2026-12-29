import { readFileSync } from "node:fs";
import test from "node:test";
import assert from "node:assert/strict";
import {
  callAiGateway,
  parseErrorMessageRetryAfter,
  parseRetryAfterSeconds,
  resolveProviderCredentials,
  upstreamCapacityFailure,
  upstreamRequestForRoute,
} from "../src/gateway.js";

const DISPATCH_LIMITS = {
  providers: {
    gemini: {
      api_base: "https://generativelanguage.googleapis.com/v1beta/openai",
      ai_gateway_slug: "google-ai-studio",
      ai_gateway_chat_path: "/v1beta/openai/chat/completions",
      chat_path: "/chat/completions",
      ai_gateway_max_attempts: 1,
      accounts: [{ id: "project_primary", api_key_env: "GEMINI_API_KEY" }],
    },
  },
};

const ROUTE = {
  route_id: "gemini_flash_primary",
  provider: "gemini",
  upstream_model: "gemini-flash",
  account_id: "project_primary",
};

test("resolveProviderCredentials routes through AI Gateway when AI_GATEWAY_ID + CLOUDFLARE_ACCOUNT_ID are set", () => {
  // Matches production wrangler.jsonc: AI_GATEWAY_ID is a plain var, CLOUDFLARE_ACCOUNT_ID a
  // secret -- both required together to build the gateway URL (see gateway.js).
  const env = {
    GEMINI_API_KEY: "test-key",
    CLOUDFLARE_ACCOUNT_ID: "acct123",
    AI_GATEWAY_ID: "citypods-dispatch",
  };
  const creds = resolveProviderCredentials(env, ROUTE, DISPATCH_LIMITS);
  assert.equal(creds.usesGateway, true);
  assert.equal(creds.aiGatewayMaxAttempts, 1);
  assert.equal(
    creds.url,
    "https://gateway.ai.cloudflare.com/v1/acct123/citypods-dispatch/google-ai-studio/v1beta/openai/chat/completions"
  );
});

test("a route that declares no gateway attempts gets exactly one", () => {
  const { ai_gateway_max_attempts: _unset, ...gemini } = DISPATCH_LIMITS.providers.gemini;
  const env = { GEMINI_API_KEY: "k", CLOUDFLARE_ACCOUNT_ID: "a", AI_GATEWAY_ID: "g" };
  const creds = resolveProviderCredentials(env, ROUTE, { providers: { gemini } });
  assert.equal(creds.aiGatewayMaxAttempts, 1);
  const raised = resolveProviderCredentials(
    env, { ...ROUTE, ai_gateway_max_attempts: 2 }, { providers: { gemini } });
  assert.equal(raised.aiGatewayMaxAttempts, 2);
});

test("resolveProviderCredentials falls back to calling the provider directly when AI_GATEWAY_ID is missing", () => {
  // Regression for the 2026-08 incident: this deployment ran for days with no AI_GATEWAY_ID
  // configured (neither as a var nor a secret) and every call silently went straight to the
  // provider -- no error, no log line, nothing in the AI Gateway dashboard. This must stay a
  // deliberate, visible fallback the test suite pins, not something that can regress unnoticed.
  const env = {
    GEMINI_API_KEY: "test-key",
    CLOUDFLARE_ACCOUNT_ID: "acct123",
    // AI_GATEWAY_ID intentionally omitted.
  };
  const creds = resolveProviderCredentials(env, ROUTE, DISPATCH_LIMITS);
  assert.equal(creds.usesGateway, false);
  assert.equal(creds.url, "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions");
});

test("resolveProviderCredentials prefers an explicit AI_GATEWAY_BASE_URL over AI_GATEWAY_ID", () => {
  const env = {
    GEMINI_API_KEY: "test-key",
    AI_GATEWAY_BASE_URL: "https://gateway.example.com/v1/acct/gw",
    AI_GATEWAY_ID: "citypods-dispatch",
    CLOUDFLARE_ACCOUNT_ID: "acct123",
  };
  const creds = resolveProviderCredentials(env, ROUTE, DISPATCH_LIMITS);
  assert.equal(creds.usesGateway, true);
  assert.equal(
    creds.url,
    "https://gateway.example.com/v1/acct/gw/google-ai-studio/v1beta/openai/chat/completions"
  );
});

test("upstreamRequestForRoute strips policy-only fields instead of spreading the stored payload", () => {
  // Regression for the 2026-08-26 incident: citypods/compute/llm.py's enqueue_batch() stored a
  // payload carrying policy/router-only fields alongside model/messages (fixed there separately),
  // and this function's old blind `...payload` spread forwarded them straight to the provider --
  // Mistral and Groq both rejected the request outright as a result. This must stay an allowlist
  // so a bad stored payload (already in B2 from before that fix, or any future one) can only ever
  // produce a silently-dropped extra key, never a live 100%-failure incident again.
  const payload = {
    model: "gemini/gemini-flash-lite", // the logical name -- must be overridden by route below
    messages: [{ role: "user", content: "hi" }],
    stream: true, // must always be forced to false regardless of what the stored payload says
    allow_paid: true,
    allow_batch: true,
    submit_next: false,
    timeout_class: "long",
    allowed_models: ["gemini/gemini-flash-lite"],
    input_tokens_estimate: 500,
    output_token_budget: 1024,
    deadline_at: "2026-08-26T00:00:00Z",
  };
  const request = upstreamRequestForRoute(payload, ROUTE);
  assert.deepEqual(request, {
    model: "gemini-flash", // ROUTE.upstream_model, not the payload's logical model
    messages: payload.messages,
    stream: false,
  });
});

test("upstreamRequestForRoute forwards only recognized provider-tuning fields", () => {
  const payload = {
    messages: [{ role: "user", content: "hi" }],
    temperature: 0.2,
    top_p: 0.9,
    max_tokens: 512,
    tools: [{ type: "function", function: { name: "noop" } }],
    tool_choice: "auto",
    response_format: { type: "json_object" },
    // Not a recognized field -- must be dropped, same as any policy field would be.
    some_unrecognized_field: "should not appear",
  };
  const request = upstreamRequestForRoute(payload, ROUTE);
  assert.deepEqual(request, {
    model: "gemini-flash",
    messages: payload.messages,
    stream: false,
    temperature: 0.2,
    top_p: 0.9,
    max_tokens: 512,
    tools: payload.tools,
    tool_choice: "auto",
    response_format: payload.response_format,
  });
});

test("upstreamCapacityFailure recognises a 400 whose body blames the provider's upstream", () => {
  // The exact payload OpenCode Zen returned on 2026-08-30 while still listing the model as
  // available. Both signals in it are load-bearing and asserted separately below.
  const observed = {
    error: {
      type: "server_error",
      message: "Error from provider (Console): Upstream request failed: Model is unavailable.",
    },
  };
  assert.equal(upstreamCapacityFailure(400, observed), true);

  // type alone is enough...
  assert.equal(
    upstreamCapacityFailure(400, { error: { type: "server_error", message: "" } }),
    true
  );
  // ...and OpenCode's MissingSessionID type is recognized as upstream capacity failure
  assert.equal(
    upstreamCapacityFailure(400, {
      error: {
        type: "MissingSessionID",
        message: "Error from provider (Console): OpenCode's free tier can only be used in OpenCode",
      },
    }),
    true
  );
  // ...and so is the message alone, for providers that do not set a machine-readable type.
  assert.equal(
    upstreamCapacityFailure(400, { error: { type: "", message: "Upstream request failed" } }),
    true
  );
  assert.equal(upstreamCapacityFailure(400, { error: { message: "No capacity available" } }), true);
});

test("upstreamCapacityFailure leaves genuine request defects terminal", () => {
  // The rule must stay narrow, or a schema bug becomes an infinite retry against a healthy route.
  assert.equal(
    upstreamCapacityFailure(400, { error: { type: "invalid_request_error", message: "unknown field 'foo'" } }),
    false
  );
  assert.equal(
    upstreamCapacityFailure(400, {
      error: { type: "MissingSessionID", message: "Missing session ID" },
    }),
    false,
    "bare MissingSessionID validation error must stay terminal"
  );
  assert.equal(upstreamCapacityFailure(400, { error: { message: "messages: field required" } }), false);
  assert.equal(upstreamCapacityFailure(400, {}), false, "no error object at all");
  assert.equal(upstreamCapacityFailure(400, null), false);
  assert.equal(upstreamCapacityFailure(400, { error: "a bare string" }), false);
});

test("upstreamCapacityFailure recognizes NVIDIA's provider-side missing-function 404", () => {
  const nvidia = {
    status: 404,
    title: "Not Found",
    detail: "Function id 'abc' version 'null': Specified function is not found",
  };
  assert.equal(upstreamCapacityFailure(404, nvidia), true);
  assert.equal(
    upstreamCapacityFailure(404, {
      error: {
        message: "Provider returned error",
        metadata: { raw: JSON.stringify(nvidia) },
      },
    }),
    true,
  );
});

test("upstreamCapacityFailure leaves ordinary 4xx terminal", () => {
  // 401/403/404/422 really do blame the request, and a provider echoing "server_error" in one of
  // them must not win the job an unbounded retry loop.
  const body = { error: { type: "server_error", message: "Upstream request failed" } };
  for (const status of [401, 403, 409, 422, 429]) {
    assert.equal(upstreamCapacityFailure(status, body), false, `status ${status} must stay terminal`);
  }
  assert.equal(upstreamCapacityFailure(404, { error: { message: "Model not found" } }), false);
});

test("parseRetryAfterSeconds parses integer and HTTP date headers", () => {
  assert.equal(parseRetryAfterSeconds(null), null);
  assert.equal(parseRetryAfterSeconds({ headers: new Headers() }), null);

  const numHeaders = new Headers({ "retry-after": "42" });
  assert.equal(parseRetryAfterSeconds({ headers: numHeaders }), 42);

  const resetReqHeaders = new Headers({ "x-ratelimit-reset-requests": "15" });
  assert.equal(parseRetryAfterSeconds({ headers: resetReqHeaders }), 15);

  const futureDate = new Date(Date.now() + 30_000).toUTCString();
  const dateHeaders = new Headers({ "retry-after": futureDate });
  const parsedSec = parseRetryAfterSeconds({ headers: dateHeaders });
  assert.ok(parsedSec >= 25 && parsedSec <= 35);
});

test("parseRetryAfterSeconds parses duration strings like 7.66s and 2m59.56s", () => {
  const groqSeconds = new Headers({ "x-ratelimit-reset-tokens": "7.66s" });
  assert.equal(parseRetryAfterSeconds({ headers: groqSeconds }), 8);

  const groqMinutes = new Headers({ "x-ratelimit-reset-requests": "2m59.56s" });
  assert.equal(parseRetryAfterSeconds({ headers: groqMinutes }), 180);

  const groqMs = new Headers({ "retry-after": "500ms" });
  assert.equal(parseRetryAfterSeconds({ headers: groqMs }), 1);

  const groqHours = new Headers({ "retry-after": "1h2m3s" });
  assert.equal(parseRetryAfterSeconds({ headers: groqHours }), 3723);
});

test("parseRetryAfterSeconds parses Airforce rate limit error message payload", () => {
  const airforceBody = {
    error: {
      message:
        "Global rate limit exceeded (1 requests per second). Try again in 1.0 seconds. Your next guaranteed response is in 119 seconds. Or upgrade at api.airforce - discord.gg/airforce",
      type: "rate_limit_exceeded",
      param: null,
      code: "429",
    },
  };
  assert.equal(parseRetryAfterSeconds({ headers: new Headers() }, airforceBody), 119);
  assert.equal(
    parseErrorMessageRetryAfter(airforceBody.error.message),
    119
  );
});

test("parseErrorMessageRetryAfter parses various provider rate limit messages", () => {
  assert.equal(
    parseErrorMessageRetryAfter("Rate limit reached. Please try again in 20s."),
    20
  );
  assert.equal(
    parseErrorMessageRetryAfter("Rate limit reached. Please try again in 2m30s."),
    150
  );
  assert.equal(
    parseErrorMessageRetryAfter("Rate limit exceeded. Please wait 15 seconds before retrying."),
    15
  );
  assert.equal(
    parseErrorMessageRetryAfter("Too many requests, retry after 45 seconds"),
    45
  );
  assert.equal(
    parseErrorMessageRetryAfter("Your next guaranteed response is in 119 seconds"),
    119
  );
  assert.equal(
    parseErrorMessageRetryAfter("Rate limit exceeded (1 request(s) per minute). Try again in 0 seconds."),
    0
  );
  assert.equal(
    parseRetryAfterSeconds({ headers: new Headers() }, {
      error: {
        code: "rate_limit_exceeded",
        limit: 1,
        message: "Rate limit exceeded (1 request(s) per minute). Try again in 0 seconds. Higher limits at https://api.airforce/dashboard or discord.gg/airforce",
        plan_rpm: 1,
        retry_after_seconds: 0,
        type: "rate_limit_error",
      },
    }),
    null
  );
  assert.equal(parseErrorMessageRetryAfter("Non-rate limit error"), null);
  assert.equal(parseErrorMessageRetryAfter(""), null);
  assert.equal(parseErrorMessageRetryAfter(null), null);
});

test("parseRetryAfterSeconds parses direct retry_after_seconds property", () => {
  assert.equal(
    parseRetryAfterSeconds({ headers: new Headers() }, { error: { retry_after_seconds: 45 } }),
    45
  );
  assert.equal(
    parseRetryAfterSeconds({ headers: new Headers() }, { retry_after_seconds: 30 }),
    30
  );
});

test("parseRetryAfterSeconds parses Google's structured RetryInfo delay", () => {
  assert.equal(
    parseRetryAfterSeconds(
      { headers: new Headers() },
      {
        error: {
          details: [
            {
              "@type": "type.googleapis.com/google.rpc.RetryInfo",
              retryDelay: "3.2s",
            },
          ],
        },
      }
    ),
    4
  );
});

test("callAiGateway includes response.headers in its return value", async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: {
          "x-ratelimit-limit-req-minute": "0",
          "x-ratelimit-remaining-req-minute": "0",
        },
      });

    const res = await callAiGateway({
      env: { GEMINI_API_KEY: "test-key" },
      route: ROUTE,
      payload: { messages: [{ role: "user", content: "hi" }] },
      dispatchLimits: DISPATCH_LIMITS,
    });

    assert.ok(res.headers);
    assert.equal(res.headers.get("x-ratelimit-limit-req-minute"), "0");
    assert.equal(res.headers.get("x-ratelimit-remaining-req-minute"), "0");
  } finally {
    globalThis.fetch = originalFetch;
  }
});


test("compiled Google Gemma31B routes send exactly one Gateway attempt", async () => {
  const catalog = JSON.parse(readFileSync(new URL("../src/dispatch_limits.json", import.meta.url)));
  const originalFetch = globalThis.fetch;
  try {
    const sent = [];
    globalThis.fetch = async (url, init) => {
      sent.push({ url, headers: init.headers });
      return new Response(JSON.stringify({ choices: [] }), { status: 200 });
    };
    for (const routeId of ["gemma_4_31b_primary", "gemma_4_31b_secondary"]) {
      await callAiGateway({
        env: { GEMINI_API_KEY: "primary", GEMINI_API_KEY_SECONDARY: "secondary",
          CLOUDFLARE_ACCOUNT_ID: "account", AI_GATEWAY_ID: "citypods-dispatch" },
        route: catalog.routes_by_id[routeId],
        payload: { messages: [{ role: "user", content: "hi" }] },
        dispatchLimits: catalog,
        metadata: { job_id: "job-1", purpose: "judge:sibling", attempt: 2 },
      });
    }
    assert.equal(sent.length, 2);
    for (const request of sent) {
      assert.match(request.url, /google-ai-studio/);
      assert.equal(request.headers["cf-aig-max-attempts"], "1");
      assert.deepEqual(JSON.parse(request.headers["cf-aig-metadata"]),
        { job_id: "job-1", purpose: "judge:sibling", attempt: 2 });
    }
    assert.equal(sent[0].headers.authorization, "Bearer primary");
    assert.equal(sent[1].headers.authorization, "Bearer secondary");
  } finally {
    globalThis.fetch = originalFetch;
  }
});
