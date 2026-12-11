// Write a synthetic capture.csv + schema.csv for bench/route-selection/load_replay.py.
// Usage: node synthesize_capture.mjs <rebuilt-lab-dir> <out-dir> [jobs] [now-ms]
//
// The rows come from the lab's own coordinator running on in-memory SQLite, so they match its
// schema. The queue is invented: it is NOT the production capture the recorded numbers came from.
import { writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const [lab, out, jobCount = "600", nowMs = "1793326413031"] = process.argv.slice(2);
if (!lab || !out) throw new Error("usage: synthesize_capture.mjs <lab-dir> <out-dir> [jobs] [now]");

const worker = resolve(lab, "workers/llm-dispatch-v2");
const load = (path) => import(pathToFileURL(join(worker, path)).href);
const { LLMSchedulerDO } = await load("src/coordinator.js");
const { createMockSqlStorage, withTestReservations } = await load("test/helpers.js");

const MODEL_SETS = [
  ["gemini/gemini-3.1-flash-lite"],
  ["tencent/hy3", "gemini/gemini-3.1-flash-lite"],
  ["nvidia/nemotron-3-ultra-550b-a55b:free", "tencent/hy3"],
  ["deepseek/deepseek-v4-flash", "deepseek/deepseek-v4.1-flash"],
];

// Fixed clock, so two runs produce the same rows.
const now = Number(nowMs);
let tick = 0;
Date.now = () => now - 3_600_000 + tick;

const { sql, storage } = createMockSqlStorage();
const coordinator = new LLMSchedulerDO(
  { storage },
  withTestReservations({
    MAX_JOBS_PER_UTC_DAY: String(Number(jobCount) + 1),
    MAX_WRITES_PER_UTC_DAY: "1000000",
  }),
);
coordinator._transactionSync(() => coordinator._ensureQueuedJobCounter());

for (let i = 0; i < Number(jobCount); i += 1) {
  tick = i;
  const id = `synthetic-${String(i).padStart(5, "0")}`;
  const result = await coordinator.enqueueBatch([
    {
      id,
      idempotency_key: id,
      request_digest: id,
      policy_json: JSON.stringify({
        allowed_models: MODEL_SETS[i % MODEL_SETS.length],
        allow_paid: false,
      }),
      prompt_family: "tags",
      input_token_estimate: 500 + (i % 7) * 400,
      max_output_token_estimate: 200 + (i % 3) * 100,
      payload_key: `payloads/${id}/request.json`,
      priority: i % 2,
    },
  ]);
  if (result.accepted.length !== 1) {
    throw new Error(`job ${id} was not accepted: ${JSON.stringify(result)}`);
  }
}

const TABLES = [
  "jobs", "job_models", "routes", "providers", "estimates", "dispatch_pause",
  "ingress_purpose", "attempt_usage", "scheduler",
];
const quote = (value) => `"${String(value).replaceAll('"', '""')}"`;

const schema = sql.exec("SELECT sql FROM sqlite_schema WHERE type='table' AND sql IS NOT NULL");
writeFileSync(join(out, "schema.csv"), ["sql", ...schema.map((r) => quote(r.sql))].join("\n"));

const rows = ["tbl,data"];
for (const table of TABLES) {
  const columns = sql.exec(`PRAGMA table_info("${table}")`).map((c) => c.name);
  for (const row of sql.exec(`SELECT * FROM "${table}"`)) {
    rows.push(`${table},${quote(JSON.stringify(columns.map((c) => row[c])))}`);
  }
}
writeFileSync(join(out, "capture.csv"), rows.join("\n"));
console.log(`wrote ${jobCount} synthetic jobs to ${out}`);
