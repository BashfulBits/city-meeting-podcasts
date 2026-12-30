/**
 * Provider credential resolution and AI Gateway request construction for LLM Dispatch v2's
 * executor. Adapted from the retired v1 Worker's (llm-dispatch-proxy) resolveProviderCredentials/
 * upstreamRequestForRoute (per review/44 Phase 1's "extract only pure route-catalog selection and
 * response-normalization helpers from v1; do not fork provider credential logic without tests")
 * -- the account/API-key/Gateway-URL resolution here is the SAME logic, not a rewrite, just
 * re-keyed off v2's own route/job shapes instead of v1's queue record.
 */

import { COLO_HEADER, placedFetch, usesPlacedEgress } from "./placed_egress.js";
import { callStreamHop, usesStreamHop } from "./stream_hop.js";
import { apiShapeFor } from "./api_shapes.js";
import { routeInputTokenRatio, scaledInputTokens } from "./calibration.js";
import { shapeForRoute } from "./structured_output.js";

// Every real, provider-facing chat-completions field this Worker forwards -- everything else on
// the stored payload is dropped, not spread. Mirrors the retired v1 Worker's (llm-dispatch-proxy)
// own COPY_FIELDS exactly (that Worker's normalizeChatRequest() rebuilt its request object this
// same way, field-by-field, from the raw incoming HTTP body -- this module's own header comment
// claimed to share that logic without actually including this step, which is how the 2026-08-26
// incident below happened). `messages` is handled separately below since it's required, not
// optional like these.
const COPY_FIELDS = [
  "temperature",
  "top_p",
  "max_tokens",
  "max_completion_tokens",
  "response_format",
  "tools",
  "tool_choice",
  "seed",
  "presence_penalty",
  "frequency_penalty",
];

// Provider error bodies are small in practice, but a malformed upstream response must not make
// the executor retain an unbounded text body. This is only used for classification, not persisted.
const MAX_PROVIDER_ERROR_BODY_CHARS = 4096;

// A streamed reply that goes quiet this long is treated as stalled. BeatAPI's streams were never
// more than ~5 s apart in testing (2026-11-02); the 720 s response deadline still bounds the call.
export const STREAM_IDLE_MS = 60_000;
// Text kept while assembling a stream, so a runaway reply cannot grow without bound.
export const MAX_STREAM_CHARS = 8_000_000;
// Bytes decoded from the end of a raw SSE reply to read finish_reason, usage, [DONE], and errors.
export const STREAM_TAIL_BYTES = 8192;
// Raw byte ceiling for buffered SSE replies (64k tokens of BeatAPI SSE measured ~4.45 MB).
export const MAX_STREAM_BYTES = 8_000_000;

/**
 * Inspects only the trailing bytes of an OpenAI-style SSE chat reply so the Worker avoids parsing
 * every delta frame (review/75). Returns `{ body, rawStream }`: `rawStream` is the original bytes
 * for direct B2 storage (or null when a mid-stream `error` frame is returned as `body`). Throws
 * `stream_ended_early` when neither `[DONE]` nor `finish_reason` appears in the tail.
 */
export function parseChatStreamTail(bytes, { tailBytes = STREAM_TAIL_BYTES } = {}) {
  const start = Math.max(0, bytes.byteLength - tailBytes);
  const tail = new TextDecoder().decode(bytes.subarray(start));
  let id;
  let model;
  let created;
  let usage = null;
  let finishReason = null;
  let done = false;
  let errorBody = null;
  for (const line of tail.split(/\r?\n/)) {
    if (!line.startsWith("data:")) continue;
    const data = line.slice(5).replace(/^ /, "");
    if (!data) continue;
    if (data === "[DONE]") {
      done = true;
      continue;
    }
    let chunk;
    try {
      chunk = JSON.parse(data);
    } catch {
      continue; // first line of the tail window is usually cut
    }
    if (!chunk || typeof chunk !== "object") continue;
    if (chunk.error) {
      errorBody = { error: chunk.error };
      continue;
    }
    id ??= chunk.id;
    model ??= chunk.model;
    created ??= chunk.created;
    if (chunk.usage) usage = chunk.usage;
    const choice = chunk.choices?.[0];
    if (choice?.finish_reason) finishReason = choice.finish_reason;
  }
  if (errorBody) return { body: errorBody, rawStream: null };
  if (!done && !finishReason) throw new Error("stream_ended_early");
  return {
    body: {
      id,
      object: "chat.completion",
      created,
      model,
      choices: [{ index: 0, message: { role: "assistant", content: "" }, finish_reason: finishReason }],
      ...(usage ? { usage } : {}),
    },
    rawStream: bytes,
  };
}

