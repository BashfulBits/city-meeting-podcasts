import test from "node:test";
import assert from "node:assert/strict";
import worker, { LLMSchedulerDO, effectiveResponseMs, handleRequest, leaseCoversCall, withLeaseDeadlines } from "../src/index.js";
import { createMockSqlStorage, withTestReservations } from "./helpers.js";
import { decisionBatchRequestDigest } from "../src/protocol.js";

const CATALOG = {
  model_aliases: {},
  model_routes_map: {
    "gemini/gemini-flash-lite": ["route-a"],
  },
  routes_by_id: {
    "route-a": {
      provider: "gemini",
      upstream_model: "gemini-flash-lite",
      rpm: 15,
      rpd: 500,
      tpm: 250000,
      free: true,
      input_context_limit: 1048576,
      output_context_limit: 65536,
    },
  },
  providers: {
    gemini: {
      api_base: "https://generativelanguage.googleapis.com/v1beta/openai",
      ai_gateway_slug: "google-ai-studio",
      ai_gateway_chat_path: "/v1beta/openai/chat/completions",
      chat_path: "/chat/completions",
      accounts: [{ id: "project_primary", api_key_env: "GEMINI_API_KEY" }],
    },
  },
};

const B2_HOST = "s3.us-west-004.backblazeb2.com";

test("decision batch digest matches the Python producer for Unicode", async () => {
  assert.equal(await decisionBatchRequestDigest({ text: "café 😀", flag: true }, "route"),
    "c9c9e66a45818a58c2491c2b3a85a89736e39e078b8f052ae62c59d7fb322021");
});

test("decision batch bridge accepts only its separate bearer and validates before RPC", async () => {
  let calls = 0;
  const env = { BEARER_TOKEN: "producer", DECISION_BATCH_BRIDGE_TOKEN: "bridge",
    LLM_SCHEDULER: { decisionBatchStatus: async () => { calls++; return { status: "idle" }; } } };
  const call = (token, body) => handleRequest(new Request("https://worker/v2/decision-batches:status", {
    method: "POST", headers: { authorization: `Bearer ${token}` }, body: JSON.stringify(body),
  }), env);
  const valid = { schema_version: 1, model: "karpo-9b-fp8" };
  assert.equal((await call("producer", valid)).status, 401);
  assert.equal((await call("bridge", { ...valid, url: "https://example.test" })).status, 400);
  assert.equal(calls, 0);
  assert.equal((await call("bridge", valid)).status, 200);
  assert.equal(calls, 1);
});

test("canary seed rejects altered fixtures before storage or coordinator access", async () => {
  let calls = 0;
  const env = { BEARER_TOKEN: "producer", DECISION_BATCH_BRIDGE_TOKEN: "bridge",
    DECISION_BATCH_KARPO_CANARY_ENABLED: "true",
    LLM_SCHEDULER: { enqueueBatch: async () => { calls++; } } };
  const body = { schema_version: 1, model: "karpo-9b-fp8", stage: "smoke", offset: 0,
    digests: ["0".repeat(64), "1".repeat(64)], packets: [{}, {}] };
  const request = new Request("https://worker/v2/decision-batches:seed-canary", {
    method: "POST", headers: { authorization: "Bearer bridge" }, body: JSON.stringify(body),
  });
  const response = await handleRequest(request, env);
  assert.equal(response.status, 400);
  assert.equal(calls, 0);
});

test("canary seed rejects a malformed variant before storage or coordinator access", async () => {
  let calls = 0;
  const env = { BEARER_TOKEN: "producer", DECISION_BATCH_BRIDGE_TOKEN: "bridge",
    DECISION_BATCH_KARPO_CANARY_ENABLED: "true",
    LLM_SCHEDULER: { enqueueBatch: async () => { calls++; } } };
  const body = { schema_version: 1, model: "karpo-9b-fp8", stage: "smoke", offset: 0,
    digests: ["0".repeat(64), "1".repeat(64)], packets: [{}, {}] };
  for (const variant of ["", "R2", "a-b", "x".repeat(17), 7]) {
    const response = await handleRequest(new Request("https://worker/v2/decision-batches:seed-canary", {
      method: "POST", headers: { authorization: "Bearer bridge" },
      body: JSON.stringify({ ...body, variant }),
    }), env);
    assert.equal(response.status, 400);
  }
  assert.equal(calls, 0);
});

test("decision batch bridge validates a confirmed submission rejection", async () => {
  let calls = 0;
  const env = { BEARER_TOKEN: "producer", DECISION_BATCH_BRIDGE_TOKEN: "bridge",
    LLM_SCHEDULER: { settleDecisionBatch: async () => { calls++; return { status: "applied" }; } } };
  const body = { schema_version: 1, model: "karpo-9b-fp8", claim_id: "claim",
    action: "finish_failure", attempt_id: "attempt", manifest_id: "a".repeat(64),
    rejection: { http_status: 403 } };
  const call = value => handleRequest(new Request("https://worker/v2/decision-batches:settle", {
    method: "POST", headers: { authorization: "Bearer bridge" }, body: JSON.stringify(value),
  }), env);
  assert.equal((await call({ ...body, rejection: { http_status: 503 } })).status, 400);
  assert.equal((await call(body)).status, 200);
  assert.equal(calls, 1);
});

