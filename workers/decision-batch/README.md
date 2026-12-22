# Karpo decision worker

The Cloud Run image and entrypoint for the Karpo 9B/12B FP8 decision batches
([review/59](../../review/59-deferred-decision-batches.md)). Today they serve only the judge
shadow sample; they publish and decide nothing.

| File | Role |
|---|---|
| `karpo.Dockerfile` | The deployed image: the `decision-gpu` lock, `citypods/`, the fla configs and the pinned Karpo runner |
| `karpo_cloud_batch.py` | Entrypoint: checks the deployment pin and weight manifest, streams the weights, runs one attempt |
| `karpo_batch.py` | Adapts Karpo's responses to the worker contract |
| `cloud_batch.py` | Fenced run of one sealed attempt: claim, run, publish a result once |
| `run_batch.py` | Validates a gzip JSONL batch and runs it through a model |

## What is deployed

Project `citypods-decisions`, region `us-east4`: the jobs `citypods-karpo-9b-fp8-l4` and
`citypods-karpo-12b-fp8-l4` (4 vCPU, 16 GiB, one non-zonal L4, delayed execution), one image in
Artifact Registry, the FP8 shards and small model files in the `us-east4` model bucket, and the
batch bucket (admission ledger, manifests, requests, attempts and receipts). Jobs use Direct VPC
with all egress through the private network and a dedicated runtime service account.

Each job's `CITYPODS_KARPO_DEPLOYMENT_PIN` fixes the model, checkpoint, image digest, dependency
lock hash and weight manifest generation and SHA-256. The same pins are stored as
`DECISION_BATCH_KARPO_{9B,12B}_PIN` in the `decision-batch-canary` GitHub environment, and
`karpo-tick` refuses to launch if the job, lock or manifest differ.

## Operating it

The dispatch Worker's cron starts `karpo-tick` every two hours (`config/producer_triggers.yml`);
the workflow's own schedule is the fallback. Each tick it reconciles finished executions, then
admits at most one launch per model per UTC day under the $8 gross monthly cap.
`DECISION_BATCH_KARPO_LIVE_ENABLED` (both the environment variable and the Worker secret) turns
live admission off. The environment has no required reviewers so reconciliation runs unattended;
its `main`-only branch rule, WIF scoping and the budget fences stay in place. Manual actions:
`status` (print the admission ledger), `karpo-canary` and `karpo-inspect`.

## Rebuilding

Build with `docker build --platform linux/amd64 -f workers/decision-batch/karpo.Dockerfile .`,
push to the private registry, redeploy both jobs with the new digest, and update both pins. A
regenerated `constraints/decision-gpu.txt` changes the lock hash, so it needs the same steps. Run
`karpo-canary` and the review/59 exact-verdict gate before trusting a new image. Canary job ids derive from model, stage and packet index, so a finished canary never reruns: pass a new `karpo_variant` (for example `r2`) to seed a fresh set. Derived FP8 weights
and their manifests are covered in review/59.

## Diagnosing a stuck Karpo queue

If `karpo-tick` reports a model `idle` while `/v2/stats` shows queued Karpo jobs, dispatch
`decision-batch.yml` with action `karpo-inspect`. It prints, for each model, the jobs grouped by
state, claim mode (`live` or `canary`) and terminal reason, the oldest open rows, and the stored
counters and claim. A live claim only takes `live`-mode queued jobs. The call scans the jobs table
once, so run it by hand, not on a schedule. Judge summaries count failed submissions as
`errored_submit:<model>:<reason>`. A shadow packet blocked by its terminal-failure marker is
skipped and counted as `shadow_blocked:<model>`.

## History

The GLiDE pilot, its setup steps and canaries are recorded in review/59; its cloud resources and
code were removed on 2026-12-10.