/** Buffers one SSE response natively and extracts settlement metadata from its tail (review/75). */
export async function readChatStreamTail(
  response,
  { tailBytes = STREAM_TAIL_BYTES, maxBytes = MAX_STREAM_BYTES } = {}
) {
  const bytes = new Uint8Array(await response.arrayBuffer());
  if (bytes.byteLength > maxBytes) throw new Error("stream_too_large");
  return parseChatStreamTail(bytes, { tailBytes });
}

/**
 * Reads an OpenAI-style server-sent-event chat stream and rebuilds the single JSON reply a
 * non-streaming call returns, so nothing downstream needs to know the call was streamed. Parses
 * only the new tail of the buffer (linear in stream length). A mid-stream `error` object is
 * returned as the body, like a non-streaming error reply. Throws when the stream stalls, ends
 * before a finish reason or [DONE], or exceeds the size ceiling.
 */
export async function assembleChatStream(response, { idleMs = STREAM_IDLE_MS, maxChars = MAX_STREAM_CHARS } = {}) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let size = 0;
  let id;
  let model;
  let created;
  let usage = null;
  let finishReason = null;
  let done = false;
  let errorBody = null;
  let content = "";
  let reasoning = "";
  let reasoningKey = "reasoning_content";
  const toolCalls = [];

  const handle = (frame) => {
    const data = frame
      .split("\n")
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).replace(/^ /, ""))
      .join("\n");
    if (!data) return;
    if (data === "[DONE]") {
      done = true;
      return;
    }
    let chunk;
    try {
      chunk = JSON.parse(data);
    } catch {
      return;
    }
    if (chunk?.error) {
      errorBody = { error: chunk.error };
      return;
    }
    id ??= chunk.id;
    model ??= chunk.model;
    created ??= chunk.created;
    if (chunk.usage) usage = chunk.usage;
    const choice = chunk.choices?.[0];
    if (!choice) return;
    const delta = choice.delta || {};
    if (typeof delta.content === "string") content += delta.content;
    for (const key of ["reasoning_content", "reasoning"]) {
      if (typeof delta[key] === "string") {
        reasoningKey = key;
        reasoning += delta[key];
      }
    }
    for (const call of delta.tool_calls || []) {
      const slot = (toolCalls[call.index ?? 0] ??= { id: call.id, type: call.type || "function", function: { name: "", arguments: "" } });
      if (call.id) slot.id = call.id;
      if (call.function?.name) slot.function.name += call.function.name;
      if (call.function?.arguments) slot.function.arguments += call.function.arguments;
    }
    if (choice.finish_reason) finishReason = choice.finish_reason;
  };

  try {
    for (;;) {
      let timer;
      const idle = new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("stream_idle_timeout")), idleMs);
      });
      let step;
      try {
        step = await Promise.race([reader.read(), idle]);
      } finally {
        clearTimeout(timer);
      }
      if (step.done) break;
      size += step.value.byteLength;
      if (size > maxChars) throw new Error("stream_too_large");
      buffer += decoder.decode(step.value, { stream: true });
      let at;
      while ((at = buffer.search(/\r?\n\r?\n/)) >= 0) {
        const match = buffer.slice(at).match(/^\r?\n\r?\n/);
        handle(buffer.slice(0, at));
        buffer = buffer.slice(at + match[0].length);
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) handle(buffer);
  } catch (err) {
    await reader.cancel().catch(() => {});
    throw err;
  }
  if (errorBody) return errorBody;
  if (!done && !finishReason) throw new Error("stream_ended_early");
  const message = { role: "assistant", content };
  if (reasoning) message[reasoningKey] = reasoning;
  if (toolCalls.length) message.tool_calls = toolCalls.filter(Boolean);
  return {
    id,
    object: "chat.completion",
    created,
    model,
    choices: [{ index: 0, message, finish_reason: finishReason }],
    ...(usage ? { usage } : {}),
  };
}

/** Gemini's OpenAI-compatible endpoint sometimes wraps one error object in a one-element array. */
export function normalizeProviderBody(body) {
  return Array.isArray(body) ? body[0] : body;
}