function fakeFetch(store, { gatewayStatus = 200, gatewayBody = null } = {}) {
  return async (url, init = {}) => {
    const parsed = new URL(url);
    if (parsed.host === B2_HOST) {
      const key = decodeURIComponent(parsed.pathname.replace(/^\/[^/]+\//, ""));
      if (init.method === "PUT") {
        store.set(key, init.body);
        return new Response("", { status: 200 });
      }
      if (init.method === "GET") {
        if (!store.has(key)) return new Response("", { status: 404 });
        return new Response(store.get(key), { status: 200 });
      }
      if (init.method === "DELETE") {
        store.delete(key);
        return new Response("", { status: 200 });
      }
      return new Response("unsupported", { status: 400 });
    }
    // Provider / AI Gateway call.
    const body =
      gatewayBody ||
      JSON.stringify({
        choices: [{ message: { content: "hello from the model" } }],
        usage: { prompt_tokens: 620, completion_tokens: 140 },
      });
    return new Response(body, { status: gatewayStatus });
  };
}

function makeEnv(overrides = {}, coordinatorOverrides = {}) {
  const { storage } = createMockSqlStorage();
  const coordinatorEnv = {
    MAX_JOBS_PER_UTC_DAY: "5000",
    MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY: "25600",
    MAX_BUNDLE_JOBS: "4",
    MAX_JOBS_PER_MODEL_CLAIM: "4",
    MAX_JOBS_PER_ROUTE_PER_BUNDLE: "4",
    MAX_CONCURRENT_ROUTE_LANES: "5",
    MAX_ACTIVE_BUNDLES: "2",
    MAX_IN_FLIGHT_LLM_CALLS: "8",
    MAX_BUNDLES_PER_UTC_DAY: "1000",
    MAX_QUEUE_WAIT_SECONDS: "3600",
    LEASE_DURATION_SECONDS: "840",
    MAX_429_RETRIES: "1",
    MAX_429_BACKOFF_SECONDS: "1",
    ESTIMATED_CALL_DURATION_CEILING_SECONDS: "1",
    DISPATCH_LIMITS_OVERRIDE: CATALOG,
    ...coordinatorOverrides,
  };
  const coordinator = new LLMSchedulerDO({ storage }, withTestReservations(coordinatorEnv));
  return {
    BEARER_TOKEN: "secret-token",
    LLM_SCHEDULER: { getByName: () => coordinator },
    DISPATCH_LIMITS_OVERRIDE: CATALOG,
    DISPATCH_WINDOW_SECONDS: "25",
    MAX_RESPONSE_SECONDS: "5",
    FINALIZATION_RESERVE_SECONDS: "1",
    RESULT_WRITE_TIMEOUT_SECONDS: "0.5",
    LEASE_DURATION_SECONDS: "840",
    CRON_EXECUTION_LIMIT_SECONDS: "900",
    CRON_TICK_SECONDS: "60",
    MAX_BUNDLES_PER_UTC_DAY: "1000",
    MAX_BUNDLE_JOBS: "4",
    MAX_JOBS_PER_MODEL_CLAIM: "4",
    MAX_LEASES_PER_UTC_DAY: "4000",
    MAX_CONCURRENT_ROUTE_LANES: "5",
    MAX_JOBS_PER_UTC_DAY: "5000",
    MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY: "25600",
    ENQUEUE_BATCH_MAX: "1000",
    POLL_BATCH_MAX: "1000",
    B2_ENDPOINT: `https://${B2_HOST}`,
    B2_KEY_ID: "test-key-id",
    B2_APP_KEY: "test-app-key",
    B2_BUCKET: "test-bucket",
    GEMINI_API_KEY: "fake-gemini-key",
    ...overrides,
  };
}

test("decision batch bridge exports and settles 256 jobs in bounded replayable pages", async () => {
  const env = makeEnv({ DECISION_BATCH_BRIDGE_TOKEN: "bridge" }, {
    DECISION_BATCH_KARPO_LIVE_ENABLED: "true",
    DISPATCH_LIMITS_OVERRIDE: undefined,
    INGRESS_PURPOSE_RESERVATIONS: { "judge:anchor": { daily_write_units: 10000 } },
  });
  const coordinator = env.LLM_SCHEDULER.getByName();
  const store = new Map();
  const originalFetch = globalThis.fetch;
  let subrequests = 0;
  let failResultWrite = false;
  globalThis.fetch = async (...args) => {
    subrequests++;
    if (failResultWrite && args[1]?.method === "PUT" && String(args[0]).includes("/results/")) {
      failResultWrite = false;
      return new Response("temporary", { status: 503 });
    }
    return fakeFetch(store)(...args);
  };
  try {
    const model = "karpo-9b-fp8", route = "cloud_run_karpo_9b_fp8";
    const payload = { karpo: { rows_by_qid: { qid: {}, graded: {} } } };
    const digest = await decisionBatchRequestDigest(payload, route);
    const policy = JSON.stringify({ purpose: "judge:anchor", allowed_models: [model], allowed_route_ids: [route] });
    const jobs = Array.from({ length: 256 }, (_, i) => {
      const id = `page-${String(i).padStart(3, "0")}`, key = `payloads/${id}/request.json`;
      store.set(key, JSON.stringify(payload));
      return { id, idempotency_key: id, request_digest: digest, policy_json: policy,
        prompt_family: "judge", input_token_estimate: 100, max_output_token_estimate: 1, payload_key: key };
    });
    const admitted = await coordinator.enqueueBatch(jobs);
    assert.equal(admitted.accepted.length, 256, JSON.stringify(admitted.rejected.slice(0, 2)));
    const call = async (path, body) => {
      subrequests = 0;
      const response = await handleRequest(new Request(`https://worker/v2/decision-batches:${path}`, {
        method: "POST", headers: { authorization: "Bearer bridge" }, body: JSON.stringify(body),
      }), env);
      assert.ok(subrequests <= 32, `excess subrequests: ${subrequests}`);
      assert.equal(response.status, 200, await response.clone().text());
      return response.json();
    };
    const exported = [];
    let claim;
    for (let offset = 0; offset < 256; offset += 16) {
      const page = await call("claim", { schema_version: 1, model, mode: "live", offset });
      assert.equal(page.total, 256);
      claim = page.claim;
      exported.push(...page.claim.packets);
    }
    assert.equal(exported.length, 256);
    const base = { schema_version: 1, model, claim_id: claim.claim_id, attempt_id: "attempt",
      manifest_id: "a".repeat(64) };
    await coordinator.settleDecisionBatch({ ...base, action: "bind_attempt" });
    const execution = "projects/test/locations/us-east4/jobs/citypods-karpo-9b-fp8-l4/executions/run";
    await coordinator.settleDecisionBatch({ ...base, action: "observe_execution", execution });
    const packets = exported.map(packet => ({ job_id: packet.job_id, request_digest: packet.request_digest,
      output: { answers: { qid: { noul: 0.8 },
        graded: { score: 1.5, probabilities: { "0": 0.25, "1": 0.25, "2": 0.25, "3": 0.25 } } } } })).sort((a, b) => a.job_id.localeCompare(b.job_id));
    const finish = { ...base, execution, receipt_id: "b".repeat(64) };
    for (let offset = 0; offset < packets.length; offset += 16) {
      const page = { ...finish, action: "finish_page", offset, packets: packets.slice(offset, offset + 16) };
      if (!offset) {
        failResultWrite = true;
        const interrupted = await handleRequest(new Request("https://worker/v2/decision-batches:settle", {
          method: "POST", headers: { authorization: "Bearer bridge" }, body: JSON.stringify(page),
        }), env);
        assert.equal(interrupted.status, 503);
      }
      assert.equal((await call("settle", page)).completed, true);
      assert.equal((await call("settle", page)).status, "replay");
    }
    assert.equal((await call("settle", { ...finish, action: "finish_pages" })).status, "applied");
    assert.equal((await call("settle", { ...finish, action: "finish_pages" })).status, "replay");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

async function enqueueOneJob(env, jobId, store, model = "gemini/gemini-flash-lite") {
  const payload = { model, messages: [{ role: "user", content: "hi" }] };
  store.set(`payloads/${jobId}/request.json`, JSON.stringify(payload));
  const req = new Request("http://localhost/v2/jobs:enqueue-batch", {
    method: "POST",
    headers: { "content-type": "application/json", authorization: "Bearer secret-token" },
    body: JSON.stringify({
      jobs: [
        {
          id: jobId,
          idempotency_key: `key-${jobId}`,
          request_digest: `digest-${jobId}`,
          policy_json: JSON.stringify({ allowed_models: [model], allow_paid: false }),
          prompt_family: "tags",
          input_token_estimate: 500,
          max_output_token_estimate: 200,
          payload_key: `payloads/${jobId}/request.json`,
        },
      ],
    }),
  });
  const res = await worker.fetch(req, env);
  assert.equal(res.status, 200);
}

test("scheduled() with no queued jobs makes no B2 or gateway calls", async () => {
  const store = new Map();
  let fetchCalls = 0;
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (...args) => {
    fetchCalls += 1;
    return fakeFetch(store)(...args);
  };
  try {
    const env = makeEnv();
    const waitUntilPromises = [];
    await worker.scheduled({}, env, { waitUntil: (p) => waitUntilPromises.push(p) });
    await Promise.all(waitUntilPromises);
    assert.equal(fetchCalls, 0);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("scheduled() claims a job, calls the gateway, writes the result, and completes the bundle", async () => {
  const store = new Map();
  const originalFetch = globalThis.fetch;
  globalThis.fetch = fakeFetch(store);
  try {
    const env = makeEnv();
    await enqueueOneJob(env, "job-1", store);

    const waitUntilPromises = [];
    await worker.scheduled({}, env, { waitUntil: (p) => waitUntilPromises.push(p) });
    await Promise.all(waitUntilPromises);

    const coordinator = env.LLM_SCHEDULER.getByName();
    const pollRes = await coordinator.pollBatch(["job-1"]);
    assert.equal(pollRes.statuses[0].state, "completed");
    assert.ok(pollRes.statuses[0].result_key);

    const resultBody = store.get(pollRes.statuses[0].result_key);
    assert.ok(resultBody);
    const parsed = JSON.parse(resultBody);
    assert.equal(parsed.choices[0].message.content, "hello from the model");
    // One provider call, counted by the claim: the executor makes no per-attempt DO call.
    assert.equal(pollRes.statuses[0].attempts, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

async function runTickCapturingEvents({ gatewayStatus = 200 } = {}) {
  const store = new Map();
  const originalFetch = globalThis.fetch;
  const originalInfo = console.info;
  const originalError = console.error;
  const events = [];
  console.info = line => events.push(JSON.parse(line));
  console.error = () => {};
  globalThis.fetch = fakeFetch(store, { gatewayStatus, gatewayBody: gatewayStatus === 200 ? null : "{}" });
  try {
    const env = makeEnv();
    await enqueueOneJob(env, "job-log", store);
    const waitUntilPromises = [];
    await worker.scheduled({}, env, { waitUntil: (p) => waitUntilPromises.push(p) });
    await Promise.all(waitUntilPromises);
    return events;
  } finally {
    globalThis.fetch = originalFetch;
    console.info = originalInfo;
    console.error = originalError;
  }
}

test("scheduled() logs scheduled_claim and bundle_completed for a successful non-Gemma call", async () => {
  const events = await runTickCapturingEvents();
  const claims = events.filter(e => e.event === "scheduled_claim");
  assert.equal(claims.length, 1);
  assert.equal(claims[0].claimed_jobs, 1);
  assert.deepEqual(claims[0].route_ids, ["route-a"]);
  assert.equal(claims[0].in_flight_calls_before, 0);
  assert.equal(claims[0].active_bundles_before, 0);
  assert.ok(claims[0].bundle_id);

  const done = events.filter(e => e.event === "bundle_completed");
  assert.equal(done.length, 1);
  assert.equal(done[0].bundle_id, claims[0].bundle_id);
  assert.equal(done[0].commit_ok, true);
  assert.ok(done[0].bundle_duration_ms >= 0);
  assert.equal(done[0].calls.length, 1);
  const call = done[0].calls[0];
  assert.equal(call.route_id, "route-a");
  assert.equal(call.outcome, "success");
  assert.equal(call.final, true);
  assert.equal(call.failure_class, null);
  assert.ok(call.call_duration_ms >= 0);
  assert.ok(call.hold_ms >= 0);
  assert.ok(call.hold_ms <= done[0].bundle_duration_ms);
  assert.ok("purpose" in call);
  // No payload or response content in either event.
  assert.ok(!JSON.stringify(events).includes("hello from the model"));
});

test("scheduled() bundle_completed carries the failure class of a failed call", async () => {
  const events = await runTickCapturingEvents({ gatewayStatus: 500 });
  const done = events.filter(e => e.event === "bundle_completed");
  assert.equal(done.length, 1);
  assert.equal(done[0].calls[0].outcome, "retryable_error");
  assert.equal(typeof done[0].calls[0].failure_class, "string");
  assert.equal(done[0].calls[0].provider_status_code, 500);
});

test("scheduled() emits no scheduled_claim or bundle_completed on an empty tick", async () => {
  const originalInfo = console.info;
  const originalLog = console.log;
  const events = [];
  console.info = line => events.push(JSON.parse(line));
  console.log = line => events.push(JSON.parse(line));
  try {
    const env = makeEnv();
    const waitUntilPromises = [];
    await worker.scheduled({}, env, { waitUntil: (p) => waitUntilPromises.push(p) });
    await Promise.all(waitUntilPromises);
  } finally {
    console.info = originalInfo;
    console.log = originalLog;
  }
  assert.equal(events.filter(e => e.event === "scheduled_claim" || e.event === "bundle_completed").length, 0);
});

test("scheduled() durably requeues a final Gateway 500 instead of stranding the job", async () => {
  const store = new Map();
  const originalFetch = globalThis.fetch;
  globalThis.fetch = fakeFetch(store, { gatewayStatus: 500, gatewayBody: JSON.stringify({ error: "boom" }) });
  try {
    const env = makeEnv();
    await enqueueOneJob(env, "job-err", store);

    const waitUntilPromises = [];
    await worker.scheduled({}, env, { waitUntil: (p) => waitUntilPromises.push(p) });
    await Promise.all(waitUntilPromises);

    const coordinator = env.LLM_SCHEDULER.getByName();
    const pollRes = await coordinator.pollBatch(["job-err"]);
    assert.equal(pollRes.statuses[0].state, "queued");
    const rows = [...coordinator._getSql().exec(
      "SELECT transient_retry_count FROM jobs WHERE id='job-err'"
    )];
    assert.equal(rows[0].transient_retry_count, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

function fakeFetchWithOneThrottle(store) {
  let gatewayCalls = 0;
  return async (url, init = {}) => {
    const parsed = new URL(url);
    if (parsed.host === B2_HOST) {
      return fakeFetch(store)(url, init);
    }
    gatewayCalls += 1;
    if (gatewayCalls === 1) {
      return new Response(JSON.stringify({ error: "rate limited" }), {
        status: 429,
        headers: { "retry-after": "1" },
      });
    }
    return new Response(
      JSON.stringify({
        choices: [{ message: { content: "recovered after retry" } }],
        usage: { prompt_tokens: 500, completion_tokens: 120 },
      }),
      { status: 200 }
    );
  };
}

test("scheduled() retries once after a 429 and completes successfully", async () => {
  const store = new Map();
  const originalFetch = globalThis.fetch;
  const originalInfo = console.info;
  const events = [];
  console.info = line => events.push(JSON.parse(line));
  globalThis.fetch = fakeFetchWithOneThrottle(store);
  try {
    const env = makeEnv({ MAX_429_BACKOFF_SECONDS: "1" });
    const catalog = structuredClone(CATALOG);
    catalog.routes_by_id["route-a"].upstream_model = "gemma-4-31b-it";
    env.DISPATCH_LIMITS_OVERRIDE = catalog;
    env.LLM_SCHEDULER.getByName().env.DISPATCH_LIMITS_OVERRIDE = catalog;
    await enqueueOneJob(env, "job-429", store);

    const waitUntilPromises = [];
    await worker.scheduled({}, env, { waitUntil: (p) => waitUntilPromises.push(p) });
    await Promise.all(waitUntilPromises);

    const coordinator = env.LLM_SCHEDULER.getByName();
    const pollRes = await coordinator.pollBatch(["job-429"]);
    assert.equal(pollRes.statuses[0].state, "completed");
    const resultBody = JSON.parse(store.get(pollRes.statuses[0].result_key));
    assert.equal(resultBody.choices[0].message.content, "recovered after retry");
    // The claim counted the first call and the granted retry the second.
    assert.equal(pollRes.statuses[0].attempts, 2);
    const attempts = events.filter(e => e.event === "gemma_provider_attempt");
    assert.deepEqual(attempts.map(e => e.attempt_ordinal), [1, 2]);
    assert.deepEqual(attempts.map(e => e.provider_status_code), [429, 200]);
    assert.equal(attempts[0].prompt_family, "tags");
    assert.equal(attempts[0].admitted_input_estimate, 500);
    assert.equal(attempts[0].reserved_input_estimate, 500);
    assert.notEqual(attempts[0].attempt_id, attempts[1].attempt_id);
    // bundle_completed lists the superseded 429 attempt as well as the final success.
    const done = events.filter(e => e.event === "bundle_completed");
    assert.equal(done.length, 1);
    assert.deepEqual(done[0].calls.map(c => c.final), [false, true]);
    assert.deepEqual(done[0].calls.map(c => c.provider_status_code), [429, 200]);
    assert.deepEqual(done[0].calls.map(c => c.outcome), ["retryable_error", "success"]);
  } finally {
    globalThis.fetch = originalFetch;
    console.info = originalInfo;
  }
});

test("scheduled() retries a Google 500 in-window and completes successfully", async () => {
  const store = new Map();
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async (url, init = {}) => {
    const parsed = new URL(url);
    if (parsed.host === B2_HOST) {
      return fakeFetch(store)(url, init);
    }
    calls += 1;
    if (calls === 1) {
      return new Response(
        JSON.stringify({ error: { status: "INTERNAL", message: "internal error encountered." } }),
        { status: 500, headers: { "content-type": "application/json" } }
      );
    }
    return new Response(
      JSON.stringify({
        choices: [{ message: { content: "recovered after 500" } }],
        usage: { prompt_tokens: 100, completion_tokens: 50 },
      }),
      { status: 200 }
    );
  };
  try {
    const env = makeEnv();
    await enqueueOneJob(env, "job-500", store);

    const waitUntilPromises = [];
    await worker.scheduled({}, env, { waitUntil: (p) => waitUntilPromises.push(p) });
    await Promise.all(waitUntilPromises);

    const coordinator = env.LLM_SCHEDULER.getByName();
    const pollRes = await coordinator.pollBatch(["job-500"]);
    assert.equal(pollRes.statuses[0].state, "completed");
    const resultBody = JSON.parse(store.get(pollRes.statuses[0].result_key));
    assert.equal(resultBody.choices[0].message.content, "recovered after 500");
    assert.equal(calls, 2);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("scheduled() skips in-window 500 retry when tokens exceed route TPM", async () => {
  const store = new Map();
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async (url, init = {}) => {
    const parsed = new URL(url);
    if (parsed.host === B2_HOST) {
      return fakeFetch(store)(url, init);
    }
    calls += 1;
    return new Response(
      JSON.stringify({ error: { status: "INTERNAL", message: "internal error encountered." } }),
      { status: 500, headers: { "content-type": "application/json" } }
    );
  };
  try {
    const catalogOverride = {
      ...CATALOG,
      routes_by_id: {
        "route-a": {
          ...CATALOG.routes_by_id["route-a"],
          tpm: 16000,
        },
      },
    };
    const env = makeEnv(
      { DISPATCH_LIMITS_OVERRIDE: catalogOverride },
      { DISPATCH_LIMITS_OVERRIDE: catalogOverride }
    );

    // Enqueue a job with 10,000 input tokens.
    // (0 + 2) * 10,000 = 20,000 > 16,000 TPM -> cannot fit in-window retry.
    const payload = {
      model: "gemini/gemini-flash-lite",
      messages: [{ role: "user", content: "hi" }],
    };
    store.set("payloads/job-tight-tpm/request.json", JSON.stringify(payload));
    const req = new Request("http://localhost/v2/jobs:enqueue-batch", {
      method: "POST",
      headers: { "content-type": "application/json", authorization: "Bearer secret-token" },
      body: JSON.stringify({
        jobs: [
          {
            id: "job-tight-tpm",
            idempotency_key: "key-tight-tpm",
            request_digest: "digest-tight-tpm",
            policy_json: JSON.stringify({
              allowed_models: ["gemini/gemini-flash-lite"],
              allow_paid: false,
            }),
            prompt_family: "tags",
            input_token_estimate: 10000,
            max_output_token_estimate: 200,
            payload_key: "payloads/job-tight-tpm/request.json",
          },
        ],
      }),
    });
    const res = await worker.fetch(req, env);
    assert.equal(res.status, 200);

    const waitUntilPromises = [];
    await worker.scheduled({}, env, { waitUntil: (p) => waitUntilPromises.push(p) });
    await Promise.all(waitUntilPromises);

    assert.equal(calls, 1, "did not retry in-window because input tokens exceed route TPM");
    const coordinator = env.LLM_SCHEDULER.getByName();
    const pollRes = await coordinator.pollBatch(["job-tight-tpm"]);
    assert.equal(pollRes.statuses[0].state, "queued");
    const rows = [...coordinator._getSql().exec(
      "SELECT transient_retry_count FROM jobs WHERE id='job-tight-tpm'"
    )];
    assert.equal(rows[0].transient_retry_count, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("scheduled() does nothing when B2 credentials are not configured", async () => {
  const store = new Map();
  let fetchCalls = 0;
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (...args) => {
    fetchCalls += 1;
    return fakeFetch(store)(...args);
  };
  try {
    const env = makeEnv({ B2_ENDPOINT: undefined });
    await enqueueOneJob(env, "job-nob2", store);

    const waitUntilPromises = [];
    await worker.scheduled({}, env, { waitUntil: (p) => waitUntilPromises.push(p) });
    await Promise.all(waitUntilPromises);

    assert.equal(fetchCalls, 0); // No fetch calls made when B2 credentials missing
    const coordinator = env.LLM_SCHEDULER.getByName();
    const pollRes = await coordinator.pollBatch(["job-nob2"]);
    assert.equal(pollRes.statuses[0].state, "queued"); // remains queued without leasing when B2 is missing
  } finally {
    globalThis.fetch = originalFetch;
  }
});

// --------------------------------------------------------------------------------------------
// Terminal-job + B2 object cleanup. purgePendingBatch/confirmPurge shipped with Phase 2 and were
// tested, but nothing ever called them, so `jobs` rows and their B2 payload/result objects grew
// without bound. These pin the wiring and its cadence gate.
// --------------------------------------------------------------------------------------------

/** Drive one job all the way to `completed`, leaving its payload+result in the B2 store. */
async function completeOneJob(env, store, jobId, model) {
  await enqueueOneJob(env, jobId, store, model);
  const waits = [];
  await worker.scheduled({ scheduledTime: Date.now() }, env, { waitUntil: (p) => waits.push(p) });
  await Promise.all(waits);
  const coordinator = env.LLM_SCHEDULER.getByName();
  const { statuses } = await coordinator.pollBatch([jobId]);
  assert.equal(statuses[0].state, "completed");
  return statuses[0].result_key;
}

test("scheduled() purges aged-out terminal jobs and deletes their B2 objects on a cleanup tick", async () => {
  const store = new Map();
  const originalFetch = globalThis.fetch;
  globalThis.fetch = fakeFetch(store);
  try {
    // makeEnv builds the coordinator's env separately from the Worker's, so age the row past
    // the coordinator's own default COMPLETED_RETENTION_DAYS (38) rather than overriding it.
    const env = makeEnv({ CLEANUP_INTERVAL_MINUTES: "60", MAX_LEASES_PER_UTC_DAY: "300" });
    const resultKey = await completeOneJob(env, store, "j1");
    assert.ok(store.has("payloads/j1/request.json"));
    assert.ok(store.has(resultKey));

    // Age the completed job past its retention window.
    const coordinator = env.LLM_SCHEDULER.getByName();
    coordinator._getSql().exec("UPDATE jobs SET updated_at = ? WHERE id = 'j1'",
      Date.now() - 40 * 86_400_000);

    // A cron firing on a non-cleanup minute must leave everything alone...
    const skipTime = Date.UTC(2026, 7, 27, 12, 31);
    let waits = [];
    await worker.scheduled({ scheduledTime: skipTime }, env, { waitUntil: (p) => waits.push(p) });
    await Promise.all(waits);
    assert.ok(store.has("payloads/j1/request.json"), "non-cleanup tick must not purge");

    // ...and a firing on the top of the hour must purge the row and both B2 objects.
    const cleanupTime = Date.UTC(2026, 7, 27, 13, 0);
    waits = [];
    await worker.scheduled({ scheduledTime: cleanupTime }, env, { waitUntil: (p) => waits.push(p) });
    await Promise.all(waits);

    assert.equal(store.has("payloads/j1/request.json"), false);
    assert.equal(store.has(resultKey), false);
    const rows = [...coordinator._getSql().exec("SELECT id FROM jobs WHERE id = 'j1'")];
    assert.equal(rows.length, 0);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("cleanup leaves a terminal job that is still inside its retention window untouched", async () => {
  const store = new Map();
  const originalFetch = globalThis.fetch;
  globalThis.fetch = fakeFetch(store);
  try {
    const env = makeEnv({ CLEANUP_INTERVAL_MINUTES: "60", MAX_LEASES_PER_UTC_DAY: "300" });
    const resultKey = await completeOneJob(env, store, "j1");

    const waits = [];
    await worker.scheduled({ scheduledTime: Date.UTC(2026, 7, 27, 13, 0) }, env,
      { waitUntil: (p) => waits.push(p) });
    await Promise.all(waits);

    assert.ok(store.has(resultKey), "a freshly completed result must never be purged");
    const coordinator = env.LLM_SCHEDULER.getByName();
    assert.equal([...coordinator._getSql().exec("SELECT id FROM jobs WHERE id='j1'")].length, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("the executor's lease fence admits a call only if it can finish inside the lease", () => {
  const job = { lease_expires_at: 1_000_000 };
  assert.equal(leaseCoversCall(job, 1_000_000 - 720_000, 720_000), true);
  assert.equal(leaseCoversCall(job, 1_000_000 - 719_999, 720_000), false);
  // A job with no deadline is never admitted.
  assert.equal(leaseCoversCall({}, Date.now(), 720_000), false);
  // A plan from a coordinator that predates lease_expires_at gets the deadline that coordinator
  // set: the claim's `now` plus the lease duration. A returned deadline is kept as is.
  const [legacy, current] = withLeaseDeadlines(
    [{ id: "legacy" }, { id: "current", lease_expires_at: 5 }], 1_000, 840_000
  );
  assert.equal(legacy.lease_expires_at, 841_000);
  assert.equal(current.lease_expires_at, 5);
});

// Cloudflare allows six simultaneous connections per invocation. Dispatch may use all six lanes, so
// cleanup (which runs in the same invocation) must wait until a lane has closed its connection.
test("cleanup waits for a free connection slot when dispatch runs six lanes", async () => {
  const models = [0, 1, 2, 3, 4, 5].map((i) => `gemini/m${i}`);
  const catalog = {
    ...CATALOG,
    model_routes_map: Object.fromEntries(models.map((m, i) => [m, [`route-${i}`]])),
    routes_by_id: Object.fromEntries(models.map((m, i) => [`route-${i}`,
      { ...CATALOG.routes_by_id["route-a"], upstream_model: `m${i}` }])),
  };
  const limits = { DISPATCH_LIMITS_OVERRIDE: catalog };
  const env = makeEnv({
    ...limits, CLEANUP_INTERVAL_MINUTES: "60", MAX_BUNDLE_JOBS: "6",
    MAX_JOBS_PER_MODEL_CLAIM: "6", MAX_CONCURRENT_ROUTE_LANES: "6", MAX_RESPONSE_SECONDS: "60",
  }, {
    ...limits, MAX_BUNDLE_JOBS: "6", MAX_JOBS_PER_MODEL_CLAIM: "6",
    MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1", MAX_CONCURRENT_ROUTE_LANES: "6",
  });
  const store = new Map();
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = fakeFetch(store);
    // An aged completed job leaves two B2 objects for cleanup to delete.
    const resultKey = await completeOneJob(env, store, "old", "gemini/m0");
    env.LLM_SCHEDULER.getByName()._getSql().exec("UPDATE jobs SET updated_at = ? WHERE id = 'old'",
      Date.now() - 40 * 86_400_000);

    for (const [i, model] of models.entries()) {
      const jobId = `lane-${i}`;
      store.set(`payloads/${jobId}/request.json`,
        JSON.stringify({ model, messages: [{ role: "user", content: "hi" }] }));
      const res = await worker.fetch(new Request("http://localhost/v2/jobs:enqueue-batch", {
        method: "POST",
        headers: { "content-type": "application/json", authorization: "Bearer secret-token" },
        body: JSON.stringify({ jobs: [{ id: jobId, idempotency_key: `key-${jobId}`,
          request_digest: `digest-${jobId}`, prompt_family: "tags", input_token_estimate: 500,
          max_output_token_estimate: 200, payload_key: `payloads/${jobId}/request.json`,
          policy_json: JSON.stringify({ allowed_models: [model], allow_paid: false }) }] }),
      }), env);
      assert.equal(res.status, 200);
    }

    const heldCalls = [];
    let openCalls = 0;
    const deletes = [];
    const base = fakeFetch(store);
    globalThis.fetch = async (url, init = {}) => {
      const parsed = new URL(url);
      if (parsed.host === B2_HOST) {
        if (init.method === "DELETE") deletes.push(openCalls);
        return base(url, init);
      }
      openCalls += 1;
      await new Promise((resolve) => heldCalls.push(resolve));
      openCalls -= 1;
      return base(url, init);
    };
    const until = async (condition) => {
      for (let i = 0; i < 500 && !condition(); i += 1) await new Promise((r) => setTimeout(r, 5));
      assert.ok(condition(), "condition not reached");
    };

    const waits = [];
    await worker.scheduled({ scheduledTime: Date.UTC(2026, 7, 27, 13, 0) }, env,
      { waitUntil: (p) => waits.push(p) });
    await until(() => heldCalls.length === 6);
    await new Promise((r) => setTimeout(r, 50));
    assert.deepEqual(deletes, [], "cleanup must not open a connection while six lanes are open");
    assert.ok(store.has(resultKey));

    heldCalls.shift()(); // the first lane's call returns and its connection closes
    await until(() => deletes.length > 0);
    assert.ok(deletes.every((open) => open <= 5), `cleanup ran beside ${deletes} open calls`);
    for (const release of heldCalls.splice(0)) release();
    await Promise.all(waits);
    assert.equal(store.has(resultKey), false);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("the Gemma network probe waits for a free connection slot when dispatch runs six lanes", async () => {
  const models = [0, 1, 2, 3, 4, 5].map((i) => (i === 0 ? "gemini/gemma-4-31b" : `gemini/m${i}`));
  const catalog = {
    ...CATALOG,
    model_routes_map: Object.fromEntries(models.map((m, i) => [m, [`route-${i}`]])),
    routes_by_id: Object.fromEntries(models.map((m, i) => [`route-${i}`,
      { ...CATALOG.routes_by_id["route-a"], upstream_model: m.split("/")[1] }])),
  };
  const limits = { DISPATCH_LIMITS_OVERRIDE: catalog };
  const env = makeEnv({
    ...limits, MAX_BUNDLE_JOBS: "6", MAX_JOBS_PER_MODEL_CLAIM: "6",
    MAX_CONCURRENT_ROUTE_LANES: "6", MAX_RESPONSE_SECONDS: "60",
  }, {
    ...limits, MAX_BUNDLE_JOBS: "6", MAX_JOBS_PER_MODEL_CLAIM: "6",
    MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1", MAX_CONCURRENT_ROUTE_LANES: "6",
  });
  const store = new Map();
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = fakeFetch(store);
    for (const [i, model] of models.entries()) await enqueueOneJob(env, `lane-${i}`, store, model);
    const heldCalls = [];
    let openCalls = 0;
    const probes = [];
    const base = fakeFetch(store);
    globalThis.fetch = async (url, init = {}) => {
      const parsed = new URL(url);
      if (parsed.host === B2_HOST) return base(url, init);
      if (!parsed.host.includes("generativelanguage") && !parsed.host.includes("gateway")) {
        probes.push(openCalls); // diagnostic request (Cloudflare trace, AWS, GeoIP)
        return new Response("", { status: 500 });
      }
      openCalls += 1;
      await new Promise((resolve) => heldCalls.push(resolve));
      openCalls -= 1;
      return base(url, init);
    };
    const until = async (condition) => {
      for (let i = 0; i < 500 && !condition(); i += 1) await new Promise((r) => setTimeout(r, 5));
      assert.ok(condition(), "condition not reached");
    };
    const waits = [];
    // 12:31 is not a cleanup minute, so the probe is allowed.
    await worker.scheduled({ scheduledTime: Date.UTC(2026, 7, 27, 12, 31) }, env,
      { waitUntil: (p) => waits.push(p) });
    await until(() => heldCalls.length === 6);
    await new Promise((r) => setTimeout(r, 50));
    assert.deepEqual(probes, [], "probe must not open a connection beside six lanes");
    heldCalls.shift()();
    await until(() => probes.length > 0);
    assert.ok(probes.every((open) => open <= 5), `probe ran beside ${probes} open calls`);
    for (const release of heldCalls.splice(0)) release();
    await Promise.all(waits);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

// review/58 B2: per-route response timeout.
function catalogWithTimeout(value) {
  const route = { ...CATALOG.routes_by_id["route-a"] };
  if (value !== undefined) route.response_timeout_seconds = value;
  return { ...CATALOG, routes_by_id: { "route-a": route } };
}

async function runTickWithCatalog(catalog, { hangUntilAbort = false } = {}) {
  const store = new Map();
  const originalFetch = globalThis.fetch;
  const originalInfo = console.info;
  const originalError = console.error;
  const events = [];
  console.info = line => events.push(JSON.parse(line));
  console.error = () => {};
  const base = fakeFetch(store);
  globalThis.fetch = async (url, init = {}) => {
    if (hangUntilAbort && new URL(url).host !== B2_HOST) {
      return new Promise((_resolve, reject) => {
        init.signal.addEventListener("abort", () => reject(init.signal.reason), { once: true });
      });
    }
    return base(url, init);
  };
  try {
    const env = makeEnv({ DISPATCH_LIMITS_OVERRIDE: catalog },
      { DISPATCH_LIMITS_OVERRIDE: catalog, MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1" });
    await enqueueOneJob(env, "job-timeout", store);
    const started = Date.now();
    const waitUntilPromises = [];
    await worker.scheduled({}, env, { waitUntil: (p) => waitUntilPromises.push(p) });
    await Promise.all(waitUntilPromises);
    const elapsedMs = Date.now() - started;
    return { events, elapsedMs };
  } finally {
    globalThis.fetch = originalFetch;
    console.info = originalInfo;
    console.error = originalError;
  }
}

test("a route with response_timeout_seconds times out at that value with the same failure class", async () => {
  // Global MAX_RESPONSE_SECONDS is 5 in makeEnv; the route says 1.
  const { events, elapsedMs } = await runTickWithCatalog(catalogWithTimeout(1), { hangUntilAbort: true });
  const call = events.find(e => e.event === "bundle_completed").calls[0];
  assert.equal(call.outcome, "retryable_error");
  assert.equal(call.failure_class, "provider_response_timeout");
  assert.equal(call.response_timeout_ms, 1000);
  assert.ok(call.call_duration_ms >= 900 && call.call_duration_ms < 3000, `ran ${call.call_duration_ms} ms`);
  assert.ok(elapsedMs < 4000, `the global 5 s must not apply (${elapsedMs} ms)`);
});

test("a route without response_timeout_seconds uses the global timeout", async () => {
  const { events, elapsedMs } = await runTickWithCatalog(catalogWithTimeout(undefined), { hangUntilAbort: true });
  const call = events.find(e => e.event === "bundle_completed").calls[0];
  assert.equal(call.failure_class, "provider_response_timeout");
  assert.equal(call.response_timeout_ms, 5000);
  assert.ok(call.call_duration_ms >= 4900, `ran ${call.call_duration_ms} ms`);
  assert.ok(elapsedMs >= 4900);
});

test("a compiled route value above the global ceiling is clamped at runtime", async () => {
  const { events } = await runTickWithCatalog(catalogWithTimeout(9999));
  const call = events.find(e => e.event === "bundle_completed").calls[0];
  assert.equal(call.outcome, "success");
  assert.equal(call.response_timeout_ms, 5000);
});

test("effectiveResponseMs: min of route and global; anything unusable means the global", () => {
  assert.equal(effectiveResponseMs({ response_timeout_seconds: 240 }, 720_000), 240_000);
  assert.equal(effectiveResponseMs({ response_timeout_seconds: 720 }, 720_000), 720_000);
  assert.equal(effectiveResponseMs({ response_timeout_seconds: 900 }, 720_000), 720_000);
  for (const bad of [undefined, null, 0, -5, "abc", NaN, Infinity]) {
    assert.equal(effectiveResponseMs({ response_timeout_seconds: bad }, 720_000), 720_000, String(bad));
  }
  assert.equal(effectiveResponseMs(undefined, 720_000), 720_000);
});

test("scheduled() runs a fan-out route's jobs concurrently", async () => {
  const catalog = structuredClone(CATALOG);
  Object.assign(catalog.routes_by_id["route-a"], { rpm: 6000, max_jobs_per_bundle: 3 });
  const store = new Map();
  const originalFetch = globalThis.fetch;
  const inner = fakeFetch(store);
  // Each provider call is held until all three have started: sequential lanes would never get
  // there, and the timeout releases them so the test fails instead of hanging.
  let started = 0;
  let release;
  const allStarted = new Promise((resolve) => { release = resolve; });
  let peak = 0;
  globalThis.fetch = async (input, init) => {
    const url = String(input?.url ?? input);
    if (new URL(url).host !== B2_HOST) {
      started += 1;
      peak = Math.max(peak, started);
      const timer = setTimeout(release, 2000);
      if (started === 3) release();
      await allStarted;
      clearTimeout(timer);
      started -= 1;
    }
    return inner(input, init);
  };
  try {
    const env = makeEnv({ DISPATCH_LIMITS_OVERRIDE: catalog },
      { DISPATCH_LIMITS_OVERRIDE: catalog, MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1" });
    for (const id of ["fan-1", "fan-2", "fan-3"]) await enqueueOneJob(env, id, store);
    const pending = [];
    await worker.scheduled({}, env, { waitUntil: (p) => pending.push(p) });
    await Promise.all(pending);
    assert.equal(peak, 3);
    const poll = await env.LLM_SCHEDULER.getByName().pollBatch(["fan-1", "fan-2", "fan-3"]);
    assert.deepEqual(poll.statuses.map((status) => status.state),
      ["completed", "completed", "completed"]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("scheduled() enforces start spacing across concurrent fan-out jobs", async () => {
  const catalog = structuredClone(CATALOG);
  // rpm=300 => min_inter_request_gap_ms = 200ms between actual provider-call starts.
  Object.assign(catalog.routes_by_id["route-a"], { rpm: 300, max_jobs_per_bundle: 3 });
  const store = new Map();
  const originalFetch = globalThis.fetch;
  const inner = fakeFetch(store);
  const startTimes = [];
  let inFlight = 0;
  let peak = 0;
  globalThis.fetch = async (input, init) => {
    const url = String(input?.url ?? input);
    if (new URL(url).host !== B2_HOST) {
      startTimes.push(Date.now());
      inFlight += 1;
      peak = Math.max(peak, inFlight);
      await new Promise((r) => setTimeout(r, 350));
      inFlight -= 1;
    }
    return inner(input, init);
  };
  try {
    const env = makeEnv({ DISPATCH_LIMITS_OVERRIDE: catalog },
      { DISPATCH_LIMITS_OVERRIDE: catalog, MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1" });
    for (const id of ["gap-1", "gap-2", "gap-3"]) await enqueueOneJob(env, id, store);
    const pending = [];
    await worker.scheduled({}, env, { waitUntil: (p) => pending.push(p) });
    await Promise.all(pending);
    assert.equal(startTimes.length, 3);
    // Allow a small timer jitter margin while still proving spacing was enforced.
    assert.ok(startTimes[1] - startTimes[0] >= 180, `gap 1->0 was ${startTimes[1] - startTimes[0]}ms`);
    assert.ok(startTimes[2] - startTimes[1] >= 180, `gap 2->1 was ${startTimes[2] - startTimes[1]}ms`);
    assert.ok(peak >= 2, `expected concurrent responses, got peak=${peak}`);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("scheduled() keeps Google 5xx retries within the shared route TPM budget", async () => {
  const catalog = structuredClone(CATALOG);
  Object.assign(catalog.routes_by_id["route-a"], {
    rpm: 6000,
    tpm: 225000,
    max_jobs_per_bundle: 3,
  });
  const store = new Map();
  const originalFetch = globalThis.fetch;
  const inner = fakeFetch(store);
  let providerCalls = 0;
  globalThis.fetch = async (input, init) => {
    const url = String(input?.url ?? input);
    if (new URL(url).host !== B2_HOST) {
      providerCalls += 1;
      return new Response(JSON.stringify({ error: { message: "unavailable" } }), {
        status: 503,
        headers: { "content-type": "application/json" },
      });
    }
    return inner(input, init);
  };
  try {
    const env = makeEnv({ DISPATCH_LIMITS_OVERRIDE: catalog },
      { DISPATCH_LIMITS_OVERRIDE: catalog, MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1" });
    const jobs = ["tpm-1", "tpm-2", "tpm-3"].map((id) => {
      store.set(`payloads/${id}/request.json`, JSON.stringify({
        model: "gemini/gemini-flash-lite",
        messages: [{ role: "user", content: "hi" }],
      }));
      return {
        id,
        idempotency_key: `key-${id}`,
        request_digest: `digest-${id}`,
        policy_json: JSON.stringify({ allowed_models: ["gemini/gemini-flash-lite"], allow_paid: false }),
        prompt_family: "tags",
        input_token_estimate: 70000,
        max_output_token_estimate: 200,
        payload_key: `payloads/${id}/request.json`,
      };
    });
    const req = new Request("http://localhost/v2/jobs:enqueue-batch", {
      method: "POST",
      headers: { "content-type": "application/json", authorization: "Bearer secret-token" },
      body: JSON.stringify({ jobs }),
    });
    const res = await worker.fetch(req, env);
    assert.equal(res.status, 200);
    const pending = [];
    await worker.scheduled({}, env, { waitUntil: (p) => pending.push(p) });
    await Promise.all(pending);
    // 3 * 70k = 210k fits in 225k TPM; any single retry would reach 280k and must be skipped.
    assert.equal(providerCalls, 3);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("scheduled() never shortens a shared retry barrier and rechecks it before retry", async () => {
  const catalog = structuredClone(CATALOG);
  Object.assign(catalog.routes_by_id["route-a"], { rpm: 6000, max_jobs_per_bundle: 3 });
  const store = new Map();
  const originalFetch = globalThis.fetch;
  const inner = fakeFetch(store);
  const startTimes = new Map();
  const seen = new Set();
  const t0 = Date.now();
  let setFirstBarrier;
  const firstBarrierSet = new Promise((resolve) => { setFirstBarrier = resolve; });
  const stubDo = {
    async claimDispatchWindow() {
      return {
        bundle_id: "b-barrier",
        execution_token: "tok",
        jobs: ["br-1", "br-2", "br-3"].map((id) => ({
          id,
          route_id: "route-a",
          lease_token: `lease-${id}`,
          payload_key: `payloads/${id}/request.json`,
          wait_ms: 0,
          min_inter_request_gap_ms: 0,
          input_token_estimate: 100,
          max_output_token_estimate: 50,
          attempt_ordinal: 1,
        })),
      };
    },
    async authorizeRetry(jobId) {
      // First 429 sets a 1200ms barrier; wait until it has returned before giving the second 429
      // an earlier 200ms deadline so the shorter authorization must not overwrite the longer one.
      if (jobId === "br-1") {
        const res = { authorized: true, retry_not_before: t0 + 1200 };
        setTimeout(setFirstBarrier, 0);
        return res;
      }
      if (jobId === "br-2") {
        await firstBarrierSet;
        return { authorized: true, retry_not_before: t0 + 200 };
      }
      return { authorized: false };
    },
    async completePartial() { return { ok: true }; },
    async completeBatch() { return { ok: true }; },
  };
  const env = {
    ...makeEnv({ DISPATCH_LIMITS_OVERRIDE: catalog },
      { DISPATCH_LIMITS_OVERRIDE: catalog, MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1" }),
    LLM_SCHEDULER: { getByName: () => stubDo },
  };
  globalThis.fetch = async (input, init) => {
    const url = String(input?.url ?? input);
    if (new URL(url).host !== B2_HOST) {
      const body = JSON.parse(init.body);
      const id = body.messages[0].content;
      const list = startTimes.get(id) || [];
      list.push(Date.now());
      startTimes.set(id, list);
      if (!seen.has(id) && (id === "br-1" || id === "br-2")) {
        seen.add(id);
        return new Response(JSON.stringify({ error: { message: "rate limited" } }), {
          status: 429,
          headers: { "content-type": "application/json", "retry-after": "1" },
        });
      }
      return new Response(JSON.stringify({
        choices: [{ message: { content: "ok" }, finish_reason: "stop" }],
        usage: { prompt_tokens: 10, completion_tokens: 2 },
      }), { status: 200, headers: { "content-type": "application/json" } });
    }
    return inner(input, init);
  };
  try {
    for (const id of ["br-1", "br-2", "br-3"]) {
      store.set(`payloads/${id}/request.json`, JSON.stringify({
        model: "gemini/gemini-flash-lite",
        messages: [{ role: "user", content: id }],
      }));
    }
    const pending = [];
    await worker.scheduled({}, env, { waitUntil: (p) => pending.push(p) });
    await Promise.all(pending);
    for (const id of ["br-1", "br-2"]) {
      const attempts = startTimes.get(id);
      assert.equal(attempts.length, 2, `${id} should have retried once`);
      assert.ok(attempts[1] >= t0 + 1150,
        `${id} retried too early at +${attempts[1] - t0}ms (expected >= 1150ms)`);
    }
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("scheduled() skips 429 retry over shared TPM budget and refunds attempt increment", async () => {
  const catalog = structuredClone(CATALOG);
  Object.assign(catalog.routes_by_id["route-a"], {
    rpm: 6000,
    tpm: 225000,
    max_jobs_per_bundle: 3,
  });
  const store = new Map();
  const originalFetch = globalThis.fetch;
  const inner = fakeFetch(store);
  let providerCalls = 0;
  globalThis.fetch = async (input, init) => {
    const url = String(input?.url ?? input);
    if (new URL(url).host !== B2_HOST) {
      providerCalls += 1;
      return new Response(JSON.stringify({ error: { message: "rate limited" } }), {
        status: 429,
        headers: { "content-type": "application/json", "retry-after": "1" },
      });
    }
    return inner(input, init);
  };
  try {
    const env = makeEnv({ DISPATCH_LIMITS_OVERRIDE: catalog },
      { DISPATCH_LIMITS_OVERRIDE: catalog, MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1" });
    const jobs = ["r429-1", "r429-2", "r429-3"].map((id) => {
      store.set(`payloads/${id}/request.json`, JSON.stringify({
        model: "gemini/gemini-flash-lite",
        messages: [{ role: "user", content: "hi" }],
      }));
      return {
        id,
        idempotency_key: `key-${id}`,
        request_digest: `digest-${id}`,
        policy_json: JSON.stringify({ allowed_models: ["gemini/gemini-flash-lite"], allow_paid: false }),
        prompt_family: "tags",
        input_token_estimate: 70000,
        max_output_token_estimate: 200,
        payload_key: `payloads/${id}/request.json`,
      };
    });
    const req = new Request("http://localhost/v2/jobs:enqueue-batch", {
      method: "POST",
      headers: { "content-type": "application/json", authorization: "Bearer secret-token" },
      body: JSON.stringify({ jobs }),
    });
    const res = await worker.fetch(req, env);
    assert.equal(res.status, 200);
    const pending = [];
    await worker.scheduled({}, env, { waitUntil: (p) => pending.push(p) });
    await Promise.all(pending);
    // 3 * 70k = 210k fits in 225k TPM; any 429 retry would reach 280k and must not start.
    assert.equal(providerCalls, 3);
    const sql = env.LLM_SCHEDULER.getByName()._getSql();
    const rows = [...sql.exec(
      "SELECT id, attempts FROM jobs WHERE id IN ('r429-1', 'r429-2', 'r429-3') ORDER BY id"
    )];
    // Each job started once; authorizeRetry's unused attempt increment must be refunded.
    assert.deepEqual(rows.map((r) => ({ id: r.id, attempts: r.attempts })), [
      { id: "r429-1", attempts: 1 },
      { id: "r429-2", attempts: 1 },
      { id: "r429-3", attempts: 1 },
    ]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("scheduled() refunds unused retry authorization when shared barrier exceeds deadline", async () => {
  const catalog = structuredClone(CATALOG);
  Object.assign(catalog.routes_by_id["route-a"], { rpm: 6000, max_jobs_per_bundle: 2 });
  const store = new Map();
  const originalFetch = globalThis.fetch;
  const inner = fakeFetch(store);
  const completedResults = [];
  const t0 = Date.now();
  let setFirstBarrier;
  const firstBarrierSet = new Promise((resolve) => { setFirstBarrier = resolve; });
  let rf1AuthCalls = 0;
  let rf2AuthCalls = 0;
  const stubDo = {
    async claimDispatchWindow() {
      return {
        bundle_id: "b-refund",
        execution_token: "tok",
        jobs: ["rf-1", "rf-2"].map((id) => ({
          id,
          route_id: "route-a",
          lease_token: `lease-${id}`,
          payload_key: `payloads/${id}/request.json`,
          wait_ms: 0,
          // Gap of 600ms means once rf-2 starts its authorized retry at +2600ms, rf-1's next
          // permitted start (+3200ms) is past the 3000ms bundle deadline.
          min_inter_request_gap_ms: 600,
          input_token_estimate: 100,
          max_output_token_estimate: 50,
          attempt_ordinal: 1,
        })),
      };
    },
    async authorizeRetry(jobId) {
      if (jobId === "rf-1") {
        rf1AuthCalls += 1;
        if (rf1AuthCalls > 1) return { authorized: false };
        const res = { authorized: true, retry_not_before: t0 + 100 };
        setTimeout(setFirstBarrier, 0);
        return res;
      }
      rf2AuthCalls += 1;
      if (rf2AuthCalls > 1) return { authorized: false };
      await firstBarrierSet;
      return { authorized: true, retry_not_before: t0 + 2600 };
    },
    async completePartial(_b, _t, results) { completedResults.push(...results); return { ok: true }; },
    async completeBatch(_b, _t, results) { completedResults.push(...results); return { ok: true }; },
  };
  const env = {
    ...makeEnv({
      DISPATCH_LIMITS_OVERRIDE: catalog,
      DISPATCH_WINDOW_SECONDS: "3",
      ESTIMATED_CALL_DURATION_CEILING_SECONDS: "1",
    }, { DISPATCH_LIMITS_OVERRIDE: catalog, MAX_JOBS_PER_ROUTE_PER_BUNDLE: "1" }),
    LLM_SCHEDULER: { getByName: () => stubDo },
  };
  let providerCalls = 0;
  globalThis.fetch = async (input, init) => {
    const url = String(input?.url ?? input);
    if (new URL(url).host !== B2_HOST) {
      providerCalls += 1;
      return new Response(JSON.stringify({ error: { message: "rate limited" } }), {
        status: 429,
        headers: { "content-type": "application/json", "retry-after": "1" },
      });
    }
    return inner(input, init);
  };
  try {
    for (const id of ["rf-1", "rf-2"]) {
      store.set(`payloads/${id}/request.json`, JSON.stringify({
        model: "gemini/gemini-flash-lite",
        messages: [{ role: "user", content: id }],
      }));
    }
    const pending = [];
    await worker.scheduled({}, env, { waitUntil: (p) => pending.push(p) });
    await Promise.all(pending);
    // Initial 2 calls + exactly 1 retry inside the window; the other job's authorized retry is
    // pushed past the bundle deadline by the 600ms spacing gap and must report unused auth.
    assert.equal(providerCalls, 3);
    const refunded = completedResults.filter((r) => r.unused_retry_authorization === true);
    assert.equal(refunded.length, 1);
    assert.equal(refunded[0].provider_status_code, 429);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("stats refuses no_route combined with another mode", async () => {
  const env = makeEnv();
  for (const other of ["detail", "routes"]) {
    const response = await handleRequest(new Request(
      `https://worker/v2/stats?no_route=1&${other}=1`,
      { headers: { authorization: "Bearer secret-token" } }), env);
    assert.equal(response.status, 400);
  }
});
