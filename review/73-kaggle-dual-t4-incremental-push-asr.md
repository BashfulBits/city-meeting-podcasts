# review/73 — Kaggle dual-T4 batched transcription (incremental push)

**Status: L3 — implemented in PRs #3295, #3297, #3298 and the follow-ups listed in review/11; awaiting the live canary (§8) before `KAGGLE_ENABLED` is set.** Replaces the retired Beam lane with Kaggle's free weekly GPU
quota (GPU T4 x2). It adds one *dispatch-style* backend (`kaggle`) next to the pull workers (Modal,
GCP Batch, GitHub CPU).
(Since 2026-12-22 `gcp-batch` is superseded by the Google TPU worker, review/72.) It does **not** change the ASR recipe, the artifact schema, the lease ledger
or the owned-block record merge. Maintainer decisions are recorded in §10.

Related: review/18 (leases, owned-block merge), review/67 §5.10–5.13 (production decode recipe and
loop audit), H14 (`citypods/compute/`), review/22 (dependency policy). review/72 is a separate
TPU design and is independent of this one.

---

## 0. Bottom line

1. **Kaggle cannot be a pull worker** (no inbound ports, quota metered per session, and we keep R2
   CAS credentials off it). GitHub Actions stays the control plane; Kaggle is a **stateless batch
   executor**: GitHub claims leases and pushes a kernel, the kernel transcribes and **sends every
   result to a Cloudflare Worker the moment it finishes**, GitHub harvests from the bucket and never
   depends on the kernel's output files.
2. **Harvest reuses the existing adoption path.** The harvester validates a staged transcript,
   promotes it to its final content-addressed key, and lets `_run_transcribe_item`'s adoption branch
   queue the owned record. `records → budget → lease` ordering is unchanged. No new commit path.
3. **Same recipe, no version bump.** The kernel runs `citypods.asr.transcribe(batch_size=8)` from the
   dispatching commit SHA with the pinned `constraints/asr.txt` closure and the pinned model
   revision. `ASR_PIPELINE_VERSION` is untouched, nothing is re-queued (AGENTS.md pipeline-bump rule).
4. **Kaggle's CLI exposes the real quota** (`kaggle quota`: used / reserved / total allowed this
   week), a session `--timeout`, and an accelerator name for T4 x2 (`NvidiaTeslaT4`). Quota is
   therefore read, not guessed (§2.2).
5. **Cost: $0.** Public repo (free Actions minutes), Worker free plan, R2 staging well inside the free
   tier, B2 transactions free.

---

## 1. What exists and what is missing

| Need | Existing piece |
|---|---|
| Ordered backlog, long-first | `work.json`, `backlog_priority`, `prefer_min_duration_hours` |
| Exclusive ownership | `ops/work_leases.py` `claim` / `renew` / `release` / `abandon` / reaper |
| Durable completion | content-addressed VTT + words sidecar, `push_records_merged(owned_uids=…)` |
| Idempotent re-run | adoption in `ExternalTranscribeWorker._run_transcribe_item` |
| Budget ledger (CAS) | `compute/budget.py` `reserve_if_available` / `settle_reservation` |
| Decode recipe | `asr.transcribe(batch_size=8)`, `_BATCHED_VAD_PARAMETERS` |
| Post-hoc safety net | `asr_audit.yml` loop repair (review/67 §5.13) |

Missing: a **weekly budget cycle**, the **ingest Worker**, a manifest/receipt format, the
dispatch/harvest module, a Kaggle kernel script, and workflows.

## 2. Capacity and Kaggle facts

### 2.1 Throughput

| Measurement | Value | Source |
|---|---|---|
| L4, batch 8, 2 h meeting | **92× real time** | review/67 §5.11 |
| T4 vs L4, **sequential**, one GPU | 1.63× slower (22.7 audio-h/GPU-h) | review/67 §3.4 |
| Estimate: batched, **one** T4 | ~55–60× | 92 ÷ 1.63 |
| Estimate: batched, **both** T4s | ~110× aggregate | 2 × above |

The 22.7 figure is single-T4 sequential; the dual-T4 batched figure is the 110× line. Ceiling for 30
quota-hours: ~3,300 audio-hours. Planning number after boot (~10 min/session), per-item download, VAD
on **4 shared vCPUs**, and sessions that end early: **~2,000–3,000 audio-hours/week**. The canary
(§8) replaces every number in this section.

### 2.2 Kaggle CLI facts (read from `kaggle` 2.2.5 / `kagglesdk` 0.1.40 source, 2026-12-18)

