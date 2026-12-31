# review/67 — GCP credit-backed transcription + diarization backfill (Dec 2026–Jan 2027)

**Status: Superseded 2026-12-22 by the Google TPU worker
([review/72](72-tpu-whisper-spot-transcription-plan.md) §14–§15, GH#3334).** Do not follow §7 or run
`scripts/compute/gcp_batch.py submit`. The `gcp-batch` code and config stay in the tree until the
GH#3334 cutover removes them.

**Correction (2026-12-31):** earlier text here said no Cloud Batch job was ever submitted. That was
wrong. Job `citypods-asr-1218-1210` (Spot `g2-standard-4` with an L4, `us-east4`, submitted 2026-12-18)
ran one VM at a time until it ended `FAILED` on 2026-12-28: about 250 VM-hours, 87 of 100 tasks
succeeded. It was found in the GCP audit logs on 2026-12-30. The `gcp-batch` spend ledger did not show
it, so check `gcloud batch jobs list` and the VM audit logs, not only the ledger, before spending.

**Still in force, because later code and documents rely on them:** the production decode recipe and
its evidence (§5.9–§5.12), the stored-transcript audit and low-confidence flagging (§5.13–§5.14),
and the backlog-first-then-refresh policy (§7.6). The rest is the historical campaign design. It
was written as a time-boxed capacity campaign using the existing pull-worker, work-lease,
budget-ledger and diarization code paths, with a `CITYPODS_ASR_BATCH_SIZE` batching canary.

Related: H13/H14 (`citypods/compute/`), H17/H19 (`work_leases`, internal pull workers),
review/18 (work distribution), review/31 (R7 diarization), review/59 (Cloud Run L4 staging).

---

## 0. Bottom line

1. **Spend the credits on transcription only, and run it on GCE Spot L4 (`g2-standard-4`), not on
   Cloud Run on-demand.** At current list rates, Cloud Run L4 (4 vCPU/16 GiB) is **$1.0465/h**;
   GCE spot L4 in `us-east4` is **$0.3925/h** (about 2.7× cheaper). The workload is a pull worker
   that is already preemption-tolerant, so spot is a natural fit. **Cloud Batch with
   `provisioningModel: SPOT`** is the recommended runner because it handles VM lifecycle and task
   retries; a raw spot VM is the fallback if Batch GPU/spot provisioning is unavailable. The
   cheaper-looking T4 does not win **at the official us-central1/us-east4 spot rate**: the repo's
   own benchmark has it 1.63× slower and ~30% worse per audio-hour (§3.4). A cheaper-region T4
   (all-in ≤$0.245/h) is the one alternative worth a price check.
2. **Start with `us-east4`, then add `us-central1`.** The live project (`citypods-decisions`) has
   `NVIDIA_L4_GPUS = 1` and `PREEMPTIBLE_NVIDIA_L4_GPUS = 1` in **each** region (checked
   2026-12-06). That means one spot L4 per region, two GPUs total without a quota increase. A quota
   request for 2 in `us-east4` is worth filing, but the campaign must not depend on it.
3. **Do not offload diarization to GCP.** GitHub Actions standard runners are free for this public
   repository. The measured `sherpa-onnx` rate is **0.043 s per audio-second** per single-threaded
   worker (live 3.07 h meeting: 480.6 s, `ratio=0.043`), and production runs **4 workers** (review/31
   §A.4). One runner therefore clears **~1,100–2,000 audio-hours/day**; two shards clear
   **~2,200–4,000/day**. That is comparable to the transcription rate the credits can buy
   (~1,000–2,000 audio-hours/day). Offloading diarization to Cloud Run CPU would add ~$88–165;
   a `t2d-standard-8` Spot VM would be ~$24–44, but both are spend for work GitHub does for free. **Scale the GH diarization workflow to
2 shards instead.**
4. **Expected result with ~$250 of spot L4:** roughly **23,000 audio-hours** of transcription
   capacity (after ~15% operational overhead), versus a central backlog estimate of **~18,700
   audio-hours** across **11,075 claimable episodes**. That is enough to clear the claimable
   backlog with ~$45–50 of headroom in the central case (the high-duration edge, ~23.8k h, would
   just exhaust the $250), in about **10–11 days on two GPUs** (one per region) or **~21 days on one
   GPU**. The 1,501 episodes over 4 h — the part the CPU runner cannot process at all —
   cost only ~$97–110 of that.
5. **Cloud Run L4 is the fallback, not the primary.** Its already-qualified Delayed Jobs path is
   lower-ops, but at $0.9342/h even the delayed rate buys only ~**9,900 audio-hours** with $250 —
   roughly the long-meeting tail, not the whole backlog. Use it if spot quota/capacity or Cloud
   Batch GPU provisioning blocks the campaign.
6. **Two things must be true before any spend:** (a) the billing account is a **Paid** account, not
   a non-billable Free Trial account (GPUs are blocked and quota increases are unavailable on the
   Free Trial); the existing Cloud Run L4 canaries imply this is already true, but confirm it. (b)
   The campaign gets a hard **$250** cycle budget in the existing ledger plus a project budget
   alert; GCP budgets are alerts, not spend caps, so the worker's CAS ledger is the real stop.
7. **Batching is a canary, not a campaign dependency.** `citypods asr-bench --device cuda
   --batch-sizes 0,4,8` compares sequential and batched decoding on the same audio/reference;
   `CITYPODS_ASR_BATCH_SIZE` makes the same switch reach the GCP/Modal/Beam worker without new
   per-backend wiring. The default remains sequential. Enable it for the campaign only if the
   canary is WER-neutral and materially faster. **Measured 2026-12-06 against the best available
   independent reference (§5.8.3): it is not neutral — pooled WER 11.3% sequential vs 15.2%
   batched, worse in 2 of 3 meetings and better in 1. Keep sequential.** A repeat run and an
   independent CTC judge agree (§5.8.4): sequential out-fits batched in all 18 judged windows. The
   production sequential path has since moved to `condition_on_previous_text=False` (§5.9); that
   does not change the batching verdict. Fractional G4 is deferred: only `g4-standard-12`
   could plausibly break even, and only if the L4 run shows unused GPU headroom; the project
   currently has no G4 quota.

---

## 1. The problem and the clock

- Credits expire in early January 2027. Treat the usable window as **2026-12-08 → 2027-01-04**
  (~27 days), with a **stop-new-work** date of **2027-01-02** to leave time to drain in-flight
  tasks and reconcile.
- The backlog is deep and old: as of the 2026-12-05 `asr-worker-report`, **11,075 feed-visible,
  queued** `transcript-asr` items, **1,501 over 4.0 h**, **991 unknown duration**, max known
  **19.71 h**.
- The current lanes are structurally split:
  - **GitHub Actions CPU workers** transcribe ~0.6 h episodes in ~11 min each (measured
    2026-12-06 run: 72 completed across 9 transcribe processes in ~4.5 h; ~215 audio-hours/day).
    They refuse items over `asr_local_max_duration_hours = 4` — the 1,501 long items **cannot** be
    processed there.
  - **Modal/Beam** are configured with `prefer_min_duration_hours: 4`, so they only see the long
    tail (plus unknown-duration items) and are capped at $24/month each. They will not clear the
    9,574-item short/unknown backlog (8,583 ≤4 h + 991 unknown).
- A paid campaign is the only way to add enough GPU capacity inside the credit window. It is a
  deliberate, temporary exception to the project's `$0` compute posture, not a new default.

---

## 2. Measured baseline (2026-12-05/06)

### 2.1 Catalog and transcript backlog

From the live `ASR Worker Report` (run 47573426576, 2026-12-05) and review/58 §4:

| Metric | Value |
|---|---:|
| Retained catalog (2026-11-11) | 26,788 episodes |
| Episodes with audio | 25,627 |
| Episodes with a transcript | 12,986 |
| Waiting on ASR (2026-11-11) | 12,641 |
| Claimable `transcript-asr` now | **11,075** |
| — over 4.0 h | **1,501** |
| — known ≤ 4.0 h | 8,583 |
| — unknown duration | 991 |
| Max known duration | 19.71 h |
| Lease states (all recipes) | failed 3,383 · absent 2,873 · done 1,173 · queued 4,553 · leased 6 (sums to the 11,988 pending) |

The 3,383 `failed` leases are reported separately from the 11,075 claimable set; they are terminal
at the current recipe (decode errors, invalid word sidecars, exhausted retries, etc.), and adding
transcription capacity does not clear them. A campaign that
claims to "complete the backfill" must state its scope: **the 11,075 claimable items are in scope;
the failed population needs a separate sample-and-requeue triage** (§7.3).

### 2.2 Throughput and cost of the existing lanes

| Lane | Hardware | Measured / configured rate | Audio-hours per wall-hour | Notes |
|---|---|---|---:|---|
| GitHub Actions transcribe | 4 vCPU CPU, int8 | ~0.30 s/s (0.6 h in ~11 min) | ~20–30 across 9 processes | Free public-repo runners; 4 h ceiling; measured ~215 audio-h/day |
| Modal | L4, CUDA, int8, beam 5 | **0.023 s/s** configured | **43.5** | $24/month cap |
| Beam | RTX 4090 | **0.0175 s/s** configured | **57.1** | $24/month cap |
| R7 diarization, 1 worker | 4 vCPU CPU | **0.043 s/s** live (0.043–0.08 range) | 12.5–23 | `sherpa-onnx` + TitaNet-Small, 1 thread |
| R7 diarization, 4 workers | 4 vCPU CPU | 4 × above | **50–93** | production `speakers.workers: 4` |

The GitHub Actions number is worth stating plainly because it drives the whole plan: the CPU lane
is **~13× slower per stream** than one L4 and has a hard 4 h per-item ceiling. The paid campaign is
buying GPU-hours, not replacing the CPU lane.

### 2.3 Diarization capacity

The live R7 run (47567633561, 2026-12-05) processed a 11,069.4 s (3.07 h) meeting in 480.6 s with
`ratio=0.043`, peak RSS 3.2 GB. The workflow runs every 6 h with a 325-minute step cap, so a 5.5 h
run at 4 workers is **~275–512 audio-hours**, i.e. **~1,100–2,048 audio-hours/day per runner**.
The current workflow processes only the Denton pilot body; the wider catalog has ~12,986
transcripts, of which only the pilot has been diarized.

**Conclusion:** one GH diarization runner is roughly the throughput equivalent of one L4 spot
transcription GPU. To both keep up with the campaign and clear the pre-existing diarization
backlog, run **two** diarization shards, not one.

---

## 3. Cost model (verified rates, 2026-12-06)

### 3.1 Rates

| Option | All-in rate | Source |
|---|---:|---|
| Cloud Run L4, 4 vCPU / 16 GiB, regular | **$1.0465/h** | $0.0001867 GPU + 4×$0.000018 CPU + 16×$0.000002 RAM per second |
| Cloud Run L4, 4 vCPU / 16 GiB, **delayed** | **$0.9342/h** | CPU/RAM 30% lower; **GPU rate unchanged** |
| GCE `g2-standard-4` (1×L4, 4 vCPU, 16 GiB), on-demand `us-east4` | **$0.7045/h** + ~$0.007 disk | Compute Engine list price |
| GCE `g2-standard-4`, **Spot** `us-east4` | **$0.3925/h** + ~$0.007 disk | Spot list price; dynamic, can change daily |
| GCE `g2-standard-4`, **Spot** `us-central1` | **$0.4230/h** | Spot list price |
| Cloud Batch | **$0** service fee | You pay the underlying VMs at the rates above |
| Cloud Run CPU-only, 4 vCPU / 16 GiB | **$0.3744/h** | $0.000072 + $0.000032 per second |

### 3.2 The "deferred jobs" lever is smaller than it looks

Cloud Run Delayed Jobs discounts **CPU and memory by 30%** but leaves the **GPU rate unchanged**.
On the 4 vCPU/16 GiB L4 envelope the GPU is 64% of the bill, so the total discount is only
**10.7%** ($1.0465 → $0.9342). Delayed jobs also cap provisioning delay at 12 h and total runtime
at 12 h. The real cost lever is **spot**, which is ~62% below Cloud Run regular and ~44% below GCE
on-demand. **Use delayed execution only if the campaign runs on the Cloud Run fallback.**

### 3.3 Effective cost per audio-hour

Assume a **15% operational overhead** on top of the model rate for model load, state pull, audio
download/decode, artifact upload and queue gaps. Effective throughput is therefore
**43.5 × 0.85 ≈ 37 audio-hours per GPU-hour** (range 33–40).

| Option | $/GPU-hour | Effective audio-h/GPU-h | **$/audio-hour** | **Audio-hours for $250** | Share of 18.7k central backlog |
|---|---:|---:|---:|---:|---:|
| Cloud Run L4 regular | 1.0465 | 37 | **$0.0283** | **8,840** | 47% |
| Cloud Run L4 delayed | 0.9342 | 37 | **$0.0253** | **9,890** | 53% |
| GCE L4 on-demand | 0.7115 | 37 | **$0.0192** | **13,030** | 70% |
| **GCE L4 spot (us-east4)** | **0.3995** | 37 | **$0.0108** | **23,150** | **124%** |
| GCE L4 spot (us-central1) | 0.4300 | 37 | $0.0116 | 21,550 | 115% |
| GCE T4 spot (`n1-standard-4` + T4) | 0.317 | 22.7 | **$0.0140** | 17,900 | 96% |

Measured GCP Spot L4 on 2026-12-06 (H14d pair, us-central1, $0.4230/h all-in): **49.9× sequential /
85.5× batch-8** compute-only, i.e. **$0.00848 / $0.00495 per audio-hour** before overhead, or
$0.00998 / $0.00582 at the 15% overhead used above. The batch-8 figure is not usable for planning
until the WER gate in §5.8 passes; use **$0.00998** for now. The §6.2 totals stay on the more
conservative 37 audio-h/GPU-h planning basis.

T4 is not a win at the rates the campaign would use. The 2026-12-06 rerun on the fixed H14d pair
(same model and dependency image; §5.8) measured T4 at **529.2 GPU-s vs L4's 410.1** — 1.29× slower
sequential — and **275.3 vs 200.5 GPU-s** with batch-8, 1.37× slower. At the official us-central1
`n1-standard-4` + T4 spot rate (~$0.317/h all-in) that is 4.2% worse per audio-hour sequential and
10.9% worse with batch-8. T4 would need to cost ≤$0.304/h to break even; that combination is
$0.312/h before disk. This supersedes the earlier 1.63× T4 row in review/12.

T4 spot varies by region, though: third-party trackers list the GPU alone near $0.13–$0.18/h in
some US regions, and `n1-standard-2` is ~$0.05/h, so an all-in ≤$0.304/h is possible. If you find
that in a region with quota, T4 becomes cheaper than L4 and is worth a short canary. At the
us-central1/us-east4 rates this campaign uses, it is not. It also reaches NVIDIA end-of-support in
2027. Higher cards are analyzed in §3.4.

### 3.4 Is a bigger card cheaper per audio-hour?

The repo already has a same-corpus GPU comparison from H14d (review/12, 2026-07-08): one fixed
Denton pair, 4.398 h total, sequential, same model and dependency image. The measured GPU-seconds
and the implied ordering are:

| GPU | Same-corpus GPU-seconds | vs L4 | GCP spot shape | $/GPU-hour | Effective audio-h/h | GCP $/audio-hour |
|---|---:|---:|---|---:|---:|---:|
| RTX 4090 (Beam) | 238.907 | **1.31× faster** | not offered | — | — | — |
| L40S (Modal) | 247.712 | 1.27× faster | not offered | — | — | — |
| L4 (Modal) | 314.173 | 1.00 | `g2-standard-4` | 0.3995 | 37.0 | **$0.0108** |
| T4 (Modal) | 511.745 | 1.63× slower | `n1-standard-4` + T4 | 0.317 | 22.7 | $0.0140 |
| A100 40GB (Modal) | 383.513 | **0.82× (slower)** | `a2-highgpu-1g` | 2.204 | 30.3 | $0.0727 |
| RTX PRO 6000 | no measurement | unknown | `g4-standard-48` | 1.226–1.738 | needs 114–161 | break-even at 3.1–4.35× L4 |

L4 is us-east4 all-in; the other GCP shapes are us-central1 list and include their node's vCPU/RAM.
The same 15% overhead assumption is applied to every row. G4 Spot is **$1.226/h in
us-east1/us-west1** and **$1.738/h in us-central1** (third-party trackers; verify in the console).
The fractional shapes are smaller slices with a **higher full-GPU-equivalent rate**, not a cheaper
card. At official us-central1 Spot rates, `g4-standard-12` (1/4 RTX PRO 6000, 24 GB VRAM, 12 vCPU)
is **$0.4996/h** and `g4-standard-24` (1/2 GPU, 48 GB VRAM, 24 vCPU) is **$0.9992/h**; that is
**~$2.00/h per full GPU**, versus **$1.738/h** for `g4-standard-48`. The smaller
`g4-standard-6` (1/8 GPU) is ~$0.2498/h, also ~$2.00/h per full GPU. In `us-east1`/`us-west1`,
where the full G4 Spot rate is **$1.226/h**, fractional pricing needs console verification before
it can be compared. The extra vCPUs are useful for parallel diarization, but this campaign keeps
diarization on GitHub; they do not make fractional G4 cheaper for Whisper.

Fractional G4 Spot availability is **not established by machine-type existence**. Official docs
list fractional G4 only in `us-central1-b`; `gcloud compute machine-types describe` also resolves
the shapes in `us-east1-b`, `us-west1-b` and `us-east4-b`, but that is not a Spot capacity or quota
guarantee. The live project check on 2026-12-06 found **no G4/RTX PRO quota metric at all** in
`us-central1`, `us-east1`, `us-west1` or `us-east4` (only T4/L4/A100 entries), so a G4 quota grant
is a prerequisite. Treat a fractional arm as **deferred**: even with Spot capacity and quota, only
revisit `g4-standard-12` after the L4 canary shows low GPU utilization; do not block the L4
campaign on it.

**What the data says.** Faster-whisper large-v3-turbo is small (809M parameters, int8, ~1.3 GB
VRAM in this benchmark) and the decode is autoregressive, so throughput does not scale with GPU
price. The L40S is 27% faster than the L4 but costs 92% more per audio-hour at Modal's rates
($0.0305 vs $0.0159); the A100 40GB is *slower* than the L4 on this pair and costs 3.2× more per
audio-hour ($0.0508 vs $0.0159). The RTX 4090 is the one card that beats the L4 per dollar
(1.31× faster, $0.0104/audio-hour on Beam), because Beam's hourly rate is low — not because it is
a "higher tier". GCP does not offer the 4090 or L40S.

On GCP, the next cards above the L4 are the RTX PRO 6000 (`g4-standard-48`, **$1.226/h spot in
us-east1/us-west1**, $1.738 in us-central1) and the A100 (`a2-highgpu-1g`, $2.204/h spot). At the
cheaper G4 rate the RTX PRO would need **3.1× the L4's effective throughput** to match
$0.0108/audio-hour; at us-central1, 4.35×. The closest measured card (RTX 4090) is 1.31×, so even
the cheaper G4 price leaves a large gap. The A100 is already slower than the L4 on the only
same-corpus measurement we have. The H100 (`a3-highgpu-1g`, $6.588/h spot) would need ~16.5×.
None of these is plausible for this workload without changing the recipe. Batched inference is now
an opt-in canary (§7.1); it enters `asr_spec_hash` only when enabled, so existing sequential
artifacts remain reusable and the production default is unchanged.

**Verdict:** no full-G4 canary is needed to choose the L4 over the G4 or A100. The canary that
matters is an L4 canary to validate the GCP image and the 37 audio-h/GPU-hour assumption. The one
exception is T4 in a cheap region: if its all-in rate is ≤$0.245/h, a short T4 canary is worth
running because it would beat L4 per audio-hour. A fractional G4 speed test is **deferred**: only
`g4-standard-12` has a plausible break-even, because $0.4996/h versus L4's $0.3925/h needs
~**1.27× L4 throughput**; `g4-standard-24` would need ~2.55×. The A100 result (0.82× L4) says this
workload does not scale with GPU size, so a 1/4 slice is more likely L4-class than 1.27× faster.
Revisit only if (a) the L4 canary shows low GPU utilization that a smaller slice could exploit,
(b) a G4 quota grant appears, and (c) Spot capacity is available. The project currently has no G4
quota, so this is not part of the initial batching canary.

### 3.5 Quota is the binding constraint

Live check of `citypods-decisions` (`gcloud compute regions describe`, 2026-12-06):

| Quota metric | us-east4 | us-central1 |
|---|---:|---:|
| `NVIDIA_L4_GPUS` | 1 | 1 |
| `PREEMPTIBLE_NVIDIA_L4_GPUS` | 1 | 1 |
| `NVIDIA_T4_GPUS` / `PREEMPTIBLE_NVIDIA_T4_GPUS` | 1 / 1 | 1 / 1 |

Cloud Run L4 non-zonal quota is also **1** (review/59, and the existing Cloud Run L4 jobs are
`Ready` in `us-east4`). The regional quotas were necessary but not sufficient: `GPUS_ALL_REGIONS`
was **0**, and GPU VM creation was rejected until a Cloud Quota preference
(`citypods-canary-gpus-global-1`) was approved to **1** for this canary. Confirm the global metric,
not just the regional one, before a Batch job.

A separate 2026-12-06 check found **no G4/RTX PRO quota metric** in any of these regions, so
fractional G4 cannot launch until a quota request is granted. Consequences:

- Without a quota increase, the campaign can run **one spot L4 in `us-east4` plus one in
  `us-central1`** (separate regional quotas), for two concurrent GPUs.
- A single GPU 24/7 clears the central backlog in ~21 days; two GPUs in ~10.5 days. Both fit the
  window; two is safer against setup delays and preemption.
- Do **not** create a new GCP project to "get around" quota. A new project starts at 0 GPU quota,
  and a quota request there is a schedule risk. Use the existing `citypods-decisions` project
  (billing account open) with campaign labels and a project budget.

---

## 4. Options considered

| Option | Throughput per $ | Ops | Quota | Verdict |
|---|---|---|---|---|
| **A. Cloud Batch SPOT `g2-standard-4`** | **Best** (~23k audio-h/$250) | Medium: job template, driver install, retries | 1 spot L4/region | **Recommended primary** |
| B. Raw GCE Spot VM + systemd | Same as A | Higher: VM lifecycle, preemption recreation, startup script | 1 spot L4/region | Fallback if Batch GPU/spot cannot provision |
| C. Cloud Run L4 Delayed Jobs | ~9.9k audio-h/$250 | Lowest: existing pattern, no VM lifecycle | 1 non-zonal L4/region | Fallback / canary; partial clearance |
| D. GCE `t2d-standard-8` Spot for diarization | ~$0.0011–0.0020/audio-h | Low | CPU quota ample | Fallback only if GH sharding is blocked; GitHub is free |
| E. GCE T4 Spot | ~17.9k audio-h/$250 (30% worse than L4) | Medium | 1 T4/region | Fallback only if L4 spot is unavailable; EOL 2027 |
| F. Vertex AI custom batch prediction | N/A | High; no custom Whisper batch service | — | Rejected |
| G. GKE Autopilot + L4 | Similar VM cost + cluster fee | High | L4 quota | Rejected: needless complexity |
| H. GCE RTX PRO 6000 (G4) | At $1.23/h (us-east1/us-west1), needs 3.1× L4; at $1.74/h, 4.35×; fractional `g4-standard-12` needs ~1.27× L4 | High: new image/driver, 48-vCPU node | G4 quota would need a request | Full G4 rejected on price; fractional work deferred (no quota, poor GPU scaling) |

**Why Cloud Batch over a raw spot VM:** the pull worker is already a self-contained claim loop.
Batch gives one task per GPU, automatic VM provisioning, a retry count, and automatic shutdown
when the task exits. A raw VM needs a supervisor to recreate it after preemption; that is avoidable
work. **Why not Cloud Run as primary:** 2.7× the rate for the same GPU, and its 1-GPU quota does not
change the wall-clock advantage of spot.

---

## 5. Recommended design

### 5.1 Topology

```
Cloud Batch job (region us-east4, then us-central1)
  task group, count = 1 per region, 1 GPU per task
  machine: g2-standard-4 (1× L4, 4 vCPU, 16 GiB), provisioningModel: SPOT
  container: citypods ASR transcribe image (same model/deps as Modal)
  command: python -m citypods.compute.run_gcp_task
       │
       ▼
  ExternalTranscribeWorker.run_worker(backend="gcp-batch")
       │  claims work-leases/<source>/<uid>.json via R2 CAS
       │  reserves dollars in state/compute_budget.json (R2 CAS)
       │  downloads hosted audio from B2/R2, transcribes with faster-whisper
       │  uploads content-addressed VTT + words.json, merges the owned transcript block
       ▼
  existing B2/R2 state — no new storage backend, no new artifact schema
```

- **One task per GPU.** Do not run multiple tasks on one GPU: Cloud Run/Batch quota is per GPU, and
  one faster-whisper process already uses the L4 well at int8/beam 5.
- **Task length 8–12 h** (Cloud Batch allows far longer; 12 h is a good cost/restart balance).
  `CITYPODS_WORKER_MAX_CLAIMS=64` is a reasonable ceiling for long items; the task exits when it
  runs out of claims or hits the ceiling. Batch starts another task if work remains.
- **No static sharding.** The Stage-2 lease ledger already gives competitive claims; multiple tasks
  in different regions are safe by construction. `ordered_candidates` rotates each owner's scan
  start so two tasks do not walk the same head of the queue.

### 5.2 Container and worker (no core rewrite)

Reuse the exact inference closure the Modal worker already proves:

- Base: `nvidia/cuda:12.3.2-cudnn9-runtime-ubuntu22.04@sha256:fa44…` (digest-pinned, same as
  `scripts/compute/modal_app.py`).
- Install: `pip install '.[storage,asr-transcribe]' -c constraints/asr.txt` — **no torch, no
  stable-ts**. This is the same dependency set the runner and Modal use.
- Bake the pinned model via `citypods.asr.HF_PREFERRED` + `HF_PREFERRED_REVISION` into
  `/opt/models/faster-whisper-large-v3-turbo`, set `ASR_MODEL_PATH` to that directory. No cold-start
  download.
- Copy `citypods/` and `config/` into the image (the Modal image does both; the worker needs
  `config/site_config.yml` and every `config/cities/*.yml`).
- New thin entrypoint `citypods/compute/run_gcp_task.py` (or `workers/gcp-asr/task.py`) that calls
  `run_worker(backend="gcp-batch", site_config_path="/opt/citypods/config/site_config.yml",
  config_dir="/opt/citypods/config")` and prints the JSON summary.
- Secrets: B2/R2/HF via **Secret Manager** (Batch `secretVariables` if available, otherwise a
  startup fetch with the task service account). Never bake credentials into the image. The task
  service account needs only Secret Manager accessor plus whatever Batch needs to run; all data
  I/O is S3-compatible over the public internet.
- Build once, pin the image digest in the Batch job template, and record it in the campaign log
  (same reproducibility posture as review/22).

**Core code impact: none required for the ASR path.** `run_worker` accepts any backend string;
`backend_policy` reads `defaults.compute_backends.<backend>`; the budget and lease ledgers are
generic. The new pieces are the Dockerfile, the entrypoint, the Batch job template, one config
block, and (optionally) adding `gcp-batch` to `scripts/compute/report_workers.py` so the daily
report prints its budget. That report change is small but not required to run the campaign.

### 5.3 Two-phase work selection (long-first, then short)

The current Modal/Beam `prefer_min_duration_hours: 4` is a **filter** in
`ExternalTranscribeWorker._base_candidates`: items with `duration_hours < 4` are excluded, while
unknown-duration items (`duration_hours <= 0`) pass. That is exactly what the first phase wants,
because the 1,501 long items cannot run on the CPU lane. Do not carry that filter into phase 2 or
the 9,574 short/unknown items will be left to the ~215 audio-hours/day CPU lane.

| Phase | Worker env | Target | Why |
|---|---|---|---|
| 1 (first ~7–10 days) | `CITYPODS_WORKER_PREFER_MIN_DURATION_HOURS=4` | 1,501 >4 h + 991 unknown | Structurally blocked on GH; highest value per item |
| 2 (remainder) | `CITYPODS_WORKER_PREFER_MIN_DURATION_HOURS=0` | 8,583 known ≤4 h | Clear the short tail; GH continues in parallel |

The `backlog_priority` config already floats `long_first: 4` to the front, so phase 1 also aligns
with the catalog-wide order. No config change is needed for ordering.

### 5.4 Budget and stop-loss

Add one config block under `defaults.compute_backends`:

```yaml
gcp-batch:
  hardware:
    gpu_type: L4
  budget:
    monthly_dollars: 250.0        # campaign total; not a recurring monthly budget
    reserve_dollars: 10.0         # keep a $10 reconciliation buffer
    campaign: gcp-credit-2026-12  # lifetime cap; the ledger never rolls over
    estimated_dollars_per_runtime_second: 0.000111   # $0.3995/h spot, all-in
    unit_label: dollar
  dispatch:
    max_inflight: 100             # open reservations; they settle when a run ends, so not "VMs"
    min_claims_per_run: 1
    max_claims_per_run: 32        # phase 1; use 64 for the short-item phase
    preferred_days: all
  tasks:
    transcript-asr:
      prefer_min_duration_hours: 4
      fresh_within_days: 7
      estimated_runtime_seconds_per_audio_second: 0.023
      min_runtime_seconds: 240
```

How the guard works: `ExternalTranscribeWorker._run_claim_loop` calls `reserve_if_available` before
each claim, using the R2 CAS ledger (`state/compute_budget.json`). `spendable_dollars` is
`monthly_dollars - reserve_dollars`; `max_inflight` is enforced atomically. A second task in another
region sees the first task's reservations, so the two cannot jointly exceed $240. **`campaign` is
what makes $250 a hard total** (implemented 2026-12): without it the ledger is a recurring monthly
budget and a December–January run could spend it twice. The cap is enforced only on CAS-capable
storage (R2), and reservations are estimates settled afterwards, which is what the $10 reserve
absorbs.

Add a **GCP project budget alert** at $150/$225/$250 for visibility, but do not treat it as a hard
stop. The hard stop is the ledger. Also add a one-line kill switch: delete/pause the Batch job and
`gcloud compute instances list --filter="labels.campaign=asr-backfill-2026-12"` to confirm no VM
remains. Content-addressed artifacts make a mid-claim kill safe.

**Stop-loss:** after the first 20 completed long items, compare measured GPU-seconds/audio-second
and all-in cost against the $0.0108/audio-hour model. If the measured rate is >1.4× worse, stop and
re-plan before spending more. The canary (§7.1) is the cheap place to discover this.

### 5.5 Spot preemption and lease safety

- Set `CITYPODS_WORKER_LEASE_TTL_SECONDS=3600` (1 h), not the worker default 72,000 s (20 h).
  Renewal runs every `max(60, min(300, ttl/3))` seconds, so a 1 h lease is renewed every 5 min;
  a preempted task's claim becomes reclaimable within an hour instead of blocking for 20 h.
- Batch `maxRetryCount: 3`. A retried task re-pulls state and re-claims; the killed item's lease
  either expired or is abandoned by the retry. Content-addressing means a completed-but-unrecorded
  item is adopted, not re-transcribed.
- A preemption between artifact upload and record push is the known, already-handled case
  (`adopt_terminal`, batch flush). No new recovery path is needed.
- Keep 1 h TTL even for 19.7 h meetings: GPU transcription of 19.7 h audio is ~27 min at 0.023, so
  the item finishes well inside one TTL. Diarization is not on this path.

### 5.6 Diarization: keep it on GitHub, scale to two shards

**Do not port it.** The economics are decisive: public-repo standard runners are free; Cloud Run CPU
would cost ~$88–165 for the same ~22,000 audio-hours, and the diarization model is already tuned for
4 single-threaded processes on a 4-vCPU runner. The only reason to move it would be a GitHub
concurrency/limit problem, which does not exist for a public repo.

What the campaign needs:

1. **Scope:** today `speakers.pilot_bodies` contains only `denton-tx` / `City Council`, and
   `pilot_selected()` deliberately treats an empty list as "none". There are **two separate gates**:
   `NativeDiarizeStage._collect_candidates` / `_mark_stage_complete` decide whether the expensive
   diarization runs at all; `SpeakerIdentityStage` and the naming projection decide whether the
   resulting turns become membership/naming evidence and review candidates. A global
   `allow_all_cities: true` opens **both**, because every one of those call sites uses
   `pilot_selected`.

   The campaign only needs the first. Add a campaign-only predicate (for example
   `speakers.campaign_all_bodies: true`) read by `NativeDiarizeStage` in **both** places — candidate
   collection and completion marking — while `SpeakerIdentityStage` and the naming projection keep
   calling `pilot_selected` (Denton only). That produces catalog-wide `speakers` artifacts
   (`ep.speakers_key` + the private `*.speakers.json` turns/embeddings) with **zero new naming
   projections, review candidates, or public names**. Artifact-only is the point: no `speaker_id`,
   no feed/page change, no auto-apply. If the switch is wired only into candidate collection,
   completed non-pilot runs never get a completion marker and are reprocessed every run; both call
   sites matter. A named switch is easier to audit and revert than a generated list of every
   city/body.
2. **Two shards:** add `CITYPODS_DIARIZE_SHARD` / `COUNT` and filter candidate sources with the
   existing `records.shard_assignment(source_keys, N)` mapping (`[source_key] == K`) in
   `NativeDiarizeStage`'s candidate collection. Change `r7-diarization.yml` to a 2-entry matrix for the diarize step, keep the
   `speaker-identity` projection as a single serialized job after both shards, and move the
   whole-run `concurrency` group off the diarize shards (the registry/evaluation writes are what
   must be serial, not the independent diarize work). If touching the stage is undesirable, a
   config-only interim is two workflow dispatches over disjoint city groups, but the shard filter
   is the cleaner, repeatable version.
3. **Capacity:** 2 shards × 4 workers = 8 workers. At 0.043–0.08 s/s that is **2,200–4,000
   audio-hours/day**. The pre-existing diarization backlog is ~12,986 transcripts (≈22,000
   audio-hours at 1.7 h average); two shards clear it in **~6–10 days** while absorbing the
   ~1,000–2,000 audio-hours/day the ASR campaign adds. One shard is marginal: it roughly matches
   the ASR addition rate and would leave the old backlog to drain after the credits expire.
4. **Do not raise `weekly_review_limit`** (8). The campaign will create many shadow artifacts and
   chair references; review packaging should stay sampled. The artifacts, not the review volume,
   are the deliverable.

If GitHub sharding is blocked for an unrelated reason, the better fallback is GCE
`t2d-standard-8` Spot (8 physical AMD Milan cores, ~$0.20/h) running 8 single-thread workers; at
the measured 0.043 s/s per worker that is ~100–186 audio-h/h and **~$24–44** for the full
22,000-hour backlog. Cloud Run CPU (4 vCPU, ~$0.37/h, ~$90) is the higher-cost alternative.
GitHub remains free and is the plan.

### 5.7 What deliberately does not change

- **No `ASR_PIPELINE_VERSION` bump.** This is capacity, not a recipe change. Existing
  content-addressed artifacts remain valid; nothing is invalidated or reprocessed.
- **No change to the default decoding recipe.** `int8` + beam 5 stays the production path.
  Batching is opt-in via `CITYPODS_ASR_BATCH_SIZE` (default `0`); a positive value uses
  `BatchedInferencePipeline` and enters `asr_spec_hash` only when enabled. The canary is evidence
  gathering, not a campaign default; promoting batching is a separate decision.
- **No new artifact schema, object key, or state migration.** The worker writes exactly what the
  Modal/Beam workers write.
- **No change to Modal/Beam schedules, budgets or images.** They keep running their free tiers.
- **No change to naming policy or public speaker output.** R7 remains fail-closed.
- **No change to the `$0` steady-state posture.** The `gcp-batch` block is campaign-scoped and is
  removed (or set to `monthly_dollars: 0`) when the campaign ends.

### 5.8 Measured canary: GCP Spot L4 batch sweep and WER

The fixed H14d pair (`source_key=3b7588310856`, UIDs `7eb301427fceaa6d` +
`7e4cce5064c7fef8`, **4.398 audio-hours**) ran twice on the pinned `large-v3-turbo` recipe: first
on Modal's preemptible GPU pool for the L4/T4 throughput cross-check, then on an actual GCP Spot
L4 VM for the campaign-shaped run, including the batch sweep and the WER gate.

#### 5.8.1 Modal preemptible cross-check

GPU-seconds come from the worker's own telemetry; the dollar figures apply the GCP Spot rates
used in §3.3 (L4 $0.3925/h, T4 $0.317/h) to the measured GPU-hours. This run did **not** measure
WER.

| GPU | Decode path | GPU-s | Realtime | Peak VRAM | $ / audio-hour |
|---|---|---:|---:|---:|---:|
| L4 | sequential | 410.137 | 38.6× | 1.40 GB | $0.01017 |
| L4 | batch-8 | **200.456** | **79.0×** | 1.46 GB | **$0.00497** |
| T4 | sequential | 529.162 | 29.9× | 1.30 GB | $0.01059 |
| T4 | batch-8 | 275.343 | 57.5× | 1.37 GB | $0.00551 |

- **T4 does not break even.** T4's Spot rate is 0.808× L4, so it must run at ≥0.808× L4 throughput
  (no more than 1.238× L4 time). It measured 1.290× L4 time sequential and 1.374× batch-8, making
  it **4.2% more expensive** per audio-hour sequential and **10.9% more expensive** with batch-8.
  The smaller card gains slightly less from batching on this workload. Do not substitute T4 for L4
  in the campaign.

#### 5.8.2 Actual GCP Spot L4

Run 2026-12-06 in `us-central1-c` on one Spot `g2-standard-4`: 100 GB persistent disk, image
family `common-cu129-ubuntu-2204-nvidia-580`, driver `580.178.04`, CUDA 13.0, L4 with 23,034 MiB.
The VM used a user-local Python 3.12 venv and the pinned local model (no system packages). The two
Swagit MP4s were extracted locally and staged in GCS; the VM's service account read them with its
metadata token, and the model/audio/results all lived on the persistent disk. Model load was 3.9 s
and is excluded from the runtimes below. Decode was `int8`, beam 5, identical to production.

The rate is the live Cloud Billing Catalog composition for us-central1, not a third-party
estimate: L4 **$0.3352/h** + 4 G2 cores **$0.0598/h** + 16 GB RAM **$0.0280/h** =
**$0.4230/h** Spot. Dollar figures below apply that rate to measured GPU-seconds only.

| Batch | Pooled GPU-s | Speedup | Realtime | Peak VRAM | WER vs seq (prod norm) | WER after fillers | $ / audio-hour |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 (sequential) | 317.279 | 1.00× | 49.9× | 1,492 MB | 0.00% | 0.00% | $0.00848 |
| 2 | 220.245 | 1.44× | 71.9× | 1,588 MB | 9.27% | 7.29% | $0.00588 |
| 4 | 193.115 | 1.64× | 82.0× | 1,876 MB | 9.16% | 7.18% | $0.00516 |
| **8** | **185.280** | **1.71×** | **85.5×** | **2,452 MB** | **9.16%** | **7.18%** | **$0.00495** |
| 16 | 182.693 | 1.74× | 86.7× | 3,636 MB | 9.16% | 7.18% | $0.00488 |
| 32 | 182.852 | 1.74× | 86.6× | 6,004 MB | 9.16% | 7.18% | $0.00488 |

- **Batch 8 is the practical optimum on this stack.** It is 1.71× sequential and within 1.5% of
  batch 16/32, while using 2.5× less VRAM than batch 32. Batch 4 is 4% slower than batch 8; batch
  2 is 19% slower. Batch 16 and 32 produced byte-identical text; batch 8 matched their normalized
  WER and word count (one punctuation difference in the first meeting). Larger batches add VRAM,
  not quality or meaningful speed. This differs from a published L4 E2E benchmark where batch 4 peaked
  (40.4× vs 36.7× at batch 8) because that run used a different fp16/transformers stack; on this
  faster-whisper `int8` stack the plateau is at 8. **If the WER gate passes, use 8.**
- **The WER gate fails as measured.** Batch-8 differs from sequential by **9.16% production-
  normalized WER** pooled (7.89% / 10.73% per meeting; lowercase, punctuation-stripped, matching
  `wer_cer`), and still **7.18%** after removing `um`/`uh`-type fillers. It emits 37,763 words vs
  40,372 sequential — **6.5% fewer** — mostly deletions. Because batch 8/16/32 land on the same
  normalized WER and word count, this is the whole batched pipeline (VAD, fixed chunking,
  `without_timestamps=True`, no cross-chunk
  conditioning), not the batch size. Sequential is not a gold reference, so the direction of the
  error is unknown; but 9.16% divergence cannot be called neutral. **Do not promote batching on
  this evidence.** Run `citypods asr-bench --batch-sizes 0,8` on a gold-bearing sample before
  changing the default; if that is also non-neutral, keep sequential even though it costs 1.7×
  more per audio-hour. **Run 2026-12-06 — no human gold was reachable, so it was scored against
  the city's vendor transcript instead (§5.8.3): also non-neutral, and worse pooled. Sequential
  stays.**
- **Spot capacity, not price, is the operational risk.** A first Spot VM in `us-central1-a` was
  preempted **67 s after boot**; it stopped with the disk preserved. The current VM completed the
  full sweep, but a manual stop/start in `us-central1-c` then failed with **`STOCKOUT`**. The disk
  did survive: booting it on a temporary `e2-micro` showed all 12 result rows, the 1.6 GB model and
  both audio files intact. GPU-workload resume was therefore **not** verified; a campaign needs a
  second region or a retryable, checkpointed dispatch, not an assumption that a stopped Spot VM
  can restart where it stopped. Content-addressed artifacts make a re-run safe, but they do not
  create capacity.
- **Cost and storage scope.** Compute-only Spot cost is $0.00848/audio-hour sequential and
  $0.00495 batch-8; applying the 15% operational overhead used in §3.3 gives **$0.00998** and
  **$0.00582**. Actual VM uptime for the sweep was 44 min 9 s (~$0.31 at $0.4230/h) plus the 100 GB
  disk; the failed 67 s VM added ~$0.01. GCS read and persistent-disk storage were exercised. The
  production R2/B2 claim-lease path was **not** exercised: no campaign storage credentials were
  available in the GCP project, so that remains a pre-campaign check.

---

#### 5.8.3 Independent-reference WER on a vendor-transcribed sample

**There is no gold-bearing sample.** H15's human gold (`gold_text`, reviewer-typed or
`both_correct` segments) lives only in the production state rollups, which need campaign storage
credentials this host does not have, and no gold transcript for the fixed pair exists in the repo.
The fixed pair is not usable for a reference check either: Swagit's `/videos/{id}/transcript`
returns **204** for both Denton UIDs, so there is no city transcript to score against.

