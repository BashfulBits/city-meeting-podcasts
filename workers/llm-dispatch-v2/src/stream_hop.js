/**
 * Isolated self-binding fetch hop for streamed raw-SSE provider calls (review/75).
 *
 * The cron (`scheduled`) handler runs every lane of a bundle in one Worker invocation. Buffering a
 * 4.5 MB raw SSE reply, parsing its tail, and SigV4-signing the B2 PUT costs ~10-14 ms CPU — fine
 * on its own, but stacking it on top of a multi-lane cron tick (already ~14 ms for 5 non-streaming
 * jobs) risks exceeding the 20 ms peak CPU budget.
 *
 * When `env.PLACED_EGRESS` and `env.BEARER_TOKEN` are present, `callAiGateway` sends each
 * `stream_response` chat call through this Worker's own fetch handler (`/__stream_call`) over the
 * existing `PLACED_EGRESS` self-binding. The hop runs ONLY when a streamed call is made, does the
 * upstream fetch + tail parse + B2 PUT inside its own isolated CPU budget, and returns a tiny JSON
 * summary so the cron Worker runs all normal error handling, 429 retry/backoff, and settlement.
 *
 * Auth and SSRF gating mirror `placed_egress.js`: constant-time bearer check, POST only, HTTPS
 * allowlist (`gateway.ai.cloudflare.com`), and strict `results/<id>/<lease>.sse` key validation.
 */

import { MAX_STREAM_BYTES, parseChatStreamTail, observedTokens } from "./gateway.js";

export const STREAM_HOP_PATH = "/__stream_call";
export const STREAM_TARGET_HEADER = "x-citypods-stream-target";
export const STREAM_AUTH_HEADER = "x-citypods-stream-auth";
export const STREAM_RESULT_KEY_HEADER = "x-citypods-stream-result-key";
export const STREAM_PUT_TIMEOUT_HEADER = "x-citypods-stream-put-timeout-ms";

const ALLOWED_TARGET_HOSTS = new Set(["gateway.ai.cloudflare.com"]);
const RESULT_KEY_RE = /^results\/[A-Za-z0-9-]{1,128}\/[A-Za-z0-9-]{1,128}\.sse$/;
const MAX_ERROR_BODY_CHARS = 4096;
const FORWARDED_HEADERS = [
  "content-type",
  "retry-after",
  "x-ratelimit-reset-requests",
  "x-ratelimit-reset-tokens",
  "x-ratelimit-remaining-requests",
  "x-ratelimit-remaining-tokens",
  "cf-aig-log-id",
  "cf-ray",
];

function allowedStreamTarget(value, env) {
  let url;
  try {
    url = new URL(value);
  } catch {
    return null;
  }
  if (url.protocol !== "https:" || url.username || url.password || url.port) return null;
  if (ALLOWED_TARGET_HOSTS.has(url.hostname)) return url;
  const customBase = String(env?.AI_GATEWAY_BASE_URL || "").trim();
  if (customBase) {
    try {
      const parsedBase = new URL(customBase);
      if (parsedBase.protocol === "https:" && parsedBase.hostname === url.hostname) return url;
    } catch {
      // Invalid override URL: fail closed.
    }
  }
  return null;
}

export function usesStreamHop(env, url, resultKey) {
  return (
    String(env?.STREAM_HOP_ENABLED ?? "1") !== "0" &&
    Boolean(env?.PLACED_EGRESS && env?.BEARER_TOKEN) &&
    Boolean(resultKey && RESULT_KEY_RE.test(resultKey)) &&
    allowedStreamTarget(url, env) !== null
  );
}

async function sameSecret(expected, given) {
  const enc = new TextEncoder();
  const a = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(expected)));
  const b = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(given)));
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) diff |= a[i] ^ b[i];
  return diff === 0;
}

function pickHeaders(headers) {
  const out = {};
  for (const name of FORWARDED_HEADERS) {
    const value = headers.get(name);
    if (value !== null) out[name] = value;
  }
  return out;
}

/**
 * Caller side (from `callAiGateway`): sends one streamed chat request to the isolated hop and
 * returns `{ status, ok, body, headers, parseError, correlationId, rawStreamStored, resultKey }`.
 */
export async function callStreamHop(env, url, init, { resultKey, putTimeoutMs }) {
  const headers = new Headers(init.headers);
  headers.set(STREAM_TARGET_HEADER, url);
  headers.set(STREAM_AUTH_HEADER, env.BEARER_TOKEN);
  headers.set(STREAM_RESULT_KEY_HEADER, resultKey);
  if (Number.isFinite(putTimeoutMs) && putTimeoutMs > 0) {
    headers.set(STREAM_PUT_TIMEOUT_HEADER, String(Math.round(putTimeoutMs)));
  }
  const reply = await env.PLACED_EGRESS.fetch(`https://stream-hop.internal${STREAM_HOP_PATH}`, {
    ...init,
    headers,
  });
  const payload = await reply.json();
  if (payload?.hop_error) {
    const err = new Error(payload.hop_error);
    err.b2WriteFailed = payload.hop_error === "b2_write_failed";
    err.status = payload.status ?? null;
    err.correlationId = payload.correlationId ?? null;
    err.usage = payload.usage ?? null;
    throw err;
  }
  return {
    status: payload.status,
    ok: payload.ok,
    body: payload.body,
    headers: new Headers(payload.headers || {}),
    parseError: payload.parseError ? new Error(payload.parseError) : null,
    correlationId: payload.correlationId ?? null,
    rawStream: null,
    rawStreamStored: payload.rawStreamStored === true,
    resultKey: payload.rawStreamStored ? resultKey : null,
    isStreamTail: payload.isStreamTail === true,
  };
}

