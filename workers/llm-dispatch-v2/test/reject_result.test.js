import test from "node:test";
import assert from "node:assert/strict";
import { LLMSchedulerDO, attemptProviderCall, handleRequest } from "../src/index.js";
import { validateRejectResultRequest } from "../src/protocol.js";
import { createMockSqlStorage, withTestReservations } from "./helpers.js";

const LIMITS = {
  model_aliases: {},
  model_routes_map: { "beatapi/glm-5.3-flash": ["beat-glm", "beat-glm-2"] },
  routes_by_id: {
    "beat-glm": {
      route_id: "beat-glm",
      model: "beatapi/glm-5.3-flash",
      provider: "beatapi",
      upstream_model: "glm-5.3-flash-free",
      account_id: "primary",
      rpm: 1,
      rpd: 100,
      tpm: 100000,
      free: true,
      input_context_limit: 128000,
      output_context_limit: 65536,
      stream_response: true,
    },
    "beat-glm-2": {
      route_id: "beat-glm-2",
      model: "beatapi/glm-5.3-flash",
      provider: "beatapi",
      upstream_model: "glm-5.3-flash-free",
      account_id: "primary",
      rpm: 1,
      rpd: 100,
      tpm: 100000,
      free: true,
      input_context_limit: 128000,
      output_context_limit: 65536,
      stream_response: true,
    },
  },
  providers: {
    beatapi: {
      api_base: "https://api.beatapi.io/v1",
      chat_path: "/chat/completions",
      stream_response: true,
      accounts: [{ id: "primary", api_key_env: "BEAT_KEY" }],
    },
  },
};

function makeCoordinator(envOverrides = {}) {
  const { sql, storage } = createMockSqlStorage();
  const env = withTestReservations({
    DISPATCH_LIMITS_OVERRIDE: LIMITS,
    MAX_UPSTREAM_CAPACITY_RETRIES: "2",
    ...envOverrides,
  });
  return { coordinator: new LLMSchedulerDO({ storage }, env), sql };
}

test("validateRejectResultRequest enforces job id, result_key, and failure_class", () => {
  assert.equal(validateRejectResultRequest(null).valid, false);
  assert.equal(validateRejectResultRequest({ id: "", result_key: "r", failure_class: "structured_output_empty" }).valid, false);
  assert.equal(validateRejectResultRequest({ id: "j1", result_key: " ", failure_class: "structured_output_empty" }).valid, false);
  assert.equal(validateRejectResultRequest({ id: "j1", result_key: "r", failure_class: "server_error" }).valid, false);
  assert.equal(validateRejectResultRequest({ id: "j1", result_key: "results/j1/l1.sse", failure_class: "structured_output_empty" }).valid, true);
  assert.equal(validateRejectResultRequest({ id: "j1", result_key: "results/j1/l1.sse", failure_class: "structured_output_invalid" }).valid, true);
});

test("rejectResult requeues only matching completed rows, counts failure, and cools route", async () => {
  const { coordinator, sql } = makeCoordinator();
  const now = Date.now();
  await coordinator.enqueueBatch([
    {
      id: "j1",
      idempotency_key: "rej-1",
      request_digest: "d1",
      policy_json: JSON.stringify({ allowed_models: ["beatapi/glm-5.3-flash"] }),
      prompt_family: "test",
      input_token_estimate: 100,
      max_output_token_estimate: 100,
      payload_key: "payloads/j1/request.json",
    },
  ]);
  const jobId = sql.exec("SELECT id FROM jobs WHERE idempotency_key='rej-1'")[0].id;
  sql.exec(
    "UPDATE jobs SET state='completed', result_key='results/j1/tok.sse', lease_route_id='beat-glm', attempts=1, updated_at=? WHERE id=?",
    now,
    jobId
  );

  // Unknown job and stale result_key are ignored without touching state or route failures.
  assert.deepEqual(
    await coordinator.rejectResult({
      id: "missing",
      result_key: "results/x/tok.sse",
      failure_class: "structured_output_empty",
    }),
    { status: "ignored", reason: "not_found" }
  );
  assert.deepEqual(
    await coordinator.rejectResult({
      id: jobId,
      result_key: "results/j1/other.sse",
      failure_class: "structured_output_empty",
    }),
    { status: "ignored", reason: "stale" }
  );

  const requeued = await coordinator.rejectResult({
    id: jobId,
    result_key: "results/j1/tok.sse",
    failure_class: "structured_output_empty",
  });
  assert.deepEqual(requeued, {
    status: "requeued",
    id: jobId,
    failure_class: "structured_output_empty",
  });

  const jobRow = sql.exec("SELECT state, result_key, payload_key, transient_retry_count, lease_route_id FROM jobs WHERE id=?", jobId)[0];
  assert.equal(jobRow.state, "queued");
  assert.equal(jobRow.result_key, null);
  assert.equal(jobRow.payload_key, "payloads/j1/request.json");
  assert.equal(jobRow.transient_retry_count, 1);
  assert.equal(jobRow.lease_route_id, null);

  const routeRow = sql.exec("SELECT upstream_capacity_streak, blocked_until, last_failure_class FROM routes WHERE route_id='beat-glm'")[0];
  assert.equal(routeRow.upstream_capacity_streak, 1);
  assert.ok(routeRow.blocked_until > now);
  assert.equal(routeRow.last_failure_class, "structured_output_empty");

  const failRow = sql.exec("SELECT count, last_status FROM route_failures WHERE route_id='beat-glm' AND failure_class='structured_output_empty'")[0];
  assert.equal(failRow.count, 1);
  assert.equal(failRow.last_status, 200);

  // Re-submitting after requeue is ignored (idempotent).
  assert.deepEqual(
    await coordinator.rejectResult({
      id: jobId,
      result_key: "results/j1/tok.sse",
      failure_class: "structured_output_empty",
    }),
    { status: "ignored", reason: "stale" }
  );

    // A rejection from the last route left fails the job for splitting.
  sql.exec(
    "UPDATE jobs SET state='completed', result_key='results/j1/tok2.sse', lease_route_id='beat-glm-2' WHERE id=?",
    jobId
  );
  const failed = await coordinator.rejectResult({
    id: jobId,
    result_key: "results/j1/tok2.sse",
    failure_class: "structured_output_invalid",
  });
  assert.deepEqual(failed, {
    status: "failed",
    id: jobId,
    failure_class: "structured_output_invalid",
    terminal_reason: "split_required",
  });
  const finalRow = sql.exec("SELECT state, result_key, terminal_reason FROM jobs WHERE id=?", jobId)[0];
  assert.equal(finalRow.state, "failed");
  assert.equal(finalRow.result_key, null);
  assert.equal(finalRow.terminal_reason, "split_required");
});