The best available reference is therefore the **city's own vendor transcript**: Austin Swagit
publishes a per-video `text/plain` voice-to-text transcript, explicitly *"not edited for errors
or omissions"*. It is independent of our model and identical for every row, so it measures
whether batching drifts *away* from an outside transcript — which is the question the gold gate
would answer. It is not truth: both systems are machine output, so these are relative numbers,
not absolute accuracy.

Method: `citypods asr-bench --models large-v3-turbo --device cuda --batch-sizes 0,4,8` with a new
`--reference-file` (these pages 403 from GCP egress, so the transcript was fetched locally, the
disclaimer line and `[HH:MM:SS]`/chapter anchors stripped, and the cleaned text scored). Audio was
Swagit's presigned S3 MP4, which GCP *can* reach, so no re-hosting was needed. One Spot L4
(`g2-standard-4`, `us-central1-a`, driver 580.178.04), pinned `av==18.1.0` / `ctranslate2==4.8.1`
/ `faster-whisper==1.2.1`, `int8`, beam 5. `Cov` is hypothesis words / reference words; `TS` is
the share of audio covered by timed cues.

| Meeting (Austin council) | Dur | Ref words | Batch | WER | Words | Cov | TS | Speed |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 406070 | 70 min | 10,453 | 0 | **10.3%** | 10,014 | 96% | 85% | 44.3× |
| 406070 | 70 min | 10,453 | 4 | 18.7% | 9,403 | 90% | 89% | 85.9× |
| 406070 | 70 min | 10,453 | 8 | 18.7% | 9,403 | 90% | 89% | 90.8× |
| 410371 | 35 min | 4,896 | 0 | **10.1%** | 4,771 | 97% | 77% | 40.2× |
| 410371 | 35 min | 4,896 | 4 | 13.6% | 4,482 | 92% | 94% | 86.4× |
| 410371 | 35 min | 4,896 | 8 | 13.6% | 4,482 | 92% | 94% | 89.9× |
| 411393 | 30 min | 4,114 | 0 | 15.1% | 3,728 | 91% | 76% | 39.1× |
| 411393 | 30 min | 4,114 | 4 | **8.4%** | 3,899 | 95% | 89% | 89.7× |
| 411393 | 30 min | 4,114 | 8 | **8.4%** | 3,899 | 95% | 89% | 92.4× |

