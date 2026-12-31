# review/72 — Whisper on Spot TPU (v5e / v6e): evaluation and rollout plan

**Status: L2. Adopted 2026-12-22 as the Google Cloud path; not running yet.** The `gcp-tpu`
worker takes over the Google Cloud transcription and diarization work from the `gcp-batch` Spot L4
campaign ([review/67](67-gcp-credit-asr-diarization-backfill.md)), which never ran. The TPU is
cheaper per audio-hour (§13, compute only: $1.75 per 1,000 audio-hours for transcription with
diarization, against $4.33 for the L4 transcription path alone).

| Item | State on 2026-12-22 |
|---|---|
| Step 1, `transcript-diarize` (§14.1) | Built and benchmarked; pushed on `feat/review-73-diarize-tpu-worker`, not yet merged |
| Step 2, `transcript-asr` (§14.1) | Not built |
| `gcp-tpu` code, config and `scripts/tpu/` | Pushed on `feat/review-73-diarize-tpu-worker`, not yet on `main` |
| Cutover and `gcp-batch` removal (§15) | Tracked in GH#3334; not started |
| `gcp-batch` code and config on `main` | Still present; **do not submit it** |

The Google Cloud credit expires 2027-01-06 ($234 remained on 2026-12-24). Earlier text that says
2027-01-02 used an estimate.

