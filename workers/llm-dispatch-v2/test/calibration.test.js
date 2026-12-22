import test from "node:test";
import assert from "node:assert/strict";
import {
  CALIBRATION_FULL_SAMPLES,
  CALIBRATION_MIN_SAMPLES,
  CALIBRATION_WINDOW,
  MIN_OUTPUT_RESERVE,
  calibrationFor,
  ADMIT_HEADROOM,
  effectivePromptCap,
  LEARNED_CEILING_TTL_MS,
  PACK_HEADROOM,
  hardInputCeilingLimit,
  inputSizeRefusal,
  learnedCeilings,
  outputReserveFor,
  packingInputLimit,
  parseCalibrationSummary,
  MAX_TOKENIZER_OFFSET,
  parseProviderInputFacts,
  parseTokenizerOffsetSummary,
  recordCalibrationSample,
  recordTokenizerOffsetSample,
  tokenizerOffsetFor,
  routeInputTokenRatio,
  scaledInputTokens,
} from "../src/calibration.js";

test("routeInputTokenRatio uses the catalog prior and falls back to 1 when unset or invalid", () => {
  assert.equal(routeInputTokenRatio({ input_token_ratio: 1.2 }), 1.2);
  assert.equal(routeInputTokenRatio({}), 1);
  assert.equal(routeInputTokenRatio({ input_token_ratio: null }), 1);
  assert.equal(routeInputTokenRatio({ input_token_ratio: 0 }), 1);
  assert.equal(routeInputTokenRatio({ input_token_ratio: 50 }), 1);
  assert.equal(scaledInputTokens(1000, 1.16), 1160);
  assert.equal(scaledInputTokens(null, 2), 0);
});

test("hardInputCeilingLimit is strict by default and adds a bounded tolerance on request", () => {
  const gemma = { hard_input_ceiling: 14400, hard_input_ceiling_tolerance: 0.1 };
  const tolerant = { tolerant: true };
  assert.equal(hardInputCeilingLimit(gemma), 14400);
  assert.equal(hardInputCeilingLimit(gemma, tolerant), 15840);
  assert.equal(hardInputCeilingLimit({ ...gemma, hard_input_ceiling_tolerance: 2 }, tolerant), 14400);
  assert.equal(hardInputCeilingLimit({ ...gemma, hard_input_ceiling_tolerance: null }, tolerant), 14400);
  assert.equal(
    hardInputCeilingLimit({ input_context_limit: 10000 }, { outputReserve: 2500 }),
    7500,
    "an unset ceiling falls back to the context window minus the output reserve"
  );
  assert.equal(hardInputCeilingLimit({}, tolerant), Number.POSITIVE_INFINITY);
});

test("tokenizer offset is a bounded positive high-water sample with a 7-day TTL", () => {
  const now = 1_000_000_000;
  let raw = recordTokenizerOffsetSample(null, 50, now - 8 * 24 * 60 * 60 * 1000);
  raw = recordTokenizerOffsetSample(raw, 120, now - 60_000);
  raw = recordTokenizerOffsetSample(raw, 80, now - 30_000);
  assert.equal(tokenizerOffsetFor(raw, now), 120);
  assert.equal(tokenizerOffsetFor(raw, now + 8 * 24 * 60 * 60 * 1000), 0);
  for (let i = 0; i < 100; i += 1) raw = recordTokenizerOffsetSample(raw, i + 1, now);
  assert.equal(parseTokenizerOffsetSummary(raw).length, 64);
  assert.equal(tokenizerOffsetFor(recordTokenizerOffsetSample(null, -5, now), now), 0);
});

test("provider input facts parse reported/limit counts and never guess", () => {
  assert.deepEqual(
    parseProviderInputFacts("Requested token count 9,500 exceeds the limit of 8,000 tokens"),
    { requested_input_tokens: 9500, limit_input_tokens: 8000 }
  );
  assert.deepEqual(parseProviderInputFacts("prompt not specified"), {
    requested_input_tokens: null,
    limit_input_tokens: null,
  });
  const route = { tpm: 1000, burst_tokens: 2000, hard_input_ceiling: 2000 };
  const job = { input_token_estimate: 100 };
  assert.equal(
    inputSizeRefusal(route, 1500, { inputRatio: 1, admitRatio: 1 }),
    "over_input_ceiling",
    "uncounted jobs cannot use the ceiling above tpm"
  );
  assert.equal(
    inputSizeRefusal(route, 1500, {
      inputRatio: 1, admitRatio: 1, counted: true,
    }),
    null,
    "counted jobs can use the reviewed burst up to the ceiling"
  );
  assert.equal(job.input_token_estimate, 100);
});