| Fact | Detail | Design use |
|---|---|---|
| Auth | `KAGGLE_API_TOKEN` env (new token); legacy `KAGGLE_USERNAME`/`KAGGLE_KEY` also read | one environment-protected Actions secret |
| Push | `kaggle kernels push -p DIR [-t SECONDS] [--accelerator NAME]`; metadata: `id`, `title`, `code_file`, `language`, `kernel_type` (`script`/`notebook`), `is_private`, `enable_gpu`, `enable_internet`, `machine_shape`, `dataset_sources`, `kernel_sources` | script kernel, private, internet on |
| Accelerator | `machine_shape` / `--accelerator`; CLI help names **`NvidiaTeslaT4` = GPU T4 x2**. A retired name (e.g. `NvidiaTeslaP100`) is **silently substituted by the server** | kernel asserts 2 CUDA devices and exits non-zero otherwise |
| Timeout | `-t` → `session_timeout_seconds` | hard cap on quota burn per run |
| Quota | `kaggle quota --format json` → per resource `{resource, used, remaining, total, refreshAt}` with hours to two decimals (the SDK also has `time_reserved`/`minimum_time_allowed`; the CLI does not print them) | authoritative weekly guard; the allowance is *dynamic* (30 h is a minimum). Reserved time is covered by our ledger and `reserve_units` |
| Status | `KernelWorkerStatus`: QUEUED, RUNNING, COMPLETE, ERROR, CANCEL_REQUESTED, CANCEL_ACKNOWLEDGED, NEW_SCRIPT; `kaggle kernels status owner/slug` | liveness only |
| Logs | `kaggle kernels logs` | diagnostics when a run dies before it reports |

Still unverified until the canary: whether T4 x2 is metered 1× or 2× against quota (compare
`time_used` before/after), the GPU session cap, and queue-wait distribution.

## 3. Architecture

```
GitHub Actions (control plane)                                     Kaggle kernel (executor, no secrets)
┌─────────────────────────────────────────┐                       ┌──────────────────────────────────┐
│ kaggle-asr.yml                          │                       │ run.py (manifest embedded)       │
│ 1 harvest previous runs                 │   kaggle kernels      │ boot: pip -c constraints,        │
│ 2 quota guard (API ∧ ledger)            │ ──── push ──────────▶ │       clone @SHA, model @rev     │
│ 3 select + claim leases kaggle:<run>    │                       │ 2 workers (1 per GPU), 1 queue   │
│ 4 write manifest to R2, mint run token  │                       │ per item: GET audio (public)     │
│ 5 push kernel                           │                       │   transcribe(batch_size=8)       │
└─────────────────────────────────────────┘                       │   PUT words → vtt → receipt      │
      ▲  harvest cron (~30 min)                                   └───────────────┬──────────────────┘
      │  verify → promote → adopt → settle                            Bearer run token │ PUT (sha256)
      │                                                                              ▼
      └──── R2 staging  kaggle-runs/<run>/…  ◀──────── kaggle-ingest Worker (R2 binding, write-once)
                │ promote after validation
                ▼
        B2  transcripts/<src>/<uid>-asr-<recipe>.vtt|.words.json   (final keys)
```

### 3.1 Why a Worker instead of presigned URLs

| | Presigned PUT to B2/R2 | `kaggle-ingest` Worker → R2 staging (chosen) |
|---|---|---|
| Secrets on Kaggle | per-key URLs, expiry ≤7 d | one run-scoped token, expiry ≤ run window |
| Size / content checks | none (PUT cannot cap size) | size cap and **SHA-256 verified at ingest** |
| Overwrite of a good object | possible within expiry | **write-once**: same sha ⇒ 200 (idempotent), different sha ⇒ 409 |
| Destination chosen by | the URL | the Worker, from the manifest in R2 — the kernel cannot name a key |
| Storage creds | none | none on the Worker (R2 *binding*); B2 creds stay on GitHub |
| Observability | none | per-request logs, per-run counters |
| Extra hop | none | one copy at harvest (R2 → B2), free egress |
| Bottleneck risk | none | Worker free plan 100k req/day vs ≈3 PUTs per item, ≤~1,000 items/day: 3% of the limit |

Worker→B2 directly would put B2 credentials on the Worker; staging in R2 avoids that and gives the
validate-before-final step that closes the overwrite risk. Staging objects expire by R2 lifecycle
rule (7 days) and are deleted after a successful promote.

### 3.2 No-data-loss ladder

1. Per-item PUT with 6 retries over ~30 min (exponential backoff + jitter); the PUT carries the
   SHA-256, so a retried or duplicated request is idempotent.
2. Finished items wait in a local spool (`/tmp/spool`); a sender thread drains it, so a slow Worker
   never blocks the GPUs.
3. At exit the kernel retries everything still unsent once more. Any remainder is packed into **one**
   `/kaggle/working/spool.tar` (one file: the ~500-file cap is irrelevant) and the run's `summary`
   receipt lists the uids inside.
