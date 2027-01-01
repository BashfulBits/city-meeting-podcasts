import assert from "node:assert/strict";
import test from "node:test";

import { handleRequest } from "../src/index.js";
import { paceDelaySeconds, resetUsageCache } from "../src/stream.js";

const FILE = `sanantonio_${"a".repeat(32)}.mp4`;
const ENV = {
  PROXY_TOKEN: "test-secret",
  ANALYTICS_API_TOKEN: "analytics",
  ACCOUNT_ID: "account",
};
const base = `https://proxy.example/v1/stream/sanantonio/${FILE}`;

function get(url, env = ENV, fetchImpl) {
  resetUsageCache();
  return handleRequest(
    new Request(url, { headers: { authorization: "Bearer test-secret" } }),
    env,
    fetchImpl,
  );
}

function upstream({ requests = 0, pages = 0, segments = {} } = {}) {
  const fetched = [];
  const fetchImpl = async (url) => {
    fetched.push(url);
    if (url.includes("graphql")) {
      const account = {
        workersInvocationsAdaptive: [{ sum: { requests } }],
        pagesFunctionsInvocationsAdaptiveGroups: [{ sum: { requests: pages } }],
      };
      return Response.json({ data: { viewer: { accounts: [account] } } });
    }
    const name = url.split("/").pop();
    if (!(name in segments)) return new Response("", { status: 404 });
    const body = segments[name];
    return new Response(body, { headers: { "content-length": String(body.length) } });
  };
  return { fetched, fetchImpl };
}

test("joins segments, each prefixed with its length", async () => {
  const { fetchImpl } = upstream({ segments: { "media_3.ts": "abc", "media_4.ts": "de" } });
  const response = await get(`${base}/segments?from=3&count=2`, ENV, fetchImpl);
  assert.equal(response.status, 200);
  const bytes = new Uint8Array(await response.arrayBuffer());
  assert.deepEqual([...bytes], [0, 0, 0, 3, 97, 98, 99, 0, 0, 0, 2, 100, 101]);
});

test("a missing later segment breaks the response instead of shortening it", async () => {
  const { fetchImpl } = upstream({ segments: { "media_0.ts": "abc" } });
  const response = await get(`${base}/segments?from=0&count=2`, ENV, fetchImpl);
  await assert.rejects(response.arrayBuffer());
});

test("a missing first segment answers its status", async () => {
  const { fetchImpl } = upstream();
  const response = await get(`${base}/segments?from=0&count=1`, ENV, fetchImpl);
  assert.equal(response.status, 404);
});

test("relays any city's migrated recording", async () => {
  const other = base.replaceAll("sanantonio", "denton-tx");
  const { fetched, fetchImpl } = upstream({ segments: { "chunklist.m3u8": "#EXTM3U" } });
  const response = await get(`${other}/chunklist`, ENV, fetchImpl);
  assert.equal(response.status, 200);
  assert.match(fetched.at(-1), /swagitVideo\/denton-tx\/denton-tx_/);
});

test("refuses mismatched files and ranges without fetching", async () => {
  const urls = [
    base.replace("/sanantonio/", "/denton-tx/") + "/chunklist", // file of another tenant
    base.replace(FILE, "sanantonio_nothex.mp4") + "/chunklist",
    `${base}/segments?from=0&count=31`,
    `${base}/segments?from=-1&count=1`,
    `${base}/segments?from=0&count=1&url=x`,
    `${base}/chunklist?x=1`,
  ];
  for (const url of urls) {
    const { fetched, fetchImpl } = upstream();
    const response = await get(url, ENV, fetchImpl);
    assert.equal(response.status, 404, url);
    assert.deepEqual(fetched, [], url);
  }
});

test("stays shut when usage cannot be read", async () => {
  const { fetched, fetchImpl } = upstream();
  const response = await get(`${base}/chunklist`, { ...ENV, ANALYTICS_API_TOKEN: "" }, fetchImpl);
  assert.equal(response.status, 503);
  assert.deepEqual(fetched, []);
  const failing = await get(`${base}/chunklist`, ENV, async () =>
    Response.json({ errors: [{ message: "no" }] }),
  );
  assert.equal(failing.status, 503);
});