test("a legacy high-water summary (bare array of totals) starts an empty window", () => {
  assert.deepEqual(parseCalibrationSummary("[15000]"), { r: [], o: [] });
  assert.deepEqual(parseCalibrationSummary(null), { r: [], o: [] });
  assert.deepEqual(parseCalibrationSummary("not json"), { r: [], o: [] });
});

test("the sample window is bounded and ignores template-dominated tiny prompts", () => {
  let summary = { r: [], o: [] };
  for (let i = 0; i < CALIBRATION_WINDOW + 10; i += 1) {
    summary = recordCalibrationSample(summary, {
      inputEstimate: 1000,
      observedInput: 1100,
      observedOutput: 300,
    });
  }
  assert.equal(summary.r.length, CALIBRATION_WINDOW);
  assert.equal(summary.o.length, CALIBRATION_WINDOW);

  const tiny = recordCalibrationSample({ r: [], o: [] }, {
    inputEstimate: 12,
    observedInput: 90,
    observedOutput: 4,
  });
  assert.deepEqual(tiny.r, []);
  assert.deepEqual(tiny.o, [4]);
});

test("calibrationFor seeds from the prior, blends as samples accrue, and hands over at 64", () => {
  const route = { input_token_ratio: 1.2 };
  const few = { r: [1.5, 1.5], o: [100, 100] };
  assert.deepEqual(calibrationFor(route, few), {
    inputRatio: 1.2,
    admitRatio: 1.2,
    packRatio: 1.2,
    outputForecast: null,
    inputRatioP95: null,
    inputRatioSamples: 2,
    outputSamples: 2,
  });

  // 16 samples (the first blend point): the prior still carries 75% of the weight, so one 1.4
  // outlier among ratios of 1.0 moves the reservation only part of the way from 1.2 to 1.4.
  const r16 = Array(CALIBRATION_MIN_SAMPLES - 1).fill(1.0).concat([1.4]);
  const o16 = Array(CALIBRATION_MIN_SAMPLES - 1).fill(300).concat([600]);
  const early = calibrationFor(route, { r: r16, o: o16 });
  assert.ok(Math.abs(early.inputRatio - (0.75 * 1.2 + 0.25 * 1.4)) < 1e-9);
  // With 16-63 outputs the largest stands in for the unreliable p95.
  assert.equal(early.outputForecast, 750); // ceil(600 * 1.25)

  // A full window of 64: the learned tail stands alone and the prior is NOT a floor. Ratios are
  // 1.0 with one 1.4 outlier: the p99 is that outlier, so the reservation keeps protecting it.
  const r64 = Array(CALIBRATION_FULL_SAMPLES - 1).fill(1.0).concat([1.4]);
  const o64 = Array(CALIBRATION_FULL_SAMPLES - 1).fill(300).concat([600]);
  const full = calibrationFor(route, { r: r64, o: o64 });
  assert.equal(full.inputRatio, 1.4);
  // The output reserve is then a real p95 (300), not the single large sample.
  assert.equal(full.outputForecast, 375);

  // A well-behaved full window below the prior now reserves BELOW it (1.0, not 1.2).
  const low = calibrationFor(route, {
    r: Array(CALIBRATION_FULL_SAMPLES).fill(0.98),
    o: Array(CALIBRATION_FULL_SAMPLES).fill(10),
  });
  assert.equal(low.inputRatio, 0.98);
  assert.equal(low.outputForecast, MIN_OUTPUT_RESERVE);
});

test("outputReserveFor never exceeds the request's own max_tokens", () => {
  assert.equal(outputReserveFor({ max_output_token_estimate: 8200 }, null), 8200);
  assert.equal(outputReserveFor({ max_output_token_estimate: 8200 }, 850), 850);
  assert.equal(outputReserveFor({ max_output_token_estimate: 500 }, 850), 500);
});