/** Builds the actual provider request from a stored payload: remaps the logical model (e.g.
 * "gemini/gemini-flash-lite") to the route's real upstream_model string, and forwards only
 * COPY_FIELDS plus `messages` -- never the raw payload via a blind spread.
 *
 * Deliberately an allowlist, not a blocklist: citypods/compute/llm.py's `_payload()` builder is
 * shared with v1's synchronous transport, where policy fields (allow_paid, allow_batch,
 * submit_next, timeout_class, allowed_models, output_token_budget, deadline_at, ...) are expected
 * to ride alongside model/messages in the same dict -- v1's own ingress (normalizeChatRequest)
 * strips them back out before ever building an upstream request. v2 had no equivalent step: this
 * function used to spread the stored payload verbatim into the literal HTTP body sent to the
 * provider, so any policy field that ended up in a stored payload (as one call site did until
 * fixed in citypods/compute/llm.py) became a literal field in that body -- Mistral and Groq both
 * correctly rejected it as an unrecognized field, a 100% dispatch failure invisible until AI
 * Gateway logging surfaced it. An allowlist here means that class of bug can only ever produce an
 * inert extra key that gets silently dropped, not a live incident -- and it retroactively repairs
 * every payload already sitting in B2 from before the write-side fix, since this reads fresh at
 * dispatch time rather than a cached copy: nothing needs to be re-enqueued or backfilled. */
/**
 * The output budget actually sent. A payload marked `max_tokens_mode: "route_max"` sends the
 * route's own output limit, bounded by the input room the route leaves, instead of the job's
 * `max_tokens` -- which then serves only as the scheduling reservation. `max_tokens` truncates, it
 * never shortens an answer, so a budget below what the model needs only produces an empty or cut
 * reply; the lane's reservation still keeps small-TPM routes schedulable.
 */
// The most output a "route_max" job is ever sent, whatever the route allows: a runaway reasoning
// loop should stop at a length limit and be reported, not run to MAX_RESPONSE_SECONDS. Twin of
// citypods/compute/llm_policy.py MAX_ROUTE_OUTPUT_TOKENS.
export const MAX_ROUTE_OUTPUT_TOKENS = 65536;

export function outputTokensForRoute(payload, route, inputTokens) {
  const requested = Number(payload?.max_tokens) || 0;
  if (payload?.max_tokens_mode !== "route_max") return requested || undefined;
  const outputLimit = Math.min(Number(route?.output_context_limit) || 0, MAX_ROUTE_OUTPUT_TOKENS);
  if (!outputLimit) return requested || undefined;
  const inputLimit = Number(route?.input_context_limit) || 0;
  if (!inputLimit || !inputTokens) return outputLimit;
  // `inputTokens` is a raw chars/4 estimate of the messages sent; the room is in the route's units.
  const room = inputLimit - scaledInputTokens(inputTokens, routeInputTokenRatio(route));
  // No room left: keep the job's own figure and let the provider reject the oversized request.
  return room > 0 ? Math.min(outputLimit, room) : requested || undefined;
}

function contentChars(messages) {
  return (messages || []).reduce((sum, message) => sum + String(message?.content ?? "").length, 0);
}

export function upstreamRequestForRoute(payload, route, { inputTokens = 0, reasoningLevel = null } = {}) {
  const request = { model: route.upstream_model, messages: payload?.messages, stream: false };
  for (const field of COPY_FIELDS) {
    if (payload && payload[field] !== undefined) {
      request[field] = payload[field];
    }
  }
  let sentInputTokens = Number(inputTokens) || 0;
  if (payload?.structured_output) {
    const shaped = shapeForRoute(payload.messages, payload.structured_output, route);
    request.messages = shaped.messages;
    delete request.response_format;
    if (shaped.responseFormat) request.response_format = shaped.responseFormat;
    // A route that takes the schema in its prompt receives more input than the job estimated.
    const added = contentChars(shaped.messages) - contentChars(payload.messages);
    if (sentInputTokens && added > 0) sentInputTokens += Math.ceil(added / 4);
  }
  const maxTokens = outputTokensForRoute(payload, route, sentInputTokens);
  if (maxTokens) request.max_tokens = maxTokens;
  // A lane can set a reasoning level per model (llm_lanes[...].reasoning); the route says how its
  // provider expresses that level (reasoning_controls). No level, or a level the route does not
  // declare, sends the provider's default.
  const controls = reasoningLevel ? route?.reasoning_controls?.[reasoningLevel] : null;
  if (controls && typeof controls === "object") Object.assign(request, controls);
  // A schema-only job (review/48 R10) is shaped here for THIS route's method: the producer could
  // not know which route in the pool would serve it. A legacy payload that already carries a
  // response_format (jobs staged before this change) is forwarded as it always was.
  // Provider controls this route always sends (compile-validated allowlist, e.g. disabling
  // DeepSeek v4.1's thinking on NVIDIA). The route owns these, so they win over the payload.
  if (route?.request_params && typeof route.request_params === "object") {
    Object.assign(request, route.request_params);
  }
  return request;
}

