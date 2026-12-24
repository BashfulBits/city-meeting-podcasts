# Stream CPU spike (BeatAPI)

Not used by the dispatcher. Asks whether the Worker can take a streamed reply within its CPU limit
(10 ms per invocation on Workers Free). Streaming was switched off on 2026-11-02 after one reply
cost 2,050 ms of CPU.

Why stream: on `direct.beatapi.io` (2026-12-22) non-streaming calls were stopped at about 126 s
(GLM 5.3 Flash) and 251 s (DeepSeek V4.1 Flash); streamed calls ran past 900 s.

## Local ranking (`node bench/stream-cpu/run.js`, Apple silicon, Node 26)

| Output tokens | Stream size | Non-stream | Old assembler | Bulk parse | Raw tail |
|---|---|---|---|---|---|
| 16,000 | 436 KB | 0.2 ms | 4.9 ms | 1.6 ms | 0.4 ms |
| 50,000 | 1,362 KB | 0.4 ms | 11.4 ms | 5.1 ms | 0.7 ms |
| 100,000 | 2,724 KB | 0.5 ms | 22.9 ms | 9.8 ms | 1.6 ms |

**These are not Cloudflare numbers.** The old assembler costs about 14 ms here at 60,000 tokens and
cost 2,050 ms in production, so only a deployed measurement can answer the limit question. Use the
table to rank the variants.

`rawTail` reads only the end of the reply, so the empty-reply and structured-output checks the
executor runs today would have to move to the consumer.

## Measuring on Cloudflare (needs the maintainer's approval: it deploys and holds secrets)

```bash
cd workers/llm-dispatch-v2/bench/stream-cpu
npx wrangler deploy --var GATEWAY_URL:https://gateway.ai.cloudflare.com/v1/<account>/citypods-dispatch/custom-beatapi/chat/completions
RUN_TOKEN="$(openssl rand -hex 24)"
printf %s "$RUN_TOKEN" | npx wrangler secret put RUN_TOKEN
for s in BEATAPI_API_KEY AI_GATEWAY_AUTH_TOKEN; do npx wrangler secret put $s; done
npx wrangler tail --format json   # second terminal: cpuTime and outcome per invocation
curl -X POST -H "Authorization: Bearer $RUN_TOKEN" "<worker-url>/?variant=rawTail&lines=500"
npx wrangler delete               # when done
```

Variants: `drain` (floor), `nonStream`, `incremental`, `bulk`, `rawTail`. Each call spends one
free BeatAPI slot (1 per minute per account). Non-streaming runs fail above the time limits.

## Measured on Cloudflare (2026-12-22, one run each, `wrangler tail` cpuTime)

| Variant | Output tokens | CPU | Outcome |
|---|---|---|---|
| Parse all at end | 5,437 | 7 ms | ok |
| Old assembler | 5,297 | 182 ms | ok |
| Non-stream (today) | 5,367 | 2 ms | ok |
| Parse all at end | 16,621 | 12 ms | ok |
| Old assembler | 17,247 | 474 ms | ok |
| Just receive the bytes | 2,991,593 bytes | 6 ms | ok |
| Read only the end | 48,958 | 8 ms | ok |
| Parse all at end | 48,484 | 24 ms | ok |
| Old assembler | 48,368 | 975 ms | ok |

Invocations above 10 ms were not killed here, but production killed one at 2,050 ms, so do not rely
on that tolerance. The harness hashes the body and does not upload it to B2. Running it needs a
Cloudflare login with Workers write access; the `citypods-env` API token does not have it.
