# review/59 — Deferred Decision API batches on Cloud Run

**Staging implementation shipped in [PR #2974](https://github.com/BashfulBits/city-meeting-podcasts/pull/2974).**
This breakout is the point-in-time implementation record; qualification and recurring admission remain
open and are tracked in [review/11](11-technical-design-roadmap.md).

**Maturity: L3 · 2026-12-03 · [Karpo staging and failover](#karpo-cloud-run-staging-and-failover-l3-2026-12-03).**
The original L2 qualification pilot is preserved below. This is a follow-up to
[review/49](49-judge-consensus-admission.md) and
[review/58 §12.8–12.9](58-llm-pipeline-throughput-balance.md#128-decisions-api-for-tagging-recommendation).
It adds a way for GitHub Actions to produce typed decisions for offline GPU inference. Promotion into
the judge stack and use as a tag prefilter each require separate evidence and a maintainer decision.

## Status and outcome (updated 2026-12-30)

**Karpo (current work).** Karpo 9B and 12B FP8 are deployed as `us-east4` L4 Delayed Jobs, loading
verified FP8 shards through Run:ai Model Streamer. The judge shadow sample, their only regular
traffic, ended on 2026-12-30 (see
[§ Shadow sample ended and cost review](#shadow-sample-ended-and-cost-review-2026-12-30)). They
publish and decide nothing.

The human-label evaluation has scored both models
([#3246](https://github.com/BashfulBits/city-meeting-podcasts/issues/3246), 2026-12-24).
**Open:** promotion into the judge stack, publication authority and use as a tag prefilter stay
maintainer decisions. See
[§ Karpo Cloud Run staging and failover](#karpo-cloud-run-staging-and-failover-l3-2026-12-03).
The GLiDE pilot, probe and review/60 evaluation cloud resources were removed on 2026-12-10; the
rest of this header and the GLiDE sections are the historical record.

**Goal.** Give Citypods a second, independent *capacity source* for typed decisions (tag and moment
validation, later chapter tags): GitHub Actions produces the questions, an offline GPU job answers
them cheaply (about $4/month gross, delayed batches on a Cloud Run L4), and the result can back up
or replace the OpenRouter Perplexity route if that free route loses capacity. Promotion into the
judge stack and use as a tag prefilter each remain separate maintainer decisions.

**What shipped (PR #2695, then #2727 and #2728).** The offline contract, the disabled Cloud Run
workflow and worker, the authenticated eight-reader streaming loader, the reusable GPU launcher
with measured calibrations, and (from review/60) streaming loaders and decision adapters for the
Karpo and elephant-1 families.

**Model choice is superseded by [review/60](60-open-weight-decision-model-evaluation.md).** The
2026-11-14 pilot named GLiDE-9B. Review/60 measured it against the frozen set and four other
open-weight routes (§8, recommendations in §9): GLiDE-9B is as accurate on tags but needs about
2,024 input tokens per chapter tag against about 423 for Karpo 9B, scores chapter F1 0.69, and is
tags-only. The recommended Perplexity fallback is now **Karpo 9B, FP8, on an L4**; the cheaper
tags-only fallback is elephant-1; the independent Gemma-family voice is Karpo 31B (RTX) or 12B
(L4). Read this document's GLiDE sections as the infrastructure record (loader, launcher,
transport, canaries), not the model recommendation. GLiDE-9B weights stay available for the
canary lane; the S1 Gemma, Liquid d1-3B and Karpo 4B weights were removed from the model buckets
on 2026-11-18 (re-downloadable from Hugging Face).

**Still open from this review.** The launch gates below (timeout and admission cap, scale and model
qualification), slice D (qualification and optional recurring shadow, now with Karpo 9B as the
candidate), recurring aggregation, slice E (live judge or prefilter) and billing reconciliation.
The eleven authorized canary attempts are used.

## Recommendation

Use the implemented, reusable authenticated eight-reader streaming loader for the finite GLiDE-9B
BF16 shadow pilot on one NVIDIA L4. RTX PRO 6000 is an optional hardware-tested path, not a
requirement. Use an independent GitHub Actions producer and collector, private GCS objects, and
asynchronous Cloud Run Jobs. The intended recurring design submits delayed batches at the fill
target or 24 hours from oldest enqueue, subject to the admission, budget and qualification gates
below. The cloud workflow remains disabled;
qualify the model and measure the whole bill before any recurring or production enablement.
Reuse the typed judge question and evidence builders. Give future producers the same file contract,
with a model adapter responsible for the native request and response conversion.

The current judge producer is [judge.yml](../.github/workflows/judge.yml). It calls
`citypods.cli enrich --lane judge`, creates `Item`s, packs them for the existing routes, and
reconciles through the dispatch Worker and episode judge ledger. The Gemini and OpenRouter anchors
already reuse the typed `JevBackend` contract. As of this checkout, Gemini is first and Perplexity
Decider is second, selected per subject by model-family independence. The proposed batch producer
consumes pre-pack `Item`s or equivalent frozen eval items, so it can emit small requests without
changing the packet sizing for those routes. The first results are evaluation artifacts.

GLiDE-9B descends from Qwen3.5-9B. Citypods already classifies the OpenRouter Decider as `qwen`.
GCP hosting makes GLiDE a separate execution path and capacity source. Its model lineage makes it
ineligible to cast a second independent vote alongside a Qwen producer or judge. Use the existing
family checks and per-model calibration if the route qualifies as a future alternate anchor.
[Fastino model notice](https://huggingface.co/fastino/GLiDE-9B/blob/main/NOTICE) ·
[Current judge model families](../config/site_config.yml)

### Benchmark and model diversity

Fastino reports 68.77 on the public Decision Index 0.3.1 suite for the 9B variant. The benchmark
publisher's 0.4.1 dataset lists 62.48 as its aggregate. Hosted GLiDE and the 27B variant are
separate checkpoints. The scores justify a trial, and the pilot measures quality on civic tags,
quote support, safety, usefulness and competing clips.
[GLiDE-9B model card](https://huggingface.co/fastino/GLiDE-9B) ·
[Decision Index dataset](https://huggingface.co/datasets/multimodalart/decision-index-leaderboard) ·
[SO-Arena research](https://arxiv.org/abs/2611.15777)

For a later family-diversity comparison, Liquid AI's `d1-3B` has typed decisions and an LFM2.5
backbone. Its aggregate Decision Index score of 31.1 makes it a candidate for a task-specific
screen before anchor consideration. Gemma-derived decision checkpoints diversify relative to Qwen
and share Google's slot under the current family policy. Require later adapters to declare model
lineage, question capabilities, output normalization and cost per valid decision. Judge coverage
on eligible subjects matters alongside raw benchmark scores.
[Liquid model card](https://huggingface.co/LiquidAI/d1-3B) ·
[Decision Index leaderboard](https://multimodalart-jev-decision-index.static.hf.space/index.html)

#### Gemma-family follow-up candidates

GLiDE-9B is an alternate Qwen-family capacity source. After qualification it can back up or
replace OpenRouter's free Perplexity Decider route if that route loses capacity. Keep their
quality measurements separate and select one eligible Qwen vote per subject.

Karpo Decision 31B is a dense Gemma 4 benchmark candidate. It is a Gemma 4 31B IT fine-tune
with a typed decision readout. Its 73.86 Decision Index 0.4.1 full score supports a matched
civic holdout. Unlike GLiDE, Karpo's runner can score several questions about identical state
in one forward pass. Test that grouping only where it preserves the evidence and question meaning.
Karpo adds a separate lineage from Qwen. Apply the current `google` family exclusion when Gemini
or a Google producer already occupies that family for a subject.
[Benchmark publisher data](https://huggingface.co/datasets/multimodalart/decision-index-leaderboard) ·
[31B model card](https://huggingface.co/MachinePulseAI/karpo-decision-31B) ·
[Native runner](https://github.com/machinepulse-ai/karpo-decision)

At 31.27B parameters, idealized weights alone take about 62.5 GB in BF16 or 31.3 GB in FP8/INT8.
A 24 GB L4 would require a working low-bit path that preserves the decision readout, numeric
calibration, and runtime headroom. Karpo also publishes a Gemma 4 12B weight set. Its BF16 weights
take about 24 GB before runtime overhead, so measure or quantize that variant as well for an L4
pilot. Iowa's 96 GB RTX PRO 6000 can support a BF16 31B trial. At 120 one-minute executions it
costs about $2.63 in GPU charges, or $6.37 at regular full compute rates before storage and
shared CPU/RAM credits. Neither latency nor cost per decision is measured for Citypods. Evaluate
Karpo separately under the project budget before adding a model or enabling a vote.
[12B model card](https://huggingface.co/MachinePulseAI/karpo-decision-12B) ·
[Cloud Run GPUs](https://docs.cloud.google.com/run/docs/configuring/jobs/gpu) ·
[Cloud Run pricing](https://cloud.google.com/run/pricing)

**License (corrected 2026-12-05).** An earlier version of this section said the 31B and 12B
weights were under a MachinePulse Community License with commercial-use thresholds. That is wrong
for the revisions Citypods uses. The pinned Karpo 9B (`0fb72987…`) and 12B (`66464031…`)
revisions ship the Apache License 2.0, a NOTICE (MachinePulse copyright; 9B derived from
Qwen3.5-9B, 12B from Gemma 4 12B-it, both Apache-2.0) and the base model's license under
`licenses/`. Redistribution, including of modified or quantized weights, requires a copy of the
license, the retained NOTICE and attribution notices, and change notices on modified files; there
is no commercial threshold. The model cards ask for attribution but do not require it. The
inference code is also Apache-2.0. Re-check the license whenever a pin changes.

For a dense Gemma comparison with permissive weight terms, shortlist Copernicus-31B first.
It merges two Gemma 4 31B IT derivatives and exposes `choice`, `noul`, and `score`. The
publisher declares Apache-2.0 and lists both upstream licenses in its attribution file. The
reviewed revision lacks the standalone LICENSE file linked by the card. Confirm and archive
the applicable notices with the selected revision before deployment. The published checkpoint
contains 62.5 GB of tensors. A single 24 GB L4 needs a tested low-bit path with room for runtime
buffers. FlexDM-LoRA-v2.1 ships a CC BY-SA 4.0 adapter for the same 31B base. The evaluated
FP8 base still needs more than 24 GB before the adapter and runtime buffers. Its published
reader supports choice and yes/no. Check attribution and share-alike terms when distributing
adaptations of the adapter.
[Copernicus card](https://huggingface.co/Poindexter-Labs/Copernicus-31B) ·
[Upstream attribution](https://huggingface.co/Poindexter-Labs/Copernicus-31B/blob/main/ATTRIBUTION.md) ·
[FlexDM card](https://huggingface.co/1000luca/FlexDM-LoRA-v2.1) ·
[CC BY-SA 4.0 terms](https://creativecommons.org/licenses/by-sa/4.0/)

In the November 12 Decision Index 0.4.1 snapshot, Karpo, Copernicus, and FlexDM-LoRA scored
73.86, 72.11, and 71.61 Full respectively. Copernicus and FlexDM were fifth and eighth by
point estimate. The board treats scores within 0.9 points as tied. Copernicus had 1.80 percentage
points of expected calibration error (ECE), Karpo had 4.77, and FlexDM-LoRA had 5.36. Karpo had
the lowest Brier score of the three (0.240 vs. 0.269 and 0.305). Measure both calibration and
decision quality on the same Citypods holdout with each candidate's chosen runtime.
[Full scores](https://huggingface.co/datasets/multimodalart/decision-index-leaderboard) ·
[Published calibration data](https://huggingface.co/spaces/multimodalart/jev-decision-index/blob/main/data/index.json)

`s1-gemma4-26b-decision` is another Gemma 4 candidate and the first to try if the follow-up
targets one L4. It fine-tunes Gemma 4 26B-A4B IT and reads option probabilities from next-token
logits for choice, yes/no, and ordinal decisions. Its roughly 4B active parameters describe
compute per token. The author measured 48.5 GiB of BF16 weights and 25.8 GiB in FP8, both above
L4 capacity. The published Ollama INT4 artifact is about 17 GB on disk, making it a plausible
fit. Confirm that the Linux NVIDIA backend preserves the option logits, fits weights and runtime
buffers within 24 GB of GPU memory and the job's host memory limit, and completes cold batches
without runner restarts. The author's NVIDIA INT4 run reported restarts and 15 failed requests
out of 1,700. Pin the artifact and use calibration for the exact backend and quantization.
[Model card and measured sizing](https://huggingface.co/j-raghavan/s1-gemma4-26b-decision) ·
[Typed decision runner](https://github.com/j-raghavan/s1-decision-model)

The author reports 0.804 calibrated for INT4 versus 0.817 for BF16 on a 1,700-case JevBench
subset. Use the same Citypods tag and moment holdout to compare S1 with Karpo, GLiDE, and the
existing routes. The subset scores and Karpo's full Decision Index score use different
evaluations. All of these Gemma candidates count as `google` family under the current
exclusion rule.

## Argon’s proposal and the findings that change it

| Proposal | Finding and design consequence |
|---|---|
| Single-question requests and local micro-batching | Supported. Native `decide_batch` accepts `state` and a map of typed questions with `type`, `instructions` and kind-specific `criteria`. Argon’s legacy converter emits different fields and flattens answers, losing the IDs and usage the collector needs. GLiDE runs one forward pass per question and length-sorts prompts into padded-token micro-batches. Shared state saves wire bytes and preserves an evidence group, while each pass still reads that state. [Model card](https://huggingface.co/fastino/GLiDE-9B) |
| Set `GLIDE_TOKEN_BUDGET` and `GLIDE_MAX_LEN` in the container | Pass `token_budget` and `max_len` explicitly to the in-process loader. The pinned loader takes keyword arguments. The published environment knobs are for the HTTP server. BF16 and native decision inference are the comparison baseline. [Runtime source](https://huggingface.co/fastino/GLiDE-9B/blob/ab54df5acba0eebf7df45560ffdaacd64e32df3b/glide/model.py) |
| 18 s boot and 70–220 decisions/s | Fastino reports on an RTX PRO 6000, including 15.90 GB of BF16 weights on disk and 18.92 GB peak over its test mix. A 24 GB L4 is plausible. Packing 5–16 prompts is a rough arithmetic example for 1–3k tokens at a 16,384 padded-token budget. L4 compatibility, kernel path, model loading, token distribution, memory, and batch throughput all need measurement. [Fastino’s measurements](https://huggingface.co/fastino/GLiDE-9B#hardware-and-memory) · [Cloud Run GPUs](https://docs.cloud.google.com/run/docs/configuring/jobs/gpu) |
| CUDA 12.4 Ubuntu 22.04 image with Python 3.12 | Use a digest-pinned Python 3.12 / CUDA 13-compatible image and the repo dependency contract. Fastino validates CUDA 13 wheels with a 580+ driver and lists `flash-linear-attention` as the fast path. Google currently documents driver 580.x for the L4. Verify CUDA and kernel availability and fail the canary if it silently drops to the slower path. Record the model revision, image digest, driver, and pins. [Fastino requirements](https://huggingface.co/fastino/GLiDE-9B/blob/ab54df5acba0eebf7df45560ffdaacd64e32df3b/requirements.txt) · [Dependency policy](22-dependency-and-reproducibility-policy.md) |
| Bake the weights into the image and keep a shared writable Triton cache on GCS FUSE | Start with small runtime image layers and a read-only regional GCS mount for the pinned weights. Google prefers GCS for models over 10 GB. Use GCS object APIs and generation conditions for manifests and results. Start Triton with an execution-local cache. Compare cold compilation against a versioned cache archive only if profiling shows a material time or cost difference. Cloud Storage FUSE lacks concurrent write locking. [GPU job guidance](https://docs.cloud.google.com/run/docs/configuring/jobs/gpu-best-practices) · [FUSE limitations](https://docs.cloud.google.com/run/docs/configuring/instances/cloud-storage-volume-mounts) |
| GitHub Actions `--wait` or a Cloudflare webhook and buffer | Launch asynchronously and reconcile from a later Actions run. GCS can hold the durable input, launch state, and results. This keeps the GPU fleet at zero between jobs and avoids runner waiting, per-question DO writes, callback credentials, and loss of an in-memory queue on eviction. [Cloud Run job execution](https://docs.cloud.google.com/run/docs/execute/jobs) · [Delayed Jobs](https://docs.cloud.google.com/run/docs/delayed-jobs) |
| About $0.63/month at four launches a day | A started task has a one-minute minimum. At four launches a day, 30 days, and one billable minute each, GPU alone costs about $1.34. With no remaining free CPU or RAM, Delayed Jobs compute costs about $1.87 before storage and builds. [Cloud Run pricing](https://cloud.google.com/run/pricing) |

## Budget and latency

On November 15 in Chicago, a CPU-only Virginia transfer probe fetched all 15,895,578,201
model bytes over Direct VPC and verified their SHA-256 hashes. It measured 75.99 seconds to
download and 79.69 seconds to hash. The subsequent L4 canary used the same pinned generations,
a 20 GiB ephemeral disk and eight parallel ranged readers. It downloaded in 43.21 seconds,
hashed in 45.02 seconds, initialized in 133.92 seconds total, and ran inference in 86.70 seconds.
It produced 158 structurally valid results from 158 questions. Peak GPU allocation was
18,933,681,152 bytes and peak host RSS was 16,867,889,152 bytes against a 16 GiB host limit.
Cold-start and memory headroom require further measurement before recurring use. At the Iowa/
Virginia regular L4 list rate, 220.64 seconds of processing implies about $0.0412 in GPU
charges, with startup/shutdown, CPU, RAM, disk, build, storage and transfer charges additional.
Actual billed cost and labeled accuracy are pending. A preceding retry failed on a Python
module-path packaging error and was settled.

A later regular Virginia L4 canary loaded directly from read-only FUSE with buffered reads and
`read-global-max-blocks=16`, without a disk copy. With the same 158 frozen decisions, 4 CPUs,
16 GiB, 300-second timeout and no retries, it loaded in 109.71 seconds, ran inference in 87.11
seconds and returned 158 structurally valid results in 196.84 seconds of processing. Peak GPU
allocation was 18,933,681,152 bytes and peak host RSS was 16,748,707,840 bytes. The host memory
margin remains narrow. All 13 model object generations matched the trusted manifest before and
after the run. FUSE does not pin object generations, and the run did not rehash the mounted bytes;
the earlier generation-pinned SHA-256 verification and pre/post checks do not rule out a transient
replacement. Actual incremental charges remain pending billing reconciliation.

On November 16, two additional regular L4 prototypes used the identical 158 inputs and settings.
The 6-CPU, 24-GiB bounded FUSE run loaded in 115.39 seconds and inferred in 88.73 seconds;
all 158 results passed structural validation. Process peak RSS was 16,952,311,808 bytes and
GPU allocator peak was 18,933,681,152 bytes. Sampled container memory was not a cgroup peak.
The 4-CPU, 16-GiB streaming prototype loaded in 115.95 seconds and inferred in 90.06 seconds;
all 158 results passed structural validation. Its kernel cgroup peak was 2,598,539,264 bytes
against a 17,179,869,184-byte limit; process peak RSS was 1,757,290,496 bytes and GPU allocator
peak was 18,936,318,976 bytes. The streaming prototype fetched generation-pinned objects in four
bounded concurrent readers, checked trusted 64-MiB slice hashes before copying weights to GPU,
and verified small files by SHA-256. Its slice manifest was derived from a previous whole-object
SHA-256 verification and baked into the immutable experimental image. The prototype was subsequently adapted into the repository worker as an experimental,
opt-in path described below. GPU allocator peaks do not include all driver allocations.

A separately authorized eight-reader streaming run used the same inputs and settings; its sealed
manifest differed only in the image digest. All 158 results, including all numerical values,
matched the four-reader streaming results exactly. Load fell from 115.954 to 90.382 seconds
(25.572 seconds, 22.1%); inference was 86.959 seconds and total local processing was 177.362
seconds. The kernel cgroup peak was 2,600,767,488 bytes and GPU allocator peak was unchanged at
18,936,318,976 bytes. This is one paired observation, not a performance distribution. The
64-MiB-slice loader allows eight parallel readers; its conservative retained payload bound is ten
slices, excluding transient copies and other memory. Local tests verified eight concurrent reads,
ordered reconstruction and rejection of nine readers; image CPU smoke tests passed.

The image digest was `sha256:387ef8f2dc4c8d2035ad7b72aa6278f679d2583733b2fc23fa9eba5c94ffe34e`.
Execution `citypods-decision-batch-xf6hf` succeeded in 3m14.53s; collection verified the output
generation and SHA-256 and created receipt
`ce25878dc25173fbfa6204b7f56aac0d74ad4f8664a9fd560ad7125ea1ad5faf`. The original Cloud Run job
spec was restored and verified. Before launch the $4 monthly gross project budget displayed $0.55
before credits, but billing can lag recent usage; actual incremental charges remain pending.

Further single-run comparisons used the same 158 frozen decisions, a Virginia L4, 4 CPUs,
16 GiB host memory, 64 MiB slices and otherwise matched inference settings. Each completed within
a 300-second timeout without task retries or a quota failure:

| Loader | Load | Inference | Kernel cgroup peak | Valid results |
|---|---:|---:|---:|---:|
| Matched eight-reader reference (`kp67r`) | 95.664 s | 88.289 s | 2,599,170,048 bytes | 158/158 |
| Sixteen readers (`99b4c`, same image) | 92.849 s | 90.538 s | 2,593,357,824 bytes | 158/158 |
| Eight readers, pinned double-buffer prototype (`vm9fn`) | 134.045 s | 87.821 s | 2,704,986,112 bytes | 158/158 |
| Instrumented repository reference (`bp2jg`) | 102.725 s | 91.841 s | 2,603,671,552 bytes | 158/158 |
| 16-slice prefetch prototype (`nlff9`) | 92.480 s | 88.988 s | 2,599,157,760 bytes | 158/158 |

The matched eight- and sixteen-reader runs used the same image; sixteen readers reduced observed
load by 2.815 seconds in this pair, while inference took 2.249 seconds longer. They had 153
bit-identical results; the five remaining outputs differed only in numerical confidence or NOUL
probability, with no answer-type change or 0.5 NOUL threshold crossing. The largest differences were
0.0077262 and 0.0038631, respectively. The pinned double-buffer prototype matched all 158 results
from the sixteen-reader run but did not improve load in this observation. The prefetch prototype
matched all 158 results from the instrumented repository reference. Its conservative raw-range
buffer bound was 25 slices (1.5625 GiB) plus overhead; this is a design bound, not measured
resident memory. All reported GPU allocator peaks were 18,936,318,976 bytes; those peaks exclude
other driver allocations. These are single samples, with startup variability and synchronous instrumentation, so none establishes a causal
speedup or justifies a production default. The prototypes are not part of the repository worker.

After final-image L4 and RTX collection, the guarded ledger recorded 21 attempts and $2.34 in gross
reservations, including two $0.30 RTX reserves, against a 23-attempt and $2.40 cap, with no
outstanding execution. Each L4 attempt reserved $0.09.
Reservations are accounting ceilings, not measured charges; actual incremental compute, network,
storage and build charges remain pending billing reconciliation. No quota increase is implied by
these experiments, and capacity or later availability is not guaranteed.

A paired prefetch comparison varied only the prototype's authenticated slice window (16 versus
32 slices), using eight range readers and the same L4 envelope above. The 16-slice run (`nlff9`)
loaded in 92.48 seconds with 2,599,157,760 bytes peak cgroup memory; the 32-slice run (`tgx47`)
loaded in 100.60 seconds with 3,633,790,976 bytes peak. Inference was 88.99 versus 88.44 seconds;
all 158 rows matched exactly. The 32-slice run showed no speedup and used about 0.96 GiB more
peak cgroup memory in this single comparison. Startup and network variability and synchronized
shard timing probes limit attribution. Both jobs were restored and verified. These prototypes are
not the repository loader and do not justify a production buffer choice.

A repository-integrated streaming canary on November 16 used the same 158 inputs, L4, 4 CPUs,
16 GiB and eight readers. The immutable image was
`sha256:56bd1a905b8fc8e34b451a088733dfb2dbd554beecbb0cc33fc924bf038e0c1f` and the execution was
`citypods-decision-batch-h65zr`. Its independently authenticated manifest pinned object generations
and slice hashes. Load was 93.15 seconds, inference 87.59 seconds and local processing 180.76
seconds. All 158 outputs passed structural validation; peak kernel cgroup memory was 2,602,553,344
bytes and GPU allocator peak was 18,936,318,976 bytes. Against the matched eight-reader prototype,
153 outputs were identical; five differed only in NOUL probabilities or confidence, without a
0.5 classification crossing. The largest absolute changes were 0.003864 and 0.007727 respectively.
The variation's cause is unknown. Collection verified the output and produced receipt
`a10cfd37ffdbf25cc4b5a6b78a69c9f1d3e19e28af8f88a125c82b6bafa7cac4`; the original job was restored
and verified. Incremental billing remains pending. This is a single L4 integration observation,
not a production or quality qualification. RTX PRO 6000 validation was subsequently run as
described below. A subsequent parser hardening change rejects non-UTF-8 headers; that source
change was not in this initial L4 canary image.

The post-review repository image
`sha256:1bcb37c637f10b61c2e2e632a592a766f845d646774ad46d6f4502fab1470624` contains the UTF-8,
odd-byte BF16 copy, failed-load cleanup and cgroup fallback fixes. Independent CPU smoke tested
module paths, both regional manifest hashes and the parser and byte-copy cases. On the same L4
inputs and envelope, execution `citypods-decision-batch-htq4r` returned 158/158 structurally valid
results, all bit-identical to the earlier repository L4 canary. Load was 104.082 seconds,
inference 88.177 seconds, local processing 192.279 seconds, and kernel cgroup peak 2,602,921,984
bytes. Collection verified the output and produced receipt
`dad3152e710ad3ebb426abf56b098fe184e30bc6309fb490ab1624da1ec84a1e`; the shared job was restored
and its full template verified. This is one successful final-image L4 observation, not a quality
or recurring-production qualification.

A subsequent Iowa RTX PRO 6000 canary used repository image
`sha256:bc6937f5687e795b08a041349e9abe82a8931830f4e9bd783281c455095f9842`, including the
post-L4 parser hardening. The image passed CPU smoke tests for its actual import paths, both
embedded regional manifest hashes and non-UTF-8 header rejection. The Iowa manifest bound each
object to independently verified generation and slice hashes; the regional manifest must remain
an authenticated trust root. With 20 CPUs, 80 GiB host memory and the same 158 decisions, execution
`citypods-decision-batch-rtx-n9qbq` loaded in 80.24 seconds, inferred in 38.68 seconds and returned
158 structurally valid results. The kernel cgroup peak was 2,741,825,536 bytes. Collection verified
the output and produced receipt
`364042926c57ca8f40d82a70497819d4d938529c3030a8ffee25deeb1d437467`. The L4 and RTX envelopes differ
in accelerator and host resources, so this is not an isolated GPU-speed comparison. Compared with
the repository L4 canary, 32 of 158 answers were bit-identical. None of the 122
NOUL decisions crossed 0.5, and none of the 12 choice or 24 integer score decisions changed.
Maximum absolute NOUL and confidence changes were 0.00781 and 0.01562, respectively; the cause
is unestablished. Quality and calibration and actual billed costs require separate analysis;
structural validity alone does not establish model accuracy. This remains an experimental path.
Subsequent source changes synchronized cgroup fallback updates, supported odd byte boundaries in
the BF16 sink, and cleared retained tensor owners on load failure. Those changes have offline tests
and were absent from the earlier GPU images. The hardened L4 and RTX canaries tested the rebuilt
source as described here.

A second Iowa RTX PRO 6000 canary tested the same post-review image
`sha256:1bcb37c637f10b61c2e2e632a592a766f845d646774ad46d6f4502fab1470624` as the hardened
L4 run, using the Iowa generation-pinned manifest and the same 20-CPU, 80-GiB envelope as the
first RTX run. Execution `citypods-decision-batch-rtx-wkpqh` returned 158 structurally valid
results, loading in 61.06 seconds and inferring in 37.96 seconds, with 99.03 seconds total local
processing. Peak kernel cgroup memory was 2,744,397,824 bytes and GPU allocator peak was
18,961,353,728 bytes. Collection produced receipt
`aff56035217d5b27c206d929a0a5b9d2964db36e697b990140463f6bffe88223`. Compared with hardened L4,
32 of 158 rows were bit-identical; no NOUL, choice or integer-score classifications changed.
Maximum absolute NOUL and confidence differences were 0.00781 and 0.01562, respectively.
The different host and GPU envelopes and single observations do not isolate performance causes
or establish quality or calibration; actual billed costs remain pending reconciliation.

The reusable `citypods/weight_streaming` package separates generation-pinned, authenticated GCS
range reads and safetensors validation from a model-specific sink. `citypods/judging/glide_stream`
is an opt-in GLiDE adapter, with independently authenticated manifests, synchronous copies, and
partial-model disposal on failure. Slice hashes can be derived offline only after validating files
against trusted whole-object hashes; the manifest itself remains a trust root. The existing local
model path remains the default. This experimental path needs further validation before recurring
or production use, including cost, failure recovery and model quality assessment.

Against the original 4-CPU FUSE results, streaming returned 153 of 158 results bit-identically.
The other five differed in NOUL probability or confidence; maximum absolute differences were
0.0038631 and 0.0077262 respectively. None changed the 0.5 NOUL classification or the 12 choice
and 24 score classes. The original generation-pinned disk-download and 4-CPU FUSE results were
identical for all 158. The 6-CPU FUSE results matched 57 of 158 original FUSE results exactly;
one of 122 NOUL outcomes crossed 0.5, with no choice or score class changes. Streaming versus
6-CPU FUSE matched 52 exactly and had the same one NOUL crossing. Maximum absolute NOUL and
confidence differences for both comparisons with 6-CPU FUSE were 0.0078119 and 0.0156238.
The cause of the numerical variation is unestablished; structural validity and agreement are not
quality or calibration qualification. FUSE generation checks before and after the 6-CPU run
matched all 13 pinned objects but do not exclude a transient replacement. Actual incremental
charges remain pending billing reconciliation.

Karpo 9B and 4B are Qwen3.5 family models with respective published BF16 weights of 16.8 GB
and 9.1 GB. Both completed a regular Virginia L4 canary over the same 158 frozen decisions. Karpo 4B
returned 158 structurally valid results, with 100.44 seconds of load, 103.06 seconds of
inference and 10.82 GiB peak GPU memory. Karpo 9B also returned 158 structurally valid results,
with 149.39 seconds of load, 109.34 seconds of inference and 18.0 GiB peak GPU memory. Its
285.53-second wall time leaves little margin under the 300-second task timeout. Structural
validation does not measure decision quality or calibration. Their native reader and
model-specific decision head require a separate experimental upstream runtime that is not
locked by this repository.
They share the `qwen` producer family with GLiDE and Perplexity Decider for the existing
independence rule. Karpo's 31B and 12B BF16 weights exceed or nearly fill L4 VRAM before
inference overhead. The maintainer limits live experiments to candidates with a credible
24 GB L4 path.
[Karpo 9B](https://huggingface.co/MachinePulseAI/karpo-decision-9B) ·
[Karpo 4B](https://huggingface.co/MachinePulseAI/karpo-decision-4B)

Google's current GPU-job guidance recommends concurrent Cloud Storage downloads for large
models. The successful canaries used a Virginia private bucket, Direct VPC egress with
`all-traffic`, Private Google Access, and concurrent ranged downloads to a 20 GiB ephemeral
disk. They verified pinned object generations and SHA-256 digests before loading. The earlier
FUSE-copy canary did not measure this configuration. Actual incremental network, disk, build,
and storage charges still need to be reconciled before recurring use.
[GPU job guidance](https://docs.cloud.google.com/run/docs/configuring/jobs/gpu-best-practices) ·
[Sliced downloads](https://docs.cloud.google.com/storage/docs/sliced-object-downloads) ·
[Direct VPC](https://docs.cloud.google.com/run/docs/configuring/vpc-direct-vpc)

For comparison, a separate image can place the pinned model weights in their own stable layers
and keep the image in a Virginia Artifact Registry repository. Cloud Run imports an image at
deployment and uses optimized container streaming. This can eliminate a repeated application
download, but Google recommends considering image-baked models primarily below 10 GB. GLiDE's
15.9 GB checkpoint requires measurement of image build, initial import, subsequent cold starts,
GPU loading and registry storage costs. Keep the runtime source and model revision pinned and
preserve integrity checks. A direct-to-GPU streaming option exists in Google's GKE/vLLM
documentation, but compatibility with GLiDE's custom typed readout and Cloud Run is unproven.
[Container and model trade-offs](https://docs.cloud.google.com/run/docs/configuring/jobs/gpu-best-practices) ·
[Registry pricing](https://cloud.google.com/artifact-registry/pricing) ·
[Run:ai streamer on GKE](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/persistent-volumes/run-ai-model-streamer)

On November 15 the approved Iowa L4 quota remained zero, while Virginia granted one L4.
Two regular Virginia canaries used the same 158 frozen decisions and a 300-second timeout.
The first reached inference approximately 289 seconds after the model bucket mounted and timed
out without a result. Its warning identified the PyTorch causal-convolution fallback. The second
used an instrumented worker and Cloud Storage FUSE buffered reads. It logged the beginning of
model loading, then timed out after 300 seconds without logging load completion. Both attempts
are settled in the admission ledger. The logs establish that model loading exceeded the second
task's limit. They do not isolate the exact operation inside the model loader. That attempt did
not complete within five minutes; the job template keeps the original mount.
The third canary copied the model from the mounted bucket to a 20 GiB ephemeral disk before
loading. Its copy did not finish before the 300-second timeout. It used buffered FUSE reads and
four file-copy workers, with a worker image derived from the second canary image. The logs show
the copy exceeded 264 seconds and do not identify a specific stall within it. The third attempt
is settled. The maintainer subsequently authorized seven additional GPU attempts, for ten total,
then one further eight-reader attempt, under the $4 gross monthly project budget. All eleven
attempts have been used. The successful GLiDE
and Karpo runs above used regular jobs only; no delayed-mode comparison or tag or moment
quality qualification is complete. Check project charges before another attempt.

On November 15, 2026, Cloud Run rejected the first job deployment at the non-zonal L4 quota
check. Cloud Quotas accepted the Iowa request for one L4 and denied it before any task was
launched. The project was eligible to submit the request and had zero allocation across the
five generally available L4 regions checked. Cloud Billing Console shows whether the linked
account is Free Trial or Paid. For a denied request, ask Cloud Customer Care or the account
team for a manual review with the request trace. If a different region receives quota first,
recheck the regional budget and keep model storage and the worker in the same region.
[Free Trial and Paid billing](https://docs.cloud.google.com/free/docs/free-cloud-features#how-to-monitor-and-manage-your-costs) ·
[Denied quota requests](https://docs.cloud.google.com/support/docs/checklists/plan-peak-capacity-event#request_a_quota_adjustment)

As checked on 2026-11-14, Iowa list rates per second are `$0.0001867` for a non-zonal L4 in both
modes. Regular Jobs list `$0.000018` per vCPU-second and `$0.000002` per GiB-second. Delayed Jobs
list `$0.0000126` and `$0.0000014` respectively. At 4 vCPU and 16 GiB those total
`$0.0002907` regular and `$0.0002595` delayed per billable second before free tier, about 11%
less gross compute for delayed. If the shared CPU/RAM free tier covers the run, the listed GPU
charge is identical. The fixed costs and model-load time are amortized by batching in either mode.
[Cloud Run pricing](https://cloud.google.com/run/pricing)

Google documents a one-minute billing minimum for both job modes, then 100 ms rounding. It
documents up to 12 hours of delayed provisioning before an instance starts. The queue time is
outside the billed container lifetime. At 120 executions of 60 seconds, usage is 28,800 vCPU-s
and 115,200 GiB-s, inside the regular free-tier equivalent of 240,000 vCPU-s and 450,000 GiB-s if
the billing account has that headroom. The free tier is pooled across projects. With this headroom,
both modes cost **$1.34 for GPU compute**. A regular execution submitted after filling a batch
gets the same GPU economics and avoids the preview's extra provisioning window. If CPU/RAM
headroom runs out, the delayed rate is cheaper for equal task lifetimes and retry counts.
[Cloud Run pricing and billable lifetime](https://cloud.google.com/run/pricing) ·
[Delayed Jobs](https://docs.cloud.google.com/run/docs/delayed-jobs)

| 30-day cadence, one task per launch | Seconds/task | GPU charge in either mode | Regular list compute | Delayed list compute |
|---|---:|---:|---:|---:|
| 1/day | 60 | $0.34 | $0.52 | $0.47 |
| 2/day | 60 | $0.67 | $1.05 | $0.93 |
| 4/day | 60 | $1.34 | $2.09 | $1.87 |
| 4/day | 120 | $2.69 | $4.19 | $3.74 |
| 4/day | 300 | $6.72 | $10.47 | $9.34 |

An Iowa G2 Spot VM in Google Cloud Batch is a lower compute-rate alternative. At the listed
`$0.402748/hour` for `g2-standard-4` (one L4, 4 vCPU, 16 GiB), it costs about $0.81 for 120
one-minute allocations before disk and other costs. It breaks even on compute at about 100 billed
VM seconds per run against a 60-second Cloud Run execution with free CPU/RAM. Startup, pulls,
preemption, retries and disks can consume that margin. Keep it as a benchmark candidate if usage
or actual Cloud Run costs justify a second deployment. The same file-based worker can run there.
[Spot VM pricing](https://cloud.google.com/spot-vms/pricing) ·
[Cloud Batch pricing](https://cloud.google.com/batch/pricing)

For scale, [review/53](53-judge-stack-tags-and-moments.md#capacity-and-reservations-at-800-meetings-a-day)
projected 7,200 tag subjects/day at 800 meetings/day. Covering that modeled volume with at most
1,000 decisions per execution would need eight daily launches, with a gross delayed-compute
floor of $3.74/month before storage, or $2.69 in GPU charges with free CPU/RAM. Fleet-wide coverage
depends on measured throughput, account-wide free-tier headroom and ancillary charges. Count
questions rather than API requests or files when sizing GPU capacity. At four
300-second launches/day, RAM alone uses 576,000 GiB-s. That exceeds the regular free-tier
equivalent even on an otherwise idle billing account.

About 15 GiB of weights in regional Standard GCS is about $0.30/month before shared free storage
versus roughly $1.45/month at Artifact Registry rates after its first 0.5 GiB. Budget separately for
the runtime image, model revisions, build minutes, GCS I/O and soft-deleted data, outbound result
bytes and logging. Google lists Cloud Run as eligible for the Google Developer Program credit for
Google AI Pro. Confirm the grant, redemption window, and linked billing account before launch, then
verify that the pilot SKUs actually draw the credit on the billing report.
[Storage pricing](https://cloud.google.com/storage/pricing) ·
[Artifact Registry pricing](https://cloud.google.com/artifact-registry/pricing) ·
[Cloud Build pricing](https://cloud.google.com/build/pricing) ·
[Google Developer Program benefits](https://developers.google.com/profile/help/benefits)

Use the maintainer's **$4/month gross envelope including ancillary GCP costs**.
Keep live runs manual. The authorized canary envelope was eleven L4 task attempts, all used, each
with a 300-second timeout and zero task retries. The original eleven reserved $1.02: ten at $0.09
and the 6-CPU run at $0.12. Ten later GPU tests bring the guarded ledger to 21 attempts and
$2.34 in reservations; no attempt is outstanding.
Reservations are not actual charges. Derive the
recurring attempt allowance only after estimating ancillary spend and measuring runtime. Before a
launch, reserve `max(60 s, task timeout) × gross rate × task count × max attempts`, including
ambiguous submissions until reconciled. Count manual launches through the same ledger. Reserve
across billing-window boundaries for jobs that may start in the next window. Use Cloud Billing
alerts as a secondary signal and check spend-cap eligibility for this project. Provider rates,
billing data, and ancillary charges can move, so the workflow allowance bounds its own launches;
the project budget does not automatically guarantee a spending cap.
[Billing budgets](https://docs.cloud.google.com/billing/docs/how-to/budgets) ·
[Cloud Run spend controls](https://docs.cloud.google.com/run/docs/jobs-cost-optimization)

The proposed recurring dispatcher checks eligible work hourly and submits one delayed batch when
the measured fill target is reached or the oldest item has waited 24 hours, whichever comes first.
Benchmark approximately 400 decisions per batch, subject to measured token and size bounds. Quiet
queues can run once daily; there is no fixed quota of daily launches. This aggregation and scheduling
are not implemented by the manual canary path. Keep the oldest enqueue time across producer runs,
skip empty queues, and enforce one outstanding execution and budget gates. The 24-hour target covers
enqueue to submission, subject to scheduler cadence. Delayed provisioning can add up to 12 hours,
followed by runtime and collection, so completion within 24 hours is not guaranteed without a
policy change. Record misses from cadence, allowance or capacity. Charge retries through
the same budget.

The final-image 158-decision observation estimates 400 decisions at
`104.082 + 88.177 × 400 / 158 = 327.3` seconds of processing, assuming linear inference and
constant load. At one execution daily for 30 days, this implies about 39,278 vCPU-s ($0.495),
157,111 GiB-s ($0.220) at delayed rates, and 9,819 GPU-s ($1.833): $2.548 gross compute,
or $1.833 if pooled CPU/RAM free-tier headroom covers the usage. Google's current delayed-rate
equivalents are 342,857 vCPU-s and 642,857 GiB-s; free-tier discounts are pooled across projects
on the billing account and must not be assumed unused. This is an estimate, not a measured
400-decision run; startup, retries, storage and build costs are excluded.

### GPU launcher: inference-time diagnosis, cache modes and model calibrations (measured 2026-11-17)

The reusable launcher is `citypods/gpu_launch/` ([README](../citypods/gpu_launch/README.md)). It plans
the GPU, timeout and reservation from measured calibrations, seals the choice into the batch manifest
and starts the fixed Cloud Run job for that GPU. Producers, schedulers and the GitHub workflow are
separate work; they call `plan_and_launch`.

**Why inference was slow.** The frozen 158 decisions are short (44,282 prompt tokens; median 233,
p90 479, max 605) and the GLiDE checkpoint runs layers 12–23 twice (about 1.375 forward passes).
On a cold process the L4 spent 56 of the first 89 forward seconds in micro-batch 1 and the GPU sat at
0–6% utilization while `flash-linear-attention` compiled and autotuned kernels on the host.
`l2norm_fwd_kernel` autotunes 25–30 configurations for every new `NB = cdiv(tokens, 2048)` (a
16,384-token budget yields NB 1–8; a miss costs 12–15 s on an L4, 5–6 s on an RTX), and
`chunk_local_cumsum_scalar_kernel` re-tunes four configurations for every new batch row count
(0.6–4 s). The `causal_conv1d` PyTorch fallback is about 5% of warm L4 GPU time and is not worth a
dependency. Warm L4 time is about 55% tensor-core matmul at about 60% of peak.

**Cache modes** (GLiDE-9B, 158 decisions, inference seconds, fresh container; steady state with every
kernel already compiled is 30.8 s on the L4 and 5.7 s on the RTX):

| Mode | What ships | L4 | RTX PRO 6000 | Trust surface |
|---|---|---:|---:|---|
| `none` | nothing | 88 | 38 | none |
| `configs` | `config/fla/<arch>/*.json` in the image, `FLA_CACHE_MODE=fuzzy` | 36.9 | 9.9 | reviewable JSON |
| `archive` | configs plus a SHA-256-pinned compiled-kernel archive | 32.3 | 8.1 | executable GPU code |

The committed configs are 16 KB per architecture and came from one warm-up grid per GPU (40 shapes,
197 s on the L4 and 98 s on the RTX). Fuzzy mode applies a config tuned for one numeric key value to
any other, so an unseen shape costs one compile, not an autotune sweep. They transfer across models of
the same family: GLiDE's configs cut Karpo 4B's cold overhead from 16.5 s to 1.0 s on the L4 and from
11.8 s to 0.8 s on the RTX. The archive adds only 4.6 s (L4) and 1.8 s (RTX) per launch, about a
thousandth of a dollar, so `configs` is the default and the archive stays an opt-in tier whose cubins
are treated as code: deterministic, pinned in the manifest, verified before extraction, written only
by a warm-up identity. A warm-up grid that missed NB 3, 5 and 7 left exactly the compiles it predicted;
the shipped `qwen_fla` grid sweeps every NB up to the budget and batch row counts 1–32, and the real
batch then ran at steady state with only a 0.6–0.9 s cumsum retune for 44- and 74-row batches.

**Startup and L4 versus RTX break-even.** Execution wall time minus worker time (container start, image
pull, GPU provisioning) was a median 24 s on the L4 (20–47 s over 10 runs) and a median 104 s on the RTX
PRO 6000 (36–120 s over 8 runs), so `startup_seconds` is 24 and 104 and an RTX run carries about $0.09
of startup before any work; list rates treat the whole wall time as billed, and billing reconciliation
will show whether provisioning is charged. A 474-prompt batch of 397,815 real tokens (410,870 padded,
about 840 tokens per prompt) took 81 s to load and 230 s to infer on the L4 (1,787 padded tokens/s) and
57 s to load and 40 s to infer on the RTX (10,389 tokens/s, 5.8x). At list rates ($0.000291/s L4
including its 4 vCPU and 16 GiB, $0.000885/s RTX including 20 vCPU and 80 GiB) that is about $0.10 on
the L4 against $0.18 on the RTX. With the calibrated medians the RTX becomes strictly cheaper only from
about 1.6 million padded tokens a launch (about 2,000 prompts of this size) and the planner moves to it at
1.3 million, where it costs within 10% of the L4; it is faster at every size. RTX token budgets of 16,384,
32,768 and 65,536 ran 10,389, 10,660 and 10,985 padded tokens/s with 3.3%, 5.9% and 12.1% padding, so
effective throughput does not improve and the warm-up grid grows to 174 s and 368 s; the budget stays 16,384.

**Other models** (backbone-only forward timings on synthetic prompts through the transformers runtime,
bf16; warm tokens/s with cold overhead in parentheses; the decision readout and GLiDE's recurrence are
not included, so compare ratios, not absolutes):

| Model | Family | L4 | RTX PRO 6000 | Note |
|---|---|---:|---:|---|
| LiquidAI d1-3B | LFM2 hybrid convolution | 7,557 (0.5 s) | 49,319 (0.3 s) | precompiled kernels |
| Karpo 4B | Qwen3.5 + fla | 3,950 (16.5 s) | 23,817 (11.8 s) | configs reduce overhead to 1.0 / 0.8 s |
| Karpo 9B | Qwen3.5 + fla | 2,576 at budget 8,192 (29 s) | 16,155 (12.1 s) | L4 ran out of memory at 16,384 |
| Karpo 12B | Gemma 4 | does not fit | 9,318 (0.6 s) | 22.3 GiB of weights |
| Copernicus-31B | Gemma 4 dense | does not fit | 3,804 (0.7 s) | 58.2 GiB; peak 75.7 GiB |
| S1 26B-A4B | Gemma 4 MoE | does not fit in BF16 | 12,654 (0.8 s) | transformers runtime; INT4 L4 path not measured |

The fla findings are specific to the Qwen3.5 family; Gemma-family and LFM2 models carry under one
second of cold overhead, so they need no warm-up. Weight loading is now the dominant fixed cost for
large models: loading through the GCS FUSE mount ran at about 50–125 MB/s (82 s for the 3B, 228 s for
the 12B, 501 s for the 31B), against about 190–280 MB/s for the authenticated streaming loader on
GLiDE. A streaming sink for other model families is the next lever (a 31B model's load is about
$0.44 of a $0.47 run). The planner uses the median load for cost and the p90 for the timeout and
reservation; calibrations with fewer than five loads inflate the worst one by 30%.

**Planner behaviour** (list rates, `configs` cache, ceiling 3,600 s): the L4 is the cost-efficient
default for any model that fits it. The planner moves to the RTX at 1.3 million padded tokens for
GLiDE-9B and 1.9 million for Karpo 9B, whose 8,192-token L4 budget halves throughput; Karpo 4B and d1-3B
stay on the L4 past 4 million tokens. Models that do not fit the L4's 22 GiB run on the RTX only. A
53,000-token batch costs $0.04 (GLiDE on the L4) against $0.17 on the RTX, and a 411,000-token batch
$0.10 against $0.20. Copernicus-31B costs $0.63 in one launch for the same 411,000 tokens, 90% of it load
and startup. A long load makes one longer launch cheaper than several, which is why the default ceiling
is the launcher's 3,600 s limit and lowering it is how an operator caps worst-case reservation (a 900 s
ceiling makes the 31B model infeasible).

**End-to-end check.** The CLI (`scripts/gpu_launch.py launch`) planned, sealed and launched the frozen
batch on a real L4 Cloud Run job through the admission ledger under a separate `launcher-eval` window,
with the job verified against the plan, the timeout overridden per execution, the committed configs
applied by the worker, and the result collected into a receipt. Both GPUs completed 158 of 158 valid
decisions (L4: 98 s load, 36 s inference, 158 s wall; RTX: 68 s load, 11 s inference, 212 s wall).

**Not measured.** Quality and calibration of any model; the decision readouts and native runtimes of
Karpo, S1 and d1-3B (timings are backbone-only); an INT4 path for S1 or Karpo 31B on the L4; delayed
launches; a generic streaming loader; GPUs other than these two; billing, which is list price only and
pending reconciliation.

## Producer and worker contract

- **One logical item per decision.** Use a bounded T1 evidence window and the existing tag
  `SUPPORTED` rubric for tags. For moments, use T1 quote context for support, safety and usefulness.
  Keep all eligible quotes for a best-of-meeting comparison in one choice question. Group multiple
  question rows under the same state for transport only when they
  genuinely need the identical evidence chunk and grouping serves a purpose, such as preserving
  a matched benchmark comparison. Never combine unrelated chapter/meeting excerpts into shared
  state. Questions that depend on an earlier answer become a later producer pass. Cross-request
  GPU packing stays in the model runtime.
- **Stable identity.** Use versioned UTF-8 JSONL with one row per logical item. Fields are
  `schema_version: 1`, `item_id`, `task`, `episode_uid`, `subject_id`, `question_id`,
  `tier`, `prompt_version`, `evidence_digest`, `state` (exact evidence string), and
  `question` (`type`, `instructions`, and criteria for choice and score). Choice rows also carry
  `subject_ids`, the option-letter-to-candidate map for evaluation. Canonical serialization uses
  sorted keys, compact separators, UTF-8 without ASCII escaping, and finite numbers only.
  `item_id` is SHA-256 hex over the canonical row without `item_id`. This leaves a stable
  comparison key across models and changes it when the actual prompt or evidence changes. Model
  revision and runtime settings live in the batch manifest and form a separate result identity.
- **Native mapping.** Pass only `state` and `questions: {item_id: question}` to GLiDE. Keep the
  rubric in `instructions` and the exact evidence in `state`. Join answers by ID. The v1 pilot
  accepts `noul`, ordered `score`, and single-select `choice`. Preserve `noul` as P(yes). For the
  moment safety question, yes means unsafe or unfit to publish. Preserve forward and reversed
  choice orders. Add a shared-state envelope only when a producer demonstrates a transport gain.
- **Results.** One result row per requested ID, in request order. Fields are
  `schema_version: 1`, `item_id`, `status` (`ok`, `invalid_input`, `too_large`, or
  `retryable_error`), and for success a typed `answer` and optional `input_tokens`. Preserve
  `noul` probability, a zero-based ordered `score` or a selected `choice` key, with optional
  confidence, distribution and expected level where applicable. Validate bounds, exact
  distribution keys, and finite numeric fields. Unknown, duplicate, or missing IDs invalidate
  publication. Only a verified output with the complete expected ID set enters evaluation.
- **Size policy.** Treat 500–3,000 tokens per prompt as a working distribution. Measure the full
  tokenizer-rendered prompt, including rubric, choices and framing. Use a provisional 4,096-token
  hard cap for this workload and test 4k, 8k and 16k padded-token budgets on the L4 before choosing
  one. An oversized question gets `too_large`; preserve it for coverage accounting or a later
  evidence recipe. Also bound compressed and expanded bytes, rows, and estimated total input per
  batch. Start with the frozen set, then scale the representative performance replay up to
  500–1,000 questions only after smaller runs show fit and time headroom. Measure peak host memory
  as well as VRAM. A system or OOM error fails the attempt visibly and stays eligible for
  explicit retry under the allowance.
- **Evidence ownership.** Use public transcript excerpts and versioned prompt definitions.
  Keep truth labels separate from model inputs. Persist raw prompts and replies only in private,
  expiring pilot objects and report aggregate counts in Actions. For future live imports,
  recheck candidate and evidence identity before applying any row to the owning judge lane.

## Asynchronous transport

1. **Produce.** An Actions job exports validated rows, sorted by item ID. The uploader makes a
   create-only request object per bounded chunk in `pending/`. Multiple producers and Actions
   reruns converge by content identity. Each producer can exit after its upload. Initially the
   manual workflow can act as producer, dispatcher, or collector on separate runs.
2. **Seal and reserve.** A single authorized dispatcher reconciles prior executions before
   admission. It drains oldest eligible chunks for one model revision and runtime settings
   into a manifest with input object generations, SHA-256 hashes and counts, sorted unique IDs,
   model revision, runtime image digest and knobs. Manifest identity hashes that canonical
   content. Use GCS creation and generation-matched updates for a persistent dispatch state
   and allowance reservation. Seal only nonempty batches. The pilot allows one outstanding
   launch across dispatcher invocations, including a delayed execution awaiting provisioning.
3. **Launch.** Persist a unique attempt and reserve spend before calling Cloud Run. Send only
   the manifest ID and attempt ID to the fixed job via approved overrides and record the
   returned operation/execution identifiers. The pilot CLI path uses `gcloud beta run jobs execute
   --async` with `--no-delay-execution` for regular or `--delay-execution` for delayed. Both use
   the same job and only override those IDs. Record the explicit mode with each reservation.
   [CLI reference](https://docs.cloud.google.com/sdk/gcloud/reference/beta/run/jobs/execute)
   If submission succeeds but acknowledgement is
   lost, hold the reservation, look for the matching execution and worker start/result
   marker, and require operator reconciliation where acceptance is still ambiguous. Never
   treat lack of output as proof that launch did not happen. Enable one task, parallelism
   one, explicit task timeout, zero automatic task retries, and no automatic regular fallback.
4. **Run and publish.** The task accepts IDs only, reads generation-pinned input from configured
   bucket paths, and loads the reviewed model with vision disabled. Before model load, check
   for a committed output and claim the attempt with its execution ID. Validate and upload
   a local complete compressed result file at an attempt-specific key, then create a completion
   manifest containing the output generation, digest, expected count, and timings. Use generation
   preconditions and verify identity on a precondition miss. Create a single chosen result for
   a batch via the dispatcher’s state compare-and-swap. A stale attempt cannot replace it.
5. **Collect.** An independent Actions run verifies the manifest, digest, schema and one-to-one
   IDs and writes an immutable evaluation receipt keyed by batch/result identity. A crashed
   collector can repeat the import. A failed execution without a good output remains
   unresolved until reconciled, then may get a new attempt under the allowance. Capture
   request age and terminal row errors, and retry genuinely transient rows in a new child
   manifest if needed. Propose a 14-day raw retention window and retain aggregate reports
   without evidence text. Reconcile and archive receipts before their raw inputs expire.
   [GCS request preconditions](https://docs.cloud.google.com/storage/docs/request-preconditions)

Use GitHub OIDC federation tied to numeric repository and owner IDs, the trusted main ref, and the
approved workflow or environment. Scope identity by operation: producer can create input chunks,
dispatcher can seal/reserve and run the named job with overrides, Cloud Run reads inputs and weights
and creates outputs, and collector reads results and writes receipts. Verify permissions for execution
lookup and job overrides explicitly. The provisioning identity owns deployment separately. Pin Actions
and review the model license and notices before copying the weights. The wrapper loads only a reviewed
revision and accepts plain text rather than image or URI inputs. Supply credentials only to authenticated
cloud steps. [Google federation guidance](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-deployment-pipelines) ·
[Cloud Run IAM](https://docs.cloud.google.com/iam/docs/roles-permissions/run) ·
[Fastino license](https://huggingface.co/fastino/GLiDE-9B/blob/main/LICENSE)

## Implementation handoff

The first PR exercises A and the explicit-manifest canary path in B and C offline. The
[operator runbook](../workers/decision-batch/README.md) covers project setup, scoped IAM and WIF,
runtime dependency and model pins, and the two launch modes. The `decision_batch_pilot` CLI
prepares the existing frozen set, reserves a launch, and collects a generation-pinned result.
The Cloud Run gate starts off and accepts only manual dispatches on main with a protected
GitHub environment. The maintainer authorized eleven one-task L4 attempts under $4/month gross;
all have been used.
The repository launcher retains its existing nine-attempt, $0.09-per-attempt guard; later
prototypes used isolated guarded launchers and did not extend it. The later guarded ledger
records 21 attempts and $2.34 in reservations, as detailed above. Reservations include ambiguous
submissions. Completed canaries used one-task L4 jobs in Virginia and RTX jobs in Iowa.

The offline replay establishes contract and state-machine behavior. The Linux GPU lock is
separate from ASR and preserves the upstream CUDA 13.0 baseline. Image and GPU canary
evidence, measured prices and archived/holdout quality remain rollout gates. The manual canary
uses explicitly selected work and can replay a different launch mode as its own manifest.
Scheduled export, multi-producer chunk discovery, expiry and autonomous admission stay with
the recurring-shadow decision. Keep the admission ledger and receipts beyond raw-object expiry.

| Slice | Proposed files and implementation | Evidence required before advancing |
|---|---|---|
| A · Offline contract, workflow and worker · Terra | `citypods/judging/decision_batch.py` converts frozen tag and moment `Item`s into stable v1 rows. `scripts/eval_decision_batch.py` exports `frozen_units`. `workers/decision-batch/run_batch.py` consumes bounded gzip JSONL with a fake-model test seam. Manual-only `.github/workflows/decision-batch.yml` rehearses production and worker consumption and previews both launch modes. The workflow's cloud job is disabled. | Deterministic IDs, exact evidence/rubric, gold-free payload, all three question kinds, native-key round trip, malformed replies and complete output from the frozen exporter-to-worker replay. |
| B · GCS and Cloud Run transport · Terra | Add `citypods/judging/decision_batch_transport.py` and its tests. Wire independent upload, seal, launch and collect paths into the workflow using the same launch command builders for regular and delayed. Develop against fake object storage and fake Cloud Run. | Test repeated workflows, simultaneous dispatch, empty/oversized batches, lost acknowledgement, partial publish, wrong generation, replayed collection, expired work and allowance exhaustion. |
| C · Pinned L4 runtime and capped canary · Terra | Package `workers/decision-batch/` with image, job descriptor and runbook. Use review/22 to settle the GPU dependency lane (`pyproject.toml`, `scripts/compile_constraints.sh`, `scripts/python_lanes.py`, generated constraints as needed) before building. Maintainer supplies the project, WIF provisioning, quota and credit verification and approves the live envelope. | Run matched regular and delayed GLiDE-9B L4 canaries. Record queue, load, first batch, inference and end timings separately, peak GPU/host memory, real token histogram, validated decisions/s, charges and cost per 1,000 valid decisions. |
| D · Qualification and optional recurring shadow · Terra | Extend only the pilot workflow and evaluation report after canary evidence. Use frozen public controls and a meeting-disjoint labeled set. Persist matched results for GLiDE and saved Gemini/OpenRouter outputs where exact evidence and rubric align. | Compare coverage, precision, recall, Brier score and reliability, order/wording stability, and disagreements by context tier and producer family. Use conversation-grounded hard negatives such as passing mentions and near misses. Report sample sizes and meeting-clustered uncertainty. Define the acceptable error/coverage trade-off with the maintainer before any vote or recurring launch. |
| E · Live judge or tag prefilter · Future design | Revisit `citypods/judging/runner.py` and `families.py` for integration only after qualification. Live ownership, pending semantics, family order, and rollback belong in the L3 follow-up. | Demonstrate incremental coverage, acceptable end-to-end lag and cost, and compliance with the review/49 graduation rules. Disable new batch admission on rollback and retain receipts for already collected results. |

A checked-in `evals/judge/gold.json` has synthetic truth and planted controls. The live tag and
moment probe files are currently empty. Use archived human labels with matching evidence as a
separately reported baseline and use a small fresh blind holdout to corroborate it. Review/49
documents issues with old labels. Exclude mismatched rubrics, missing evidence and uncertain labels
from accuracy metrics. Use unlabeled real cases for coverage, stability and agreement. Freeze
separate calibration and holdout sets by meeting.
For model comparisons, match item IDs, evidence and rubric, and record the actual wire layout. If
the Gemini/OpenRouter comparison uses the production layout with evidence in the instructions,
run that layout on GLiDE as a paired control before attributing a quality difference to the model.
Report unavailable and oversized rows against the original sample denominator.

For future fixed-taxonomy tagging, GLiDE `choice` is single-select. Run one calibrated binary
question per plausible tag and permit zero or many accepted labels. Measure recall lost in any
candidate narrowing and count full fan-out in the GPU budget. Measure end-to-end savings against
the current tagger and use deterministic transcript alignment or the existing tagger to recover
a timestamped verbatim span before a proposed tag enters the current evidence and judge path.
Review/58 §12.8 and [#2675](https://github.com/BashfulBits/city-meeting-podcasts/issues/2675)
remain the proposal for a prefilter experiment.

### Maintainer decisions (2026-11-14)

| Decision | Chosen scope |
|---|---|
| First workload and model | Shadow validation of tags and moments using GLiDE-9B. |
| Source of truth | Archived human labels plus a small fresh blind holdout. |
| Eventual role | Qualify toward an alternate anchor under per-entry family rules. Keep later open weights possible where they add diversity or improve results. |
| Gross allowance | Up to $4/month including storage and builds. |
| Launch | Submit a delayed batch at the measured fill target or 24 hours from oldest enqueue; benchmark about 400 decisions. Quiet queues can run once daily. Allow up to another 12 hours of provisioning. Disabled pending the explicit gates above. |
| First implementation handoff | Offline contract plus a disabled Cloud Run workflow and worker. |

Track the development-ready slices as issues when agreed, then update the design index. Record
the measured envelope and a changelog fragment when runtime slices ship.

## Karpo Cloud Run staging and failover (L3, 2026-12-03)

This contract supersedes the GLiDE proposal above for new Karpo work. The shipped legacy
canary and historical sections above retain their original meaning. Model evaluation is in
[review/60](60-open-weight-decision-model-evaluation.md) §§8–9. L3 covers staging and explicit
tag failover mechanics ([GH#2960](https://github.com/BashfulBits/city-meeting-podcasts/issues/2960)).
Publication authority and broader task qualification are follow-ups.

### Selected direction: queue-driven 9B and 12B Delayed Jobs

Stage Karpo 9B FP8 as the Perplexity fallback and Karpo 12B FP8 as the Gemma option. Use Cloud
Run Delayed Jobs for both. This replaces recurring paired shadow sampling as the target operating
mode. Use bounded frozen canaries for qualification. In normal operation, each job must already
be assigned to the corresponding Karpo route in the dispatch ledger. The daily eligibility
check launches nothing for an empty queue. A 12B request does not activate 9B. The first live
workload is tags. Karpo 9B runs only for decisions explicitly routed to it by a manual
switchover or eligible alternate-route configuration during a sustained Perplexity issue.
A transient Perplexity failure alone does not create a Karpo claim. At the $8 recurring cap,
leave work pending and expose a budget hold. Reserve for ancillary spend before admitting jobs.

The Durable Object owns packet assignment, pending status and completion. A bounded
eligible-batch claim creates a stable batch ID and prevents the ordinary hosted API dispatcher
from claiming the same work. Reuse the protected Actions workflow as the bridge and GCS as the
owner of the launch reservation and result receipt. Admit at most one nonempty batch per model
per UTC day, and keep at most one outstanding execution per model. Both model slots share the
same atomic budget reservation. Migrate the existing single-outstanding pilot ledger explicitly
before enabling recurring launches. Each model runs and loads in its own Cloud Run execution.
Expect 10–100 decisions per day initially. Preserve unclaimed work for the next eligible batch.

**Use Google's execution status.** Persist the fully qualified execution name from the existing
asynchronous CLI launch, then use `CloudRunLauncher.execution_state` and the Cloud Run v2
execution GET. Read the specific execution, never the Job's latest-execution summary. Match the
Job and manifest/attempt IDs. Extend the current terminal-only reader to distinguish delayed
start (no start time yet), running, terminal success and terminal failure/cancellation
from conditions and execution timestamps/counters. The protected workflow checks known in-flight
executions on a separate collector tick, such as hourly. Pending/running keeps the claim. Success
collects and verifies the receipt, then settles the original packets. Terminal failure ends the
attempt and returns retryable work to the next daily admission, subject to existing retry policy
and the shared cap. Unknown status or an API error leaves the attempt fenced. Keep the existing
lost-acknowledgement recovery for launches without an execution name. Use the provider's delayed
provisioning limit and the launcher's explicit task timeout. Queue age is for visibility, without
a combined local enqueue/provisioning/reclaim deadline or replacement launch triggered by age.

**Preserve bundled judge packets.** `judge:anchor` already sends a question map to Perplexity
through `DeciderBackend`, with evidence in each question and an empty shared state. Match that
packet boundary in the ledger and keep the same question IDs through collection. A Cloud Run
execution can contain several packets and load the model once. Within the execution, pack Karpo
requests by token budget and share evidence only across questions with identical evidence,
tier and compatible rubric/recipe. Keep different evidence contexts separate. Stage with one question per model input within the same GPU execution. The qualification
procedure below determines whether grouping should be enabled later. The evaluation favors shared-context grouping on chapters;
there is no result favoring many separate GPU launches. Chapter work remains outside the first
live rollout. First map 9B to explicitly routed tag work in `judge:anchor`. The proposed role
for 12B is a staged, explicitly routed reserve anchor in that same lane. Each
enabled lane must declare its supported question types, packet
limits and result shape, and keep the existing family checks. Mixed tag/moment packets need
separate packing before admission to a tag-only route.

**12B placement.** `judge:anchor` already uses typed decisions from Gemini Decision 1
and Perplexity Decider, following the former JEV path. Reuse the typed question IDs and
normalized answers, and add the Karpo batch adapter behind this producer seam. Keep 12B
`gemma` and 9B `qwen`. Gemini Decision 1 and Perplexity keep their routine traffic. 9B is the
explicit Perplexity substitute. Keep 12B staged as a reserve for an eligible family or capacity
gap, with explicit routing and an observed dry-run count before activation. The normal picker
chooses one anchor. This rollout does not add a second routine anchor vote.

For operational confidence, run small known-answer canaries through the full packet, DO claim,
Delayed Job, receipt, and DO settlement path. Drill an explicit 9B switchover and switchback on
bounded test packets. Repeat canaries occasionally or after a relevant runtime, identity or
checkpoint change, within the same daily and monthly limits. Use the existing evaluation as
model evidence. Operational readiness is established by the canary and drill.
Keep canary results out of ordinary judgments. Any future publication authority still follows
the existing task graduation and model-specific calibration policy.

A Gemma anchor makes Qwen eligible as a sibling for a Gemini-produced tag where Perplexity
would exclude its own Qwen family. Nemotron remains the first eligible sibling under the
current slots, and Qwen's later slot protects work Nemotron cannot judge. The eligibility
change alone adds no routine capacity. Check actual route headroom and uncovered work before
reassigning traffic. Keep the existing sibling and adjudicator roles.

P6 route leagues remain L2 in review/49 and review/11. The schema's `eligible_models` records
a bench entry and rejects dispatch while it is only eligible. The operational canary uses
explicit test admission. Do not depend on P6 promotion/demotion or redesign league eligibility
around Karpo. Any change to an active anchor route is reviewed configuration.

Select a GPU for each sealed batch using predicted padded input tokens, packing, fixed cold start,
measured throughput, available RAM/VRAM and worst-case spend. Reuse the planner and compare
qualified model/GPU pairs. Make predicted gross cost at Delayed rates the selection criterion
within the budget and time envelope. Reserve conservatively at the regular rate until the
Delayed reservation policy is validated. If no RTX profile qualifies, use L4 and retain the
overflow for future eligible batches. Do not widen the current 1,000-row launcher limit as a
side effect of model staging. Use the same model revision and precision across eligible GPUs.

Review/60 §8 estimates the regular 9B FP8 L4-to-RTX cost crossover at about 1,130 decisions
per launch (560k input tokens on that mix). The same startup and measured inference assumptions
at current gross Delayed rates give about 1,060. The 12B figures are about 2,200 regular and
2,170 Delayed, but compare FP8 L4 to BF16 RTX. Those numbers cannot qualify 12B FP8 on RTX.
Both FP8 model profiles presently calibrate L4 only. Before enabling automatic RTX selection,
run matched FP8 trials on both GPUs and test the boundary with the actual batch shapes. Above
1,000 decisions, also compare one RTX job against the actual split L4 plan, including repeated
load cost. Rates, context mix and cache state can move the crossover. Do not encode these
illustrative decision counts as dispatch thresholds.

Use structured batch and receipt telemetry first. Extend the existing dispatch stats and
operator run summary with per-model queue depth and oldest age, admitted/returned/invalid
decisions, actual GPU and selection reason, input tokens, provisioning/load/inference time,
failures and pause reason, reservation and estimated spend. Report billed charges separately
after reconciliation. Keep evidence, credentials and raw results out of these metrics.
Use the same DO packet rows and existing counter semantics for Queued, Done and Ingested in
`/v2/stats`. Keep the original LLM purpose and stable model identity across GPU choices.
Record ingestion once on admission and completion once when a validated per-decision receipt
is applied to the matching packet claim and its results are available to the producer. The
existing Queued, Done and Ingested units are packets. Report constituent decision counts as
separate telemetry. Google accepting a batch or reporting execution success does not complete
its constituent packets. Show claimed or provisioning packets under in-flight using the
existing distinction from queued work. Preserve the current per-lane summary and per-model
queue/route views. Where the report needs a joint model/lane counter absent from the response,
add a bounded rollup from DO admission and settlement events. Never count retries, model
alternates, or one Cloud Run operation as newly ingested decisions. Keep stats on the existing
bounded read path and verify exact-once counts through replay, failure and stale receipt cases.
Cloudflare AI Gateway can route a custom HTTP provider, but a Cloud Run Jobs launch returns
an operation while GPU work happens later against the GCS manifest. A gateway in front of the
launch would observe the submission only. Revisit it if a genuine HTTP inference endpoint
or a low-maintenance integration for asynchronous result metrics becomes useful.

[Cloud Run Delayed Jobs](https://docs.cloud.google.com/run/docs/delayed-jobs) ·
[Cloud Run pricing](https://cloud.google.com/run/pricing) ·
[AI Gateway custom providers](https://developers.cloudflare.com/ai-gateway/configuration/custom-providers/)

### Model selection and daily cost

- **Karpo 9B FP8 on L4** is the Perplexity fallback candidate. Both are in the Qwen family, so
  substituting 9B restores capacity but never adds a second Qwen vote.
- **Karpo 12B FP8 on L4** is the Gemma option for an L4-budget rollout. **Karpo 31B FP8 on RTX**
  is the quality-first Gemma option. Review/60 reports pooled tag scores of 0.687 and 0.752,
  respectively, and grouped chapter holdout F1 of 0.75 and 0.78. 12B had more false rejections
  on supported moments. Neither holdout tag result establishes a decisive lead over Perplexity.
  Both models occupy the same `gemma` family slot under the current policy. Family eligibility
  still depends on the producer and the other judges on each item.

The historical estimate below uses 30 executions of each selected model in 30 days. Its L4 job
used 8 vCPU / 32 GiB and
the full RTX job 20 vCPU / 80 GiB, with zonal redundancy disabled. Billable time has a 60 s
minimum. Use review/60 §8's measured model load and inference times (495 mixed decisions) in
`seconds = max(60, load + inference_at_495 × questions / 495 + other_instance_seconds)`.
The table sets other instance seconds to zero to isolate load and inference. Batches with a
different context mix, especially ungrouped chapters, can cost more. Small-batch rows are
extrapolations and cold kernel work may not shrink linearly.

| Questions per model per day | 9B L4 regular / delayed | 12B L4 regular / delayed | 31B RTX regular / delayed | 9B + 12B regular / delayed | 9B + 31B regular / delayed |
|---:|---:|---:|---:|---:|---:|
| 100 | $1.50 / $1.26 | $1.62 / $1.37 | $4.89 / $4.03 | $3.13 / $2.63 | $6.39 / $5.29 |
| 400 | $3.13 / $2.64 | $3.02 / $2.54 | $5.37 / $4.42 | $6.15 / $5.18 | $8.50 / $7.06 |
| 495 | $3.65 / $3.07 | $3.46 / $2.91 | $5.52 / $4.55 | $7.10 / $5.98 | $9.17 / $7.62 |

These are historical 8-vCPU/32-GiB estimates, not estimates for the selected 4-vCPU/16-GiB job.
The per-second gross rates used are $0.0003947 regular / $0.0003323 delayed (L4)
and $0.00088522 / $0.00072922 (RTX), including CPU and memory. At 495 questions the
two L4 models take about 600 model-active seconds per day. With all CPU/RAM covered by the
shared free tier, GPU alone costs $3.36/month for 9B + 12B or $4.00 for 9B + 31B. The
two-L4 pair saves $1.12/month in delayed mode at this workload before free tier, with up to
12 hours extra wait per execution. Serial delayed jobs can accumulate two provisioning waits.

Add storage, builds, requests and logging before comparing to $10. As a planning example,
40 GiB of regional weights at $0.02/GiB-month plus 5 GiB of runtime images at $0.10/GiB-month
is $1.30 gross monthly storage at the illustrative rates. Check actual regional bucket,
soft-delete and image usage, including old evaluation assets and actual credit redemption.
That illustration puts the 495-question regular L4 pair at $8.40 before other overhead and
the 9B + 31B pair at $10.47. A 31-day cycle adds about 3.3% to compute. At 400 questions,
holding 31 days of worst-case regular reservations at 420 seconds per L4 job requires
$10.28 for compute alone. The planner's timeout, paid startup, retry policy and reservation
accounting matter more than the nominal daily bill. Measure and reduce the workload or cadence
if the ceiling will not admit the desired schedule. Keep uncertain charges reserved and allow
any proposal to settle successful reservations downward only against auditable billing evidence.

[Cloud Run pricing](https://cloud.google.com/run/pricing) ·
[Delayed jobs](https://docs.cloud.google.com/run/docs/delayed-jobs) ·
[Cloud Storage pricing](https://cloud.google.com/storage/pricing) ·
[Artifact Registry pricing](https://cloud.google.com/artifact-registry/pricing) ·
[Google Developer Program benefits](https://developers.google.com/profile/help/benefits)

### K1 · Pinned worker, packet format and launch envelope

| Identity | 9B | 12B |
|---|---|---|
| Catalog model / profile | `karpo-9b-fp8` | `karpo-12b-fp8` |
| Route ID | `cloud_run_karpo_9b_fp8` | `cloud_run_karpo_12b_fp8` |
| Judge family | `qwen` | `gemma` |
| Hugging Face repository | `MachinePulseAI/karpo-decision-9B` | `MachinePulseAI/karpo-decision-12B` |
| Checkpoint | `0fb729874694e9a4928882eefb2cb1aa49b93735` | `664640316919ce368750b3e16cc263e927ac6e2b` |
| L4 Job | `citypods-karpo-9b-fp8-l4` | `citypods-karpo-12b-fp8-l4` |

- Build from `workers/decision-batch/Dockerfile`'s digest-pinned Python base and the compiled
  `constraints/decision-gpu.txt` closure. Stage a sibling `karpo.Dockerfile` with the fenced
  entry point, no evaluation inputs, and the audited Karpo source at
  `6600011eb5cf46232d056ec0717dc726146d29de`, tarball SHA-256
  `ba81470579aaae548c579acc230542eaca3779b492d8e1db2ddfcc9b04bdefb4`.
  Add `pybase64` to the decision-gpu extra and regenerate its constraints if it is absent.
  Import-test the locked closure on Linux. Record the resolved lock hash and built image digest
  in the deployment pin. No floating package, image, source or weight revision at launch.
- Reuse `scripts/derive_karpo_manifest.py` and the review/60 32 MiB slice layout. Verify source
  files against the pinned upstream snapshot, derive the authenticated slice manifest, and put
  it in private regional storage. Pin its object generation and SHA-256 in each immutable Job
  deployment, together with checkpoint, image digest, adapter recipe `karpo-tag-v1`, and GPU.
  Image digest and GCS generations are outputs of provisioning. Missing pins, a mismatch,
  unverified licenses or missing notices block deployment. Retain the Gemma notice.
- In `karpo_cloud_batch.py::main`, dispatch the two FP8 pins through
  `karpo_stream.load_karpo(fp8=True, workers=8, device="cuda", max_length=4096,
  token_budget=8192)` and the existing `KarpoAdapter`. Check local GPU/CUDA/FP8 support,
  checkpoint and deployment pins before inference. Keep `cloud_batch.py::run_cloud` as the
  manifest, attempt and generation fence and keep the legacy BF16 path intact. Reuse the
  existing per-item normalized result schema. No hosted server or runtime Hub download.
- Stage two fixed one-task, parallelism-one, zero-retry L4 Jobs in `us-east4`, 4 vCPU /
  16 GiB, non-zonal GPU. On 2026-12-03 the maintainer chose the smallest supported L4 shape
  instead of the previously planned 8-vCPU/32-GiB shape: streaming removed the large host copy,
  and the smaller allocation reduces the reservation. Compare the canary's load, inference and
  peak memory with review/60 Phase 1 and Phase 3; differences in reader count, input and cold
  kernels limit direct comparisons. Do not enable recurring use without adequate headroom and
  an investigated explanation for a material slowdown. Use `workers/decision-batch/job.yaml` as
  the template. Add a distinct
  L4 envelope to `gpu_launch/profiles.py` and profile data in `config/gpu_profiles.json`.
  Keep the legacy envelope and callers intact. Validate the selected envelope, fixed runtime
  service account and pins in `CloudRunLauncher.verify_job` before reservation. Launch with
  only manifest ID, attempt ID, delayed execution flag and task timeout overrides.
- Limits for one packet are 32 yes/no questions (tag `supported`, moment `supported` and
  `publishable`; moments added 2026-12-21 for the judge evaluation cohort) and 256 KiB of canonical UTF-8 request
  data. On 2026-12-03 the maintainer requested at least 128 LLM jobs per session and approved
  provisional limits of 256 packets, 256 questions, 2.5 MiB canonical input and 163,840
  estimated padded input tokens per launch. On 2026-12-04 the maintainer raised the question
  and row bounds to the existing 1,000-row launcher limit and raised the token bound to the
  existing 3,000,000-token launcher bound. The 2.5 MiB byte bound remains; the planner and
  budget reservation can admit a smaller FIFO prefix.
  Measure the larger envelope before enabling recurring admission; the 96-request matched
  profiles do not establish its runtime or memory headroom. Use `estimate_padded_tokens` on the
  rendered native requests. Enforce the existing 1,000-row launcher ceiling as an outer bound. Immediately
  before inference the worker enforces 4,096 encoded tokens per request and the 8,192
  microbatch budget; no truncation. Never split a packet across paid attempts. Reject an
  individually oversize packet visibly. Leave aggregate overflow queued in order.
- On 2026-12-03 the maintainer approved a paginated internal bridge so larger claims stay within
  the Cloudflare Free plan's external-subrequest limit. Export at most 16 payloads per request;
  reserve immutable result pages before writing at most 16 results, then durably mark each page
  complete. Final settlement checks every page and atomically changes job states. Retries must
  replay identical pages and reject conflicting content; retain the existing claim and spend fences.
- Add the Karpo call path to `plan_and_launch` / `plan_launch`, retaining defaults for
  legacy callers. Compare only qualified one-launch candidates, with zero cost tolerance;
  choose by gross Delayed cost, elapsed seconds, then stable GPU name. Price at the greater
  of 60 s and predicted billable seconds. Timeout is the existing 1.25× tail estimate rounded
  up to 30 s, capped at 3,600 s by the existing launcher limit. The maintainer approved the
  longer timeout on 2026-12-04; GitHub submits and reconciles asynchronously. Size the FIFO
  prefix against a conservative budget snapshot and recheck the atomic ledger before launch.
  Reserve at regular list rate for timeout plus 60 s of billable
  startup/teardown contingency. If the cap fails, shrink to the largest fitting FIFO prefix.
  Validate observed startup/teardown against this contingency before recurring enablement.
  Start with L4 only. RTX may enter the allowlist only with matched FP8 and region-specific
  cost, memory and throughput qualification; no static question-count crossover.
- For tags, `decision_batch.py::build_items` is the v1 question representation. Preserve
  the anchor's original `qid` in the map below rather than recomputing it from the v1
  `item_id`. Use existing canonical JSON and v1 rows; stages and result collection do not
  require a new chunk format. Score single-question native inputs initially in the same
  model execution. For any later tag grouping, compare the same frozen packets within one
  launch, share state only for byte-identical evidence and same tier/prompt version, and retain
  grouping only if all answers are valid, classifications at 0.5 agree with the single-input
  run, and both input tokens and elapsed GPU inference time decrease. Grouped chapters and
  non-tag traffic require a separate design.

### K2 · Dispatch and settlement contract

Update `citypods/judging/{backends,runner,families}.py`,
`citypods/compute/llm.py` and `config/site_config.yml`. Add a Karpo anchor adapter at `runner.py::_backend_for`, reusing
`JevBackend.parse` and the existing packet recipe/idempotency path. Its `InferenceJob` uses
an explicit single-model `llm_policy` for `judge:anchor`. In its payload reuse
`inputs.systemone.questions`, with a Karpo-only
`inputs.karpo = {schema_version:1, rows_by_qid:{qid: v1_row}}`. The two qid sets must
match exactly. Extend `llm.py::_payload` to copy that object as top-level `karpo` into
the durable B2 request for these two explicit model IDs. Reject those jobs on direct and
non-v2 paths. The ordinary `systemone` payload stays unchanged for hosted models. All rows are T1 `tag/supported` native `noul` rows; the typed question must
agree with its bound row as built from the same item. Pack tags separately before selecting
Karpo; mixed packets remain on existing hosted paths. Apply the existing producer and judge
family checks in `anchor_for` and recheck at import. Update pending recipe construction to bind
model, adapter recipe, and existing evidence/subject identities. Do not broaden ordinary model
order or make these routes eligible for the hosted HTTP executor. Add `dispatch_mode: cloud_run_batch` to the two entries in
`config/provider_limits.yml`. Pass it through `scripts/compile_llm_limits.py` into
`workers/llm-dispatch-v2/src/dispatch_limits.json` and `citypods/compute/llm_routes.json`;
update their consumers in `workers/llm-dispatch-v2/src/{routes,protocol}.js` and Python
catalog validation. Filter this mode at hosted admission and again at hosted execution. Start live admission disabled. Canary admission accepts only the deterministic
fixtures through the bridge seed action below. Canary job IDs and idempotency keys are derived
from the model, canary stage (smoke or envelope), and fixture packet index. The canary Worker
flag is independent of the live Worker flag, `DECISION_BATCH_KARPO_LIVE_ENABLED`. Neither
flag defaults on. A disabled route leaves existing claims collectible.

Extend `workers/llm-dispatch-v2/src/{index,coordinator}.js`. The bridge uses the one
existing coordinator and B2 object helpers. Add `DECISION_BATCH_BRIDGE_TOKEN` as a Worker
secret, checked with the existing constant-time bearer comparison before normal v2 auth.
Only the four POST endpoints below accept it, and those endpoints refuse ordinary producer
tokens. The protected GitHub environment holds the matching secret. All input IDs and models
are validated before a DO call. Never accept caller-supplied URLs or storage locations.

| Endpoint / coordinator RPC | Request and response |
|---|---|
| `/v2/decision-batches:seed-canary` / `enqueueBatch` | `{schema_version:1,model,stage,offset,digests,packets}`. Validate the pinned digest of the full ordered fixture digest list and the current page's payloads. Seed at most 16 packets per invocation, deriving IDs from their absolute fixture indices. Return normal accepted packet IDs. Reuse the exact request on a retry. |
| `/v2/decision-batches:claim` / `claimDecisionBatch` | `{schema_version:1,model,mode,offset}`, with mode `canary\|live` and offsets in multiples of 16. Returns `{status:"idle"\|"paused"\|"claimed",claim?,offset?,total?}`. Each claim page contains `claim_id,utc_day,model,mode,packets`; packets contain `job_id,request_digest,payload`. Fetch existing B2 payloads by server-owned pointers after committing the claim. A B2 read failure returns retryable error and the next invocation resumes the same claim. |
| `/v2/decision-batches:status` / `decisionBatchStatus` | `{schema_version:1,model}`. Returns the current claim header, phase, optional attempt/execution reference and packet count, with no evidence. A claim request re-exports an existing claim even during pause. |
| `/v2/decision-batches:settle` / `settleDecisionBatch` | `{schema_version:1,claim_id,model,action,attempt_id?,manifest_id?,execution?,receipt_id?,packets?,offset?}`. Result actions `finish_page` and `finish_pages` stage and finalize bounded pages; other actions and proof requirements are defined below. Response `{status:"applied"\|"replay"\|"stale"}`. Same claim/action/digest replay is a no-op. Conflicting replay is rejected. |

- Add two bounded singleton slots via `decision_batch_claims` in `_initSchema`, primary key
  `model`, with claim ID, UTC day, mode, phase, sorted packet binding JSON, attempt/execution
  identity and last applied operation digest. Initialize empty; no job rewrite or Wrangler
  namespace migration. Keep one last terminal claim per model for replay until the next claim.
  The additive `decision_batch_pages` table records immutable per-claim result pages and their
  completion state; clear a model's old pages only when allocating its next claim.
  Under `_transactionSync`, scan `job_models` by model in existing
  `(priority, created_at, job_id)` order. Use exactly one eligible model per Karpo job;
  duplicate model aliases or hosted alternatives on the packet are invalid.
- In the same transaction, mark chosen rows `leased` with `lease_token=claim_id`,
  `lease_route_id` equal to the Karpo route, and SQL `NULL` expiration and bundle ID.
  Dequeue through the existing job/model index and counter helpers. These leases are tracked
  only in the dedicated claim slots. Explicitly exclude their route IDs in hosted lease
  migration, packed registry hydration, reclaim, capacity and cancellation paths, including
  any SQL-to-JS null conversion. Generic poll stays pending while they are leased. Generic
  cancel/retire must report ownership and leave the claim intact. Use the same row-accounting
  wrappers as hosted enqueue/settlement. No evidence or raw outputs in SQLite or logs.
- Use an additive `jobs.decision_batch_mode` column (nullable, null for legacy rows) to
  distinguish canary and live jobs before export. Only the bridge seed endpoint can set
  `canary`. Normal ingress is `live` only when explicitly enabled.
- A claim with no feasible prefix uses `release_unlaunched` only after the bridge verifies
  there was no GCS reservation/submission for that claim. Bound retries at **two submitted
  attempts per packet total**, counting the first. A confirmed terminal failed/cancelled
  execution requeues claim members for the same explicit route if one attempt remains,
  otherwise marks them failed. A permanently malformed/oversize packet is failed with a
  bounded diagnostic before paid submission. The release action can include those rejected
  packet IDs/reasons while returning other packets to their former queue. No ingestion
  increment on either path. Budget hold releases unsubmitted eligible work to queued and
  blocks further admission for that model for the rest of the tick.
- Seal the v1 manifest with existing generation-pinned chunk refs. Add a Karpo settings
  object `{schema_version:1,claim_id,utc_day,model,mode,recipe,weights_sha256,bindings}`.
  Each binding contains `job_id,request_digest,questions`; `questions` is a map from
  original qid to `{item_id,evidence_digest}`. Sort packet bindings by job ID. Identical
  v1 rows may be sent once and referenced by several bindings only if the canonical row bytes
  agree. The manifest hash covers all bindings and transport guarantees. The bridge checks
  payload digest using `llm.py::_dispatch_request_digest` and the singleton fixed route pin; reject mismatched metadata before
  writing objects. On a split, keep the fitting FIFO prefix and return the suffix via
  `release_unlaunched` before fencing the retained subset. Changes to membership are refused
  once an attempt is attached, except that the bridge may release the entire bound claim
  after a GCS CAS verifies no reservation exists and fences the attempt ID in the existing
  `attempts` list. Reservation checks that list in the same CAS, so a concurrent reservation
  either wins and prevents release or loses to the fence. This terminal exception cannot
  retain or reject individual members; fencing an unreserved attempt charges no budget.
- `bind_attempt` sets the immutable manifest/attempt pair before invoking Google.
  `observe_execution` writes only the validated execution reference/phase for that pair.
  `finish` requires the selected GCS receipt ID and exact execution, attempt and manifest
  IDs. The bridge verifies `collect`'s v1 receipt, its result generation/SHA and exact
  question coverage and normalizes each successful packet as
  `{job_id,request_digest,output:{answers:{qid:{noul:p}}}}` with finite numeric
  `0 <= p <= 1`. A correct per-item non-success fails its entire packet with an explicit
  reason. A bad envelope, unknown/missing/duplicate qid or result tampering aborts settlement
  for the entire claim. `finish_failure` requires matched provider terminal failure or
  confirmed pre-submission rejection, with no successful answers. The bridge is the trusted
  verifier and supplies one terminal operation for the claim.
- For a valid `finish`, Worker writes each packet result to the existing
  `results/{job_id}/{claim_id}.json` B2 location before the transaction. Precheck the claim
  fence before storage and repeat it inside the transaction. Commit result pointers, terminal
  job states and counters together. Retry interrupted B2 writes with identical bytes. A stale
  claim cannot alter a result pointer. Reuse the normal poll/ack retirement path and factor
  common terminal bookkeeping from `_completeResults` as needed. Never apply hosted token
  quota or health side effects. `runner.py::_collect` uses the normal output/recipe matching
  path; canary recipes have no publication markers and cannot be consumed as judgments.
- In `stats`, expose `decision_batches.by_model[model].by_purpose["judge:anchor"]` with
  `queued,in_flight,done,ingested` and oldest queued age. Use the existing
  canonical counters' UTC rollup windows, adding counters only for these two routes. Maintain
  them on accepted enqueue, claim, return and terminal commit. Preserve the same conventional
  packet counts and existing response fields. On 2026-12-03 the maintainer removed the separate
  question counters: LLM Job counts provide the desired visibility without per-question state.
  Per-launch question limits remain resource-safety bounds. No scan
  of terminal history and no additional AI Gateway traffic.

### K3 · Bridge, billing fence and switchback

- Extend `.github/workflows/decision-batch.yml` and `scripts/decision_batch_pilot.py` with
  `karpo-tick` and `karpo-canary`. Use the protected main-branch workflow, existing Google
  WIF pattern, CLI version pin and scoped identities. Manual canary is separate from live
  admission. Hourly tick at minute 17 reconciles both model slots first and then attempts
  admission if the UTC day still has a free slot and live admission is enabled. Once one
  paid attempt is fenced, that model has used its launch for that UTC day. Derive the day
  again immediately before reservation. If the claim day no longer matches UTC, release the
  unsubmitted claim and retry under the new day. Late ticks can
  recover a missed daily run. Empty or paused ticks make no launch reservation. One model's
  unresolved execution cannot block the other except through the shared budget.
- The bridge controls both ledgers. Before launch write the DO binding, then the GCS
  reservation, then submit once. An interrupted DO binding without a GCS reservation is
  resumable with the same attempt ID. A GCS reservation with no acknowledgement is treated
  as possibly submitted even if the workflow died before sending it. Never issue a second
  submit for that attempt. Match by full Job plus manifest and attempt overrides via
  executions list/GET, or reconcile with explicit rejection evidence from Google. An empty
  list, age, 404, job deletion, CLI timeout or transport failure alone gives no clearance.
  A positive match attaches the execution name in both ledgers. An ambiguous match blocks
  that model and surfaces the reason.
  The Karpo launcher uses the authenticated Cloud Run REST API so an explicit Google 400, 401,
  403, 404, 409 or 422 rejection can be recorded in the GCS attempt and settled with
  `finish_failure` carrying `{rejection:{http_status}}` instead of an execution name. The
  reservation stays charged. Transport failures, malformed responses and other status codes
  remain ambiguous and never authorize a second submission.
- Extend `decision_batch_cloud.py::CloudRunLauncher.execution_state` via a Karpo status
  reader so legacy terminal callers keep their contract. Get the exact v2 execution name,
  check parent and override binding, and treat `completionTime` plus
  `Completed=CONDITION_SUCCEEDED` and one succeeded task as success. `completionTime`
  plus `Completed=CONDITION_FAILED` is terminal failure, labeled cancelled when
  `cancelledCount>0` or an explicit cancellation reason exists. Without completion time,
  `runningCount>0` or `startTime` indicates running, otherwise pending. Contradictory or
  unreadable state is unknown and stays fenced. Compare the receipt's short
  `CLOUD_RUN_EXECUTION` to the fully qualified name's final segment as well. Retain the
  slot until terminal state and DO settlement, even if the worker already wrote output.
  After verified success with corrupt/missing output, hold for operator reconciliation;
  an operator can mark the terminal result unusable and apply normal retry limits. Never
  age out a running claim. [Cloud Run v2 execution fields](https://docs.cloud.google.com/run/docs/reference/rest/v2/projects.locations.jobs.executions)
- Migrate `decision_batch_transport.py::{reserve_and_launch,collect,settle_failed}` at
  `dispatch/admission.json` from schema 1 to schema 2 using one generation-conditional
  write. Pause legacy billable launch and drain/reconcile the old `outstanding` before
  migration. Preserve `spent,attempts,selected` byte-for-byte as values. Replace
  `outstanding:null` with `outstanding_by_model:{}`, add `last_launch_utc_day:{}`
  and `reservations_by_attempt:{}`. Each attempt entry records model, claim ID,
  manifest ID, UTC launch day, mode, Job name, timeout, image digest, allocations
  (window → microdollars), optional execution name, state and terminal receipt ID.
  Slot pointers name the attempt IDs; a cleared slot retains the attempt entry.
  Keep K3 additions scoped to Karpo. Legacy offline
  format and receipts still work; old billable writers fail closed on schema 2 and remain
  disabled. Both Karpo slots reserve and mark the day in one shared CAS, retrying a CAS
  conflict by rereading and rechecking eligibility. Acknowledgement and terminal updates
  also merge by CAS, preserving concurrent changes to the other model. Pin the selected
  receipt using existing keys. Finalize a slot only after DO settlement succeeds, with
  idempotent replay after a crash in either store. Confirmed failures keep their reservation.
- Use integer microdollars. Canary usage debits a lifetime `karpo-canary` window at
  4,000,000 and records gross calendar-month charges as well. Recurring admission uses
  8,000,000 per month gross across both models, with a 2,000,000 default ancillary
  allocation inside the cap for storage/build/logging/egress. Higher verified ancillary
  projections reduce the execution allowance dollar for dollar; an unknown estimate blocks
  paid admission. Count each individual charge once in its applicable cap. For a launch,
  reserve the full compute charge in every UTC or America/Los_Angeles month touched by
  submission through submission plus 24 hours, the documented Delayed execution envelope.
  Carry unresolved reservations into new months before admitting more work. Store the
  immutable per-attempt allocations and charged windows. The initial implementation keeps
  terminal reserves charged; an operator may release an impossible window or lower a
  reservation only against auditable gross billing evidence via a CAS ledger adjustment,
  recording source, amount and attempt. No free-tier/credit offsets in admission. Recheck
  rates at staging, and hold paid work when observed spend or ancillary usage exceeds its
  envelope. This is an admission limit; billing remains the source of actual charges.
- At the selected L4 shape the regular reservation upper bound at the approved one-hour
  ceiling is `(3600+60) × 290.7 = 1,063,962` microdollars per launch. A smaller planned
  timeout reserves less; two 420-second reservations per day can still exhaust the recurring
  cap before month end. The earlier $2.63/month Delayed
  projection at 100 decisions/model/day used the larger shape and is historical. Smaller
  measured launch envelopes may leave more headroom. Always prefer a visible budget hold
  to relying on credits or assuming a short batch will finish early.
- Disable new launches via the existing cloud enable gate and separate default-off Worker and workflow settings for
  `DECISION_BATCH_KARPO_LIVE_ENABLED` admission variable. Leave the collector enabled.
  Switchback restores the prior route for new work, pauses new Karpo claims, and leaves
  accepted Cloud Run executions fenced until reconciled. To move queued Karpo work,
  cancel it with an explicit reason and let its producer replan with the restored model
  and fresh recipe. Already collected rows remain under their original model. Staging
  changes no live votes, rewrites no historical work and bumps no pipeline version.
  Preserve the upgraded admission ledger on rollback. An old worker deployment may be
  restored only after draining Karpo claims and queued jobs.

### K4 · Qualification, acceptance and handoff

#### Handoff: Virginia (`us-east4`) retention, cleanup and qualification (2026-12-04)

Implementation [#2974](https://github.com/BashfulBits/city-meeting-podcasts/pull/2974)
shipped with live admission disabled. The two Virginia (`us-east4`) 4-vCPU/16-GiB L4 delayed
smoke executions succeeded and were reconciled by the protected bridge: each returned the four
pinned verdicts reject, accept, accept, reject.

On 2026-12-04 the maintainer approved a **bounded exact-verdict gate** for these
fallback/reserve FP8 routes: `0/4` flips on the designated smoke set, `<= 2/135` (`<= 1.5%`)
near-threshold flips on the 135-item holdout set, and `<= 0.02` mean absolute probability
difference, reflecting normal FP8 batch-shape jitter. `decision-batch-canary` was also
updated to remove `required_reviewers` (retaining `main`-only branch protection, WIF,
live-off, and GCS budget fences) so scheduled `karpo-tick` runs reconcile unattended.

On 2026-12-05 both `us-east4` 128-job `envelope` canaries completed, settled cleanly, and
passed the bounded exact-verdict gate:
- **Karpo 9B (`citypods-karpo-9b-fp8-l4-sgp6t`):** `4m 19.47s` total (`99.88s` load,
  `126.10s` inference for `86,054` tokens, `10.48 GiB` GPU peak, `3.25 GiB` cgroup peak);
  `128/128` valid results, `4/4` smoke matched, `2/128` (`1.56%`) flips vs. Phase 3
  reference (`mean_abs_diff=0.00727`, `max=0.06625`); settled by scheduled `karpo-tick`
  run `47496950775`.
- **Karpo 12B (`citypods-karpo-12b-fp8-l4-cxs6t`):** `3m 51.2s` total (`114.49s` load,
  `92.25s` inference for `87,293` tokens, `13.16 GiB` GPU peak, `3.06 GiB` cgroup peak);
  `128/128` valid results, `4/4` smoke matched, `1/128` (`0.78%`) flip vs. Phase 3
  reference (`mean_abs_diff=0.01243`, `max=0.11578`); settled by `karpo-tick` run
  `47526545214`.

Based on these measurements, `config/gpu_profiles.json` promotes both `L4_KARPO`
calibrations from `estimated` to `measured`. Billing verification and the Cloud Monitoring
reconciliation hook are now done (below); the GHCR/HF hosting comparison remains open before
enabling recurring live admission. The user needs only LLM Job statistics, not counts of bundled questions.

On 2026-12-04 the maintainer initially explored moving Karpo L4 jobs to Iowa (`us-central1`,
routing merged in [#2994](https://github.com/BashfulBits/city-meeting-podcasts/pull/2994)).
However, Cloud Quotas denied `NvidiaL4GpuAllocNoZonalRedundancyPerProjectRegion` in
`us-central1` (`grantedValue: 0`) across both automated API and manual Console requests,
while `us-east4` holds an approved allocation of `1` and already has both Cloud Run jobs
(`citypods-karpo-9b-fp8-l4`, `citypods-karpo-12b-fp8-l4`) and Virginia manifest pins active.
In addition, Iowa's shared 5-GiB Cloud Storage free allowance ($0.10/month at $0.02/GiB-month)
is already consumed by existing Iowa storage. The maintainer therefore decided to keep Karpo
L4 in `us-east4`, revert `L4_KARPO` routing to `us-east4`, and clean up the unused Iowa
duplicate Karpo 9B/12B checkpoint copies (~38 GiB), unused Iowa manifest JSONs, and one-off
`r59-*` profiling Cloud Run jobs and Artifact Registry images.
[#2995](https://github.com/BashfulBits/city-meeting-podcasts/issues/2995) tracks the remaining work.

The user-provided 2026-12-04 live-cost report showed approximately $0.34 gross estimated:
$0.22 L4, $0.09 regular CPU/RAM, and $0.03 delayed CPU/RAM, with actual cost still $0.00 at
export. That day included the two 512-request profiles as well as the two smoke canaries;
their roughly 1,222 observed GPU seconds imply about $0.228 at $0.0001867/second. These
values agree approximately, not per execution or as a finalized bill. The user-authorized
profiling plus canary ceiling remains $14 gross, with the canary's separate $4 lifetime fence;
confirm the remaining reservation and ancillary headroom before any further paid launch.

Cloud Monitoring's `run.googleapis.com/container/billable_instance_time`,
`container/cpu/allocation_time` and `container/memory/allocation_time` were successfully
queried for the 9B Cloud Run job. These metrics are sampled each minute and may arrive up to
120 seconds later. A small rate-times-usage calculation can provide an estimate, not an exact
SKU bill or complete ancillary accounting. Keep the gross reservation fence; finalized Google
billing may lag more than a day and must be attributable before reducing reservations. The
maintainer does not want a large billing reconciliation system.

**Billing verification (2026-12-05).** The maintainer's by-SKU billing export for
2026-12-03..05 shows $1.44 gross, fully offset by credits ($0.00 net). The billed `us-east4`
rates match the constants the reconciliation uses: 3,485.24 L4 GPU-seconds billed $0.65 (186.7
µ$/s), 3,322.47 delayed vCPU-seconds $0.04 (12.6 µ$/s) and 13,289.89 delayed GiB-seconds $0.02
(1.4 µ$/GiB-s). Regular-job CPU/RAM from the profiles and canaries was $0.32 in `us-east4` and
$0.05 in `us-central1` (the CPU-only derivations). Storage was $0.28 (about 13 GiB-months
across Virginia and US regional buckets for the three days) and Artifact Registry $0.08;
operations, monitoring, and Virginia-internal transfer (318.8 GiB in from Google services, the
weight streaming) were free. With the rates confirmed, the maintainer accepted the Cloud
Monitoring estimate as the reconciled cost without a safety multiplier: after a successful
collection, `finalize_karpo` lowers the reservation to `min(reserved, rate × usage)`. The $8
gross monthly cap, under the roughly $10 monthly credit, is the headroom. Failed or
unreconciled executions keep their full reservation.
[Monitoring metrics](https://docs.cloud.google.com/monitoring/api/metrics_gcp_p_z) ·
[Billing export](https://docs.cloud.google.com/billing/docs/how-to/export-data-bigquery)

The publicly available 9B and 12B checkpoints are specialized MachinePulseAI decision models;
the container image is custom, packaging the pinned runtime, FP8 loader and Citypods adapter.
Before enabling recurring admission, compare a public digest-pinned GitHub Container Registry
image, source-hosted weights and, if licensed and supported, a weight-containing image with
regional streaming. Verify licensing, public-content safety, image availability, exact pins,
network charges, cold-start time and total GPU/CPU/RAM cost. Cloud Run imports images at
deployment; do not assume a registry pull per execution. These alternatives are unbenchmarked
and do not change the current pins.

**Hosting decision (2026-12-05): keep regional GCS streaming.** The maintainer closed the
comparison on analysis without paid runs. Any change could save at most the two checkpoint
copies stored then: 37.97 GiB at $0.023/GiB-month in `us-east4`, about $0.87/month.
- *Hugging Face at runtime.* The jobs use Direct VPC with `all-traffic` egress and Private
  Google Access, so internet downloads would need Cloud NAT at $0.045/GiB processed: about $1.71
  per day both models run. `private-ranges-only` egress would give up the network containment.
- *Weights in a public GHCR image.* Cloud Run reaches GHCR only through an Artifact Registry
  remote repository, which caches the image at Artifact Registry rates (several times GCS) and
  rejects layers over 9.9 GB.
- *App image only on GHCR.* Cloud Run already imports the image at deployment.

**Storage class.** `us-east4` per-GiB-month prices are Standard $0.023, Nearline $0.013,
Coldline $0.006 and Archive $0.0025, with retrieval fees of $0.01, $0.02 and $0.05 per GiB on the
colder three. Each launch reads its whole checkpoint, so a fixed colder class costs more at daily
reads. Autoclass, which charges no retrieval or early-deletion fees, is never worse and was
enabled on the `us-east4` model bucket on 2026-12-05 with Archive as the terminal class.

**Derived FP8 + Run:ai Model Streamer benchmark (2026-12-05).** Pre-quantizing the pinned BF16
weights to `float8_e4m3fn` reduces stored sizes from `16.79 GB` / `23.92 GB` to `9.88 GB` (9B) and
`13.03 GB` (12B) while producing bit-identical GPU weight state digests (`b461dcca08830b62` for 9B,
`9c42f7c402e7fb9c` for 12B). A 6-mode L4 benchmark in `us-east4` on the 96-row frozen envelope
compared production BF16 streaming against five derived-FP8 loaders:
- **Run:ai Model Streamer** (`runai-model-streamer` + `runai-model-streamer-gcs`): `57.3–61.2 s`
  total load (`21.2–21.8 s` stream at `454–467 MB/s`) with `5.4 GiB` peak host RAM on 9B, and
  `47.3 s` total load (`32.1 s` stream at `406 MB/s`) with `5.4 GiB` peak host RAM on 12B.
- **Container image streaming**: fastest (`39.2–54.8 s` 9B, `25.4–51.5 s` 12B), but saturated
  the `16 GiB` host cgroup (`14.6 GiB` 9B, `15.99 GiB` 12B) and requires Artifact Registry storage
  (~$0.10/GiB-month vs. GCS Standard $0.023/GiB-month with Autoclass).
- **Cloud Storage FUSE** (`61.4–70.4 s` 9B, `77.8 s` 12B) and **local download + `safe_open`**
  (`87.8 s` 9B, `103.7 s` 12B) also approached `16 GiB` host RAM on 12B (`15.98–15.99 GiB`).
- **Derived slice-stream**: `65.4 s` on 12B (`3.1 GiB` host RAM).

Because `runai-model-streamer` (`0.16.1`) only checks safetensors header shape/offset consistency
and does not pin GCS generations or verify hashes, `citypods.judging.karpo_stream` adds an
optional `derived_fp8` manifest section (`karpo-fp8-e4m3-v1`) that performs a fail-closed GCS
generation/size preflight and verifies every streamed tensor's SHA-256 (`name|dtype|shape` + raw
bytes) on CPU before copying to the GPU. Temporary `r59-fp8-*` Cloud Run jobs, Artifact Registry
images, and GCS test objects were cleaned up after the benchmark.

**Production rollout (2026-12-06).** The ~130 GiB of unused model copies (`GLiDE-9B` in Virginia and
Iowa, old `karpo/` 9B/4B revisions, `elephant-1`, and Iowa `Karpo 31B`) were removed from GCS,
leaving `models-east4` at `40.77 GB` (just the live `9B` and `12B` pins) and `models` at `0` bytes.
`karpo-review59:runai-v1` (`sha256:a551fdcc...`) was built and deployed to both `us-east4` Cloud
Run jobs (`citypods-karpo-9b-fp8-l4` and `citypods-karpo-12b-fp8-l4`) with newly derived and
validated `derived_fp8` manifests (`manifests/karpo-9b-fp8-df6eea8c823287d7.json` and
`manifests/karpo-12b-fp8-8894f9978529451b.json`) and updated `decision-batch-canary` environment
pins. Live Run:ai + per-tensor SHA-256 smoke checks passed on both jobs (`karpo-9b-fp8`: `34.52 s`,
`286.2 MB/s`, `959` tensors verified; `karpo-12b-fp8`: `41.69 s`, `312.5 MB/s`, `1005` tensors
verified), and `DECISION_BATCH_KARPO_LIVE_ENABLED` was enabled (`true`). Both `karpo-9b-fp8` and
`karpo-12b-fp8` are registered in `citypods/compute/llm_routes.json`, `config/provider_limits.yml`,
`workers/llm-dispatch-v2/src/dispatch_limits.json`, `config/gpu_profiles.json`, and
`config/site_config.yml` (`llm_families`) as reserve routes.

The maintainer authorized a **one-time $4 all-in Karpo canary** on 2026-12-03. Pause after
writing this design. Implementation owns the following execution plan, within that authorization.

On 2026-12-03 the maintainer additionally requested matched 4-vCPU versus 8-vCPU profiling for
both models and authorized up to $14 in credit for profiling and
the canary together. This deliberately expands the earlier $4 qualification scope to obtain
the CPU comparison that the earlier measurements cannot provide. Keep the existing $4 canary
ledger fence and reserve at most $10 gross for the additional profiling and its share of
ancillary costs; the combined ceiling remains $14 gross, without depending on credit offsets.
Use 16 GiB for both shapes, which Cloud Run supports, so CPU is the only configured shape
difference. Use identical model, input, loader, GPU, region and cache conditions for each pair.

Read-only preflight on 2026-12-03 found both pinned checkpoint snapshots in the regional model
bucket, an active GitHub workload identity provider, and a one-GPU non-zonal L4 quota in
`us-east4`. The two named Karpo Jobs, protected model pins and bridge secret were not present.
The dispatcher had batch-bucket access but no direct grant on the regional model bucket. The
existing schema 1 admission ledger was drained. The maintainer reported $298.01 in credit and
$0.14 spent December 1–3; all but $20 of that credit expires January 6, and confirmed the
credit covers Cloud Run GPUs and storage. The complete ancillary projection remains a gate
before provisioning and paid canaries. All ceilings apply to gross cost regardless of credit.

The two existing snapshots total 40,766,634,379 bytes; one month at the published regional
Standard rate is approximately $0.76. The locally built image is 3,625,011,532 bytes
uncompressed, or approximately $0.34 for one month at the published Artifact Registry rate.
As an illustration, four cross-region pulls of that uncompressed size would be about $0.14,
and two 1,200-second 4-vCPU/2-GiB derive runs at regular rates about $0.19. These figures
do not establish the required ancillary projection: the exact provisioned image, manifests,
operation counts, logging and network costs still need a bounded execution plan. See
[Storage pricing](https://cloud.google.com/storage/pricing),
[Artifact Registry pricing](https://cloud.google.com/artifact-registry/pricing), and
[Cloud Run pricing](https://cloud.google.com/run/pricing).

For the expanded matched profile, the read-only inventory found 101,413,048,553 live bytes in
the regional model bucket, no soft-deleted model bytes, and less than 8,000,000,000 bytes in
the existing image repository. A conservative canary ancillary projection is $3.24: roughly
$1.89 for that full model bucket, $0.75 for the existing repository, $0.34 for one new
uncompressed-size image, $0.14 for four cross-region image pulls, $0.02 for storage operations
and small transfers, and $0.10 for logging. These are rounded-up planning allowances; actual
usage and charges must be checked. Separately, two 1,200-second 4-vCPU/2-GiB derive jobs,
four 420-second GPU profiles with 60 seconds contingency, a profiling image and six image
pulls, $0.40 for logging and a $1.00 buffer total approximately $2.79. With the four canary
compute reservations the combined conservative estimate is approximately $6.59 gross.
Do not assume unbounded retries, extra runs or a credit offset in that estimate.
The matched profile uses the same frozen 96-row envelope input for all four runs; its
uncompressed JSONL SHA-256 is
`51db501e67d02b02314c5e4dcf40895d07d82005fc9b0b771c797f3b3747059a`. Each GPU task has a
420-second timeout, no automatic retry and 16 GiB host memory; two use four vCPUs and two use
eight. The two CPU-only manifest derivations have 1,200-second timeouts and no retries.
The staged profiling image is
`us-central1-docker.pkg.dev/citypods-decisions/decision-worker/r59-matched-profile@sha256:2003ff78a19f63570fbf16fd1bdab14b861ce41e826b69e294cb79f039ed7eb8`.
Its CPU-only derivation job is `r59-match-derive-c880b5b5a018`; executions
`r59-match-derive-c880b5b5a018-vpgcc` (9B) and `r59-match-derive-c880b5b5a018-ckm54` (12B)
were submitted once each on 2026-12-03. The image uses the frozen input above and the same
locked production runtime, with a separate profiling harness and publisher-hash metadata.
Both derivations succeeded: the 9B and 12B executions ran for approximately 85 and 95 seconds,
respectively. Their 32 MiB manifest SHA-256 values are
`6d5c54a950eb94dd332ef5323ce7b3ca62ea9b88b89e2d8b6e15deb68835ff50` and
`3120c381bb682ec0e4fd8334ed9c4bfb8ce896afed7fc4d13927003999f7e617`. Each manifest was
checked against the pinned publisher LFS hashes before profiling.
The four matched GPU executions were `r59-prof-9b-4cpu-c880b5b5a018-htr4t`,
`r59-prof-9b-8cpu-c880b5b5a018-q7vgt`, `r59-prof-12b-4cpu-c880b5b5a018-d76n4`, and
`r59-prof-12b-8cpu-c880b5b5a018-vpbx8`; each completed successfully with zero task retries.

Matched 9B results, 2026-12-03 (one run per shape): 4 vCPU loaded in 85.32 s and ran
inference in 114.04 s; 8 vCPU loaded in 87.45 s and ran inference in 112.90 s. Both processed
all 96 rows, used 3.30 GiB peak cgroup memory and 10.49 GiB peak GPU allocation, and had the
same input SHA-256. Their 96 matching item IDs had no 0.5-threshold verdict flips; the maximum
absolute probability difference was 0.0277. These are single runs, not a statistical latency
estimate. The 4-vCPU load is also in the vicinity of the earlier 92.1-second Phase 1 load,
with the different slice size and reader count noted below.

Matched 12B results: 4 vCPU loaded in 110.54 s and ran inference in 77.81 s; 8 vCPU loaded
in 103.15 s and ran inference in 81.41 s. Both processed all 96 rows, used about 3.13 GiB
peak cgroup memory and 13.16 GiB peak GPU allocation, and had the same input SHA-256. The
4-vCPU load is slightly above the earlier 79.6–103.2-second Phase 1 range, which used 16
readers. The runtime logged a Triton warning that its bundled libdevice may cause small
precision differences.

The four designated smoke questions matched their pinned reference verdicts in all four runs.
Across the 96-row envelope, each 9B run had two near-threshold verdict differences from its
Phase 3 reference; the 12B 4-vCPU run had one and the 8-vCPU run had none. The two 12B CPU
runs differed on one near-threshold verdict. All 96 native request states and questions were
checked against the Phase 3 inputs. Review/60 recorded some earlier run-to-run variation, but
its cause was not isolated; these results do not waive review/59's exact-verdict gate.

For a 30-day month with one execution of each model per day and these observed execution
durations, the 4-vCPU shape uses approximately 51,200 vCPU-seconds; the 8-vCPU shape uses
approximately 101,900. The published Delayed Jobs CPU free tier is 342,857 vCPU-seconds
equivalent, shared across the billing account. If sufficient allowance remains, CPU charges
for either shape are zero; if it is exhausted, the 4-vCPU shape saves approximately $0.64 per
month at the current $0.0000126 per vCPU-second delayed rate. These are estimates from regular
profile execution durations, not billed measurements. GPU charges still apply. The admission
ledger continues to reserve gross regular-rate cost without assuming free tier or credits.
For 9B, the 4-vCPU probabilities for `subj-4c6a910c5fcca080622f1eea` and
`subj-ae6b4b8300b48a767808995f` were 0.4950 and 0.4968 versus reference 0.5094 and 0.5399;
the 8-vCPU run crossed the same two thresholds. For 12B,
`subj-a2c9f34ff90766cf81b04413` was 0.5069 versus reference 0.4579 on 4 vCPU, while the
8-vCPU result did not cross the reference threshold.
The earlier Phase 3 evaluator warmed the model and called it in groups of eight requests in
the original holdout order, whereas the matched profile called the 96 requests together.
The maintainer approved one additional 4-vCPU diagnostic per model, within the $14 combined
ceiling, to repeat the original 135-tag order, warm-up and eight-request grouping. Each has a
420-second timeout and zero automatic retries; the two GPU reservations total at most $0.28.
The ordered diagnostic request JSON has SHA-256
`348e6ff29ae64b87f678442ecf05562fe33df4ff83ce38a8b5ac1541c545c76c`.
The diagnostic retains the production 4,096-token maximum; the earlier evaluator left the
runtime's 32,768-token default in place. The largest reference tag request was 1,077 tokens,
so neither setting truncates or rejects these inputs.
The diagnostic image is pinned at
`us-central1-docker.pkg.dev/citypods-decisions/decision-worker/r59-reference-diagnostic@sha256:ddde497f3d43dda923f3b033ad5ae9e5f07dd2de49d7984aef0c4e95873b3c84`.
The first diagnostic execution, `r59-diag-9b-797c80363e29-q8k9m`, was submitted once.
It completed all 135 tags and exactly reproduced every saved 9B reference probability,
including the two verdicts that crossed the threshold in the 96-at-once profile. This
identifies grouping, ordering or warm-up as a difference in the setup, but a single diagnostic
does not distinguish those factors or establish that future runs are deterministic.
The 12B diagnostic, `r59-diag-12b-797c80363e29-lhbb7`, completed all 135 tags with two
verdict differences against the saved reference. Its mean absolute probability difference
was 0.01435 and maximum was 0.18902. All four designated smoke cases kept their reference
verdicts. The two differences were `subj-76ddaafe7dc124c5eeaa0ba7` (0.4887 versus 0.6778)
and `subj-a2c9f34ff90766cf81b04413` (0.5537 versus 0.4579). Matching the earlier grouping
therefore did not eliminate the 12B differences; no cause is established and the exact gate
remains in force. The 12B diagnostic load took 126.15 s on the same 4-vCPU/16-GiB envelope,
versus 110.54 s in the matched profile, illustrating load-time variation between runs.
The two derivations, four matched GPU runs and two diagnostics total approximately $0.57 at
regular list rates using observed execution durations plus 60 seconds per execution. This
excludes storage and other ancillary charges and is not a reconciled billing amount.

The expanded 4-vCPU profile ran all 135 distinct frozen holdout tag requests in one
inference call on each model, with the same 420-second task limit and no retries. The
uncompressed input SHA-256 was
`1bd9bd8cf265fb3dd5e2baac801817dda292b656f0742cfbde2a333a5511b8d7`; the profiling image was
`us-central1-docker.pkg.dev/citypods-decisions/decision-worker/r59-expanded-profile@sha256:cf6e9e6fc8d16f72a14ae81b513f236ccf804e2f3d1566940bc326dd76a42ad9`.
The 9B execution `r59-expanded-9b-4cpu-f2k8l` produced 135 valid results after 97.65 s
loading and 116.42 s inference; peak host and GPU allocations were 3.25 and 10.48 GiB.
The 12B execution `r59-expanded-12b-4cpu-sktdh` produced 135 valid results after 141.68 s
loading and 97.57 s inference; peaks were 3.06 and 13.16 GiB. Against the frozen Phase 3
references, 9B had 2/135 verdict flips (mean absolute probability difference 0.00773,
maximum 0.06625) and 12B had 1/135 (mean 0.01277, maximum 0.13877). These are profiling
measurements, not a completed bridge canary or a waiver of the exact-verdict gate. The
128-job bridge and both queue modes are separately exercised offline; qualification still
requires the paginated canary and runtime-cost reconciliation. These two profiling runs add
approximately $0.18 of regular-rate compute using observed execution durations plus 60 seconds
each, excluding ancillary charges; this is an estimate rather than reconciled billing.

The subsequent 512-request profile repeated the 135 frozen holdout prompts under distinct
test identities; it does not represent 512 independent examples. The input JSONL SHA-256 was
`6066ced1ef4a34e4d9639066bee9789723ac3bced8e9aeb552567520ac017628`. Each 4-vCPU/16-GiB
L4 execution had a 900-second timeout and no retries. The 9B execution
`r59-large-9b-4cpu-44226` returned 512 valid results, with 97.85 s loading, 277.96 s
inference, 399.24 s execution elapsed, 3.23 GiB peak host memory and 10.46 GiB peak GPU.
The 12B execution `r59-large-12b-4cpu-fr6vx` returned 512 valid results, with 141.18 s
loading, 287.90 s inference, 450.44 s elapsed, 3.07 GiB host and 13.16 GiB GPU. Thus the
12B run would have exceeded the former 420-second timeout, while both fit the approved
one-hour ceiling. The estimate-sized timeouts were 480 s and 540 s, respectively.

Against the Phase 3 references, 9B had 10/512 verdict flips across three distinct prompts
(mean absolute probability difference 0.00786, maximum 0.06648); 12B had 4/512 flips on one
prompt (mean 0.01385, maximum 0.16066). Repeats of the same prompt showed no internal verdict
flips, though probability ranges reached 0.04194 for 9B and 0.12667 for 12B. These runs do
not waive the exact-verdict gate or replace the paginated end-to-end canary. At regular rates,
observed execution durations plus 60 seconds each imply about $0.28 combined compute, excluding
ancillary costs and pending billing reconciliation.

1. Create two two-question packets per model from review/60's frozen holdout tag IDs
   `subj-0b32787cf7b78ac0a5b43a3a`, `subj-0c765cbedee962c4c3f3605c`,
   `subj-1253630d0db42275ee305eff`, and `subj-131512f93586886bf5b3b696`, in that
   order. Use the exact state and rubric from `open_weight_eval.py::build_requests`
   and the corresponding Phase 3 `*-fp8-holdout-main.json` answers. Expected verdicts
   are reject, accept, accept, reject for both models. Use original qids in the packet
   and mapped v1 item IDs on the wire. Record fixture evidence hashes and qids next
   to `tests/test_decision_batch.py` and pin the canonical fixture payload digests in
   the Worker. Exercise grouping separately in offline tests with repeated context.
   No live evidence or publication writes in the drill.
2. Start with one L4 Delayed canary per model. Allow at most one additional launch per
   model on a later UTC day for an envelope check (128 one-question jobs using distinct
   holdout tag IDs, ordered by ID and subject to the provisional resource bounds).
   Seed those jobs in pages of 16. All launches share the $4 lifetime gross canary cap;
   with a $3.24 ancillary projection, their combined reservations may not exceed $0.76.
   The former $0.558144 calculation assumed the superseded 420-second ceiling. Before provisioning, inventory
   existing images/weights, eligible credit, quota, WIF and all one-time plus one month of
   ancillary cost. Cap that allocation at **$3.24** and hold if it cannot be bounded.
   Use the committed reference answers. Use test-only recipes
   to drill explicit Perplexity → 9B → Perplexity routing. Do not enable a live schedule
   or route from the canary.
3. Pass when the same pinned FP8 reference yields matching yes/no verdicts at 0.5 on all
   fixture questions, all qids and digests match, no questions were dropped or silently
   truncated, and the validated answers reach the normal packet poll with zero publication
   writes. Require observed GPU and host memory below 97% and 90% of the rated envelopes,
   respectively, bounded task and billable overhead, the expected first zero-retry delayed
   SKU, and a reconciled cost record before enabling recurring admission. Missing billing
   data leaves the schedule disabled. Record start, load, inference, wait, result and
   reconciliation timings separately; no guaranteed 36-hour enqueue-to-result SLA. Report
   load against the Phase 1 9B 92.1 s and 12B 79.6–103.2 s observations (planning tails
   115 s and 130 s), and inference against the Phase 3 run on comparable inputs. Those
   Phase 1 runs used 16 readers; the planned worker uses eight, and the 9B Phase 1 run used
   8 MiB slices rather than 32 MiB. Record these differences, host and GPU peaks, and any
   slowdown; do not treat unlike workloads as a matched benchmark.
4. Run the tests below before staging. Add a changelog fragment, architecture and roadmap
   lifecycle updates when implementation ships. A reviewed config change after staging is
   required for any production voting or model-specific calibration.

| Test location | Required cases |
|---|---|
| `tests/test_decision_batch{,_worker,_transport,_cloud}.py` and existing GPU launch tests | v1 compatibility; pins and GPU shape mismatch; duplicate rows and qids; phase/status fixtures, wrong execution, tampered or missing output; budget arithmetic, CAS conflict, two models, daily cap, month rollover, migration from empty and active v1 state. |
| `workers/llm-dispatch-v2/test/{coordinator,routes,scheduled,stats-route-hygiene,row-accounting}.test.js` | Wrong bearer, model, lane or stale lease; exact replay; empty/disabled tick; claim with existing hosted work, hosted reclaim/packed-state isolation, normal poll/ack, retry then exhaustion, queue hold, model/lane LLM Job counters and bounded writes. |
| `tests/test_judging*.py` and pilot script fakes | Explicit fallback/reserve family checks, mixed packet exclusion, switchback, no implicit activation, no publication from canary; crash before/after reservation, Google submission, receipt publication and DO settlement. |

**Sequencing.** K1 worker, fixtures and planner → K2 offline DO claim/receipt path → K3
bridge, migration and recovery → K4 protected manual canaries → optional recurring enable
after gate evidence. K1–K4 are tracked in one implementation issue. Review/49 P6 and
publication calibration are separate work.

**Shadow canary (2026-12-06).** `judging.shadow_anchors` routes a bounded sample (2 packets per
judge run per model, at most 24 a day) of first-tier "supported" tag items to both Karpo models
through the real judge, Worker bridge and hourly `karpo-tick`. Results arrive after the Delayed Job
settles (12-24 h) and are recorded as anchor-role judgments under the Karpo model identity,
outside `judge:anchor` models. Compare them with the Gemini/Perplexity anchor values before any
promotion; remove the config entry to stop.

### Shadow canary, incident and test date (2026-12-10)

**What stalled (from 2026-12-07).** Two faults, one causing the other:

1. The Worker's hourly retired-lane-model sweep applied the `judge:anchor` model list to queued
   Karpo jobs, although admission exempts them. Every queued job failed as
   `retired_lane_model` within the hour, before the next `karpo-tick` could claim it. The sweep
   also never lowered the queued count, so `/v2/stats` reported 41 phantom jobs per model
   ([#3076](https://github.com/BashfulBits/city-meeting-podcasts/pull/3076)).
2. The judge then refused some shadow packets on their terminal-failure markers. A refused packet
   still spent the model's per-run slot, so the same packets were retried on every run
   ([#3080](https://github.com/BashfulBits/city-meeting-podcasts/pull/3080); skips are counted as
   `shadow_blocked:<model>`).

Neither was visible at first: the judge recorded only an exception class and the Worker logs no
enqueue rejections. [#3072](https://github.com/BashfulBits/city-meeting-podcasts/pull/3072) and
[#3075](https://github.com/BashfulBits/city-meeting-podcasts/pull/3075) added
`errored_submit:<model>:<reason>`, `/v2/decision-batches:inspect` and the `karpo-inspect`
workflow action. No failure markers were cleared.

**Verified after the fixes.** The 06:33 UTC judge run on 2026-12-10 skipped two blocked packets
per model and filled both shadow slots; `karpo-tick` submitted one execution per model at
11:22 UTC. Both succeeded: `klp8x` (9B) started 22:24 and finished 22:28 UTC, `znj4h` (12B)
started 23:07 and finished 23:11 UTC. A dispatched `karpo-tick` settled both, and `karpo-inspect`
showed the 4 jobs per model `completed` with none newly failed, and 64 later arrivals per model
still `queued` (they survived the sweep; one launch per model per UTC day takes them next).
Collection of these verdicts by a later judge run had not been checked at this point.

**Test date.** The cohort harness (`scripts/judge_eval_cohort.py`, `judge-eval-cohort.yml`,
[#3083](https://github.com/BashfulBits/city-meeting-podcasts/pull/3083)) asks every anchor and
sibling judge, Karpo included, the same frozen questions. A Paseo schedule tops the cohort up on
**2026-12-14 09:00 CT**, and a second runs the human-label evaluation on **2026-12-17 09:00 CT**.
That evaluation ends the open-ended shadow comparison: it recommends primary and backup anchors,
and the maintainer decides. Remove `judging.shadow_anchors` to stop the sample. Since the second
labelled set (2026-12-22) it also asks the two adjudicators (GLM 5.3 Flash and DeepSeek V4.1
Flash), about batches frozen from then on. The harness also
records old-window copies of LLM-produced tag questions. Production now judges those tags on the
quote-centred passage: `tag_task._evidence` reads the quote `start` ([#2995](https://github.com/BashfulBits/city-meeting-podcasts/issues/2995)).
Answers stored before that fix are not re-asked; [#3247](https://github.com/BashfulBits/city-meeting-podcasts/issues/3247)
tracks whether to clear them.

### Cloud cleanup (2026-12-10)

Removed: the 13 Cloud Run jobs other than the two Karpo jobs (GLiDE pilot, RTX, launcher,
transfer, network, slice and Hugging Face probes, review/60 evaluation); Artifact Registry
packages `glide-worker`, `karpo`, `karpo-base`, `transfer-probe` and the old
`karpo-review59:onehour` image; the GLiDE attestations, a canary source archive, a Cloud Build
source and the two superseded Karpo weight manifests; the empty Iowa model bucket, four build and
log buckets, and the Iowa subnet.

Kept: both `citypods-karpo-*` jobs and the `karpo-review59:runai-v1` image; the `us-east4` model
bucket (FP8 shards plus config, tokenizer, readout and license files); the batch bucket's
`dispatch/`, `receipts/`, `manifests/`, `pending/` and `attempts/`; the `us-east4` network. The
GLiDE loaders, evaluation workers, kernel warm-up job and the legacy actions of
`decision-batch.yml` were then removed from the repository, and the manifest helpers Karpo shares
moved to `judging/weight_manifest.py`. Rebuilding the GLiDE or review/60 environments means
restoring that code from git history, rebuilding images and downloading verified weights again.

After the merge, the `decision-producer` and `decision-builder` service accounts (and their grants)
and the `DECISION_BATCH_PRODUCER_SA` variable were removed, and `DECISION_BATCH_JOB`, which the
bridge reads only for the project name, now names the 9B job. `status`, `karpo-tick` and
`karpo-inspect` succeeded on the merged code; that tick submitted 52 jobs per model, and the 4
verdicts per model from the first post-fix executions had left the Worker queue, which happens
only after the judge acknowledges them. The `citypods` image repository, its builds and
`citypods-asr-worker` in this project belong to other work.

**Do not modify for this slice.** Existing Gemini and Perplexity model order or deployment,
sibling/adjudicator behavior, chapter or moment transport, publication policy, AI Gateway,
historical decisions, the GLiDE pilot resource envelope, or existing model profiles for
unrelated GPU callers. No new DO namespace, credential type, Python dependency outside the
decision-gpu lane, or cloud service.

## Automatic image rebuild and larger daily capacity (2026-12-23)

A dependency update to `constraints/decision-gpu.txt` stopped every launch: `karpo-tick` compared
the checkout's lock hash with a pin kept in a GitHub variable, and only a manual rebuild could
reconcile them. Now the `image` job rebuilds and redeploys on a change to the image inputs, the pin
is read from the Cloud Run job itself (the `DECISION_BATCH_KARPO_*_PIN` variables are unused), and
an old lock only warns. A new WIF-bound account, `decision-deployer`, does the push and update.

To clear a queue in a day, a model may start four executions per UTC day (still one at a time and
under the monthly cap), and one execution takes up to 5,000 questions, 32 MiB and whatever fits the
one-hour task timeout. Loads above the measured 512 rows are unqualified: watch the first large
execution's memory and runtime. The automatic rebuild runs no canary, because Karpo answers are
still shadow-only; run the exact-verdict gate before anything relies on them.

## Karpo grade questions (2026-12-24)

Karpo now also takes the moment `usefulness` grade (`score`), one question per request like the
yes/no ones. It is collected as the expected level with its distribution. Grouping several questions
about one passage into one request is not done yet; grouped answers would need their own
calibration.

## Shadow sample ended and cost review (2026-12-30)

**Why it ran.** The sample sent real first-tier "supported" tag items to both models through the
production judge, Worker bridge and `karpo-tick`, to prove that path and to have answers to compare
with the anchor before any promotion.

**Why it ended.** From 2026-12-06 to 2026-12-30, 70 finished live executions (some carrying
evaluation packets) covered about 1,200 packets and 28,000 questions, so the path is proven. Quality
is measured separately on the frozen labelled cohort (#3246), which more shadow traffic does not
extend. No write-up comparing the stored shadow answers with the anchor's was found; that comparison
needs no new GPU runs. The sample also kept Karpo busy: every judge run queued work, so Cloud Run
started up to four times per model per day.

**Queue hazard.** Shadow packets count against `judge:anchor`'s `max_outstanding_packets` (160).
With `DECISION_BATCH_CLOUD_ENABLED=false` (set 2026-12-30 to save credit) the judge kept adding up
to 48 a day that nothing collected, which would have filled the limit in about 3.3 days at most.
With the entries removed, the next judge passes drop those markers. A model left in the map with 0
does not release them.

**Spend, list price.** Compute was $2.40 for 2026-12-24 to 2026-12-30 (about $11 a month), from the
admission ledger's Monitoring-based costs. A live execution bills about 130 s plus 0.42 s a question
on 9B and 85 s plus 0.53 s on 12B (linear fit). Waiting for a GPU is not billed. Storage is about
$1.70 a month: 21.4 GiB of weights in Cloud Storage and 12.5 GiB of images in Artifact Registry.
A tick with an empty queue starts nothing on Google.

| Same sample, 30 days | Compute |
|---|---|
| As run (about 3.5 executions per model per day) | $11 |
| One execution per model per day | $7 |
| One execution per model per week (needs more than the 5,000-question ceiling) | $6 |
| 9B only, one a day | $3.5 |
| No sample | $0 |

**Moving weights to Backblaze B2: not recommended.** Only the weights can move (Cloud Run does not
deploy from B2), saving about $0.27 a month ($0.43-0.49 in Cloud Storage against $0.16 at
$6.95/TB). The jobs send all traffic into a VPC with no Cloud NAT, so they would need NAT (about
$0.045/GiB) or looser egress. Slower loading costs GPU time: at 100 MB/s, about 77 s and $0.02 more
per execution (the speed is assumed, not measured). B2 egress is free only up to three times the
stored average, and Google Cloud is not a free-egress partner. `karpo_stream.py` pins Cloud Storage
generations, so B2 would need a new manifest format and preflight. Copying B2 to Cloud Storage
before each run is worse, because the bucket's seven-day soft delete bills deleted copies.

**Kept as is (maintainer: delete nothing).** Later options: remove old image versions (about $0.90 a
month), or publish the image to `ghcr.io`, which Cloud Run accepts for public images (about $1.20;
pull behaviour for jobs unverified).

**FP8 shards are hard to replace.** No script in the repository or its history produces the
`derived/` shards, and the BF16 weights are no longer in the bucket. The loader can quantize BF16 on
the fly from the pinned revisions, but that needs a new download, manifests and deployment pins.

**Free tiers.** Modal's $30 monthly credit would cover daily batches (L4 about $0.000222/s) after
porting the Cloud Storage transport and ledger. Kaggle's T4s lack the FP8 E4M3 support this path
requires.

**Not checked:** the Worker's queue counts and live-enable secret, and the billing export.

**Daily limit lowered (maintainer, 2026-12-30).** `KARPO_MAX_LAUNCHES_PER_DAY` went from 4 back to
1 per model. This replaces the four a day set on 2026-12-23. `karpo-tick` still runs every two hours
so finished executions settle promptly; an extra tick starts nothing. One claim holds at most 256
packets, so a larger queue now takes one day per 256 packets for each model.
`DECISION_BATCH_CLOUD_ENABLED`
is to be set back to `true` once this change is on `main`.

**Cancelled-in-queue fix (2026-12-30).** Cancelling the two queued executions to save credit left
both models' slots held: Cloud Run sets no `completionTime` on an execution cancelled while it waits
for a GPU, so the reconciler answered `unknown` on every tick. It now treats a failed, cancelled
execution that never started as `cancelled`, and the next tick settles it.