- **Batching is not reference-neutral, and the sign is not stable.** It is 8.4 points *worse* on
the 70-minute meeting, 3.5 worse on the 35-minute one, and 6.7 *better* on the 30-minute one.
Weighted by reference length the pooled rate is **11.3% sequential vs 15.2% batched** (batch 4
   and 8 reported identical WER and word counts; a repeat run reproduced the batched rows exactly
   and moved sequential by up to 6 points, §5.8.4). The earlier fixed-pair divergence (9.16% vs sequential) was therefore
   real drift, not measured against a trustworthy anchor, and on this reference the drift is more
   often toward error than away from it.
- **Batching loses words.** Pooled word coverage is **95.1% sequential vs 91.4% batched** — 729
  fewer words across 19,463 reference words — matching the fixed pair's 6.5% word shortfall. The 30-minute
  meeting is the exception (+171 words), which is why one meeting is not enough to certify it.
- **Timestamp coverage moves the other way.** `TS` rises from 76–85% sequential to 89–94% batched,
  because the batched VAD path derives cue times from word timings instead of segment ends. Better
  cue span, worse words: a transcript that times more of the meeting but says less of it.
- **Speedup is larger than the fixed pair's.** 2.0–2.4× sequential here (90× vs 40–44× realtime)
  versus 1.71× on Denton, consistent with VAD skipping silence in these shorter meetings; peak
  VRAM was 2,452 MB at batch 8, 1,876 MB at batch 4, 1,186 MB sequential.
