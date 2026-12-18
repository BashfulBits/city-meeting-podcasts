import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";

import { handleRequest, mintToken } from "../src/index.js";

const SECRET = "test-ingest-secret";
const RUN = "run-20261219-abcdef";
const UID = "src1:episode-42";
const NOW_MS = 1_800_000_000_000;
const NOW_S = NOW_MS / 1000;

const sha = (body) => createHash("sha256").update(body).digest("hex");

class FakeBucket {
  constructor() {
    this.objects = new Map();
    this.failNextPut = false;
  }

  async get(key) {
    const object = this.objects.get(key);
    if (!object) return null;
    return { size: object.body.length, text: async () => object.body.toString("utf8") };
  }

  async head(key) {
    const object = this.objects.get(key);
    return object ? { checksums: { sha256: object.sha256 } } : null;
  }

  async put(key, body, options) {
    if (this.failNextPut) {
      this.failNextPut = false;
      throw new Error("internal error");
    }
    if (options?.onlyIf?.etagDoesNotMatch === "*" && this.objects.has(key)) return null;
    const bytes = Buffer.from(typeof body === "string" ? body : await new Response(body).arrayBuffer());
    if (options?.sha256 && sha(bytes) !== options.sha256) {
      throw new Error("put: The SHA-256 checksum you specified did not match (10037)");
    }
    this.objects.set(key, { body: bytes, sha256: sha(bytes), options });
    return { key };
  }

  seedManifest(runId, uids) {
    const body = Buffer.from(JSON.stringify({ items: uids.map((uid) => ({ uid })) }));
    this.objects.set(`kaggle-runs/${runId}/manifest.json`, { body, sha256: sha(body) });
  }
}

function setup(uids = [UID]) {
  const bucket = new FakeBucket();
  bucket.seedManifest(RUN, uids);
  return { bucket, env: { INGEST_SECRET: SECRET, STAGING: bucket } };
}

async function put({ env, body = "WEBVTT\n", kind = "vtt", uid = UID, run = RUN, headers = {}, token }) {
  const bearer = token ?? (await mintToken(SECRET, run, NOW_S + 3600));
  const bytes = Buffer.from(body);
  return handleRequest(
    new Request(`https://ingest.example/v1/runs/${run}/${encodeURIComponent(uid)}/${kind}`, {
      method: "PUT",
      body: bytes,
      headers: {
        authorization: `Bearer ${bearer}`,
        "content-length": String(bytes.length),
        "x-content-sha256": sha(bytes),
        ...headers,
      },
    }),
    env,
    NOW_MS,
  );
}

test("health needs no auth", async () => {
  const response = await handleRequest(new Request("https://ingest.example/v1/health"), {}, NOW_MS);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { ok: true });
});

test("token matches the literal vector the Python control plane also asserts", async () => {
  // Independently computed: hmac.new(b"secret", b"v1\nrun-abcdef\n1800003600", sha256).hexdigest()
  assert.equal(
    await mintToken("secret", "run-abcdef", 1_800_003_600),
    "v1.1800003600.ae8c1d3b9963ef864249187e60f3743d231620390a2ccd86cb85d40e9fc468a6",
  );
  assert.notEqual(
    await mintToken("secret", "run-abcdeg", 1_800_003_600),
    await mintToken("secret", "run-abcdef", 1_800_003_600),
  );
});

test("a valid PUT is stored write-once under a key the Worker derives", async () => {
  const { bucket, env } = setup();
  const response = await put({ env, body: "WEBVTT\n\n00:00.000 --> 00:01.000\nhi\n" });
  assert.equal(response.status, 201);
  const stored = bucket.objects.get(`kaggle-runs/${RUN}/${UID}.vtt`);
  assert.ok(stored);
  assert.equal(stored.options.httpMetadata.contentType, "text/vtt; charset=utf-8");
});

