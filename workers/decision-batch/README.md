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
lock hash and weight manifest generation and SHA-256. The job itself is the only copy:
`karpo-tick` reads the pin from it, and refuses to launch if the job or weight manifest differ.

## Operating it

The dispatch Worker's cron starts `karpo-tick` every two hours (`config/producer_triggers.yml`);
the workflow's own schedule is the fallback. Each tick it reconciles finished executions, then
starts at most one execution per model at a time, up to four a UTC day, under the monthly cap. One
execution takes up to 5,000 questions, as many as fit the one-hour task timeout.
`DECISION_BATCH_KARPO_LIVE_ENABLED` (both the environment variable and the Worker secret) turns
live admission off. The environment has no required reviewers so reconciliation runs unattended;
its `main`-only branch rule, WIF scoping and the budget fences stay in place. Manual actions:
`status` (print the admission ledger), `karpo-canary` and `karpo-inspect`.

## Rebuilding

Nothing to do by hand. The `image` job in `decision-batch.yml` compares each job's
`citypods-inputs` label with a hash of the image inputs (`scripts/karpo_image.py`: the lock, the
Dockerfile, the worker files and `karpo_stream.py`). When they differ, on a push that touches them
or on any tick, it builds, pushes and redeploys both jobs, pin included. It runs as
`decision-deployer`, which may only push to the `decision-worker` repository, update the two jobs
and act as their runtime account. A failed rebuild leaves the previous image running.

The automatic rebuild runs no canary (the outputs are shadow-only). Run `karpo-canary` and the
review/59 exact-verdict gate before anything relies on Karpo answers, or after a change to the
runtime such as torch or CUDA. Canary job ids derive from model, stage and packet index, so a
finished canary never reruns: pass a new `karpo_variant` (for example `r2`) to seed a fresh set.
Other `citypods/` changes reach the image at its next rebuild.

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
