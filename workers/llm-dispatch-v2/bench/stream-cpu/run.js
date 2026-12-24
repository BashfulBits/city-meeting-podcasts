// node bench/stream-cpu/run.js -- median process CPU per reply on this machine. It ranks the
// variants; it is not Cloudflare's billed CPU time (see README.md).
import assert from "node:assert/strict";
import * as variants from "./variants.js";
import { nonStreamBytes, responseOf, streamFrames } from "./fixture.js";

const RUNS = 25;
const rows = [];
for (const tokens of [16_000, 50_000, 100_000]) {
  const stream = streamFrames(tokens);
  const whole = [nonStreamBytes(tokens)];
  // The cost of delivering the fixture itself, subtracted from each variant.
  const results = {};
  for (const [name, chunks, fn] of [
    ["nonStream", whole, variants.nonStream],
    ["incremental", stream, variants.incremental],
    ["bulk", stream, variants.bulk],
    ["rawTail", stream, variants.rawTail],
  ]) {
    const control = await measure(async () => responseOf(chunks).arrayBuffer());
    const measured = await measure(async () => { results[name] = await fn(responseOf(chunks)); });
    const drainAdjustedMs = Math.max(0, measured - control);
    rows.push({
      tokens,
      variant: name,
      kilobytes: Math.round(chunks.reduce((n, c) => n + c.length, 0) / 1024),
      cpuMs: Number(measured.toFixed(1)),
      drainMs: Number(control.toFixed(1)),
      drainAdjustedMs: Number(drainAdjustedMs.toFixed(1)),
    });
  }
  assert.equal(results.bulk.content, results.incremental.content);
  for (const result of Object.values(results)) {
    assert.equal(result.outputTokens, tokens);
    assert.equal(result.finishReason, "stop");
  }
}
console.log(JSON.stringify(rows));

async function measure(fn) {
  const samples = [];
  for (let i = 0; i < RUNS; i += 1) {
    const before = process.cpuUsage();
    await fn();
    const spent = process.cpuUsage(before);
    samples.push((spent.user + spent.system) / 1000);
  }
  return samples.sort((a, b) => a - b)[Math.floor(RUNS / 2)];
}