/**
 * Callee side (in the fetch handler). Returns null for any non-hop path so normal routing runs.
 */
export async function handleStreamHop(
  request,
  env,
  { fetchImpl = fetch, b2Factory = null, maxBytes = MAX_STREAM_BYTES } = {}
) {
  const path = new URL(request.url).pathname;
  if (path !== STREAM_HOP_PATH) return null;
  const given = request.headers.get(STREAM_AUTH_HEADER) || "";
  if (
    request.method !== "POST" ||
    !env.BEARER_TOKEN ||
    !given ||
    !(await sameSecret(env.BEARER_TOKEN, given))
  ) {
    return new Response("not found", { status: 404 });
  }
  const target = allowedStreamTarget(request.headers.get(STREAM_TARGET_HEADER) || "", env);
  if (!target) {
    return new Response("stream target not allowed", { status: 400 });
  }
  const resultKey = request.headers.get(STREAM_RESULT_KEY_HEADER) || "";
  if (!RESULT_KEY_RE.test(resultKey)) {
    return new Response("invalid result key", { status: 400 });
  }
  const putTimeoutRaw = Number(request.headers.get(STREAM_PUT_TIMEOUT_HEADER));
  const putTimeoutMs = Number.isFinite(putTimeoutRaw) && putTimeoutRaw > 0 ? putTimeoutRaw : 30_000;

  const upstreamHeaders = new Headers(request.headers);
  for (const h of [
    STREAM_TARGET_HEADER,
    STREAM_AUTH_HEADER,
    STREAM_RESULT_KEY_HEADER,
    STREAM_PUT_TIMEOUT_HEADER,
    "host",
  ]) {
    upstreamHeaders.delete(h);
  }

  let upstream;
  try {
    upstream = await fetchImpl(target.toString(), {
      method: "POST",
      headers: upstreamHeaders,
      body: request.body,
      redirect: "manual",
      signal: request.signal,
    });
  } catch (err) {
    return Response.json(
      { hop_error: request.signal?.aborted ? "aborted" : String(err?.message || "fetch_failed") },
      { status: 502 }
    );
  }

  const forwardedHeaders = pickHeaders(upstream.headers);
  const correlationId =
    upstream.headers.get("cf-aig-log-id") || upstream.headers.get("cf-ray") || null;
  const contentType = upstream.headers.get("content-type") || "";

  if (!upstream.ok || !/text\/event-stream/i.test(contentType)) {
    const rawBody = await upstream.text();
    let body = null;
    let parseError = null;
    try {
      body = rawBody ? JSON.parse(rawBody) : null;
    } catch (err) {
      parseError = String(err?.message || "invalid_json");
      body = rawBody.slice(0, MAX_ERROR_BODY_CHARS);
    }
    return Response.json({
      status: upstream.status,
      ok: upstream.ok && parseError === null,
      body,
      parseError,
      headers: forwardedHeaders,
      correlationId,
      rawStreamStored: false,
      isStreamTail: false,
    });
  }

  const bytes = new Uint8Array(await upstream.arrayBuffer());
  if (bytes.byteLength > maxBytes) {
    return Response.json({ hop_error: "stream_too_large" }, { status: 502 });
  }
  let tail;
  try {
    tail = parseChatStreamTail(bytes);
  } catch (err) {
    return Response.json(
      { hop_error: String(err?.message || "stream_ended_early") },
      { status: 502 }
    );
  }

  // Skip uploading replies the cron Worker will immediately discard/retry.
  const finishReason = tail.body?.choices?.[0]?.finish_reason ?? null;
  const shouldStore =
    tail.rawStream !== null &&
    !tail.body?.error &&
    Array.isArray(tail.body?.choices) &&
    tail.body.choices.length > 0 &&
    finishReason !== "length" &&
    finishReason !== "content_filter";

  if (!shouldStore) {
    return Response.json({
      status: upstream.status,
      ok: true,
      body: tail.body,
      parseError: null,
      headers: forwardedHeaders,
      correlationId,
      rawStreamStored: false,
      isStreamTail: true,
    });
  }

  const b2 = b2Factory ? b2Factory(env) : null;
  if (!b2) {
    return Response.json(
      {
        hop_error: "b2_write_failed",
        status: upstream.status,
        correlationId,
        usage: observedTokens(tail.body),
      },
      { status: 502 }
    );
  }

  try {
    await b2.putBytes(resultKey, tail.rawStream, "text/event-stream; charset=utf-8", {
      timeoutMs: putTimeoutMs,
    });
  } catch (err) {
    console.error(`stream_hop: failed to write ${resultKey}`, err);
    return Response.json(
      {
        hop_error: "b2_write_failed",
        status: upstream.status,
        correlationId,
        usage: observedTokens(tail.body),
      },
      { status: 502 }
    );
  }

  return Response.json({
    status: upstream.status,
    ok: true,
    body: tail.body,
    parseError: null,
    headers: forwardedHeaders,
    correlationId,
    rawStreamStored: true,
    isStreamTail: true,
  });
}
