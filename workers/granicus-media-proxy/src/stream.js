// Relay for Granicus's HLS player streams, which refuse GitHub runners (review/74).
//
// Segments are joined several to a response to keep request numbers low. Each is prefixed with its
// length (4 bytes, big-endian) so the client can tell a cut-off response from a whole one.

const STREAM_ROOT = "https://archive-stream.granicus.com/OnDemand/_definst_/swagitVideo";
const GRAPHQL_URL = "https://api.cloudflare.com/client/v4/graphql";
const USER_AGENT =
  "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36";
export const MAX_SEGMENTS = 30; // The free plan allows 50 subrequests per invocation.
const SEGMENTS_AHEAD = 4;
const DEFAULT_DAILY_LIMIT = 100_000;
const PACE_SHARE = 0.9;
const USAGE_TTL_MS = 60_000;
const DAY_MS = 86_400_000;
const FILE_PATTERN =
  /^([a-z0-9-]+)_(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.mp4$/;

const USAGE_QUERY = `query($a: string!, $s: Time!, $e: Time!) {
  viewer { accounts(filter: {accountTag: $a}) {
    workersInvocationsAdaptive(limit: 1000, filter: {datetime_geq: $s, datetime_leq: $e}) {
      sum { requests } }
    pagesFunctionsInvocationsAdaptiveGroups(
      limit: 1000, filter: {datetime_geq: $s, datetime_leq: $e}) {
      sum { requests } } } } }`;

let usageCache = null;

export function resetUsageCache() {
  usageCache = null;
}

function plain(status, message, headers = {}) {
  return new Response(`${message}\n`, {
    status,
    headers: { "cache-control": "no-store", "content-type": "text/plain", ...headers },
  });
}

export function parseStreamPath(requestUrl) {
  const url = new URL(requestUrl);
  if (url.hash || url.pathname.includes("%")) return null;
  const match = url.pathname.match(/^\/v1\/stream\/([a-z0-9-]+)\/([^/]+)\/(chunklist|segments)$/);
  if (!match) return null;
  const [, tenant, file, kind] = match;
  // No tenant list: the fixed host, path and filename shape already confine this route, so a city
  // whose streams start refusing runners needs no setup.
  if (FILE_PATTERN.exec(file)?.[1] !== tenant) return null;
  const base = `${STREAM_ROOT}/${tenant}/${file}`;
  if (kind === "chunklist") return url.search ? null : { kind, base };
  const keys = [...url.searchParams.keys()].sort().join(",");
  const from = url.searchParams.get("from") || "";
  const count = url.searchParams.get("count") || "";
  if (keys !== "count,from" || !/^\d{1,6}$/.test(from) || !/^\d{1,2}$/.test(count)) return null;
  if (Number(count) < 1 || Number(count) > MAX_SEGMENTS) return null;
  return { kind, base, from: Number(from), count: Number(count) };
}

async function requestsToday(env, fetchImpl, now) {
  const day = Math.floor(now / DAY_MS) * DAY_MS;
  if (usageCache && usageCache.day === day && now - usageCache.at < USAGE_TTL_MS) {
    return usageCache.requests;
  }
  const response = await fetchImpl(GRAPHQL_URL, {
    method: "POST",
    headers: {
      authorization: `Bearer ${env.ANALYTICS_API_TOKEN}`,
      "content-type": "application/json",
    },
    body: JSON.stringify({
      query: USAGE_QUERY,
      variables: {
        a: env.ACCOUNT_ID,
        s: new Date(day).toISOString(),
        e: new Date(now).toISOString(),
      },
    }),
  });
  const body = await response.json();
  const account = body?.data?.viewer?.accounts?.[0];
  // Pages Functions draw on the same daily allowance.
  const sets = [
    account?.workersInvocationsAdaptive,
    account?.pagesFunctionsInvocationsAdaptiveGroups,
  ];
  if (!response.ok || body.errors?.length || !sets.every(Array.isArray)) {
    throw new Error("usage query failed");
  }
  const requests = sets.flat().reduce((total, row) => total + Number(row.sum.requests), 0);
  usageCache = { day, at: now, requests };
  return requests;
}

/**
 * Seconds until the account is back under 90% of the straight-line pace through the daily request
 * allowance, or 0 if it already is. The allowance is shared with every other Worker.
 */
export function paceDelaySeconds(requests, limit, now) {
  const elapsed = now - Math.floor(now / DAY_MS) * DAY_MS;
  const needed = (requests / (PACE_SHARE * limit)) * DAY_MS;
  if (needed <= elapsed) return 0;
  return Math.ceil((Math.min(needed, DAY_MS) - elapsed) / 1000);
}

async function paced(env, fetchImpl, now) {
  // Without a usage reading the relay stays shut: the other Workers matter more.
  if (!env.ANALYTICS_API_TOKEN || !env.ACCOUNT_ID) {
    return plain(503, "usage check not configured");
  }
  let requests;
  try {
    requests = await requestsToday(env, fetchImpl, now);
  } catch {
    return plain(503, "usage check failed");
  }
  const limit = Number(env.DAILY_REQUEST_LIMIT) || DEFAULT_DAILY_LIMIT;
  const delay = paceDelaySeconds(requests, limit, now);
  return delay ? plain(429, "daily request pace exceeded", { "retry-after": String(delay) }) : null;
}

async function segment(url, fetchImpl) {
  // Uncompressed, so Content-Length counts the bytes that are framed.
  const response = await fetchImpl(url, {
    headers: { "accept-encoding": "identity", "user-agent": USER_AGENT },
    redirect: "manual",
  });
  const length = Number(response.headers.get("content-length"));
  const encoding = response.headers.get("content-encoding") || "identity";
  if (response.status !== 200 || encoding !== "identity" || !(length >= 1)) {
    await response.body?.cancel();
    const error = new Error("segment unavailable");
    error.status = response.status === 200 ? 502 : response.status;
    throw error;
  }
  return { length, body: response.body };
}

function cancelAhead(ahead) {
  return Promise.allSettled(
    ahead.map((pending) => pending.then((seg) => seg.body?.cancel?.()).catch(() => {})),
  );
}

async function pump(writable, first, urls, fetchImpl) {
  // A few segments are requested ahead, so their round trips overlap the current one's transfer.
  // The free plan lets six requests wait for headers at once.
  let index = 0;
  const ahead = [];
  const fill = () => {
    while (ahead.length < SEGMENTS_AHEAD && index < urls.length) {
      const pending = segment(urls[index++], fetchImpl);
      pending.catch(() => {}); // Reported when it is awaited.
      ahead.push(pending);
    }
  };
  let current = first;
  try {
    while (current) {
      fill();
      const header = new Uint8Array(4);
      new DataView(header.buffer).setUint32(0, current.length);
      const writer = writable.getWriter();
      await writer.write(header);
      writer.releaseLock();
      await current.body.pipeTo(writable, { preventClose: true });
      current = null;
      current = await ahead.shift();
    }
    await writable.close();
  } catch (error) {
    // Cancel prefetched bodies so they do not hold open connection slots after an abort.
    await current?.body?.cancel?.().catch(() => {});
    await cancelAhead(ahead);
    // The client sees fewer frames than it asked for and fetches the batch again.
    await writable.abort(error).catch(() => {});
  }
}

export async function handleStream(route, env, fetchImpl = fetch, now = Date.now(), ctx = null) {
  const refused = await paced(env, fetchImpl, now);
  if (refused) return refused;
  try {
    if (route.kind === "chunklist") {
      const upstream = await fetchImpl(`${route.base}/chunklist.m3u8`, {
        headers: { "user-agent": USER_AGENT },
        redirect: "manual",
      });
      if (upstream.status !== 200) return plain(upstream.status, "chunklist unavailable");
      return new Response(upstream.body, {
        headers: { "cache-control": "no-store", "content-type": "application/vnd.apple.mpegurl" },
      });
    }
    const urls = Array.from(
      { length: route.count },
      (_, index) => `${route.base}/media_${route.from + index}.ts`,
    );
    const first = await segment(urls[0], fetchImpl);
    // Workers' identity stream moves bytes without running JavaScript per chunk (10 ms CPU limit).
    const Identity = globalThis.IdentityTransformStream || TransformStream;
    const { readable, writable } = new Identity();
    const done = pump(writable, first, urls.slice(1), fetchImpl);
    ctx?.waitUntil?.(done);
    return new Response(readable, {
      headers: { "cache-control": "no-store", "content-type": "application/octet-stream" },
    });
  } catch (error) {
    return plain(error.status || 502, "upstream fetch failed");
  }
}