/** Drops trailing "/" characters in linear time (a `/\/+$/` replace is polynomial on long runs). */
export function trimTrailingSlashes(value) {
  let end = value.length;
  while (end > 0 && value.charCodeAt(end - 1) === 47) end -= 1;
  return value.slice(0, end);
}

/** Resolves which account/API key to use, and whether this call goes through AI Gateway or
 * directly to the provider, exactly matching v1's own resolution order and error messages. */
export function resolveProviderCredentials(env, route, dispatchLimits) {
  const providerCfg = dispatchLimits.providers?.[route.provider];
  if (!providerCfg) {
    throw new Error(`no provider config compiled for provider ${route.provider}`);
  }
  const accounts = providerCfg.accounts || [];
  const account = route.account_id
    ? accounts.find((candidate) => candidate.id === route.account_id)
    : accounts[0];
  if (!account?.api_key_env) {
    throw new Error(`no account configured for provider ${route.provider} route ${route.route_id}`);
  }
  const apiKey = env[account.api_key_env];
  if (!apiKey) {
    throw new Error(`missing secret ${account.api_key_env} for provider ${route.provider}`);
  }

  const apiBase = trimTrailingSlashes(String(route.api_base || providerCfg.api_base || ""));
  if (!apiBase) {
    throw new Error(`no api_base configured for provider ${route.provider}`);
  }
  // A route may speak a different endpoint than its provider's chat path (BeatAPI's JEV route
  // posts to /systemone under the same base, review/53 PR1); `request_path` then replaces both the
  // direct chat path and the AI Gateway path for that route only.
  // `request_path` is the path under the AI Gateway provider base (as the provider's
  // `ai_gateway_chat_path` is). The direct URL puts it under the same base, read from the provider's
  // own chat URL: for BeatAPI that is `api_base` itself (`…/v1` + `/systemone`), for Google AI
  // Studio, whose `api_base` ends in `/v1beta/openai`, it is the host (`…` + `/v1beta/decisions`).
  const requestPath = typeof route.request_path === "string" && route.request_path ? route.request_path : null;
  const chatPath = route.chat_path || providerCfg.chat_path || "/v1/chat/completions";
  const providerChatUrl = `${apiBase}${chatPath}`;
  const gatewayChatPath = route.ai_gateway_chat_path || providerCfg.ai_gateway_chat_path;
  const directRequestBase = requestPath && gatewayChatPath && providerChatUrl.endsWith(gatewayChatPath)
    ? providerChatUrl.slice(0, providerChatUrl.length - gatewayChatPath.length)
    : apiBase;
  const directUrlString = requestPath ? `${directRequestBase}${requestPath}` : providerChatUrl;

  let parsedDirectUrl;
  try {
    parsedDirectUrl = new URL(directUrlString);
  } catch {
    throw new Error(`provider ${route.provider} api_base/chat_path is not a valid URL`);
  }
  if (parsedDirectUrl.protocol !== "https:") {
    throw new Error(`provider ${route.provider} api_base must use HTTPS`);
  }

  let url = directUrlString;
  let aiGatewayBase = trimTrailingSlashes(String(env?.AI_GATEWAY_BASE_URL || "").trim());
  if (!aiGatewayBase && env?.CLOUDFLARE_ACCOUNT_ID && env?.AI_GATEWAY_ID) {
    const accountId = String(env.CLOUDFLARE_ACCOUNT_ID).trim();
    const gatewayId = String(env.AI_GATEWAY_ID).trim();
    if (accountId && gatewayId) {
      aiGatewayBase = `https://gateway.ai.cloudflare.com/v1/${encodeURIComponent(accountId)}/${encodeURIComponent(gatewayId)}`;
    }
  }

  if (aiGatewayBase) {
    let parsedGateway;
    try {
      parsedGateway = new URL(aiGatewayBase);
    } catch {
      throw new Error("AI_GATEWAY_BASE_URL is not a valid URL");
    }
    if (parsedGateway.protocol !== "https:") {
      throw new Error("AI_GATEWAY_BASE_URL must use HTTPS");
    }
    const gatewaySlug = route.ai_gateway_slug || providerCfg.ai_gateway_slug || route.provider;
    const gatewayPath = requestPath
      ? `${requestPath}${parsedDirectUrl.search}`
      : gatewayChatPath
        ? `${gatewayChatPath}${parsedDirectUrl.search}`
        : `${parsedDirectUrl.pathname}${parsedDirectUrl.search}`;
    url = `${aiGatewayBase}/${gatewaySlug}${gatewayPath}`;
  }

  return {
    apiKey,
    url,
    upstreamModel: route.upstream_model,
    usesGateway: Boolean(aiGatewayBase),
    // One upstream try per dispatch unless the catalog says otherwise. The gateway's own default
    // (3 attempts) re-sends the prompt outside the Worker's quota ledger: one refused call cost up
    // to three of a route's daily requests and three prompts against its tokens per minute.
    aiGatewayMaxAttempts:
      route.ai_gateway_max_attempts ?? providerCfg.ai_gateway_max_attempts ?? 1,
    // Revert a provider to plain request/response by removing `stream_response` from its block
    // in config/provider_limits.yml (or set a route's `stream_response: false`) and recompiling.
    streamResponse: (route.stream_response ?? providerCfg.stream_response) === true,
  };
}

