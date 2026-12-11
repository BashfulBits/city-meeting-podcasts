# Deferred decision worker: offline preparation

> **2026-12-10:** the GLiDE pilot, probe and evaluation jobs, images and weights were deleted. Only
> the Karpo route is deployed (see "Diagnosing a stuck Karpo queue" below and review/59). The GLiDE
> setup and canary steps here are a historical record; `prepare`, `launch`, `collect` and
> `settle-failed` have no job to run against.

This directory supplies the gzip JSONL runner, cloud entrypoint and deployment templates.
The original eleven approved one-task canaries were used, followed by ten GPU tests, under the
$4/month gross envelope. Actual charges remain pending reconciliation.
The later guarded ledger records 21 attempts and $2.34 in reservations, with no outstanding
attempt; reservations are not measured charges.
The GitHub workflow starts disabled. A project budget does not automatically guarantee a spend cap.
The completed canaries used regular jobs on a Virginia L4 and an Iowa RTX, not delayed jobs.

On 158 frozen decisions, GLiDE produced 158 structurally valid results (133.92 seconds load,
86.70 seconds inference, 17.63 GiB peak GPU). Karpo 4B produced 158 (100.44 seconds load,
103.06 seconds inference, 10.82 GiB peak GPU), and Karpo 9B produced 158 (149.39 seconds load,
109.34 seconds inference, 18.0 GiB peak GPU). Karpo 9B wall time was 285.53 seconds, close to
the 300-second timeout. Structural validation is not a quality assessment. Both Karpo models
share Qwen lineage with GLiDE; their upstream runtime was experimental and is not repo locked.

## Google Cloud project setup

