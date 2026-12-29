# review/31 — Speaker Diarization, Minimal Attendee Extraction, and Per-Speaker Pages

**Maturity: merged, rollout gated (PR #1331, 2026-08-29; Denton City Council shadow pilot; R7 revision 2026-08-22) · breakout of [`review/11`](11-technical-design-roadmap.md) §5.1 ·
ROADMAP R7 (#7 diarization + a minimal #14 attendee slice; per-speaker pages adopted from
[`review/25`](25-future-features-and-architecture.md) §2.3 #11) · full pull-forward, gating 1.0 ·
issues not yet cut**

> **Superseding R7 decision, 2026-08-22.** The original human-confirm-only / WeSpeaker-first
> design below is retained as historical design context. R7 now uses the pinned pyannote stack for
> native turn/overlap diarization, while its identity layer remains engine-neutral and benchmarks
> WeSpeaker on a curated gold set. The implementation keeps private city/body voice-profile
> registries, requires two maintainer-approved turns from distinct meetings before a recurring
> official is eligible, and never stores copied reference audio. Public automatic names are
> provisional voice-only projections only after a per-body/engine 30-day, 30-review, 95%-precision
> calibration gate. Later official minutes silently constrain/reassign those projections to their
> roster or remove them. R6 grounded pull quotes inherit a name only if one non-overlapped speaker
> turn completely covers their interval; each name links to a static cross-meeting speaker page.
> Provider labels/rosters remain attendance vocabulary, not timestamped identity ground truth.

---

> **Superseding R7 decision, 2026-09-06 — engine swap, pyannote → sherpa-onnx + NeMo TitaNet-Small.**
> Run 51 (denton-tx, 2026-09-05) exposed the real cost of the 2026-08-22 pyannote-first decision: pyannote
> measures ~2.2s of CPU compute per second of audio (review/31 §A.1's own re-verified number), which on a
> GitHub Actions CPU runner caps a single diarizable meeting at roughly 2h40m before the `diarize_start_cutoff`
> admission window (285m) is exhausted — and this project has many longer meetings. Two paths were evaluated
> to fix it: (a) chunked/resumable CPU diarization spanning multiple CI runs, or (b) finishing the
> already-reserved external GPU dispatch path (`work_class="transcript-diarize"`, `citypods/stages.py`'s
> `NativeDiarizeStage`) the way `transcript-asr` already uses Modal/Beam. Neither was pursued: a same-day
> offline trial (two real, transcript-matched Denton City Council excerpts, a purpose-built gold-labeling
> tool, and `citypods/speaker_benchmark.py`'s own scoring metrics extended to more than two engines) found
> that **NeMo TitaNet-Small — run through `sherpa-onnx`'s CPU-only ONNX pipeline (pyannote-segmentation-3.0
> for VAD/segmentation, TitaNet-Small for embeddings, threshold-calibrated agglomerative clustering) —
> matches pyannote's real accuracy** (turn_cluster_accuracy 0.947/0.937 vs. pyannote's 0.962/0.956 on the
> two excerpts) **at 8-13× pyannote's CPU speed**, eliminating the ceiling outright with no GPU, no
> external dispatch, and no HF-gated model download. Two same-family alternatives were tested and
> rejected: TitaNet-Large scored statistically the same as Small (0.960/0.936) for ~60% more compute — no
> real win; naive INT8 dynamic quantization of TitaNet-Small collapsed clustering entirely (1 speaker
> detected on both clips) and was *slower* on the test hardware (Apple Silicon lacks the AVX-512/VNNI path
> the "faster on CPU" quantization literature assumes) — not adopted. WeSpeaker-ResNet34 and WeSpeaker-CAM++
> (also via sherpa-onnx) were tested and rejected on accuracy (0.31-0.55 turn_cluster_accuracy even after
> clustering-threshold calibration) despite being fast — root-caused to identity scrambling/merging within
> continuous single-speaker speech, not a threshold-tuning problem. Full trial data, the gold set, and the
> scoring tool are session-local (not committed — mirrors this doc's existing "no reference audio in the
> repo" constraint); this callout is the durable record of the decision and why. See §A.1a (engine),
> §A.4 (concurrency/admission/memory), and §C.3 (self-introduction naming signal) below for what changed.

---

> **Naming-policy decision, 2026-09-06 — see §C.4 (normative).** The flat "30 reviews × 30 days × 95%
> precision per (city, body, engine, capture_context)" publish gate is superseded: it multiplies as
> `30 × cities × bodies`, which no detection improvement can scale past. Replacing it: **three speaker
> tiers** (members human-confirmed with speaker pages; staff auto-named without confirmation or pages;
> everyone else a generic `Speaker N` with no role claim), a **person-trust** gate keyed on the profile
> rather than the engine (which also stops engine swaps resetting review credit), and an **adaptive gate**
> where ≥2 of {voice print, chair cue, self-introduction, roster} must agree and human conflict rulings
> tune which signal combinations earn auto-admission (roster corroborates but never counts alone; a
> combination earns auto-admission at **≥20 verdicts and ≥95% agreement**, with no calendar element).
> Precision statistics **pool globally** so a new city starts mostly automated, with a per-city divergence
> guardrail. **Fail-closed at cold start** — nothing publishes until a combination's confidence is
> established. Old calibration records are discarded rather than migrated. Ledger now; reviewer UI
> deferred to R8.

---

> **Weekly calibration revision, 2026-08-22.** `speaker-calibration-review.yml` packages at most
> `speakers.weekly_review_limit` (default 8) durable shadow matches each Monday using the same
> authenticated GitHub-issue pattern as R5/R6. A maintainer checks Correct/Incorrect and comments
> `/speaker-ingest`; the workflow verifies the bot label and author association, rechecks the private
> candidate ledger, then appends the result and closes the issue. The separate `speaker-benchmark`
> command compares normalized pyannote/WeSpeaker result bundles against a curator-supplied private gold
> bundle; it is deliberately offline because it must not put reference audio or embeddings in Actions.
> **Pilot selection:** `denton-tx` / `City Council` is the first explicitly allowlisted shadow pilot;
> all other city/body pairs remain excluded even while R7 processing is enabled.

> **Pilot-input and artifact-integrity hardening, 2026-08-29 (GH#1274).** Provider body labels are
> retained raw for registry identity, but an allowlist row may explicitly declare `body_prefixes` when
> a provider appends meeting type/date text to the configured body. The Denton row uses those selectors
> for its `City Council` family. Any transcript word sidecar consumed by alignment, ASR adoption, or
> native diarization must parse to at least one finite, positive-length timed word; an empty or malformed
> sidecar is not a completion prerequisite and is routed back through alignment or fresh ASR. Fresh
> external-ASR outputs that still contain no usable timed words use a persisted, reason-specific
> exponential retry cooldown rather than consuming inference budget every scheduled run. The
> transcript/native validation fingerprints cause a gradual normal-run audit and reuse valid existing
> artifacts; they do not invalidate the ASR output recipe or require a destructive bulk backfill.

---

> **Diarization lane and model preflight, 2026-08-22.** The Denton shadow pilot is now invoked by
> `.github/workflows/r7-diarization.yml` every six hours and by manual dispatch. It runs the native
> `diarize` lane before `speaker-identity`, persists only the R7-owned state blocks, and uses the
> existing `HF_TOKEN` secret. A cached preflight loads both the configured `pyannote.audio` pipeline
> and embedding model before any meeting work starts. The configured production candidate is
> `pyannote/speaker-diarization-community-1`; changing that recipe changes the content-addressed
> diarization key and causes gradual reprocessing, not a destructive bulk invalidation. Public naming
> remains fail-closed until the existing calibration gate qualifies.

> **Runner provisioning correction, 2026-08-23.** The first scheduled pilot failed before meeting
> processing because `ubuntu-latest` did not provide the FFmpeg runtime expected by pyannote 4's
> torchcodec decoder. The workflow now explicitly installs the distro FFmpeg package and verifies
> both its executable and a discoverable `libavcodec` shared object before model preflight. The
> project's static production ffmpeg binary cannot substitute here because torchcodec dynamically
> loads the shared `libav*` libraries. `DIARIZE_PIPELINE_VERSION` is unchanged: the failed preflight
> produced no stored speaker artifact, so there is nothing to invalidate or backfill.

---

> **Pilot-integrity revision, 2026-08-23.** R7 private turn evidence, membership/profile registry,
> and review evaluation are processed in one serialized city/source ledger pass after concurrent
> transcript work; they are never last-writer-wins per episode. Golden-reference issue payloads carry
> only the non-sensitive local turn locator needed to retrieve private evidence, never embeddings or
> scores. Qualification requires two approved distinct meetings using the *active embedding recipe*.
> Calibration is additionally scoped to an explicit configured capture context and the effective
> pipeline/model/embedding recipe. A private pyannote-versus-WeSpeaker benchmark decision must be
> recorded for that exact cell before its already-calibrated name can publish. Roster-backed matches
> become confirmed; missing or unparseable rosters make no correction.
> The R6 moments and R7 identity lanes share one Actions concurrency group because identity mutates
> the complete R6 moments block; this prevents either lane from pushing a stale block snapshot.

---

> **Chair/title-led golden-reference revision, 2026-08-22.** The identity stage now scans timed
> transcript words for formal recognition cues and common short introductions such as “Commissioner
> Jane Doe”, “Council Member Jane Doe”, and “Councilmember Jane Doe”. A cue becomes a private
> `chair-reference` candidate only when a following non-overlapped diarized turn has a private
> embedding; it never assigns the name. Monday packaging combines shadow-match and chair-reference
> candidates under one native GitHub parent issue with one sub-issue per candidate. Maintainers check
> Correct/Incorrect for shadow matches or Approve/Reject for references and use the same
> `/speaker-ingest` command. Approval copies the already-persisted embedding into the body registry;
> the issue body and public artifacts contain no embedding or score. That approval is a private seed
> only: `qualified_profile` still requires references from two distinct meetings, and public naming
> remains blocked by the calibration gate.

---

> **Matured to L3, 2026-07-13.** The L1 sketch this builds from was already unusually detailed (real
> CPU-viable model research, a named execution-backend dependency, an explicit naming/confirmation
> policy) — closer to L2 in places. This pass's main job was verifying that research is still current,
> grounding every dependency against the actual shipped codebase rather than the sketch's own claims
> (one turned out stale, one turned out already resolved — §0), and writing the data model, module plan,
> and test/acceptance detail L3 requires.

---

## Historical original plan (not normative)

The sections below are preserved as the pre-2026-08-22 design record and research trail. They are not
implementation or publication requirements: the superseding decision and revisions above define the
current pyannote-first pipeline, calibrated provisional naming, roster reconciliation, and quote/page
constraints. In particular, references below to a WeSpeaker-first rollout or universal human-only naming
are historical; WeSpeaker is now the benchmark comparator, and human review approves voice references
and calibration labels rather than directly publishing names.

## §0. What's already shipped vs. what's actually new — checked directly, not assumed

The L1 sketch names three sequencing dependencies. Verified each against the live codebase rather than
trusting the sketch's own framing:

| Dependency named in the L1 sketch | Status, verified | Consequence for this item |
|---|---|---|
| "H6b sharded ASR workflow (dedicated runner/lane)" | **Shipped** (`review/11` H6b row: `#273`, `audio.yml`/`asr.yml` split, `LANE_STAGES` already extends to a `diarize` lane) | The blocker the sketch said to wait on is cleared — nothing left to do here before starting |
| "H9 offload evaluation (cost/quality baseline)" | **Deferred/closed, not blocking** — H14d's live telemetry already answered H9's original question (combined free-tier capacity clears the transcription backlog); its design text is explicitly kept "as background for a future re-open if... the diarization rollout materially changes" (`review/11` H9 note) | Not a dependency to wait on. A real, honest watch item: if native diarization's own GPU/CPU cost profile turns out to strain the backend mix, H9's shelved evaluation is the thing to re-open — noted in Risks, not treated as settled forever |
| "Execution backend (§5.5) — same interface as transcription" | **Already true, further than the sketch implies.** `Task = Literal["transcribe", "align", "diarize", ...]` (`citypods/compute/base.py:29-36`) has included `"diarize"` since H13 shipped; H14b/Modal and H14c/Beam (both shipped) already dispatch *any* task generically — neither needs new code to carry a `diarize` job | This item does **not** need to build or extend the execution-backend interface at all — only give it a real adapter to dispatch to (§1) |

**What's actually missing, confirmed by reading the code, not inferring from the sketch:**

- `citypods/compute/local.py`'s `run_inference` handles exactly `"transcribe"`/`"align"` and raises
  `ValueError` for anything else (`:44-63`) — **no `"diarize"` branch exists.** This is the real gap, not
  the execution-backend interface itself.
- `speakers_key`/`speakers_url`/`speakers_spec_hash`/`speakers_format`/`speakers_synced`/
  `speakers_confidence`/`speakers_pipeline_version`/`speakers_error` **already exist on `Episode`**
  (`citypods/records.py:791-799`, `860-872`) — but they were built for **provider-supplied** diarization
  (PT-PR6, `PROVIDER_DIARIZE_PIPELINE_VERSION`, `citypods/stages.py:1233,1292-1303`), a different data
  source (a city's own platform metadata) from what this item builds (running a model over our own
  audio). `ARTIFACT_BLOCKS`/`_LANE_OWNED_BLOCKS` already reserve a `diarize` lane owning the `speakers`
  block (`citypods/records.py:1012-1013,1022,1035`) — **the reservation is real, the Stage that fills it
  is not.**
- No speaker/person identifier field exists anywhere in `citypods/models.py` — confirmed, not present.
  Both the naming-confirmation workflow (§3) and per-speaker pages (§4) need one; it doesn't exist yet.

**Net effect: this item is narrower than "diarization plus its execution backend" — the backend is
already built and already generic over this exact task. The real scope is (1) a native diarization
adapter, wired into the existing-but-inert lane/block plumbing and unified with the existing provider-
diarize schema rather than inventing a parallel one, (2) minimal attendee extraction, (3) an
identify-then-confirm naming workflow, (4) per-speaker pages.**

---

## Part A — Native speaker diarization

### A.1 Historical model research — re-verified, not re-derived from scratch

The L1 sketch's own research (wespeaker ECAPA-TDNN, ~100MB, no HF gate, ~2× transcription cost on CPU)
checked out on re-verification (2026-07-13): wespeaker's embeddings run at ~0.67s of compute per second
of audio on a single CPU vs. pyannote.audio's ~2.2s/s — pyannote remains the accuracy/convenience
standard (DER ~11–19%, strong community support) but is materially heavier on CPU, consistent with why
the sketch scoped it out for the Actions-runner-budget path. **One new data point worth recording, not
acting on yet:** a newer library ("Diarize," built on Silero VAD + WeSpeaker ResNet34 embeddings via
ONNX Runtime + GMM/BIC speaker counting + spectral clustering) claims ~7× pyannote's CPU speed at
comparable DER (~10.8% vs. ~11.2% on VoxConverse) — but it's a very recent, single-maintainer project with
no track record here. This research is retained to define the WeSpeaker benchmark comparator and a
possible future fallback; it does not select the production stack. The superseding decision above selects
pyannote first, with a recipe-content-addressed gradual re-diarization path.

### A.1a Engine (2026-09-06, supersedes pyannote-first) — sherpa-onnx + NeMo TitaNet-Small

`citypods/diarize.py`'s `diarize()` now runs `sherpa_onnx.OfflineSpeakerDiarization`: segmentation via the
non-gated `sherpa-onnx-pyannote-segmentation-3-0` ONNX export (same segmentation architecture pyannote's own
pipeline used, just not requiring HF auth), embeddings via `nemo_en_titanet_small.onnx`, agglomerative
clustering via sherpa-onnx's `FastClusteringConfig` at a **calibrated threshold of 1.05** (the library
default of 0.5 badly over-segmented TitaNet's embedding-distance scale — 50+ spurious clusters on an
18-minute clip; 0.5 only ever fit WeSpeaker-ResNet34 by coincidence). Both model files are small (~46MB
combined) and fetched from sherpa-onnx's own GitHub release, not the Hugging Face Hub — **no `HF_TOKEN` is
needed for diarize anymore**, a real operational simplification (`scripts/preflight_diarization.py`'s
gated-model preflight check becomes dead code for this lane). `pyproject.toml`'s `diarize` extra becomes
`sherpa-onnx` in place of `pyannote-audio`.

**Addendum, 2026-09-07 — `window_shift_ratio` raised to 0.3 (sherpa-onnx default 0.1).** A live
production run (denton-tx run #59) logged a real onnxruntime error inside the segmentation
encoder: `Non-zero status code returned while running Where node ... Attempting to broadcast an
axis by a dimension other than 1`. Reproduced deterministically against the exact pinned
`sherpa-onnx==1.13.7`: any continuous span of audio with no VAD-detected pause whose window
count (audio-seconds ÷ (10s window × shift ratio)) crosses a fixed internal buffer (~12288,
~123s at the default 0.1 shift) triggers it. No upstream fix exists as of 1.13.7 (current
release, checked 2026-09-07) and no matching issue was found in k2-fsa/sherpa-onnx's tracker.
`window_shift_ratio` is a real, publicly exposed C-API parameter (since 1.13.5, not an
undocumented workaround); raising it reduces window count for the same audio, which avoided the
error outright on synthetic continuous speech (tested 0.3/0.5/1.0 against spans up to 300s) and
is faster (fewer windows to run).

Accuracy validated against three real, CC BY 4.0-licensed VoxConverse dev clips (not committed —
same "no reference audio in the repo" convention as this doc's original gold set) via
`citypods/speaker_benchmark.py`'s existing `compare()`:

| clip | gold shape | ratio | elapsed_s | turn_cluster_accuracy | boundary_recall |
|---|---|---|---|---|---|
| typical | 4 speakers, 23 turns, 178.8s | 0.1 | 27.7 | 0.814 | 0.804 |
| typical | | 0.3 | 9.4 | 0.825 | 0.804 |
| complex | 17 speakers, 100 turns, 728.4s | 0.1 | 114.3 | 0.868 | 0.670 |
| complex | | 0.3 | 38.6 | 0.861 | 0.675 |
| longturn | 1 speaker, one 305.8s continuous turn, 1019.4s total | 0.1 | 169.7 | 1.000 | 0.125 |
| longturn | | 0.3 | 56.9 | 1.000 | 0.125 |

`turn_cluster_accuracy` at 0.3 is within noise of 0.1 on every clip (+0.011, -0.007, 0.0); speed
improved 2.9-3.0x consistently. `longturn`'s low `boundary_recall` at both ratios is expected,
not a regression: its gold turns are 8 fragments of one continuous single-speaker span (probably
scene-cut boundaries in the source video, not speaker changes), so a diarizer correctly reporting
"one speaker throughout" scores a perfect `turn_cluster_accuracy` but necessarily misses most of
those fragment edges regardless of `window_shift_ratio`. Notably, `longturn` never triggered the
onnxruntime error at either ratio despite its 305.8s span exceeding the ~123s condition — unlike
the synthetic repro, where a gapless span reliably triggered it past ~123s. Real speech apparently
carries enough micro-pauses that the exact gapless-span condition is harder to hit than the
synthetic worst case. This validates 0.3 as a safe, faster default; it does not confirm the
change eliminates the error on arbitrary real audio, which remains an open question pending more
production data. `DIARIZE_PIPELINE_VERSION` bumped "1"→"2" (the actual computation changed, not
just bookkeeping) to force re-diarization of the small number of artifacts computed under 0.1.

### A.1b Silent onnxruntime kernel failures — detected via fd-redirect (2026-09-07)

Production evidence a session-level onnxruntime kernel failure inside `diarizer.process(samples)`
does **not** raise a Python exception and does **not** change `process()`'s return value: R7
Diarization run #59 (GH Actions run 34072536373, "Diarize Denton pilot meetings") logged

```
[E:onnxruntime:, sequential_executor.cc:620 ExecuteKernel] Non-zero status code returned while
running Where node. Name:'/encoder/encoder/encoder.0/mconv.3/Where_1' Status Message:
.../element_wise_ops.h:563 axis == 1 || axis == largest was false. Attempting to broadcast an
axis by a dimension other than 1. 12288 by 15974
```

~4.2s before that same job reported a normal-looking `diarize done ... ratio=0.142` completion,
indistinguishable from any other successful run in the same log — the result was accepted and
published as if nothing had gone wrong. onnxruntime's own C++ logger writes lines like this
straight to the process's stderr file descriptor, bypassing Python's `sys.stderr`/`logging`
entirely, and sherpa-onnx's Python bindings expose no severity/callback hook for it anywhere
(checked directly against the installed package's `__init__.py` and the compiled `_sherpa_onnx`
extension — no config class, `OfflineSpeakerDiarizationConfig` included, has one).

`citypods/diarize.py`'s `diarize()` now redirects the OS-level fd 2 (`os.dup2`) around exactly
the `diarizer.process(samples)` call, captures what onnxruntime wrote to it, and scans for the
`"[E:onnxruntime"`/`"[F:onnxruntime"` (error/fatal) and `"[W:onnxruntime"` (warning) severity
markers. The real fd is restored in a `finally` immediately after the call, before any exception
handling runs, so a genuine crash's own traceback is never captured and lost. A warning-level
line is logged (`[diarize] onnxruntime warning ...`) but does not fail the job; an error/fatal-
level line raises `RuntimeError` from `diarize()`, which `run_diarize_job` propagates unchanged —
`NativeDiarizeStage._run_one()`'s existing per-item exception handling already turns that into
`ep.speakers_error` (deferred/errored, not silently `speakers_synced`) with no new exception path
needed. Safe to redirect fd 2 unconditionally here: `diarize()`/`run_diarize_job` only ever run
inside the isolated `ProcessPoolExecutor` diarize worker (§A.4), never the parent process, so the
redirect's scope is exactly one job's own process, not shared with any other worker or thread.

This is independent of, and a safety net beneath, the `window_shift_ratio` fix in the addendum
above: that fix targets the one condition actually reproduced (a fixed internal buffer inside
the exported ONNX graph, ~12288, crossed by a long continuous span at the default shift), and
raising the default avoids it outright on every case tested so far. This detection instead
catches *any* onnxruntime error-level log during `process()` regardless of cause — known trigger,
some other trigger, or a future regression — so a session-level kernel failure can never again be
silently accepted as a successful `diarize done`. The specific broadcast dimensions in the run #59
evidence above (12288 vs. 15974) were not chased further than the addendum's own root-cause
finding; no existing k2-fsa/sherpa-onnx issue matches this exact failure signature, and filing one
(with the exact node name and dimensions above) remains a separate, upstream-facing follow-up.

### A.2 Module plan

- **`citypods/diarize.py`** — new, mirroring `citypods/asr.py`'s existing shape (model load/cache,
  produce an artifact, no I/O beyond what's handed in): `diarize(audio_path: Path, model: str, *,
  compute_type: str, cpu_threads: int) -> DiarizeArtifacts`, where `DiarizeArtifacts` carries speaker-
  labeled turn segments in **source-time** (the same clock ASR/alignment already operate in before
  serve-time remapping).
- **`citypods/compute/local.py`** — add an `elif job.task == "diarize":` branch (`:54-61` is the exact
  pattern to mirror), lazily importing `citypods.diarize` the same way `asr` is lazily imported (`:27-32`,
  "keep ASR extras cost off import" — the same reasoning applies to wespeaker's own dependency weight).
- **Meeting-wide identity reconciliation** (the sketch's own stated hard part): for long meetings,
  diarize in overlapping windows and reconcile speaker identity **across window boundaries via embedding
  similarity**, not by concatenating independently-numbered per-window labels — the sketch is explicit
  that naive concatenation is wrong, and this pass doesn't relax that. Concretely: each window's speaker
  clusters carry a mean embedding vector; a simple nearest-neighbor match (cosine similarity above a
  threshold) against already-seen embeddings from prior windows assigns a stable meeting-local speaker
  index, falling back to a new index when no match clears the threshold. This is deliberately the
  simplest reconciliation method that respects the sketch's own constraint — not a claim that it's
  optimal, just that it's a real, implementable first cut rather than hand-waved.
- **Source-to-served remap:** diarization's output (source-time turn segments) reuses the existing
  `remap(tl, items, source_id=..., clamp_to=...)` utility (`citypods/timeline.py:302-...`) — the exact
  function `episode_served_chapters` already uses for chapters (`citypods/chapters.py:30-34`). No new
  remap logic; speaker turns are just another `{start, end, ...}` item list.

### A.3 Data model — unify with the existing provider-diarize schema, don't parallel it

**The `speakers_*` fields already on `Episode` (§0) are reused as-is for native diarization output** —
both provider-supplied and natively-computed diarization are conceptually the same artifact (speaker-
labeled turns for an episode), and `_LANE_OWNED_BLOCKS`'s existing `"diarize": {"speakers",
"provider_transcript"}` entry already assumes one unified `speakers` block regardless of which method
produced it. Concrete additions:

- **New `Episode` field:** `speakers_source: Literal["provider", "native"] | None = None` — the one
  genuinely missing piece of provenance; everything else (`key`/`url`/`spec_hash`/`format`/`synced`/
  `confidence`/`pipeline_version`/`error`) already exists and is reused unchanged. Explicit rather than
  inferring provenance from which `pipeline_version` string happened to be stamped — matches this
  project's general preference for explicit provenance fields (`agenda_backup`'s per-item `source`,
  `summary_source`, `review/29`/`review/30`) over implicit inference.
- **New pipeline version:** `DIARIZE_PIPELINE_VERSION = "1"` (`citypods/stages.py`, alongside the existing
  `PROVIDER_DIARIZE_PIPELINE_VERSION = "1"` at `:1233`) — independent constant, so a native-diarization
  model/logic change doesn't force re-deriving provider-sourced speaker data and vice versa.
- **New object key** (mirroring `_provider_diarize_object_key`, `:1302-1303`, dropping the `provider-`
  segment): `f"transcripts/{src_key}/{uid}-diarize-{spec}.speakers.json"`.
- **New spec-hash function**, mirroring `_provider_diarize_spec_hash`'s structure (`:1292-1299`) but keyed
  on the *audio* + ASR transcript spec rather than a provider artifact:
  ```python
  def _diarize_spec_hash(ep: Episode) -> str:
      spec = {"v": DIARIZE_PIPELINE_VERSION, "transcript": ep.transcript_spec_hash}
      blob = json.dumps(spec, separators=(",", ":"), sort_keys=True)
      return hashlib.sha1(blob.encode()).hexdigest()[:12]
  ```
- **Precedence when both exist:** a city with genuinely provider-supplied diarization (rare — most
  providers don't expose it) and a native run both populate the same `speakers_*` fields at different
  times; **provider-sourced, when present and synced, wins** (matches this codebase's general "trust
  city-supplied ground truth over our own inference where both exist" posture, e.g. provider-transcript
  vs. ASR) — native diarization only runs when no synced provider-sourced `speakers` artifact already
  exists for that episode, checked before dispatching a `diarize` job at all (cheap, avoids wasted
  compute on a city that already supplies real diarization).
- **`speakers.json` schema** (both sources, unified): `{"version": "...", "speakers": [{"speaker_index":
  int, "turns": [{"start": float, "end": float}], "embedding_confidence": float | null}]}` —
  `speaker_index` is meeting-local only (§A.2's reconciliation output), **not** the cross-meeting stable
  identifier (§3 introduces that separately, only once a human confirms a name).

### A.4 Budget, concurrency, and memory (2026-09-06, supersedes "not designed further here")

Per the sketch's own explicit note (carried forward): diarize does **not** reuse ASR's H14d budget
coefficients — but unlike the pyannote-first design, TitaNet-Small's speed makes *concurrency* the real
lever, not just a single-item admission check, so this needed real design rather than deferral to
telemetry. Measured on three genuinely different GH Actions runner CPUs (AMD EPYC 9V74/Zen4, Intel Xeon
6973P-C, AMD EPYC 7763/Zen3 — sampled via a throwaway `workflow_dispatch`-adjacent probe branch, not
guessed from local Apple Silicon numbers, which gave the wrong per-job thread optimum when cross-checked):

- **Per-job thread count is not "more is better."** Single-job latency is minimized around **2
  onnxruntime threads** on every sampled chip (RTF 0.072-0.089) — 3 and 4 threads were consistently
  *worse* than 2 (diminishing, then negative, returns from thread-coordination overhead on a model this
  small). This held on both VNNI-capable chips and the older Zen3 chip without AVX-512 at all.
- **Throughput (backlog clearing) wants a different number than latency does.** Four independent
  single-threaded worker processes running concurrently beat every other split tested — including 2
  workers × 2 threads — for aggregate audio-seconds-processed-per-wall-second, by 65-78% over one process
  using all 4 threads on a single meeting, consistently across all three chips. **Production target: a
  pool of `W` single-threaded sherpa-onnx workers, `W` = available vCPUs (4 on the standard GH Actions
  runner), not fewer workers with more threads each.** This is a real architecture change to
  `NativeDiarizeStage.process()` — from its current strictly serial `for ep in episodes:` loop to a small
  scheduler around `concurrent.futures.ProcessPoolExecutor(max_workers=W)`.
- **Admission ordering: best-fit-decreasing, one rule serving two goals.** The concern driving this design
  (raised directly, not incidental): naively processing the backlog in existing newest-first order risks
  either (a) a long meeting getting starved indefinitely if short meetings keep filling free slots as the
  deadline approaches, or (b) the opposite failure of one long meeting blocking short ones from ever
  starting. **Whenever a worker slot frees, admit the largest not-yet-admitted candidate whose estimated
  runtime still fits before the deadline** — not just the next one in queue order. This single rule
  produces both required behaviors without an explicit phase switch: early in the run, when the remaining
  budget is large, "largest that fits" *is* the longest meeting in the backlog, so long meetings get first
  claim on a worker while there's maximum runway (no starvation); as the remaining budget shrinks, fewer
  long candidates satisfy the fits-check, so admission naturally narrows to progressively shorter meetings
  — a soft landing with no threshold to tune.
- **Seed the runtime estimate — do not repeat run 51's cold-start bug. (Shipped 2026-09-06.)**
  `DiarizeRuntimeLog` started with zero samples, so `_diarize_fits_remaining_budget` unconditionally
  admitted the very first candidate with no cap — the exact mechanism that let one pyannote episode
  consume an entire run's budget in run 51, and a hole the engine swap would otherwise have *reopened*,
  since changing the recipe string discards every measured sample. `DIARIZE_DEFAULT_RUNTIME_RATIO = 0.2`
  (rounding up the worst measured single-threaded RTF, ~0.137) now backs
  `DiarizeRuntimeLog.estimate_seconds`, which no longer returns `None`; `has_samples_for()` distinguishes
  a measured estimate from the seed, and the per-attempt log line marks which one it used. Measured
  samples replace the seed as soon as the first item under a recipe completes.
- **A two-tier cutoff, matching ASR's existing pattern.** Diarize today has only
  `diarize_start_cutoff_minutes` — no backstop. ASR already solved this with
  `asr_start_cutoff_minutes` + `asr_backstop_minutes` (`run.py:2848`). With concurrency, a hard backstop
  matters more: it must stop *admitting new work* with enough margin below the job's real 6h
  `timeout-minutes` that every already-admitted worker can finish (or be cleanly cancelled) before GitHub
  kills the job and every in-flight worker's progress is lost, not just the newest one.
- **Memory pressure is a second, independent admission constraint — measured, not assumed.** Peak RSS per
  single worker fit a clean, near-hardware-independent linear model across all three sampled chips:
  **≈350MB base (model + onnxruntime arena) + ≈650MB per hour of audio** (measured points: 5min→~377MB,
  20min→~509MB, 60min→~929MB; identical within noise on Zen4/Intel/Zen3 alike, confirming memory scales
  with audio/model size, not CPU microarchitecture). The standard runner has 16GB total; reserving ~2GB
  for the OS/runner/other job steps leaves **~14GB usable**. At `W=4`, four workers each diarizing a
  typical 1-3h meeting use only ~6-9GB — comfortable — but four *simultaneous* 6h+ meetings would approach
  ~17GB, over budget. **The admission loop must therefore check both constraints before assigning a
  candidate to a free slot**: (1) a worker slot is free, (2) the candidate's time-estimate fits before the
  deadline (existing check, generalized to best-fit-decreasing above), and (3) `sum of (350MB + 650MB ×
  hours) across all currently in-flight workers, plus this candidate's own estimate, stays under the
  ~14GB ceiling`. When (3) fails despite a free slot, skip to the next-largest candidate that clears both
  checks rather than blocking the slot — CPU concurrency (4) is the binding constraint almost all of the
  time; memory only binds at the long-meeting/high-concurrency extreme, but silently ignoring it risks the
  exact outcome this note exists to prevent: GitHub OOM-killing the runner mid-batch.

**Implementation status (2026-09-06): shipped.** `NativeDiarizeStage.process()` now splits into
candidate collection (every cheap filter, up front — admission needs the whole eligible set in hand to
pick a best fit), then a pool: `_DiarizeAdmission` (best-fit-decreasing claim under a lock),
`_diarize_executor` (a `spawn` `ProcessPoolExecutor`, or an inline executor when one worker wide), one
thread per worker slot so each in-flight item gets its own `PROGRESS` entry, `MemoryReservation` for the
predicted-peak-RSS gate, and a single `finalize_lock` around every shared-state mutation (episode fields,
turn-evidence map, runtime log, stats, storage upload). Config: `speakers.workers` (default: one per
vCPU) and `speakers.memory_budget_mb`; `diarize_backstop_minutes` (default 320) adds the second tier.

**Gap found and closed (2026-09-06): the "skip to the next-largest candidate" rule above was never
actually implemented.** The shipped `claim()` picked a candidate by time-budget fit alone; the memory
check happened separately and later, in `_run_one`'s unconditional `reservation.reserve()` call — which
*blocks* until headroom exists rather than trying a different, smaller candidate. A worker that claimed
a too-big candidate therefore held its slot hostage for however long the memory took to free, exactly the
outcome bullet (3) above says to avoid. Confirmed in production (denton-tx, 2026-09-06): three of four
workers sat blocked in `reserve()` for 20+ minutes on candidates needing 5.9-7.3GiB against ~3.8GiB free,
one long meeting running alone, while queue order — not fit — decided whether anything shorter got to
run in the meantime. Fixed by making `claim()` itself memory-aware: it now tries `MemoryReservation`'s
new non-blocking `try_reserve()` for each time-fitting candidate in longest-first order, returns the
first one that fits *both* budgets (committing the reservation atomically, so `_run_one` never reserves
it twice), and only falls back to the old blind-claim-and-block behavior when nothing pending fits the
memory that's free right now — at which point blocking genuinely is the only option.

**One residual gap, stated precisely:** the backstop marks the item deferred and closes admission, but
does not *kill* the straggler subprocess — portably terminating a pool worker needs 3.14's
`terminate_workers()`, and this targets 3.12. The stage still returns normally, so records/state are
persisted as usual; only the interpreter's final exit waits on that worker, bounded by the workflow's own
`timeout-minutes: 330`. Admission (estimate + reserve vs. remaining budget) is what actually keeps a run
inside its window; the backstop is the net for an estimate miss, not the primary control.

**RSS model re-validated at longer durations, 2026-09-07.** The original memory model (above) was only
measured up to 60min; run #59 crashed with a `BrokenProcessPool` on a 15h outlier, raising the question
of whether real peak RSS accelerates past that range in a way the linear model would dangerously
underestimate. Re-measured 5min-8h locally (macOS, `sherpa_onnx==1.13.7`, `num_threads=1`, under the new
`DEFAULT_WINDOW_SHIFT_RATIO=0.3` from the addendum above — not the stale 0.1 the crashed run used):

| hours | measured peak RSS | shipped formula (350MB+650MB/hr) | formula vs. measured |
|---|---|---|---|
| 0.083 (5min) | 425MB | 404MB | −4.9% |
| 0.333 (20min) | 553MB | 567MB | +2.5% |
| 1.0 (60min) | 714MB | 1000MB | +40.1% |
| 2.0 | 1428MB | 1650MB | +15.6% |
| 4.0 | 2112MB | 2950MB | +39.7% |
| 8.0 | 4082MB | 5550MB | +36.0% |

Best-fit across all six points: **368MB + 461MB/hr, R²=0.9954** — a genuinely linear relationship, no
accelerating/superlinear growth through 8h. The shipped formula overestimates real usage at every point
past 5min (that one point's −4.9% gap is 20MB absolute, immaterial), so it remains conservative rather
than unsafe. If the same linear trend held to run #59's actual 15h outlier, it would predict ≈7.3GB —
nowhere near exhausting a 16GB runner alone, which reframes that crash: more likely attributable to the
stale 0.1 window-shift ratio (fixed above) and/or two large jobs co-admitted under the pre-fix blind
scheduler (fixed by the memory-aware `claim()` above) than to the RSS model itself being wrong.

**Formula left unchanged, not tightened toward the new fit**, and this is a deliberate methodology
call, not an oversight: this re-validation ran on local Apple Silicon, not the GH Actions Linux runners
production actually uses — and §A.1a's engine-selection trial explicitly warned that Apple Silicon
numbers "gave the wrong per-job thread optimum when cross-checked" against real runner hardware.
Tightening a memory-safety budget on unvalidated-platform data would repeat that exact mistake, and the
existing formula is already proven safe against the new data, so there is no forcing reason to. The
genuinely open question is real GH Actions measurement past 60min, including the actual 15h scale where
the crash happened — not measured here (estimated ~50min of compute for that one point alone) and left
for a future pass if it becomes worth the runner time, e.g. via a throwaway `workflow_dispatch` probe
matching how §A.1a's original CPU comparison was done.

**OOM proof instrumentation + a fixed spike margin, 2026-09-07 — narrowing "more likely
attributable to..." above from a plausible story to something the next occurrence can actually
confirm.** The reframing two paragraphs up is reasoned from indirect evidence (a stale ratio, a
pre-fix scheduler) — neither run #59 nor its own log directly proves memory exhaustion was the
proximate cause, and asked directly "can we prove this," the honest answer was no. Three gaps,
closed independently of chunking (§A.4 addendum elsewhere) since none of them depend on it:

- **The only genuinely authoritative signal was never being captured.** Every log so far is this
  project's own app-level view (the 60s heartbeat, `MemoryReservation`'s bookkeeping) — real, but
  a *trailing*, coarse-grained approximation of what the OS actually did, and silent entirely if
  the kernel OOM-killer fires between two 60s samples or reaps the process before the next line
  of Python ever runs. Only the kernel's own log (`dmesg`'s `Out of memory: Killed process ...`)
  names the actual victim and its RSS at time of death, unambiguously. `r7-diarization.yml` now
  captures `dmesg`/`free -h`/`/proc/meminfo` in an `if: always()` step immediately after the
  diarize step — GH Actions runs `always()` steps during its own cancellation sequence, before
  the runner is torn down, so this should still fire even on an external SIGTERM. Its *absence*
  of an OOM line is equally informative: it would mean the kernel killer never fired at all,
  pointing back toward an external/control-plane cause (H-A's family) instead.
- **Peak-RSS attribution was too coarse to pin a specific candidate.** The heartbeat samples the
  whole runner every 60s, aggregating every concurrent worker together — exactly why run #63's
  own numbers (`mem_avail` flat at `3.0GiB` for the final 10+ minutes, load pinned at `~2.0/4`)
  could neither confirm nor rule out a transient spike between samples. `run_diarize_job` now
  logs `peak_rss_mb` (from Linux's own `VmHWM` "high water mark" counter, added as
  `citypods.resources.process_peak_rss_bytes` — deliberately *peak*, not `process_rss_bytes()`'s
  existing *current* reading, which a since-freed spike would never show) for every candidate,
  and a genuine Python-level `MemoryError` or `OSError(errno=ENOMEM)` is now caught and re-raised
  with that same reading attached rather than reported as a generic, unremarkable diarize error.
  For this to attribute a peak to one specific candidate rather than "the highest peak any
  candidate this worker process has ever seen" (`ru_maxrss`/`VmHWM` are both monotonic for a
  process's whole lifetime, and the diarize pool reuses worker processes across many candidates
  by default), `_diarize_executor` now sets `max_tasks_per_child=1` — a fresh `spawn` per
  candidate, costing on the order of a couple of seconds against runtimes measured in minutes to
  hours. **Caveat stated plainly: a hard kernel OOM-kill still runs none of this** — the process
  is reaped from outside before any Python code, including this logging, gets to execute. That
  gap is exactly what the `dmesg` capture above exists to cover instead.
- **A fixed spike margin, sized from concrete evidence already in hand, not a guess.** Asked
  directly whether reserving more memory could simply avert this: the recurring `Where node`
  broadcast error's own logged dimensions (run #59: `12288 by 15974`; runs #61-63: `12288 by
  50599`) imply an attempted allocation up to `12288 * 50599 * 4` bytes (float32) for that one
  intermediate tensor alone — **≈2.49GiB** — on top of whatever steady-state RSS a job already
  holds when it happens, which the linear model above has no way to anticipate. Run #63's own
  heartbeat showed only `~3.0GiB` genuinely free at the exact moment its error fired: close
  enough to that figure that a spike landing right then plausibly would have been the tipping
  point. `DIARIZE_RSS_SPIKE_MARGIN_BYTES = 3GiB` (`citypods/diarize.py`) is now subtracted once
  from the diarize `MemoryReservation` ceiling via `diarize_memory_ceiling_bytes()` — once from
  the *ceiling*, deliberately not once per concurrent worker, since the trigger is data-dependent
  and rare, not a certainty every worker hits in lockstep; multiplying it by worker count would
  have cost far more admitted concurrency than the risk being defended against justifies. This is
  a defense-in-depth mitigation, not a fix for the broadcast bug itself — chunking (elsewhere in
  this addendum) and the fd-redirect error detection (§A.1b) are what actually address that; this
  bounds the *consequence* of it recurring before either lands, or of some other, unrelated
  future spike doing the same thing.
- **Not proven by this PR, stated as plainly as the instrumentation gap that motivated it:** none
  of the above establishes, after the fact, that OOM was run #63's actual cause — it could only
  have done that if it had already been in place *before* run #63. What it does is close the gap
  so the *next* occurrence (this bug is not otherwise fixed yet) produces a `dmesg` line and a
  per-candidate peak-RSS reading tight enough to actually settle the question, rather than the
  same "plausible, not provable" position this run left things in.

**A live production incident, caught by the new instrumentation above and reported directly,
2026-09-07 — `_attach_embeddings` had zero onnxruntime error detection, and it was actively
corrupting episodes marked successful.** With #1592's peak-RSS logging live on `main`, a running
`enrich --lane diarize` job's own log made the pattern directly visible: the recurring `Where
node` broadcast error fired five separate times, and every single time it was immediately
followed by that same candidate's `peak_rss_mb` print, then a normal `diarize done` completion
— never a `diarize error`. That is proof, not inference: `process()`'s own onnxruntime check
(§A.1b, live on `main` well before this session) would have raised and marked the episode
`speakers_error` had the error occurred there — since every one of the five instead reported
success, the error was firing somewhere `process()`'s check doesn't cover. `_attach_embeddings`
is exactly that gap: its per-turn embedding-extraction loop had only a bare `try/except
Exception: return` around itself, which catches genuine Python exceptions but not onnxruntime's
own C++-logged, non-raising kernel failures — the identical failure mode §A.1b already
documented for `process()`, just at a second call site nobody had covered. **What was actually
at risk in those five (and any earlier, silently-affected) episodes, precisely, not vaguely:**
segmentation and clustering (turn timing, which turns belong to which local speaker) are
unaffected — proven by the same logic above, since a `process()`-level failure would have
raised. Only the embedding vector for whichever turn(s) triggered the error is corrupted,
feeding the separate R7 identity/naming layer with a wrong voice-print for that turn, not the
published diarization turns themselves.

- **The fix: `_attach_embeddings` restructured to match `process()`'s own contract** —
  extractor-construction failure remains best-effort (a missing/unusable model still leaves
  every turn anonymous rather than failing the artifact), but the per-turn loop now runs inside
  the same `_capture_onnxruntime_stderr()` fd-redirect §A.1b already built, and raises
  `RuntimeError` on any captured error-level line once the loop completes — no longer
  best-effort, for the same reason `process()`'s own check isn't: a corrupted embedding can
  merge into the wrong cluster and get published with someone else's turns attributed to it,
  which is worse than no embedding at all. Restructured the loop itself to try each turn
  independently in the process (a genuine, separate resilience gain, not just the error
  detection): one Python-level turn failure no longer sacrifices every other turn's embedding,
  where the prior single try/except around the whole loop would have.
- **`DIARIZE_PIPELINE_VERSION` bumped "2"→"3".** Asked directly whether this needs a version
  bump to get the affected episodes reprocessed: yes, and a *version* bump specifically, not a
  targeted reprocess of just the five uids caught live in this one log — the failure is silent
  by definition, so there is no way to know which other, already-`speakers_synced=True`
  episodes hit this same gap in earlier runs without literally reprocessing everything anyway.
  Costs re-diarizing every currently-synced episode (a real cost, most of which were already
  fine and will produce an identical result), but matches this project's own established
  convention (the `window_shift_ratio` fix's "1"→"2" bump above, same reasoning) and is the only
  way to guarantee every historically-affected episode gets a chance to either succeed cleanly
  or now correctly fail loud instead of silently corrupting.
- **The peak-RSS numbers `#1592`'s own logging captured at each of the five incidents turned
  out to matter, asked about directly.** Comparing each candidate's logged `peak_rss_mb` right
  at its error against the conservative `350MB + 650MB/hr` formula (§A.4 above): two of five
  landed close to predicted (+1%, +8%), but three ran meaningfully hotter — +24% (8.78h
  recording), +31% (4.76h), and worst, +45% on the 15.09h outlier (14.7GiB observed vs. 10.2GiB
  predicted, a ~4.5GiB gap on its own — already bigger than the 3GiB spike margin §A.4 shipped
  with #1592). The overshoot scaling with recording length/turn count rather than looking like
  one fixed-size spike is a real, different mechanistic hint from the single-incident tensor-size
  estimate the original 3GiB margin was sized from: consistent with onnxruntime's memory arena
  growing (and, characteristic of arena allocators, never shrinking back) a little further on
  each degenerate kernel execution within one process — a long recording with more turns has
  more independent chances to ratchet it up over the course of one `diarize()` call.
  `DIARIZE_RSS_SPIKE_MARGIN_BYTES` raised 3GiB→5GiB, past the worst *observed* real gap
  (~4.5GiB) rather than just the worst *modeled* tensor size, for headroom against a
  still-longer recording ratcheting further. This also reframes chunking's own memory case
  (elsewhere in this addendum) with a mechanism more durable than a fixed margin: a fresh chunk
  gets a fresh process and a fresh onnxruntime arena, directly bounding how much any *one*
  process's arena can ratchet up regardless of how many turns in that chunk trigger the bug —
  where this margin is a stopgap sized for whatever runs before chunking lands or without it.
  **Not done here, flagged as a real next step:** the per-turn loop above still runs every
  remaining turn after the first error is detected, rather than breaking out early once the
  job's fate (raise, fail the episode) is already sealed — on the arena-ratchet theory, stopping
  early would directly bound how much *further* a bad file's peak RSS can climb after its first
  bad turn, not just after the fact via a bigger margin. Deferred rather than bundled into this
  same fix: it needs `_capture_onnxruntime_stderr()` to expose a mid-capture read (currently only
  finalizes `captured["data"]` on context exit), a real if modest restructuring of an
  already-shipped, already-tested function, and this fix was prioritized to ship fast given it
  was actively corrupting production data at the time it was found.

**Root-caused, then fixed at the source, 2026-09-07 — not just detected anymore.** Per direct
instruction, built a durable local corpus (`~/citypods-onnx-repro-corpus/`, outside `/tmp` and
outside any git worktree so it survives a reboot) from real production audio: pulled the 5
episodes behind the incident above from durable storage (public CDN, no B2 credentials needed
for the audio itself), located every individual turn in each that actually triggers the error
(not just "the file"), and isolated each as a standalone clip. **13 real failing turns, across
5 independent real recordings**, none synthetic.

- **The exact root cause.** Every one of the 13 turns' broadcast-error dimensions satisfy
  `X = duration_seconds × 100` (to rounding) — the mismatched dimension is simply the turn's own
  frame count at a 100fps/10ms-hop rate. The fixed side of the mismatch, `12288`, is therefore
  `12288 ÷ 100 = 122.88 seconds`: NeMo TitaNet-Small's exported ONNX graph has a hard internal
  buffer sized for at most 12288 frames, baked in at export time and never generalized to a
  longer input. **Confirmed experimentally, not just by regression:** truncated the
  closest-margin real failing turn (124.20s, only 1.32s over) to several lengths and re-ran
  extraction on each — 122.50s and exactly 122.88s both succeed; 123.00s and the original
  124.20s both fail, identically, every time. This is a hard cliff, not a fuzzy or
  content-dependent threshold, and it fully explains the ~1% real-audio incidence found earlier
  and the num_threads/chunk-0 discrepancy noted above (that window simply didn't happen to
  contain a turn past 122.88s — not a threading effect, a red herring since resolved).
- **This corrects the "command-line option / different threshold" question directly:** checked
  `SpeakerEmbeddingExtractorConfig` (`model`, `num_threads`, `debug`, `provider` only — no
  shift/window parameter analogous to `window_shift_ratio`), so there is no tunable to nudge.
  `window_shift_ratio` only affects where *segmentation* draws turn boundaries; even if a
  different value shifted some borderline turn a few frames either way, a turn genuinely 30s,
  90s, or 3400s past the 122.88s cliff (several of the 13 are) would fail regardless. The
  trigger is duration, full stop, not "content" in any sense a shift ratio could routinely dodge.
- **The merge-vs-monologue question, checked, not assumed.** A turn this long (average real
  turn length ~10.5s, so 120s+ is already a 10x+ outlier) could plausibly be a segmentation
  failure merging two different speakers into one turn rather than one person talking
  continuously — which would make truncating it and using the result as *the* turn's identity
  actively wrong for whichever speaker falls in the untruncated remainder. Checked directly: for
  every one of the 13 real turns, split into 15s sub-windows and compared pairwise by cosine
  similarity end to end — every window stayed consistently similar to every other (0.75-0.95
  across all 13 turns, no case showing a sharp drop), well above `CHUNK_MERGE_MIN_COSINE=0.45`'s
  same/different-speaker separation calibrated elsewhere in this addendum. All 13 are genuine
  single-speaker continuous monologues (most plausibly extended staff presentations or council
  remarks) — a segmentation merge artifact would show a cliff partway through and none did.
- **The fix: `_attach_embeddings` truncates any turn past `DIARIZE_MAX_EMBEDDING_TURN_SECONDS`
  (120.0s — under the measured 122.88s cliff for margin) before extraction, not after.** This is
  prevention, not just the detect-and-raise safety net above: re-ran the *actual, unmocked*
  `_attach_embeddings` against all 13 real corpus clips post-fix, and all 13 now produce a real
  embedding with no error — zero of thirteen still fail. The safety net stays underneath, for
  any other, not-yet-characterized trigger of this same broadcast error and for a bug in the
  truncation logic itself. Truncation changes nothing about the turn's own recorded `start`/
  `end` (still the full segmentation-determined span, so downstream transcript/turn timing is
  untouched) or any other turn's boundaries — only the audio window handed to the extractor for
  *that turn's own* embedding. `turn["embedding_truncated"] = True` records which turns were
  affected, so this stays visible in the stored artifact rather than silent.
- **Corpus preserved for future work**, not thrown away after use: the 13 real clips (each with
  a manifest recording the source recording, exact turn boundaries, and the original error text)
  live at `~/citypods-onnx-repro-corpus/onnx_repro_corpus/`, deliberately outside `/tmp` (wiped
  on reboot, learned the hard way mid-investigation) and outside any git worktree. Useful for:
  validating any future change to this code path against real failure cases directly rather than
  only mocks, and as the evidence base for an upstream k2-fsa/sherpa-onnx bug report (not yet
  filed) — the exact node name, the precise 122.88s/12288-frame threshold, and confirmation this
  reproduces on the pinned `sherpa-onnx==1.13.7` are all now in hand for that report.

**Memory margin cut back down, and a memory-dominant candidate given adaptive threads,
2026-09-07 — a live production run surfaced a real, self-inflicted throughput regression from
the previous addendum's own 5GiB spike margin.**

- **What the log showed.** With #1593 merged, a run admitted the 15.09h outlier
  (`uid=1117de8e39612576`) and reserved `8.7GiB` against an `8.7GiB` ceiling — 100% of the
  budget, from one candidate. Three other candidates (5.9-7.3GiB each) sat blocked in
  `reserve()` for the giant file's *entire* runtime. `need=8.7GiB` was not this candidate's real
  need: `MemoryReservation._clamp()` caps any single request at the whole budget ("a single huge
  estimate must still run alone instead of deadlocking") — its actual steady-state estimate,
  `350MB + 650MB/hr × 15.09h ≈ 9.92GiB`, already exceeded the `14000MB − 5120MB(margin) =
  8.67GiB` ceiling on its own, so the clamp fired and the bookkeeping understated it.
- **But the margin wasn't the primary cause — checked directly, not assumed.** Computed the
  same admission math at margin=0GiB (raw 13.67GiB ceiling): the giant candidate's own 9.92GiB
  estimate plus even the *smallest* waiting candidate (5.9GiB) already sums to 15.82GiB, over
  the full raw budget with no margin subtracted at all. This exact batch — four very long
  recordings whose combined needs can't fit two-at-a-time under any reasonable margin size —
  was always going to serialize to one candidate at a time; the margin only changed whether the
  giant candidate's own reservation got needlessly clamped, not whether concurrency was
  possible. Confirmed the margin still cost something real, though: at the previous 3GiB margin
  (10.67GiB ceiling) the giant candidate would have fit unclamped with ~0.75GiB genuinely spare;
  at 5GiB, zero.
- **Cut back to 1GiB** (`DIARIZE_RSS_SPIKE_MARGIN_BYTES`, `citypods/diarize.py`), not removed
  outright. The 5GiB sizing defended against RSS overshoot correlated with the "Where node" bug
  repeatedly firing within one process — a mechanism the truncation fix above now prevents at
  the source for the exact input class that caused every one of those five incidents. With the
  degenerate-kernel-execution driver of that overshoot mostly closed off, the margin's remaining
  job is ordinary platform/model variance, which the RSS formula's own proven conservatism
  (overestimates real measured usage by up to +40%, §A.4 above) already covers most of — 1GiB is
  a modest cushion for the rest, not zero, but far less likely to needlessly clamp a single
  large, otherwise-legitimate candidate the way 5GiB did.
- **Adaptive threads for a memory-dominant candidate — deliberately not #1496's design.**
  Asked directly to add this: when admitting a candidate whose own predicted need exceeds 65% of
  the total memory ceiling, `_DiarizeAdmission.claim()` now grants it `_DIARIZE_SOLO_THREADS`
  (2) instead of the pool's default 1 — the same single-job latency optimum already measured
  (this addendum's own opening section) — because a candidate that dominant structurally leaves
  little or no room for other work to run concurrently, so the CPU those other configured
  workers would have used sits idle behind it rather than being competed for. This is
  *deliberately* not the per-worker adaptive scheme #1496 shipped and #1507 had to revert: that
  design let every worker independently decide "am I running alone" from its own local view and
  raced two workers into both bumping at once, oversubscribing the runner's own agent past what
  it could service. This one is decided once, centrally, inside `claim()`'s own lock, as a pure
  function of one candidate's need against the fixed budget — no worker ever reacts to another's
  live state — and a new `_committed_threads` counter (incremented/decremented under the same
  lock, released in `_run_one`'s `finally` alongside the memory reservation) is a hard, real-time
  ceiling checked *at the moment of granting*: a bump is only given when it is proven, right
  then, to keep the pool's total committed thread count at or under the runner's real vCPU count
  (`os.cpu_count()`, not the configured `workers`, which may be set higher) — never assumed safe
  from a static worst-case argument the way the reverted design implicitly was.
- **`MemoryReservation.budget_bytes`** (`citypods/resources.py`) is a new read-only property
  exposing the fixed ceiling itself, needed by the dominance check above and not previously
  exposed (only `reserved_bytes`, how much is currently committed, existed).

---

#### A.4 addendum (2026-12-27): production peaks run over the model

Five of seven runs ended with the hosted runner losing communication, which leaves no log or
`dmesg`, so memory exhaustion is inferred rather than proven. A successful run from the same period
showed peaks of 1.16-1.43 times the `350MB + 650MB/hr` prediction (worst: 7.3GiB predicted,
10.2GiB measured) and a parent process holding 3.6GiB that no budget counted. The per-hour term is
now 950MB, which covers that worst case, and `speakers.memory_budget_mb` is 12000. One meeting long enough to exceed the ceiling
alone (about 12 hours) still runs by itself and can still exhaust the runner.

**Update 2026-12-29:** it did. One 15.1h meeting was claimed first on every run (longest first) and
killed the runner each time, so most runs failed and nothing recorded the attempt. A meeting whose
predicted peak exceeds the whole ceiling (about 11 hours at current settings) is now deferred as
`exceeds-memory-ceiling`, with a run warning, instead of being clamped to run alone. It is offered
again when the ceiling or the memory model changes.

### A.5 ProviderTranscriptDiarizeStage retired, 2026-09-08 — its label format never once matched

**What it was.** `ProviderTranscriptDiarizeStage` (stage name `"diarize"`, PT-PR6, predates R7)
derived speaker turns for free from a provider-supplied caption that already carried inline
`NAME: spoken text` labels — cheap text parsing, no audio, no model. It ran in every
`default_stages()`/`enrich_stages()` pass alongside R7's `native_diarize`, under the shared
`"diarize"` lane.

**Investigated after a routine question about what `diarize: 0 ran, 2001 reused, 0 queued,
0 errors (0s)` in a production log meant.** That line turns out to answer a different question
than it first suggested: a citywide survey of every city/source group with a provider-aligned
transcript on record — Addison, 18 separate Austin boards, Dallas, Denton, Travis County; every
provider currently integrated — found **zero** episodes, anywhere, with `speakers.source ==
"provider"`. The stage had only ever been evaluated on 13 episodes total (all in Denton), and
every one came back `diarize_status: "no-speaker-labels"`.

**Root cause, confirmed by reading the raw provider-aligned VTT text directly, not inferred.**
`_SPEAKER_PREFIX_RE` required a colon-delimited prefix (`^([A-Z][A-Za-z0-9 .,'&/-]{1,80}?):\s+
(.+)$`). No caption vendor in this project's provider mix ever emits that shape. What real
captions contain instead, confirmed per-vendor:

- **Plain undifferentiated text** (Austin, Dallas, Addison — the majority): raw ALL-CAPS
  speech-to-text, zero speaker markers of any kind.
- **A bare `>>` chevron** (Denton, and heavily — Travis County: 822 chevron lines in one sampled
  episode alone): the standard CART/live-captioning speaker-*change* marker, carrying no identity
  — a name appearing nearby is ordinary spoken prose ("MY NAME IS AMANDA WOZNIAK"), never
  structured metadata.

`no-speaker-labels` was the *correct* output every time — the regex never malfunctioned, its
precondition just never held against any real data source this project ingests. A "filter valid
vs. invalid labels" fix at the `reused` check (`citypods/stages.py`, previously line ~7034) was
considered and rejected: there was never any successfully-extracted data flowing through that
path to filter, on any city, ever.

**Retired outright**, not patched — `ProviderTranscriptDiarizeStage`, `PROVIDER_DIARIZE_PIPELINE_
VERSION`, `_provider_diarize_spec_hash`/`_provider_diarize_object_key`, `_SPEAKER_PREFIX_RE`, and
`_speaker_turns_from_cues` are all removed from `citypods/stages.py`; the stage is dropped from
`default_stages()`/`enrich_stages()`; `LANE_STAGES["diarize"]` and `records._LANE_OWNED_BLOCKS`/
`_LANE_OWNED_STAGE_STATUS["diarize"]` now cover only `native_diarize`. `/admin/status`'s
provider-transcript-rollout panel drops its diarize sub-section (align status, an unrelated
sibling feature reusing the same `provider_transcript` record, is untouched). The
`"provider-transcript-diarize"` work class stays recognized in `citypods/ops/workqueue.py`'s
`WORK_CLASSES` (so any pre-retirement manifest entries keep reaping normally) but is no longer
emitted for new episodes.

**Migration for any stale `speakers_source == "provider"` episode.** `NativeDiarizeStage.
_collect_candidates` used to permanently skip (`stats.reused += 1`) any episode whose
`speakers_source == "provider"` — with the stage that set that field retired, that check now
instead clears every stale field (`speakers_key`, `_url`, `_spec_hash`, `_format`, `_synced`,
`_confidence`, `_pipeline_version`, `_source`) so the episode falls through into a real native
diarization pass exactly as if it had never been touched — not silently treated as done forever.

**Ordering bug found and fixed before this shipped: the clearing must run before the
`pilot_selected` gate, not after.** As first written, the clearing sat *after* the
`pilot_selected(...)` check, which `continue`s past the rest of the loop body for any episode
whose body isn't in the R7 pilot (today: only Denton City Council, `711` of `2164` episodes —
everything else, `1453` episodes, never reaches the clearing at all). A non-pilot body's stale
provider artifact would therefore never get cleared by anyone: native diarization is never going
to touch a non-pilot body either, so nothing else in the pipeline resets the field. Moved the
clearing above the `pilot_selected` check so it is unconditional — whether the now-clean episode
goes on to become a real diarize candidate is still entirely up to `pilot_selected` afterward.

**How many episodes actually need this migration is genuinely unresolved, not zero.** A direct
census of live Denton state (2,164 records; cross-checked three ways — a raw field scan, the
production `pull_state()` path, and a full replay of the retired stage's exact reused-check logic
against that data) finds zero episodes with `speakers_source == "provider"` today, and only 13
records ever had a `provider_transcript.known_good` entry at all (all `no-speaker-labels`). But
two real production runs (#64 and #67) each logged `diarize: 0 ran, ~2000 reused` for this exact
stage shortly before retirement — a figure the retired stage's own code cannot produce against
that same live data no matter how it's replayed (the reused check requires `known_good` present,
capping it at 13, not ~2000). That gap was investigated at length and not resolved. It doesn't
change the retirement's actual evidentiary basis (reading raw provider-aligned caption text
directly, across many cities, and finding no vendor ever emits a colon-prefixed label — untouched
by this counter mystery), but it means "no live episode is affected" was never a safe claim to
rely on, which is the whole reason the migration exists as a real code path rather than being
dropped as unnecessary once the live census came back at zero.

**A genuinely different, and likely harder, upstream issue was found along the way and is not
part of this retirement**: the underlying `nemo_en_titanet_small.onnx`/`_large.onnx` export has a
hard 122.88s embedding-extraction ceiling (root-caused and truncation-fixed in PR #1593/#1594,
above) that traces to NVIDIA NeMo's own export path, not sherpa-onnx's application code — reported
upstream at k2-fsa/sherpa-onnx#2462 with the exact root cause added, comment drafted but not
posted pending the user's go-ahead per this project's publish-to-external-repo convention.

---

## Part B — Minimal attendee extraction (Phase F #14, pulled forward)

### B.1 Scope, restated precisely (unchanged from the L1 sketch, now grounded)

**Only the name list of who was present at a meeting, parsed from released minutes.** Explicitly **not**
in scope: vote/roll-call tallies, platform per-member metadata linkage, or the entity model — all stay in
Phase F's fuller attendee/vote item (`review/11` §5.3), confirmed unchanged by this pass. The reason this
minimal slice exists at all: diarization (Part A) produces only anonymous voice clusters ("Speaker 2");
turning that into a real name needs *some* ground-truth name list to match against, and released minutes
are the cheapest real source of one.

### B.2 Input source — a direct, concrete payoff from R3's already-matured work

**Minutes documents are already a distinct, named link type this session's own R3 work established** —
`citypods/providers/civicclerk.py:62-67`'s `_FILE_TYPE_LINKS` maps `"Minutes"` to `"minutes"`, structurally
identical to the `"Agenda Packet"` → `"agenda_packet"` gap R3 found and proposed closing
(`review/15` issue 9). **Same fix, same file, same one-line wiring gap** — `Episode.links["minutes"]`
needs the identical `_published_links`-through-to-`Episode.links` wiring R3 already proposed for
`agenda_packet`. Once wired, attendee extraction reuses R3's own extraction primitives directly:
`extract_agenda_pdf`/`extract_agenda_html` (`citypods/agenda_text.py`, `review/29` §6) run against
`links["minutes"]` exactly as they already run against `links["agenda"]`/`["agenda_portal"]` — no new
fetch/parse machinery, a new *consumer* of R3's existing one.

### B.3 Name extraction — a bounded, extractive pattern match, not NLP

Released minutes conventionally open with a structured roster line ("PRESENT: Mayor X, Council Members
A, B, C... ABSENT: D"). New `citypods/attendees.py`: `extract_attendees(minutes_text: str) ->
list[str] | None` — a small set of pattern rules over the extracted minutes text (case-insensitive
`PRESENT:`/`ATTENDANCE:`/`MEMBERS PRESENT:` line markers, common in the platforms this catalog already
covers — Legistar/CivicClerk minutes both follow this convention), splitting on commas/semicolons/"and",
stripping titles (`Mayor`, `Council Member`, `Councilmember`) into a bare name list. **Deliberately not
NLP/NER** — matches review/25's own explicit note that general entity extraction "was *deleted*" as
premature (§2.3 #12) — this is pattern-matching a conventional document header, not open-ended text
understanding. Returns `None` (not an empty list) when no roster-shaped text is found, so a genuinely
unparseable minutes format degrades to "no ground truth available" rather than a false-empty attendee
list.

**As shipped (2026-09-06), in `agenda_text.parse_roster` rather than a new module** — the attendance
regex already lived there beside `parse_votes`, and a second parser over the same text would have been
the duplication this section warns about. Two changes beyond the original sketch, both forced by §C.4.2's
tier policy:

- **Section labels.** An optional qualifier before the status word is now captured and mapped to a
  canonical `members`/`staff` section ("MEMBERS PRESENT:", "STAFF PRESENT:", "Council Members Present:",
  "City Staff Present:"). Staff wins a mixed qualifier ("Staff Members Present"), because "members" is
  generic filler there while "staff" discriminates — and misfiling a staffer as a member would hand them
  the cross-meeting speaker page §C.4.1 deliberately withholds. An unrecognized qualifier yields *no*
  section rather than a guess, leaving `classify_speaker_tier` on its spoken-title fallback. Sections are
  also stored on the registry person, so `body_membership` (§C.5.4) carries the member/staff distinction
  through the minutes-lag window instead of reading back as an unsectioned hit.
- **Excluded sections.** `Others/Guests/Public/Visitors Present:` lines are now dropped entirely. This
  is a *new* requirement created by the fix: anchoring the status word to the start of the line used to
  exclude those lines by accident, so widening the pattern to capture qualifiers meant they had to be
  excluded on purpose. The roster seeds the person registry and acts as a correction constraint, so an
  audience member landing in it would be enrolled as a probable official and — since an unsectioned
  roster hit tiers as `member` — could be offered a speaker page.

Net effect on coverage is *positive*, not just structural: cities that helpfully label their attendance
sections were previously the ones whose rosters parsed as empty, because the status word was anchored to
the start of the line.

**B.3a Name-shape validation and title stripping (2026-09-06).** Widening the pattern also widened what
reaches the registry, which forced a question the original sketch left open: what happens when the parse
is *wrong* rather than absent. Measured against seven realistic minutes shapes, four produced junk that
entered as members — `"a quorum of the Council was established at 6:02 p.m"`, a run-on line fused into one
six-word "name", OCR noise (`"J4ne D0e"`), and `"Yes"` / `"Absent: None"`.

Junk is **strictly worse than silence**, and not by a little. A roster name enrols a person in the body
registry, is carried forward as standing membership (§C.5.4), tiers as a **member** — the tier that earns
a speaker page — and, through `roster_person_ids`, acts as a *correction constraint*: `allowed_ids &=
roster_ids`. A roster of junk resolves to zero known people, which is not `None`, so it intersects
`allowed_ids` down to the empty set and **suppresses every correct voice match for that meeting**, while
`confirmed=roster_ids is not None` simultaneously marks whatever survives as confirmed. Silence has no
such path: an empty roster yields `None`, which already means "make no correction".

So `_clean_roster_name` rejects any span that is not name-shaped (digits, more than five words, over 60
characters, or containing parliamentary/prose tokens such as `quorum`, `none`, `was`, `established`), and
strips leading honorifics/offices longest-first (`Mayor Pro Tem` before `Mayor`). Stripping is not
cosmetic: corroboration compares the roster name to the *spoken* name, so a stored "Mayor Gerard
Hudspeth" would never corroborate a chair cue proposing "Gerard Hudspeth" — failing for precisely the
people who speak most. All-junk lines now yield an empty roster, which routes back to the safe "make no
correction" path.

**B.3b Roster-parse failures are surfaced where the maintainer already looks.** Three distinct
outcomes were previously indistinguishable downstream, though only two are defects:

| Outcome | `minutes_roster` | Meaning |
|---|---|---|
| Minutes not published yet | empty | Expected; resolves on its own |
| Minutes present, roster unparsed | empty | Defect: member naming stalls indefinitely |
| Roster parsed but *wrong* | populated | Worst case: narrows `allowed_ids`, suppressing correct matches |

`MinutesTextStage` counts `minutes-roster-parsed` vs `minutes-roster-empty`, separating the first two.
The third is caught by comparing each incoming roster against the body's **standing membership before
observing it** — a body that shares no one with its own prior meetings did not turn over, it parsed the
wrong text. A body with no history yet (onboarding) has no established set to be disjoint from and is
deliberately not counted, or the signal would fire loudest exactly when new cities are added.

The daily audit's `roster-quality` check applies that comparison with four refinements (#2782), each
from a false "disjoint" seen in production state: names are compared by **surname**, since minutes
print one member as "Robert N. Cluck", "R. Cluck" or a presider cue's bare "Cluck"; a **combined feed
compares each body with itself** (rows the feed's own selector matches are one body, other labels key
on `canonical_body`); a roster is compared only with the body's rosters from the **preceding two
years**, because sparse archives (Fort Worth minutes from 2009, 2017 and 2026) show turnover, not a
mis-parse; and **joint meetings** are skipped, since their roster lists the other body. Parser v6 also
reads one-titled-member-per-line blocks under a "members present, to-wit:" or bare "Present" heading,
"Board Members:" headings with no status word, and "Mayor Pro Tempore"/"Pro-Tem" titles, and drops
layout junk ("I)", "|") from names.

Parser-version and archive handling (#2782): statuses carry `@<parser version>`. `MinutesTextStage`
treats an explicit older version as dirty even outside `_materialize_set` and always re-parses
those rows from the stored `minutes-text` artifact only (no provider fetch or OCR), after the
materialized set and within the run's stop budget; the stored payload's `source_url` must match
the current minutes URL. When that stored text is missing, stale or for another URL, it clears
the old member/vote lists so they cannot constrain speaker attribution, records
`unverified@<current>` and the `minutes-archive-text-unavailable` quality counter, and stops
retrying the artifact every run. `check_roster_quality` skips explicit older versions and
`unverified` rows, while legacy statuses without `@` stay checked.

Both reach the build log. `StageStats.quality_counts` previously reached `run_summary.json` and nothing
else — no build-log line, and no template renders it, so `/admin/status` never showed it either. A stage
could emit a silent-failure signal every run with nobody positioned to notice it. The run summary now
prints a `quality:` line beside the existing `queued:` line, and a disjoint roster additionally prints a
named per-episode line. **Not yet built:** a `/admin/status` panel over the same counters, and any
active notification. Escalating to a review issue was considered and rejected for now — the weekly
budget is 8 items and they train the naming gate, whereas a roster anomaly is a "fix the parser" signal,
not a per-item judgement.

**On an LLM fallback for unparseable rosters — not now, and the reason matters.** The tempting fix for a
missed roster is a small LLM extraction call. Rejected at this stage: the demonstrated failure mode above
is not insufficient *coverage*, it is insufficient *validation*, and an LLM raises coverage while making
wrong output look more plausible, not less. It would still need every guard in B.3a to be safe, so those
guards are the prerequisite either way. If B.3b's counters later show real coverage loss on formats the
deterministic parser cannot reach, the defensible shape is narrow: run **only** where the deterministic
parse found nothing, subject the output to the same name-shape validation, cross-check each name against
names actually spoken in that meeting's transcript, and land the result in the **review queue** as
candidates rather than in the registry — matching this project's standing treatment of LLM output as
untrusted, and its evidence-gated build policy (build when the trigger fires, not on speculation).

### B.4 Data model

- **New `Episode` field:** `attendees: list[str] | None = None` — a bare name list. Small and bounded
  (a council roster is a handful to a few dozen names), so **inline, not a sidecar** — same size-based
  reasoning `review/30` already used for `summary`/`soundbite`.
- **New pipeline version:** `ATTENDEES_PIPELINE_VERSION = "1"`, `ARTIFACT_BLOCKS` gains `"attendees"`.
- Runs as part of the same feed-only Stage tier as `AgendaTextStage` (`review/29` §7) — no dedicated H6b
  lane, a lightweight parse over already-fetched text, not a GPU operation.

---

## Part C — Voice-cluster-to-name matching: identify-then-human-confirm, never auto-named

**Restated from both the L1 sketch and `review/25` #11, because it's a hard integrity constraint, not a
preference:** diarization (Part A) produces anonymous `speaker_index` clusters; attendee extraction
(Part B) produces a name list; **nothing in this design ever auto-assigns a name to a cluster.** A human
reviews and confirms each match. This is consistent with the project's standing "never
editorialize/auto-attribute the factual record" stance (already cited in the L1 sketch), applied here to
speaker identity specifically.

### C.1 The stable identifier — reserved now, populated later

**New, genuinely missing piece (§0):** a `speaker_id: str` — stable across meetings, distinct from the
display name (a councilmember's name can be misspelled/change; the identifier must not). Minted only on
first human confirmation (`speaker_id = sha1(city_slug + confirmed_display_name)[:12]`, or a small
`state/speakers/<city_slug>.json` registry mapping display name → id, whichever proves simpler at
implementation time — not settled further here, since neither choice blocks anything else in this
design). **Reserved in the data model now, per the L1 sketch's own instruction**, even though it stays
unpopulated until a human confirms the first match: `Episode`'s per-turn speaker data (§A.3's
`speakers.json`) carries `speaker_index` (meeting-local, always present) and an optional `speaker_id`
(cross-meeting stable, `null` until confirmed) — adding the field now means the eventual entity-model
formalization of `Person` (§5.5) doesn't require a later migration to backfill it onto records that
already existed.

### C.2 Confirmation workflow — a review surface, not a new automation class

> **Superseded in part by §C.4 (2026-09-06).** The review-surface shape below still stands, but the
> "every cluster needs a human" premise does not: §C.4 tiers speakers (only members require
> confirmation), and lets high-precision signal combinations auto-admit. Read §C.4 first.

Modeled on `/admin/status`'s existing review-surface precedent (`review/13`'s plans, H16's operator-review
digest pattern) rather than inventing a new UI paradigm: for each episode with unconfirmed
`speaker_index` clusters and a non-null `attendees` list, surface a simple mapping form (cluster → name
dropdown, "unknown"/"skip" always available) either in `/admin/status` or a lightweight dedicated review
page. Confirming a mapping writes `speaker_id` onto that cluster's entry (and, going forward, any
subsequent episode's clusters whose embedding matches closely enough — a soft, human-checked
carry-forward, not automatic — flagged as a real design detail to firm up at implementation time, not
resolved further in this pass since it depends on how well cross-meeting embedding matching actually
performs once real data exists).

### C.3 Self-introduction cue extraction (2026-09-06) — a second automatic evidence signal

**Goal restated: reduce dependence on manual human labeling as this scales to more cities, without
weakening the identify-then-confirm rule (§C).** `chair_reference_candidates` (`citypods/speakers.py:285`)
already extracts one automatic evidence signal — the *chair* (or another speaker) naming someone else
("the chair recognizes...", "Council Member Jane Doe"). Video-based signals (nameplate OCR, face
recognition) were considered and explicitly **declined** for now: fused text-based signals (roster +
chair-reference + this new one) are expected to suffice, and both video approaches would need a per-city,
per-`capture_context` calibration step of their own (nameplate legibility/position; a curated reference
photo gallery, plus real biometric-privacy exposure for face recognition specifically, since it would also
capture public commenters, not just officials) — a materially larger ongoing cost than the marginal
accuracy gain justifies given the text-based signals below.

**New signal: the speaker naming *themselves*.** Staff presenters and public commenters frequently
self-introduce at a podium ("MY NAME IS REZA...", "MATT BODINE, ASSISTANT PLANNER..." — both observed
directly in this project's own real transcripts) — a distinct pattern from `chair_reference_candidates`'s
"someone else names them" cue, and not universal, so it is one more *candidate* signal, never a direct
assignment. New `citypods/speakers.py`: `self_introduction_candidates(words, turns, *, known_names=())`,
structurally mirroring `chair_reference_candidates`'s output shape (same candidate schema, so it feeds the
identical §C confirmation pipeline uniformly) but triggered differently: for every non-overlapped turn
with an embedding, scan only the **first ~10 seconds of that turn's own words** (a speaker-change boundary,
not a cue phrase elsewhere in the transcript) for a self-identification pattern — `"MY NAME IS <name>"` /
`"I'M <name>"` / `"I AM <name>"` / `"THIS IS <name>"`, or a name-then-title construction against the same
title vocabulary `_ANNOUNCEMENT_TITLES` already recognizes. The corroborated turn is the *current* turn
itself (unlike the chair-cue case, which corroborates the *next* turn after the cue), since the speaker is
identifying themselves, not someone about to speak next.

**Fusion, not parallel systems.** Roster (§B) narrows the plausible name-space for a meeting; chair-cues
and self-introduction cues each independently propose a name for a cluster; cross-meeting voice-embedding
similarity (§C.1's eventual matching) corroborates once *any* confirmed reference exists for that person.
A single fused candidate — carrying which signals agreed, not several separate half-signals each needing
its own human look — is what should reach the §C.2 confirmation surface: a reviewer taps yes/no/other on
one best-supported suggestion, never types a name from a blank field. This is also why roster + both
transcript-cue signals are the right foundation to build first: they're pure text/transcript signals that
work for any new city with a transcript and parseable minutes from day one, whereas voice-embedding
corroboration only strengthens *within* a city as confirmed references accumulate over time.

### C.4 Naming policy (normative, 2026-09-06) — supersedes the flat 30/30/95 publish gate

Settled in review with the maintainer, and **implemented** in `citypods/naming.py` (policy) over
`citypods/speakers.py` (signal producers), wired through `SpeakerIdentityStage`. This is the
**normative** naming policy; where it conflicts with §C.2's earlier sketch, this section wins. It exists
because the earlier gate — `auto_publish_allowed`, now deleted — required 30 reviews × 30 days × 95%
precision per `(city, body, engine_recipe, capture_context)` cell, which multiplies as `30 × cities × bodies`, which is a
policy threshold no amount of better detection can scale past.

**C.4.1 Three speaker tiers, not one rule.** The old design treated every voice cluster identically. It
should not, because the cost and the stakes differ by who is speaking:

| Tier | Named publicly | Human-confirmed | Speaker page |
|---|---|---|---|
| Council / board **members** | yes once established | required until established; then trusted ruling threshold | yes |
| **Staff** | yes, automatically | no | **no** |
| **Everyone else** | no — generic `Speaker N` | n/a | no |

The framing that makes this defensible: a public commenter's name is typically already spoken aloud and
already sits in the transcript. Declining to label their turns is not concealment — it is declining to
*manufacture a durable, searchable speaker identity* for a private citizen, and declining to spend scarce
review effort there. It also bounds the labeling problem to a small recurring cast (a roster) instead of
to everyone who ever approached a podium.

**No role labels for the third tier.** An earlier draft proposed inferring `Public comment` from the
agenda chapter a turn falls in. Dropped: mislabelling the City Manager or City Attorney as a "public
commenter" is a worse outcome than saying nothing, and a plain `Speaker N` claims nothing that can be
wrong. This deletes a feature rather than adding one.

**C.4.2 Tier classification — roster sections first, title vocabulary as fallback.** Two separable facts
live in minutes: *whether* a name appears in the roster (attendance) and *which section* it appears in
(role). Prefer the section when a city's minutes have one; fall back to title cues when they don't, since
plenty of cities publish a single flat `Present:` list that mixes the Clerk and Attorney in with members.
`citypods/speakers.py` already carries the two vocabularies this needs — `_ANNOUNCEMENT_TITLES` (elected)
and `_STAFF_TITLE_WORDS` (staff). Resolution rule:

Resolution is **ordered**, not symmetric — the section is authoritative and is consulted first, so a
staff section beats an elected-title cue even though the tie-break between two *cues* goes the other way:

1. explicit **members-section** → **member**; explicit **staff-section** → **staff**
   (an explicit section always wins; cues are not consulted)
2. otherwise **elected-title cue** → **member**; **staff-title cue** → **staff**
3. both cues fire, no section → **member** (deliberately err toward *more* scrutiny, never less);
   an explicit section always takes precedence over either cue
4. unsectioned roster hit, no cue → **member** (the minutes place them on the attendance list)
5. neither → **other**

Pinned by `tests/test_naming.py::test_roster_section_is_authoritative_over_title_cues`, which asserts
`staff` for a staff-sectioned name carrying an elected cue.

**C.4.3 Person trust, not engine trust — and the cell key drops the engine.** The gate's job is "is this
specific voice really Jane Doe", so it keys on the **person profile**, with the plausible name-space
seeded per meeting from the minutes roster (`observe_attendance` / `roster_person_ids` already do this).
Deliberately **not** a global person namespace: matching against every person the project has ever seen
would degrade accuracy for no benefit, whereas "who do the minutes say was in this room" is both narrower
and better evidence. A useful consequence falls out for free — a human's judgment "this voice is Jane
Doe" does not depend on which model drew the turn boundaries, so `engine_recipe` leaves the cell key and
a diarization-engine swap stops resetting accumulated review credit (as the 2026-09-06 swap otherwise
would have).

**C.4.4 An adaptive gate: signal agreement, tuned by human verdicts.** Four seed signals, extensible:
voice print, chair-recognition cue, self-introduction cue, and roster corroboration. All normalize to the
same claim — *signal S proposes name N for cluster C*. **At least two must agree**; they need not all
agree. Human rulings on conflicts feed back as the training signal: for each *combination* of agreeing
signals, track the historical agreement between that combination and the human verdict, and auto-admit
combinations whose measured precision is high enough. This is the inversion that makes scale possible —
automation *removes* items from the queue instead of merely reordering them. Note the bootstrap ordering
this implies: member-tier review (a bounded roster, and the tier that requires humans anyway) is what
generates the verdict history that eventually unlocks unattended staff naming.

**Originating vs corroborating signals.** Voice print, chair cue and self-introduction *originate* a
proposal — each points at a specific cluster and names it. Roster does not: it says only "this name was
in the room", so it **corroborates but can never be one of two on its own**. A valid admission is
therefore one originator plus a corroborator, or two originators. Without this, cold start would require
a chair cue *and* a self-introduction for the same person (voice prints don't exist yet), which is rare
enough that essentially nothing would ever auto-admit.

**The staff exception, and why it is safe.** Staff frequently appear on no parseable roster and have no
voice print in a new city, leaving only their own self-introduction — one signal, so `≥2` would silently
mean "staff are never named". The resolution: for the staff tier, a self-introduction **plus its own
title cue** ("Matt Bodine" + "Assistant Planner") counts as two. This is knowingly *correlated* evidence
— both come from one utterance and can be wrong together — which is acceptable here for two reasons.
First, staff are the unverified-by-policy tier, so the stakes are lower than for an elected official.
Second, and more importantly, this combination is tracked as its own key in §C.4.4's precision table: if
`{self-introduction, title-cue}` turns out to be unreliable in practice, the adaptive gate observes that
directly and stops auto-admitting it. The risk is self-correcting rather than assumed away.

**Thresholds.** A combination earns auto-admission at **≥20 human verdicts and ≥95% agreement**. There is
deliberately **no calendar element** — the old gate's 30-day requirement existed to catch capture drift,
and §C.4.6's per-city divergence guardrail does that job directly and faster. Both numbers are config,
not constants, precisely because the first real verdict data may argue for moving them.

**C.4.5 Fail-closed at cold start; confidence earns publication.** An earlier draft admitted names on
strong agreement before any local history existed. Retracted: publishing *some* officials early is not
much of a win, because the value arrives when the roster is recognised well as a whole — and provisional
publication would have required a retraction path (withdrawing a name already on a speaker page, in
transcript labels, and inherited by R6 quotes), which is both more machinery and more ways to be wrong.
So: **nothing publishes until a signal combination's confidence is established**, and once it is, the
highest-confidence matches publish first. Simpler, and consistent with the fail-closed posture the rest
of R7 already takes.

**C.4.6 Precision statistics pool globally, with a per-city divergence guardrail.** Signal-combination
precision is tracked **across all cities and bodies**, which is what lets city #2 start mostly automated
instead of re-earning trust from zero. The risk is that a city with genuinely worse audio inherits
optimism it has not earned, so: keep the global prior, but also watch each city's *observed* agreement
against it, and when a city diverges beyond a margin, that city falls back to human review until it
recovers. This is a health check on the feedback signal already being collected, not a second gate.

**C.4.7 Ledger now, review UI later.** Build the candidate/verdict/precision data model and its
append-only record in state; defer the reviewer-facing web interface to the site redesign (R8), with
GitHub remaining the durable ledger. Consequence to plan around: until that UI exists, conflicts have
nowhere to go but the existing weekly-issue path, so the bootstrap phase leans on the maintainer, and the
adaptive loop only starts paying off once it has verdicts to learn from.

**C.4.8 The old calibration records are discarded, not migrated.** `r7_speaker_evaluation.json`'s
existing `reviews` and `benchmarks` rows were produced under the superseded gate and do not record which
*signal combination* produced each candidate — the one field §C.4.4's precision table is built on. Any
back-fill would be guessing at the model's own training data, which is worse than an empty table. The
shadow pilot has accumulated little, and the 2026-09-06 engine swap had already invalidated those cells
regardless. New statistics start empty, which combined with §C.4.5's fail-closed cold start means the
first names in any city wait on real verdicts.

*As implemented:* no destructive migration was needed. The table is built by joining each verdict to the
`naming_candidates` row it ruled on, so pre-gate verdicts — which match no such row — are inert by
construction and stay in the file as history. This also fixed the more general case the migration would
not have covered: a verdict whose candidate row is missing for any reason is skipped rather than counted
somewhere convenient.

**C.4.9 The precision table is derived, never stored.** It is rebuilt from the append-only review ledger
at the start of every run rather than persisted beside it. A saved copy would be a second source of truth
for "what humans decided" that could silently drift from the verdicts it summarizes; rebuilding costs one
pass over a ledger measured in thousands of rows. Consequence: `PrecisionTable` has no save path, and the
ledger row — not the table — is the thing that must be durable.

**C.4.10 A cleared candidate names its cluster directly.** `assign_turn` can only name a cluster that
matches a stored voice print, and a staff presenter appearing in one meeting never acquires one. Left
there, "staff are named automatically" (§C.4.1) would have quietly meant "staff are named once a human
approves a golden reference for them" — the exact review burden this policy exists to remove. So a
published fused candidate assigns its name to the cluster's turns directly, with
`method: "cue-fusion"` distinguishing that provenance from `"voice-profile"` in any later audit.

**C.3a Cue vocabularies, and why they are recall-first (2026-09-06).** Two vocabularies were too
narrow to work outside one city's conventions:

* **Titles.** Only the "Council Member" family was recognised, so commissions, boards, New England
  selectboards and NJ freeholder boards named their own members in words the extractor did not know.
  Now covers councilor/councillor, council person, alderperson, selectman/-woman/-person, freeholder,
  assembly member, board/commission/committee member, the chair variants and the deputy/vice mayor
  family. **Member titles only** — this feeds `_ELECTED_TITLE_CUES`, so a staff-ish addition would tier
  a City Manager as a member and hand them the speaker page §C.4.1 withholds. "Mayor Pro Tem" is its own
  office (the member who presides in the mayor's absence), not a qualified "Mayor".
* **Recognition cues, keyed on the verb alone.** Requiring a presider title meant the verb had to follow
  it directly, so "the chair recognizes X" matched while "Chairman Smith calls on X" — the presider
  *named* — matched nothing. Enumerating presiders cannot fix that, because a name sits between the
  title and the verb.

**Recall-first, by maintainer direction.** A bare "Council Member Beck" is a sufficient introduction
signal; the recogniser's own title is never required. A spurious extraction carries exactly one signal,
so it cannot reach the two-signal agreement rule, cannot match a roster, and tiers as `other` — it is
discarded at no cost. A *missed* introduction silently costs a member their name. Auto-admission needs a
trusted combination on top, which in practice means the voice print agrees too, so the asymmetry is
safe to lean on.

**Two live defects found while widening this**, both of which the wider vocabulary would have
multiplied: "the mayor recognizes Jane Doe" produced the *name* "recognizes Jane Doe" (a title matching
before a verb starts the name scan at the verb — recognition verbs are now name stop words, which makes
every title token safe to add); and "Chairman Smith calls on Councilor Jane Doe" proposed **Smith** for
Jane's turn, the presider naming themselves, so a title-announcement immediately followed by a
recognition verb is now suppressed.

**C.4.12 Members become established, not permanently gated (2026-09-06, supersedes "always
human-confirmed").** §C.4.1's original rule — every member occurrence needs a human — does not scale
past a pilot: it is a per-*meeting* tax that never falls, for the tier that appears in every meeting.
Replaced with a per-*person* threshold: **4 correct rulings** (`DEFAULT_MIN_MEMBER_VERDICTS`) settle who
someone is and how their name is spelled, after which that person no longer needs a reviewer.

**Both keys are required, not either.** A member publishes unattended only when the person is
established *and* the signal combination is trusted, because the two answer different questions:

| Question | Answered by | Scope |
|---|---|---|
| Who is this person, spelled how? | 4 human rulings, or an approved voice profile | per person, per body |
| Is *this* cluster that person, here? | the signal combination's precision | per combination, pooled globally |

Confirming Jane Doe four times says nothing about whether a *fifth* meeting's cluster is really her.
Dropping the combination check would let a well-known name be attached on evidence never shown to be
reliable — and members are the tier that earns a cross-meeting speaker page, so a misattribution
compounds across every meeting rather than staying local. This also tightened the previous behaviour:
a member with an approved voice profile used to publish immediately, bypassing the combination gate.

The cost is near zero because **the same reviews feed both counters**. Reviewing member candidates is
what generates combination verdicts, so the bootstrap is one queue: the first ~20 member reviews in the
pilot city establish `member:chair-reference+roster` globally *and* confirm ~5 members. After that a new
member costs 4 reviews, and a new city inherits the trusted combination and costs ~0.

Person statistics are keyed `(city, body, name)` and never pooled — a person belongs to one body, so
there is nothing for a second body to inherit. Established status is revocable on the same
`min_precision` bar as combinations, so a person whose rulings later go bad returns to review rather
than keeping status earned early.

**C.4.13 Spelling is corrected by canonicalization, not by review.** The premise behind a low member
threshold — "later minutes will correct ASR spellings" — was not true when checked: `fuse_proposals`
groups on the *normalized* name, so a chair cue heard as "Gerrard Hudspeth" and a roster reading
"Gerard Hudspeth" were two candidates carrying one signal each. Both then failed the agreement rule, so
a misspelled member produced **no name at all** — fail-closed, but it also meant published minutes could
never correct a spelling they never met.

`canonical_name()` snaps a heard name onto the official spelling (roster first, standing membership
while minutes are pending) before fusion, so the two proposals meet, the candidate carries the official
spelling, and later minutes re-canonicalize automatically. Threshold 0.90 whole-string similarity,
calibrated against real civic pairs rather than picked: Gerard/Gerrard Hudspeth (0.97), Paul
Meltzer/Melzer (0.96), Alison Maguire/McGuire (0.93) and Brian/Bryan Beck (0.90) are one person, while
John/Jane Smith (0.80) and Chris Watts/Watkins (0.83) are not. A tie between two known names rewrites
nothing, so two similarly-named officials on one body are never collapsed. Known limitations, all
failing toward a review item rather than a wrong name: homophones that diverge further ("Vicky
Bird"/"Vicki Byrd", 0.80), and very short names, where one letter costs more ratio than the bar allows.

This *reduces* review load rather than adding to it — misspelled members currently produce nothing at
all, so every one of them is a member who silently never gets named.

**C.4.11 The per-cell benchmark precondition is retired with the gate.** The old policy also required a
private gold-set benchmark per `(city, body, engine, capture context)` before that cell could publish.
Its purpose was to pin down *which engine* a cell had been validated on; §A.1a made engine selection a
single global decision, so the per-cell requirement now guards nothing. `calibration_cell()` itself
survives as the reviewer-facing scope label on ledger rows.

**Explicitly not building:** staff names extracted from chapter/agenda item descriptions. They appear
there often but not reliably, and an unreliable signal would quietly poison the very precision statistics
§C.4.4 depends on.

---

### C.5 Timing: minutes lag, voice-print accrual, and what re-processing actually costs (2026-09-06)

Naming depends on three things that arrive on three different clocks: the **recording** (immediately),
the **minutes** (weeks later), and **voice profiles** (only after a human approves references). The
question this section settles is what has to be recomputed when the later two land — and the answer is
that the architecture had already separated the expensive half from the mutable half, so most of the
feared re-processing does not exist.

**C.5.1 Nothing about minutes, profiles, or verdicts can trigger re-diarization.** `native_diarize`'s
input fingerprint is `audio + transcript + word sidecar + engine recipe` (`stage_input_fingerprint`,
`citypods/stages.py`). The roster and the registry are deliberately absent from it. Diarization output is
content-addressed; identity is a projection over it.

**C.5.2 The projection re-runs every time, by design.** `stage_is_dirty` short-circuits to `True` for
`speaker_identity`, and `r7_speaker_turn_evidence.json` retains every turn's embedding keyed by
`spec_hash`. So "an episode acquired minutes" and "a new voice profile exists" both resolve on the next
scheduled run at the cost of two object reads and a cue pass — no model load, no audio decode, no GPU.
The workflow already runs `--lane diarize` and `--lane speaker-identity` as separate steps.

**C.5.3 Therefore: order the review queue, not the diarize queue.** The tempting move is to bias
diarization toward old episodes (which have minutes) to bootstrap faster. Rejected: naming is not coupled
to diarization order, so that would trade timeliness for nothing. Diarization keeps the catalog-wide
`backlog_priority` (newest-first); the scarce resource is the **weekly review budget**
(`weekly_review_limit`, 8), and that is what `_review_rank` now orders — references first (one approval
mints a profile that names its subject in every past *and* future meeting), then naming verdicts (the
only input to §C.4.4's precision table), then shadow matches, with better-corroborated candidates first
inside each class. Ordering by `candidate_id` hash, as it did, wasted the scarcest input in the system.

**C.5.4 Standing membership covers the minutes-lag window.** A member speaking in last night's meeting
has no roster, so under §C.4.4 they had exactly one signal and never reached review. `body_membership()`
supplies the standing answer to "who sits on this body", accumulated by `observe_attendance` from prior
meetings' rosters and votes and decayed by `refresh_membership_status` after
`PROFILE_REVIEW_ONLY_AFTER_DAYS` — so turnover expires on its own, with no "last N meetings" window to
pick or to get wrong across an election. Three constraints, each load-bearing:

- It is a **distinct signal** (`SIGNAL_MEMBERSHIP`), never `SIGNAL_ROSTER`. A published roster says "this
  person attended *this* meeting"; membership says "this person sits on this body". Sharing a combination
  key would teach the gate one blended precision for two different-quality signals.
- It **yields to the roster**: once this meeting's minutes exist, membership contributes nothing.
- It **never reaches `roster_person_ids`**, which uses a real roster to *remove* names and to mark
  assignments confirmed. A carried-forward guess must do neither. It informs tiering and corroboration
  only — decisions about how much scrutiny a name gets, never about deleting or confirming one.

**C.5.5 Untimed signals can never name anyone, in any combination.** `SIGNAL_ROSTER` and
`SIGNAL_MEMBERSHIP` are both *untimed*: they identify who plausibly belongs at a meeting and contain
nothing that ties a name to the voice being labelled. `{roster, membership}` is two agreeing signals and
must still fail the gate. `meets_agreement_rule`'s originating requirement already enforced this, but
only as a side effect of a separate rule; `UNTIMED_SIGNALS` now names the invariant so a later
"two corroborating signals ought to be enough" cannot quietly remove it.

**C.5.6 The one case where re-processing does mean re-reviewing.** Changing the diarization engine
redraws cluster boundaries and changes `engine_recipe`, which changes every `naming_candidate_id` — the
existing verdicts no longer describe the current candidates. That is the concrete cost behind §A.1a's
"one-time engine choice". Note what survives it: the precision table keys on `tier:signals`, not on
recipe, so accumulated *policy* credit is engine-independent exactly as §C.4.3 intended.

**C.5.7 The projection fingerprint (built).** `speaker_identity`'s unconditional re-run cost two object
reads plus a cue pass per pilot episode per run — correct at one body, wrong at ten cities × full
history. The skip lives *inside* the stage loop rather than in `stage_is_dirty`, which deliberately stays
always-revisit so a human decision never waits on a media mutation: the stage still looks at every
episode, it just does no I/O where nothing feeding a decision moved. Two digests:

- **Run-scoped** (`_naming_run_digest`, computed once): every profile's id/status/section/alias-set,
  reference *count* and recipes, the verdict count, and the thresholds. Deliberately coarse — one new
  voice profile can change the outcome for any episode in the backlog, so there is no useful per-episode
  slice, and the failure mode to avoid is a stale skip rather than a redundant re-projection. Reference
  *counts*, never the vectors: embeddings must not be hashed into state that leaves the process.
- **Episode-scoped** (`_naming_projection_fingerprint`): the run digest plus `speakers_key`,
  `speakers_spec_hash`, `transcript_words_key`, body, the roster (name/section/status), **and the current
  pull-quote attributions**. That last element is what stops a marker outliving its own output: quote
  attribution is this projection's only mutation of a durable record, so a record that comes back without
  it — a lost or rolled-back push — re-dirties instead of being skipped forever.

Fingerprints are recorded *after* a successful projection, and recomputed at that point rather than
reused from the pre-loop value (the attributions just written are part of the digest). They are **not**
pruned against the episode list: `process()` receives the selected city/source subset, so pruning to it
would silently drop other cities' entries from the shared state object and defeat the skip. Growth is
bounded the same way the existing candidate ledgers are.

---

## Part D — Per-speaker pages (`review/25` §2.3 #11)

**Static, generated-from-records, the same build-time mechanism as R1's meeting pages** — not gated on
the Interaction seam, since (per the L1 sketch's own reasoning) the speaker roster is bounded per city,
like the city/body roster R1 already handles. **Only for human-confirmed members** (§C.4.1) — an
anonymous "Speaker 2" cluster never gets a page, and neither does an auto-named staff member: a page
aggregates "everything this person has said across meetings", which would compound an unverified
attribution into something that reads as authoritative. Pages therefore require both a non-null
`speaker_id` (§C.1) *and* the member tier.

- New `templates/speaker.html.j2` + `render_speaker_page(speaker_id, episodes: list[Episode]) -> str`,
  structurally mirroring R1's `render_meeting_page`/`meeting_page_url` pattern (`review/13` Part A).
- Content: every confirmed turn across every episode for that `speaker_id`, aggregated across meetings —
  "everything Councilmember X has said, across meetings" (the L1 sketch's own framing, and `review/25`'s
  cited Digital Democracy precedent). Each entry deep-links to that turn's timestamp on the source
  meeting page (reuses R1's existing per-meeting transcript-seek mechanism, not a new one).
- **Depends on R1** (meeting pages, already L3) for the per-meeting linking target, and on Part C's
  confirmation workflow actually having run for at least one speaker before any page exists — an empty
  roster produces zero pages, not an error.

**R5 integration (added 2026-07-16).** Once chapter-scoped topic annotations exist, speaker pages can
  offer a topic facet over that speaker's turns and show the relevant agenda item alongside each quote.
  This is a derived join on speaker-turn timestamps and `chapter_id`, not a new speaker taxonomy or a
  reason to classify transcripts independently a second time.

---

## Sequencing

Part A (diarization) has no remaining hard blocker (§0) and can start immediately. Part B (attendees)
depends on the same one-line `links["minutes"]` wiring gap R3 already flagged (`review/15` issue 9) —
trivial, shared infrastructure, not new design. Part C (confirmation) depends on both A and B producing
real output to match against. Part D (per-speaker pages) depends on C having actually confirmed at least
one speaker, and on R1 (meeting pages, shipped) for its linking target. **Full pull-forward maintained**
(2026-07-12 decision, unchanged): implement before the front-end design cycle (R8), since a real
speaker-attribution UI is an input to that redesign, not a later bolt-on.

---

## Tests

`tests/test_diarize.py` / `tests/test_attendees.py` / `tests/test_speaker_pages.py`:

- `diarize()` on a fixture audio file (or a mocked wespeaker call in CI, matching `asr.py`'s own
  offline-test convention) produces source-time turn segments; meeting-wide reconciliation correctly
  merges the same speaker's clusters across a fixture with an artificial window boundary, not
  double-counting them as two speakers.
- `local.py`'s new `"diarize"` branch round-trips an `InferenceJob` to a `JobResult`, mirroring the
  existing `"transcribe"`/`"align"` branch tests.
- `speakers_source` correctly distinguishes provider vs. native writes; a synced provider artifact blocks
  a native diarize dispatch (§A.3's precedence rule) — asserted via a mocked dispatch check, not just
  documented.
- `ARTIFACT_BLOCKS`/`protected_blocks_for_lane`: `speakers` (already-reserved) and the new `attendees`
  block both survive a scoped lane's whole-record push untouched.
- `extract_attendees`: a fixture minutes document with a conventional `PRESENT:`/`ABSENT:` roster line
  extracts the correct name list, titles stripped; a fixture with no roster-shaped text returns `None`,
  not an empty list.
- Confirmation workflow: confirming a cluster→name mapping writes `speaker_id`; an anonymous
  (unconfirmed) cluster never appears in per-speaker page generation — an explicit regression test, since
  "just render whatever clusters exist" is the natural (wrong) shortcut.
- Per-speaker page: a fixture speaker with turns across two episodes aggregates both, each deep-linking
  to the correct meeting-page timestamp.

`tests/test_naming.py` (shipped) — the §C.4 policy, written so each test pins one settled rule and a
later "simplification" that changes who gets named fails here rather than in production: tier resolution
including the deliberate both-cues-fire→member tie-break; the agreement rule, including that roster never
names anyone alone and that the title cue is a second signal *for staff only*; fusion collapsing agreeing
signals into one reviewable candidate; the tier being part of the combination key; fail-closed cold start;
trust requiring both enough verdicts and enough precision; global pooling letting a new city start
trusted, and the divergence guardrail pulling a bad city back — but not on two unlucky verdicts; and the
table rebuilding from the ledger while skipping verdicts whose candidate it cannot identify.

`tests/test_speakers.py` (shipped) — the gate through `SpeakerIdentityStage`, not just in isolation:
review-bound candidates reach the ledger carrying their `combination_key`, and a staff name publishes to
quote attribution once that combination is trusted while a member's does not. Both exist because
`self_introduction_candidates` shipped defined-but-uncalled once already. Also the §C.5 loop end to end:
`body_membership` scoped to its own body and expiring on its own; naming candidates reaching the weekly
queue; a naming verdict round-tripping back into the precision table; self-introduction candidates
round-tripping as reference reviews; and the queue ordered by expected value rather than by id hash.

---

## Risks

- **Meeting-wide identity reconciliation quality is unverified against real long-meeting audio** — the
  nearest-neighbor embedding match (§A.2) is a real, implementable first cut, not a proven-accurate one;
  a genuinely noisy meeting (crosstalk, poor mic placement for public comment) could produce spurious
  speaker splits. Mitigated by the identify-then-confirm workflow itself (a human sees and can correct
  bad clusters), not by claiming the model is perfect.
- **H9 may need reopening** (§0) — if native diarization's real CPU/GPU cost profile (once measured, per
  H14d's own "measure, don't estimate" discipline) strains the current Modal/Beam free-tier mix, the
  shelved H9 combined-throughput evaluation is the right thing to revisit, not a sign this item's design
  was wrong.
- **Minutes-format heterogeneity** (§B.3) — the `PRESENT:`/`ABSENT:` pattern is conventional but not
  universal across every platform Appendix P censuses; `extract_attendees` returning `None` for an
  unrecognized format is the honest degrade path, same posture R3 already established for extraction
  failures generally.
- **The stable `speaker_id` minting mechanism is deliberately left semi-open** (§C.1) — a real
  implementation-time decision (hash-of-name vs. a small registry file), not resolved further here since
  neither choice blocks the rest of this design.
- **The "Diarize" library's 7× speed claim is unverified in this codebase's own conditions** — recorded
  as a data point (§A.1), not adopted; re-evaluate only if wespeaker's real measured throughput proves
  insufficient once live telemetry exists (matching H9/H14d's own precedent).

---

## Acceptance criteria

An episode with ASR-transcribed audio and no synced provider-sourced diarization gains a populated
`speakers_url`/`speakers_source="native"` after a `diarize` job runs, with meeting-local `speaker_index`
clusters remapped to served time. A city with genuine provider-sourced diarization never triggers a
native run (precedence check, §A.3). An episode with a discoverable `links["minutes"]` document gains a
non-null `attendees` list when the minutes follow a recognizable roster format, `None` otherwise — never
a silently-wrong partial list. No cluster ever renders with a confirmed display name without an explicit
human confirmation action having occurred. A per-speaker page exists only for `speaker_id`s with at least
one confirmed turn, aggregating correctly across every episode that speaker appears in.

---

## Proposed GitHub issues (not filed — batch review pending)

1. `citypods/diarize.py` (wespeaker ECAPA-TDNN adapter) + `local.py`'s new `"diarize"` branch (Part A).
2. `Episode.speakers_source` + `DIARIZE_PIPELINE_VERSION` + `_diarize_object_key`/`_diarize_spec_hash` +
   a new `DiarizeStage` filling the already-reserved `diarize` lane, including the provider-vs-native
   precedence check (Part A).
3. Meeting-wide identity reconciliation (nearest-neighbor embedding match across diarization windows),
   Part A's own sub-component, real enough to test independently of the rest of the Stage.
4. `Episode.links["minutes"]` wiring (same fix as `agenda_packet`, `review/15` issue 9 — batched together
   at implementation time since it's the identical gap in the identical file).
5. `citypods/attendees.py` (`extract_attendees`) + `Episode.attendees` + `ATTENDEES_PIPELINE_VERSION` +
   `ARTIFACT_BLOCKS["attendees"]` (Part B).
6. Confirmation review surface (cluster → name mapping, `/admin/status` or dedicated page) +
   `speaker_id` minting (Part C).
7. `templates/speaker.html.j2` + `render_speaker_page` (Part D), gated on issue 6 having a real confirmed
   speaker to render.
8. H14d-for-diarize: measure native diarization's real CPU/GPU cost profile once issue 1–2 are live,
   feeding its own budget coefficients rather than borrowing ASR's (§A.4) — explicitly deferred to real
   telemetry, not designed further in this pass.
