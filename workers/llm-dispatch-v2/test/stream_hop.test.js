import test from "node:test";
import assert from "node:assert/strict";
import {
  STREAM_AUTH_HEADER,
  STREAM_HOP_PATH,
  STREAM_PUT_TIMEOUT_HEADER,
  STREAM_RESULT_KEY_HEADER,
  STREAM_TARGET_HEADER,
  handleStreamHop,
  usesStreamHop,
} from "../src/stream_hop.js";
import { attemptProviderCall } from "../src/index.js";

const GATEWAY_URL =
  "https://gateway.ai.cloudflare.com/v1/acct/citypods-dispatch/custom-beatapi/chat/completions";
const RESULT_KEY = "results/job-1/lease-1.sse";
const BEARER = "hop-secret";

function hopRequest(overrides = {}) {
  const headers = new Headers({
    authorization: "Bearer upstream-key",
    "content-type": "application/json",
    [STREAM_TARGET_HEADER]: GATEWAY_URL,
    [STREAM_AUTH_HEADER]: BEARER,
    [STREAM_RESULT_KEY_HEADER]: RESULT_KEY,
    [STREAM_PUT_TIMEOUT_HEADER]: "15000",
    ...(overrides.headers || {}),
  });
  const method = overrides.method || "POST";
  return new Request(`https://stream-hop.internal${overrides.path || STREAM_HOP_PATH}`, {
    method,
    headers,
    body: method === "GET" || method === "HEAD"
      ? undefined
      : (overrides.body ?? JSON.stringify({ model: "m", messages: [], stream: true })),
  });
}

test("usesStreamHop requires binding, token, valid .sse result key, and allowlisted origin", () => {
  const env = { PLACED_EGRESS: { fetch: async () => new Response() }, BEARER_TOKEN: BEARER };
  assert.equal(usesStreamHop(env, GATEWAY_URL, RESULT_KEY), true);
  assert.equal(usesStreamHop({ ...env, STREAM_HOP_ENABLED: "0" }, GATEWAY_URL, RESULT_KEY), false);
  assert.equal(usesStreamHop({ ...env, STREAM_HOP_ENABLED: "1" }, GATEWAY_URL, RESULT_KEY), true);
  assert.equal(usesStreamHop({}, GATEWAY_URL, RESULT_KEY), false);
  assert.equal(usesStreamHop(env, GATEWAY_URL, "results/job-1/lease-1.json"), false);
  assert.equal(usesStreamHop(env, GATEWAY_URL, "../evil.sse"), false);
  assert.equal(usesStreamHop(env, "https://evil.example/v1/chat/completions", RESULT_KEY), false);
  assert.equal(usesStreamHop(env, "http://gateway.ai.cloudflare.com/v1/x", RESULT_KEY), false);
  assert.equal(
    usesStreamHop(
      { ...env, AI_GATEWAY_BASE_URL: "https://gw.custom.example/v1" },
      "https://gw.custom.example/v1/custom-beatapi/chat/completions",
      RESULT_KEY
    ),
    true
  );
});

test("handleStreamHop rejects bad auth, bad target, and bad result key", async () => {
  const env = { BEARER_TOKEN: BEARER };
  assert.equal(await handleStreamHop(new Request("https://x/other"), env), null);
  assert.equal((await handleStreamHop(hopRequest({ headers: { [STREAM_AUTH_HEADER]: "bad" } }), env)).status, 404);
  assert.equal((await handleStreamHop(hopRequest({ method: "GET" }), env)).status, 404);
  assert.equal(
    (await handleStreamHop(hopRequest({ headers: { [STREAM_TARGET_HEADER]: "https://evil.example" } }), env)).status,
    400
  );
  assert.equal(
    (await handleStreamHop(hopRequest({ headers: { [STREAM_RESULT_KEY_HEADER]: "payloads/a.json" } }), env)).status,
    400
  );
});

test("handleStreamHop stores raw SSE in B2 and returns compact tail summary", async () => {
  const rawSse =
    'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n' +
    'data: {"id":"c1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n' +
    'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":3,"completion_tokens":7}}\n\n' +
    "data: [DONE]\n\n";
  const uploads = [];
  const fetchImpl = async (_url, init) => {
    assert.equal(init.headers.get(STREAM_AUTH_HEADER), null);
    assert.equal(init.headers.get(STREAM_TARGET_HEADER), null);
    return new Response(rawSse, {
      status: 200,
      headers: { "content-type": "text/event-stream", "cf-aig-log-id": "log-42" },
    });
  };
  const b2Factory = () => ({
    putBytes: async (key, bytes, contentType, opts) => {
      uploads.push({ key, text: new TextDecoder().decode(bytes), contentType, opts });
    },
  });

  const resp = await handleStreamHop(hopRequest(), { BEARER_TOKEN: BEARER }, { fetchImpl, b2Factory });
  assert.equal(resp.status, 200);
  const json = await resp.json();
  assert.equal(json.ok, true);
  assert.equal(json.rawStreamStored, true);
  assert.equal(json.isStreamTail, true);
  assert.equal(json.correlationId, "log-42");
  assert.equal(json.body.choices[0].finish_reason, "stop");
  assert.deepEqual(json.body.usage, { prompt_tokens: 3, completion_tokens: 7 });
  assert.equal(uploads.length, 1);
  assert.equal(uploads[0].key, RESULT_KEY);
  assert.equal(uploads[0].text, rawSse);
  assert.equal(uploads[0].contentType, "text/event-stream; charset=utf-8");
  assert.equal(uploads[0].opts.timeoutMs, 15000);
});

