# review/76 — Diarization engine artifact, sidecar, and the re-cut operation

**Status: L3 — running on the TPU (2026-12-31).** The sidecar, engine artifact, snapping, re-cut command,
private store, the stage's adopt path and the `transcript-diarize` pull worker (§6.2) are built.
`DIARIZE_PIPELINE_VERSION` is `"4"` with the threshold tuned to 0.9 (§3.1). The CPU stage cannot write
the sidecar and is set not to compute (`speakers.stage_compute_enabled: false`); off the TPU the pull
worker runs the portable ONNX engine on GitHub runners (§6.4, GH#3894), as a stopgap until the next
diarization version (§6.5), which is where Kaggle diarization is built. Modal is deliberately left to transcription. Evidence for the numbers quoted below is in
[review/72](72-tpu-whisper-spot-transcription-plan.md) §11–§13.

Related: review/31 (diarization and speaker identity), review/18 (work distribution and leases),
review/72 (TPU evaluation, §12 is the design this document implements).

---

## 0. Decisions (maintainer, 2026-12-18)

1. Key the diarization **engine output on the audio** (plus the recipe). The transcript is joined afterwards.
2. **Snap turn edges to word boundaries**, or to the midpoint between two words of different turns, never
   moving an edge more than 1 second.
3. Store the **full float16 embeddings and the clustering tree** (the sidecar). Consumers do not read it
   until someone runs the documented re-cluster operation (§5).
4. **B2** for the sidecar. R2 is for coordination and cache only.
5. Bump the pipeline version (after tuning, §3) so every episode is re-diarized once and gets a sidecar; give the voiceprint
   geometry an explicit name (the *diarization embedding version*, §3). No speaker reviews or naming
   calibrations exist yet, so identity strings can be redefined cleanly.

## 1. Why: transcript and diarization are independent computations

Diarization (who speaks when) is computed from audio alone. A re-transcription changes the words and
their timestamps but not the audio, so it must not change any turn or cluster. What it changes is the
*join*: which words fall inside which turn, the per-turn word count and text hash (so reviewed references
can prove the exact text they saw), and name-cue matching.

Today the diarization artifact's key includes `transcript_words_key` and `transcript_spec_hash`
(`_diarize_spec_hash`, `citypods/stages.py`), so every re-transcription re-runs the neural stages (about
1,050 CPU-core-seconds per 2 h recording) and gives the same voices new artifact identities. The TPU recipe
change will bump the ASR pipeline version, which would force exactly that for the whole catalog.

## 2. Objects

### 2.1 Engine artifact (private JSON) — `citypods/diarize_engine.py`

Key: `diarization/<src>/<uid>-engine-<spec>.json`, `spec = sha1({v: pipeline version, schema, audio, recipe})[:12]`.
`engine_spec_hash(audio, recipe, pipeline_version=...)` has no transcript parameter (tested).
Fields: `schema`, `engine`, `model`, `embedding_version`, `recipe`, `clusters` (`{cluster, turn_count}`),
`turns` (each `start, end, cluster, overlap`, plus the per-turn voiceprint `embedding`, and
`embedding_truncated` when the turn exceeded 122.88 s), `sidecar` (key of the sidecar).
It is **private**: voiceprints of members of the public. The published speakers object keeps stripping
vectors (`citypods.speakers.public_turn`).

### 2.2 Sidecar (private, compressed npz) — `citypods/diarize_sidecar.py`

Key: same base, `.sidecar.npz`. Contents (schema 1):

| Array | Type | Meaning | About, per 2 h |
|---|---|---|---:|
| `classes` | int8 [windows, frames] | powerset class per segmentation frame (derives activity and, with the recipe, every embedding span) | 1.4 MB before compression |
| `items` | int32 [N, 2] | (window, local speaker) pair of each embedding | 50 KB |
| `emb` | **float16** [N, 192] | raw window-speaker embeddings | 2.3 MB at N = 6,000 |
| `tree` | float32 [N-1, 4] | complete-linkage merge tree over the unit-normalised embeddings (scipy `linkage` format) | 0.2 MB |
| `meta` | JSON | `schema`, `n_samples`, `recipe` | tiny |

Measured on a real 2 h recording (2,481 windows, 3,227 embeddings): **1.2 MB** compressed (about 2% of a
64 kbps 2 h file); the raw arrays are about 4 MB. Loaded with `allow_pickle=False`; an unknown
schema is rejected. The recipe records the engine, models, front end, window shift, `min_duration_on/off`
and the clustering method and threshold, so a sidecar is self-describing and replayable.

### 2.3 What stays public

The published speakers object (today's `…-diarize-<spec>.speakers.json`) is unchanged in shape: turns without
vectors, `clusters`, `engine`, `model`, `embedding_recipe`. It is produced from an engine artifact by the
transcript join (§4).

## 3. Versions and identity

| Name | Value / rule | Why |
|---|---|---|
| `DIARIZE_PIPELINE_VERSION` | **`"4"`** since 2026-12-30 (`citypods/stages.py`) | forces one re-diarization so every episode gets a sidecar; part of the engine and published spec hashes |
| diarization embedding version | `embedding_version()` = `nemo-titanet-small/fe-<hash of the front-end parameters>` | names the voiceprint geometry; a front-end change changes it, so incompatible vectors cannot mix silently |
| front end (`FRONT_END`) | 80 slaney mels to 7,600 Hz, 25 ms periodic Hann / 10 ms, 512-pt FFT, 0.97 pre-emphasis, ln with 1.19e-7 floor, per-feature normalisation with unbiased std, input scale 1.0 | calibrated to cosine ≥ 0.99996 against sherpa's own extractor |
| `engine` | `sherpa-onnx` (CPU path) or `tpu-jax` | part of the recipe and of `calibration_cell` (`citypods/speakers.py`); naming-admission calibration is per engine, which is acceptable because none exists yet |
| `model` string | unchanged: `sherpa-onnx/pyannote-segmentation-3.0+nemo-titanet-small` | profiles key on it; numerically compatible voiceprints stay comparable |

**The bump was made on 2026-12-30, after tuning (§3.1).** `speakers.stage_compute_enabled` is false, so the
diarize stage does not run `sherpa-onnx` any more: it keeps no window embeddings and so cannot write a
sidecar. The stage publishes what the `gcp-tpu` worker stored, and defers everything else
(`awaiting-engine-artifact`). An episode published at `"3"` keeps that output until then. When the GCP
credit ends, new episodes get no speaker turns until another engine that writes sidecars exists (planned:
one portable engine for CPU, Kaggle and Modal; Mac mini later).

`speakers.diarize_work_enabled` is true: every hosted episode in every city is queued as
`transcript-diarize` work (maintainer, 2026-12-29). Publishing is still limited to `pilot_bodies`.

### 3.1 Threshold tuning (2026-12-30)

31 human-labeled clips (30 of 4.5 min, 1 of 8 min; 126 min of speech, 556 speaker changes), `sherpa-onnx`
on a laptop. "Wrong speaker" is the share of speech attributed to the wrong person after the best one-to-one
mapping.

| threshold | 0.6 | 0.7 | 0.8 | **0.9** | 1.0 | 1.05 (old) | 1.1 | 1.2 |
|---|---|---|---|---|---|---|---|---|
| wrong speaker | 8.7% | 6.2% | 4.9% | **5.0%** | 9.3% | 13.5% | 22.6% | 36.5% |

At 0.9 against 1.05, 28 clips were better and 3 worse (bootstrap 95% range of the improvement: 4.6 to 12.2
points). 0.8 and 0.9 are not separable; 0.9 has the closer speaker count (+0.5 per clip, against +1.9). The
window step stays 0.3: at 0.9, step 0.1 scored 4.1% but was better on 14 clips and worse on 14 (95% range
3.5 points better to 0.9 worse), and step 0.5 scored 8.1%. A re-cut can change the threshold later but not
the step.

**Not settled:** the clips were clustered on their own, while a real meeting is clustered whole, which can
move the best threshold; only one long clip was labeled (12.0% at 0.9, 18.7% at 1.05).

**First production pass (2026-12-30):** of 45 recordings over an hour, the median had 45 speaker
clusters, 12 covering 95% of speech and 28 under 10 seconds each; the largest had 101. Nobody has yet
listened to check whether that is over-splitting (GH#3895).

## 4. The transcript join and snapping

`attach_for_publish(artifact, words)` → `attach_transcript` (`diarize_sidecar.py`): optionally snap, then record
`transcript_word_count` and `transcript_text_hash` per turn. The hashes use the same word acceptance and
stripping as `citypods.diarize.attach_transcript_words` (tested for equality). The engine turns and the
sidecar are never modified. Reviewed references still go stale when the text changes; that is intended.

**Snapping** (`snap_turns_to_words`, `max_shift` = 1.0 s; turns return as copies with `raw_start` / `raw_end`
when moved):

1. An edge that falls **inside a word** moves to that word's boundary: the word stays in the turn when at
   least half of it lies inside, otherwise it leaves the turn.
2. Where two turns of **different clusters meet in the gap between two consecutive words** (the last word
   of the first, the first word of the second) and the detected boundary lies inside that gap, both edges move
   to the **midpoint of the gap**. A boundary that cut a word is handled by rule 1 and is never dragged
   across silence (a test pins this). Overlapping turns stay overlapping.
3. No edge moves more than `max_shift`; a turn is never collapsed below 50 ms.

Voiceprints are computed on the unsnapped spans and are not recomputed after snapping (a shift of at most
1 s on a turn that is typically seconds to minutes long).

## 5. The re-cut operation (the documented re-cluster procedure)

### 5.1 What it does

A threshold change touches only the clustering stage. Segmentation and window embeddings do not depend on
it, so a re-cut re-runs only the CPU stages from the sidecar: no audio, no model, no TPU lease.
`recut(sidecar, threshold, only_clusters=None)`:

- cuts the stored tree at the new threshold (cut distance `sqrt(2 × threshold)` on unit vectors, the scale
  `sherpa-onnx` uses);
- re-assembles turns with the same port of sherpa's assembly as the original run (so a re-cut at the stored
  threshold reproduces the published turns exactly; tested);
- with `only_clusters`, applies the new cut only to those clusters' embeddings; all other labels are kept and
  the re-cut ones get fresh ids above the existing range. Complete linkage is nested, so **lowering** the
  threshold splits a cluster into sub-clusters of itself; **raising** it merges only within the listed
  clusters' own subtrees (it cannot merge a listed cluster into an unlisted one).

Measured cost on a real 2 h sidecar (N = 3,227): a no-op re-cut 0.37 s (and it reproduces the published turns
exactly); a global re-cut 0.08–2.3 s depending on how many clusters result; a re-cut of one cluster
0.35–0.41 s. Synthetic scaling: building a tree 0.04 s (N = 1,200) to 1.3 s (N = 6,000).

### 5.2 The one step that still needs audio

A turn's voiceprint depends only on its audio span. After a re-cut, a turn whose `(start, end)` is unchanged
keeps its voiceprint even if its cluster id changed (`carry_embeddings`); every other turn is flagged
`needs_embedding: true` and has no `embedding` until a small job computes it (TitaNet-Small over those
spans). Measured on the real 2 h sidecar: re-cutting **one cluster** changes 3–7 of ~870 turns (about 1%);
a **global** re-cut at 0.6 / 0.8 / 1.3 changes 26% / 15% / 16% of turns, because merging and splitting
clusters moves gap-merged turn spans everywhere. Both are small jobs (TitaNet-Small over a few hundred
spans), but they need the audio and a model, so prefer a targeted re-cut when only one cluster is suspect. Until then those turns are anonymous to identity matching; nothing breaks. Averaging window
embeddings instead would avoid the audio but changes the voiceprint recipe and invalidates every enrolled
profile, so it is not done.

### 5.3 Procedure

```text
python scripts/recluster_diarization.py ENGINE.json SIDECAR.npz --threshold 0.9 --operator <name> -o OUT.json
python scripts/recluster_diarization.py ENGINE.json SIDECAR.npz --threshold 0.7 --clusters 3,5 -o OUT.json
```

1. Fetch the private engine artifact and its sidecar from B2 (never from the public CDN path).
2. Run the command. It prints before/after cluster counts and per-cluster minutes and how many turns need a
   new voiceprint, writes a **new** engine artifact (provenance in `recipe.recut`: parent and new threshold,
   clusters, time, operator), and never modifies or uploads anything.
3. Review the diff. Typical triggers: a cluster flagged as a merge of two people (§5.4), or a body-level
   threshold change.
4. **Promote only by decision**: a person (or, later, the documented per-body policy) uploads the new
   artifact under its own spec hash (the threshold is in the recipe, so it gets a distinct key), runs the
   voiceprint job for `needs_embedding` turns, and re-publishes. The old artifact stays until the new one is
   verified.
5. **Consumers do not read sidecars.** Nothing in the pipeline loads a sidecar except this operation (and the
   job that produced it). Re-cutting is the only supported reader.

### 5.4 When to re-cut (signals for an impure cluster)

Not automated yet; to be calibrated on the human-labeled set (review/72 §12.7). Candidates: per-turn
voiceprint matches split between two profiles (bimodal, as opposed to a small steady margin, which is a
duplicate or look-alike profile); a final merge close to the cut with a large gap beneath it (read straight
from the stored tree); embedding drift inside long turns; too few clusters for the minutes roster; conflicting
introduction cues (`naming-cluster-name-conflict` already withholds names).

## 6. Not built yet

### 6.0 Private store (resolved 2026-12-18)

**Finding:** the existing bucket serves every key through the public CDN. A probe object written with the dev
key under a new prefix was readable by an anonymous request (HTTP 200) and was deleted. A private *prefix* in
that bucket therefore cannot be private. Related: anonymous HEAD requests (status and headers only; no content
was downloaded) return 200 for `state/r7_speaker_registry.json` and `state/r7_speaker_turn_evidence.json`, which
the code describes as private review evidence; I have not read their contents.

**Resolution:** the maintainer created a separate private B2 bucket with an application key scoped to it
(`B2_PRIVATE_BUCKET`, `B2_PRIVATE_KEY_ID`, `B2_PRIVATE_APP_KEY`, optional `B2_PRIVATE_ENDPOINT`, wired through
`citypods-env`). Verified (nothing printed but status codes): the key can write and read only that bucket
(it cannot list or read the public bucket; the dev key cannot reach the private one); an anonymous request to
the bucket's own URL gets 401 and the public CDN host gets 404 for the same key. `private_b2_from_env()`
(`citypods/storage/s3.py`) builds a `PrivateB2Storage` whose `public_url()` raises and whose `put_file` returns a
`private://` reference, so a link to a private object cannot be published by accident. A real round trip of a
2 h engine artifact and sidecar took 1.7 s up and 1.1 s down, and a re-cut from the downloaded copy reproduced
the published turns. The round trip also caught a bug that a mocked unit test had hidden (the parent
`put_file` called `public_url()`); the fix is a one-line indirection (`_object_ref`).

**Maintainer decision (2026-12-18): no CDN block now.** The exposure is expected to close as the new
diarization flow moves private data to the private bucket. That flow moves only the sidecars and engine
artifacts, so **moving `state/r7_speaker_registry.json`, `r7_speaker_turn_evidence.json` and
`r7_speaker_evaluation.json` to the private bucket is a separate, explicit step** (they are written through
`statesync` / `speakers.save_turn_evidence`, so it needs a routing-prefix change in `citypods/storage/routing.py`
and a one-time copy). Track it with the stage adoption work (§6.1) so it is not forgotten, and do not upload
anything voiceprint-bearing to the existing bucket in the meantime.

**Reaffirmed 2026-12-22:** the maintainer again decided not to block the public speaker-state URLs now;
they are expected to move to the private bucket gradually as the new diarization flow takes over.

**Built 2026-12-29: private speaker store (`citypods/speaker_store.py`).** Supersedes the routing-prefix idea
above. The module is the only reader and writer of speaker data and uses the private bucket directly.

- One object per meeting (`speakers/meetings/<uid>.npz`: turns, with voiceprints as one float32 array),
  replacing the single 3.3 GB turn-evidence JSON. A dry run over the live data packed 338 meetings and 480,884
  turns into 371 MB with every value unchanged.
- `speakers/registry.json.gz` (voice profiles; `speaker()` / `voiceprints()` accessors) and
  `speakers/evaluation.json.gz` (review ledger). The migration drops 610,932 duplicate attendance rows.
- The diarize lane now sets `StageContext.private_storage`, so engine artifacts in the private bucket are
  adopted in production.
- Rollout: add the `B2_PRIVATE_*` repository secrets, merge, run `migrate-speaker-store.yml` (dry run, then
  apply), check the speaker lanes, then apply again with `delete_public`.

**Old and new diarization data.** All published diarization so far is pipeline version 3 on the CPU engine,
which stored one voiceprint per turn and no window embeddings or clustering tree. Those cannot be derived from
what was stored, so these meetings cannot be re-cut until they are diarized again. The voiceprints are
compatible with the TPU path (§1), so they are converted rather than discarded; re-diarizing a meeting replaces
its object. Only an engine that saves a sidecar (window embeddings and clustering tree, as the TPU worker does)
restores re-cutting; re-running the CPU engine writes none.

### 6.1 Stage adoption (`NativeDiarizeStage`) — built

`StageContext.private_storage` (None when the private bucket is not configured, so CI and forks behave exactly
as before). When set:

1. **Collection:** after the existing "already published" check, the stage looks in the private store for an
   engine artifact for this audio and recipe, trying each accepted engine (`tpu-jax`, then `sherpa-onnx`;
   the engine name is part of the recipe hash). A hit marks the candidate `adopt`; adoption does not need
   the audio, so an unknown duration does not defer it.
2. **Adoption pass** (`_adopt_pass`, before admission): load the artifact, join the transcript (`attach_for_publish`,
   snapping unless `speakers.snap_turns_to_words` is false), upload the published speakers object (voiceprints
   stripped), finalize. No audio, model or memory reservation, and **no runtime sample** is fed to the
   runtime estimator (a ~0 s diarization would otherwise corrupt the estimates). A corrupt or unreadable
   artifact is logged, counted (`diarize-adopt-failed`) and the episode is computed instead.
3. **After a CPU compute:** the stage writes its own engine artifact (`sherpa-onnx`, no sidecar) *before* the
   transcript join, best-effort, so a later re-transcription adopts instead of recomputing; then it joins the
   (snapped) transcript as before.

Tests (`tests/test_stages.py`): adoption without computing and without public voiceprints; fallback on a
corrupt artifact; engine artifact written before the join; unchanged behaviour with no private store.

### 6.2 Producers: use the existing manifest and lease ledger (review/18 §4), not a new work list

**Correction (maintainer, 2026-12-18).** An earlier version of this section proposed a work list in the private
bucket with "the artifact exists" as the completion marker. That re-invents both halves of the Stage-2 design
that already exists: a read-mostly **discovery index** (`state/work.json`, rebuilt from the records by
`build_manifest`) and a per-item **lease ledger** (`work-leases/<source>/<uid>.json` on R2, CAS-claimed),
where the record is what decides completion and a lease settles `done` only after the record push lands.
That design was built so any worker, on any schedule (GitHub shards, Modal/Beam, a Mac mini, a Spot TPU), can
claim available work asynchronously. Diarization should be one more work class on it. What that takes:

1. **Manifest.** `build_manifest` emits a `transcript-diarize` item for every episode with hosted audio (it needs no
   transcript), `done` when the record carries an engine block at the current `DIARIZE_PIPELINE_VERSION`,
   `queued` otherwise, ordered by the same backlog policy as everything else. *Built and tested:*
   `build_manifest(..., diarize_pipeline_version=...)`, switched on by `speakers.diarize_work_enabled` in
   `rebuild_manifest_from_state` (default off, so today's manifest is unchanged). The class is deliberately
   **not** in `WORK_CLASSES` / `REAPABLE_WORK_CLASSES` yet: reconcile builds its transcript-reap candidates from
   every non-done reapable item, so it would probe transcript leases on behalf of diarize items.
2. **Lease identity.** `work-leases/<source>/<uid>.json` has no work class, and `reap` decides completion through
   caller-supplied callbacks (`artifact_present`, `manifest_pending`) that only understand transcripts. A diarize
   claim sharing the transcript lease would block (and be mis-settled by) transcription of the same uid. The
   ledger treats `source_key` as an opaque path component, so the diarize class gets its own namespace,
   `lease_source_key(source_key, "transcript-diarize")` = `<source>@diarize`, with no change to the frozen
   `claim` / `renew` / `release` / `reap` functions; reconcile runs one extra reap pass for that namespace with
   diarize callbacks. *Helpers built and tested* (`lease_source_key`, `split_lease_source_key`; tests show a
   transcript and a diarize lease on one uid do not block each other and reaping one namespace never
   touches the other); `reconcile_compute` and `compute reconcile --dry-run` now route `@diarize`
   leases through `split_lease_source_key` in both `reap_indexed` and the extra `reap` pass.
3. **Completion = the record.** The worker commits `ep.diarization` (`key`, `sidecar`, `spec`, `engine`,
   `pipeline_version`, `embedding_version`, `at`) through the **diarize-engine** lane
   (`_LANE_OWNED_BLOCKS["diarize-engine"]`, `merge_preserving_foreign(owned_uids={uid})`), exactly as transcribe workers
   commit `transcript`; the lease is the ownership token. The manifest then rebuilds the item as `done`. The
   stage adopts directly from the record (`ep.diarization["key"]`) with no storage HEAD lookup when
   `pipeline_version` matches, falling back to the §6.1 `EngineStore` lookup otherwise. *Built and tested.*
4. **Worker.** The existing pull-worker core (`citypods.compute.external_worker`) already owns claim / adopt /
   write / settle, configured per `work_class`; `ExternalDiarizeWorker` (`citypods/compute/diarize_worker.py`)
   implements `_run_diarize_item` (adopt-or-compute against `EngineStore`, upload sidecar + artifact to the
   private bucket, queue `ep.diarization` on `diarize-engine`), with `SherpaEngine` and `TpuEngine`
   (`scripts/tpu/diar_engine.py`), plus `compute_backends.gcp-tpu` in `config/site_config.yml` (carving
   $120 out of `gcp-batch`'s $250 `gcp-credit-2026-12` cap; raised from $50 on 2026-12-23 to cover
   both backlogs and re-doing work done with earlier versions; $160 since 2026-12-25). *Built and tested.*
5. **"Both" in one pass is a worker behaviour on this ledger, not a new concept** (the single-worker shape and build order are fixed in review/72 §14). The manifest already carries a
   `transcript-asr` item and a `transcript-diarize` item for the same episode as independent entries with
   independent leases (§2 above), so a worker that can do both claims the transcript item and then tries the
   diarize lease for the same uid:
   - both claims win: run both from one download and one decode, commit both blocks (`transcript` from the
     transcribe lane, `speakers.engine` from the diarize lane) in one record push owned by `{uid}`, settle both
     leases;
   - the second claim loses (another worker, e.g. the Mac mini, already holds or finished it): do only the
     first; nothing is stranded, and a lost or expired lease re-queues only its own class;
   - no manifest flag is required, because the sibling item is visible in the same manifest. An explicit hint
     (a `bundle_with` field on the item) could later steer *which* episodes get both, but it only reorders work.
   A backend opts in by listing both classes under `compute_backends.<backend>.tasks` (that is how
   `transcript-asr` is configured today). The combined commit needs a lane that owns the union of both blocks
   in `_LANE_OWNED_BLOCKS`. Only `transcript-asr` items need Whisper: an episode whose best route is
   `provider-transcript-align` (provider text exists) still gets only the diarize item on the TPU.

   **Is combining actually cheaper on the TPU?** A little on device time, more in fixed and host costs.
   Measured on Spot v5e with the recommended recipe (greedy, 256-token cap, word timing, highest-precision
   diarization), 8.35 h gold set: Whisper + word timing alone 114.5 s, diarization alone 35.9 s, **sum 150.4 s;
   combined 142.0 s** (about 6% less wall time; on the 2 h file the TPU stage is 29.8 s combined against about
   30.4 s separate, because the two share one chip and Whisper's decode slows from 15.4 s to 20.7 s while
   diarization runs alongside). The larger savings are not on the chip:
   - **one audio fetch and one decode instead of two** (decode is about 6 s of host CPU per audio hour, a
     similar size to diarization's own TPU time of about 3 s per hour, so a separate diarization pass pays more
     for decode than for compute);
   - **one VM session**: model load plus compile warm-up was 25 s to 280 s per session in these runs, and a
     second session repeats it unless the compile cache persists;
   - one claim, one record push, one settle per episode instead of two.
   Money is not the reason: audio is fetched through the CDN with free egress, and the compute difference is
   about 8 s per 8 h of audio (roughly $0.0009). So combining is worth doing because it is the simpler, faster
   path for episodes that need both, not because the TPU itself is much more efficient.

Scope decision (2026-12-18): the work covers the **entire catalog**, not only the pilot bodies. The pilot gate
(`speakers.pilot`) continues to govern only what the stage *publishes* and identifies.

What this costs versus my first sketch: a record field, one extra reap pass and a worker handler instead of a
single script. What it keeps: one discovery index, one claim contract, one place where "done" is decided, and a
second backend (the Mac mini) that needs no new coordination code.

### 6.3 Per-body thresholds

`diarize()` already takes `clustering_threshold`, and the threshold is in the recipe hash, so a per-body value
is a config lookup at the call site. Proposed: an optional `clustering_threshold` on each `speakers.pilot`
entry, set only after the labeled set (review/72 §12.7) supports it.

### 6.4 The portable ONNX engine and the GitHub worker (GH#3894) — built

The TPU stops with the Google credit (2027-01-06). `sherpa-onnx` returns turns only, so it cannot replace
it. `citypods/diarize_onnx.py` runs the same two ONNX models in onnxruntime, keeps the window embeddings,
and reuses `diarize_cpu` for span selection, clustering and turn assembly, so it writes the same artifact
and sidecar as the TPU. Its TitaNet front end is the TPU's (`FRONT_END`, same embedding version) in numpy.
The engine name is `onnx`: it is in the recipe hash, and the stage adopts `tpu-jax`, then `onnx`, then
`sherpa-onnx`. No pipeline version changes, so nothing already diarized is redone.

`.github/workflows/diarize.yml` runs `scripts/compute/diarize_app.py` four times a day: the §6.2 worker
with this engine as backend `github-actions`. It reserves no budget (public-repository runners are free),
takes the same `<source>@diarize` leases as the TPU so the two never do one recording twice, and stops
claiming after about four hours (`CITYPODS_WORKER_DEADLINE`).

A 16 GB runner is tight. The worker there keeps its record cache on disk, reads no audio ahead, and skips
recordings over 8 hours (`CITYPODS_DIARIZE_MAX_HOURS`), which stay queued. Measured 2027-01-01 before those
three changes: 28x real time on 4 vCPU, a 6.9 h meeting peaked at 11.5 GB, and a 7.6 h one that followed
two others ran out of memory.

Checked 2026-12-31 (on an Apple Silicon Mac; GitHub runner speed is not measured yet):

- Against `sherpa-onnx` on 61 gold clips (6.4 h): same turn count on 46 and never more than 3 apart, same
  speaker count on 55 and never more than 1 apart, label agreement 0.963 or better, speech IoU 0.998 or
  better, voiceprint cosine 0.999 or better on identical spans. About 3x faster (44x real time on 10 cores).
- Against stored `tpu-jax` sidecars for 17 meetings of 22–41 minutes: 16 have the TPU's speaker and turn
  counts. On a 4.5 h meeting: identical turns (1,196) and speakers (79), 7 minutes on 4 threads, 4.9 GB peak.
- The exception (38 minutes) has 2 speakers here and in `sherpa-onnx`, 3 on the TPU, from the same frames
  and spans. It sits on the threshold, and all three label it differently.
- **TPU voiceprints of very short spans differ from sherpa's.** In that meeting, spans of 0.25–0.65 s
  have cosine 0.93–0.96 with sherpa's extractor on the TPU and 0.999 or better here. The cause is flat mel
  bands (digital silence, band-limited audio): per-band normalisation divides by almost zero and
  amplifies rounding noise, so the TPU and any CPU differ (§6.5).

New hosted audio is roughly 8–14 hours a day. A version bump that re-diarizes the whole catalog is the
case CPU runners do not cover comfortably.

### 6.5 The next diarization version (planned, maintainer, 2026-12-31)

Version `"4"` stays as it is on the TPU and in the ONNX engine, and the GitHub worker is a stopgap. The
next version fixes the following, and Kaggle diarization is built for it, not for `"4"`.

It must come with a **quick upgrade path**: where a recording's stored result is equivalent to what the new
version would produce, it is upgraded from what is already stored, without re-diarizing.

| Issue | What was measured (2026-12-31) | For the next version |
|---|---|---|
| Flat mel bands | of 160 random TPU recordings, 99 had at least one window with a flat band, 24 had them in over 1% of windows, none in over 10% (max 4.6%); one outlier meeting had about half its bands flat and differed by a whole speaker | normalise a band with std below 1e-3 to zero, on every engine |
| Padded GPU batches | plain ONNX changes voiceprints badly when spans are padded; masking each encoder and attention convolution to the real length, with the TPU's buckets, reproduces the TPU (cosine 1.00000, merge heights within 3e-5) | batch on GPU with that mask |
| Clustering sensitivity | at 0.9, noise of cosine 0.999999 on every window vector can move 10% or more of the labels of a long meeting | judge parity on vectors and re-cut stored trees; revisit the linkage or threshold with the speaker-count work (GH#3895) |

Upgrade path, to be proven before use: the sidecar keeps the segmentation classes, so the window spans are
known, and the audio alone shows which windows have a flat band (no model needed). A recording with none
keeps its vectors and tree and only needs the new version stamp. Otherwise only the flagged window and turn
voiceprints are recomputed on a CPU, then the tree and turns are rebuilt. In the sample, stored turn vectors of flagged
turns were within cosine 0.996 of the corrected ones.

## 7. Verification so far

- 37 unit tests (`tests/test_diarize_cpu.py`), 4 private-storage tests, 4 stage tests, and 10 for the ledger
  integration (manifest emission off/on/done/stale, the class staying out of the reap set, lease namespaces
  independent and reaped independently): clustering vs scipy, sherpa's frame/sample mapping, round-half-up
  speaker count, merge rule, sidecar round trip and schema rejection, re-cut reproduces published turns,
  `only_clusters`, voiceprint carry-over, snapping rules, hash parity with production, engine key
  independence from the transcript, the CLI end to end.
- The refactored diarizer reproduces sherpa on the 8 worst gold clips (label agreement 1.000 on all).
- On a real 2 h recording on a Spot v5e (diarization only, after the refactor): 8.5 s = 880x; the worker wrote a
  1.2 MB sidecar; a no-op re-cut reproduces the published turns exactly; re-cuts take 0.08–2.3 s.
- Whole repo test suite: 9,224 passed, 9 skipped.
- **Full validation on a Spot v5e after the refactor (109 gold clips, Whisper greedy + word timing + diarization,
  212x):** gold WER unchanged at **4.52%**; diarization vs `sherpa-onnx` **105/109 same speaker count** (sherpa
  against itself under noise: 101), 109/109 within one, **104/109 same turn count** (the first port had 76),
  speech IoU 0.9997, label agreement 0.993. The gain over the first port comes from numbering clusters in
  sherpa's first-observation order, which fixes tie-breaking between equally-voted clusters.
- **109 real sidecars** (mean 44 kB per 4.5-minute clip; 1.2 MB for a 2 h file): a no-op re-cut reproduces the
  published turns on **109/109**.
- **Audit compatibility:** the worker's `words_sidecar` is valid for `citypods.asr_repair` on all 109 clips, and
  the audit flags the same single real loop as before. Per-word probability `p` from the teacher-forced pass has
  mean 0.939 / median 0.996 / 4.2% below 0.6, against faster-whisper's 0.960 / 1.000 / 3.2%: the same scale, a
  slightly heavier low tail. The audit's fragment rule (mean `p` below 0.6 beside a 60 s gap) flagged nothing in
  the gold set; calibrate it on real music/crowd-noise examples before relying on it for TPU transcripts.
- A first validation attempt exposed a start-up bug (a warm-up call on a function that now returns a tuple);
  fixed and re-run.

## 8. CPU-era voiceprints and the upgrade path (checked 2026-12-23)

**Answer: voiceprints from the CPU (sherpa) path stay usable. No conversion or re-enrollment is
needed.** The models are the same, and the stored identity of a voiceprint did not change.

| Check | Finding |
|---|---|
| Embedding model | TitaNet-Small on both engines; segmentation pyannote 3.0 on both (§3). |
| Matching key | `speakers.profile_matches` compares only references with the same `embedding_recipe`. The live registry reference and all 43,460 reference candidates say `nemo-titanet-small`, which is what both engines publish. |
| Numbers | Front end matched to sherpa's extractor at cosine ≥ 0.99996 with highest precision forced (review/72 §12.8). BF16 gives 0.9996 and must not be used for diarization. |
| Not identical | Turn boundaries and cluster counts differ slightly between engines (review/72 §11.7, §12.8). |
| Not carried over | Naming-admission calibration is keyed on engine and pipeline version, so `tpu-jax` results fall in new cells. None exist yet, so nothing is lost. |
| Not available | CPU-era results have no sidecar, so they cannot be re-cut (§5) until re-diarized. |

State at the check: 5,103 people in the registry, 1 voiceprint reference, 4 candidate reviews.
The limit of this check: parity was measured on gold clips and two full hearings, not by matching a
registry reference against TPU turns.

### 8.1 Recommended upgrade path

1. Keep the `"3"` results, the registry, the candidates and the reviews. Migrate nothing.
2. Compare both engines with human labels and tune the thresholds (review/72 §12.7).
3. Turn on `speakers.diarize_work_enabled`. This queues **every hosted episode in every city**, not
   only the pilot: TPU artifacts for other cities are stored privately and not published, because the
   publishing stage runs for `pilot_bodies` only. They contain voiceprints of members of the public.
4. Bump `DIARIZE_PIPELINE_VERSION` to `"4"` once, with the tuned settings. Do it before the bulk run
   if tuning is ready in time, so the backlog is processed once; a bump later repeats it.
5. Start naming calibration only after that, on `tpu-jax` results, so it is done once.

**Re-transcription (recipe v6).** The published speakers key still includes the transcript (§1). A
re-transcribed pilot episode (Denton City Council) is re-joined from an engine artifact when one
exists, and otherwise re-diarized on CPU. That is a one-time cost for the pilot, not a compatibility
problem.