test("counts Pages Functions against the same allowance", async () => {
  // 90,000 is the most the pace ever allows, so this refuses at any time of day.
  const { fetchImpl } = upstream({ requests: 1_000, pages: 90_000 });
  const response = await get(`${base}/chunklist`, ENV, fetchImpl);
  assert.equal(response.status, 429);
});

test("backs off above 90% of the straight-line pace", async () => {
  const { fetched, fetchImpl } = upstream({ requests: 95_000 });
  const response = await get(`${base}/chunklist`, ENV, fetchImpl);
  assert.equal(response.status, 429);
  assert.match(response.headers.get("retry-after"), /^[1-9]\d*$/);
  assert.equal(fetched.length, 1);

  const noon = 12 * 3600 * 1000;
  assert.equal(paceDelaySeconds(45_000, 100_000, noon), 0);
  assert.equal(paceDelaySeconds(54_000, 100_000, noon), 2.4 * 3600);
  assert.equal(paceDelaySeconds(99_000, 100_000, noon), 12 * 3600);
});

test("cancels prefetched segment bodies and registers waitUntil when a later segment fails", async () => {
  const cancelled = [];
  const waited = [];
  const ctx = { waitUntil: (promise) => waited.push(promise) };
  const fetchImpl = async (url) => {
    if (url.includes("graphql")) {
      const account = {
        workersInvocationsAdaptive: [{ sum: { requests: 0 } }],
        pagesFunctionsInvocationsAdaptiveGroups: [{ sum: { requests: 0 } }],
      };
      return Response.json({ data: { viewer: { accounts: [account] } } });
    }
    const name = url.split("/").pop();
    if (name === "media_1.ts") return new Response("", { status: 404 });
    const payload = new TextEncoder().encode("abc");
    const body = new ReadableStream({
      start(controller) {
        if (name === "media_0.ts") {
          controller.enqueue(payload);
          controller.close();
        }
      },
      cancel() {
        cancelled.push(name);
      },
    });
    return new Response(body, { headers: { "content-length": String(payload.length) } });
  };
  resetUsageCache();
  const response = await handleRequest(
    new Request(`${base}/segments?from=0&count=3`, {
      headers: { authorization: "Bearer test-secret" },
    }),
    ENV,
    fetchImpl,
    ctx,
  );
  assert.equal(response.status, 200);
  await assert.rejects(response.arrayBuffer());
  assert.equal(waited.length, 1);
  await waited[0];
  assert.deepEqual(cancelled, ["media_2.ts"]);
});

test("aborts the response before waiting for an unresolved prefetch to settle", async () => {
  const waited = [];
  const ctx = { waitUntil: (promise) => waited.push(promise) };
  let releasePrefetch;
  const cancelled = [];
  const fetchImpl = async (url) => {
    if (url.includes("graphql")) {
      const account = {
        workersInvocationsAdaptive: [{ sum: { requests: 0 } }],
        pagesFunctionsInvocationsAdaptiveGroups: [{ sum: { requests: 0 } }],
      };
      return Response.json({ data: { viewer: { accounts: [account] } } });
    }
    const name = url.split("/").pop();
    if (name === "media_1.ts") return new Response("", { status: 404 });
    if (name === "media_2.ts") {
      await new Promise((resolve) => {
        releasePrefetch = resolve;
      });
    }
    const payload = new TextEncoder().encode("abc");
    const body = new ReadableStream({
      start(controller) {
        if (name === "media_0.ts") {
          controller.enqueue(payload);
          controller.close();
        }
      },
      cancel() {
        cancelled.push(name);
      },
    });
    return new Response(body, { headers: { "content-length": String(payload.length) } });
  };
  resetUsageCache();
  const response = await handleRequest(
    new Request(`${base}/segments?from=0&count=3`, {
      headers: { authorization: "Bearer test-secret" },
    }),
    ENV,
    fetchImpl,
    ctx,
  );
  assert.equal(response.status, 200);
  // Rejects while media_2.ts is still unresolved.
  await assert.rejects(response.arrayBuffer());
  assert.equal(typeof releasePrefetch, "function");
  assert.deepEqual(cancelled, []);
  releasePrefetch();
  await waited[0];
  assert.deepEqual(cancelled, ["media_2.ts"]);
});