test("handleStreamHop skips B2 PUT for length, content_filter, error frames, and 429s", async () => {
  let puts = 0;
  const b2Factory = () => ({ putBytes: async () => { puts += 1; } });

  for (const raw of [
    'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\ndata: [DONE]\n\n',
    'data: {"choices":[{"delta":{},"finish_reason":"content_filter"}]}\n\ndata: [DONE]\n\n',
    'data: {"error":{"message":"boom","code":500}}\n\n',
  ]) {
    const resp = await handleStreamHop(
      hopRequest(),
      { BEARER_TOKEN: BEARER },
      {
        fetchImpl: async () =>
          new Response(raw, { status: 200, headers: { "content-type": "text/event-stream" } }),
        b2Factory,
      }
    );
    const data = await resp.json();
    assert.equal(data.rawStreamStored, false);
    assert.equal(data.isStreamTail, true);
  }

  const rateLimited = await handleStreamHop(
    hopRequest(),
    { BEARER_TOKEN: BEARER },
    {
      fetchImpl: async () =>
        new Response(JSON.stringify({ error: { message: "slow down" } }), {
          status: 429,
          headers: { "content-type": "application/json", "retry-after": "60" },
        }),
      b2Factory,
    }
  );
  const rlData = await rateLimited.json();
  assert.equal(rlData.status, 429);
  assert.equal(rlData.ok, false);
  assert.equal(rlData.headers["retry-after"], "60");
  assert.equal(rlData.rawStreamStored, false);
  assert.equal(puts, 0);
});

test("attemptProviderCall delegates streamed calls to the hop and handles b2_write_failed", async () => {
  const limits = {
    providers: {
      beatapi: {
        api_base: "https://api.beatapi.io/v1",
        chat_path: "/chat/completions",
        ai_gateway_slug: "custom-beatapi",
        ai_gateway_chat_path: "/chat/completions",
        stream_response: true,
        accounts: [{ id: "primary", api_key_env: "BEAT_KEY" }],
      },
    },
  };
  const route = {
    route_id: "beat_glm",
    provider: "beatapi",
    upstream_model: "glm-5.3-flash-free",
    account_id: "primary",
    stream_response: true,
  };
  const now = Date.now();
  const baseJob = {
    id: "job-1",
    lease_token: "lease-1",
    lease_expires_at: now + 120_000,
    input_token_estimate: 10,
    reserved_output_tokens: 100,
    payload: {
      messages: [{ role: "user", content: "hi" }],
      structured_output: { name: "Out", schema: { type: "object" } },
    },
  };
  const neverB2 = {
    putBytes: async () => { throw new Error("cron worker must not PUT"); },
    putJson: async () => { throw new Error("cron worker must not PUT"); },
  };
  const envOk = {
    BEAT_KEY: "k",
    CLOUDFLARE_ACCOUNT_ID: "acct",
    AI_GATEWAY_ID: "citypods-dispatch",
    BEARER_TOKEN: BEARER,
    PLACED_EGRESS: {
      fetch: async (reqUrl, init) => {
        assert.equal(new URL(reqUrl).pathname, STREAM_HOP_PATH);
        return handleStreamHop(
          new Request(reqUrl, init),
          { BEARER_TOKEN: BEARER },
          {
            fetchImpl: async () =>
              new Response(
                'data: {"id":"c1","choices":[{"index":0,"delta":{"content":""},"finish_reason":"stop"}]}\n\n' +
                'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":9,"completion_tokens":12}}\n\n' +
                "data: [DONE]\n\n",
                { status: 200, headers: { "content-type": "text/event-stream", "cf-aig-log-id": "cid-1" } }
              ),
            b2Factory: () => ({ putBytes: async () => {} }),
          }
        );
      },
    },
  };

  const ok = await attemptProviderCall({
    env: envOk,
    b2: neverB2,
    route,
    dispatchLimits: limits,
    job: baseJob,
    attemptId: "att-1",
    idempotencyKey: null,
    maxResponseMs: 30_000,
  });
  assert.equal(ok.result.outcome, "success");
  assert.equal(ok.result.result_key, RESULT_KEY);
  assert.equal(ok.result.observed_input_tokens, 9);
  assert.equal(ok.result.observed_output_tokens, 12);
  assert.equal(ok.result.gateway_correlation_id, "cid-1");

  const envFail = {
    ...envOk,
    PLACED_EGRESS: {
      fetch: async (reqUrl, init) =>
        handleStreamHop(
          new Request(reqUrl, init),
          { BEARER_TOKEN: BEARER },
          {
            fetchImpl: async () =>
              new Response(
                'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"x"},"finish_reason":"stop"}]}\n\n' +
                'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":4,"completion_tokens":8}}\n\n' +
                "data: [DONE]\n\n",
                { status: 200, headers: { "content-type": "text/event-stream", "cf-aig-log-id": "cid-2" } }
              ),
            b2Factory: () => ({ putBytes: async () => { throw new Error("b2 down"); } }),
          }
        ),
    },
  };
  const failed = await attemptProviderCall({
    env: envFail,
    b2: neverB2,
    route,
    dispatchLimits: limits,
    job: baseJob,
    attemptId: "att-2",
    idempotencyKey: null,
    maxResponseMs: 30_000,
  });
  assert.equal(failed.result.outcome, "retryable_error");
  assert.equal(failed.result.failure_class, "server_error");
  assert.equal(failed.result.observed_input_tokens, 4);
  assert.equal(failed.result.observed_output_tokens, 8);
  assert.equal(failed.result.gateway_correlation_id, "cid-2");
});