test("learnedCeilings ignores entries older than the TTL and resolves contradictions by recency", () => {
  const now = 10 * LEARNED_CEILING_TTL_MS;
  const fresh = now - 1000;
  const stale = now - LEARNED_CEILING_TTL_MS - 1;
  assert.deepEqual(learnedCeilings({}, now), { acceptedMax: 0, rejectedMin: 0 });
  assert.deepEqual(
    learnedCeilings({ input_accepted_max: 9000, input_accepted_at: fresh,
      input_rejected_min: 15000, input_rejected_at: fresh }, now),
    { acceptedMax: 9000, rejectedMin: 15000 }
  );
  // An old refusal and an old success are both forgotten, so the route is re-tested.
  assert.deepEqual(
    learnedCeilings({ input_accepted_max: 9000, input_accepted_at: stale,
      input_rejected_min: 15000, input_rejected_at: stale }, now),
    { acceptedMax: 0, rejectedMin: 0 }
  );
  // Accepted >= rejected is contradictory: the newer observation wins.
  assert.deepEqual(
    learnedCeilings({ input_accepted_max: 16000, input_accepted_at: now - 10,
      input_rejected_min: 15000, input_rejected_at: now - 5000 }, now),
    { acceptedMax: 16000, rejectedMin: 0 }
  );
  assert.deepEqual(
    learnedCeilings({ input_accepted_max: 16000, input_accepted_at: now - 5000,
      input_rejected_min: 15000, input_rejected_at: now - 10 }, now),
    { acceptedMax: 0, rejectedMin: 15000 }
  );
});

test("effectivePromptCap expires after LEARNED_CEILING_TTL_MS", () => {
  const now = 10 * LEARNED_CEILING_TTL_MS;
  assert.equal(effectivePromptCap({}, now), 0);
  assert.equal(effectivePromptCap({ prompt_cap_estimate: 40000, prompt_cap_at: now - 1000 }, now), 40000);
  assert.equal(
    effectivePromptCap({ prompt_cap_estimate: 40000, prompt_cap_at: now - LEARNED_CEILING_TTL_MS - 1 }, now),
    0
  );
  assert.equal(effectivePromptCap({ prompt_cap_estimate: 40000, prompt_cap_at: 0 }, now), 0);
});

test("admission uses a lower quantile than reservation and packing, and is not floored by the prior", () => {
  // Prior 1.4, a full window (64) of traffic measuring 1.0-1.2: p75 = 1.1, p95 = 1.15, p99 = 1.2.
  const route = { input_token_ratio: 1.4, provider: "gemini", model: "google/gemma-4-31b-it" };
  const r = [...Array(40).fill(1.0), ...Array(12).fill(1.1), ...Array(11).fill(1.15), 1.2];
  const result = calibrationFor(route, { r, o: Array(64).fill(100) });
  // Reservation: max(p95 x 1.2 gemma headroom = 1.38, p99 = 1.2) -- the safe tail, learned...
  assert.ok(Math.abs(result.inputRatio - 1.15 * 1.2) < 1e-9);
  // ...admission follows p75 x a small headroom, below the reservation ratio...
  assert.ok(Math.abs(result.admitRatio - 1.1 * ADMIT_HEADROOM) < 1e-9);
  assert.ok(result.admitRatio < result.inputRatio);
  // ...and packing targets the p95 tail with its own headroom.
  assert.ok(Math.abs(result.packRatio - 1.15 * PACK_HEADROOM) < 1e-9);
  // Until enough samples exist all three are the prior.
  const few = calibrationFor(route, { r: [1.0, 1.0], o: [100, 100] });
  assert.deepEqual([few.inputRatio, few.admitRatio, few.packRatio], [1.4, 1.4, 1.4]);
});