- **Verdict: hold.** WER swings of 3.5–8.4 points either way cannot be called neutral, and the
  pooled direction is worse. Sequential stays the default even at ~2.1× the compute cost per
  audio-hour; batch 8 remains the setting to revisit only if a genuine human-gold check on
  campaign-shaped meetings passes.

#### 5.8.4 Repeat run and the independent CTC judge

Human gold still does not exist (0 gold samples in the production rollups; the H15 review queue
had no open issues to recover), so the vendor reference above is the only outside anchor. Two
follow-ups ran on 2026-12-06: a **repeat** of the same three-meeting sweep, and a
**model-independent** check that does not use any text reference at all.

**Repeat sweep** (fresh Spot L4, `us-central1-b`, same pins): pooled WER 10.2% sequential vs
15.2% batched. The batched rows were byte-identical to the first run (same words word-for-word:
9,403 / 4,482 / 3,899 and the same WER), while sequential moved 10.3→11.2, 10.1→9.0 and
15.1→9.1. `int8` beam-5 decoding on the GPU is **not bit-reproducible** run to run; the batched
path is, because it decodes fixed chunks with no cross-chunk conditioning. A single sequential
number therefore carries roughly ±1 point of run-to-run noise on a 30–70 min meeting (6 points on
the 30-minute one), which is another reason not to read the per-meeting WER differences as
signal — the pooled direction is stable, the individual rows are not.

**CTC judge (H15 L2, `citypods/ctc_align.py`).** For six fixed 30 s windows per meeting, the cue
text each config produced was force-aligned against the same audio with the wav2vec2 MMS_FA
aligner — a different model family from Whisper, so it is not scoring our output against itself
and needs no transcript reference. `mean_score` is the mean per-word alignment confidence, i.e.
how well the audio actually supports the words emitted.

| Meeting | Batch | Windows | Mean score | Mean words/window |
|---|---:|---:|---:|---:|
| 406070 | 0 | 6 | **0.721** | 73.8 |
| 406070 | 4 / 8 | 6 | 0.415 | 79.2 |
| 410371 | 0 | 6 | **0.745** | 76.2 |
| 410371 | 4 / 8 | 6 | 0.409 | 67.2 |
| 411393 | 0 | 6 | **0.671** | 65.0 |
| 411393 | 4 / 8 | 6 | 0.323 | 64.7 |

- Sequential wins **all 18 windows** (mean 0.712 vs 0.382). This is the strongest evidence so far:
  it is independent of both the vendor transcript and of Whisper, and it does not depend on the
  batched path's word shortfall — on the 70-minute meeting the batched text had *more* words per
  window (79.2 vs 73.8) and still fit the audio worse.
- Windows are selected by **cue start** inside the window, not cue overlap. Batched cues are
  longer (VAD-merged), so an overlap rule would pull extra text into the batched rows' windows and
  depress their score for a reason unrelated to word accuracy; an early run with the overlap rule
  showed exactly that artifact (142 vs 82 words per 30 s window) and was discarded.
- **Alignment coverage was 1.000 in every cell.** Forced alignment places every word it is given,
  so coverage only shows that no window text was dropped, not that the words are right; the
  discriminator is the confidence score, not the coverage.