**How to read this document.** §14 and §15 are the current decisions. §0–§13 are the dated record
of the evaluation that led to them, so statements there such as "nothing is built" or "no
production backend" describe that day, not today. References to `review/76` §2, §6 and later mean
the diarization sidecar note that lands with the TPU code (`review/73` on `main` is the Kaggle
design, which is what §15's `review/73` §4.5 means).

Related: review/67 (GCP Spot L4 campaign, recipe §5.10–5.13), review/18 (work distribution and
leases), review/31 (diarization), H13/H14 (`citypods/compute/`), `citypods/asr.py`.

---

## 0. Bottom line

1. **On raw speed and cost per audio-hour, TPU wins clearly.** On one 7,184.68 s council recording
   (6,676 s of speech) with Whisper large-v3-turbo, BF16, beam 5, timestamps, batch 4:
   v6e transcribes in 16.7 s and v5e in 31.4 s of warm inference, against 77.9 s for the current L4
   path (92.2× realtime; end-to-end including its VAD).
2. **Per 1,000 audio-hours at Spot rates, steady state** (§2): L4 **$4.33**; v5e **$2.80** serial /
   **$1.65** with VAD overlapped; v6e **$3.10** serial / **$1.69** overlapped with one VAD worker /
   **$1.41** with two. Overlapped TPU is about 2.5–3× cheaper than the L4 path.
3. **The absolute savings are small at campaign scale.** The review/67 backlog is ~18,700
   audio-hours: about $81 on L4, $52 on v5e serial, $26–32 overlapped. The saving is ~$50 against a
   $250 credit, so TPU is **not** worth a risky engine swap for the campaign alone. It is worth it
   only if steady-state volume is large, or the 4–6× shorter wall clock matters (§1.3).
4. **It is not a drop-in swap. Four gaps block production use** (§4): the JAX path produces only
   chunk-level timestamps (production stores word-level JSON and diarization consumes it); it does
   not implement the production decode recipe (VAD 0.3 / 20 s pad, hallucination guard,
   multilingual, temperature fallback); **no WER comparison exists yet**; and Spot TPU capacity was
   unavailable in most zones we tried.
5. **Diarization moves onto the same TPU and is the clear win (§11, §13).** Measured on a Spot v5e
   (2026-12-18): **diarization-only runs at 837-888x realtime** (8.35 h of gold audio in 36 s; one 2 h
   recording in 8.4 s), with the full production recipe reproduced from the `sherpa-onnx` source: speaker
   counts equal on 101 of 109 clips (sherpa agrees with *itself* on 101 of 109 under inaudible noise),
   speech IoU 0.999, per-frame label agreement 0.992. At $0.377/h that is about **$0.42 per 1,000
   audio-hours** of diarization (compute only), against ~1,050 CPU-core-seconds per 2 h recording today.
   Whisper transcription with TPU word timestamps and diarization together runs at **215x** (8.35 h in
   140 s) at **4.52% WER** on the gold set (production recipe 4.42%, difference within noise) once beam
   search is replaced by greedy decoding. The earlier "28,965x" figure was a synthetic device-only number
   and is superseded (§11.6).
6. **Recommendation (revised, see §13): build a diarization-first TPU path now; keep Whisper-on-TPU
   behind its gates. Original text: do not build a production TPU backend yet. Run the gated evaluation in §6**
   (word timestamps via the existing aligner, WER on the 109-window gold set, capacity and quota
   probe). Go/no-go at the end of Phase 2. If any gate fails, stop and record why.

---

## 1. What was measured

### 1.1 Setup (all figures from this session)

- Model `openai/whisper-large-v3-turbo` through the `whisper-tpu-google` JAX code (`whisper_jax`),
  BF16, beam 5, `return_timestamps=True`, `max_length=448`, batch 4 (the best of 1/2/4/8/16 on a
  96-chunk sample; 16 was slower).
- Audio: one 2-hour recording; VAD by faster-whisper 1.2.1 Silero (threshold 0.5,
  `min_silence_duration_ms` 160, `max_speech_duration_s` 30) feeding in-memory 30 s chunks.
  **This is not the production VAD** (§4.2).
- L4 comparison: the existing faster-whisper batch-8 INT8 path, 77.9 s wall for the same file,
  already including its VAD.

### 1.2 Results

| Run | Inference only | VAD prep (CPU, TPU host) | Inference + VAD | Words (whitespace) |
|---|---:|---:|---:|---:|
| L4 faster-whisper INT8 (existing) | not separated | not separated | 77.9 s (92.2×) | 17,276 (timed words; not identical metric) |
| v5e BF16 | 31.43 s (228.6×) | 21.9 s | 53.35 s (134.7×) | 17,137 |
| v6e BF16 | 16.74 s (429.2×) | 20.1 s | 36.83 s (195.1×) | 17,222 |
| v6e INT8 weight-only | 32.25 s | n/a | n/a | 17,166 |
| v6e INT8 W8A8 | 38.29 s | n/a | n/a | 16,842 (-2.2%) |

**INT8 on TPU is a dead end for now.** Both INT8 variants (232 projection/FFN kernels, per-channel
scales; Qwix could not be used because this repo's custom Dense layer bypasses it) were about 2×
*slower* than BF16 on v6e and W8A8 lost words. Decoding at beam 5 is latency-bound; INT8 adds
overhead without saving time. Keep BF16.

### 1.3 Where the gap comes from

- Warm inference is **4.7× faster on v6e** and 2.5× on v5e than the L4 end-to-end time. With VAD
  included the gap narrows (v6e 2.1×, v5e 1.5×) because VAD runs on the TPU host's CPU.
- `inference only` and `end to end` mean different things (full definitions in §2.2). The
  inference-only figure excludes per-recording VAD; neither includes boot, model load (37.5 s,
  measured on the INT8 runs) or XLA compile (76–143 s, measured on the INT8 runs).

---

## 2. Cost model

### 2.1 Rates (Cloud Billing Catalog API, USD, 2026-12-18)

| Item | Spot rate | Regions |
|---|---:|---|
| TPU v5e, per chip-hour (a `v5litepod-1` VM; host included) | $0.377295 | us-central1, us-east1, us-west1 |
| TPU v6e, per chip-hour | $0.604165 | us-central1, us-east1, us-west1 |
| L4 GPU only | $0.3352 | same regions |
| L4 all-in, `g2-standard-4` (repo value, `site_config.yml:859`) | $0.3995 | repo ledger rate |

The catalog rate for the same L4 shape works out to ~$0.423/h, so the L4 figures below are slightly
favourable to L4. Spot prices change at most once per 30 days. On-demand v6e is $2.70/h
(us-east1) and v5e $1.20/h (us-central1), so on-demand TPU is not competitive.

### 2.2 Definitions

- **Inference only**: the TPU decode of already-prepared speech chunks.
- **VAD prep**: decode the audio file, run Silero VAD, merge into 30 s chunks. CPU work on the TPU
  host. Per recording, not amortizable.
- **End to end (serial)**: VAD prep, then inference, one recording at a time.
- **Overlapped**: VAD for recording N+1 runs in worker processes while the TPU decodes N. The
  steady-state time per recording is the larger of the VAD time per worker pool and the inference
  time.
- **Startup overhead** (once per VM): boot, model load, compile. Assumed ~4.5 min billed per start
  (boot unmeasured). Amortized over VM uptime below.

### 2.3 Cost per 1,000 audio-hours, 100% busy

| Mode | L4 | v5e | v6e |
|---|---:|---:|---:|
| Serial (VAD then decode) | $4.33 | $2.80 | $3.10 |
| Overlapped, 1 VAD worker | n/a | $1.65 (decode-bound) | $1.69 (VAD-bound) |
| Overlapped, 2 VAD workers | n/a | $1.65 | $1.41 (decode-bound) |

With startup overhead of ~4.5 min: +7.5% at 1 h uptime, +1.9% at 4 h, +0.3% at 24 h. Idle time
multiplies every figure by 1 ÷ utilization (50% busy doubles the cost). For a deep backlog
that is small; for a worker waiting on an empty queue it dominates. Preemption also discards the
in-flight recording.

### 2.4 What this buys at review/67 scale

| Volume | L4 | v5e serial | v5e overlapped | v6e overlapped (2 workers) |
|---|---:|---:|---:|---:|
| 18,700 audio-hours (backlog) | $81 | $52 | $31 | $26 |
| Wall-clock at one chip | ~203 h | ~139 h | ~82 h | ~44–52 h |

The backlog saving is about $50 and the wall clock drops from ~8.5 GPU-days to ~2 chip-days.
Steady-state volume after the backlog is not stated in the repository; **D1 (§7) asks for it**,
because it decides whether the saving ever matters.

---

## 3. Overlapped VAD prototype

**Purpose:** measure the §2.3 overlapped numbers instead of inferring them.

**Harness:** `run_overlap.py` (to be committed under `scripts/tpu/` in step 0). Five copies of the
same recording through three modes in one VM session: serial; overlapped with 1 VAD worker;
overlapped with 2 VAD workers. VAD runs in `spawn`ed worker processes (each preloads the Silero
model), the main process only calls the JAX pipeline, so Python's GIL and JAX's runtime are not
shared. Chunks are returned as float32 arrays through an ordered `imap`. BF16, batch 4, beam 5.

**Reports:** wall time per mode, audio-hours per wall-hour, per-recording inference time under VAD
contention (CPU contention on the host could slow JAX dispatch), host `os.cpu_count()`, word count
per recording (must match across modes).

**Acceptance for the prototype:** the 2-worker mode reaches within 10% of inference-bound
throughput (v6e ≥ ~390× realtime) with identical word counts to serial. **Result: pending**; this
section is updated with the measured numbers when the run completes (a Spot v6e VM was being
requested at the time of writing; capacity has been the problem, §4.4).

---

## 4. Gaps between the benchmark and production

These are the reasons §0.3–0.4 recommend evaluation, not a swap.

### 4.1 Word-level timestamps (blocking)

`citypods/asr.py` writes a word-level JSON sidecar (`_WORDS_SCHEMA_VERSION = "2"`, per-word
probability) consumed by phrase search, clip selection and diarization. `whisper_jax` returns
**chunk-level** timestamps only. Options: (a) run the repo's existing forced aligner
(`citypods/compute/align.py`, `citypods/ctc_align.py`, `provider-transcript-align` task at
~0.15 s per audio-second on CPU) on the TPU transcript; (b) add word timestamps to the JAX path
via cross-attention DTW. (a) is a known quantity and runs on free GitHub CPU; **but at
0.15 s/audio-s it is ~6.7× realtime per worker, which is slower than the TPU and moves the
bottleneck**, so the true cost of (a) must be measured before comparing prices. This single item
can erase the TPU advantage.

### 4.2 Decode recipe (blocking)

Production (review/67 §5.10–5.13) uses VAD threshold 0.3 with `speech_pad_ms` 20000,
`hallucination_silence_threshold` 2.0, `multilingual=True` (3 of 35 Spanish windows were translated
without it), temperature fallback, and CTranslate2 weights (`mobiuslabsgmbh/faster-whisper-large-v3-turbo`).
The benchmark used default-ish VAD (0.5 / 400 ms) and the `openai` Hugging Face checkpoint through
JAX with no hallucination guard. A fair comparison needs the production VAD and a hallucination
check on the ten dead-air stretches. The review/67 evidence that batched decoding without hotwords
is WER-neutral (4.86% vs 4.75%) applies to faster-whisper on CUDA, not to JAX.

### 4.3 WER (blocking)

No WER comparison has been made. Word counts are within 0.3–0.9% of each other for BF16 TPU vs L4,
which does not establish WER. The 109-window human-transcribed gold set in
`~/.cache/citypods/asr-gold` (maintainer's machine; review/67 §5.10) is the reference. A TPU
recipe must score within the same noise as the L4 recipe (4.2–4.9% on that set; CI of the
difference including 0) and must not introduce hallucinated or dropped passages.

### 4.4 Capacity and quota (blocking)

Spot TPU capacity was the practical failure mode: requests for `v5litepod-1` in us-central1-a and
v6e in europe-west4-a returned "no more capacity", a Spot request stalled in `CREATING` for more
than 8 minutes, and success required cycling through zones (us-east1-d succeeded; us-east5-b and
others failed or stalled). Project TPU quotas (`TPUv5e`/`TPUv6e` preemptible, per zone) have not
been checked. A production backend cannot depend on a zone that may be sold out for hours.
Required: quota inventory, a zone-fallback launcher, and a measured fraction of time a VM could be
obtained.

### 4.5 Smaller items

- **Runner:** Cloud Batch (the review/67 runner) does not provision TPUs. Candidates: a TPU VM per
  worker created through `gcloud ... tpu-vm create --spot`, queued resources, or GKE. Preemption
  looks like a VM disappearing; the existing leases tolerate that (§5.3).
- **Environment pinning:** the benchmark needed Python 3.11, `jax[tpu]==0.7.2` from the libtpu
  index, a PartitionSpec shim for Qwix (now moot), and the `whisper_jax` repo as an editable install.
  Image and dependency pinning is not done.
- **Recipe hash:** a new engine changes the transcript, so it is a new ASR pipeline version
  (`ASR_PIPELINE_VERSION`); review/67 §7.6 (backlog first, then refresh) governs how old transcripts
  are treated. TPU output must not mix silently with L4 output in one recipe hash.
- **Diarization** consumes the word sidecar, so it is unaffected by the engine swap. §11 covers
  running the diarization models on the TPU as well.

---

## 5. Design if the evaluation passes

### 5.1 Topology

A new compute backend `gcp-tpu` next to `gcp-batch`, using the same pull-worker, work-lease and
budget-ledger paths (`citypods/compute/policy.py`, `run_worker(backend=...)`). No core change is
expected: `backend_policy` reads `defaults.compute_backends.<backend>`; add a `gcp-tpu:` block with
`gpu_type: tpu-v6e` (or v5e), `estimated_dollars_per_runtime_second`, a budget and dispatch limits.

```
claim work  ->  VAD pool (N procs, CPU)  ->  bounded queue (2–3 recordings of chunks)  ->
JAX decode (TPU, batch 4)  ->  word alignment (CPU, see 4.1)  ->  write VTT + word JSON  ->  settle ledger
```

### 5.2 Worker

- One process claims work; a `multiprocessing` spawn pool of VAD workers prepares the next
  recordings while the TPU decodes (the §3 prototype shape). The queue is bounded so a deep
  backlog does not hold the whole claim set in RAM (each recording's chunks are ~430 MB of
  float32).
- XLA compile cache persisted to local disk (and optionally a bucket) so a preempted VM that
  restarts does not pay 76–143 s again; verify the saving before relying on it.
- Output goes through the same artifact writer as the other backends; the worker identifies itself
  as `gcp-tpu` and records the model/runtime identity for the recipe hash.

### 5.3 Preemption and leases

Unchanged from review/67 §5.5: a preempted VM's claims expire and are re-leased; the worker settles
only completed recordings. Keep claims small (≤ a few recordings per lease) so a preemption
loses little; the in-flight recording is the loss unit (~1 minute of work).

### 5.4 Budget and stop-loss

Use the existing CAS ledger with an all-in rate per runtime second (v6e: $0.604165/3600 = $0.000168;
v5e: $0.000105) plus a safety pad, and a hard cycle cap. A budget alert in GCP is not a cap.
Launcher stop-loss: terminate any TPU VM idle for N minutes (idle time is the main cost risk, §2.3).

---

## 6. Phased plan with gates

Each phase ends in a decision; stop early on any failed gate and record the blocker here.

**Phase 0: make the evidence durable (≈½ day, no spend).**
- Commit the harnesses and a short README under `scripts/tpu/`: `run_bench.py` (BF16 baseline),
  `run_overlap.py`, and the setup recipe (Python 3.11, `jax[tpu]==0.7.2`, `whisper_jax` install).
- Save the raw result JSON under `evals/tpu-whisper/` so §1.2 and §3 can be re-derived.
- Gate: a fresh engineer can reproduce the §1.2 table from the README.

**Phase 1: overlapped VAD prototype and capacity probe (≈1 day, ≈$1–3).**
- Run §3 on a Spot v6e (and v5e). Record results in §3.
- Quota inventory for `TPUv5e`/`TPUv6e` preemptible across candidate zones; file quota requests.
- Capacity probe: attempt Spot creation in the candidate zones at several times of day for a week;
  record success rate and time-to-READY.
- Gate: 2-worker overlap reaches the §3 threshold, and a Spot VM was obtainable in at least one
  zone on most attempts.

**Phase 2: quality parity (≈3–5 days, ≈$5).**
- Add word timestamps (§4.1): measure the aligner's per-audio-second cost and coverage on TPU
  transcripts; decide (a) vs (b).
- Port the production VAD (0.3 / 20 s pad) and add a hallucination guard; run the 109-window gold
  set, the Spanish windows and the ten dead-air stretches.
- Gate (all): WER within the L4 recipe's noise; no hallucinated passages on dead air; Spanish not
  translated; alignment coverage ≥ the current gate; the **end-to-end cost including alignment**
  still beats L4 by ≥ 25%. If alignment erases the advantage, stop.

**Phase 3: backend implementation (≈1 week).** `gcp-tpu` config block, container/VM image with
pinned dependencies, launcher with zone fallback and idle stop, new `ASR_PIPELINE_VERSION`/recipe
hash, ledger rate, `scripts/compute/report_workers.py` line. Tests for lease expiry on preemption
and ledger settlement.

**Phase 4: canary (≈1 week).** Process a few hundred episodes on `gcp-tpu` in parallel with
sequential L4/CPU recipe checks on a sampled subset (WER proxy by agreement, alignment coverage,
`transcript_quality` signals). Gate: no regression in the quality signals, measured cost within 15%
of §2.3.

**Phase 5: decide steady state.** Either route volume to TPU (with L4/CPU as fallback when TPU
capacity is unavailable) or retire the work. Update `review/11`, `ARCHITECTURE.md`, and add the
changelog fragment per CONTRIBUTING.

Rough total: ~3 weeks elapsed, <$20 of cloud spend before a production decision.

---

## 7. Decisions needed from the maintainer

- **D1: Is TPU worth pursuing at all?** What is the steady-state audio-hours per month after the
  backlog? At ~$3/1,000 audio-hours saved, 1,000 audio-hours/month saves ~$3/month. The case
  needs either far larger volume, or a need for the shorter wall clock.
- **D2: Word timestamps:** accept aligner-on-CPU (a) as the first approach, or invest in JAX word
  timestamps (b)?
- **D3: Spend limit for Phases 1–2** (suggested $20).
- **D4: Fallback policy** when TPU capacity is unavailable: fall back to L4 Spot (review/67 path)
  or wait?
- **D5:** accept that TPU output is a new recipe hash and is not mixed into L4-recipe transcripts.

---

## 8. Risks and open questions

| Risk | Impact | Mitigation |
|---|---|---|
| Spot TPU capacity unavailable for hours | Stalled throughput, idle ledger | Zone-fallback launcher; L4 fallback (D4) |
| Alignment cost cancels the saving | TPU not cheaper end to end | Phase 2 gate on measured end-to-end cost |
| JAX Whisper output differs from the CTranslate2 recipe | WER or hallucination regressions | Phase 2 gold-set parity before any build |
| Preemption mid-recording | ~1 min of lost TPU time per event | Small claims; leases (§5.3) |
| Idle VMs | Cost × 1/utilization | Idle stop; queue-driven launch |
| One benchmark file, one run per config | Numbers may not generalize | Prototype uses five recordings; repeat on other cities' audio |
| TPU/JAX/transformers versions drift | Broken image | Pin and test the image (Phase 3) |
| `whisper-tpu-google` is a third-party repo of unknown licence/maintenance | Dependency risk | Check licence; vendor the minimal decode path if adopted |

Open: v5e vs v6e after overlapping (v6e needs two VAD workers to win; v5e is simpler and has cheaper
quota); host vCPU counts for the chosen single-chip VM shapes (VAD workers need cores); whether the
compile cache survives preemption.

---

## 9. Lifecycle note

When Phase 0 lands, add a `changelog.d/` fragment and update `review/11`. When Phase 2 completes,
record the measured quality and cost numbers in this document and either proceed to Phase 3 or mark
this document **closed — not pursued** with the blocking measurement. If Phase 3 starts, split
implementation into issues per the review/67 pattern and keep the L4 path unchanged until the
canary passes.

## 10. Reference: measurement log (2026-12-17/18)

- Project `citypods-decisions`; TPU VMs deleted after each run, none remaining.
- v5e BF16 and v6e BF16 baselines: earlier sessions, europe-west4-a (v6e) and the v5e zone used
  then; INT8 and overlap runs: v6e Spot, us-east1-d.
- INT8 attempts: Qwix PTQ failed (tied output head and a custom Dense layer that bypasses Qwix);
  direct per-channel int8 weights with an `int8×int8→int32` `dot_general` in
  `whisper_jax/layers.py` worked but was slower (W8A16 32.25 s, W8A8 38.29 s vs 16.74 s BF16).
- Prices: Cloud Billing Catalog API SKUs for Spot TPU and G2/L4, fetched 2026-12-18; TPU on-demand
  from the Cloud TPU pricing page (https://cloud.google.com/tpu/pricing).
- Total benchmark spend this session: roughly $1–2 beyond earlier runs (estimate; not checked
  against billing).

---

## 11. Split-neural diarization on the same TPU (2026-12-18)

**Question:** can diarization run on the TPU next to Whisper, so the CPU `sherpa-onnx` pass is no
longer the throughput ceiling (298.8× on a 44-vCPU v6e host)? Same two models as production
(`pyannote-segmentation-3.0`, `NeMo TitaNet-Small`), so `speakers_db` profiles and the review/31
accuracy results (TitaNet-Small 0.947/0.937 turn-cluster accuracy; WeSpeaker and INT8 rejected)
still apply. Only the forward passes move; clustering stays on CPU.

### 11.1 What was built

- `onnx_to_jax.py`: a small ONNX-graph interpreter that turns each model's ONNX file into a JAX
  function (Conv, LSTM, InstanceNorm, If, etc.). Throwaway; lives in `/tmp/opencode/`, not in the
  repository (step 0 of §6 should commit it under `scripts/tpu/`).
- `tpu_diar_bench.py`: times the segmentation windows and the TitaNet turns on the device.

### 11.2 Measured (v6e-1, Spot, europe-west4-a, VM deleted afterwards)

Parity on CPU/TPU against `onnxruntime` FP32:

| Model | Check | Result |
|---|---|---|
| pyannote-segmentation-3.0 (FP32) | max abs diff of outputs | 2.29e-05 |
| TitaNet-Small (FP32) | min cosine of embeddings | 0.9999999 |
| TitaNet-Small (BF16) | min cosine | 0.9996 |
| pyannote-segmentation-3.0 (BF16) | max abs diff | 1.27 (unusable) |

Device time for a synthetic 30 minute workload (600 segmentation windows of 10 s at 3 s shift,
200 TitaNet turns of 3 s, batch 32):

| Precision | Compile (seg + TitaNet) | Seg | TitaNet | Total | Speed |
|---|---:|---:|---:|---:|---:|
| FP32 | 20.0 s + 4.5 s | 0.054 s | 0.008 s | 0.062 s | 28,965× realtime |
| BF16 | 98.8 s + 3.5 s | 0.052 s | 0.005 s | 0.057 s | 31,600× realtime |

**Use FP32.** BF16 saves 5 ms and breaks segmentation parity. (The scaled-up "0.25 s per 2 h
recording" extrapolation that stood here was device-only on synthetic tensors and ignored host work;
see §11.6 for what real data showed.)

### 11.3 Does it run alongside transcription? Memory and CPU

**Memory (HBM): fits easily; computed, not measured.** HBM is 32 GB on a v6e chip and 16 GB on a
v5e chip.

| Item | Approx. HBM |
|---|---:|
| Whisper large-v3-turbo weights, BF16 (~809 M params) | ~1.6 GB |
| Whisper beam-5, batch 4 (20 sequences): cross-attention K/V + self-attention cache + activations | ~1 GB |
| pyannote-seg-3.0 weights (~1.5 M params, FP32) | ~6 MB |
| TitaNet-Small weights (~6 M params, FP32) | ~25 MB |
| Seg activations at batch 32 x 10 s windows | well under 1 GB |

Total is on the order of 3-4 GB, about 10% of a v6e and 25% of a v5e. The step before relying on
this is to log `jax.devices()[0].memory_stats()` during a combined run (§11.5).

**Concurrency: interleaved, not parallel, and that is enough.** A TPU chip is owned by one process
(libtpu takes an exclusive lock), so both models must live in the *same* worker process and share
one JAX runtime; a separate diarization process on the same chip would fail to attach. Inside the
process, XLA queues the programs on the chip one after another. Whisper decode is 17.6 s per 2 h
recording and diarization 0.25 s, so interleaving adds ~1.4% to the TPU cycle. Compile time and
one-off model load grow (about +25 s for FP32 compile, §11.2), which the persistent compile cache
(§5.2) should absorb.

**Host CPU: the TPU shapes only need a few cores each; the real consumers are VAD and alignment.**
Measured host shapes: v6e-1 = 44 vCPU, v5e-1 = 24 vCPU.

| CPU work per 2 h recording | Cost | Status |
|---|---:|---|
| Silero VAD + audio decode (§1.2) | ~20 s of one core (v6e 20.1 s, v5e 21.9 s) | measured |
| Mel filterbank for TitaNet turns + powerset decode + agglomerative clustering | est. under ~2 s | **estimate, not measured** |
| JAX/Python dispatch for the decode loop | one busy core | assumed from the §1 runs |
| Word-level alignment (§4.1, option a: ~0.15 s per audio-second) | ~1,080 core-seconds | existing figure, **not measured on TPU transcripts** |
| Word timestamps via cross-attention DTW (§4.1, option b) | est. ~12 s | **estimate; not built** |
| *For comparison:* CPU `sherpa-onnx` diarization (44 workers, 298.8×) | ~1,050 core-seconds (44 workers x ~24 s) | measured throughput, core-seconds derived |

So with option (b), or without word alignment, 2 VAD workers + the dispatch core + a few cores for
clustering is ~4-6 vCPUs of a 24-44 vCPU host; the rest idles. Diarization on the TPU removes
~1,050 core-seconds per recording from the CPU. **Option (a) alignment would put ~1,080
core-seconds back and make the host CPU the bottleneck again** (24 vCPUs / 1,080 s = ~45 s per
recording, slower than the 33.5 s v5e TPU cycle); this is the same warning as §4.1, now with
diarization taken off the CPU. D2 decides it.

### 11.4 Cost per 1,000 audio-hours (steady state, 100% busy, Spot)

| Setup | Spot $/h | Bottleneck | Speed | $ / 1,000 audio-hours |
|---|---:|---|---:|---:|
| v6e: Whisper + TPU diarization | 0.604165 | TPU decode | ~400× | **$1.50** |
| v6e: Whisper + CPU sherpa-onnx diarization | 0.604165 | CPU diarization | 298.8× | $2.02 |
| v5e: Whisper + TPU diarization | 0.377295 | TPU decode | ~215× | $1.75 (estimate; split models not run on v5e) |
| L4 path (§2.3), no diarization included | | | ~92× | $4.33 |

Same caveats as §2.3: startup overhead and idle time multiply the figure, and the overlapped
numbers in §3 are still pending.

**What is and is not measured (read before quoting $1.50):**

- Measured: model parity, and device time on **synthetic inputs** (all-ones tensors, the same batch
  repeated). Nothing was run on real audio, so there is no diarization error rate (DER) or
  `turn_cluster_accuracy` for the TPU path yet. Parity with ONNX makes quality likely to match
  review/31, but that is not demonstrated end to end.
- Not measured: host-to-device transfer of real audio, mel features, powerset-to-segments decode,
  overlap handling, clustering, and `speakers_db` matching; Whisper and diarization **running
  together** in one process; HBM use; anything on v5e.
- The v6e $1.50 figure assumes the TPU is decode-bound (CPU work fits inside the 17.6 s cycle).
  That holds for VAD with 2 workers but not for option (a) alignment (§11.3).

### 11.5 Next steps (added to Phase 1 and Phase 2 of §6)

1. Commit `onnx_to_jax.py` and `tpu_diar_bench.py` under `scripts/tpu/` with a README (Phase 0).
2. Run a combined worker on a v6e: Whisper decode + FP32 diarization in one process on a real
   council recording; log HBM from `memory_stats()`, host CPU per stage, and wall time per recording.
3. Compare the TPU diarization output with CPU `sherpa-onnx` on the review/31 Denton clips
   (`turn_cluster_accuracy` and speaker count) and confirm `speakers_db` matches are unchanged.
4. Run the same on a v5e to replace the §11.4 estimate.
5. Decide the CPU/DTW question (D2) before any cost figure is quoted as final.

CoreML / Apple Neural Engine is a separate, untested option for a Mac worker (review/66); nothing in
this section depends on it.

### 11.6 Update: fidelity to production and what real data exposed (2026-12-18, later)

Code: `scripts/tpu/` (`diar_tpu.py`, `onnx_to_jax.py`, `worker.py`, `bench_diar.py`, `suite.sh`). Reference
for all comparisons: `sherpa-onnx` 1.13.7 with the production recipe, run locally.

**Closed gaps (each verified against sherpa itself, not assumed):**

| Gap | Finding | Result |
|---|---|---|
| TitaNet input features | The JAX path first used a guessed log-mel front-end: embedding cosine vs sherpa's extractor was 0.943. A one-parameter-at-a-time search found three differences: mel upper edge 7600 Hz (not 8000), 0.97 pre-emphasis, unbiased (ddof=1) per-feature std. `kaldi-native-fbank` was tried and was worse (0.51). | cosine 0.99996-1.00000 on every test segment |
| Padding | TitaNet is **not padding-invariant, even in `onnxruntime`** (a 0.6 s clip padded to 998 frames: cosine 0.907 vs exact length). Squeeze-excite and pooling are length-masked, but convolutions read non-zero activations beyond `length`. The converter now zeroes every conv input beyond `length`. | padded and exact agree; short clips match sherpa |
| Clustering | sherpa's `FastClustering` is **complete linkage** on unit vectors; its threshold applies to squared distance / 2, i.e. a euclidean cut of sqrt(2 x threshold). | identical labels (ARI 1.0) on 10 gold clips; **the production threshold 1.05 carries over unchanged** (exact-match range 1.440-1.450, sqrt(2.1) = 1.449) |
| Per-frame speaker count | `np.rint` rounds exact .5 down; C++ `std::round` rounds up. With 3-4 overlapping windows a mean of exactly 0.5 is common, which dropped real speech and split turns. | turn counts 7/7, 30/30 on two clips |

End-to-end vs sherpa on four 4.5-minute gold clips (CPU JAX reference run): speaker counts 1/1, 2/2, 4/4,
5/5; speech-activity IoU 0.996-0.999; turn counts 7/7, 19 vs 18, 30/30, 37 vs 38. The two remaining
one-turn differences are single-frame cases: a 0.51 s gap just over `min_duration_off`, and a 0.4 s overlap
fragment given to a different local speaker. Not yet tested on full-length meetings.

**What real data exposed (the §11.2 benchmark was device-only on synthetic tensors):**

| Item | Measured (v5e) |
|---|---|
| First full pipeline run, 109 gold clips, 8.35 h of audio | 543 s = **55x** realtime. The diarization thread alone took 542 s (window embeddings 323 s, turn embeddings 151 s, segmentation 65 s); the Whisper thread took ~420 s |
| Diarization alone, same shapes | 3.2 s per 4.5 min clip. Profile per call: segmentation 4 ms, features 4 ms, TitaNet 9 ms, but `gather_spans` **376 ms** |
| Cause | the span-concatenation used `searchsorted` over every output sample, ~40x slower than all the model compute on TPU |
| Fix | build the indices from a cumulative sum of the jumps between spans (no search). Output identical to the old version (max diff 0.0 on random spans) |
| After the fix | 0.47-0.59 s per 4.5 min clip = 466-588x. `gather_spans` is now 37 ms/call, still the largest single item |

Lesson recorded for the plan: model FLOPs are not the diarization cost on an accelerator. Index
construction, host-device transfer, shape recompiles and audio decode are. All shapes are now fixed
buckets and pre-warmed (`TpuDiarizer.warmup`, `TpuWhisper.warm_align`); an unseen shape had cost 20 s.

Results of the pending items are in §11.7 (v5e). **v6e** was granted four times and preempted within
minutes each time (before any run completed); an unattended driver keeps retrying and harvesting, so v6e
numbers are still pending. The earlier v6e figures in §1 (16.7 s decode, 429x) remain the only v6e data.

---

**Update after the review/76 refactor (real TPU run, 109 gold clips, 2026-12-18 late):** against `sherpa-onnx`
the refactored path now has the same speaker count on **105/109** clips (the first row of the table above,
sherpa against itself, is 101), within one on 109/109, the same turn count on 104/109, speech IoU 0.9997 and
label agreement 0.993; WER stays 4.52%; 109/109 real sidecars re-cut to the published turns exactly.

## 12. Diarization-only TPU path and the diarization sidecar (design)

**Decision context (maintainer, 2026-12-18):** keep window-level embeddings and the clustering tree
(about 8% of a 64 kbps file; removable later); build a diarization-only TPU path for the backfill this
month (the $250 credit plus $10/month) with a future Mac mini covering ongoing volume and growth; the
GitHub worker can cue an episode for transcription only, diarization only (as today), or both in one pass.
Transcription-only is **not** deployed on Google (Modal and the CPU path cover it).

### 12.1 Job kinds and artifacts

- Three job kinds: `transcribe`, `diarize`, `both`. The ledger key becomes `(uid, kind, recipe hash)`.
- **`both` is an execution shortcut, not a new artifact.** The transcript and the diarization stay separate
  content-addressed artifacts with separate leases; `both` only shares audio decode, upload and VM boot. If
  one half fails the other stays valid and the missing one is re-queued.
- The GitHub worker picks the kind from episode state: no transcript -> `transcribe`; no diarization ->
  `diarize`; both missing -> `both` only if a TPU backend is available, else two jobs.

| Backend | transcribe | diarize | both |
|---|---|---|---|
| GCP TPU (v5e/v6e) | optional; gated on WER and word-timing parity (§6 Phase 2) | **yes, first** | later, same gate |
| Modal / CPU (GitHub) | yes | existing sherpa path until cutover; ONNX path with sidecar later | no |
| Mac mini (future) | yes | yes (shared CPU stages + ONNX/CoreML neural stages) | yes |

### 12.2 Pipeline shape: two neural stages, shared CPU stages

Diarization = **neural stages** (segmentation windows; embeddings of each window-speaker's active audio) +
**shared CPU stages** (complete-linkage tree, threshold cut, turn assembly, overlap marking) + **turn
embeddings** (one voiceprint per final turn, as production does today). Only the neural stages differ per
backend: JAX on TPU, `onnxruntime` on CPU, CoreML on the Mac mini. The CPU stages and the sidecar format are
identical everywhere, so the same artifact schema comes out of every backend. This also lets the GitHub CPU
path keep embeddings, which sherpa's `process()` cannot do (it returns only segments; window embeddings and
the tree stay inside its C++ code).

### 12.3 The sidecar (private, versioned, replayable)

Stored next to the diarization artifact, keyed by the same spec hash plus a `sidecar_schema` version:

| Field | Content | Approx. size per 2 h |
|---|---|---|
| `activity` | per-window segmentation class (int8, one value per frame), plus window start samples | 1.4 MB (compresses well) |
| `items` | (window, local speaker) pairs that received an embedding | small |
| `emb` | window embeddings, **float16**, unit-normalised, N x 192 | ~2.3 MB at N = 6,000 |
| `tree` | complete-linkage merge matrix (N-1 x 4) | 0.2 MB |
| `recipe` | segmentation model, embedding model, front-end version, window shift, `min_embed_s`, `min_on`, `min_off`, engine | negligible |

Total is about 4 MB (~6% of a 64 kbps 2 h file) before compression. **Privacy:** window embeddings are
voiceprints of members of the public speaking at hearings; they live in the same private tier as today's
per-turn embeddings and are never published. **Decided 2026-12-18: B2** (durable). R2 is for coordination and cache only. **Correction (review/76 §6.0):** the
existing bucket is served publicly through the CDN for every key, so a private prefix is not private; a separate
private bucket (or a CDN block) is required first.

### 12.4 Why keep it: re-cutting is not re-running

A threshold change only touches the clustering stage. Segmentation and window embeddings do not depend on
it. So a re-cut re-runs the cheap CPU stages from the sidecar and **skips both neural stages and the audio
entirely**. Measured on the CPU (random 192-d unit vectors, scipy complete linkage):

| Embeddings (N) | Build tree | Re-cut at a new threshold | Tree size |
|---|---:|---:|---:|
| 1,200 | 0.04 s | 0.4 ms | 38 kB |
| 2,400 | 0.18 s | 0.3 ms | 77 kB |
| 6,000 | 1.32 s | 0.8 ms | 192 kB |

Turn assembly adds roughly 0.1-0.3 s for a 2 h recording (the 4.5 min clips take ~0.01 s).

| Operation | Without the sidecar | With the sidecar |
|---|---|---|
| New default threshold for one body (re-do its episodes) | re-fetch audio, decode, both neural stages, cluster, turn embeddings. CPU sherpa is ~1,050 core-seconds per 2 h recording; TPU is seconds of compute plus fetch, decode, and a VM session | cut + assemble: well under a second per episode on any CPU, no audio, no TPU lease |
| Calibration sweep (e.g. 100 meetings x 20 thresholds) | 2,000 diarizations | 100 tree builds (0.2-1.3 s each) + 2,000 cuts: minutes on a laptop |
| Split one flagged cluster | full re-run | re-cut only that subtree |
| Embedding model, segmentation model or front-end change | full re-run | full re-run (the sidecar's `recipe` no longer matches) |

**The one step that still needs the audio:** turn embeddings (the voiceprints) are computed over each final
turn's audio span. After a re-cut, only turns whose span or membership changed need a new embedding;
unchanged turns keep theirs. A threshold change that splits one cluster typically changes only that
cluster's turns (plus turns whose same-speaker gap-merging changed), so this is a few seconds of
TitaNet-Small on a handful of spans, not a re-diarization. It is deferrable: the re-cut turns can be
published without embeddings (anonymous for identity matching) until the small job runs. Averaging window
embeddings instead would avoid the audio but changes the voiceprint recipe and would invalidate every
enrolled profile, so it is **not** proposed.

**Honest limit of the value.** On the TPU, re-running a whole diarization is itself cheap (compute is about
0.5 s per 4.5 min clip after the §11.6 fix), so for TPU-only operation the sidecar mostly saves the audio
fetch/decode, the VM logistics and the lease. Its real payoffs are: (a) calibration sweeps and per-body
thresholds (§12.5), (b) interactive review of a suspect cluster, (c) CPU and Mac backends where a re-run is
expensive, (d) reproducing a published diarization from a recorded recipe, and (e) not depending on a TPU
being available to fix a clustering decision.

### 12.5 Threshold policy this enables

The production threshold 1.05 was an empirical choice (review/31 §A.1a, a small Denton trial), and the cost
of getting it wrong is asymmetric: too low costs reviewer time (merge clusters, cheap), too high
attributes one person's words to another (unsafe). Proposed, in order:

1. **Bias low, merge with evidence:** auto-merge clusters whose turns all match the same enrolled voiceprint.
2. **Flag impure clusters** (to be calibrated on labeled data): per-turn voiceprint matches split between two
   profiles (bimodal, not a small steady margin, which is a lookalike or duplicate profile); a final merge
   close to the cut with a large gap below it; embedding drift inside long turns; too few clusters for the
   roster; conflicting introduction cues (the repo already withholds names on a cluster-name conflict,
   `naming-cluster-name-conflict`). A flagged cluster gets a spot-check of turns sampled from its start,
   middle and end.
3. **Per-body default thresholds** learned from review outcomes. The threshold is already a parameter of
   `diarize()` and part of the recipe id, so a per-body value is a config lookup at the call site (none exists
   today). Shrink toward the global value when data is thin; change only with approval.
4. **Re-cut instead of re-diarize** for flagged clusters, using the sidecar.

### 12.6 Scheduling and operations

- The TPU worker **pulls** leases from the ledger (GitHub Actions cannot reach a TPU); the telemetry push
  doubles as the lease heartbeat. One worker process owns a chip.
- Diarization-only claims are large (dozens of episodes per VM session) because each takes seconds; the
  costs that remain are audio fetch/decode (parallel, in-memory hand-off), VM boot and compile (persist the
  XLA cache), so batch to amortise them. Write each result as it completes and resume after preemption
  (implemented in `worker.py`; Spot v6e was preempted twice during this prototype).
- **Measured (v5e, §11.7):** diarization-only runs at 837-888x, so backfilling ~18,700 audio-hours is about
  22 VM-hours, roughly $8 of compute (audio fetch, boot and preemption extra).

### 12.7 Cutover gate and open items

- **Human-labeled diarization gold set** (built 2026-12-18, `scripts/build_diar_gold.py`,
  `scripts/diar_gold_server.py`, data under `~/.cache/citypods/diar-gold`): 31 clips of 4.5 min (11 planning
  and zoning, 12 council, 8 simple boards), starting from a deliberately over-split draft so labelers merge
  rather than confirm. **Limitation:** drawn from the ASR gold windows, mostly 2-4 speakers (max 7), little
  public comment; a second batch of 30 eight-minute windows from full hearings (12 planning, 18 council), chosen by
  speaker-change density and distinct speakers, was added 2026-12-18 (maintainer-approved): 61 labeling
  tasks in total. Those windows show 11-20 clusters in 8 minutes, so some may be one voice split across
  clusters; the labels will say. Gate: no regression vs sherpa on human labels, then a threshold sweep.
- **To verify:** `citypods/diarize.py` has `has_valid_timed_words`, so the current pipeline may require a
  transcript before diarizing. If stage ordering enforces that, diarization-only needs the transcript-attach
  step split into a later CPU merge.
- **Decisions:** sidecar store B2 (decided); `both` ships after `diarize` and after the open Whisper checks;
  float16 embeddings (decided); the full-hearing second labeling batch is approved (in progress).

### 11.7 Results on Spot v5e (us-east1-c, 24 vCPU, 16 GB HBM), 2026-12-18

All runs: one 2.07 h recording (7,448 s of real council speech concatenated from gold clips) or the 109-clip
gold set (8.35 h). Wall times for the single file include ~16 s of VAD that cannot overlap with the TPU when
there is only one file; in a stream of recordings it overlaps.

**Whisper decode knobs (decode only, VAD excluded, 299 chunks).** BF16 throughout unless stated.

| Setting | Decode time | vs baseline | Gold WER |
|---|---:|---:|---:|
| baseline: beam 5, batch 4, max_length 448 | 35.7 s | - | 5.90% |
| batch 8 | 37.6 s | slower | not run |
| max_length 256 | 28.2 s | -21% | 5.90% (identical output) |
| 22 s chunks | 36.4 s | none | 5.73% |
| **greedy (beam 1)** | **15.8 s** | **-56%** | **4.52%** |
| greedy + 22 s chunks | not timed | - | 4.59% |
| FP32 weights | 62.0 s | +74% (slower) | not run |
| INT8 (earlier session, v6e) | slower than BF16 | - | - |

The answer to "should weights go above INT8": BF16 is the best; FP32 is 1.7x slower and INT8 was slower
still. **Greedy decoding is both faster and more accurate**: beam search was dropping words (deletions
3.5% vs 2.0%). Recommended: BF16, greedy, `max_length` 256, 30 s chunks.

**Quality on the 109-window gold set (`tools/score.py`; production recipe `seq_v4` = 4.42%).**

| Config | WER | vs production (95% CI) | Deletions |
|---|---:|---|---:|
| production recipe (seq_v4) | 4.42% | - | 2.2% |
| TPU beam 5, CTC-aligned words (earlier) | 5.95% | +1.53 [+0.4, +2.7] | 3.6% |
| TPU beam 5, TPU word timestamps | 5.90% | +1.47 [+0.4, +2.6] | 3.5% |
| **TPU greedy, TPU word timestamps** | **4.52%** | **+0.10 [-0.7, +0.8]** | 2.0% |
| recommended full config (greedy, ml256, diarization on) | 4.52% | +0.10 [-0.7, +0.8] | 2.0% |

TPU word timestamps (cross-attention + DTW) cost no WER versus CTC alignment. **Timing agreement depends on
the reference.** Production transcribes with faster-whisper `word_timestamps=True` (the same alignment-head
cross-attention + DTW recipe, computed inside the decode); the WhisperX CTC aligner (`align_known_text`) is
used only for provider transcripts with known text. Against production's own word times
(`gpu_meta_seq`, 109 clips, 8,004 matched words) the TPU method differs by a median **0.008 s** (p90 0.068 s,
p99 0.94 s); against the CTC aligner it differs by a median 0.10 s (p90 0.44 s, p99 1.4 s) because that is a
different estimator, not because the TPU timing is loose. An earlier draft of this section quoted only the
CTC comparison, which was the wrong reference for this question.

**Throughput (recommended config; diarization uses highest precision and CPU-side gather).**

| Run | Audio | Wall | Realtime |
|---|---:|---:|---:|
| diarization-only, 2 h file | 2.07 h | 8.4 s | **888x** |
| diarization-only, gold set (109 clips) | 8.35 h | 35.9 s | **837x** |
| decode only (greedy), 2 h file | 2.07 h | 33.6 s (15.4 s decode + 16 s VAD) | 222x |
| decode + words + diarization, 2 h file | 2.07 h | 47.5 s (29.8 s TPU stage + 16 s VAD) | 157x |
| decode + words + diarization, gold set | 8.35 h | 139.8 s | **215x** |

Diarization stage on the 2 h file (6.4 s): segmentation 1.1 s, window embeddings 2.1 s, clustering and
assembly 0.8 s, turn embeddings 2.3 s. In the combined run the Whisper thread takes 20.7 s decode + 8.7 s
word timing; the diarization thread adds ~10 s on the same chip.

**CPU/TPU split findings.**
- Building each embedding's concatenated audio on the host (numpy memcpy) instead of a device gather made
  diarization-only 3x faster (20.3 s -> 6.7 s on the non-faithful first version). One CPU thread keeps the
  TPU fed; 8 and 16 threads gave no extra gain. In mixed mode the diarization thread dropped from 34 s to
  14 s and Whisper's decode from 56 s to 39 s (35.7 s alone): once the gather is off the TPU, sharing the
  chip is nearly free for Whisper.
- Keep on the TPU: segmentation, TitaNet, Whisper decode, word timing (the CPU forced aligner is ~1,080
  core-seconds per 2 h recording, ~45 s on 24 vCPUs, against ~8.7 s for the TPU method).
- Keep on the CPU: VAD, clustering, turn assembly (vectorised; the first port's Python loops over ~441k
  frames cost 4.7 s per 2 h recording and now cost 0.8 s).
- Index construction, not model FLOPs, was the TPU cost: a `searchsorted`-based span concatenation took
  376 ms per call versus 9 ms for the TitaNet forward pass.

**Fidelity to production diarization (this is where the first claims were wrong).**
The earlier "matches production" rested on four favourable clips. Across all 109 clips the first port
agreed with `sherpa-onnx` on the speaker count in only 76 (70%); sherpa agreed with itself on 101 (93%)
when inaudible noise (-90 dBFS) was added, so the gap was real. Causes, found by reading the 1.13.7
source (`offline-speaker-diarization-pyannote-impl.h`) instead of working from memory:

| Difference | Fix |
|---|---|
| Embedding inputs: sherpa drops frames where more than one speaker is active (no fallback), keeps any window-speaker with at least 10 active frames (~0.17 s), maps frame -> sample proportionally (frame/589 x window) with no extension | ported exactly (my 0.5 s minimum, 721-sample extension and overlap fallback were all wrong) |
| Speaker count per frame and cluster voting on a global frame grid (`start = int(i x shift/270 + 0.5)`), one vote per window per cluster, top-k per frame | ported exactly |
| Output times add half a receptive field (0.031 s); merge rule is `end < next.start` and `end + gap >= next.start`; keep segments strictly longer than `min_duration_on` | ported exactly |
| **TPU float32 matmul/conv uses bfloat16 passes by default**: segmentation flips 0.34% of frames, embeddings reach cosine 0.9996, enough to change near-threshold clusters | force `highest` precision for the diarization models (agreement 76 -> 101 of 109) |
| TitaNet is not padding-invariant (even in onnxruntime) | zero each conv input beyond `length` |
| Front-end: mel upper edge 7600 Hz, 0.97 pre-emphasis, unbiased per-feature std | embedding cosine 0.99996-1.00000 vs sherpa's extractor |
| Clustering is complete linkage; sherpa's threshold applies to squared distance / 2 | euclidean cut sqrt(2 x 1.05); production threshold unchanged |

| 109 clips | sherpa vs itself + noise | TPU path, highest precision | TPU path, default precision |
|---|---:|---:|---:|
| same speaker count | 101 | **101** | 76 |
| within +-1 speaker | 109 | **109** | 104 |
| speech IoU | 0.9997 | 0.9992 | 0.9967 |
| label agreement (mean / worst) | 0.9945 / 0.77 | **0.9919 / 0.70** | 0.9416 / 0.50 |
| same turn count | 98 | 76 | 45 |

Remaining differences are single-frame boundary cases and near-threshold cluster decisions; the turn-count
agreement (76 vs 98) is the loosest measure. Not yet tested on full-length meetings, and not yet scored
against human labels (§12.7).

**Full-length meetings (30 planning and council hearings, 47.0 h, one Spot v5e, 2026-12-18).**
Diarization-only over the whole set took 189 s at the production threshold = **895x including audio decode
and download-to-RAM hand-off** (211 s = 802x at the 0.60 over-split threshold). Whole-meeting cluster counts:
median 19 clusters per meeting, median 10 with at least 30 s of speech; 46-59 clusters for the 5-6 h
meetings. Fidelity against `sherpa-onnx` on two full hearings (the only ones compared; sherpa on CPU is slow):

| Meeting | Length | Clusters sherpa / TPU | Turns | Speech IoU | Label agreement |
|---|---:|---:|---:|---:|---:|
| Pflugerville council | 0.68 h | 9 / 8 | 153 / 158 | 0.9999 | 0.996 |
| Fort Worth ad-hoc council committee | 0.83 h | 21 / 23 | 422 / 425 | 0.998 | 0.915 |

The second meeting is looser: many small near-threshold clusters make the partition unstable, as with
sherpa against itself on short clips. n = 2; more full-length comparisons would be needed to quantify it.

### 12.8 Integration findings from the repo review and maintainer decisions (2026-12-18)

1. **The diarization artifact is keyed to the transcript but computed from audio only.** `_diarize_spec_hash`
   (`citypods/stages.py`) includes `transcript_words_key` and `transcript_spec_hash`, and `NativeDiarizeStage`
   defers an episode until a valid timed-words sidecar exists, yet `run_diarize_job` takes only an audio path.
   The words are used only by `attach_transcript_words` (per-turn word count and SHA-256 of the words that
   intersect the turn, so a reviewed reference can prove the exact text it saw). A re-transcription therefore
   does not move any turn or cluster; it changes which words fall in which turn (boundary words), the hashes,
   and the name-cue matching. Today it nevertheless changes the artifact key and re-runs the whole neural
   pipeline (~1,050 CPU-core-seconds per 2 h recording). **Design:** key the engine output and sidecar on
   `(audio, diarization recipe)` only; keep `attach_transcript_words` and the identity projection as cheap CPU
   steps keyed on the transcript; keep the publish gate on a valid words sidecar. Reviewed references still go
   stale when the text changes (intended). Optional later step: snap turn boundaries to word boundaries (a CPU
   post-step on turns + words, no neural rerun).
2. **Engine and recipe identity.** `calibration_cell` includes `payload["engine"]` and the pipeline version,
   and profile matching is keyed on `embedding_recipe` (derived from `provider:model`). **Decision:** because no
   speaker reviews or calibrations exist yet, redefine freely: bump `DIARIZE_PIPELINE_VERSION` to force the
   re-diarization that stores the full sidecar, and introduce an explicit **diarization embedding version**
   (naming the embedding model and the front-end parameters: 80 slaney mel to 7600 Hz, 0.97 pre-emphasis,
   unbiased per-feature normalisation) in place of the derived string. Existing per-turn voiceprints from
   sherpa runs are numerically compatible (cosine >= 0.99996) so profile compatibility is preserved by choice,
   not by accident.
3. **Work-class slot.** `citypods/compute/external_worker.py` already reserves `transcript-diarize` in
   `RESERVED_WORK_CLASSES`; the diarization-only worker promotes it to `SUPPORTED_WORK_CLASSES`.
4. **Artifact shape.** `DiarizeArtifacts` is `(turns, clusters, engine, model)`; the prototype emits `turns`
   only. Add the `clusters` summary (`{cluster, turn_count}`) and the sidecar reference.

### 11.8 Spanish windows and dead-air hallucination checks (v5e, 2026-12-18)

Settings: BF16, greedy, `max_length` 256, production batched VAD (threshold 0.3, min silence 2 s). The
Whisper language token is predicted per chunk (no forced language).

**Spanish (35 windows from Spanish-language hearings; `asr-gold/spanish`).** There is no human reference text
for these windows, so the check is the language of the output inside each scored window (Spanish vs English
function-word ratio), not WER.

| Config | Spanish | English (translated) | Mixed / too short |
|---|---:|---:|---:|
| TPU, default VAD padding (400 ms) | **35** | 0 | 0 |
| TPU, 20 s VAD padding | 33 | 0 | 2 |
| production multilingual recipe (`best_ml_stock`) | 35 | 0 | 0 |
| production CPU recipe (`cpu_prod`) | 35 | 0 | 0 |

No window was translated to English; production's earlier problem (3 of 35 translated without
`multilingual=True`) does not appear because the TPU decode chooses the language per chunk. Word accuracy on
Spanish is **not** measured (no gold text).

**Dead air (10 clips of ~10 min cut around stretches where the served transcript hallucinated filler).** One
clip could not be scored in one configuration (see "bug" below), so tables use the 9 common clips.

| Clip type | Production no-VAD decode | Production VAD 0.01 + 20 s pad | TPU default VAD |
|---|---:|---:|---:|
| 3 pure dead-air clips (words output) | 36, 44, 38 | 2, 4, 3 | **1, 2, 1** |
| 5 speech clips (words output) | 1,482 / 524 / 1,212 / 1,104 / 101 | 1,482 / 503 / 1,199 / 1,092 / 69 | 1,472 / 496 / 1,189 / 1,084 / 69 |
| 1 looping clip (`b2786ea54f`) | 333 | 206 | 283 words, a 9x loop |

- Pure dead air is handled better than production's own no-VAD decode and as well as its tuned VAD.
- Speech clips lose about 1% of words versus production, consistent with the gold-set deletion rate.
- **Production's 20 s VAD padding hurts the TPU decode.** On the looping clip, 20 s padding raised the output
  from 283 to 1,270 words and the longest loop from 9x to 22x (threshold 0.01 + 20 s pad: 2,239 words, 28x).
  Do not copy `speech_pad_ms` 20000; keep the default padding.
- **The existing ASR audit is the loop guard; do not roll another one.** `asr-audit.yml` plus
  `citypods/asr_repair.py` (review/67 §5.13) already audits stored transcripts from any worker every six
  hours: a phrase of 1-4 words repeated 10 or more times (14 for very short phrases) is re-decoded with
  the sequential decoder and spliced in, or dropped if that decoder finds no speech; a short, low-confidence
  fragment beside a 60 s gap is dropped. Run offline on the TPU output it flags the one real loop in the
  gold set (the 25x "new speakers." run at 131-157 s, read as 'new speakers' x11 + 'speakers new' x17) and
  the long loops produced by 20 s VAD padding (61x, 82x, 109x), and correctly ignores shorter runs. An
  earlier prototype guard here (drop 4 or more identical segments) was removed: the audit's own calibration
  says fewer than 10 repeats are "almost always real speech" ("thank you" x4-7, roll-call "aye"), so a
  threshold of 4 deletes real text, and dropping loses real words where the audio is speech (the VAD says
  that stretch is 100% speech) whereas the audit re-decodes it.
- **What TPU transcripts must provide for the audit to work:** (1) production's word-sidecar shape, segments
  that carry their own words (`scripts/tpu/words_payload.py`, now emitted by the worker as `words_sidecar`),
  and (2) a per-word probability `p`, which the fragment rule reads. The worker now computes `p` from the
  teacher-forced word-timing pass (mean token probability per word); its calibration against
  faster-whisper's `probability` still needs one TPU run, because `FRAGMENT_MAX_MEAN_P` (0.6) was tuned on
  faster-whisper's values.
- **Other signals considered** (search, 2026-12-18): Whisper's own heuristics (average log-probability,
  gzip compression ratio above 2.4, no-speech probability) are weak detectors on their own (one study
  reports F1 23.6% for a classifier on those three); on this data the compression ratio flagged nothing
  because each repeat is its own segment. VAD-based chunking (already used), no conditioning on previous
  text (already true: chunks decode independently) and greedy decoding are the practical mitigations; a
  VAD-coverage check on decoded segments would flag only 11 of 7,604 gold segments below 20% coverage
  (mostly isolated "Thank you." / "Okay." that may be real quiet speech), so it is not worth adding as a
  drop rule. Training-free contrastive decoding (Whisper-CD) exists but is not worth its cost here.
- **Bug found and fixed:** a padded VAD segment can exceed 30 s (34.6 s observed) and crashed the whole
  recording. `plan_chunks` now splits any segment longer than a chunk, and a failing recording is logged and
  skipped instead of killing the run.

Limits: one looping clip in nine, no Spanish word-accuracy data, and one TPU run of each configuration.

## 13. Status against the §6 gates, and the revised plan (2026-12-18)

| Gate (§0, §4, §6) | Status |
|---|---|
| Word-level timestamps (§4.1) | **Passes.** No WER cost; +8.7 s per 2 h of TPU time (about +25% of decode); median 0.008 s (p90 0.068 s, p99 0.94 s) from production's own faster-whisper word times. Same algorithm family as production, so the separate timing audit is no longer required. **Decided 2026-12-18: adopt (D2 option b).** The p99 tail (~0.9 s) is worth a look at segment edges later |
| Decode recipe / hallucination guard (§4.2) | **Mostly passes (§11.8).** Greedy removes the beam-search omissions; Spanish: 35/35 windows output Spanish (no translation); dead air: 1-3 words on pure dead-air clips vs 36-44 for production's no-VAD decode; the loop failure is handled by the existing asr-audit (re-decode), provided TPU transcripts carry the production word-sidecar shape and per-word `p` (now emitted). Do not use the 20 s VAD padding. Still open: Spanish word accuracy (no gold), prompt/hotword behaviour (not used by the TPU path), more looping examples |
| WER parity (§4.3) | **Passes on the 109-window gold set**: 4.52% vs 4.42% (CI -0.7 to +0.8). One city set, one recipe; the Spanish windows and dead-air stretches still need their own check |
| Capacity and quota (§4.4) | **v5e: obtained within minutes, never preempted during these runs.** v6e: granted four times, preempted each time within minutes of boot. Recommendation: **v5e is the primary chip**; v6e remains an optional speed upgrade. Quota inventory and a multi-zone launcher are still to do |
| Diarization fidelity (new) | **Passes** against sherpa as defined above; human-label comparison pending (§12.7) |
| Cost (§2, §6 Phase 2) | See below |

**Cost per 1,000 audio-hours at the Spot v5e rate ($0.377/h), 100% busy, compute only:**

| Job | Realtime | VM hours | Cost |
|---|---:|---:|---:|
| diarization-only | ~850x | 1.18 | **$0.44** |
| decode (greedy) + word timing + diarization, gold-set scale | 215x | 4.65 | **$1.75** |
| earlier L4 transcription path (§2.3), no diarization | ~92x | - | $4.33 |

Backfill of ~18,700 audio-hours: diarization-only about 22 VM-hours, **~$8**; combined about 87 VM-hours,
**~$33**. These exclude audio fetch, VM boot and compile (the XLA cache cut warm-up from ~170 s to ~25-45 s),
idle time and preemption loss, which multiply the figure.

**Revised plan (supersedes the §6 ordering):**
1. **Phase 0 (now):** commit `scripts/tpu/` (done in the working tree), the gold-set tooling, and the result
   JSONs under `evals/tpu-whisper/`; add the `sherpa-onnx` source reading notes (this section) to review/31.
2. **Phase A: diarization-only TPU worker (first deliverable).** Job kind `diarize` (§12), sidecar written,
   per-body threshold plumbing, pull-based leases, resume after preemption. Gate: no regression against
   human labels on the labeling set (§12.7), then the backfill. This is where the TPU saves the most CPU
   and money.
3. **Phase B: combined `both` kind** only after the open Whisper checks (dead air, Spanish, hallucination
   guard) pass; transcription-only stays on Modal/CPU.
4. **Phase C: Mac mini backend** reuses the shared CPU stages and sidecar; its neural stages are ONNX/CoreML.
5. v6e: keep the unattended driver (`/tmp` scripts, to be committed with the suite) running opportunistically
   and add its numbers when they land.

**Decisions needed from the maintainer (updates §7):**
- **D2 (word timing): decided, adopt** TPU cross-attention timing (same method family as production's faster-whisper timestamps).
- **D-chip: decided, v5e** as the primary Spot chip. v6e is worth using only if its price per audio-hour beats v5e Spot: on-demand v6e is $2.70/h against $0.377/h for v5e Spot (7.2x), and measured with identical code and audio, v6e is 1.6x faster than v5e (full gold run 80 s vs 129 s; 2 h decode-only 25.9 s vs 33.6 s including a serial VAD stage), so on-demand v6e costs about 4.5x more per audio-hour and never wins. v6e Spot ($0.604/h, 1.6x the v5e rate) is break-even at best and was too unreliable (four preemptions within minutes of boot) to depend on. v6e work is closed; the v6e numbers here are from the earlier pre-fix suite.
- **D-order:** diarization-only first, `both` later. (Recommended; maintainer agreed with the plan.)
- **D-sidecar: decided, B2** (durable). R2 is for coordination and cache only.
- **D-labels: decided.** Start labeling the 31-clip set; the second batch of full-hearing windows is **approved** and in progress (§12.7).


---

## 14. Decision (maintainer, 2026-12-19): one TPU worker, built up in three steps

**This supersedes the Phase B/C wording in §13 where they differ.** There is one `gcp-tpu` worker
process and one ledger-driven shape. Diarize-only, transcribe-only and transcribe+diarize are
*not* three workers; they are the same worker with more of its work classes enabled. Implementation
must not fork the claim loop, the lease handling, the budget accounting or the preemption handling
between steps.

### 14.1 Order

| Step | Adds to the same worker | Gate |
|---|---|---|
| 1 | `transcript-diarize` (review/76 §6.2, this branch). | Human-label comparison; then flip `speakers.diarize_work_enabled`. |
| 2 | `transcript-asr`: Whisper (greedy, word timing, production word-sidecar shape) and public-B2 upload. Needs a **write-capable key for `city-meeting-podcasts-audio`**, a new secret set separate from the `citypods-tpu` key, which is scoped to `citypods-private` and cannot write there (the read-only key returns 403 "not entitled", which botocore reports as `ConnectionClosedError`). | Open Whisper checks (§13: dead air, Spanish, hallucination guard). |
| 3 | The **same-episode pairing** of the two classes (one fetch, one decode, one commit). No new worker. | Step 2 passes. |

**Order change (maintainer, 2026-12-23):** step 2 is built and validated in parallel with step 1,
ahead of it where the credit's end date requires. Step 1's rollout waits on gold labels; step 2 does
not. Step 3 still needs both.

Transcribe-only on TPU is a step here (earlier text said transcription-only stays on Modal/CPU).
Each step turns on by listing the class under `compute_backends.gcp-tpu.tasks`.

### 14.2 Worker shape (applies from step 1; later steps only add to it)

1. **Load every model the enabled classes need once per VM session** (diarization models at step 1;
   Whisper added at step 2), then warm and compile. Load plus compile was 25 to 280 s per session, so a
   second session repeats it unless the compile cache persists; one session is the point.
2. **Claim a small batch from the ledger**, each item with its own lease (review/18, review/76 §2).
   Keep the batch small enough to settle quickly: a Spot preemption must lose only unfinished claims.
3. **Pair by episode.** If both a `transcript-asr` and a `transcript-diarize` item exist for the same
   uid, win both leases and run them as one job (one download, one decode, one commit, review/76 §6.2
   item 5). If only one lease is won, do only that one. Items needing one class run alone.
4. **Chip work is serial by default.** Measured on v5e, transcription and diarization on one chip
   slow each other (Whisper decode 15.4 s to 20.7 s with diarization alongside; combined wall time only
   about 6% below separate). Through step 2 each episode's chip work is a single class, run one episode
   at a time. For a paired episode (step 3) the starting design is to finish the two stages serially
   before the next episode starts, so no half of the path idles while the other is busy.
   **The final serial-versus-parallel call for paired episodes is made during step 3's development**,
   on measurements of the real worker; nothing before step 3 may assume either.
5. **Prefetch several upcoming items so the host never waits on the chip.** While one episode is on the
   chip, the next items in the claim loop's own order (up to `CITYPODS_DIARIZE_PREFETCH`, default 8, 0 disables, within a decoded-PCM budget `CITYPODS_DIARIZE_PREFETCH_GB`, default 12; one item is always let through)
   are fetched and PCM-decoded on background threads; VAD, clustering/turn assembly, uploads, record
   pushes and lease settles are the other host work to keep off the chip's critical path. A prefetch is
   speculative and lease-free: it is never a claim, an item lost to another worker or never reached just
   has its file discarded, and an item that would be adopted is not fetched at all.
6. **Preemption:** unsettled leases lapse and re-queue only their own class; completed episodes are
   already committed (review/76 §2).

### 14.2a Step 2 profiling task: speculative decoding is conditional (2026-12-20)

Speculative decoding (a small draft model proposes tokens, large-v3-turbo verifies several per pass;
exact under the greedy recipe, so output is unchanged) could run its draft on the TPU with little CPU
work, since a small-batch decode step leaves the chip under capacity. It is **not planned**; it is
decided by a measurement at the start of step 2:

1. Profile the real worker's transcription time split into encoder, decoder and host (VAD, word
   timing, post-processing), and time per decoded token.
2. If the decoder is under about a third of transcription time, drop the idea (turbo's decoder is
   already small, so little is left to save).
3. Otherwise measure a draft's acceptance rate on city-meeting speech (Whisper tiny/base/small share
   the multilingual vocabulary) before building the verify step with a KV cache in JAX.

### 14.3 What is built today

Step 2 (2026-12-23, branch `feat/tpu-transcript-asr`, unit-tested with a fake model and chip,
first run on a TPU the same day, results below):

* `citypods/compute/tpu_asr.py` `TpuAsrEngine`: VAD (0.3 / 2000 ms / 400 ms), 30 s chunk packing,
  `TpuWhisper` (greedy, 256 tokens, batch 4), words assigned to segments and mapped back to recording
  time, then the same sentence cues, VTT and word sidecar builders as the batched GPU lane.
* `citypods/compute/tpu_asr_worker.py` `ExternalTpuAsrWorker`: only the engine and the prefetch
  differ from `ExternalTranscribeWorker`. The beam width comes from `city.asr_beam_size`, so the
  recipe hash equals the other lanes' by construction (version and beam follow §15).
* `citypods/compute/prefetch.py`: the §14.2 item 5 prefetch, moved out of the diarize worker and
  shared. Switches: `CITYPODS_ASR_PREFETCH`, `_PREFETCH_GB`, `_OUT_OF_ORDER`,
  `_ENDGAME_LONGEST_FIRST`. Here the prefetch also runs VAD ahead of the chip.
* Launcher: `gcp_tpu.py run --work-class transcript-asr` swaps `B2_KEY_ID`/`B2_APP_KEY` for the
  `B2_PUBLIC_WRITE_*` secrets (`secrets --only` adds them). `gcp_tpu_app.py` refuses the class until
  it is listed under `compute_backends.gcp-tpu.tasks`.
* Not overlapped: word alignment and upload stay inline. Measure before changing.

**VM dependency pin.** `whisper_jax` comes from a third-party Apache-2.0 tree, and the local copy used
for the §1 benchmarks was lost from `/tmp`. Install
`github.com/engineerbharath12/whisper-tpu-google` at `e2bf707deb8c54af1ed8f17238142aadd3cfb2a3`
(Python 3.11, `jax[tpu]==0.7.2`), plus `faster-whisper` and `numba`. That commit has the module and
`_execute_model` signature the engine imports. It has **not** been checked to be byte-identical to
the benchmarked copy; the live run below reproduces the §11 gold-set WER, which is the check that
matters. The package was read before use (commands run are `ffmpeg`/`ffprobe` in pipelines the engine
does not call; network use is Hugging Face model lookup). `setup.py` was not run: the `whisper_jax/`
directory plus `config.yml` go on `PYTHONPATH`. `transformers` 4.57.0 is marked yanked on PyPI
(replaced by 4.57.1 on 2026-12-29).
`gcp_tpu.py provision` (`scripts/compute/tpu_vm_setup.sh`) now does this setup, fetching that commit by
hash; on 2026-12-23 it matched the reviewed copy byte for byte.

**First batches on real records (2026-12-24 UTC, after the cutover).**

| Run | Result | Peak memory (of 47 GB) |
|---|---|---|
| 3 items, default prefetch (8 items, 12 GB decoded) | 3 completed | 40 GB |
| 32-item run, default prefetch | **killed, out of memory**, on the first 4 h recording | 47 GB |
| 4 items, prefetch 2 / 3 GB | 4 completed | 36 GB |
| 32 items, prefetch 2 / 3 GB (longest recordings) | 32 completed, 0 failed | 32 GB |

The launcher now sets prefetch 2 / 3 GB for `transcript-asr`. The 32-item run covered 182 audio-hours
in 4,703 s including state restore (**139x** realtime, $0.52). At that rate the 18,700 h backlog is
about **134 VM-hours, $53**, not the 60 VM-hours of the chip-only estimate, so one VM has to run
nearly continuously to finish before the credit ends. All 32 records are version 6 and reach the end of their
audio. The audit functions found 14 repeat loops in 10 of them, 135 s in all (0.02% of the audio),
for `asr-audit.yml` to repair.

A killed run leaves its leases held until they expire (12 h). `gcloud` also re-runs the remote command
if SSH drops (exit 255), which starts the worker again.

**Step 2 live run (2026-12-23, Spot v5e, 24 vCPU; public audio and local gold clips, in-memory
claims, local-disk storage; no storage credentials on the VM).**

| Check | Result |
|---|---|
| Gold set (109 windows, `tools/score.py`) | **4.52% WER** (production `seq_v4` 4.42%, +0.10 [-0.7, +0.8]); deletions 2.0%. Identical to the §11.7 prototype. |
| Dead air (10 clips) | Pure dead-air clips output 1-2 words; speech clips match §11.8; the known looping clip 283 words. |
| Spanish (35 windows) | 35/35 Spanish; no replacement characters. Word accuracy still unmeasured (no gold text). |
| ASR audit on the output (`find_loops`, `find_fragments`) | 1 loop in gold (the known one), 1 in the 12-recording run, 0 elsewhere; 0 fragments. |
| Word probability `p` | mean 0.939, p10 0.780, 4.2% below 0.6; `seq_v4`: 0.960, 0.898, 3.1%. Close enough that `FRAGMENT_MAX_MEAN_P` is not changed; not separately re-tuned. |
| Real claim loop, 12 recordings, 24.2 audio-hours | 12 completed, 0 failed or deferred, 278 s (about **310x** realtime) after a 60 s load and warm; claim thread waited 6.6 s on the host. |

At 310x and $0.377/h this is about $1.2 per 1,000 audio-hours (compute only, excluding load, VM
start and preemption), about $23 and 60 VM-hours for an 18,700 h backlog.

**Upload test (2026-12-23, Spot v5e).** Secrets loaded exactly as `remote_run_command` does; the
loaded public key had only `listBuckets`, `listFiles`, `readFiles`, `writeFiles` (a new-style key:
`b2_authorize_account` needs API v4; the S3 API is unaffected). Storage preflight, `pull_state` and
two transcriptions passed; all four artifacts were readable at their public URLs. Claims were in
memory and no records or coordination objects were written. **`pull_state` took 234 s**, a fixed
cost per run that the throughput figures above do not include.

The private-bucket key was narrowed to the same four capabilities on `citypods-private` and both
`citypods-diarize-B2_PRIVATE_*` secrets are at version 2 (2026-12-23).

**§14.2a profile, one 7.37 h recording (957 chunks, 82k tokens).** Decode 47.5 s, of which encoder
23.1 s and decoder about 24 s; word alignment 26.9 s; tokenizing 2 s; host PCM 31 s and VAD about
55 s (on prefetch threads). The decoder is about a third of chip time and about 15% of chip plus host
work, so **speculative decoding is dropped**. Two larger costs, neither built: word alignment encodes
each chunk again (reusing the decode pass's encoder output could save up to about 23 s of 74 s of chip
time, if HBM allows), and VAD is the biggest single host cost.

**Status (shared between the two agents working this plan):**

| Item | Owner | State |
|---|---|---|
| Step 1 diarization: finish, PR, rollout | diarization agent | waits on maintainer gold labels |
| Step 2 code | transcription agent | built, unit-tested, run on a v5e |
| Public-bucket write key | maintainer | done: `B2_TPU_KEY_ID`/`_APP_KEY` (list, read, write only), in Secret Manager as `B2_PUBLIC_WRITE_*`; used by every work class |
| Step 2 upload test to the public bucket | transcription agent | passed 2026-12-23 (below); test objects removed |
| First run against the real work ledger and records | transcription agent | waits on the §15 cutover |
| Step 2 gates: own gold-set WER, dead air, Spanish, hallucination guard, §14.2a profile | transcription agent | measured (above); Spanish word accuracy unmeasured |
| §15 cutover (#3335, Modal, listing the class) | both, maintainer decides | #3335 lists the class (2026-12-23); first live batch follows the merge |

Step 1: `ExternalDiarizeWorker` (`citypods/compute/diarize_worker.py`) with `TpuEngine`, the launcher
`scripts/compute/gcp_tpu.py` and `gcp_tpu_app.py`, and the prefetch of item 5 (fetch plus, via an
optional `engine.prepare`, PCM decode, ahead of the chip; `TpuEngine.prepare` is the decode). The claim
loop itself is unchanged: claim, run, commit, settle, strictly one claim at a time. Not yet
overlapped: the artifact and sidecar upload to the private bucket (tens of KB per episode) still runs
inline after the chip stage, on the same thread, before the next episode starts. The record push is
already batched (`_queue_transcript_record` / `_flush_pending_transcripts`, size or time threshold plus
end of run) and the lease is settled only after that push lands. Moving the upload to a background
thread is safe only if the record is queued after the upload completes (the record, not the object,
marks the work done) and an upload that fails after the next episode started is handled; do it only
if measurement shows the chip waiting on uploads (more likely at step 2, with transcript payloads).

**Measured 2026-12-20 (Spot v5e, 24 vCPU / 47 GB, 24 gold clips = 3.20 h, `TpuEngine` warm, excludes
download and upload; scratch harness, not committed).** One cold first clip 195 s (compile and model
load). Then: serial decode-then-diarize 18.1 s (638x); with prefetch depth 1, 3 or 6, 10.7 s (about
1,080x) with no difference between depths. Decode was 7.8 s of host CPU (2.3 s per audio hour through
`_load_waveform`; bare `ffmpeg` AAC decode of a clip measured about 1.4 s per audio hour) against 10.4
s of chip-plus-clustering time (3.3 s per audio hour), so the chip stage is the bottleneck and one
prefetched item already hides all decode. This corrects the earlier host-bound estimate in this
section's discussion (about 6 s of host CPU per audio hour): at these costs more prefetch depth or
split-file decoding buys nothing for diarization. Not measured: long (2 h) files, the download, and the
sidecar upload on the same path. Also not measured: mixed lengths. The uniform clips cannot show the benefit of a deeper queue, which absorbs a long recording (a 12 h meeting is about 2.8 GB of PCM and about 28 s of decode) arriving behind short ones; that is why the lookahead is bounded by decoded memory, not by count alone.

**Measured 2026-12-20, mixed lengths with real download and upload (Spot v5e, 24 vCPU).** 12 real
production recordings from the public audio bucket (0.2 h to 7.4 h, **24.2 audio-hours** total;
the size-based length estimate used 64 kbps and was too high, so the intended 11 h meeting was 7.4 h),
ordered adversarially (two short, then the longest, then the rest). Real CDN download, `_load_waveform`
decode, `TpuEngine.diarize`, and a real artifact plus sidecar upload to the private bucket (scratch keys,
deleted afterwards). Cold start 194 s; the 7.4 h file then diarized in 24.7 s with no new-shape compile.

| Mode | Wall | Realtime | Chip waited on host | Upload (inline) |
|---|---:|---:|---:|---:|
| serial (fetch, decode, diarize, upload per item) | 243.8 s | 358x | n/a | 28.6 s |
| prefetch depth 1 | 154.4 s | 565x | 60.0 s | 20.4 s |
| prefetch depth 8 (12 GB budget) | 122.8 s | 710x | 31.0 s | 17.6 s |

Totals for the 24.2 h: download 14 s (concurrent, not limiting); decode **98 s of host CPU (4.1 s per
audio-hour for real AAC; the earlier 2.3 s figure was mp3 clips)**; diarize 74 s = segmentation 12 s,
window embeddings 24 s, **clustering plus turn assembly 15 s (host, serial with the chip)**, turn
embeddings 21 s. At depth 8 the wall splits as diarize 74 s + chip waiting on decode 31 s + inline
upload 18 s: about **60% chip utilization**. The wait is the single long file: one `ffmpeg` decode of
the 7.4 h recording took about 46 s against 24 s of chip time, and prefetch cannot make one decode
faster, only start it earlier. Clustering is O(n^2): 7.4 s of the 24 s for that file.

Where the remaining wall time is, in order: (1) single-file decode of long recordings (about 31 s),
(2) inline upload (about 18 s, sidecars grow with length), (3) host clustering and assembly (about 15 s).
Device-bound floor is about 57 s (segmentation plus both embedding stages, which still include host
gather), roughly 1,500x against 710x measured. Candidate fixes, none built: decode long files in
parallel time ranges; upload on a background thread (record queued only after the upload completes);
run one item's clustering and assembly while the next item's device work starts; out-of-order
consumption of whichever prefetched item is ready (needs a change to the shared claim loop).

### 14.4 Prototype results: out-of-order, async upload, overlapped host phase (2026-12-20)

All three are built behind independent environment switches, **default on since 2026-12-20** (set a switch to `0` to fall back to the serial path):
`CITYPODS_DIARIZE_OUT_OF_ORDER`, `CITYPODS_DIARIZE_ASYNC_UPLOAD`, `CITYPODS_DIARIZE_OVERLAP_CLUSTER`
(plus `CITYPODS_DIARIZE_FINISH_DEPTH`, default 2, and `CITYPODS_DIARIZE_ENDGAME_LONGEST_FIRST`, below). Measured by driving the real
`ExternalDiarizeWorker` claim loop (real leases against an in-memory CAS, real CDN download, real
decode, real chip, real private-bucket upload) over the same 12 production recordings (24.2
audio-hours), prefetch depth 8, on a Spot v5e (24 vCPU), once in the adversarial order of §14.2 and
once in a random order. Cumulative: each row adds the previous rows.

| Config | Adversarial wall | Natural wall | Claim-loop time (adv / nat) | Chip thread waiting on host (adv / nat) |
|---|---:|---:|---:|---:|
| base (in order, inline upload) | 135.0 s (645x) | 128.5 s (678x) | 135.0 / 128.5 s | 42.2 / 35.0 s |
| + out-of-order (item 4) | 95.3 s (914x) | 96.4 s (904x) | 95.3 / 96.4 s | 0.9 / 1.2 s |
| + async upload (item 2) | 84.1 s (1,036x) | 84.6 s (1,030x) | 82.0 / 82.6 s | 2.0 / 1.6 s |
| + overlapped host phase (item 3) | 75.1 s (1,160x) | 73.7 s (1,182x) | 58.1 / 56.9 s | 2.7 / 2.5 s |

Wall includes the end-of-run drain (the last two items' host phase and upload plus the final record
flush, about 17 s here); the claim-loop time is the steady-state rate and, at 58 s, is at the
device-bound floor estimated in §14.2 (about 57 s). Results were the same in both orders, so the
gain is not an artifact of the adversarial placement.

- **Out-of-order** removed the chip's wait on the host (42 s to 1 s), taking 29% off wall time with no
  change to claims or leases (`_ordered` returns a lazy iterator; the shared loop is untouched).
- **Async upload** took a further 12% (the upload ran inline, about 16 s total).
- **Overlapped host phase** took a further 11% of wall (28% of loop time) by running clustering,
  turn assembly, turn embeddings and the upload of one item while the chip starts the next.
  `TpuDiarizer` is split into `begin` (device) and `finish` (host, then turn embeddings); state is
  passed explicitly (`_host_audio` was a shared field) and the thread-local matmul precision context
  is entered in `finish`. Verified on the chip: two recordings in flight, finished on different
  threads, give byte-identical turns and sidecars to the single-pass path, and the anchor clip still
  gives 53 turns.
- **Item 1 (split-range decode) is not supported by these numbers**: with out-of-order consumption the
  chip waited on the host for about 1-3 s of a 75 s run, so even a perfect decode speedup could save
  at most about that much.

Failure accounting and memory bounds (built after the measurements above; unit-tested, not re-measured
on the chip):
1. **Outcome of a background failure.** The claim loop counts an item completed when the chip lets
   go of it, so a later failure of its host phase or upload is applied afterwards the way the
   synchronous path would have: a storage failure abandons the lease (a later run retries) and counts
   as `deferred`; any other failure releases the lease `failed` (terminal at this recipe) and counts as
   `failed`. `run` moves those items out of `completed` in the summary. Three consecutive deferred
   storage failures stop handing out work and set `aborted`, so the task exits non-zero exactly as
   the in-loop abort does. A deferred failure is not retried once (the synchronous path retries
   non-storage errors once).
2. **Decoded-audio bounds.** The prefetch cap (`CITYPODS_DIARIZE_PREFETCH_GB`, default 12) only counts
   audio waiting to run and releases it when the item is taken. An item in background work keeps a
   device copy (HBM; a v5e has 16 GB shared with the models and the item on the chip) and a host copy,
   so a separate cap, `CITYPODS_DIARIZE_FINISH_GB` (default 6, one item always let through), bounds
   the audio held by deferred items alongside `finish_depth`, and those bytes also count against the
   prefetch cap. This is an estimate from the recording's duration; actual HBM use was not measured.
3. Still open: the end-of-run drain is a fixed tail (about 17 s over 12 items); runs much longer than
   12 items were not measured; telemetry for the runtime estimate records the claim-thread time only
   (the overlapped host work is not charged); the same switches with a Whisper stage added.

**End-of-run tail (2026-12-20).** The tail (wall minus claim-loop time) was 15-20 s over 12 items.
*Cause, measured:* at the end of the loop the one 7.2 h recording is still in background work in both
runs (the other in-flight item is a 0.5-1.2 h one) and closing the worker costs 0.0 s, so the tail is that
recording's host phase (clustering about 7 s, turn embeddings, upload; 12-15 s). It is last because its
decode alone takes about 46 s, so it is not ready until late in a 57 s loop. *Mitigation built,*
`CITYPODS_DIARIZE_ENDGAME_LONGEST_FIRST` (default on): once everything left is inside the prefetch
window, the longest ready item is worked first so the last item in flight is a short one. A/B over two
runs per order: mean wall 79.2 to 75.6 s (adversarial order) and 76.3 to 71.9 s (random order), a
2-4 s gain that is the same size as the run-to-run spread (single runs differ by up to 4 s). It cannot
help when the longest recording is not yet ready at the end-game, as here. *Expectation for a real
run:* the tail is the host phase of whatever is last in flight, about 3-6 s for a typical 2.4 h meeting,
and bounded by 12-15 s for a 7 h one; `max_claims_per_run` is 32, so it is a few percent of a run.
Further reduction would need a faster decode of the longest recordings (item 1, split-range decode) so
the longest finishes earlier; that is the only remaining lever and it is not worth building for the
tail alone.

## 15. Coordinated production cutover: recipe v6, TPU transcription on, `gcp-batch` retired (2026-12-20)

Maintainer decision: these five changes ship **at the same time**, tracked in GH#3334. The recipe PR is
a draft held for this: BashfulBits/city-meeting-podcasts#3335 (`feat/asr-recipe-v6-beam1`).

1. Turn off and retire the Google GPU transcription path (`gcp-batch`, Cloud Batch Spot L4,
   review/67). Cloud Run in this repo runs the Karpo decision batches (review/59), which stay.
   The maintainer confirmed on 2026-12-22 that the TPU worker takes over the `gcp-batch` work.
2. Turn on this worker's `transcript-asr` (§14.1 step 2).
3. Move Kaggle to beam 1. 4. Move Modal to beam 1. Neither has its own setting: both read
   `defaults.asr_beam_size` (via `city.asr_beam_size`), which is part of `asr_spec_hash`, so beam 1 is
   one change for every lane, taken together with the version bump in 5.
5. `ASR_PIPELINE_VERSION` "5" to "6", then clear the backlog: untranscribed episodes first, then the
   v5 refresh, newest first (review/67 §7.6), with extra jobs on this worker from the one-time credit.

Why beam 1: on the Kaggle T4 gold-set A/B (review/73 §4.5, PR #3330) greedy scored 4.03% WER against
4.41% on the 109 human windows and cut generation time about 9-10%. The TPU recipe is already greedy,
so v6 makes TPU transcripts hash-compatible with the other lanes.

**What step 2 must satisfy before the flip:**

* It takes `beam_size` from `city.asr_beam_size` (1 after the PR), not a hard-coded value, and stamps
  `pipeline_version` "6"; for the same episode its recipe hash must equal the CPU lane's and Modal's
  (`_asr_recipe_hash`). Add a test that compares them.
* `compute_type` stays `int8` in the hash although this worker computes in BF16. Different arithmetic
  under one label has precedent (review/67 §5.11, review/76 §4.5) but needs its own gold-set WER
  result here (§4.3) and the open Whisper checks (§13: dead air, Spanish, hallucination guard).
* The public-bucket write key for `city-meeting-podcasts-audio` exists (§14.1) and the words sidecar
  has the production shape.
* Its budget ledger is separate from the `gcp-batch` campaign (`gcp-credit-2026-12`, $250 lifetime):
  move the credit, do not count it twice.

**Order:** finish step 2 and its gates; pause Kaggle dispatch and harvest the active run; merge #3335;
redeploy Modal (`modal-deploy.yml` also watches `citypods/transcript_versions.py` after #3335); list
`transcript-asr` under `compute_backends.gcp-tpu.tasks`; disable `gcp-batch` and delete its code in a
follow-up. Kaggle follows the same phases as every other pull worker (#3336: untranscribed,
other durations, then refresh), so it takes part in the refresh too.

**The ticket's two unknowns, checked 2026-12-23.**

*Beam 1 on the sequential CPU path* (`asr.transcribe`, faster-whisper 1.2.1, int8, on an Apple
Silicon Mac rather than the x86 runner; same code, inputs and vocabulary for both beams):

| Check | Beam 5 | Beam 1 |
|---|---|---|
| Gold set, 109 windows, WER | 4.28% | 4.28% (+0.00, 95% CI -0.5 to +0.5) |
| Deletions / insertions | 2.0% / 1.1% | 2.0% / 1.1% |
| Entity recall (146 tokens) | 89.7% | 89.0% |
| Spanish, 35 windows (no gold text) | 35 Spanish | 35 Spanish; 95.1% word agreement with beam 5 |
| Dead air, 10 clips: longest repeated phrase | 74 (one looping clip) | 2 |

Beam 1 is no worse here; Spanish word accuracy stays unmeasured.

*Refresh order.* The pull workers offer older-version transcripts only after their other passes are
exhausted with nothing declined for budget. The `enrich` stage's `redo_stale_asr` branch does redo
stale episodes in visiting order, but only a manual `citypods enrich` without `--lane` reaches it
with a Whisper model; no workflow runs that.

Changing the beam without the version bump must not be done: it would not
re-transcribe and the `enrich` migration path would relabel old beam-5 output.

Rollback: revert #3335 (beam 5, version 5); v6 transcripts already written become `refresh` items.

## 16. Unattended TPU dispatcher (built 2026-12-24)

Runs `transcript-asr` and, since 2026-12-31, `transcript-diarize` on Spot v5e without a person.

**Parts**

* `.github/workflows/tpu-dispatch.yml`: hourly, one concurrency group, authenticating by Workload
  Identity Federation. The dispatch Worker's cron fires it (`config/producer_triggers.yml`); GitHub's
  own schedule, which ran hours late here, is the fallback.
* `scripts/compute/tpu_dispatch.py`: one stateless tick. It deletes its VMs that are preempted, too
  old (24 h plus 2 h grace) or finished, and, if fewer than two are left and every gate passes, creates one Spot
  `v5litepod-1`, trying `us-east1-c`, `us-central1-a`, `us-west1-c` in order. It only touches VMs
  labelled `citypods-dispatch=auto`, never a hand-launched or diarization VM.
* `scripts/compute/tpu_vm_boot.sh`: the startup script. It installs the dispatching commit with
  `tpu_vm_setup.sh` and **deletes its own VM on every exit**. A failed boot leaves the end of its log
  in Cloud Logging (`citypods-tpu-boot`).
* `scripts/compute/tpu_vm_agent.py`: runs `gcp_tpu_app` again and again, each run with a fresh state
  directory, until a run claims nothing, the deadline is near, or something is wrong (two runs
  that complete nothing, or failed runs that continue through waits of 5, 10 and 20 minutes). A run refused its first claim for budget is retried three
  times, a minute apart, before the VM stops: the ledger write can also lose to another writer.
* `citypods/compute/tpu_runs.py`: the run log, `state/tpu_dispatch.json` on R2. One row per VM: zone,
  commit, created/started/ended, why it ended, and items claimed, completed and failed.
  `python -m scripts.compute.tpu_dispatch log` prints it.

**Gates** for creating a VM:

| Gate | Value |
|---|---|
| Kill switch | repository variable `TPU_DISPATCH_ENABLED` is `true` (finished VMs are reaped either way) |
| Class | `transcript-asr` listed under `compute_backends.gcp-tpu.tasks` |
| Date | before 2027-01-05 18:00 UTC; every VM stops by 23:00 UTC |
| Budget | the ledger plus the dispatcher VMs' overhead and what running VMs may still spend leave at least 30 min under `gcp-tpu`'s cap |
| Drained | 6 h since a VM found nothing to claim |
| Failures | three failed VMs in a row hold creation for 3 h and turn the workflow run red |

The ledger is charged per claim, by dispatcher and hand-launched VMs alike. The run log adds what
the dispatcher's VMs cost on top (install, state restore, idle and interrupted runs), and each VM's
deadline is set so it cannot outrun what is left. Losing the log loses that overhead; the ledger
still caps claims.

**Two VMs (2026-12-25).** Untranscribed recordings (about 16,000 h) and older-version transcripts
(about 20,500 h) together need about 290 VM-hours, more than the time left allows one VM. Claims are
leased and record commits merge, so two can run side by side. `gcp-tpu`'s cap is $160 (taken from
`gcp-batch`, which never ran). A new VM's deadline leaves room for what a running one may still spend.

**Zone order (2026-12-31).** A tick tries `DEFAULT_ZONES` in order, but zones that took a VM away in
the last 6 h go last. That day us-west4-a and us-south1-a each took a new VM back 8 to 10 minutes
after it was created, about when it starts to work, while us-east1-c had kept one for 22 h.

**No time-of-day window.** The design of 2026-12-23 started VMs at night and weekends. The measured
rate (§14.3) needs about 134 VM-hours for the backlog, so a VM has to run most of the time. Revisit
with the run log's preemptions per zone and hour.

**Cloud permissions** (project `citypods-decisions`):

* `citypods-tpu-dispatcher`: `roles/tpu.admin`, and `serviceAccountUser` on the worker account.
* `citypods-diarize-worker`: the custom role `citypodsTpuSelfDelete` (`tpu.nodes.delete`,
  `tpu.nodes.get`, `tpu.operations.get`). It is a project grant, so a worker VM can delete any TPU VM
  in the project.
* WIF provider `tpu-dispatch` in pool `citypods-github`, limited to this workflow on `main`. It does
  not map `attribute.repository_id`, which the decision-batch accounts trust.

**Stop it** by setting `TPU_DISPATCH_ENABLED` to anything else. A running VM finishes by itself; to
stop it now, delete `citypods-auto-v5e` with `gcp_tpu.py delete --name citypods-auto-v5e --zone ... --yes`.

**Live test, 2026-12-24** (ticks run from a laptop, VMs in `us-east1-c`):

| Check | Result |
|---|---|
| Startup script runs on a TPU VM | yes; working 4.6 min after creation |
| Two runs capped at 4 items | 8 claimed, 8 completed, 0 failed; 30 min in all |
| The VM deletes itself and ends its row | yes |
| VM deleted mid-run | next tick records it `lost`, creates nothing with the switch off |

Not tested: a real Spot preemption, and the workflow's Workload Identity login, which only works
from `main`. A killed VM's claims stay leased for up to 12 h before another run can take them, so
`max_inflight` is 500.

**Throughput (2026-12-25).** On real work the VMs ran about 85x end to end, against 310x on the
12-recording test. A batch on a small source ran at 209x; batches on `6540eef2dc2e` (539 MB, 4,167
meetings) at 85-103x, with each 5-record commit taking 80-127 s. The worker parsed that file for every
recording (5.5 s) and rewrote it (17 s). The TPU worker now keeps the records in memory and commits
every 32, and `episodes.json` is written compact (539 to 343 MB; 17 s to 3.6 s to serialize).

Splitting the source file is not a small change: every lane reads and writes it, and the merge that
protects one lane's work from another is per file. Most of its bytes are LLM tagging and judging
provenance (`judging` 28%, `llm_tag_candidates` 18%, then chapter tags and titles), so moving those
to a sidecar, or compressing the object (539 to 67 MB with gzip), are the next options.

**Batches of 128 (2026-12-26).** With the record fix, VMs ran about 223x within a batch and
150-160x end to end; reloading state and model between batches of 32 was about a fifth of the cycle.
Dispatcher VMs now claim 128 per run, and `max_inflight` is 1000 so preempted VMs' reservations cannot stall claims.

**One commit per run (2026-12-31).** Records were committed every 32 items. Items are ordered newest
first across cities, so each commit rewrote about 12 cities' files; one transcription VM sent about
90 GiB in 18 hours, billed by Google at $0.12/GiB, for about 1 KiB of changes per file. Records are
now committed once per 128-item run, until workers write small update files instead
([review/80](80-record-update-files-and-tpu-saturation.md)).

**A diarization VM (2026-12-31).** `tpu_dispatch.VM_CLASSES` lists two transcription VMs and one for
diarization (`citypods-auto-v5e-diarize`). Each tick offers transcription capacity and budget first, and
creates at most one VM per class. A drained queue or failing VMs hold only their own class. A run's
settled spending is noted in the run log during the run, so a preempted VM's hours are not counted
both there and in the ledger. Worker design: [review/80](80-record-update-files-and-tpu-saturation.md).

**After the campaign,** remove the workflow, the dispatcher account, the WIF provider and the role
(GH#3334).