test("packingInputLimit is the tightest known size limit over the packing ratio", () => {
  const now = 1_000_000;
  // Configured ceiling 14,400 at pack ratio 1.2 -> 12,000 chars/4 tokens.
  assert.equal(packingInputLimit({ hard_input_ceiling: 14400 }, 1.2, now), 12000);
  // A learned refusal at 9,000 provider tokens tightens it (one below the refusal).
  assert.equal(
    packingInputLimit(
      { hard_input_ceiling: 14400, input_rejected_min: 9000, input_rejected_at: now - 5 },
      1.0,
      now
    ),
    8999
  );
  // A route that has served more than its configured ceiling is not limited to it.
  assert.equal(
    packingInputLimit(
      { hard_input_ceiling: 10000, input_accepted_max: 13000, input_accepted_at: now - 5 },
      1.0,
      now
    ),
    13000
  );
  // A context window bounds a route with no configured ceiling; no limits at all -> null.
  assert.equal(packingInputLimit({ input_context_limit: 100000 }, 1.25, now), 80000);
  assert.equal(packingInputLimit({}, 1.2, now), null);
});

test("packingInputLimit reserves the output budget inside context and burst limits", () => {
  const now = 1_000_000;
  const qwen = {
    hard_input_ceiling: 7000,
    burst_tokens: 7000,
    tpm: 6300,
    input_context_limit: 131072,
  };
  // 7,000 burst - 2,048 output = 4,952 provider tokens, over the packing ratio.
  assert.equal(packingInputLimit(qwen, 1.25, now, null, 2048), Math.floor(4952 / 1.25));
  // Without an output budget the limit stays the input-only ceiling.
  assert.equal(packingInputLimit(qwen, 1.25, now), Math.floor(7000 / 1.25));
  // The output budget also reduces the context room; tpm is the burst fallback.
  assert.equal(
    packingInputLimit({ input_context_limit: 10000, tpm: 9000 }, 1.0, now, null, 2000),
    7000
  );
});

test("hardInputCeilingLimit and inputSizeRefusal honor per-reasoning input ceilings", () => {
  const route = {
    hard_input_ceiling: 934464,
    input_token_ratio: 1.75,
    reasoning_input_ceilings: { on: 350000 },
  };
  assert.equal(hardInputCeilingLimit(route), 350000);
  assert.equal(hardInputCeilingLimit(route, { reasoningLevel: "on" }), 350000);
  assert.equal(hardInputCeilingLimit(route, { reasoningLevel: "off" }), 934464);
  assert.equal(inputSizeRefusal(route, 200000, { reasoningLevel: "on" }), null);
  assert.equal(inputSizeRefusal(route, 200001, { reasoningLevel: "on" }), "over_input_ceiling");
  assert.equal(inputSizeRefusal(route, 300000, { reasoningLevel: "off" }), null);
});

test("request IDs and rate-quota limits are never read as request sizes", () => {
  const none = { requested_input_tokens: null, limit_input_tokens: null };
  for (const message of [
    "free_rate_limited: err_free_prompt_cap (request id: 2026122206090573049284712345)",
    "Quota exceeded for metric: generativelanguage.googleapis.com/" +
      "generate_content_free_tier_input_token_count, limit: 250000, model: gemini-x",
    "Resource exhausted: InputTokensPerMinute exceeded, limit: 10000",
  ]) {
    assert.deepEqual(parseProviderInputFacts(message), none, message);
  }
  assert.deepEqual(
    parseProviderInputFacts("Quota exceeded for input tokens per minute. limit: 45000, " +
      "requested: 46000"),
    { requested_input_tokens: 46000, limit_input_tokens: null }
  );
});

test("real request-size phrasings still parse", () => {
  for (const message of [
    "Limit 8000, Requested 9500, please reduce your message size and try again.",
    "prompt is too long: 9500 tokens > 8000 maximum",
    "you requested about 9500 tokens",
    "input length: 9500",
    "The input token count (9500) exceeds the maximum number of tokens allowed (8000).",
    "9500 input tokens requested",
  ]) {
    assert.equal(parseProviderInputFacts(message).requested_input_tokens, 9500, message);
  }
});

test("an implausible tokenizer offset is neither recorded nor read back", () => {
  const now = Date.now();
  // Values seen in production on 2026-12-22.
  for (const bad of [143_966, 2.026122206090573e24, MAX_TOKENIZER_OFFSET + 1]) {
    const stored = JSON.stringify({ samples: [[120, now], [bad, now]] });
    assert.equal(tokenizerOffsetFor(stored, now), 120);
    assert.equal(tokenizerOffsetFor(recordTokenizerOffsetSample(null, bad, now), now), 0);
  }
});