- **Verdict unchanged: hold.** Three independent signals (fixed-pair divergence, vendor-reference
  WER, CTC fit) all say the batched pipeline emits text the audio supports worse. Sequential stays
  the campaign default; batch 8 stays opt-in and is worth revisiting only if a human-gold gate on
  campaign-shaped meetings passes.

**Gold seeding, same day.** The other half of the plan was to put a sample in front of a human:
`asr-quality-eval.yml` dispatched with `sample_limit=10`, then `asr-quality-review.yml` to publish
the batch. Two long-standing defects surfaced, neither caused by this work:

- **The evaluator does not fit inside its own budget.** Seven of the ten requested samples died on
  `_SampleDeadline: sample exceeded 600-second evaluation budget`, and the step then hit its
  100-minute cap. The 2026-11-30 scheduled run logged the **identical seven** timeouts, so this is
  chronic: roughly **one sample per run** gets far enough to be reviewed.
- **CI's L2 judge has never actually run.** The one sample that did complete logged `[h15] L2
  ctc_fit unavailable … RuntimeError: Couldn't find appropriate backend to handle uri` — torchaudio
  on the runner has no MP4 decoder, so `ctc_fit` cannot open the clip. The error is caught and
  logged, so the job still reports success and the L2 column has been silently empty. The numbers
  in this section were produced out-of-CI against a PyAV-decoded 16 kHz WAV for exactly that reason.
- **What got seeded:** the review job published that single sample — issue **#3034**
  (`H15 sample 0d1a14d77686`, Urban Transportation, 2–32 s window) under parent **#3035**. Ticking
  **Both fully correct**, or **Neither usable** plus an edited correction, is what turns it into
  `gold_text`. Agent-side work cannot produce human gold; only a maintainer's tick on #3034 can.

#### 5.8.5 Batch shape: clip-window generation and source round-robin

The seeding attempt above exposed two defects in the **sampler**, not in the ASR comparison, and
both had to be fixed before a batch worth reviewing could exist.

**Diagnosis.** (a) The evaluator only ever *scores* a 30 s window — `clip_start`/`clip_end` — but
candidate generation aligned (`align_known_text`) or transcribed the **whole episode**. A 30-minute
meeting therefore cost minutes of CPU to judge 30 seconds, and seven of ten samples exceeded the
600 s per-sample budget before they could produce any evidence. That directly contradicts the cost
model this plan already relied on for the L2 judge ("CPU-only forced-alignment of a ≤30 s clip is
cheap enough") — the work was being done at 60× the scale of the judgement. (b) A failed sample
never enters the rollups ledger, so `build_sample_manifest` re-selected the same newest episodes on
every run: the 2026-11-30 scheduled run logged the **identical seven** timeouts as the 2026-12-06
manual one. (c) The sampler took the newest `limit` samples outright, and Austin publishes several
boards a day, so a batch drawn that way was mostly one city's meetings even when it did fit.

**Fix, part 1 — one clip window per sample.** `_plan_sample_window` widens the sample's window to
whole provider sections (no section squeezed or dropped at an edge), `_clip_audio_window` cuts it
out of the downloaded audio with a single ffmpeg input seek, and both candidates are generated from
that `clip.wav`: provider alignment gets the window's sections shifted to clip-relative time, and
the challenger transcribes the same clip. Each candidate carries its `time_offset`, so candidate
units map back onto the served timeline and the review page, `_clip_units` and the L2 judge all
keep speaking in absolute episode seconds. A window overlapping no provider section falls back to
whole-episode generation rather than scoring an empty clip.

**Fix, part 2 — source round-robin.** `build_sample_manifest` still sorts newest-first and still
skips `sample_id`s that already carry rollup evidence, but now takes a recent tail
`limit × _SAMPLE_SOURCE_WINDOW` (4) wide and round-robins by `source_key` across it, so one busy
feed cannot fill a batch.

Nothing else changed: compute type, model, beam, `review_batch_size` and the batching config knob
stay as they were, and `ASR_PIPELINE_VERSION` is untouched (this is review tooling, not a
production recipe).

**What the fixed sampler produced (2026-12-07).** A 14-sample dispatch from the same catalog now
draws from **14 different feeds** — nine Austin boards and commissions, Dallas's 2017 bond town
halls, the Denton agenda committee, Addison's board of zoning adjustment, Waco's plan commission
and Travis County Commissioners Court — instead of fourteen Austin meetings:

- **13 of 14 evaluated; one error.** Travis County failed with `_SampleDeadline`: its provider SRT
  has 5,708 cues but **none overlapping** the sampled window, because the clip landed in a gap in
  the city's transcript. That is the one remaining whole-episode fallback (`_plan_sample_window`
  returns `(None, None)`), and the 600 s deadline caught it. Every other sample completed.
- **13 publishable issues, all genuine close calls.** All 13 evaluated samples came out
  `needs_review` (`auto_outcome: tie`; `text_agreement` 0.794–0.974, `|auto_margin|` 0.034–0.173),
  so all 13 published as **#3038–#3050** under parent **#3051** — with a playable review page each
  (e.g. `…/transcript-eval/fe4d235eef5a/33c014c8a26fe070/767df08dd980/index.html`).
- **The L2 judge ran in 8 of 13 samples with zero failures.** The same CTC judge that has never
  run in CI (`Couldn't find appropriate backend to handle uri`) now scores `clip.wav` — 16 kHz PCM —
  instead of the episode's MP4, so the torchaudio backend problem disappears as a side effect of
  clip-window generation. Eight is `l2_sample_limit`; the other five are L1-only by design.
- **Cost:** roughly 8 minutes per sample on this laptop's CPU, against a 600 s per-sample budget.
  The remaining cost is the ~300 s window itself: Swagit's TXT markers are coarse (~5-minute
  sections), and widening a 30 s clip to whole sections is what keeps forced alignment honest —
  still 10–20× cheaper than the whole episode, and no sample now burns its budget generating
  candidates.
- **Still no gold.** Every one of these pairs needs a maintainer tick (`Both fully correct`, or
  `Neither usable` plus an edited correction) on its child issue before it becomes `gold_text`.

One follow-up, deliberately not fixed here: a window overlapping no provider section still falls
back to whole-episode generation, which costs a full 10 minutes before the deadline ends it. Failing
that case fast — before the audio download — would turn it into a seconds-long skip.

### 5.9 Production decode follow-up: cross-segment conditioning off (2026-12-07)

The H15 gold-clip review found a failure mode the §5.8 canary could not see, because the canary
scored whole meetings rather than a window. On a City of Austin Special Joint Sustainability
Committee clip, sequential decoding with the production prompt repeated the previous sentence, ended
the segment early, and skipped the next ~30 s: **86.7% WER** inside the affected window. Nothing
else recovered the text — not the prompt, not `temperature=0` — except
`condition_on_previous_text=False` (**5.6%**). faster-whisper's default prepends the previous
segment's text to each window's prompt, so one bad segment poisons the next; the batched pipeline
already decoded without cross-chunk conditioning.

Production therefore changed on 2026-12-07: `asr.transcribe()` passes
`condition_on_previous_text=False` on the sequential path and `ASR_PIPELINE_VERSION` moves 3 → 4,
under which stored fresh-ASR transcripts are replaced only after the backlog (§7.6) and provider
transcripts are untouched.
The trade is small on audio that does not loop (`d749` 0.0% → 1.1%, `038e` 8.1% → 12.2%; 4.6% →
6.1% pooled over those two clips) against a pooled 32.9% → 5.9% over all three gold clips.
**The batching verdict above is unchanged:** batched decoding is 36.1% pooled under the same
prompt — 88.9% on the looping clip, where it omits ~25 s of audio outright — versus 5.9%
sequential, so sequential stays the production path.

### 5.10 Final decode settings (2026-12-09)

Chosen on a human-transcribed set of 109 windows of about 30 s from 42 sources and 11 cities, each
decoded with 245 s of preceding audio, plus 35 Spanish windows and 10 ten-minute stretches of dead
air. The set and harness live outside the repository (maintainer's machine,
`~/.cache/citypods/asr-gold/`). All figures are CPU int8.

| Setting | Value | Evidence |
|---|---|---|
| model | `large-v3-turbo` | `large-v3`: 13.9% WER vs 4.7% on the same 60 s context, 4x slower |
| path | sequential, beam 5, default temperature fallback and thresholds | batch-8: 5.95% vs 4.26% with the same vocabulary, windows at 100% |
| `condition_on_previous_text` | False | §5.9 |
| `hotwords` | prior roster, agenda names; at most 200 tokens (no header, §5.11) | no unpunctuated windows (was 10); name recall 89.0% → 91.1% |
| `hallucination_silence_threshold` | 2.0 | stops the one window where the prompt leaked into the text (59% → 3%) |
| `vad_filter` | threshold 0.3, `speech_pad_ms` 20000 | no real speech cut; default VAD dropped whole phrases at splices |
| `multilingual` | True | 0 of 1,269 English windows switched; 3 of 35 Spanish windows had been translated |

Combined result on the 109 windows: **4.23% WER** against 4.42% for the §5.9 decode. The WER gain
alone is within noise; the reasons to ship are punctuation, Spanish and dead air.

Rejected: a longer per-body name list and per-agenda-item prompts (4.49–4.55%, no better name
recall), roster-only hotwords (6.4%), temperature 0 only (no change). A music classifier added
little beyond VAD. Limits: one window in 30 differed between two identical runs; hotwords on distil
models are untested and therefore skipped; unintelligible hum still produces invented text, which
word probability separates (mean 0.52 vs at least 0.87 for any real window) and a later,
transcript-only step could flag.

### 5.11 GPU workers decode batched, without the names list (2026-12-10)

Maintainer decision. Measured on one L4 with the §5.10 set:

| | sequential + hotwords | batch 8 + hotwords | batch 8, no hotwords |
|---|---:|---:|---:|
| WER | 4.75% | 6.86% | 4.86% |
| words omitted | 2.3% | 5.0% | 3.0% |
| worst window | 33% | 100% | 19% |
| name tokens right (of 146) | 91.1% | 89.7% | 90.4% |
| 2 h meeting, x realtime | 35 | 93 | 92 |

The names list is what makes batched decoding skip speech: removing only the header (6.45%),
writing the names as a sentence (7.9%) or shortening the list (10.0%) did not help, and decoding
twice with a fall-back halves the speed. Reports of the same: faster-whisper #1179, openai/whisper
discussion #1594, PBNZ/watch-local#42. So Modal, Beam and `gcp-batch` set
`tasks.transcript-asr.batch_size: 8` and send no prompt; GitHub's CPU workers (and a Mac) stay
sequential with hotwords. Both paths share one recipe hash. §5.8's batching verdict, measured
with a prompt in the batched path, is superseded.

Checked 2026-12-10 by building `gcp_batch.Dockerfile` on Modal and running the production
`asr.transcribe(batch_size=8)` on an L4: 4.67% WER, no Spanish window translated, all 144 windows
identical on a second pass, and on the ten dead-air stretches 94-98% agreement with the sequential
words where there was speech and at most one word where there was none. Not yet checked: the image
built by Cloud Build, and GPU access inside a Batch container (the pilot in §7.5).

Two later changes. Batched segments are whole VAD chunks, so captions ran about 28 s per cue; GPU
output is now split at sentence ends, pauses and 10 s using the word timings (median 4 s, same
words). CPU hotwords dropped the city, body and title header, which usually repeats the body
(3.97% against 4.75% with it, measured on the GPU; CI -1.6 to 0.0). On CPU the production path
without the header scored 4.28% against 4.23% with it (CI of the difference -0.5 to +0.6), no
unpunctuated or translated windows: the GPU gain did not reproduce, and the header makes no
measurable difference on CPU.

Proper nouns beyond this: the documented route for long name lists is LLM post-correction of the
finished transcript (OpenAI cookbook; phonetic retrieval plus LLM with a "keep" option). It is not
built. Its ceiling here is small: of 14 missed name tokens only 4 had the correct spelling in any
document we hold. It needs no ASR version bump.

### 5.12 Batched VAD: threshold 0.3 (2026-12-12, `ASR_PIPELINE_VERSION` 5)

First read of the production Modal transcripts (8 meetings, 4-6 h each, Austin Parks Board and
Planning Commission) found stretches of clear speech missing: 26 s at Planning Commission
2019-11-12 2:58:19, 42 s of a public testimony at Parks Board 2014-09-23 3:35:35, and a muffled
room-video section (~2 min 50 s) at Planning Commission 2015-10-27 1:29:30. Re-decoding 20-minute
windows around each on an L4 with the production `asr.transcribe(batch_size=8)` reproduced all
three; the cause is the batched pipeline's default VAD. Missing-speech checks used key phrases in
the missing stretch, not a reference transcript.

Six VAD settings on the §5.10 set (109 windows, 245 s context, no names list, `int8`, L4):

