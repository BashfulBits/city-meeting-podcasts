- **Operator route unblock endpoint** (`workers/llm-dispatch-v2/src/index.js`,
  `workers/llm-dispatch-v2/src/coordinator.js`). An authenticated
  `POST /v2/routes:unblock` with `{route_id, confirm: "unblock-<route_id>"}` clears one route's
  stored `blocked_until` cooldown in the route ledger (legacy and packed authority), for example
  after a dead upstream or a corrected route. The route health ladder entry is left in place, so
  a laddered route still takes its single half-open probe and its first success resets the
  ladder. No job state, quota, or config changes. Tested in
  `workers/llm-dispatch-v2/test/index.test.js` and
  `workers/llm-dispatch-v2/test/route-health.test.js`.