4. The harvester, on seeing a terminal kernel whose summary reports unsent items, runs
   `kaggle kernels output` and ingests the tar through the same verification path. This is the only
   place `kernels output` is used.
5. Anything still missing is `abandon()`ed (requeued, no failure count: deferred ≠ failed).

## 4. Components

### 4.1 Weekly budget cycle — `citypods/compute/budget.py`, `policy.py`

* `weekly_cycle_key(now, *, rollover_weekday=5, rollover_hour_utc=0) -> str` — the UTC date of the
  most recent rollover (`YYYY-MM-DD`, Saturday 00:00 UTC by default; weekday 0=Mon).
* `BackendBudgetPolicy` gains `cycle: str = "monthly"` (`"monthly"` | `"weekly"`) and
  `rollover_weekday: int = 5`. `weekly` reads the cap from `weekly_units` (alias of the existing
  generic cap field) so no dollar wording leaks into a quota-hours budget.
* `ExternalTranscribeWorker._budget_cycle_key` dispatches on `policy.budget.cycle`.
* Units are **quota seconds** (`unit_label: quota_second`); a reservation is the planned session
  length, settled to the observed wall time.
* Existing monthly and `campaign` behaviour is byte-for-byte unchanged (regression tests below).

### 4.2 Ingest Worker — `workers/kaggle-ingest/`

* `PUT /v1/runs/{run_id}/{uid}/{kind}` with `kind ∈ {words, vtt, receipt}`; headers
  `Authorization: Bearer <token>`, `X-Content-SHA256`, `Content-Length`.
* Token = `base64url(run_id | expires_at | HMAC-SHA256(INGEST_SECRET, run_id|expires_at))`, checked in
  constant time; the Worker also requires `kaggle-runs/{run_id}/manifest.json` to exist in the
  bucket binding and `uid` to be in it. `kind` + manifest determine the staging key
  `kaggle-runs/{run_id}/{uid}.{kind}`; the request path never contains a key.
* Streams the body to R2 through a `DigestStream`; rejects mismatched sha (`422`), oversize
  (`413`; words ≤ 64 MiB, vtt ≤ 16 MiB, receipt ≤ 64 KiB), unknown run/uid (`404`), expired or bad
  token (`401`), existing object with a different sha (`409`). Same sha ⇒ `200 {"duplicate": true}`.
* `GET /v1/health` (no auth) returns `{ok:true}` for the kernel's boot check.
* Config: R2 binding `STAGING`, secret `INGEST_SECRET`. Deployed by
  `kaggle-ingest-deploy.yml`, mirroring `granicus-worker-deploy.yml` (tests first).

### 4.3 Dispatch and harvest — `citypods/compute/kaggle.py`

```python
@dataclass(frozen=True) class KaggleRunItem: source_key, uid, audio_url, duration_s, recipe, key_vtt, key_words
@dataclass class KaggleRun: run_id, sha, created_at, deadline_at, wall_budget_s, items, status, owner, version_ref
def plan_run(worker, policy, *, now, quota) -> KaggleRun | None
def dispatch(...)   # claim → manifest to R2 → token → write kernel dir → `kaggle kernels push`
def harvest(...)    # per run: status, receipts, verify, promote, adopt, renew/abandon, settle quota
def quota_snapshot(runner) -> QuotaSnapshot   # parses `kaggle quota` JSON
```

* **Run ledger:** `state/kaggle_runs.json`, R2 CAS (the file name matches a coordination prefix).
* **Spendable seconds** = `min(ledger spendable, quota.total_allowed − used − reserved − reserve)`.
  If `kaggle quota` fails, fall back to the ledger alone and say so in the log.
* **Selection:** the same policy as every pull worker, with no Kaggle-specific rules. Candidates
  come in `ExternalTranscribeWorker.run()`'s phases: untranscribed episodes in the preferred
  durations (`_base_candidates`), then the other durations (`_other_duration_candidates`), then
  older-version transcripts to refresh (`_refresh_candidates`, review/67 §7.6, switched by
  `defaults.asr_refresh_stale_transcripts`), each phase only once the previous one drained: not cut
  short by the item cap or the lease-probe cap, and nothing held back for not fitting the wall
  budget. Within a phase the usual `_without_suppressed` / `_admit_claim` ordering and checks
  apply. Item count capped at `max_items_per_run`; planned audio = `wall_budget × learned_ratio`
  using `observe_runtime_estimate`. Lease probes are bounded like the pull workers' (the larger of
  the worker's scan limit and `max_items + 50`).
* **Claim:** `work_leases.claim(owner=f"kaggle:{run_id}", ttl=lease_ttl_seconds)`; the harvester
  **renews** every pass while the kernel is QUEUED/RUNNING.