test("rejects missing, malformed, expired and wrong-run tokens before reading storage", async () => {
  const { bucket, env } = setup();
  let reads = 0;
  const original = bucket.get.bind(bucket);
  bucket.get = async (key) => {
    reads += 1;
    return original(key);
  };
  const expired = await mintToken(SECRET, RUN, NOW_S - 1);
  const otherRun = await mintToken(SECRET, "run-zzzzzzzz", NOW_S + 3600);
  const wrongSecret = await mintToken("nope", RUN, NOW_S + 3600);
  for (const token of ["garbage", expired, otherRun, wrongSecret]) {
    const response = await put({ env, token });
    assert.equal(response.status, 401);
    assert.equal(response.headers.get("www-authenticate"), "Bearer");
  }
  const none = await handleRequest(
    new Request(`https://ingest.example/v1/runs/${RUN}/${UID}/vtt`, { method: "PUT", body: "x" }),
    env,
    NOW_MS,
  );
  assert.equal(none.status, 401);
  assert.equal(reads, 0);
  assert.equal(bucket.objects.size, 1); // only the manifest
});

test("a uid or run that is not in the manifest is refused", async () => {
  const { env } = setup();
  assert.equal((await put({ env, uid: "src1:other" })).status, 404);
  assert.equal((await put({ env, run: "run-unknown-1", uid: UID })).status, 404);
});

test("path tricks never reach storage", async () => {
  const { bucket, env } = setup([".."]);
  for (const uid of ["..", ".", "a/b", "a%2F..%2Fb"]) {
    const response = await put({ env, uid });
    assert.ok([404].includes(response.status), `${uid} -> ${response.status}`);
  }
  assert.equal(bucket.objects.size, 1);
});

test("unknown kind and wrong method are refused", async () => {
  const { env } = setup();
  assert.equal((await put({ env, kind: "audio" })).status, 404);
  for (const inherited of ["constructor", "toString", "__proto__", "hasOwnProperty"]) {
    assert.equal((await put({ env, kind: inherited })).status, 404, inherited);
  }
  const get = await handleRequest(
    new Request(`https://ingest.example/v1/runs/${RUN}/${UID}/vtt`),
    env,
    NOW_MS,
  );
  assert.equal(get.status, 405);
});

test("size caps and required headers", async () => {
  const { env } = setup();
  const big = await put({ env, kind: "receipt", body: "x".repeat(64 * 1024 + 1) });
  assert.equal(big.status, 413);
  const missingSha = await put({ env, headers: { "x-content-sha256": "" } });
  assert.equal(missingSha.status, 400);
  const badSha = await put({ env, headers: { "x-content-sha256": "zz" } });
  assert.equal(badSha.status, 400);
});

test("a checksum mismatch is refused and nothing is stored", async () => {
  const { bucket, env } = setup();
  const response = await put({ env, headers: { "x-content-sha256": "0".repeat(64) } });
  assert.equal(response.status, 422);
  assert.equal(bucket.objects.has(`kaggle-runs/${RUN}/${UID}.vtt`), false);
});

test("a retry with the same bytes is idempotent; different bytes cannot replace", async () => {
  const { bucket, env } = setup();
  assert.equal((await put({ env, body: "first" })).status, 201);
  const again = await put({ env, body: "first" });
  assert.equal(again.status, 200);
  assert.equal((await again.json()).duplicate, true);
  const different = await put({ env, body: "second" });
  assert.equal(different.status, 409);
  assert.equal(bucket.objects.get(`kaggle-runs/${RUN}/${UID}.vtt`).body.toString(), "first");
});

test("the reserved run uid accepts only a summary receipt", async () => {
  const { env } = setup();
  assert.equal((await put({ env, uid: "_run", kind: "receipt", body: "{}" })).status, 201);
  assert.equal((await put({ env, uid: "_run", kind: "vtt" })).status, 404);
});

test("a storage failure is retryable", async () => {
  const { bucket, env } = setup();
  bucket.failNextPut = true;
  const response = await put({ env });
  assert.equal(response.status, 503);
  assert.equal(response.headers.get("retry-after"), "5");
  assert.equal((await put({ env })).status, 201);
});