test("POST /v2/jobs:reject-result validates request and delegates to coordinator", async () => {
  const seen = [];
  const env = {
    BEARER_TOKEN: "secret",
    LLM_SCHEDULER: {
      rejectResult: async (payload) => {
        seen.push(payload);
        return { status: "requeued", id: payload.id, failure_class: payload.failure_class };
      },
    },
  };
  const post = (body) =>
    handleRequest(
      new Request("https://worker/v2/jobs:reject-result", {
        method: "POST",
        headers: { authorization: "Bearer secret", "content-type": "application/json" },
        body: JSON.stringify(body),
      }),
      env
    );

  assert.equal((await post({ id: "j1" })).status, 400);
  assert.equal(seen.length, 0);

  const ok = await post({
    id: "j1",
    result_key: "results/j1/lease.sse",
    failure_class: "structured_output_invalid",
  });
  assert.equal(ok.status, 200);
  assert.deepEqual(await ok.json(), {
    status: "requeued",
    id: "j1",
    failure_class: "structured_output_invalid",
  });
  assert.deepEqual(seen, [
    {
      id: "j1",
      result_key: "results/j1/lease.sse",
      failure_class: "structured_output_invalid",
    },
  ]);
});

test("attemptProviderCall stores raw SSE bytes at .sse and skips Worker replyProblem", async () => {
  const originalFetch = globalThis.fetch;
  const rawText =
    'data: {"id":"c1","choices":[{"index":0,"delta":{"content":""},"finish_reason":"stop"}]}\n\n' +
    'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":5,"completion_tokens":0}}\n\n' +
    "data: [DONE]\n\n";
  const uploads = [];
  const b2 = {
    putBytes: async (key, bytes, contentType) => {
      uploads.push({ key, text: new TextDecoder().decode(bytes), contentType });
    },
    putJson: async () => {
      throw new Error("putJson should not be called for raw SSE");
    },
  };
  try {
    globalThis.fetch = async () =>
      new Response(rawText, { status: 200, headers: { "content-type": "text/event-stream" } });
    const now = Date.now();
    const { result } = await attemptProviderCall({
      env: { BEAT_KEY: "k" },
      b2,
      route: LIMITS.routes_by_id["beat-glm"],
      dispatchLimits: LIMITS,
      job: {
        id: "job-sse",
        lease_token: "lease-1",
        lease_expires_at: now + 120_000,
        input_token_estimate: 10,
        reserved_output_tokens: 100,
        payload: {
          messages: [{ role: "user", content: "hi" }],
          structured_output: { name: "Out", schema: { type: "object" } },
        },
      },
      attemptId: "att-1",
      idempotencyKey: null,
      maxResponseMs: 30_000,
    });
    assert.equal(result.outcome, "success");
    assert.equal(result.result_key, "results/job-sse/lease-1.sse");
    assert.equal(result.observed_input_tokens, 5);
    assert.equal(result.observed_output_tokens, 0);
    assert.equal(uploads.length, 1);
    assert.equal(uploads[0].key, "results/job-sse/lease-1.sse");
    assert.equal(uploads[0].contentType, "text/event-stream; charset=utf-8");
    assert.equal(uploads[0].text, rawText);
  } finally {
    globalThis.fetch = originalFetch;
  }
});