1. Apply the recurring Google AI Pro credit to a Cloud Billing account. Set **Always use this
   billing account** to apply future grants automatically if desired. Create a dedicated project,
   link it to the same account and confirm the credit is active before provisioning.
   [Google Developer Program credits](https://developers.google.com/profile/help/benefits) ·
   [Cloud Billing project linking](https://docs.cloud.google.com/billing/docs/how-to/modify-project)
2. In the project, enable Cloud Run, Cloud Storage, Artifact Registry, IAM, IAM Credentials and
   Security Token Service. Use a supported region with approved L4 quota for the job and model
   bucket. The canary allows `us-central1` and `us-east4`. Check the Cloud Run
   quota for non-zonal L4. Add a $4 project budget. Use a supported Cloud Run spend cap if
   available and keep the repository launcher guard regardless of budget type.
   [GPU quotas](https://docs.cloud.google.com/run/docs/configuring/jobs/gpu) ·
   [Cloud Run spend controls](https://docs.cloud.google.com/run/docs/jobs-cost-optimization)
3. Create separate private regional buckets for batches and the pinned model. Enable uniform
   bucket-level access and public access prevention. Set a lifecycle on raw batch payloads and
   expired attempts after collection. Preserve `dispatch/admission.json`, receipts and final
   result selections independently of raw payload expiry. Keep only the selected model revision.
   [Object lifecycle](https://docs.cloud.google.com/storage/docs/lifecycle)
4. Set up GitHub Workload Identity Federation using the repository and owner numeric IDs,
   `refs/heads/main`, the `decision-batch.yml` workflow and the protected `decision-batch-canary`
   environment. Use service-account impersonation. Restrict the producer to request and manifest
   creation and reads. The dispatcher needs manifest/chunk reads, admission CAS and read/run with
   overrides on the fixed job. The collector needs execution, manifest, chunk and attempt reads,
   admission CAS, and receipt creation and reads. The task service account needs admission,
   manifest, chunk and model reads as well as attempt-object creation and reads. Keep deploy
   permissions on a separate owner identity.
   [GitHub federation](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-deployment-pipelines)
5. Complete the runtime gates below. Configure repository variables `DECISION_BATCH_WIF_PROVIDER`,
   `DECISION_BATCH_PRODUCER_SA`, `DECISION_BATCH_DISPATCHER_SA`, `DECISION_BATCH_COLLECTOR_SA`,
   `DECISION_BATCH_BUCKET`, `DECISION_BATCH_JOB`, and `DECISION_BATCH_IMAGE_DIGEST`.
   The workflow pins Cloud SDK 593.0.0. The job is a fully qualified resource name and the
   digest has the form `sha256:<64 hex characters>`. Set `DECISION_BATCH_CLOUD_ENABLED=true` only
   when ready. Add a required reviewer to the GitHub environment during a first canary. For
   scheduled Karpo operation (`karpo-tick`), `decision-batch-canary` has no required reviewers
   (since 2026-12-04) so reconciliation runs unattended; the `main`-only deployment branch rule,
   WIF scoping, the live-off variable and the GCS budget fences stay in place.

## Reproducibility gates

1. Build from the dedicated `constraints/decision-gpu.txt` lock for Linux/amd64 and Python 3.12.
   The normal repository lock workflow recompiled the initial upstream GLiDE Torch 2.14.0,
   Triton 3.8.0 and CUDA 13.0 runtime pins. Keep it separate from the WhisperX ASR closure.
   The Docker base digest supplies the C compiler and Python/libc headers for Triton. Cloud Run
   supplies the GPU driver. [Dependency policy](../../review/22-dependency-and-reproducibility-policy.md)
2. Review Fastino's license and notices. Pin the GLiDE-9B source and weights by the reviewed full
   revision `ab54df5acba0eebf7df45560ffdaacd64e32df3b`. Obtain the complete snapshot through an
   approved process, independently verify the snapshot bytes and mount it read-only at the
   configured local path. A directory name is not evidence of model identity.
3. Build with `docker build --platform linux/amd64 -f workers/decision-batch/Dockerfile .` from a
   clean checkout. For a remote build, stage only `pyproject.toml`, `README.md`, `citypods/`, the
   two decision GPU constraints files, `scripts/download_glide_weights.py`, and the worker's
   Dockerfile and Python sources. Use a
   private registry and record the result's digest. The Docker build vendors just the pinned
   GLiDE source and attribution. The model bucket supplies the hash-verified weights at runtime.
   Before loading the weights, the worker checks CUDA 13.0, L4 BF16 and the FLA kernel import.
4. Confirm Cloud Run L4 availability, current image/job schema, GPU/kernel path and driver,
   project and region, scoped service identity, private bucket, retention policy, and read-only
   model mount, including its volume and `volumeMounts` configuration. Set
   `CITYPODS_IMAGE_DIGEST` to the deployed image digest; the worker checks it against the manifest.
   The job template has placeholders and is intentionally not deployable as-is.
   Provisioning and image building are separate from this repository's offline tests.
5. Run `prepare` for each mode from the manual workflow. Record its manifest ID. `launch` checks
   the job definition and reserves $0.09 before calling Cloud Run. It prints the attempt ID
   before submission and the operation or execution name after acknowledgement. The ledger holds
   one outstanding attempt and retains reservations even across months. Its nine-attempt guard
   has not been extended to the later isolated tests; the original eleven attempts are used.
   Use one task, parallelism one, a 300-second timeout and zero task retries.
6. Use `status` and Cloud Run **Executions** to find the fully qualified execution name. Run
   `collect` after a matching execution succeeds. Use `settle-failed` only after the matching
   execution has a terminal failed condition. A launch with no acknowledgement holds its
   reservation. Reconcile it by matching the worker override IDs and provider execution before
   taking another attempt. Compare the regular and delayed billing entries and keep the cloud
   workflow disabled when the canary finishes.

The launcher checks effective Run permissions before making a reservation. If submission still
fails without an execution ID, pause canary dispatch and inspect Cloud Audit Logs and the execution
list. A verified rejection with no execution needs owner reconciliation of the matching
`dispatch/admission.json` generation. Keep the attempt ID and reserved charges, and clear only
that attempt's `outstanding` field with a generation-match write. An empty execution list alone
cannot establish rejection. A generic CLI failure or timeout leaves the reservation fenced.

## Local smoke

Run `python workers/decision-batch/run_batch.py --input input.jsonl.gz --output result.jsonl.gz
--model-dir /local/pinned/glide-9b --token-budget 16384 --max-len 4096` from the repository root.
The worker imports GLiDE lazily after validation, uses its BF16 default and disables vision. It
only publishes complete, validated output. Offline tests use fake inference and make no cloud calls.

A real GPU canary must separately record queue/start, model load, inference and completion times,
peak host/GPU memory, token distribution, validated decisions per second, kernel availability,
and actual total charges. The native API returns one batch as a whole: the worker can report the
start of inference, but cannot observe first result time inside that call without runtime changes.
The intended recurring design uses delayed batches, subject to the gates below. Keep results
private and expiring; collect no evidence text in telemetry. Do not promote this shadow output to
judge votes without the qualification and maintainer decision described in review/59.

The bounded-buffer FUSE canary loaded GLiDE directly in 109.71 seconds and returned 158/158
structurally valid results after 87.11 seconds of inference. Peak host RSS was 16,748,707,840
bytes against a 16 GiB limit. All 13 object generations matched the trusted manifest before and
afterward, but FUSE does not pin generations and the run did not rehash mounted bytes. See
review/59 for the comparison, integrity caveat, and pending billing reconciliation.

The 6-CPU/24-GiB FUSE and 4-CPU/16-GiB authenticated streaming prototypes each returned 158
structurally valid results. Streaming used pinned object generations and verified 64-MiB slice
hashes, with a kernel cgroup peak of 2,598,539,264 bytes and 206.03 seconds total processing.
That run used an experimental image; the opt-in repository adapter is described below. Numerical
outputs differed slightly
between configurations, including one NOUL threshold crossing against the 6-CPU FUSE run;
review/59 records the comparison and its limits. Charges remain pending billing reconciliation.

The eight-reader streaming follow-up returned all 158 rows exactly as the four-reader run,
including numerical values. Load fell from 115.954 to 90.382 seconds; inference was 86.959
seconds and total processing was 177.362 seconds. Kernel cgroup peak was 2,600,767,488 bytes;
GPU allocator peak was 18,936,318,976 bytes. This is one paired observation. The ledger includes
a $0.09 reservation for this execution, not a measured charge. The original job spec was restored
and verified. See review/59 for integrity, test and billing details.

### Authenticated streaming experiment

The worker supports an opt-in authenticated streaming path through
`CITYPODS_MODEL_SLICE_MANIFEST`, a local path to a trusted slice manifest. It is mutually
exclusive with `CITYPODS_MODEL_MANIFEST`; with neither, the existing local-directory path
continues to apply. The worker still needs access to the pinned model-code revision in the image.
`CITYPODS_DECISION_GPU` selects `L4` (the default) or `RTX_PRO_6000`; the runtime also checks
its actual GPU name, BF16 support and CUDA version before loading. This option does not provision
or select a GPU. Set `CITYPODS_MODEL_STREAM_WORKERS` to an integer from 1 through 32
(default 8) to bound concurrent range reads. One RTX PRO 6000 canary passed structural
validation; recurring or production use still requires the qualification described in review/59.

Generate a candidate manifest offline from a trusted, generation-pinned full-object manifest
and matching local files:

```sh
python -m scripts.derive_glide_slices trusted-objects.json /path/to/model > candidate-slices.json
```

The derivation verifies every file's full SHA-256 and size before returning slice hashes. The
input manifest's authenticity and the mapping between it and the cloud object generations must
be independently established; the output must be reviewed and protected as a trust root before
use. The loader verifies each slice before copying it and discards a partial model after a failure.
See [streaming package documentation](../../citypods/weight_streaming/README.md) for the adapter
contract and memory bounds. L4 and RTX PRO 6000 canaries passed structural validation; those
results do not by themselves establish model quality or qualify recurring use.

## Intended recurring pilot

Use the implemented authenticated eight-reader streaming loader on L4; RTX PRO 6000 is optional.
The proposed recurring dispatcher submits a delayed batch when its measured fill target is reached
or the oldest item has waited 24 hours. Benchmark approximately 400 decisions; quiet queues can run
once daily. Aggregation and scheduling are not implemented by the manual canary. The 24-hour target
covers enqueue to submission, subject to scheduler cadence; delayed provisioning can add up to
12 hours, followed by runtime and collection. Completion within 24 hours is not guaranteed without
a policy change.

The final-image observation estimates `104.082 + 88.177 × 400 / 158 = 327.3` seconds per batch.
At one daily execution for 30 days, estimated delayed compute is 39,278 vCPU-s ($0.495),
157,111 GiB-s ($0.220), and 9,819 GPU-s ($1.833), totaling $2.548 gross or $1.833 if pooled
CPU/RAM free-tier headroom covers it. Startup, storage and builds are excluded; linear scaling
and the single 158-decision observation are not qualification of a 400-decision run.

Keep the workflow disabled: the existing 300-second timeout and per-attempt admission cap cannot
cover this estimate. Before 400-decision production admission, update and test the admission guard
with a safe bounded timeout ceiling and corresponding worst-case reservation, confirm the $4 gross
budget including ancillary costs, and complete scale, delayed-mode and model-quality qualification.
The 16-reader and prefetch comparisons in review/59 are single observations and do not establish
a better production default.

## Diagnosing a stuck Karpo queue

If `karpo-tick` reports a model `idle` while `/v2/stats` shows queued Karpo jobs, call the
bridge-token-only `POST /v2/decision-batches:inspect` with `{"schema_version": 1, "model":
"karpo-9b-fp8"}` (or `karpo-12b-fp8`), or dispatch `decision-batch.yml` with action
`karpo-inspect`, which holds the token and prints both models. It groups that model's jobs by state, claim mode
(`live` or `canary`) and terminal reason, lists the oldest open rows, and returns the stored
counters and claim. A live claim only takes `live`-mode queued jobs. The call scans the jobs
table once, so run it by hand, not on a schedule. Judge summaries count failed submissions as
`errored_submit:<model>:<reason>`. A shadow packet blocked by its
terminal-failure marker is skipped and counted as `shadow_blocked:<model>`.
