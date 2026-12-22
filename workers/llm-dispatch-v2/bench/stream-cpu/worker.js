// Scratch Worker for measuring billed CPU per variant; see README.md. Never part of the
// dispatcher. POST /?variant=rawTail&lines=500 makes one streamed BeatAPI call through the gateway.
import * as variants from "./variants.js";

const WORDS = "council budget zoning permit water street library park transit bond".split(" ");
const FREE_MODELS = new Set(["deepseek-v4.1-flash-free", "glm-5.3-flash-free"]);
const DRAIN = async (response) => ({ bytes: (await response.arrayBuffer()).byteLength });

/** An echo task, so the reply's size follows `lines` (about 33 output tokens per line). */
export function prompt(lines) {
  const body = Array.from({ length: lines }, (_, i) =>
    `${i + 1}. ${Array.from({ length: 12 }, (_, j) => WORDS[(i * 7 + j * 3) % WORDS.length]).join(" ")}`);
  return "Copy every numbered line below in order, changing each word to uppercase. Output all "
    + `lines with no commentary and never summarise.\n\n${body.join("\n")}`;
}

export default {
  async fetch(request, env) {
    if (!env.RUN_TOKEN || request.headers.get("authorization") !== `Bearer ${env.RUN_TOKEN}`) {
      return new Response("unauthorized\n", { status: 401 });
    }
    const url = new URL(request.url);
    const name = url.searchParams.get("variant");
    const run = name === "drain" ? DRAIN
      : ["nonStream", "incremental", "bulk", "rawTail"].includes(name) ? variants[name] : null;
    if (!run) return new Response("unknown variant\n", { status: 400 });
    const model = url.searchParams.get("model") || "deepseek-v4.1-flash-free";
    if (!FREE_MODELS.has(model)) return new Response("model not allowed\n", { status: 400 });
    const lines = Math.min(Number(url.searchParams.get("lines")) || 200, 3000);
    const stream = name !== "nonStream";
    const upstream = await fetch(env.GATEWAY_URL, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${env.BEATAPI_API_KEY}`,
        "cf-aig-authorization": `Bearer ${env.AI_GATEWAY_AUTH_TOKEN}`,
        "cf-aig-max-attempts": "1",
      },
      body: JSON.stringify({
        model,
        messages: [{ role: "user", content: prompt(lines) }],
        max_tokens: 100_000,
        stream,
        ...(stream ? { stream_options: { include_usage: true } } : {}),
      }),
    });
    if (!upstream.ok) return Response.json({ variant: name, status: upstream.status });
    const { content, ...facts } = await run(upstream);
    // Logged so `wrangler tail` pairs each invocation's cpuTime with what it processed.
    console.log(JSON.stringify({ variant: name, lines, ...facts }));
    return Response.json({ variant: name, lines, ...facts });
  },
};