/**
 * Sends one chat-completion call for a claimed job. Returns { status, ok, body, usage,
 * correlationId } -- never throws for a normal (even non-2xx) provider response; only network-
 * level failures (abort, DNS, TLS) throw, which the caller maps to a retryable/terminal outcome
 * itself.
 */
export async function callAiGateway({
  env,
  route,
  payload,
  dispatchLimits,
  idempotencyKey,
  signal,
  shaping,
  metadata = null,
  onRequestStart,
  streamResultKey = null,
  streamPutTimeoutMs = null,
}) {
  let creds;
  try {
    creds = resolveProviderCredentials(env, route, dispatchLimits);
  } catch (err) {
    // The route's setup, not the job: the caller lets the job wait for it.
    err.routeUnconfigured = true;
    throw err;
  }
  const shape = apiShapeFor(route);
  let upstreamPayload;
  try {
    upstreamPayload = shape.buildRequest(payload, route, shaping);
  } catch (err) {
    // Nothing is sent, so no gateway or attempt log would say why the call failed. A builder's
    // message names the route and the missing field, never payload text.
    console.warn(JSON.stringify({
      event: "dispatch_prepare_failed",
      job_id: metadata?.job_id ?? null,
      route_id: route.route_id ?? null,
      error: String(err?.message).slice(0, 200),
    }));
    throw err;
  }

  const streaming = creds.streamResponse && (route.api_shape || "chat") === "chat";
  if (streaming) {
    upstreamPayload.stream = true;
    upstreamPayload.stream_options = { include_usage: true };
  }
  const headers = {
    accept: streaming ? "text/event-stream, application/json" : "application/json",
    "content-type": "application/json",
  };
  // A shape may name its own key header (Google's native endpoints take `x-goog-api-key`).
  if (creds.apiKey) {
    Object.assign(headers, shape.authHeaders
      ? shape.authHeaders(creds.apiKey)
      : { authorization: `Bearer ${creds.apiKey}` });
  }
  // Matches v1: only attach the gateway's own auth when this call actually goes through it, and
  // only when a token is configured -- a direct-to-provider call has no gateway edge to
  // authenticate against.
  if (creds.usesGateway && env.AI_GATEWAY_AUTH_TOKEN) {
    headers["cf-aig-authorization"] = `Bearer ${env.AI_GATEWAY_AUTH_TOKEN}`;
  }
  if (creds.usesGateway && creds.aiGatewayMaxAttempts != null) {
    headers["cf-aig-max-attempts"] = String(creds.aiGatewayMaxAttempts);
  }
  if (idempotencyKey) {
    headers["idempotency-key"] = idempotencyKey;
  }
  // Names the job in the gateway's log of this call, so a logged failure can be traced to it
  // (review/79 §2.2). The gateway keeps at most five string, number or boolean entries.
  if (creds.usesGateway && metadata) {
    headers["cf-aig-metadata"] = JSON.stringify(metadata);
  }

  const requestInit = {
    method: "POST",
    headers,
    body: JSON.stringify(upstreamPayload),
    redirect: "manual",
    signal,
  };
  onRequestStart?.();
  if (streaming && usesStreamHop(env, creds.url, streamResultKey)) {
    const hopped = await callStreamHop(env, creds.url, requestInit, {
      resultKey: streamResultKey,
      putTimeoutMs: streamPutTimeoutMs,
    });
    let hopBody = hopped.body;
    if (hopped.ok && hopped.parseError === null && shape.normalizeReply) {
      hopBody = shape.normalizeReply(payload, hopBody);
    }
    const hopRetryAfter = parseRetryAfterSeconds(hopped, normalizeProviderBody(hopBody));
    const hopStatus =
      !hopped.ok && shape.normalizeStatus
        ? shape.normalizeStatus(hopped.status, hopBody)
        : hopped.status;
    return {
      status: hopStatus,
      ok: hopped.ok,
      sentMaxTokens: upstreamPayload?.max_tokens ?? upstreamPayload?.max_completion_tokens ?? null,
      gatewayMaxAttempts: creds.usesGateway ? creds.aiGatewayMaxAttempts : null,
      usesGateway: creds.usesGateway,
      body: hopBody,
      rawStream: null,
      rawStreamStored: hopped.rawStreamStored,
      resultKey: hopped.resultKey,
      isStreamTail: hopped.isStreamTail,
      headers: hopped.headers,
      parseError: hopped.parseError,
      correlationId: hopped.correlationId,
      retryAfterSeconds: hopRetryAfter,
    };
  }
  // review/58 §12.12 (#2682): a provider that refuses some egress locations goes through the
  // Worker's placed fetch handler instead of leaving from wherever this cron invocation runs.
  const placed = usesPlacedEgress(env, route);
  const response = placed
    ? await placedFetch(env, creds.url, requestInit)
    : await fetch(creds.url, requestInit);
  if (placed) {
    console.log(JSON.stringify({
      event: "placed_egress", route: route.route_id, status: response.status,
      // Entry colo of the hop and Cloudflare's placement header when present. Neither proves
      // where the upstream call left from; AI Gateway's per-request colo is the check that does.
      entry_colo: response.headers.get(COLO_HEADER) || null,
      placement: response.headers.get("cf-placement") || null,
    }));
  }

  const correlationId = response.headers.get("cf-aig-log-id") || response.headers.get("cf-ray") || null;
  let body = null;
  let rawStream = null;
  let isStreamTail = false;
  let parseError = null;
  if (streaming && response.ok && /text\/event-stream/i.test(response.headers.get("content-type") || "")) {
    // Store the raw SSE stream and inspect only its tail so Worker CPU stays under 20 ms
    // (review/75). A stream error (early end, oversized body) throws and is retried as transport.
    const tail = await readChatStreamTail(response);
    body = tail.body;
    rawStream = tail.rawStream;
    isStreamTail = tail.rawStream !== null;
  } else {
    const rawBody = await response.text();
    try {
      body = rawBody ? JSON.parse(rawBody) : null;
    } catch (err) {
      parseError = err;
      body = rawBody.slice(0, MAX_PROVIDER_ERROR_BODY_CHARS);
    }
  }
  // A shape that renames things on the wire (decisions' question keys) maps a 2xx reply back here,
  // so every reply check, the stored result and the producer see the request's own keys.
  if (response.ok && parseError === null && shape.normalizeReply) {
    body = shape.normalizeReply(payload, body);
  }
  const retryAfterSeconds = parseRetryAfterSeconds(response, normalizeProviderBody(body));
  // A shape whose provider reports rate limits under another status maps it to 429 here.
  const status = !response.ok && shape.normalizeStatus
    ? shape.normalizeStatus(response.status, body)
    : response.status;

  return {
    status,
    ok: response.ok && parseError === null,
    // The output cap this request actually carried, so a reply cut off at it can be told apart
    // from one cut off lower (see the output_budget_exhausted result).
    sentMaxTokens: upstreamPayload?.max_tokens ?? upstreamPayload?.max_completion_tokens ?? null,
    gatewayMaxAttempts: creds.usesGateway ? creds.aiGatewayMaxAttempts : null,
    usesGateway: creds.usesGateway,
    body,
    rawStream,
    rawStreamStored: false,
    resultKey: null,
    isStreamTail,
    headers: response.headers,
    parseError,
    correlationId,
    retryAfterSeconds,
  };
}

