// review/58 WP8: chapter-locator packets above 76,000 estimated tokens and up to the overflow cap
// (citypods/chapter_locator.py LOCATOR_OVERFLOW_MAX_INPUT_TOKENS, derived from this route:
// floor(hard_input_ceiling / input_token_ratio)) go to MiniMax M3.1 Flash. Every Worker size gate
// must admit a cap-sized packet on the real compiled route, with the route's output_context_limit
// output the producer reserves for it (citypods/chapter_locator.py locator_max_output_tokens).
import test from "node:test";
import assert from "node:assert/strict";
import DISPATCH_LIMITS from "../src/dispatch_limits.json" with { type: "json" };
import { inputSizeRefusal, routeInputTokenRatio, scaledInputTokens } from "../src/calibration.js";
import { outputTokensForRoute } from "../src/gateway.js";
import { routeFitsContext } from "../src/routes.js";

const ROUTE_ID = "nvidia_minimaxai_minimax_m3_1_flash";
const MODEL = "minimaxai/minimax-m3.1-flash";

const route = { ...DISPATCH_LIMITS.routes_by_id[ROUTE_ID], route_id: ROUTE_ID, model: MODEL };
const RATIO = routeInputTokenRatio(route);
const CAP = Math.floor(route.hard_input_ceiling / RATIO);
const OUTPUT = route.output_context_limit;
const OVER_CEILING = Math.ceil((route.hard_input_ceiling + 1) / RATIO);

test("the MiniMax route carries its measured limits", () => {
  assert.ok(DISPATCH_LIMITS.model_routes_map[MODEL].includes(ROUTE_ID));
  // Limits are measured by probes and may move when a route is re-probed.
  assert.ok(route.input_context_limit > 0);
  assert.ok(route.hard_input_ceiling > 0);
  assert.ok(route.hard_input_ceiling <= route.input_context_limit);
  assert.ok(OUTPUT > 0);
  assert.ok(RATIO > 0);
});

test("a cap-sized locator packet passes every size gate on the MiniMax route", () => {
  assert.equal(inputSizeRefusal(route, CAP), null);
  assert.equal(inputSizeRefusal(route, CAP, { tolerant: true }), null);
  assert.equal(routeFitsContext(route, CAP, OUTPUT), true);
  assert.ok(scaledInputTokens(CAP, RATIO) <= route.hard_input_ceiling);
  assert.ok(scaledInputTokens(CAP, RATIO) + OUTPUT <= route.input_context_limit);
});

test("the route sends its full output limit to a cap-sized packet", () => {
  const payload = { max_tokens: OUTPUT, max_tokens_mode: "route_max" };
  assert.equal(outputTokensForRoute(payload, route, CAP), OUTPUT);
});

test("the route still refuses a packet above its measured input ceiling", () => {
  assert.equal(inputSizeRefusal(route, OVER_CEILING), "over_input_ceiling");
  assert.equal(routeFitsContext(route, OVER_CEILING, OUTPUT), false);
});