| Setting | WER | omitted | windows ≥20% WER | dead-air words (10 clips) |
|---|---:|---:|---:|---:|
| default (shipped until v4) | 4.86% | 3.01% | 0 | 4303 |
| threshold 0.3, pad 20 s (the sequential path's) | 6.65% | 4.83% | 6 | 4276 |
| **threshold 0.3** | **4.36%** | **2.70%** | 1 | 4305 |
| threshold 0.2 | 4.83% | 3.01% | 0 | 4330 |
| threshold 0.15, pad 2 s | 5.54% | 3.51% | 4 | 4326 |
| threshold 0.1 | 5.02% | 3.12% | 2 | 4314 |

The default row reproduces §5.11 (4.86% / 3.01%). Paired bootstrap against default (percentage
points of WER, 95%): threshold 0.3 −1.18 to +0.19, so not provably better, only not worse; the
sequential path's padding +0.30 to +3.72, clearly worse. At threshold 0.3 the Planning 2019 and
Parks 2014 passages return (3 of 4 and 4 of 4 key phrases, from 0 and 1), the video section
partly (51 words from 0), and the 1:47-1:50 Parks 2022 dead-air stretch stays empty. None of the
35 Spanish windows was translated or empty under any setting.

Decision: batched path uses `vad_parameters={"threshold": 0.3}` (`_BATCHED_VAD_PARAMETERS`). A dict
also moves `min_silence_duration_ms` from the batched default 160 to 2000. The sequential path is
unchanged. Bumping `ASR_PIPELINE_VERSION` to 5 re-queues finished v3 and v4 transcripts as
`refresh`, behind the untranscribed backlog, newest first (§7.6); it does not delay a first
transcript. The recipe hash includes the version, so the CPU path's unchanged output also receives
new keys when refreshed; the 20 v4 transcripts CPU workers made so far are among those.
Limits: one window in 30 differs between identical runs; Cloud Build images of `gcp-batch` must be
rebuilt to carry the change (Modal and Beam redeploy on merge).

### 5.13 Batched-decode loops and the stored-transcript audit (2026-12-17)

The first `gcp-batch` pilot (32 Fort Worth episodes, 65.9 audio hours, 78 GPU minutes) produced one
real failure. In the Zoning Commission meeting of 2022-05-11, five roll-call votes and the vote
result (about 14 s, 1:06:44 to 1:06:58) came back as "NEW SPEAKER 1." repeated 56 times. The words
were not in any prompt: the batched path sends none (§5.11) and the phrase appears nowhere in the
repository. Decoding that audio again with the production model, on CPU, in both modes:

| Decode of 3999-4019 s | Result |
|---|---|
| batched, as the GPU path | a different loop: "Mayor Redekop, aye." about 12 times |
| sequential, as the CPU path | correct: every "how do you vote?", every "Aye.", "The vote of 7-0..." |

So the model loops on dense roll calls (very short answers from many voices) when batched, and the
sequential decoder, which has timestamps and silence-aware retries, does not. The other two
spots the pilot raised were not decoder bugs: a 541 s gap was music, and "Doe jouw tijd." was an
accented English phrase over crowd noise and music (word confidence 0.47), which the maintainer
accepts losing.

**Decision.** Repair stored transcripts, not just future ones, because Modal, Beam, Cloud Batch and
a later Mac worker all produce them and old images keep running. `citypods/asr_repair.py` holds the
rules; `citypods/ops/asr_audit.py` and the manual `asr-audit.yml` workflow apply them.

* **Loop:** a phrase of 1-4 words repeated **10 or more** times in a row (14 or more for a phrase
  under 4 characters). The window (the loop plus 20 s each side) is re-decoded sequentially, straight
  from the hosted file (ffmpeg fetches only the window's bytes), and only the looped segments are
  replaced, so the surrounding text keeps its original punctuation. If the sequential decoder reads
  the same words the transcript is left untouched ("confirmed"). If it finds no speech inside the
  looped interval, the loop was invented over music, crowd noise or silence and is dropped. If it
  loops again the span is left alone and reported ("unrepaired").
* **Fragment:** a segment of 5 words or fewer with mean word confidence under 0.6, next to 60 s or
  more with no text. Dropped without a re-decode ("Music." at 0:00, "Doe jouw tijd.").
* **Give up** when one transcript has more than 12 suspects: something else is wrong, report it.

**The threshold, from a dry run (2026-12-18).** The first version flagged any phrase repeated 4 or
more times. A dry run of the merged workflow over the 60 newest transcripts flagged 25 of them
(52 spans), and repairing a sample of 11 for real showed that the weak flags were mostly real
speech and that re-decoding them made the text worse: "two six zero zero zero zero seven five" (a
case number) became "26000075. seven five.", a chorus of "aye" lost its repeats, and short windows
came back lowercase and unpunctuated. The strong flags were real failures: "of the day" x71 (no
speech there: dropped), "Eustis" x24 (24 words became 66 words of real speech), "thank you" x12
hiding a public comment ("Shame on you. In addition, there has been an egregious lack of financial
planning..."), "come on man" x10, "you thank" x12. Six of the 60 episodes had a span of 10 or more.
The threshold is therefore 10, and the audit's cost is bounded: re-decoding a window took 9-60 s.
Rules tried and rejected on the 39,851 segments of the 32 pilot transcripts: a plain
low-confidence filter (23 hits, mostly real words such as "Aye. Perfect."); a compression-ratio test
alone (it would also drop the real "boom" x9). The thresholds still come from a limited sample (the
92 transcripts above), so treat them as a starting point and read the first dry-run reports.

**Verification.** All 32 stored transcripts regenerate byte for byte from their word sidecar (the
repair rebuilds both files with the decoder's own writers, so an untouched transcript is
identical). A real repair of the roll call restored all seven votes and the result, left no "NEW
SPEAKER", and turned the six looped segments into eight (2,414 to 2,416 segments); the text
around them kept its original punctuation, and only the words inside the looped interval are taken
from the re-decode, so nothing is repeated at the edges. Two runs worded the result line a little
differently ("The vote of 7-0..." / "Vote of 7-0."); sequential decoding is not bit-stable across
window starts. Unit tests cover detection,
splicing, false positives, the audit's append-only writes, ledger skipping and a worker-replaced
transcript.

**Races with workers.** `push_records_merged` takes the local record for a uid it owns, so a
repair published over a worker's newer transcript would silently undo it. Workers claim the
episode's work lease before they transcribe and settle it only after their record push, so the
audit claims the same lease for the duration of a repair: a worker that holds it makes the audit
stand down (retried next run), and a held audit lease keeps a worker from starting. The audit also
re-reads the canonical record before uploading and again before the write, and a lease read or
claim error fails closed. Storage without a lease ledger has no workers to coordinate with.

**Storage and backfill story.** Append-only and content-addressed: a repair uploads
`{uid}-asr-{recipe}-fix{digest}.vtt` and `.words.json` and points the record at them; the original
objects stay until storage reclaim collects them. The name keeps the `{uid}-asr-` prefix the
pipeline uses to recognise an ASR transcript. `ASR_PIPELINE_VERSION` and the spec hash are
unchanged, so **nothing is re-queued**; only an episode actually repaired sees its transcript key
change, and its transcript-derived stages (chapters, tags) treat that as a new input, which is
ordinary gradual work. When storage reclaim later collects the original pair it reopens that
episode's `done` work lease, as it does after any replacement; this is harmless because the record,
not the lease, decides whether work is pending, and the record holds a current transcript. A later refresh to a newer pipeline version replaces the repaired
transcript with a fresh decode, which the audit then checks again. The audit's ledger is a state
file (`asr_audit_ledger.json`), keyed by episode and transcript key and by `REPAIR_VERSION`; a
dry run never writes it.

**Rollout.** `asr-audit.yml` runs every six hours and writes (write only from `main`, one run at a
time, failures reach the daily workflow-health issue). A manual dispatch is a dry run unless asked.
Each transcript audited, clean or repaired, is marked in the ledger under its episode, transcript
key and `REPAIR_VERSION`, so a run only reads transcripts that are new, replaced by a refresh or
not yet audited at the current version, newest first, 400 per scheduled run or 150 minutes,
whichever comes first (a run that reaches its time budget stops starting episodes and the next run
continues). The first runs
therefore work through the existing catalog (about 1,800 ASR transcripts in the Fort Worth source
alone) and later runs see only new episodes; a log line reports "N of M ASR transcripts audited"
so convergence is visible. Bumping `REPAIR_VERSION` re-audits everything the same way. Ledger
entries for replaced transcripts or removed episodes are pruned on each full run. Each repair also
records the original keys, in the ledger (`previous_key`) and in the new sidecar's `repairs` block,
so a bad repair can be undone by pointing the record back at the original, which storage reclaim
keeps through its quarantine window. A transcript whose sidecar is unreadable or not in served time
is marked `needs-review` with the reason (a retry would not change it); a missing object or a
storage error is a retryable `error`, listed last in the queue so it cannot starve new episodes,
and fails the run so the daily workflow-health issue reports it. The ledger is pushed every 25
transcripts and again when a run dies, so a long run keeps its progress.

**Not done.** (1) The same repair inline in the worker, so a loop never reaches storage; the
audit makes it unnecessary for correctness. (2) A milder failure that drops votes without leaving
a repeat to detect would not be found. A later check could re-decode every roll-call span
sequentially and compare. (3) The batched path still cannot use `hallucination_silence_threshold`.

---

### 5.14 Flagging unintelligible audio by word confidence (2026-12-20, GH#3215)

Hum with ducked or garbled speech still gets decoded, VAD cannot skip it, and Whisper invents
sentences for it (State of the City 2024). Mean word probability separates it (§5.10): 0.52 over
that recording, single phrases 0.05 to 0.16, against 0.96 on real speech and at least 0.87 in the
worst of the 109 real gold windows.

**What runs.** The stored-transcript audit (§5.13, `asr-audit.yml`) also scores every transcript
it reads: `asr_repair.find_low_confidence` cuts the words into units (below) and flags a unit holding
at least 8 scored words whose mean probability (rounded to the sidecar's 4 places) is below 0.7;
adjoining flagged units merge into one span. The score uses the `p` already stored in the word
sidecar, so there is no re-transcription and no ASR version bump. A repaired transcript is scored on
its repaired text. Words without `p` (schema v1 sidecars) are ignored, and a sidecar with none
reports `scored_words: 0`. A sidecar not in served time is left unscored with that reason, since its
spans would be times in a source asset.

**Units, not fixed minutes (2026-12-28).** The first version scored fixed 60 s windows. In 13 of
the first 24 reviewed minutes, one minute held both a clearly low and a clearly high stretch (one
labelled "keep" held 28 s of repeated text at 0.30 between speech at 0.95 and 0.98), so both the
score and the label mixed them. `asr_repair.confidence_units` now cuts at pauses over 3 s, then
where a rolling 9-word mean falls below 0.6 or climbs back above 0.75. Units over 60 s are split at
a wide gap. Units under 10 s or 8 words join the neighbouring unit closest in confidence (never
across more than 30 s of silence), so scattered invented words in noise are still scored. The cut
levels are separate from the flag threshold, so calibrating the threshold never moves a labelled
unit. The cut settings are initial values, not fitted. Words with broken timestamps can leave a
unit longer than 60 s.

**Flag only.** Nothing is hidden or changed. Heavily accented or poor-quality real speech may also
score low, so the flag is reported first: per transcript in the audit report (`low_confidence`:
spans with start, end, word count and mean, flagged seconds and words; at most 20 spans listed), as
a `low_confidence` count in the run's log line, and under `lc` in the transcript's ledger entry.

**Rollout without re-decoding.** The flag has its own `LOW_CONFIDENCE_VERSION`. A transcript
already audited for repair whose entry has no flag at that version is *re-scored*: the sidecar is
read, nothing is planned or decoded, and the entry only gains `lc` (counted as `rescored`). So the
existing catalog gains the flag at the audit's normal pace (400 per scheduled run) without
repeating any re-decode, and a later threshold change re-scores the same way. A sidecar that cannot
be read is recorded as unscored with its reason, so it is not read again for this. A missing
sidecar on a re-score leaves the repair entry as it was, adds `lc_error`, and is retried behind
transcripts not yet attempted, like a repair error.

**Weekly review and calibration (2026-12-21, clips since 2026-12-28).** The settings live in
`config/asr_low_confidence.yml`; changing any of them changes the score version, so the audit
re-scores the catalog (sidecar reads only). Each Monday `asr-low-confidence-review.yml` publishes
one rolling issue (label `asr-low-confidence-review`) with up to 20 clips, one unit each: up to 13
flagged and near-misses scoring between the threshold and 0.15 above it, at most 2 per transcript,
read from at most 60 sidecars, rotating through the catalog by week. Each clip has a link to the
served audio with 5 s of padding, its transcript text (escaped: ASR text is untrusted), and three
boxes: **should hide**, **should keep** and **don't care** (unimportant, borderline or mixed).

`/apply` on the issue (commands.yml `asr-low-confidence-apply`, repository write required), and the
next weekly run before it closes the issue, turn the ticks into one label per clip. The body
supplies only the boxes; clip times and scores come from the durable review state
(`state/asr_low_confidence_review.json`, last 4 batches), and labels go to
`state/asr_low_confidence_labels.json` (latest decision wins). Labelled clips are never offered
again. "Don't care" labels are counted but not fitted. Each label records the unit settings it was
cut with, and only labels matching the current settings are fitted; the per-minute labels from
before 2026-12-28 are therefore kept but unused.

After each ingest the threshold is re-fitted: the grid value from 0.30 to 0.95 with the fewest
misclassified labels (ties go to the current value), bootstrapped 400 times. A PR editing
`max_mean_p` (branch `chore/asr-low-confidence-threshold`) is opened or updated only with at least
40 hide/keep labels, 10 of each kind, a 90% bootstrap interval that excludes the current value, and
at least 3 fewer errors; otherwise the issue and the `/apply` reply report how far the labels are
from a suggestion. The labels sit near the threshold by design, so they locate the line rather than
estimate the flag's accuracy over the catalog.

**Next.** Whether to hide flagged stretches from the served transcript, the search index or LLM
inputs stays the maintainer's decision, now informed by the labels.

## 6. How much of the backlog can ~$250 clear?

### 6.1 Backlog hours (central estimate)

The report gives counts, not hours. Using the duration mix and a defensible per-band average:

| Band | Count | Low h/ep | Base h/ep | High h/ep | Low hours | **Base hours** | High hours |
|---|---:|---:|---:|---:|---:|---:|---:|
| >4 h | 1,501 | 5.0 | 6.0 | 7.0 | 7,505 | **9,006** | 10,507 |
| Known ≤4 h | 8,583 | 0.7 | 0.9 | 1.2 | 6,008 | **7,725** | 10,300 |
| Unknown | 991 | 1.0 | 2.0 | 3.0 | 991 | **1,982** | 2,973 |
| **Total** | **11,075** | | | | **14,504** | **18,713** | **23,780** |

Central: **18,713 audio-hours**, or **1.69 h per claimable episode**. The report's observed
telemetry bucket mix (135 items <1 h, 40 at 1–2 h, 24 at 2–4 h) supports a sub-1 h short-band
average, so the base case is not pessimistic.

The diarization backlog is separate: ~12,986 transcripts × ~1.7 h ≈ **22,000 audio-hours** (range
17k–28k), plus the newly transcribed items as they land.

### 6.2 What $250 buys

| Runner | GPU-hours for $250 | Audio-hours (37/GPU-h) | Claimable episodes at 1.69 h | Share of 18.7k hours |
|---|---:|---:|---:|---:|
| Cloud Run L4 regular | 239 | 8,840 | ~5,230 | 47% |
| Cloud Run L4 delayed | 268 | 9,890 | ~5,850 | 53% |
| GCE L4 on-demand | 351 | 13,030 | ~7,710 | 70% |
| **GCE L4 spot** | **626** | **23,150** | **~13,700** | **124%** |
| GCE L4 spot, 2 regions | 626 total | 23,150 total | ~13,700 | 124% |

**The answer to the headline question:** at spot L4 rates, **$250 covers the entire claimable
backlog** (central 18,713 audio-hours) with ~$45–50 left for the failed-item triage or overruns.
At Cloud Run's already-qualified L4 rate, $250 covers roughly **half** — and because the long tail
is the expensive half, it covers almost exactly the **1,501 long meetings** (9,006 h ≈ $255 at
Cloud Run regular), leaving the 9,574 short/unknown items to the CPU lane's ~215 audio-hours/day. That is the
single most important number in this design: **Cloud Run's $250 buys the part GitHub cannot do;
spot's $250 buys everything.**

Two caveats on "everything": (a) the high-duration scenario (~23,780 h) costs ~$257 and would
just exhaust the $250, leaving the last few hundred hours; the long tail itself is still fully
covered. (b) "Everything" means the **11,075 claimable** items, not the 3,383 terminal failed
leases (§7.3).

### 6.3 Wall-clock

| Plan | GPUs | Backlog hours | GPU-hours | Days at 24/7 | Spend at spot | Fits Dec 8–Jan 4? |
|---|---:|---:|---:|---:|---:|---|
| One spot L4 | 1 | 18,713 | 506 | **21.1** | **$202** | Yes (~4 days slack) |
| Two spot L4 (us-east4 + us-central1) | 2 | 18,713 | 506 total | **10.5** | **$206** | Yes (comfortable) |
| One Cloud Run L4 | 1 | 9,890 max | 268 | 11.2 | $250 | Partial only |
| Two Cloud Run L4 (quota increase) | 2 | 18,713 | 506 total | 10.5 | $529 | No — over budget |
| One on-demand L4 | 1 | 13,030 max | 351 | 14.6 | $250 | Partial |

The one-GPU spot plan has enough slack to absorb ~4 days of setup/preemption; the two-GPU plan has
enough to absorb ~14. **Recommendation: file the quota request for 2 spot L4 in `us-east4`, start
with one GPU in `us-east4` as soon as the canary passes, and add the `us-central1` job when the
template is proven.** Do not wait for the quota increase to start.

---

## 7. Execution plan and decision gates

### 7.1 Week 0 (Dec 6–9): prove the path before spending

1. **Billing check.** Confirm the billing account is Paid (not Free Trial). Free Trial accounts
   cannot add GPUs to VMs, cannot use GPU quota increases, and the GPU restriction applies even
   after a later upgrade for some products; the existing Cloud Run L4 jobs imply this is already
   settled, but record it.
2. **Quota check.** Confirm `PREEMPTIBLE_NVIDIA_L4_GPUS ≥ 1` in `us-east4` (already 1) and file a
   request for 2. Confirm Cloud Batch is enabled in `citypods-decisions`.
3. **Build the image** from the campaign commit, push to Artifact Registry, record the digest.
4. **Batching canary (same fixed pair, no campaign spend yet).** On the L4 canary host (or any CUDA
   host), run the same pinned model and beam on one long meeting and the H14d pair:
   `citypods asr-bench ... --models large-v3-turbo --device cuda --batch-sizes 0,4,8`. Record WER,
   wall time, audio-realtime multiple, and peak VRAM (`nvidia-smi` sampled during the run). Accept
   batching only if WER is neutral on both samples and the speedup is material (≥1.25×); otherwise
   keep the default. The same switch reaches Modal/Beam via `--batch-size` on
   `scripts/compute/{modal,beam}_canary.py` (`--no-persist`), but their production schedules stay
   sequential until separately re-canaried. **Measured 2026-12-06 on the fixed pair:** GCP Spot L4
   batch-8 is 1.71× sequential (85.5× vs 49.9× realtime) at $0.00495 vs $0.00848/audio-hour, but
   9.16% production-normalized WER against sequential (7.18% after filler removal, 6.5% fewer
   words) — the WER gate fails, so batching stays opt-in. Batch 8 is the right knob if a
   gold-bearing check later passes; 16/32 add <2% speed for 1.5–2.5× the VRAM. **The follow-up
   reference check ran the same day (§5.8.3):** no human gold was reachable, so it scored three
   Austin meetings against the city's vendor transcript — pooled WER **11.3% sequential vs 15.2%
   batched**, worse in 2 of 3 meetings and better in 1. **Batching is not promoted; sequential
   stays the campaign default.**
   **Do not include a fractional-G4 arm in this canary.**
   Only `g4-standard-12` could plausibly break even (it needs ~1.27× L4 throughput), the workload
   shows poor GPU scaling, and the project has no G4 quota; revisit only if the L4 run shows low GPU
   utilization and a quota grant appears.
5. **Cloud Batch canary, one 1–2 h task, one long meeting:**
   - verify the GPU driver, `nvidia-smi`, `ASR_MODEL_PATH`, CUDA/cuDNN;
   - verify Secret Manager env, B2/R2 routing, CAS ledger, claim/renew/release;
   - measure wall time, GPU-seconds, model load, audio download, peak VRAM/RSS;
   - verify the VTT/words artifact is accepted by the existing transcript block;
   - verify the budget ledger shows the reservation and settlement at the spot rate.
   Do not start the campaign until the canary's measured $/audio-hour is within 1.4× of §3.3.
6. **Diarization pilot expansion dry run.** Run one workflow dispatch with the campaign scope on a
   small city group; confirm candidate counts, 4-worker utilization, memory admission, and that
   `speaker-identity` still serializes. Measure actual audio-hours/day before committing to 2
   shards.

### 7.2 Campaign (Dec 9 → Jan 2)

- **Phase 1 (long-first):** `PREFER_MIN_DURATION_HOURS=4`, `max_claims_per_run=32`, 8–12 h tasks.
  Target the 1,501 long + 991 unknown. Expected ~6–7 days on two GPUs (~12 on one), ~$115–125.
- **Phase 2 (short):** `PREFER_MIN_DURATION_HOURS=0`, `max_claims_per_run=64`. Target the 8,583
  known ≤4 h. Expected ~4–5 days on two GPUs (~9 on one), ~$80–90.
- **Batching:** the campaign decodes batch 8 with no prompt (§5.11), set by
  `gcp-batch.tasks.transcript-asr.batch_size`. §5.8's verdict is historical.
- **Daily check:** `asr-worker-report` (add `gcp-batch` to its backend table), the budget ledger,
  Cloud Batch execution status, and the failed/leased counts. Stop if failed leases grow faster
  than completions or if the measured cost per audio-hour drifts past the stop-loss.
- **Diarization:** run 2 shards continuously; track `diarize` completions and the
  missing-timed-words queue. It should stay ahead of the ASR addition rate.
- **Jan 2:** stop new claims. Let in-flight tasks finish, settle leases, and reconcile the ledger.
  Delete/pause the Batch job; confirm no GPU VM remains.

### 7.3 Scope caveat: the failed population

The 3,383 failed leases are not cleared by transcription capacity. After the claimable set is
empty (or the budget is spent), sample ~50 failed leases by reason. If the dominant reasons are
transient (rate limit, storage read, superseded run), reopen only those sources with
`compute requeue-failed-work-leases --work-class transcript-asr --source <key>` (the operator path
built for exactly this; review/r2-class-b-usage-audit R2B-02 warns against bulk reopening). Decode
failures and invalid-word-sidecar failures are not transcription-capacity problems and should stay
terminal until their audio changes. **Do not promise 100% of the 11,988 pending in the campaign
report; promise the 11,075 claimable.**

### 7.4 Acceptance / rollback

Acceptance:

- `transcript-asr claimable` = 0 (or the remaining items are documented terminal failures).
- Total campaign spend ≤ $250 in the ledger and in billing; no GPU VM/Batch job left running.
- No new ASR timeout backoff, no OOM/eviction loop, no increase in failed leases.
- Diarization backlog is falling by ≥1,000 audio-hours/day and `speaker-identity` artifacts remain
  single-writer; naming gate unchanged.
- Every artifact is content-addressed and readable by the existing render/feed path.

Rollback:

- Delete the Batch job / stop the spot VM. Leases expire (1 h), artifacts are already durable, and
  the next scheduled `asr.yml` reconcile reclaims or adopts them.
- Remove the `gcp-batch` config block (or set `monthly_dollars: 0`). No code change to revert.
- Revert `speakers.campaign_all_bodies` and the 2-shard matrix to the Denton pilot.

---

### 7.5 Rollout on GCP (updated 2026-12-10)

Implemented: `compute_backends.gcp-batch`, `scripts/compute/gcp_batch.py` (job, setup, secrets,
build, submit; prints only unless `--yes`), `gcp_batch_app.py` and `gcp_batch.Dockerfile`. Each step
gates the next; stop new claims on 2027-01-02.

1. **Merge.** Modal and Beam redeploy batched; GitHub's CPU workers use the sequential settings.
2. **Console:** confirm the billing account is paid and add a budget alert (an alert, not a cap).
3. `gcp_batch.py setup --yes` (enables Batch and Secret Manager, creates the image repository and a
   least-privilege service account), then `secrets --yes` from a shell holding the B2/R2 values.
4. `gcp_batch.py build --yes`.
5. **Pilot:** `submit --tasks 1 --yes` (at most 32 claims). Check the log shows a CUDA device, the
   transcripts read well, and the ledger and billing agree. This is the first test of GPU access
   inside a Batch container.
6. **Campaign:** `submit --tasks N --yes` (at most 100), one worker run after another on one Spot
   L4. The job is pinned to the image digest. Watch the ledger daily; delete the job to stop. A
   second region needs the global GPU quota raised first, then `submit --region us-central1`, which
   reuses the `us-east4` image (`--image-region`).

Rollback is §7.4. A preempted task retries; its unfinished claims free when their 12 h lease ends.

**Storage safeguards (2026-12-18, from the pilot).** The first pilot attempts showed that a worker
which cannot save its output marks every episode it transcribes terminally failed (a read-only B2
key made 20 episodes fail with an SSL-looking error; a stray newline in a secret made a run do
nothing). Three guards now sit in `external_worker`, shared by Modal, Beam and Cloud Batch:

* `run_worker` writes and reads back `worker-preflight/<backend>.txt` before it claims anything,
  and stops with a clear error if it cannot (the task fails in seconds instead of transcribing).
* A storage failure (botocore error, or a 403/408/429/5xx) while processing an episode returns it
  to the queue (`ClaimDeferred("storage-infrastructure")`) instead of settling it `failed`.
* After 3 such failures in a row the run stops claiming (`aborted` in the summary) and the Cloud
  Batch task exits 2, so the failure is visible and the campaign does not grind through the queue.

A 404 or an ordinary decode error still fails the episode: those are about the episode.

### 7.6 Existing transcripts: backlog first, then refresh (decided 2026-12-09)

Maintainer decision: transcribe everything that has no transcript first, including new episodes as
they arrive; then replace older fresh-ASR transcripts as budget allows, on Modal/Beam, or on GCP if
credit remains under the $250 cap. A Mac mini will add recurring capacity later.

An earlier draft said the 3 → 4 version bump would re-queue 14,936 stored transcripts. **It would
not:** production transcription runs through pull workers, and their queue treats any stored
transcript as done, whatever its version. Refreshing them needed new behaviour:

* the queue marks a finished fresh-ASR transcript from an older version `refresh`;
* a worker takes those only after it has offered every untranscribed episode a claim, preferred
  durations first and then the rest, with none declined for budget; newest meeting first;
* spend stays inside the same backend cap, and the old transcript stays served until replaced;
* `defaults.asr_refresh_stale_transcripts: false` turns it off.

"Backlog empty" is judged per worker: the GitHub worker cannot run recordings over 4 h or of unknown
length, so it may start refreshing while those still wait for a GPU. An episode whose attempt failed
at the current recipe does not hold the refresh back. A worker with a bounded scan (internal: 256
claims) does not refresh while more candidates remain than it can scan.

The next bump (5 to 6, greedy decoding) is held to the Google TPU cutover (GH#3334, review/73
§4.6).

From the 2026-12-06 snapshot there are 14,936 stored transcripts to refresh, about 18,500
audio-hours. At §6.2's spot rate that is about $200, so the $250 is expected to cover the
never-transcribed backlog and little of the refresh; Modal/Beam and the Mac mini finish it.

## 8. Decisions needed from the maintainer

| # | Decision | Recommendation | Why it matters |
|---|---|---|---|
| D1 | Cloud Batch Spot L4 vs Cloud Run L4 delayed | **Cloud Batch Spot L4** | 2.7× the audio-hours per dollar; the worker is already preemption-safe |
| D2 | One GPU or two | **One.** The project's `GPUS_ALL_REGIONS` quota is 1 (checked 2026-12-10); a second regional job needs that raised to 2 | A single Spot L4 with batched decoding fits the window |
| D3 | Long-first, then short | **Yes** | The 1,501 long items cannot run on GH; clearing them first is the highest-value use of the first dollars |
| D4 | Diarization: keep on GH + 2 shards vs offload | **Keep on GH, 2 shards** | Free public runners; ~2,200–4,000 audio-h/day; offload would cost ~$90–165 for no throughput gain |
| D5 | Expand diarization beyond the Denton pilot | **Yes, artifact-only campaign switch; naming stays fail-closed** | The switch gates `NativeDiarizeStage` only; `SpeakerIdentityStage`/naming keeps the Denton allowlist, so catalog-wide artifacts do not become catalog-wide names |
| D6 | Failed-lease triage | **Sample first, requeue by source only if transient** | Bulk reopening is an explicit anti-pattern (R2B-02); capacity cannot fix decode failures |
| D7 | Spend the full $250 or stop early | **Stop when claimable = 0; leave the remainder** | Credits expire, but overspending past the backlog has no product value; the $10 reserve covers reconciliation |
| D8 | Enable batching for the campaign? | **Yes: batch 8 with no prompt (decided 2026-12-10, §5.11)** | Equal accuracy on the gold set at about 2.6x the speed; §5.8's verdict was measured with a prompt in the batched path |
| D9 | Chase fractional G4 or T4 Spot? | **No; L4 remains the plan** | Measured T4 batch-8 is 1.37× L4 time, so it is 10.9% more expensive per audio-hour; only `g4-standard-12` could plausibly break even (~1.27× L4), the workload shows poor GPU scaling, and there is no G4 quota |
| D10 | Re-transcribe the stored v3 transcripts? | **Decided 2026-12-09: yes, after the backlog (§7.6)** | Never delays a first transcript; stays inside the budget caps |

---

## 9. Risks and open questions

1. **Cloud Batch + L4 Spot availability.** Batch lists G2 among supported GPU machine families and
   supports `SPOT`, but L4 spot capacity is regional and can be exhausted. The canary must prove
   provisioning; if it fails, fall back to a raw spot VM (instance template + managed instance
   group) or Cloud Run Delayed Jobs. **Do not silently switch to on-demand L4** without re-running
   the cost math: on-demand $250 covers only ~70% of the backlog.
2. **Quota increase turnaround.** A request for 2 spot L4 in `us-east4` may be denied or slow. The
   two-region plan is the workaround; the one-GPU plan still fits the window.
3. **Spot price drift.** Spot prices are dynamic (up to once/day). The budget ledger uses a fixed
   `estimated_dollars_per_runtime_second`; if the spot rate rises materially, the ledger
   under-reserves. Re-check the rate at canary and weekly; adjust the config, not the code.
4. **Diarization sharding code change.** The 2-shard matrix needs a source filter in
   `NativeDiarizeStage` and a change to the workflow's serialization. If that is too invasive for
   the campaign window, the interim is two city-group dispatches; the capacity math is unchanged.
5. **Diarization artifact volume.** Catalog-wide diarization produces many `speakers` artifacts and
   shadow matches, but the identity/naming stage stays Denton-only; keep `weekly_review_limit: 8`
   and do not add bodies to `pilot_bodies` as part of the campaign.
6. **Model/GPU numerical differences.** The same pinned model and compute type on a different GPU
   can produce tiny decoding differences. Content-addressing keys on inputs, not bytes, so this
   does not invalidate existing artifacts; spot-check a few new transcripts against the existing
   quality gates rather than expecting byte-identical output.
7. **Credits may not cover Artifact Registry/Cloud Logging.** These are small (image storage,
   logs), but they draw from the same credit. Budget ~$5–10 of the $250 for ancillary GCP costs;
   the $10 reserve is sized for that.
8. **Billing-account Free Trial restriction.** If the account is still non-billable, no GPU path
   works. This is the first check, not an assumption.
9. **Batching can change WER and timestamp granularity.** `BatchedInferencePipeline` enables VAD,
   decodes fixed chunks with `without_timestamps=True`, and hardcodes
   `condition_on_previous_text=False`; the sequential path does none of these. Compare WER, word
   coverage, cue count/duration, and a sample VTT on the same reference and audio, not speed alone.
   If quality regresses, keep the default even if the throughput gain is large.
10. **Fractional G4 is deferred, not just quota-blocked.** Machine-type existence is not capacity,
    and the live project currently has no G4/RTX PRO quota in the candidate regions. Even with a
    grant, only `g4-standard-12` has a plausible break-even (~1.27× L4 throughput); the A100
    result suggests a smaller slice is unlikely to get there. Revisit only if the L4 canary shows
    low GPU utilization; do not block the L4 campaign on it.
11. **The pinned PyAV version is yanked.** `faster-whisper==1.2.1` calls
    `av.open(..., metadata_errors="ignore")`, which `av 19` removed; the repo pins `av==18.1.0`.
    PyPI now marks `18.1.0` yanked for a double-free on custom channel layouts. A temporary CPU
    smoke test with `av==18.1.1` ran both the sequential and batch-4 paths successfully. Refresh
    the generated ASR constraints as a separate dependency change; do not hand-edit the lockfile
    for this campaign.

---

## 10. References

- `citypods/asr.py` — `transcribe`, `asr_spec_hash`, `CITYPODS_ASR_BATCH_SIZE`; opt-in
  `BatchedInferencePipeline` path.
- `citypods/bench.py` — `asr-bench --device/--batch-sizes`; the WER/throughput canary.
- `scripts/compute/modal_canary.py`, `scripts/compute/beam_canary.py` — `--batch-size` arms for
  the same switch on Modal/Beam.
- `citypods/compute/external_worker.py` — `run_worker`, `ExternalTranscribeWorker`,
  `_base_candidates`, `_preferred_duration`, budget reservation/settlement.
- `citypods/compute/budget.py` — CAS ledger, `reserve_if_available`, `max_inflight`, cycle keys.
- `citypods/ops/work_leases.py` — claim/renew/release, `ordered_candidates`.
- `citypods/ops/workqueue.py` — `rebuild_manifest_from_state`, `BUCKET_FEED_VISIBLE`,
  `long_first` ordering.
- `citypods/stages.py` — `NativeDiarizeStage`, `DIARIZE_PIPELINE_VERSION`,
  `_diarize_spec_hash`; `pilot_selected` gate.
- `citypods/speakers.py` — `pilot_selected`, `PILOT_SCOPE_VERSION`.
- `scripts/compute/modal_app.py` — the image/dependency/model recipe to reuse.
- `scripts/compute/report_workers.py` — the backlog mix and budget report to extend.
- `config/site_config.yml` — `defaults.compute_backends`, `backlog_priority`, `speakers`.
- [`review/12`](12-hardening-and-efficiency.md) §H14d — same-corpus L4/T4/L40S/A100/4090
  GPU-seconds and $/audio-hour; the basis for §3.4.
- [Google Cloud Spot VM pricing](https://cloud.google.com/spot-vms/pricing) — L4 $0.4230/h,
  T4 GPU $0.21/h, `n1-standard-2` $0.051/h, `t2d-standard-8` $0.2028/h, G4 $1.738/h
  (us-central1); G4 $1.226/h in us-east1/us-west1 (third-party tracker).
- [Google Cloud accelerator-optimized pricing](https://cloud.google.com/products/compute/pricing/accelerator-optimized)
  — fractional G4 shapes and official us-central1 Spot rates.
- [`faster-whisper` `BatchedInferencePipeline`](https://github.com/SYSTRAN/faster-whisper/blob/v1.2.1/faster_whisper/transcribe.py)
  — batched decoding API used by the canary; pinned at `faster-whisper==1.2.1`.
- [E2E Networks: benchmarking open ASR models on NVIDIA L4](https://www.e2enetworks.com/blog/benchmarking-asr-models-nvidia-l4-parakeet-whisper-nemotron)
  — an L4 batch sweep where batch 4 peaked (40.4×) and batch 8 was 36.7×; different fp16/transformers
  stack, so it is context for the batch-size question, not a direct substitute for the faster-whisper
  `int8` numbers in §5.8.
- `review/11` H14/H17/H19, `review/18` (pull ledger), `review/31` §A.4 (diarization throughput and
  memory), `review/59` (Cloud Run L4 quota/staging), `review/22` (dependency pinning).

---

## 11. Lifecycle note

This document is a **campaign design**, not an L3 implementation spec. When the maintainer approves
D1–D7:

1. The opt-in batching switch and canary entry points are implemented; they do not change the
   default recipe. Cut one implementation issue for the Cloud Batch/image path and one for the
   diarization shard scope (or fold both into a single campaign issue if the repo prefers).
2. Implement only the campaign pieces in §5.2/§5.6; do not widen into a general GCP backend or a
   diarization model change.
3. On completion, add a `changelog.d/` fragment, mark this doc **Implemented/closed** with the
   measured spend and audio-hours, and update `review/11` (campaign shipped/closed) and
   `ARCHITECTURE.md` only if the `gcp-batch` config remains in the tree.
4. If the campaign is abandoned before completion, record the measured blocker in this doc and
   revert the config/scope changes; do not leave a half-configured paid backend enabled.