/**
 * A 4xx whose *body* reports a provider-side failure: the status blames the request, the payload
 * blames the upstream. Treated as transport, not as a defect in the job.
 *
 * OpenCode Zen returns HTTP 400 with `{"error":{"type":"server_error","message":"Error from
 * provider (Console): Upstream request failed: Model is unavailable."}}` while still advertising
 * the model in its own /v1/models listing. When free tier was restricted, it also started returning
 * HTTP 400 with `{"error":{"type":"MissingSessionID","message":"Error from provider (Console):
 * OpenCode's free tier can only be used in OpenCode"}}`. Classified as terminal, every job that
 * reached it was destroyed rather than retried.
 *
 * Deliberately narrow. It applies to 400 only when the body self-identifies as a server or
 * upstream failure, or to the specific 404 shape NVIDIA NIM uses for a missing serverless
 * function. Other 4xx really are request defects: 401 bad credentials, ordinary 404 unknown
 * model, and 422 schema. A provider that returns a genuine 400 for a malformed request says
 * nothing of the sort, and still fails terminally as it should.
 *
 * Ported unchanged in behaviour from the retired v1 Worker (llm-dispatch-proxy).
 */
export function upstreamCapacityFailure(status, body) {
  if (status === 404) {
    // NVIDIA's hosted functions have returned this for a retired/unavailable deployment:
    // `Function id '...' version 'null' ... is not found`. Brokers such as Kilo wrap the same
    // provider response under error.metadata.raw. Keep this exact signature narrow so an ordinary
    // unknown-model 404 remains a terminal request defect.
    let serialized = "";
    try {
      serialized = JSON.stringify(body).toLowerCase();
    } catch {
      // A non-serializable body cannot carry the known provider signature.
    }
    return serialized.includes("function id") && serialized.includes("is not found");
  }
  if (status !== 400) return false;
  const providerError = body?.error;
  if (!providerError || typeof providerError !== "object") return false;
  const errType = String(providerError.type || "").toLowerCase();
  if (errType === "server_error") return true;
  const message = String(providerError.message || "").toLowerCase();
  return (
    message.includes("upstream request failed") ||
    message.includes("model is unavailable") ||
    message.includes("no capacity") ||
    message.includes("temporarily unavailable") ||
    message.includes("free tier can only be used in opencode")
  );
}

