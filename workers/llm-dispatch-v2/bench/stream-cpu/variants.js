// CPU spike for BeatAPI streaming (not used by the dispatcher). Each variant takes a Response and
// ends where the executor would: with a SHA-256 of the bytes it would PUT to B2 (b2.js hashes the
// body to sign it) and the facts needed to settle the job.
import { assembleChatStream } from "../../src/gateway.js";

const digest = (data) => crypto.subtle.digest("SHA-256", data);
const encode = (text) => new TextEncoder().encode(text);
const facts = (finishReason, usage) => ({ finishReason, outputTokens: usage?.completion_tokens });

async function stored(body) {
  await digest(encode(JSON.stringify(body)));
  return { ...facts(body.choices[0].finish_reason, body.usage), content: body.choices[0].message.content };
}

/** Today's non-streaming path. */
export async function nonStream(response) {
  return stored(JSON.parse(await response.text()));
}

/** The assembler that was switched off on 2026-11-02. */
export async function incremental(response) {
  return stored(await assembleChatStream(response));
}

/** Buffer the whole stream natively, then parse every frame in one pass. */
export async function bulk(response) {
  const text = new TextDecoder().decode(await response.arrayBuffer());
  const content = [];
  let usage = null;
  let finishReason = null;
  for (const line of text.split("\n")) {
    if (!line.startsWith("data: {")) continue;
    const chunk = JSON.parse(line.slice(6));
    if (chunk.usage) usage = chunk.usage;
    const choice = chunk.choices?.[0];
    if (typeof choice?.delta?.content === "string") content.push(choice.delta.content);
    if (choice?.finish_reason) finishReason = choice.finish_reason;
  }
  return stored({ choices: [{ message: { content: content.join("") }, finish_reason: finishReason }], usage });
}

const TAIL_BYTES = 8192;

/** Store the raw stream; read only its end. Content checks would move to the consumer. */
export async function rawTail(response) {
  const bytes = new Uint8Array(await response.arrayBuffer());
  const tail = new TextDecoder().decode(bytes.subarray(Math.max(0, bytes.length - TAIL_BYTES)));
  let usage = null;
  let finishReason = null;
  for (const line of tail.split("\n")) {
    if (!line.startsWith("data: {")) continue;
    let chunk;
    try {
      chunk = JSON.parse(line.slice(6));
    } catch {
      continue; // the first line of the window is usually cut
    }
    if (chunk.usage) usage = chunk.usage;
    finishReason = chunk.choices?.[0]?.finish_reason ?? finishReason;
  }
  await digest(bytes);
  return facts(finishReason, usage);
}