* **Verify (never trust Kaggle's bytes):** receipt schema and `run_id`/`uid` match; `model_rev`,
  `citypods_sha` and `faster_whisper`/`ctranslate2` versions equal the manifest's; staged sizes equal
  receipt; the words sidecar parses and passes `has_valid_timed_words`; transcript text is untrusted.
* **Promote:** `storage.put_file(final_key, …)` for words then vtt (B2 transactions free), then the
  adoption branch of `_run_transcribe_item` (`allow_adopt=True`) with
  `_claim_owner_by_uid[(src, uid)] = "kaggle:<run_id>"`, `_flush_pending_transcripts()`,
  `_settle_claims_done()`.
* **Failures:** `decode-error` → `_quarantine_media_decode`; `oom`/`timeout` → `abandon()` +
  `_record_timeout_backoff`; `invalid-words` → `_record_invalid_words_backoff`; no receipt at a
  terminal run → `abandon()` with no backoff.
* **Quota settle:** observed wall seconds (summary receipt `wall_s`, else status timestamps) via
  `settle_reservation`; the next dispatch re-reads `kaggle quota`.
* **CLI:** `citypods compute kaggle-dispatch [--dry-run]`, `kaggle-harvest`, `kaggle-quota`.

### 4.4 Kernel — `workers/kaggle-asr/`

`run.py` (single script, **no `citypods` import before the clone**), `kernel-metadata.json.tmpl`,
`README.md`.

* **Boot:** check Worker `/v1/health`; assert `nvidia-smi` lists 2 GPUs; shallow-clone the public repo
  at `manifest.sha`; `pip install -c constraints/asr.txt '.[storage,asr-transcribe]'`; verify
  `sha256(constraints/asr.txt)`; fetch the model at `HF_PREFERRED@HF_PREFERRED_REVISION`; set
  `LD_LIBRARY_PATH` to the pip-installed cuBLAS/cuDNN (same recipe as `gcp_batch.py`).
* **Workers:** one subprocess per GPU (`CUDA_VISIBLE_DEVICES`) that loads its model before the first
  item arrives, and a sender thread draining the spool. Items are not handed to a GPU in claim
  order: see "CPU prefetch" below.
* **Per item:** audio URL must be under one of the manifest's `audio_origins`; `transcribe(batch_size=8)`;
  `has_valid_timed_words`; PUT **words → vtt → receipt** (receipt last, so a receipt implies both).
  Failed items PUT a `status: failed` receipt with a coarse reason.
* **Deadlines:** stop *starting* items at `stop_new_items_at`; per-item timeout from duration; exit 0
  after draining. Kaggle `-t` is set to `wall_budget + 20 min` as the hard backstop.
* **Receipt:** `{run_id, uid, status, reason?, audio_s, wall_s, gpu, sha256_words, sha256_vtt,
  bytes_words, bytes_vtt, versions{faster_whisper, ctranslate2, citypods_sha}, model_rev,
  compute_type}`.

**CPU prefetch (keeping the GPUs fed).** A GPU that waits for a download, ffmpeg or a result upload
is paid-for quota doing nothing, and the waste hides in short runs: it shows up when a long
recording follows short ones. So all CPU work is off the GPU path:

* **Threads, not one per GPU.** `download_threads` (4, network-bound) feed `decode_threads` (3,
  CPU-bound) through a small bounded queue; the manifest's `asr.prefetch` overrides the defaults.
  Decode throughput scales poorly with threads (about 1.45x for three, measured on one-hour files)
  but a one-hour file decodes in about 4 s against about 530 s of GPU time per item, so decode is not
  the limit; download and the VAD/feature step are the candidates the profile separates.
* **Ready first.** The scheduler gives a free GPU the first *decoded* item, not the next claimed one.
  Claim order is longest-first (or the manifest's `asr.order: "as-given"` for a shuffled batch).
* **Memory.** Decoded audio is float32 at 16 kHz, 230 MB per hour. `decode_to_file` streams PyAV
  frames through the same resample and s16-to-float32 steps as `faster_whisper.decode_audio` into a
  file on tmpfs (`/dev/shm`), so a decode holds one chunk (about 31 s) instead of 2.5x the
  recording; a test asserts the samples are bit-identical. A `MemoryBudget` (16 GiB default, clamped
  to 90% of free tmpfs and half of available RAM, since tmpfs is RAM; the kernel first tries to
  remount `/dev/shm` large enough and records the outcome) blocks decode threads until a GPU releases memory; an item larger than the
  whole budget runs alone rather than deadlocking. The budget is also enforced while a file grows
  (a wrong or missing `duration_s` cannot be trusted): a decode that outgrows its reservation while
  others hold memory, or that fills tmpfs, is re-decoded to the disk directory instead of failing.
  A worker replaced after a timeout is told apart by a generation number, so a late event from the
  old process cannot free the new one's slot. The GPU process maps the file copy-on-write, so
  nothing is copied between processes. If `/dev/shm` has under 512 MiB free the files go to disk
  with a logged warning (`decoded_store: "disk"` in the profile): correct, but the page cache then
  decides what reaches the SSD. The compressed download is a `SpooledTemporaryFile` (in memory up
  to 256 MiB, then a file in the tmpfs directory, never `/tmp` on the disk). A missing
  `duration_s` is read from the container (`probe_duration_s`) to size the reservation, and the
  decoded length then sets the watchdog, the receipt's `audio_s` and the profile. The profile
  records disk read/write MiB, CPU iowait and the number of spills, so a disk in the critical
  path shows up (the 2026-12-20 precompute canary had two spills and a budget pinned at its 8 GiB
  ceiling). Only the small finished transcripts are spooled to disk, by design, so a Worker
  outage cannot lose one.
* **Profile.** `_run` summary `profile` and a `KAGGLE_PROFILE` log line: per GPU `occupied_s` (a
  worker held an item), `generate_s` (the GPU generating), `starved_s` (idle while undispatched work
  existed: the CPU side was behind), `tail_idle_s` (idle with nothing left), and per item
  download/decode/queued/setup/generate/post/spool seconds. These are elapsed phase times, not
  device-active time: `setup_s` is the `transcribe()` call before the first segment (VAD, features
  and, with no language set, language detection, which touches the GPU) and `generate_s` consuming
  the segments (some CPU work included). `occupancy - generate_share` is therefore an upper bound
  on CPU time inside the worker. The summary carries per-item rows only while it stays under
  32 KiB (the Worker refuses receipts over 64 KiB).
* **Precompute (`asr.prefetch.precompute`, on by default for batched decoding; `--no-precompute`
  turns it off).** On the 25-item shuffled
  canary (98x realtime, GPUs held 97% of the time) 20% of GPU time was `setup_s`: VAD, chunk
  collection and mel features that `BatchedInferencePipeline.transcribe` runs on the CPU before the
  first batch. `citypods.asr.prepare_batched_inputs` does that in a prefetch thread and writes the
  feature rows to tmpfs (the waveform is then deleted); the GPU worker passes a
  `PrecomputedInputs` to `transcribe()`, which still calls the real pipeline with its VAD result,
  collected chunks and per-chunk features replayed from the precomputed data, so language
  detection, options, decoding and timestamp restoration are faster-whisper's own. Rows are stored
  untrimmed (3001 frames) with per-chunk frame counts, because the pipeline trims one frame and
  language detection concatenates the unpadded chunks. Output was byte-identical on `small.en` and
  on the production turbo model (language set and detected; a 4.5 min meeting clip and a 10 min
  dead-air clip). A recording holds 2.8x its waveform size while prepared (waveform, the speech
  chunks VAD collects, features) and 0.8x afterwards. Written against faster-whisper 1.2.1, which
  `constraints/asr.txt` pins; `tests/test_asr_precompute.py` has an opt-in parity test
  (`CITYPODS_PARITY_MODEL`, `CITYPODS_PARITY_AUDIO`) to run when that pin moves.
* **Is the GPU really busy, is the CPU free?** `profile.resources` holds per-GPU `nvidia-smi`
  utilization (share of each second in which a kernel ran) and peak memory, overall and while a
  worker held an item, plus the vCPU busy share, sampled once a second. Each item row reports the
  seconds inside CTranslate2's `encode`, `generate`, `align` and `detect_language` across the whole
  `transcribe` call, setup and generate together (a `TimedCt2` proxy; timing only). `align` is word timestamps: a GPU decoder
  pass over the text tokens using the encoder output already on the GPU, then the median filter
  and DTW on the CPU; faster-whisper's Python then splits words and merges punctuation. All of it
  runs serially in the worker's loop after each batch's decode, so the GPU idles during the CPU
  parts; the remainder (`setup_s + generate_s` minus the ct2 calls) is that serial Python.
* **Canary.** `kaggle-canary.yml` `small-run` with `shuffle: true` (`kaggle-dispatch --shuffle`)
  profiles 20-30 items in random order and prints the profile in the job summary.

### 4.5 Compute type — `int8` vs `int8_float16` on T4

* `compute_type` is part of `asr_spec_hash`, fed from `city.asr_compute_type` (production: `int8`).
  The CPU lane and the GPU lanes already realize that one label with different arithmetic and share
  one hash by design (review/67 §5.11). A per-backend *runtime* compute type is therefore consistent
  with precedent **iff it is measured equivalent**; it does not touch the hash and needs no backfill.
* Mechanism: `tasks.transcript-asr.runtime_compute_type` (kernel manifest field). Default **unset =
  `city.asr_compute_type`**, i.e. `int8`, so the first canary matches Modal/GCP.
* Equivalence argument and its limit: weights are int8 in both modes; they differ in how
  non-GEMM layers and activations are computed (float16 vs the default path). CTranslate2's own
  benchmark and the faster-whisper compute-type table show `int8_float16` ≈ float16/float32 quality,
  but the evidence is for MT on other GPUs, so it is a hypothesis for *this* model on a T4.
* **Gate (canary §8.3):** decode the review/67 §5.10 gold set (109 windows) with `int8` and
  `int8_float16` on the same T4, plus 10 full meetings for segment/word-count agreement and loop
  incidence. Adopt `int8_float16` when the paired-bootstrap 95% CI of ΔWER has upper bound ≤ +0.3 pp,
  no window regresses by >10 pp, speed gain ≥ 10%, and VRAM allows `batch_size=8`. Otherwise stay on
  `int8`. Either way the result goes in this doc.
* **Result (2026-12-20, `scripts/kaggle_gold_ab.py`, T4 x2, 109 gold windows, faster-whisper
  1.2.1).** The gate fails on speed, so production stays on `int8` and `runtime_compute_type` is not
  built.
  * `int8_float16` gives the same output as `int8` on all 109 clips (every word and timestamp) and
    the same speed (57.0 against 57.2 s per audio-hour): on this stack the two labels evidently run
    the same computation, so there is no gain to gate.
  * `float16`: WER 4.67% against 4.41% (paired bootstrap 95% CI of the difference -0.0 to +0.6 pp,
    so not significant but the wrong way), all 109 clips differ, and it is no faster (56.5 s per
    audio-hour at batch 8, 60.2 at batch 16). It also changes the recipe hash.
  * Batch size at `int8`: 4 / 8 / 16 run at 61.8 / 57.2 / 55.8 s per audio-hour (two ~1 h
    recordings, VAD and features precomputed, both GPUs busy; two identical runs differ by 0.1%).
    WER is the same to 0.01 pp; 24 clips at batch 16 and 32 at batch 4 differ only in timestamps
    and one word. Batch size is not in `asr_spec_hash`, so moving to 16 invalidates nothing; peak
    GPU memory at 16 is 6.5 GiB of 15.
  * `max_new_tokens=256` is not output-neutral and buys 0.5%: three clips lose words (up to 25 in
    one) because dense windows need more than 256 tokens. CTranslate2 decodes with dynamic shapes,
    so the cap saves nothing the way it does on a TPU. Leave it unset.
  * **Beam size (recipe change, not adopted).** Beam 1 scored 4.03% WER against 4.41% for beam 5
    on the 109 gold windows (-0.39 pp, 95% CI -0.8 to +0.0; the clean-WER difference excludes
    zero) with fewer deletions (2.2% against 2.8%); beam 3 scored 4.18%. In a clean speed A/B
    (speed jobs only, each config on both GPUs and in both slots) beam 1 used 9.0% less total
    generation time on CTranslate2 4.8.1 and 9.6% less on 4.9.4. With decode at about 24% of that
    time (the 25-item canary), that is a decode cut of about 38% (an estimate: decode was not timed
    separately in this run), so decode falls from about 24% to about 15% of GPU time and the whole
    run is about 9 to 10% faster. `beam_size` is in `asr_spec_hash`, so adopting it re-transcribes
    anything with an old hash; that backfill is a maintainer decision.
  * **CTranslate2 4.9.4** (the pin is 4.8.1) was 3% slower at both beam sizes. Do not bump for
    speed.
  * **Flash attention** (`flash_attention=True`, which faster-whisper 1.2.1 forwards to
    CTranslate2 and which needs fp16) fails on the T4 with "FlashAttention only supports Ampere
    GPUs or newer", under `int8_float16` and `float16`, on both GPUs. Not available on this
    hardware.
  * Method note: speed numbers are only comparable when no other job competes for the 4 vCPUs.
    A first beam run that overlapped gold-scoring jobs put the same config 10% apart; the
    pinned-lane suite (`--suite beamspeed`) fixed that.

### 4.6 Recipe cutover: beam 1 and version 6, with the TPU route (GH#3334)

The §4.5 results make beam 1 (greedy) the better recipe: 4.03% WER against 4.41% on the gold set and
9-10% less T4 generation time. Kaggle has no beam setting of its own: the kernel reads `beam_size`
from the manifest, which dispatch copies from `city.asr_beam_size`, and the recipe hash includes it.
Modal and `gcp-batch` read the same setting (their own `batch_size` is separate), and batched and
sequential decoding share one hash. So the move is one change for every lane, and it is held until
the Google TPU transcription route (review/72 §14, which already decodes greedy) can start at the
same time:

* `defaults.asr_beam_size` 5 to 1 and `ASR_PIPELINE_VERSION` "5" to "6" (this branch:
  `feat/asr-recipe-v6-beam1`, a draft; changing the beam without the version bump would not
  re-transcribe anything and would let the `enrich` migration path relabel old output);
* Kaggle: nothing else to change, but pause dispatch and harvest the active run first;
* Modal: redeploy (`modal-deploy.yml` now also watches `citypods/transcript_versions.py`);
* retire `gcp-batch` and enable `transcript-asr` on `gcp-tpu`;
* backfill: untranscribed episodes first, then the v5 refresh, newest first (review/67 §7.6),
  with extra TPU capacity from its one-time credit. Kaggle takes part like every other pull worker:
  its dispatcher follows the same phases (#3336).

Not yet established: beam 1 on the sequential (CPU) decode path, which shares the hash but was not
in the gold-set A/B. The checklist and the order are in GH#3334.

## 5. Safety and invariants

* **Untrusted executor.** Receipts and artifacts are validated before any record changes; transcript
  text stays untrusted (SECURITY.md). A leaked token allows only write-once PUTs into one run's
  manifest uids until it expires.
* **Append-only / content-addressed.** Final keys derive from the control plane's recipe hash; the
  kernel never names a key. Promotion is idempotent.
* **Owned-block merge only.** No new record-writing path.
* **Reaper over trust.** A dead run's leases expire or are abandoned; nothing lives only on Kaggle.
* **SSRF:** the kernel fetches only URLs under the manifest's `audio_origins` (our own bucket).
* **Account/ToS:** one account, the owner's, within quota; no pooling.
* **Not on this path:** diarization (stays on GitHub).

## 6. Config

```yaml
compute_backends:
  kaggle:
    hardware: {gpu_type: T4x2}
    budget:
      cycle: weekly
      rollover_weekday: 5            # Saturday, UTC
      weekly_units: 108000           # 30 h in quota seconds; `kaggle quota` is authoritative
      reserve_units: 7200            # 2 h
      unit_label: quota_second
      estimated_dollars_per_runtime_second: 1.0   # 1 unit per wall second
    dispatch:
      max_inflight: 1                # one kernel at a time
      max_wall_hours_per_run: 6
      max_items_per_run: 400
      lease_ttl_seconds: 10800
    ingest: {url: "https://citypods-kaggle-ingest.<account>.workers.dev", token_ttl_hours: 24}
    tasks:
      transcript-asr:
        prefer_min_duration_hours: 4
        batch_size: 8
        estimated_runtime_seconds_per_audio_second: 0.017   # ~60x aggregate seed
        min_runtime_seconds: 180
```

## 7. Implementation plan (PR sequence; each PR updates `review/11` + `changelog.d/`)

| PR | Scope | Files | Tests |
|---|---|---|---|
| 1 | Weekly budget cycle | `compute/budget.py` (`weekly_cycle_key`), `compute/policy.py` (`cycle`, `rollover_weekday`, `weekly_units`), `compute/external_worker.py` (`_budget_cycle_key`) | boundary cases (Fri 23:59 / Sat 00:00 UTC, year wrap), ledger resets on key change, monthly/campaign unchanged, policy parse defaults |
| 2 | Ingest Worker | `workers/kaggle-ingest/*`, `.github/workflows/kaggle-ingest-deploy.yml` | vitest: auth, expiry, sha mismatch, size caps, write-once/duplicate, unknown uid, health |
| 3a | Control-plane primitives | `compute/kaggle.py` (token, run/manifest models, CAS run ledger, `kaggle` CLI wrapper, quota math, kernel-dir writer), `storage/routing.py` (`state/kaggle_runs.json`, `kaggle-runs/` as declared-ephemeral R2 prefixes) | literal token vector shared with the Worker test, ledger CAS/corruption, quota/status parsing, CLI argv, kernel metadata |
| 3b | Dispatch | `compute/kaggle.py` `plan_run`/`dispatch`, `cli.py` `compute kaggle-dispatch`/`kaggle-quota`, `site_config.yml` `kaggle` block | selection/admission/claim, spendable math, manifest to R2, push + ledger transitions, `--dry-run`, weekly reserve/settle |
| 3c | Harvest | `compute/kaggle.py` `harvest`, `cli.py` `compute kaggle-harvest`, `scripts/compute/report_workers.py` | verify matrix, promote→adopt→flush→settle order, failure mapping, lease renew/abandon, spool.tar path |
| 4 | Kernel + canary | `workers/kaggle-asr/*`, `.github/workflows/kaggle-canary.yml` (manual) | unit tests for run.py helpers (queue, spool, retry); canary is the integration test |
| 5 | Scheduling | `.github/workflows/kaggle-asr.yml` (dispatch every 6 h, harvest hourly, one concurrency group, environment `kaggle-production`, inert until the `KAGGLE_ENABLED` repository variable is `true`), `scripts/compute/report_kaggle.py` (weekly ledger + recent runs) | `tests/test_workflows.py` lane/pin checks |

PRs 1 and 2 are independent. PR 3a–3c depend on both (3b on 3a, 3c on 3b). PR 4 and 5 depend on 3c.

PR 3 was split into 3a–3c at implementation time to keep each review small; scope is unchanged.
New pinned dependency: `kaggle==2.2.5` installed in the workflow job only (pip-pinned, Renovate
tracked, like `beam-client` was); not added to worker image closures.

## 8. Canary design (manual workflow `kaggle-canary.yml`, ~1.5 quota-hours)

1. **Preflight (no GPU):** `kaggle quota` parses; metadata validates; `kernels push --no-run`
   confirms the push path and slug; Worker `/v1/health`; token round trip.
2. **Probe kernel (≤10 min GPU):** prints `nvidia-smi`, CUDA/cuDNN versions, loads the pinned
   `ctranslate2` on both devices, PUTs a 1 KB receipt. Records `kaggle quota` `time_used` before and
   after to settle **1× vs 2× metering**, and queue wait.
3. **A/B decode (~1 h):** 10 mixed items (short, 4 h+, one deliberately bad URL, one Spanish) with
   `int8` then `int8_float16`; plus the §5.10 gold windows if available on the dispatching machine.
   Compare to a Modal-L4 decode of 3 items.
4. **Report** into this doc and the daily worker report: audio-h per quota-hour, GPU/CPU
   utilization, boot overhead, per-item PUT latency, receipt verification rate, ΔWER.

**Go / no-go.** Go when: 2 GPUs asserted; all PUTs verified; adoption + lease settle work;
throughput ≥ 1,500 audio-h per 30 quota-hours extrapolated; <2% receipts fail verification. Otherwise
fix or stop (stop-loss: <0.5× plan after two canaries).

## 9. Acceptance criteria

* A manual dispatch of N items produces N adopted transcripts, N settled `done` leases, and a
  settled quota entry, with `ASR_PIPELINE_VERSION` unchanged and no re-queue.
* Killing the kernel mid-run loses ≤1 item; the next harvest adopts every finished one and requeues
  the rest without failure counts.
* A forged/oversized/mismatched PUT never reaches B2 or a record.
* With `kaggle quota` unavailable the dispatcher degrades to the ledger and says so.
* `ruff check .`, `ruff format --check .`, `pytest -q`, Worker `npm test` all pass; no dependency
  added to worker images.

## 10. Decisions (maintainer, 2026-12-18)

| # | Decision |
|---|---|
| 1 | Beam is retired (separate PR). This design neither touches nor depends on Beam code. |
| 2 | Add the weekly cycle to the budget ledger (§4.1). The Kaggle API is a second, authoritative cap. |
| 3 | Code delivery: shallow `git clone` of the public repo at the dispatch SHA — no cost, one source of truth, fastest to iterate. A private Kaggle Dataset for the model/wheels is a boot-time optimization to revisit if boot >10 min. |
| 4 | Incremental push through a Cloudflare Worker into R2 staging, then validated promotion (§3.1). Chosen for no data loss and no new bottleneck. |
| 5 | Batched decode (`batch_size=8`) is the assumed path. |
| 6 | `int8_float16` is a measured candidate (§4.5), not an assumption. |

## 11. Risks

* **CUDA/cuDNN mismatch** with the pinned CTranslate2 on Kaggle's image — most likely day-one failure;
  covered by pip-installed NVIDIA libs and the probe kernel.
* **4-vCPU ceiling** — if binding, `cpu_threads: 1` per worker and prefetch decode; else run one GPU.
* **Silent accelerator substitution** — the 2-GPU assertion is mandatory.
* **Account flag risk** from API automation — modest cadence, verified account, Kaggle never
  load-bearing (CPU/Modal lanes continue).
* **Worker outage** — spool + tar fallback (§3.2).

## 12. Lifecycle note

L3. Cut the GitHub issues for PRs 1–5, then as each lands: update `review/11` (H14e), add
`changelog.d/` fragments, update `ARCHITECTURE.md` (Ops/compute rows), stamp this doc
"Implemented in PR #N" when PR 5 merges.