/**
 * A 2xx response that is not actually an answer.
 *
 * Airforce returns HTTP **200** with no `choices` at all and an error object whose own `code`
 * says 503 (confirmed live 2026-09-09):
 *
 *   200 {"error":{"message":"No content was returned for model 'mistral-medium-3.5' - every
 *        upstream provider returned an empty completion...","type":"upstream_unavailable",
 *        "code":"503"}}
 *
 * `response.ok` is true for this, so the executor stored the error object in B2 as the job's
 * RESULT and settled the job `completed` -- a permanently wrong answer that no retry would ever
 * revisit. Worse, the success path clears every backoff signal on the route, so a provider that
 * was returning nothing but empty completions kept reading as healthy and kept being ranked.
 *
 * Treated as upstream capacity rather than a defect in the job: the request was fine, the
 * provider had nothing to serve.
 */
export function upstreamEmptyCompletion(status, body) {
  if (status < 200 || status >= 300) return false;
  if (!body || typeof body !== "object") return true;
  if (body.error) return true;
  const choices = body.choices;
  return !Array.isArray(choices) || choices.length === 0;
}

/**
 * Parse Go/Groq-style duration strings into whole seconds, rounding up.
 * Examples: "7.66s", "2m59.56s", "500ms", "1h30m", "15s".
 */
export function parseDurationSeconds(str) {
  if (typeof str !== "string" || !str.trim()) return null;
  const s = str.trim();
  const durationRegex =
    /^(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?!s))?(?:(\d+(?:\.\d+)?)s)?(?:(\d+(?:\.\d+)?)ms)?$/;
  const match = s.match(durationRegex);
  if (!match) return null;
  const [, h, m, sec, ms] = match;
  if (!h && !m && !sec && !ms) return null;
  const totalSeconds =
    (h ? parseFloat(h) * 3600 : 0) +
    (m ? parseFloat(m) * 60 : 0) +
    (sec ? parseFloat(sec) : 0) +
    (ms ? parseFloat(ms) / 1000 : 0);
  if (!Number.isFinite(totalSeconds) || totalSeconds <= 0) return 0;
  return Math.ceil(totalSeconds);
}

/**
 * Extract retry / cooldown delay from provider error message strings.
 * Handles patterns such as:
 * - "Try again in 1.0 seconds. Your next guaranteed response is in 119 seconds." -> 1
 * - "Please try again in 20s." -> 20
 * - "Rate limit reached. Please try again in 2m30s." -> 150
 * - "Please wait 15 seconds before retrying" -> 15
 * - "Your next guaranteed response is in 119 seconds" -> 119
 */
