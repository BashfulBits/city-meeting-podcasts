// Kaggle ingest Worker (review/73 §4.2).
//
// A Kaggle kernel PUTs each finished transcript here. The Worker authenticates a run-scoped
// token, checks the (run, uid) pair against the manifest the control plane wrote to R2, and
// writes the bytes **write-once** to a staging key it derives itself -- the kernel never names a
// storage key. R2 verifies the SHA-256 while storing, so a corrupt or truncated upload is
// refused. The GitHub harvester validates staged objects and promotes them to their final
// content-addressed keys.

const TOKEN_VERSION = "v1";
const RUN_ID = /^[A-Za-z0-9_-]{6,64}$/;
const UID = /^[A-Za-z0-9._:@=+-]{1,200}$/;
const SHA256_HEX = /^[0-9a-f]{64}$/;
// The run summary rides on the reserved uid below; it is not an episode.
const RUN_UID = "_run";
const KINDS = Object.freeze({
  words: { ext: "words.json", type: "application/json", maxBytes: 64 * 1024 * 1024 },
  vtt: { ext: "vtt", type: "text/vtt; charset=utf-8", maxBytes: 16 * 1024 * 1024 },
  receipt: { ext: "receipt.json", type: "application/json", maxBytes: 64 * 1024 },
});
const MANIFEST_MAX_BYTES = 8 * 1024 * 1024;
const encoder = new TextEncoder();

function respond(status, body, extraHeaders = {}) {
  return new Response(`${JSON.stringify(body)}\n`, {
    status,
    headers: {
      "cache-control": "no-store",
      "content-type": "application/json; charset=utf-8",
      "x-content-type-options": "nosniff",
      ...extraHeaders,
    },
  });
}

function hex(buffer) {
  return [...new Uint8Array(buffer)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function unhex(text) {
  if (!/^(?:[0-9a-f]{2})+$/.test(text)) return null;
  const out = new Uint8Array(text.length / 2);
  for (let i = 0; i < out.length; i += 1) out[i] = parseInt(text.slice(i * 2, i * 2 + 2), 16);
  return out;
}

function hmacKey(secret, usage) {
  return crypto.subtle.importKey("raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, [
    usage,
  ]);
}

function tokenMessage(runId, expires) {
  return encoder.encode(`${TOKEN_VERSION}\n${runId}\n${expires}`);
}

/** Mint a run token: `v1.<expires-epoch-seconds>.<hmac-sha256 hex>`. Also used by tests; the
 * control plane implements the same format in Python (`citypods.compute.kaggle`). */
export async function mintToken(secret, runId, expiresEpochSeconds) {
  const signature = await crypto.subtle.sign(
    "HMAC",
    await hmacKey(secret, "sign"),
    tokenMessage(runId, expiresEpochSeconds),
  );
  return `${TOKEN_VERSION}.${expiresEpochSeconds}.${hex(signature)}`;
}

async function tokenValid(secret, runId, header, nowSeconds) {
  const match = /^Bearer (v1)\.(\d{1,12})\.([0-9a-f]{64})$/.exec(header || "");
  if (!match) return false;
  const expires = Number(match[2]);
  if (!Number.isSafeInteger(expires) || expires <= nowSeconds) return false;
  const signature = unhex(match[3]);
  if (!signature) return false;
  // crypto.subtle.verify compares in constant time.
  return crypto.subtle.verify(
    "HMAC",
    await hmacKey(secret, "verify"),
    signature,
    tokenMessage(runId, match[2]),
  );
}

async function manifestUids(bucket, runId) {
  const object = await bucket.get(`kaggle-runs/${runId}/manifest.json`);
  if (!object) return null;
  if (object.size > MANIFEST_MAX_BYTES) return null;
  try {
    const manifest = JSON.parse(await object.text());
    const uids = new Set();
    for (const item of manifest.items || []) {
      if (typeof item.uid === "string") uids.add(item.uid);
    }
    return uids;
  } catch {
    return null;
  }
}

function storedSha256(object) {
  const raw = object?.checksums?.sha256;
  if (!raw) return null;
  return typeof raw === "string" ? raw : hex(raw);
}

export async function handleRequest(request, env, nowMs = Date.now()) {
  const url = new URL(request.url);

  if (url.pathname === "/v1/health") {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return respond(405, { error: "method not allowed" }, { allow: "GET, HEAD" });
    }
    return respond(200, { ok: true });
  }

  const route = /^\/v1\/runs\/([^/]+)\/([^/]+)\/([^/]+)$/.exec(url.pathname);
  if (!route) return respond(404, { error: "not found" });
  if (request.method !== "PUT") {
    return respond(405, { error: "method not allowed" }, { allow: "PUT" });
  }
  const [, rawRunId, rawUid, kindName] = route;
  let runId;
  let uid;
  try {
    runId = decodeURIComponent(rawRunId);
    uid = decodeURIComponent(rawUid);
  } catch {
    return respond(404, { error: "not found" });
  }
  if (!RUN_ID.test(runId) || !UID.test(uid) || uid === "." || uid === ".." || !Object.hasOwn(KINDS, kindName)) {
    return respond(404, { error: "not found" });
  }
  if (!env.INGEST_SECRET || !env.STAGING) return respond(500, { error: "worker misconfigured" });

  // Authenticate before touching storage, so an unauthenticated caller learns nothing about runs.
  const authorized = await tokenValid(
    env.INGEST_SECRET,
    runId,
    request.headers.get("authorization"),
    Math.floor(nowMs / 1000),
  );
  if (!authorized) return respond(401, { error: "unauthorized" }, { "www-authenticate": "Bearer" });

  const kind = KINDS[kindName];
  if (uid === RUN_UID && kindName !== "receipt") return respond(404, { error: "not found" });

  const sha256 = (request.headers.get("x-content-sha256") || "").toLowerCase();
  if (!SHA256_HEX.test(sha256)) return respond(400, { error: "x-content-sha256 required" });
  const length = Number(request.headers.get("content-length"));
  if (!Number.isSafeInteger(length) || length <= 0) {
    return respond(411, { error: "content-length required" });
  }
  if (length > kind.maxBytes) return respond(413, { error: "too large", max_bytes: kind.maxBytes });

  if (uid !== RUN_UID) {
    const uids = await manifestUids(env.STAGING, runId);
    if (!uids) return respond(404, { error: "unknown run" });
    if (!uids.has(uid)) return respond(404, { error: "unknown item" });
  } else if (!(await env.STAGING.head(`kaggle-runs/${runId}/manifest.json`))) {
    return respond(404, { error: "unknown run" });
  }

  const key = `kaggle-runs/${runId}/${uid}.${kind.ext}`;
  let stored;
  try {
    stored = await env.STAGING.put(key, request.body, {
      sha256,
      httpMetadata: { contentType: kind.type },
      onlyIf: { etagDoesNotMatch: "*" },
    });
  } catch (error) {
    if (/checksum|sha-?256|digest/i.test(String(error?.message))) {
      return respond(422, { error: "checksum mismatch" });
    }
    return respond(503, { error: "storage unavailable" }, { "retry-after": "5" });
  }

  if (stored) return respond(201, { ok: true, key, bytes: length });

  // Precondition failed: the object already exists. Same bytes is an idempotent retry; different
  // bytes is refused so a good staged object can never be replaced.
  const existing = await env.STAGING.head(key);
  if (existing && storedSha256(existing) === sha256) {
    return respond(200, { ok: true, key, duplicate: true });
  }
  return respond(409, { error: "object exists with different content" });
}

export default {
  fetch(request, env) {
    return handleRequest(request, env);
  },
};
