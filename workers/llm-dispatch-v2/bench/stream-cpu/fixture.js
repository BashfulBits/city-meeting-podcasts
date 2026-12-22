// Synthetic replies shaped like BeatAPI's: about 9 output tokens and 320 bytes per SSE frame
// (2,231 frames and 712 KB for 19,842 tokens, measured 2026-12-22).
const TOKENS_PER_FRAME = 9;
const PIECE = " COUNCIL BUDGET ZONING PERMIT";

const base = { id: "chatcmpl-202612221541351796970038268d9d6O9Bx4k7S", created: 1797954095,
  model: "deepseek-v4.1-flash-free", object: "chat.completion.chunk" };
const frames = (tokens) => Math.ceil(tokens / TOKENS_PER_FRAME);
const usage = (tokens) => ({ prompt_tokens: 62, completion_tokens: tokens });

export function streamFrames(tokens) {
  const out = [];
  for (let i = 0; i < frames(tokens); i += 1) {
    out.push(`data: ${JSON.stringify({ ...base, choices: [{ index: 0, delta: { content: PIECE }, finish_reason: null }] })}\n\n`);
  }
  out.push(`data: ${JSON.stringify({ ...base, choices: [{ index: 0, delta: {}, finish_reason: "stop" }], usage: usage(tokens) })}\n\n`);
  out.push("data: [DONE]\n\n");
  const encoder = new TextEncoder();
  return out.map((frame) => encoder.encode(frame));
}

export function nonStreamBytes(tokens) {
  return new TextEncoder().encode(JSON.stringify({ ...base, object: "chat.completion",
    choices: [{ index: 0, message: { role: "assistant", content: PIECE.repeat(frames(tokens)) }, finish_reason: "stop" }],
    usage: usage(tokens) }));
}

// One read per frame, as a slowly generating model delivers them.
export function responseOf(chunks) {
  let next = 0;
  return new Response(new ReadableStream({
    pull(controller) {
      if (next < chunks.length) controller.enqueue(chunks[next++]);
      else controller.close();
    },
  }));
}