export function parseErrorMessageRetryAfter(message) {
  if (typeof message !== "string" || !message.trim()) return null;

  // Prioritize guaranteed response windows (e.g. Airforce "Your next guaranteed response is in 119 seconds")
  // before short burst hints (e.g. "Try again in 1.0 seconds").
  const guaranteedRegex =
    /(?:guaranteed response (?:is )?in)\s*([0-9]+(?:\.[0-9]+)?\s*[a-z0-9.]+)/i;
  const generalRegex =
    /(?:try again in|retry after|wait|retry in|reset in|response (?:is )?in)\s*([0-9]+(?:\.[0-9]+)?\s*[a-z0-9.]+)/i;

  const match = message.match(guaranteedRegex) || message.match(generalRegex);
  if (!match) return null;
  const raw = match[1].trim().replace(/[.,;:]+$/, "");
  const durationSec = parseDurationSeconds(raw);
  if (durationSec !== null && durationSec > 0) return durationSec;

  const numericWithUnit = raw.match(
    /^(\d+(?:\.\d+)?)\s*(hours?|h|minutes?|mins?|m|seconds?|secs?|s|ms)$/i
  );
  if (numericWithUnit) {
    const val = parseFloat(numericWithUnit[1]);
    const unit = numericWithUnit[2].toLowerCase();
    if (unit.startsWith("h")) return Math.ceil(val * 3600);
    if (unit.startsWith("m") && !unit.startsWith("ms")) return Math.ceil(val * 60);
    if (unit.startsWith("ms")) return Math.ceil(val / 1000);
    if (unit.startsWith("s")) return Math.ceil(val);
  }
  const numeric = Number(raw);
  if (Number.isFinite(numeric) && numeric > 0) return Math.ceil(numeric);
  return null;
}

/**
 * Extract and parse standard Retry-After or provider reset headers (and fallback error body
 * messages) into whole seconds. Handles integer seconds, duration strings (e.g. "7.66s",
 * "2m59.56s"), HTTP-date strings, and error message text like "Try again in 1.0 seconds".
 * Returns null if no valid delay can be found.
 */
export function parseRetryAfterSeconds(response, body = null) {
  if (response && response.headers) {
    const raw =
      response.headers.get("retry-after") ||
      response.headers.get("x-ratelimit-reset-requests") ||
      response.headers.get("x-ratelimit-reset-tokens");
    if (raw) {
      const trimmed = raw.trim();
      const numeric = Number(trimmed);
      if (Number.isFinite(numeric) && numeric > 0) {
        return Math.ceil(numeric);
      }
      const durationSec = parseDurationSeconds(trimmed);
      if (durationSec !== null && durationSec > 0) {
        return durationSec;
      }
      const dateMs = Date.parse(trimmed);
      if (Number.isFinite(dateMs)) {
        const diffSec = Math.ceil((dateMs - Date.now()) / 1000);
        return diffSec > 0 ? diffSec : 0;
      }
    }
  }
  if (body) {
    const directRetrySec = Number(
      body?.retry_after_seconds ??
      body?.retry_after ??
      body?.error?.retry_after_seconds ??
      body?.error?.retry_after
    );
    if (Number.isFinite(directRetrySec) && directRetrySec > 0) {
      return Math.ceil(directRetrySec);
    }
    const retryInfo = Array.isArray(body?.error?.details)
      ? body.error.details.find((detail) =>
          String(detail?.["@type"] || "").endsWith("RetryInfo")
        )
      : null;
    const retryInfoSeconds = parseDurationSeconds(retryInfo?.retryDelay);
    if (retryInfoSeconds !== null && retryInfoSeconds > 0) {
      return retryInfoSeconds;
    }
    const message =
      body?.error?.message ||
      body?.error?.detail ||
      body?.message ||
      body?.detail ||
      (typeof body === "string" ? body : null);
    if (message) {
      const parsed = parseErrorMessageRetryAfter(message);
      if (parsed !== null && parsed > 0) {
        return parsed;
      }
    }
  }
  return null;
}

/** Sums prompt/completion tokens from an OpenAI-shaped `usage` object, if present. */
export function observedTokens(body) {
  const usage = body?.usage;
  if (!usage || typeof usage !== "object") return { input: null, output: null };
  const input = Number.isFinite(usage.prompt_tokens) ? usage.prompt_tokens : null;
  const output = Number.isFinite(usage.completion_tokens) ? usage.completion_tokens : null;
  return { input, output };
}
