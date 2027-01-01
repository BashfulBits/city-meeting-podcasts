# Architecture

The **as-built** map of the system: how the code is laid out and how data flows today. This is the
companion to the *forward-looking* design — for where the system is **going**, see
[`review/11-technical-design-roadmap.md`](review/11-technical-design-roadmap.md) (the canonical,
living Technical Design Roadmap). For *why* past decisions were made, see [`review/`](review/).

> Convention: this file is kept **current** with the shipped code. When a change alters the shape
> described here, update this file as part of the same work (see the doc-update contract in
> [CONTRIBUTING.md](CONTRIBUTING.md)).

## What the system does

Turns US city-meeting archives into subscribable **podcast feeds** (audio + video) and a searchable
**directory**, hosted free on GitHub Pages, with derived audio/transcripts on object storage behind a
CDN. It is **provider-agnostic**: each meeting platform is a pluggable adapter behind one interface.

## Weekly human-review infrastructure

`citypods/review_issues.py` is the common control plane for H15 transcript quality, R5 tags,
R7 speaker calibration, and H16 availability evidence. Feature adapters retain candidate selection and
durable-state validation; the shared publisher adds a versioned hidden envelope, byte-safe bodies, a common
trust label, idempotent native-child batches, and a scheduled resolver/finalizer. H16 children write
availability overrides only after re-validating the persisted record. Review plumbing has no output pipeline
version; route changes are recipe-driven and refresh gradually or through the bounded backfill lane.

## Pipeline (data flow)

```
config (YAML)                       ── per-city + per-feed config
  │
  ▼
  providers.fetch_episodes()          ── Granicus / CivicPlus / CivicClerk / Swagit adapters
  │
  ├─ optional verified calendar companion (Legistar / CivicClerk / PrimeGov-OneMeeting)
  │  ├─ recorded rows merge by canonical provider clip ID
  │  └─ no-video rows ──► records.assign_uids()
  │       └─► records.merge_calendar_records()
  │            └─► state/sources/<key>/calendar.json ──► city archive pages
  │                                                 (no RSS, meeting page, or episode stages)
  │
  ▼ recorded rows only
records.assign_uids()               ── stable real-world episode UID (author+body+date)
  │
  ▼
records.merge_persisted()           ── APPEND-ONLY archive: {**persisted, **fresh}  (#52)
  │
  ▼
stages.run_stages()                 ── ordered enrichment, wall-clock budgeted:
  Chapters → Timeline → Remap → Audio → Transcript → Links
  │
  ▼
records.save_records()              ── state/sources/<key>/episodes.json
  │                                    (bucket = source of truth, via statesync)
  ▼
render / feeds / site               ── feed_content_hash skip → RSS + city pages + chapter sidecars
  │
  ▼
docs/  ──► GitHub Pages              ;   audio + transcripts + state ──► B2 (Cloudflare CDN)
```

The production `chapter-locator` stage uses the baseline locator prompt and routes by the complete
request's internal token estimate: DeepSeek V4 Flash at or below 76,000 tokens, MiniMax M3.1 Flash
(`nvidia_minimaxai_minimax_m3_1_flash`) from 76,001 up to `LOCATOR_OVERFLOW_MAX_INPUT_TOKENS`.
The cap is derived at import from the compiled MiniMax route, never a literal: its
`hard_input_ceiling` (inside the context window less the 12,800-token output reserve) divided by the
route's `input_token_ratio`, so 1,034,675 / 1.59 = 650,738 since the 2026-11-19 probe that admitted
1,034,675 prompt tokens and saw HTTP 400 `context_length` above NVIDIA's 1,048,576. A larger
packet is not submitted: it is held as deferred (`locator-over-input-cap` in the run event,
`policy_held` work state) and re-measured each run, so raising the cap releases it. Nemotron Ultra
pools with the size-selected primary up to 200,000 estimated tokens. Other size-eligible lane
models, including Reflection Beam Contributor (`kilo_reflection_beam_contributor`, free Kilo
route, `json_object`, 20,000 output), are failure-triggered backups after 2 failed attempts.
`route_max` sends the selected route's own output limit (20,000 for Reflection, 12,800 for
MiniMax). Each recipe records the primary model plus prompt and routing versions, so a policy
change requeues generated locator work gradually under the lane's 800-jobs-per-day budget.
DeepSeek V4.1 Flash left the locator lane in review/58 WP8
(it remains a `judge:adjudicator` model): its accepted locator results stay reusable, and a still
queued V4.1 locator job is cancelled at the Worker and re-planned, since the Worker checks lane
membership only at ingress. GLM 5.3 Flash remains documented optional capacity.
Provider-supplied chapters remain canonical; the locator runs only for episodes without them and
does not alter audio bytes.
The locator checks its current recipe in the deferred registry before reserving a producer slot.
Cached completions and already-submitted handles can replay even after the new-work cap is reached;
client-only deferred requests still need a slot. Worker-side daily admission gates remain authoritative.

The production deploy **splits render from enrich** into **separate workflows** (separate CLI commands,
see below): `deploy.yml` is render-only — it publishes Pages quickly from already-known state, makes no
provider episode-list requests (`build --phase render --no-refresh`), and never runs ffmpeg/ASR — while the
heavy, best-effort, resumable backfill runs in two dedicated workflows,
`audio.yml` (ffmpeg encode → object storage) and `asr.yml` (faster-whisper transcription). `audio.yml`
uses a canonical preflight to restore state once and emits only non-empty source shards; workers
consume its fingerprinted snapshot and fail closed if it is stale. A fully idle cycle runs an
explicit successful no-op. `asr.yml` now launches a matrix of **identical pull workers** that all run
`citypods compute run-internal-worker` against the shared Stage-2 lease ledger. The **Audio** (and
unscheduled **align**) lane is **source-atomic** — a `source_key` goes to exactly one shard — because that lane
is throttled per source (per-source encode caps, Granicus media leases), so the
provider, not the runner, is the ceiling (review/18 §2.3). The **transcribe** lane plans **per
`(source, uid)` episode** (review/18 §3.1): each episode is independent GPU work, so one skewed
source (e.g. a 2,000-episode Granicus backlog) spreads across all shards instead of pinning to one.
Assignment is weighted by each lane's own remaining-work estimate — pending playable/unknown
recording duration plus a small withheld-media recovery-recheck cost for Audio;
routing-aware runner cost per pending episode for ASR. The ASR estimate separates duration-weighted
local inference from cheap external dispatch, blocked/deferred inspection, and already-in-flight work;
`pending_transcribe_items` emits the same per-episode classification so the plan agrees with the
aggregate weight. When the same stable meeting appears in multiple configured source views, matching
`(uid, ASR recipe)` items are assigned to one shard and charged once; a thread-safe run-local result
cache reserves each in-flight recipe and writes that one inference result to each source-scoped
transcript key, preserving the durable blob layout while avoiding duplicate native ASR. The recipe
includes the stable author/body/title prompt and decoding hints in addition to audio/model/version.
Until H14 registers a real external backend,
recordings above the local duration ceiling contribute only the cheap blocked cost rather than their
full audio duration. `asr.yml` now restores durable state once in its reconcile job, rebuilds the work
manifest from canonical records, reaps expired work leases, and then starts identical local pull
workers; the matrix no longer consumes a static transcribe-plan artifact. H14 extends the planner's
route classifier with one budget/capacity snapshot; individual workers must not race to predict
changing GPU availability.
Idle pull workers have a separate lease-probe budget. `scanned` reports probes charged to that
budget, and its meaning differs by worker: attempts for external workers, acquired claims for
internal ones.
External workers charge every attempted claim, including held/terminal rejections, to `max_scan`
(review/r2-class-b-usage-audit R2B-01). Internal workers spend `max_scan` only on *acquired*
claims and give cheap lease refusals a separate bounded allowance
(`_INTERNAL_SKIP_ALLOWANCE_FACTOR` x the claim budget, default 4 x 256 = 1,024 probes), because a
window dense with terminal leases otherwise retired the whole claim budget: on 2026-12-03 three
transcribe workers each exhausted 256 probes for zero claims and exited after four minutes of a
290-minute window. Reads stay hard-bounded in both modes. Internal workers default to 256 probes
(CLI > `CITYPODS_WORKER_MAX_SCAN` > backend dispatch policy > default), separately from their
deadline-bounded inference capacity. Each Actions lane supplies its worker count and
slot; adjacent windows advance with `GITHUB_RUN_NUMBER` across the policy-ordered candidate list.
A stable queue and worker configuration are covered when successive runs consume their windows;
churn or early productive completion can change coverage. CAS ownership remains authoritative,
and unvisited candidates remain queued. Internal shutdown flushes partial transcript batches before
closing inference, including after scan exhaustion. External workers retain owner-derived rotation
and the `max_claims + 50` default probe allowance.

The Audio lane runs its CLI inside the version-pinned
`ghcr.io/bashfulbits/citypods-audio-runner:py312-ffmpeg71-v2` image. That image is built weekly and on
runtime-definition changes from a digest-pinned Python base plus a checksum-pinned static
ffmpeg/ffprobe bundle. The image is pulled at step time rather than configured as a job-level
container: if GHCR is unavailable, the job can continue on the host with the same verified static
bundle restored through `actions/cache`; no `apt-get` or Ubuntu mirror is on the Audio critical path.
Jobs that install the vendored FFmpeg bundle on the host, and the source-build job, explicitly
use `ubuntu-24.04`. The archive bundles its runtime shared-library closure under `lib/` with an
`$ORIGIN`-relative RPATH, but glibc stays host-provided, so the bundle still targets the noble
ABI and matches the audio-runner container. The moving `ubuntu-latest` label can select Ubuntu
26.04, whose glibc may not match the build host. Runner upgrades for these jobs must be
coordinated with the FFmpeg bundle and container rather than applied implicitly.

The ASR lane reuses that checksum-pinned static ffmpeg/ffprobe cache directly on the host, while its
multi-gigabyte Whisper weights remain outside the runtime image in the existing Actions-cache →
Hugging Face/B2 fallback cascade. The bundle includes its third-party runtime libraries and
notices, so installing it needs no apt FFmpeg packages. Its pins live in
`constraints/ffmpeg.env` (`scripts/ci/ffmpeg_pin.sh`); Renovate tracks the numeric FFmpeg version
and the Ubuntu noble apt pins in `constraints/ubuntu-noble-apt.txt`, and `build-ffmpeg.yml` builds
and vendors the archive in GitHub (review/22). A Renovate FFmpeg bump fails the pin test
(`tests/test_workflows.py` requires the bundle version's numeric base to equal `FFMPEG_VERSION`)
until a maintainer dispatches `build-ffmpeg.yml` for the new version with Clang FLAME and updates
`FFMPEG_BUNDLE_VERSION` and `FFMPEG_SHA256` from the job summary; the workflow header has the
runbook. `scripts/build_ffmpeg_static.sh` builds `libmp3lame`
from the pinned FLAME commit in that file with Clang, applies
`scripts/patches/ffmpeg-libmp3lame-flame.patch` (flush-buffer sizing and the opt-in `-flame`
option), and fails if FLAME's vector quantizer path (`FQ_NEON=1`) is not selected. The production
bundle is the Clang-built FLAME build (`FFMPEG_BUNDLE_VERSION=7.1.6-flame2`); `-flame` defaults
to off, and chaptered-MP3 production enables it at 64 kbps since 2026-12-21. OCR packages (`poppler-utils`,
`tesseract-ocr`) remain host subprocesses, so CI, remedy, and Audio fallback workflows install them
through the hardened
`scripts/ci/install_ffmpeg_libs.sh`: it resolves pinned versions from the manifest, skips work when
already present, disables unrelated broken apt sources (`packages.microsoft.com` returned HTTP 403
on 2026-12-16), falls back from an unresolvable Azure mirror, pins archive hosts through a public
resolver when needed, and bounds apt with retries and timeouts. This keeps model selection
independent from native-tool provisioning. Local faster-whisper/stable-ts inference runs in one
persistent spawned worker process, not an unkillable daemon thread in the orchestrator. The worker
retains its model cache across episodes but can be terminated and restarted on an item timeout;
the timed-out episode records an exponential durable backoff — enforced on the next admission
attempt, by any worker, not merely recorded — while unrelated episodes continue.
Packaging follows the lane boundary: scheduled fresh ASR installs `asr-transcribe` (faster-whisper
only), a future align-only job installs `asr-align` (stable-ts), and diagnostics install `asr-bench`;
the legacy aggregate `asr` extra remains available for contributors needing all three surfaces.
All Python installs — CI, the runner image, and the external Modal worker image (Beam Cloud was
 decommissioned 2026-12-18) — resolve against
compiled **version-pinned** `constraints/*.txt` (one source of truth; [`review/22`](review/22-dependency-and-reproducibility-policy.md)),
so a fresh install cannot silently drift; third-party GitHub Actions are commit-SHA-pinned and the
Hugging Face Whisper model revisions are pinned (canonical in `citypods.asr`, baked into the worker
images), with Renovate opening update PRs and CI guards keeping the pins current and enforced.
Each lock compiles from a generated per-lane `constraints/<lane>.in` (`scripts/lane_inputs.py`) so
Renovate tracks every lane as its own project: the LLM stack automerges lock bumps at latest, security
advisories open PRs in every lane, and Python bumps need Dashboard approval. Workflow Pythons come only
from `.python-version` (fleet) or `.github/python/asr/.python-version` (ASR, held back by WhisperX's
torch pin); `python-compat.yml` dry-run installs each (version file, lock) lane on its own interpreter
so an incompatible Python or dependency bump fails on the PR.
Modal's build genuinely stages local repo files at build time (`add_local_dir`/`add_local_file`), so
its image installs directly against `constraints/asr.txt`. Beam's remote build had **no** such
access — its `add_local_path()` only synced files for the deployed function's own runtime import,
not for `add_commands()`'s build steps. Beam Cloud was decommissioned on 2026-12-18; the inactive
`beam_app.py` remains only as a record of that removed build path.
Encoding/transcription can never block or redden the Pages deploy (H11b), and concurrent shards clear
the backlog without clobbering records (H6b). The render phase writes **only `docs/`**: it persists no
records, leaving the
audio/ASR workflows as the sole record writers; a sharded run pushes back only the `source_key`s it owns
(`statesync.py`'s `push_records_merged`) and skips the reconcile sweep (`full_run=False`), so a
stale or partial push can't clobber a sibling shard's records (the record-write race). Each `citypods
enrich` job pins one **lane** — `audio`, `transcribe`, or `align` — so the two ASR models never co-load
on one runner. Because the audio and ASR workflows write the *same* `source_key`'s `episodes.json` at
overlapping times, the scoped push is also **foreign-block-preserving**: a lane owns only its derived
artifact (`audio` vs `transcript`, per `records.protected_blocks_for_lane`), so on push it re-reads the
freshest remote and keeps the block it doesn't own — closing the cross-*lane* lost update the per-shard
scope alone does not (`records.merge_preserving_foreign`; `stages.LANE_STAGES` keeps each lane to its own
work-class stages so it never re-derives a foreign block — review/12 §H6). When transcribe runs
per-episode, the same merge also preserves **across uids**: a shard passes its `owned_uids`, so it
writes a `transcript` block only for the uids it owns and keeps the freshest remote for siblings'
uids — the cross-*uid* lost update two shards splitting one source would otherwise hit (review/18 §3.2).
Because the file lives on B2 (no compare-and-swap) and every lane rewrites it, each source's
fetch→merge→upload also runs under a per-source CAS lease on R2 (`statesync.record_write_lock`,
`maintenance-leases/record-write/<source>.json`); without it a write landing inside another's window
was erased. A push whose merge changes nothing (most of them) takes no lock and uploads nothing. A busy or unavailable lock skips that source's push (or raises for callers that ask), and
maintenance scripts replay only their own field changes (`statesync.push_record_changes`). With
`statesync.RECORD_UPDATES_ENABLED` (on) a save uploads only what it changed,
as `state/record-updates/<source>/<seq>.json.gz` over the base `episodes.json`; reads always apply such
updates, so read records through `statesync.fetch_remote_records`, never the object itself
(`record_updates.py`, [review/80](review/80-record-update-files-and-tpu-saturation.md)). A manual
unscoped run still pushes the whole snapshot unlocked. Most
lanes own whole blocks (tags, moments, judging, slides); the two chapter lanes share `generated_agenda_candidates`
and merge it **key by key**: `chapter-locator` owns every locator key (`records._LOCATOR_AGENDA_CANDIDATE_KEYS`:
status, recipe, job ref, boundary artifact, result labels `locator_model` / `locator_prompt_version` /
`locator_routing_version`, and the `locator_retry_*` bookkeeping), removals included, and
`chapter-agenda` owns the rest and may not add a locator key back from a stale snapshot (except
`locator_status`, for provider chapters). Before review/58 §12.3 the result labels were missing from the
locator set, so the agenda lane kept writing stale labels over current results. The heavy
`enrich` phase processes its backlog as a **global, policy-ordered two-pass queue** (`ops/workqueue.py` +
`run.py`): prepare every source, then run an on-runner **audio pass** (`chapters→timeline→remap→audio`,
newest-everywhere-first across all sources) followed by a **decoupled transcript pass**. The transcript
pass is *dispatch-not-await-ready* — transcription/diarization will run on external workers and reconcile
from durable state on a later deploy (design: [`review/12` §H5](review/12-hardening-and-efficiency.md)).
The shared guarded HTTP session applies the same bounded retry engine to status responses and
connect/read transport failures; if that budget is exhausted with a requests transport cause, the
source is deferred for a later run rather than classified as permanent provider drift.
The audio pass uses a rolling submission window rather than eager whole-list executor submission; each
completed episode releases its temporary source cache before the next queued item is admitted. For
multi-source episodes, segment durations and the render timeline are captured before the individual
segment files are deleted after successful local concatenation, so downstream stages depend only on the
combined render file and persisted timeline metadata. Each segment is fetched with a stream copy
(`-c:a copy`, no decode) and then decode-validated (`ffmpeg -xerror`) before reaching the concat
filtergraph (audio-workflow review, 2026-07-19) — a malformed upstream bitstream previously passed the
copy fetch undetected and stalled the filtergraph's decoder for hours on every run; a segment that fails
validation now raises `CorruptSourceSegmentError` into the normal #120 backoff instead. The local concat
step also has its own short `audio_concat_timeout_minutes` cap (default 20min), independent of
`audio_encode_timeout_minutes` (up to 6h, sized for a *network* fetch) — real concats measure seconds to
a couple of minutes even for multi-hour meetings.
Audio planning remains source-atomic for record safety, but source keys that reference the same
configured city entity are assigned to one shard. Within that process, `AudioArtifactCache` coalesces
identical `(provider, stable uid, audio recipe)` candidates: one alias encodes or reuses the artifact
and every other source-local record adopts that single CAS pointer (GH#421).

Source archive retention is also a planning boundary, not merely an end-of-run cleanup. The canonical
source store is shared by combined and per-board feeds, but `project_body_retained_archive()` ranks
records independently by canonical body and unions their survivors: 500 are RSS-visible, the newest
2,000 retain audio and every artifact, and the next 8,000 retain metadata/non-audio artifacts only.
Before any document, timeline, audio, or ASR stage is planned, the same merge → age-filter → body-tier
projection used by `persist_source()` filters observations. The active 501–2,000 cohort backfills under
the normal wall-clock budget after feed-visible work; the 2,001–10,000 cohort never enters expensive
work and has its audio block removed, allowing normal orphan GC to reclaim that audio while preserving
transcript/document history. This prevents one busy board from evicting another from a shared provider
archive and prevents archive-first providers from repeatedly processing rows that cannot survive.

Unchanged-episode scheduling is a second, independent boundary (GH#1013). Each `Episode` persists a
`stage_completion` map keyed by stage name. Every terminal marker contains the stage version,
deterministic relevant-input fingerprint, completion state (`complete`, `complete-empty`,
`deferred`, or `failed`), and—where a stage produces a durable artifact—the current output pointer.
`run_stages()` lazily infers markers for legacy records from existing fields, then passes only dirty
episodes to each stage. A changed provider input, repair request, stage version, or missing/mismatched
output pointer invalidates the affected stage without invalidating unrelated audio or feed work.
Aggregate stage errors/deferrals leave markers untouched until per-episode attribution is available,
so a transient batch outcome cannot poison successful siblings. Scoped lane merges carry completion
metadata by the explicit lane owner, preserving sibling-lane markers during concurrent writes.

Provider HTTP is also centralized: Granicus and Swagit adapters call `provider_request.get()` rather
than invoking `requests` directly. The API validates the origin URL, performs the canonical direct
request, and makes one authenticated Cloudflare Worker attempt after a denied-access response or an
exhausted transport exception. Provider-specific proxy mappers remain strict allow-lists, and
redirects stay manual so their `Location` is validated before use. This applies consistently across
Audio and every other workflow that fetches these providers without adding storage reads.

## Module map (`citypods/`)

> **Tagger input envelope (2026-08-12 correction):** The chapter tagger excludes episode-wide
> unmapped backup packets. It batches complete chapter subjects deterministically below per-physical
> route input/output context and TPM limits plus a 7 MiB producer transport guard; the dispatch
> Worker accepts 8 MiB JSON bodies and selects only an allowed physical route that fits the submitted
> input and output budgets. Per-batch token/byte estimates and input digests remain persisted for
> audit. A single chapter that cannot fit remains deferred rather than being silently truncated.

### Provider catalog reconciliation

Recovery-canary evidence uses the existing opt-in submission JSONL artifact. Bounded Worker stats
include the persisted catalog-rescue digest/cursor/completion from their scheduler-row read. Python
structural audits emit effective before/after retry and schema state only after audit persistence;
existing admission checks emit unchanged/new-generation dispositions. SHA-256 recipe fingerprints
correlate these payload-free events across runs; the Actions summary samples at most ten recipes.
Telemetry failure cannot alter admission or recovery, and absent evidence never opens the removal gate.

`citypods/provider_catalog/` (driven by `scripts/reconcile_provider_routes.py` and
`provider-catalog-reconcile.yml`, weekly plus a daily deferred-check run) lists every provider's
catalog, health-checks one live route per configured upstream model, and canaries up to three
free-marked candidates per provider, each provider inside a drained v2 dispatch pause. Each
provider is a plugin (`providers/<name>.py`: free evidence, response signals, research links) that
contract tests keep in step with `config/provider_limits.yml`; lanes come only from `load_lanes()`.
A successful availability ping is followed by four schema-method checks using the shared Python
request renderer. Only completed visible schema-valid JSON verifies a method; reasoning alone does
not. SSE framing is parsed per event, with multiple `data:` fields joined before JSON decoding and a
128 KiB cumulative event-data bound. Checks allow 4,096 completion tokens including reasoning, with a
720-second read timeout and elapsed-time checks. Plugin spacing covers every request, including
BeatAPI's shared account window; configured-route method checks are charged individually, and
scarce routes defer when quota is unknown or spent. The compressed, backwards-readable issue state
stores method outcomes and latency;
legacy candidate proofs without a method are rechecked. An invalid resolved method is an anomaly
showing the lane's remaining pooled routes. The pause also holds through a final provider interval
before resuming dispatch, protecting shared account capacity spent by unregistered candidates. The
evidence-report command uses the same planner.

Context-probe artifacts retain parsed provider token counts and bounded diagnostics: a finite
parser reason code, HTTP/provider error classes, admission/request timing, total and first-byte
duration, response media type/size, pause/drain state, and allowlisted Groq request/token-rate and
retry headers. Manually triggered artifacts may retain a sanitized UTF-8 excerpt of HTTP error
bodies, capped at 4 KiB, with the active Authorization value and generated prompt redacted.
Successful response bodies and scheduled-run bodies are not retained. Credentials, arbitrary
headers and prompt/completion content are not retained. Provider text is diagnostic only and does
not alter context bounds or dispatch authority; it explains why an attempt could not establish
verified evidence. Groq request counters are its daily request budget (RPD); token counters are
per-minute (TPM).

New-route request-cap discovery uses a separate typed transport in
`provider_catalog/discovery.py`: immutable request/admission/observation records, independent
input/output/two combined-mix brackets, actual-count fixture correction and finite session/run
budgets. Pure input probes request 16,384 output tokens (64 times the previous cap) so reasoning-
heavy replies have room to complete the input fixture; typed output-cap refusals halve that fixed
counterpart and start a new `v2` control identity. The existing aggregate output budgets remain
binding, so an interrupted search reports partial evidence; ticking `add` on a model whose automatic
tests ran out queues one more bounded test. The rolling issue offers only add / ignore / remove per
route with a one-line AA quality summary, and an additions-only `/apply` adds routes (no lane edits)
without draining providers (review/48 addendum 2026-11-19). It runs only after a new route
passes the existing reachability and structured-output
checks, under the same drained provider pause. The 64-submission candidate budget includes those
reachability checks; the two-candidate run budget is shared. A journal charges attempts before child
submission and fsyncs payload-free checkpoints; unknown results cannot be reused as successful
boundaries. The transport shares bounded HTTP collection and process cancellation with context
calibration, while keeping distinct admission checks. The existing configured-route transport still
requires a durable Worker admission. Version-1 discovery artifacts authenticate trusted main
workflow provenance and retain only compatible original-age observations for up to 90 days. The
rolling issue reports provider API claims and source separately from admitted/refused evidence,
Artificial Analysis quality, conditional limits and spent budget. New-route API input admission
is based on completed responses and consistent provider usage.
Sentinel accuracy is separately reported as a retrieval/truncation warning. Configured-route
calibration retains its sentinel proof gate. Manual discovery can select all, input or output;
output-only selection resumes compatible history in its own existing bounded session.
For newly discovered route proposals, `/apply` accepts only fresh authenticated provider-counted
input evidence. The largest admitted input becomes `hard_input_ceiling`; `input_context_limit` is
proposed at least as large as both the published context claim and the admitted input plus actual
generated output. YAML comments and the PR retain the claim and source for comparison. Estimated
refusals are not promoted to caps, and missing provider/catalog and LiteLLM output-context values
defer the addition for maintainer input. A cap offer also requires compatible admitted-input
evidence from one successful authenticated discovery run. The issue and addition PR retain the
evidence provenance for maintainer review.
Routes that reach one upstream model on one endpoint (primary and secondary accounts) always carry
the same three token limits, the largest any of them has. `align_sibling_limits` in
`citypods/provider_catalog/config_edit.py` applies this to every config edit `/apply` writes, and a
test rejects a hand edit that drifts. When a selected change edits one sibling, including a
reduction, the new value applies to all of them. For new routes, `siblings.share_sibling_limits`
lets each account use the larger input and output limit any of them has measured or configured, so
one account is not deferred as unmeasured when the other is ready. Each account still needs its own
free and structured-output proof, and `/apply` re-probes a ticked model's siblings for this.

Configured routes are re-measured by the weekly full run (review/54 §8.14). After a provider's
new-route discovery, inside the same drain, `remeasure_review` (`provider_catalog/limits.py`)
selects free configured routes whose input or output axis has no authenticated discovery session in
28 days or has a pending reduction. Each due axis runs one `_discover_candidate_caps` session seeded
at the configured cap, one per physical identity, within 10,800 s and twelve sessions per run (a bracket already measured tightly around the cap is
re-tested in two calls (its admitted size, then its refusal) instead of searched again; three
providers re-measure at once, each in its own second dispatch pause after the provider loop; the daily incremental run adds a
slice of up to six sessions on providers it already visits, capped at 10% of each route's and
provider pool's daily request limit), ending
15 minutes before the 360-minute job timeout. One session with verified admissions above the cap
offers a raise, but never above a documented quota guard (Gemma AI Studio's 14,400 under its
16,000 TPM free-tier budget, even after a reduction): context evidence measures one request,
not the aggregate quota. A reduction needs two consistent refusals below the cap from different
runs on different UTC days within 28 days; a served size at the cap resets it. Timeouts, 429s,
outages and slow successes never count. Offers use the context choice syntax and win over a duplicate from the
older configured-route calibration, which now also needs two days to reduce. `/apply` unions both
paths, writes the session evidence into the PR, and files one producer packet-size review issue per
reduced route. The scheduled Worker context session is no longer opened; the manual one remains.
Discovery output can opt into a documented minimum-generation parameter for a verified
endpoint/model combination. The NVIDIA-hosted Nemotron Lightning deployment is the initial opt-in;
other NVIDIA models and alternate hosts remain excluded. Probe history records prompt/minimum
control identity. Consistent actual completion counts plus length termination establish output
capacity; matching repeated lines is diagnostic, not a capacity requirement.
Natural stops are explicitly inconclusive, with bounded response-ending failure diagnostics.
The same verified hosted route supports discovery-only streaming with final usage.
The local streamed transport sends payload-free progress snapshots after admission, with phase
changes and at most one repeated snapshot per five seconds. The parent retains only the latest
snapshot when enforcing its unchanged hard deadline; progress never becomes capacity proof or
extends the deadline. Generated/reasoning text and credentials never enter progress messages.
Incremental
SSE parsing discards framing/reasoning and caps decoded stream data at 64 MiB, pending frames at
128 KiB and assembled responses at 4 MiB. Streams require final usage, consistent finish and DONE;
partial/error streams remain inconclusive. Optional stream byte/event metrics accompany compact
response size.
Generation probes retain at least the existing 256-token prompt headroom in their input
reservation, even when early-stop/clipping recovery reduces output below that count. Both combined
shapers and fixed-input reductions preserve the floor; unusable older counterpart controls are
not restored. Small reservations omit optional padding when its own sentinel cannot fit, while
still validating the unchanged generation task against the charged input. Persistent floor
refusals stop with a partial result, and access errors defer without more axes. This is probe construction,
not an added production-job safety margin or a provider-limit inference.
Discovery initial targets use provider API claims first, then exact provider-qualified input/output
metadata from the installed LiteLLM package's bundled map. Lookup performs no SDK import or remote
map fetch, ignores ambiguous legacy `max_tokens`, and does not borrow other providers' limits.
The issue shows the key/version and missing values separately from measured brackets. Hints are
starting experiments only, clamped to existing ceilings. A computed negative output-budget error
can guide smaller input without producing a numerical refusal. Natural output stops can guide up
to three smaller-output recovery attempts per axis; only fresh full/length evidence establishes
capacity. Changed fixed counterparts fence history; upper bounds remain unknown without proof.
New-route discovery sessions have a 90-minute elapsed-time ceiling; at most three candidates
permit 4.5 hours of discovery work. Weekly automatic discovery gets a five-hour workflow wrapper
for catalogs and cleanup; a manually selected discovery run gets three hours, while ordinary
reconciliation keeps its two-hour timeout. The 720-second per-call deadline matches v2 dispatch.
Each session allows 96 charged calls, 16,777,216 input tokens and 1,572,864 output tokens; the
shared run budget permits at most three sessions. The checkpoint age consumes the session window.
New-route output discovery resumes with one fresh admitted-size check and a fresh check of any
historical refused upper. Recent authenticated time failures guide smaller retry targets but
never supply cap evidence. A current-run timing estimate can defer a probe before admission
when it will not fit the remaining session. Input/combined baseline rules and budgets remain
unchanged; timing-limited results retain an admitted lower bound and unknown numerical maximum.
An authorized `/apply` can queue a next-UTC-day retry receipt without making provider calls; the daily reconciliation authenticates it
against the `catalog-apply` job of an `issue_comment` run (not the run conclusion, so a failing
sibling job cannot invalidate it) and also reads `provider-catalog-commands.yml` until receipts
uploaded before the cutover expire, then resumes compatible history. Provider plugins explicitly declare usage/parser capabilities;
unknown size errors create no cap proof. NVIDIA combined discovery uses provider input plus
requested output, with at least the requested output generated on a length finish and exact
summed-context refusal evidence. Shared output and combined fixtures use varied numbered rows to reduce voluntary early stops;
`output:v4` and combined `reservation-v2` fence older fixtures without resetting budget charges.
Input-only fixture history is unchanged. Normal discovery prioritizes input refinement and uses
one fresh output and one input-heavy combined example as supporting evidence. Input reports
keep provider-counted passing sizes separate from calibrated rejected-size estimates; these
estimates do not become measured upper bounds. Explicit isolated-axis searches remain available. Output text need not match the prompt; valid usage,
finish and response-shape checks
still bind. Clipped output is rechecked at the actual generated size, never a numerical refusal.
Short or empty length completions retain actual input/output counts and clipping diagnostics,
without becoming numerical refusals. Both request mixes remain conditional brackets; other
providers use the shared chat interpreter during new-route discovery, with optional extensions.
No route-specific parser registration is required for recognizable chat usage/error schemas;
unknown native formats remain inconclusive. Approximate/count-free size refusals guide smaller
requests without claiming an exact upper bound. Explicit daily/monthly exhaustion stops the
session without becoming cap evidence. Selected axes share the remaining hour fairly; observed
generation cost also prevents starting combined probes in an insufficient time window. The
five-consecutive-no-response escape spans axes. Missing chat discriminators can be normalized only
when choices and usage are present; explicit alternate types are not reclassified. Transport/auth
and minimum-output/streaming capabilities remain provider-owned. New parser identities fence
prior observations when the interpretation contract changes. Pause-control stops retain safe operation/status/
exception metadata rather than arbitrary response text. A request that receives no usable
transport response may be sent up to five times, with approved output retry hints selecting smaller
sizes when appropriate. Each send requires a fresh charged attempt. Five unanswered calls produce an uncertain result, never a size bound; when multiple
sends were needed, the issue includes per-attempt diagnostics: response status/media type/size,
bounded message/finish/usage shape states, actual reported token counts and safe provider request
IDs. Failed attempts may also retain a 128-character escaped provider error or returned model-text
excerpt after prompt/credential redaction, including retrieval-quality failures on API-admitted
input probes; ordinary successful text and full bodies are never retained. The #2223 first-route
gate shipped. The current weekly workflow automatically runs input discovery for newly qualified
free routes whose AA score is above the weakest AA-scored model the lanes run,
under the v2 provider pause
and bounded session/run budgets described above. It does not probe configured routes for recurring
maintenance or publish cap changes automatically.

Results go to an open decision issue (ready/needs-you candidates with Artificial Analysis scores
and actionable checkboxes, measuring candidates in an informational section without checkboxes, and
unacknowledged anomalies requiring human action) that closes when nothing is actionable and rotates
to a fresh issue after 14 days or 20 comments; closed issues are never reopened, and complete
run-to-run state hands off via `provider-catalog-state-<run_id>` workflow artifacts. Quality uses the paginated `/api/v2/language/models/free` endpoint with the existing
`ARTIFICIAL_ANALYSIS_API_KEY`; creator names are normalized to publisher identities. A failed page
leaves the whole run unscored rather than exposing a partial catalog. The weekly endpoint-contract
workflow separately exercises this client and requires usable reference-model scores; missing
credentials and API/schema failures fail the job. Reconciliation changes no config.
`commands.yml` (“Issue commands”, one run per comment instead of one per command file since 2026-12-08) handles exact `/apply` comments from repository writers on the
current rolling issue. Its trusted main checkout refetches the issue, parses lane settings from
the exact current source snapshot on every rebuild, and re-verifies only selected
new routes and keep-paid physical routes, preserving provider pauses/spacing and the
three-candidate budget. Keep-paid requires an unchanged reviewed route and fresh uncontended
`not_entitled` evidence, retains a free primary pool, and writes only `free: false` plus an
exact upstream acknowledgement. Shared-identity acknowledgement hazards defer for review. V3
evidence records
bind catalog content, free eligibility, context bounds, plugin-proven logical identity and verified
JSON methods; old markers/state remain readable but cannot authorize a new route. Missing evidence
or identity defers that selection. A narrow YAML editor appends routes, lane backups or ignore
records, or updates the selected free scalar/acknowledgement, and asserts the exact parsed delta;
it never promotes primaries or re-enables paused routes.
Both compilers and catalog/lane/limit tests run before publication to the bot-owned fixed additions
branch. Main changes trigger a bounded rebuild; branch replacement uses a lease. Observation and
apply serialize through one writer lock. Human PR merge remains the activation step. Evidence-gated
removal proposal preparation is implemented by PR #2446 under tracking issue #2274. The workflow
prepares reviewed proposals only;
legacy R5 shadow promotion is superseded by review/53 graduation. See [review/48](review/48-provider-catalog-reconciliation.md).

Slice 4 stores payload-free, versioned rate artifacts from successful scheduled main runs, binding
repository/workflow/run/head identity and current physical-route/provider digests. Evidence consumers
independently discover artifact history rather than trusting editable issue references, verify
bounded archives and ancestry, and retain six independent runs per scope/metric within 90 days.
Groq's documented request headers mean RPD and token headers TPM; unknown mappings remain advisory.
Three consecutive low runs and a conservative window maximum allow tightening beyond 20%; a missing
sample interrupts that sequence. Increases beyond 20% require an exact selected `/apply` choice.
Existing provider caps require matching ceiling/direction evidence for every account; shared account
capacity is never copied to routes or summed without a scope contract. Provider RPD is unrepresentable.
A successful reconcile `workflow_run` starts `provider-catalog-automation.yml` (“LLM: provider
catalog automation”: rate tightening, then route removals), which uses trusted main code and the existing writer lock/lease to
prepare tightening on `automation/provider-catalog-limits`. Mixed `/apply` selections prepare separate
catalog/rate PRs. Automatic tightening waits for an open reviewed-increase proposal rather than
replacing it. Numeric rate edits preserve comments and assert the exact semantic delta.
Optional reachability/small phase-1 sampling counts required canaries/method checks against a shared
three-request/900-second allowance including drain and cooldown; required verification keeps its
existing behavior. Reservations precede configured requests, so a Worker write outage prevents the
provider call. Expired or undrained pauses cannot supply rate evidence. BeatAPI/JEV capacity remains
shared, with existing 65-second spacing/cooldown. Existing UTC-day failure counters schedule at most
one early route check daily, without becoming capacity evidence. Context, concurrency, paid/free
policy, lanes and completed artifacts are unchanged.

The tag producer gives each ordinary terminal retry its own idempotency generation, and duplicate
observations of one failed Worker job count once. Queue model indexes use context compatibility;
live admission applies calibrated input ceilings. A bounded reconciliation rebuilds older indexes,
while oversized chapters split before deferral. Existing false-exhaustion markers are repaired only
from audited job identities; successful outputs are not invalidated.

Slice 3a (implemented in PR #2191; #2190) extends the existing coordinator reconciliation pass to repair
queued model indexes and report typed structural failures after a catalog change. Structurally
unusable primaries unlock already-declared backups while preserving paid/free policy. Pauses and
temporary quota exhaustion cannot cause structural failure. Python records the original handle,
catalog identity and eligible route generations before removing a matching terminal handle;
structural recovery preserves failure/schema-correction counts and blocks unchanged resubmissions.
The tagger re-plans a recipe whose marker records an `unadmissible` terminal (the Worker's
oversize reaper: over every live route's learned ceiling) instead of rebuilding it: the refused
request is split at the chapter boundary nearest its middle, or a single chapter's timestamped
segments are halved, under new child recipes, recursively; one segment that is still refused is
an oversized deferral (review/58 §12.13, #2671). Completed recipes remain reusable; no pipeline version changes. The recovery canary accepted in #2220 completes the
prerequisite for Slice 3b retirement. Its pure planner (PR #2193) checks complete fresh absence and
independent exact-account confirmation, preserves surviving pools, and repairs new-job lanes using
existing free, unpaused backups. No safe backup means the removal is held for review. Exact YAML
edits remove dependent retry/reasoning fields with semantic fencing. The activation tracked by
#2274 runs after a successful weekly full catalog reconciliation under the shared writer lock and
prepares a managed removal PR only; it does not merge or deploy configuration. Existing queued-job
policies and completed artifacts are unchanged.

| Area | Modules |
|---|---|

| **Providers** | `providers/{base,granicus,legistar,civicplus,civicclerk,swagit,civicengage,onemeeting,clerkbase,iqm2,ballotpedia,citycouncil}.py` — `MeetingProvider` Protocol + registry; each normalizes to the episode model. Membership-only adapters (`clerkbase`, `iqm2`, `ballotpedia`, `citycouncil`) and the Granicus/Legistar/PrimeGov adapters also supply normalized board rosters via `fetch_membership`. `citycouncil` parses official city-web roster pages (OpenCities elected-official cards, CivicPlus directory tables, SharePoint council contact lists). `discovery/refresh.py` is the S1 (GH#1014) refresh boundary: it persists validator tokens/content digests and UID-keyed normalized input fingerprints under `state/source_refresh.json`, so unchanged validator-backed sources skip full list parsing and changed listings produce a dirty UID set. TTL/full-refresh bounds and fetch fallback keep validator errors or suspicious provider responses from hiding updates. Granicus is archive-first; verified calendar companions are explicit config, never guessed at runtime. CivicEngage supplies additive agenda/minutes archive links for CivicPlus/CivicMedia cities. Swagit follows paginated archive views, keeps first-party video discovery and carries its per-video agenda/minutes links directly from the archive list page. City-wide aggregate views reconcile by provider GUID against dedicated feeds before materialization/rendering; because UIDs are sequenced per listing, an aggregate-only recording that lands on a dedicated meeting's UID is rekeyed (#3054). |
| **Board membership** | `membership.py` — append-only dated membership claim ledger at `<state_dir>/membership/<city>.json`; `membership_sources` merges provider rosters, and `query_members` answers who sat on a body on a date. Ledger writes are locked per city and atomically replaced, and state sync includes `membership/` (shard pulls restore it; pushes merge remote and local claims under a per-city write lock). City entities with no configured membership source try a derived Ballotpedia city page as a last-resort City Council check. Provider syncs and agenda/minutes stages write through `ingest_provider_membership`, `ingest_document_roster` and `ingest_document_text`; all reads use the module API. A member a Granicus board page still lists past their term is holding over, so their term runs through the day it was read. Current-roster pages are stored as dated `provider_snapshot` claims so `query_members` uses only the latest snapshot per source. Config supports legacy `membership_provider` / `membership_source` and multi-source `membership_sources`. The daily audit also files `publisher-refused` for a feed with 10 or more never-hosted recordings its publisher keeps refusing. It also fetches each distinct explicitly configured source and files `membership-source-empty` when one returns zero rows, so silent roster breakage is visible. Recent minutes are the cross-check: enrich copies the roll calls already on records into the ledger (last 365 days), `query_members` adds members who attend but are not listed (two of the newest 8 meetings, one of them among the newest 2) and never removes a listed one (neither counts someone a source shows as departed after their last attendance: a term that has ended, or a name a page has since dropped, with 14 days for the handover; nor minutes older than the list's newest term), and the audit files `roster-mismatch` for a feed whose roll calls name someone its sources do not. City Council rosters come from the city's own page (`citycouncil`) where one is configured; `expected_seats` turns a wrong count into an error, and a page snapshot replaces `ballotpedia` for that body. |
| **Records / identity** | `records.py` — stable `uid`, `source_key`, entity-level `source_family_key` (audio shard affinity only), `audio_spec_hash`, `feed_content_hash`, append-only `merge_persisted`, GUID-pinned UIDs (`pin_persisted_uids`: a recording with a stored record keeps its UID when same-day listing order changes) and a provable-mismatch guard (`built_from_other_video`: data built from a different video id on the same host is neither attached nor preserved), and a separate append-only `calendar.json` metadata catalog. Calendar video rows merge by canonical clip ID; no-video rows are never Episodes or audio work. Also owns content-addressed keys, orphan-GC refs, and canonical persisted duration scalars (`source_duration_seconds`, `served_duration_seconds`) with compatibility reads for legacy `duration` / `audio.duration_served`. **Provider-migration foundation (GH#971):** optional stable logical `source_id` decouples the durable record namespace from mutable `provider`/`source` transport config, preserving one append-only feed across both historical-copy and forward-only provider cutovers; reviewed `uid_overrides` bind replacement-provider GUIDs to existing stable UIDs when body/date/order changed, and `migrate-source-report` fails closed on ambiguity ([review/37](review/37-stale-feed-lifecycle-and-provider-migration.md)). `Episode.tags` is a taxonomy-ordered episode projection; `Episode.chapter_tags` holds source-time-stable chapter annotations, so the rollup is reproducible and no-chapter episodes fall back to one virtual episode scope. `models.py` — `Episode`/`AgendaRecord`/`City`. `availability.py` — versioned `media_availability` classification (H16 PR3). |
| **Enrichment stages** | `stages.py` — `EnrichmentStage` Protocol + `default_stages()` (`Chapters→Timeline→Remap→Audio→Transcript→Links→AgendaText→MinutesText→Tags`); document stages retain content-addressed agenda/minutes text, backup-link manifests, per-item vote evidence, and member-roster candidates without changing audio bytes. `MinutesTextStage` stops retrying a minutes URL that 404/410s on its third consecutive 404/410 answer (`minutes_text_dead_url`, `minutes-link-dead` quality state; a changed URL retries). `TagsStage` uses transcript timing for chapter windows and only consumes explicit R3 agenda-item mappings, never guessed document order. Its chapter-only LLM path and deterministic matcher both write one unified `Episode.llm_tag_candidates` ledger: rule candidates retain authored phrase, exact match, and rule-version provenance, LLM candidates retain model/evidence provenance, and projection separates existence, 12/90% tagger admission, 50/95% pre-labeler overlay qualification, and display. A qualified likely-incorrect evaluator result suppresses display without deleting the candidate. Deterministic include/exclude observations are retained as compact tagging telemetry for the weekly taxonomy audit. The production tagger receives rich chapter context; the reduced pre-labeler context is evidence-centered, token-aware, greedily batched to the route ceiling, and records input estimates, truncation policy, and input digest. Superseded/legacy candidates remain hidden historical ledger rows. The existing in-memory triage/fingerprint, serialized state loading, and wall-clock defer behavior remain in place; policy-only changes re-project stored candidates without a blanket LLM recall, while chapter/content/recipe changes create ordinary gradual work. Render-only builds do not construct an LLM backend or require LLM secrets. |
| **Scheduling / backlog** | `ops/workqueue.py` — the `backlog_priority` policy (comparator registry: windowed `recency`, `city_order`, `body_order`, `feed_visible_first`, …), the derived **work manifest** (`WorkItem` per episode × output `work_class`, persisted to `state/work.json`), and the `lease`/`release`/`is_leased` API — the coordination substrate for ASR/diarization workers. `ops/work_leases.py` (H17 Stage 2, review/18 §4) — the **pull-based lease ledger**: per-item CAS objects `work-leases/<source>/<uid>.json` on R2 + `claim`/`renew`/`release`/`reap`. Both external GPU workers and the in-Actions internal worker now pull against this same ledger; `compute reconcile` rebuilds the manifest from canonical records before sweeping expired leases, so queue-ordering changes are no longer gated on an enrich shard finishing first. **GH#1018 active-lease index:** `claim`/`renew`/`release`/`abandon` optionally (`update_index=True`, on for both worker classes) mirror the lease into one of `INDEX_BUCKET_COUNT` fixed CAS-managed buckets (`work-leases-index/bucket-<n>.json`, keyed by a stable hash of the lease key); `reap_indexed()` sweeps those bounded buckets — re-validating every entry against the real lease object, which stays claim authority — instead of GETting every pending candidate, so reconcile cost is `O(active leases + bucket count)`, not `O(backlog)`. A rotating one-partition-per-run integrity sweep (`integrity_candidates`/`integrity_partition`, keyed off `now.toordinal()`) recovers a lease whose index write raced a crash. **Terminal suppression (R2B-02):** a terminal settle also records the item in a derived per-recipe snapshot (`work-suppression/<pipeline-version>/bucket-<n>.json`, same 64-bucket hash), so a discovery scan skips the probes `claim()` would refuse instead of paying one Class-B GET per already-finished episode every run; it is never claim authority (the GET/CAS before a real claim is untouched), it fails open on an absent/corrupt snapshot, an operator requeue deletes the entry, and entries stop suppressing after a short bounded expiry (7 days; the next refusal re-suppresses a still-terminal item). Reading it is a pure read of the 64 buckets — no lease reads and no writes — and aged-entry pruning rides the next write of a bucket, so a scan never mutates coordination state. **Record-authority completion (2026-12):** the *record* decides that work is finished, never a visible artifact alone. A worker settles `done` only after its transcript record push lands (`external_worker._settle_claim_lease` rides the GH#1019 batch flush), `reconcile_compute` passes a `manifest_pending` predicate to both sweeps so an artifact the reconciled records still queue is *not* completion (an expired lease is handed back `queued` for adoption instead), the snapshot is `failed`-only (a `done` settle writes nothing; legacy `done` entries retire on read and are pruned by their bucket's next write) and discovery filters on it (`load_suppression(..., states={"failed"})`) because a `done` entry on a candidate is record drift to repair, `claim(adopt_terminal=True)` re-opens a same-recipe `done` lease for a candidate the records still queue, and `scripts/gc_audio.py` reopens such a lease when it deletes the transcript the verdict was inferred from. `reconcile_compute(..., use_lease_index=False)` (`work_lease_index_enabled` in `defaults:`) reverts to the original candidate-probe `reap()` with no code change. |
| **Timeline / EDL** | `timeline.py` (served↔source map), `silence.py` (trim planner), `concat.py` (multi-segment), `clips.py` (clip/soundbite extraction). |
| **Media / audio** | `media.py` — timeline-aware ffmpeg mastering, pinned threads, sample-accurate bounded-memory single-source timeline cuts, versioned multi-mic speech profile (high-pass → dynamic leveling → gentle compression), two-pass measured **linear** EBU R128 normalization via a temporary FLAC, a constant-gain + 192 kHz short-lookahead limiter fallback for peak-constrained recordings, content-addressed upload, run-local duplicate-view artifact coalescing, persisted immutable-pointer verification (also invalidated by a storage-backend generation/epoch change, not just a key/spec mismatch, via the capability-based `verification_epoch`), lazy direct existence probes, and a wall-clock-bounded rotating partitioned integrity audit that sweeps the whole catalog monthly (`scripts/audit_audio_integrity.py` / `audio-integrity.yml`). |
| **Transcripts** | `asr.py` — forced alignment (stable-ts) / fresh transcription (faster-whisper: per-meeting `hotwords` from `asr_vocab.py`, VAD for long dead air only, per-window language; GPU workers instead decode batched with no prompt and VAD threshold 0.3 (§5.12); settings and evidence in [review/67 §5.10-5.12](review/67-gcp-credit-asr-diarization-backfill.md)) with align-error fallback; emits a clean **segment-cue VTT** (served via `<podcast:transcript>`) **plus a word-level JSON sidecar** (`…-asr-<recipe>.words.json`) for search/clips/diarization; version-aware re-transcribe on an `ASR_PIPELINE_VERSION` bump (provider transcripts never invalidated); ASR keys are content-addressed by transcript media/timeline + ASR recipe, not by audio mastering bytes, and old audio-spec-derived ASR VTT/word objects migrate by copy before any missing artifact regenerates. `stages.py` discovers provider transcript endpoints, including Swagit's conventional `/videos/{id}/transcript` fallback when a video page omits the link, stores source bytes under content-addressed `provider-` keys, and persists bounded probe backoff so known misses and already-stored documents are not fetched every run. It remaps timed provider VTT/SRT cues through `timeline.py` into served-time `provider-align` VTT artifacts and also recognizes Swagit TXT standalone `[HH:MM:SS]` anchors as coarse source-time windows before remapping; `PROVIDER_ALIGN_PIPELINE_VERSION` tracks this interpretation. Legacy TXT alignments without the current marker are re-evaluated gradually, while existing VTT/SRT alignments remain reusable. It stores `float \| null` confidence and promotes candidates to `known_good` only when they are at least as good as the prior known-good. Provider VTT with inline word timing may be served as `provider-native`; cue-only VTT/SRT/TXT is wording input for stable-ts and is served as `provider-aligned`; no provider document uses fresh ASR (`asr`). Render/feed code exposes `known_good` as **Original city-provided transcript** and lets it fill `<podcast:transcript>` only until an ASR/provider-aligned transcript is complete. Active records persist text/timing/selection provenance, while H15 source/body routes can switch the served artifact dynamically. Missing word sidecars are never considered done. Selected computed provider-aligned VTTs can produce a separate content-addressed `speakers.json` block when they already contain `SPEAKER: text` labels, and diarization failures never discard the active transcript. `bench.py` — `asr-bench` diagnostic. |
| **Compute backend** | `compute/{base,local,budget,dispatch,external_worker,worker_telemetry,policy}.py` (H13 + H14a/H14b/H14c/H14d/H19, **pre-1.0 lock**) — the pluggable GPU/ASR execution seam, peer of `storage/`. `base.py` defines `InferenceJob(task, inputs, recipe_hash)` (`task` typed for the full §5.5 verb set: ASR `transcribe`/`align`/`diarize` + reserved LLM `summarize`/`tag`/`soundbite-select`), `JobResult`/`JobHandle`, a `runtime_checkable` `Backend` protocol `run_inference(job)`, and the internal-GitHub `DispatchBackend` protocol (returns a `JobHandle` + `estimate_gpu_seconds`). `local.py` runs faster-whisper/stable-ts in-process. `budget.py` is the free-tier ledger (`state/compute_budget.json`) that makes exceeding a backend's configured budget/capacity structurally impossible (the **$0 guarantee**); on an R2 (`cas_capable`) backend it is CAS-backed, so concurrent reservations cannot overspend. H14d now keys spend to **provider-cycle dollars** per backend, with config-driven `rollover_day_of_month`, cycle-aware settlement, and a persisted runtime-estimate model that learns `runtime-seconds / audio-second` by backend/task/GPU/model/compute profile. A backend's ledger resets whenever its persisted `cycle_key` doesn't match the current provider cycle — including a **blank** `cycle_key` (any backend untouched since before cycle-keyed ledgers existed), which resets unconditionally rather than being trusted as "already current"; there is no permanent legacy `"YYYY-MM"` grandfather compat, since that once-useful migration bridge itself let a stale pre-migration total (a `used_gpu_seconds` figure silently reinterpreted as dollars) survive indefinitely on a rarely-touched backend. `_effective_max_claims` (pacing) and `asr-worker-report` (diagnostics) both read this same reset via `Budget.current_ledger()` rather than duplicating the check. `policy.py` parses the richer backend YAML (`compute_backends.<backend>.{hardware,budget,dispatch,tasks}`): GPU target, provider-cycle dollar caps, preferred run days, long-meeting preference, freshness windows, and fixed-per-run / fixed-per-claim planning knobs. `dispatch.py` remains the internal coordinator for GitHub workers and `compute reconcile`; it also reaps Stage-2 pull-worker leases and releases/settles any preempted worker budget reservation. `external_worker.py` now holds the shared pull-worker core for both external and internal ASR workers: claim/adopt/write/settle orchestration is common, while backend-specific admission and supervision live in worker subclasses. A successful transcript's record is no longer pushed to canonical storage per episode; it is queued into an in-memory per-run batch (`_pending_transcript_records`) and flushed as one `owned_uids`-scoped `push_records_merged()` call per 5 queued records, 1800s, or end of run — whichever comes first (GH#1019, [review/18 §4.8](review/18-work-distribution-sharding.md#48-batched-transcript-record-commits-gh1019--implemented)), cutting a whole-source `episodes.json` fetch+merge+put from once per episode to roughly once per batch. The age bound must exceed every backend's own `min_runtime_seconds` floor (180–240s) or it fires before the item-count bound can ever be reached; each flush logs `sources`/`records`/`payload_bytes`/`elapsed_s` for real measurement. Lease liveness is unaffected: the hours-long `lease_ttl_seconds` already outlasts the batch window given the per-item renewal thread's minutes-old refresh at queue time, so no new keepalive was needed. The per-episode/lane-sidecar alternative (Option A) was investigated against R6/R7's actual record growth and Backblaze B2's real pricing and found not currently worth its migration cost — review/18 §4.9. Modal/Beam reserve provider budget, renew leases during long inference, retry once, and settle provider spend. The GitHub internal worker instead uses a persistent killable local inference daemon, prefers shorter known-duration recordings, enforces the hard `asr_local_max_duration_hours` ceiling, refuses to start a claim whose estimated runtime no longer fits before the 350-minute backstop, and learns its own runtime coefficient in the same runtime-estimate ledger. A locally timed-out claim terminates the child process, records timeout backoff on that episode (checked by every worker's admission before a future claim, not merely recorded), and abandons the lease back to the queue rather than failing it terminally; a superseded claim (a newer run queued behind it) terminates and abandons the same way but records no backoff, since the item itself did nothing wrong. `worker_telemetry.py` records non-secret per-claim peak RSS/GPU-VRAM samples in the CAS-managed `state/asr_worker_telemetry.json` object for `asr-worker-report` and admission tuning. H14b/H14c are combined-capable by contract but enable only `transcript-asr`; `transcript-diarize` is reserved for future diarize-only claims over transcripts produced by GitHub ASR. Per-backend worker caps such as `max_claims` default from `config/site_config.yml` and may be overridden by deploy env for canaries/manual runs; `max_claims` caps **new transcriptions** — an item whose content-addressed artifacts already exist is *adopted* (state reconciled, no GPU) without consuming a slot, so the loop scans past a stale-manifest head of already-done items to reach fresh work, bounded by `max_scan` (default `max_claims + 50`). Known recordings above `asr_local_max_duration_hours` (production: 4h; non-positive disables) remain queued with `reason=external-required` instead of starting local inference. **Google Cloud GPU/TPU:** the `gcp-batch` backend (Spot L4, review/67) is configured but never ran and is superseded by the `gcp-tpu` worker ([review/72](review/72-tpu-whisper-spot-transcription-plan.md), GH#3334). The worker's `transcript-asr` class (`compute/tpu_asr.py`, `compute/tpu_asr_worker.py`) reuses the external worker's claims, recipe hash and record commit, and shares the lease-free prefetch (`compute/prefetch.py`) with the diarize class; it is listed under `compute_backends.gcp-tpu.tasks`. Unlike other backends, `gcp-tpu` goes past the feed window: feed-visible episodes, then recent-archive ones, then (transcription) comparisons, skipping items whose record refuses a claim (review/80 §7). `tpu-dispatch.yml` runs it unattended: an hourly tick (`scripts/compute/tpu_dispatch.py`, fired by the dispatch Worker's cron) keeps at most two self-deleting Spot VMs and records each in the CAS-managed run log `state/tpu_dispatch.json` (review/72 §16), gated by the `TPU_DISPATCH_ENABLED` repository variable. Diarization, and any other run, is launched by hand (`scripts/compute/gcp_tpu.py`); `speakers.diarize_work_enabled` queues every hosted episode in every city as `transcript-diarize` work, and its sidecars go to the private bucket ([review/76](review/76-diarization-sidecar-and-recut.md) §6.2). |
| **LLM scheduling** | `compute/llm.py`, `compute/llm_policy.py`, `compute/llm_budget.py`, `compute/llm_scheduler.py`, and `compute/llm_deferred.py` (R13, review/33) — the LiteLLM adapter plus provider-neutral route capabilities, transport-constrained selection (`available_transports`, independent of a backend's configured `mode`), effective-dated YAML input/output pricing periods and peak windows, and CAS-backed `state/llm_budget.json` quota/cost reservations. Cache-hit pricing is intentionally not modeled because the hit ratio is not predictable or controllable. Flexible policy-bearing work waits for a route's next cheapest recurring pricing window; a caller deadline can override that wait, and paced callers receive the window in `retry_at`. Policy-bearing calls settle provider usage after any attempted provider call — except the specific attempt a real 429 rejects, which is excluded from the settled request count since it never reached the model (`block_route_until`, not the request counters, is what stops the route being re-hammered) — and release only when no provider call occurred at all. `queue_only` policy is deliberately different: durable, recipe-resumable work (topic tagging/pre-labeling, production chapter extraction/location, and R5 benchmark/tournament evaluation) is enqueued directly to the Worker with no runner provider-quota reservation or submit deadline; the Worker owns eventual provider capacity, bounded by each purpose's `llm_lanes` per-run dispatch cap. The B2 deferred registry records that Worker handle, and the sweep upgrades matching legacy pre-dispatch handles rather than directly retrying providers. The production pre-labeler schema version is YAML-owned (`tagging.prelabeler.llm_schema_version`) and belongs to its recipe and candidate provenance; a bump schedules fresh work without rewriting episode output. The manual recovery action only retires an explicit cutoff-bounded legacy Gemma `assessments` request, retaining the R2 audit record; its 410 poll then clears the old B2 handle. A terminal Worker failure clears that handle into a bounded per-recipe audit marker; one completed response that fails local Pydantic validation is cloned through the authenticated Worker schema-retry endpoint with a corrective instruction, while a second malformed reply exhausts that unchanged recipe. Other policy calls retain scheduler pacing and optional `deadline_at`; city onboarding discovery still requires a free immediate direct result. `provider-catalog-reconcile.yml` is a separate weekly control-plane check (see Provider catalog reconciliation above; review/48): it probes catalogs under the dispatch pause and only updates one rolling issue. |
| **LLM packet outcome record** | `compute/llm_packing.py` (review/78 §8.1) writes one payload-free row per settled dispatch job under `llm_packing/<utc day>/` at the end of each batch poll: lane, item count, token estimates and usage, attempts, route, Worker busy time, per-route timeouts and size refusals, and, for judge replies, how many items were answered. Outside `state/` so the durable-state cleanup cannot reap it. A failed write is logged and ignored; readers de-duplicate by job id. Judges, chapter titles and the locator add `valid` rows with the items they accepted (§10.3). `scripts/llm_packing_report.py` reads it, keeping route-health findings apart from our own flow problems; the budget issue carries the top ones. `scripts/llm_packing_prune.py` deletes records over 30 days old in the weekly storage-reclaim job. Sibling size arms (`judging.sibling_size_arms`, §11) are built and off. |
| **LLM deferred index** | `compute/llm_deferred.py` maintains advisory B2 pointers for route retries, direct/deferred reconciliation, and submitted-v2 job IDs. After `scripts/llm_deferred_sweep.py --repair-index` seeds the version-2 index, the ordinary sweep lists only direct/deferred records; it consumes v2 completions through the coordinator's bounded, keyset-paginated terminal feed. A supplementary rotating audit reads at most 1,000 indexed pending recipes in scheduled sweeps and up to 20,000 in manual sweeps, independent of route quota and terminal-feed delivery; its cursor stays on B2. Batch polling adds explicit missing-id proofs using the same primary-key reads and zero DO row writes; only a matching missing handle may be cleared, without spending a provider retry. Local setup/storage errors remain pending. Weekly full maintenance refreshes pending pointers from its existing canonical snapshot. A manual `--purge-purpose` pass deletes one purpose's never-submitted refusal records (nothing a Worker owns, so only a resubmission could settle them), letting its producer re-plan that work in its current shape; it is a dry run unless `--purge-apply` is set and never runs on the schedule. Payload-free Actions telemetry records producer slot caps and unsettled reservations, per-model judge outstanding room, per-task poll outcomes, audit coverage, missing-handle recovery, and unresolved reads. Start/end snapshots retain UTC-day ingress quotas and DO row-budget gates from the existing lightweight stats response. A recovery-batch rejection the Worker reports as inherent to the record itself (`model_not_in_lane`, `purpose_not_registered`, a route id outside the lane's pool) is retired rather than resubmitted: the record's policy capsule is immutable, so only the producer's next plan — a new recipe under the lane as configured now — can run that work. It is counted apart from submission failures, which stay red. Ingress counts newly inserted ledger rows since midnight UTC, excluding replays, supersedes, and provider retries; quota estimates use the same normalized reservation map as admission (four write units per job for legacy overrides without an estimate); observation counts are explicitly distinct from unique jobs and fresh admissions. Actions reports highlight three UTC-day job metrics: newly accepted DO jobs, Worker requeues of existing jobs, and completed jobs for runner validation. New job admissions do not increment the requeue counter. Provider completion does not establish client validation or content acceptance. The repair remains the safe one-time full listing: an incomplete repair retains the full-list fallback. Canonical writes and explicit discards serialize through a short-lived R2 coordination lease because B2 has no conditional-delete primitive. The manual `scripts/reconcile_stuck_chapter_agenda.py` command can explicitly request that full canonical listing so exhausted/paused route partitions are visible for cleanup; it classifies synthetic legacy handles separately from unsupported remote handles and retains the latter unless cancellation is confirmed. This is best-effort B2 state with R2 coordination for mutations, not an R2 canonical record. The sweep (`llm-deferred-sweep.yml`) runs hourly (review/58 WP5), started at :52 by the dispatch Worker's `repository_dispatch` trigger with the GitHub schedule at :57 as a fallback that skips itself after a recent dispatched run (review/58 WP6 part B), under a non-cancelling concurrency group, with a 45-minute wall-clock budget: the script's `--run-time-budget-minutes 32` < step timeout 41 < job timeout 45; reaching the budget exits 0 with work left deferred. |
| **LLM dispatch recovery** | V2 enqueue/poll batches preserve per-job outcomes; queued stale work can be batch-cancelled before provider dispatch, while leased work remains fenced to normal completion. Ingress is guarded by a global pessimistic DO-write budget plus purpose-scoped daily budgets/reservations, rather than the former single 5k-job cap; payload-free counters show batch, retry, singleton, and schema-correction traffic. The LLM producer workflows additionally write a payload-free JSONL telemetry stream and GitHub step summary with candidate disposition, fresh admissions/replays, ingress reasons, stage gate reasons, batch timing, and start/end scheduler snapshots; this separates producer throughput from Worker capacity without exposing prompts or results. `/v2/stats` reads purpose usage from the small daily ingress ledger and returns up to 24 hourly queue/throughput points stored in the scheduler singleton; per-lane `pending` is counted from the queued rows through a covering partial index (15 s cache keyed by the queue counter, skipped when the queue is empty), so it is always a number rather than a null a consumer fills from its own table, at a cost bounded by live queue depth; the history is sampled by hourly maintenance, and stats probes add no writes. Completion/failure/retry totals are maintained on existing scheduler writes, avoiding scans of retained job history. A queued job whose own lane no longer declares any of its models is retired hourly (`terminal_reason: retired_lane_model`) so the producer rebuilds it under the lane's current models, a job whose lane still names its model but whose every route refuses it (blocked, cooling or at a daily cap) is failed back to its producer once `ROUTE_STRAND_AFTER_SECONDS` (one week; `terminal_reason: route_stranded`) has passed since the first claim observed the refusal (`jobs.stranded_since`, cleared whenever a claim can route the job again), because queue depth alone must never fail work, and a daily-window 429 arriving just after a provider's reset is read as the previous window's, bounding the retry instead of spending a shared provider pool for the new day. The automatic scheduler snapshot reads bounded singleton and active-bundle state; exact queued depth is maintained in the scheduler row by explicit deltas after a one-time legacy backfill. Historical queue inspection is an authenticated, manual `GET /v2/stats?detail=1` action, never a recurring workflow probe. A provider whose free tier is one account-level daily limit rather than a per-model one (OrcaRouter's 800/day) declares a provider-wide `rpd` in `config/provider_limits.yml`: it compiles into `providers[name].rpd` for the Worker and `provider_rpd` on every Python route, and is one pool shared by all of that provider's routes. The Worker derives the pool's usage by summing today's per-route `rpd_count` (no second counter, so refunds, probe reservations and 429s all move it), gates claim pacing and the capacity ranking on it, reports it as `provider_pools` (and caps each route's `rpd_remaining` by it) in `/v2/dispatch:pause-status`, and treats a daily-window 429 from a pooled provider as the pool being spent, standing every route down until the reset; route `rpd` values remain per-route ceilings that may not exceed the pool, and the Python direct ledger keeps the same pool in `ProviderLedger.requests_day`. Operators and out-of-band probes can pause new claims globally, per provider or per route (`POST /v2/dispatch:pause|resume`, every pause expiring within an hour; a globally paused tick executes no SQL), wait on `GET /v2/dispatch:pause-status` for that selection's in-flight leases and per-route daily quota, and charge their own direct calls to a route's rpm/rpd ledger with `POST /v2/dispatch:reserve` (`citypods/compute/llm_dispatch_pause.py` wraps all three). Record-backed LLM producer lanes load restored append-only archives directly. Topic tags use Worker purpose queue/daily admission limits and durably flush accumulated jobs before each checkpoint; the Worker remains responsible for provider pacing and quota admission. |

A provider `rpm` is one minute allowance shared by all of the provider's routes: the v2 Worker
sums their live RPM windows at claim time (`providerMinuteReadyAt`, margin
`request_start_margin_seconds`), since BeatAPI's limit is per account,
whichever model is asked. A provider with `rpm_counted_from: completion` (the second BeatAPI
account) has its minute counted from the end of its last successful call, not from the start.
Provider-wide RPD pools use one provider ledger across all routes. OpenRouter's free models share
1,000 requests/day after the qualifying credit purchase; OrcaRouter shares 800/day. The Perplexity
decisions route retains the `openrouter` provider identity and overrides its API Gateway endpoint,
so it shares the same pool.


> **Transcript update:** Computed provider alignment now uses WhisperX rather than stable-ts. Provider
> source wording is cleaned and source-time markers are remapped to served time, with a 90% raw
> word-coverage gate before interpolation. `PROVIDER_ALIGN_PIPELINE_VERSION=5` reprocesses every
> computed provider alignment gradually; full-ASR artifacts remain separate and unchanged.
| **Feeds / site** | `feeds.py`, `render.py`, `site.py`, `templates/*.j2`, `artwork.py` (cover art), `city_logos.py` (reviewed logo discovery, proposals, overrides, manifest), `logo_review_issues.py` (logo review sub-issue rendering, B2 upload, publishing, checked-box approval). |
| **Static search** | `search.py` builds deterministic per-source JSON shards from durable records and content-addressed transcript/agenda/backup/minutes sidecars; unchanged source hashes skip sidecar reads, retired shards are pruned, and every available transcript is indexed. Chapter entries carry stable IDs and topic tags; timed transcript segments carry their chapter ID, enabling future topic-scoped quote/highlight results while episode tags remain the fast facet. The manifest carries exact transcripted/retained-meeting counts per shard and body; `templates/search.html.j2` aggregates them only into user-facing whole-catalog/city/body coverage, supports city/body/topic/date/availability filters, deduplicates cross-source UIDs, and links playable results to stable meeting pages with transcript/chapter timestamps. **Joint-participant ledger (#2018, review/63 step 1, inert):** `joint_participants.py` validates and loads append-only `config/joint-participants/<source_key>.jsonl` rows (proven/unproven participants, allow-listed evidence, `seq`/`supersedes`). Step 2: `build_search_index` reads each source's ledger (a malformed one holds the build), adds `participants` (`body_id`, `label`, proven only, sorted) and `official_label` (= `body`) to documents that have a proven row, and folds participant labels into the manifest `bodies`/`body_coverage` (one count per UID per facet value); search schema 4, cache 5; ledger rows feed the per-record/shard hashes. Participants are filter-only, not in `SEARCH_FIELDS`. Step 4: the existing search page's body filter matches a document's own label OR a proven participant label (`docMatchesBody`, additive per D5), and results already deduplicate by UID. Step 5: result cards add a text "Participating bodies: …" line (keeping the official label) when a document has proven participants; the existing `aria-live` result count announces filtered counts. |
| **Orchestration** | `run.py` — `SourcePipeline`, `build()`, the **global two-pass enrich queue** (`_run_enrich_global_queue`: newest-everywhere-first on-runner audio + decoupled transcript), conditional source refresh/dirty UID planning (GH#1014), pre-dispatch duration normalization (bounded hosted-audio probe, missing-duration warning telemetry, no timeline/source fallback writes; only for a lane whose stages actually include `TranscriptStage`, so audio-independent lanes like `tag`/`diarize` skip it entirely), run history, graceful yield (the `tag` lane gets its own `tag_run_time_budget_minutes` wall-clock window, sized inside its workflow's own job `timeout-minutes` rather than the general 4h-cron `run_time_budget_minutes`; candidate pre-filtering skips untouched episodes so the queue only schedules active work, while preserving full retained episode sets for append-only records persistence), resource-guard wiring. `resources.py` — process resource snapshots + memory/load admission guard for expensive native work. `cli.py` — `build / render / enrich / report / doctor / bodies / asr-bench / rebuild-audio / admin`. |
| **State** | `state.py` (build fingerprint), `discovery/refresh.py` (validator/content-digest and per-episode input-fingerprint ledger), `statesync.py` (bucket↔local; bucket is truth; `pull_state` restores the ~thousands-of-objects snapshot through a bounded thread pool so the latency-bound per-file GETs overlap — a serial restore otherwise dominated the short `tag`-lane job budget), `storage/{base,local,s3}.py` (`S3CompatibleStorage` b2/r2 presets + local). `llm_evaluation.py` stores feature-independent review decisions, sparse exact calibration rows, decision-class metrics, trend snapshots, and policy inputs in one durable JSON state object; a policy change re-projects stored candidates without re-calling the vendor. Merge pushes do not update the manifest, so `pull_state` checks cached copies of the files they write against each bucket object's modification time and size (`statesync._UNINDEXED_PREFIXES`, `.remote-stamps`). |
| **Tag admission** | `tags.py` — `apply_admission`/`visible_candidates`/`candidate_id`. Until the judge stack graduates (review/53 PR8) an LLM tag candidate is a hidden shadow and a deterministic rule tag is shown; historical rows are never displayed. The R5 calibration matrix and pre-labeler overlay were retired in review/53 PR11b; their last state is archived under `state/archive/`, and `TAG_ADMISSION_POLICY` freezes the fingerprint they produced so no episode is re-opened. |
| **Speaker diarization + naming (R7)** | `diarize.py` — CPU-only **sherpa-onnx** (pyannote-segmentation-3.0 for VAD/segmentation + a swappable, threshold-calibrated ONNX embedding model, default **NeMo TitaNet-Small**); superseded pyannote-audio on 2026-09-06 at matched measured accuracy and ~8–13× its CPU speed, which removed the ~2h40m single-meeting ceiling that the 6h Actions limit imposed. No Hugging Face auth and no GPU: throughput comes from many single-threaded worker processes (measured N×1 beats every other split on three runner CPUs), admitted best-fit-decreasing against a wall-clock start cutoff, an in-flight backstop, and a **predicted-peak-RSS** reservation (~350MB + ~950MB per audio-hour) so a runner is never OOM-killed. **The clustering threshold is 0.9** (tuned on human labels, [review/76 §3.1](review/76-diarization-sidecar-and-recut.md)). While `speakers.stage_compute_enabled` is false (production), this stage computes nothing: it publishes the engine artifacts the `gcp-tpu` worker stored and defers the rest, because `sherpa-onnx` cannot write the re-cut sidecar. Off the TPU, `diarize.yml` runs the same pull worker on GitHub runners with `diarize_onnx.py`, which runs both ONNX models in onnxruntime and writes the same artifact and sidecar as the TPU ([review/76 §6.4](review/76-diarization-sidecar-and-recut.md)). `speakers.py` owns the signal *producers* — chair-recognition and self-introduction cues over the word sidecar, voice-profile matching, minutes roster ingestion (`agenda_text.parse_roster`, which labels `members`/`staff` sections and excludes `Others/Guests Present:` lines), and `body_membership()`, the recency-decayed standing roster that covers the weeks before a meeting's own minutes publish. `naming.py` owns the *policy*: signals fuse into one candidate per (cluster, name); established **members** may publish once their configured ruling threshold is met and the signal combination is trusted, while new members remain human-review gated; **staff** publish once their signal *combination* reaches ≥20 verdicts at ≥95% agreement, everyone else is never named. Precision is tracked per combination, pooled globally with a per-city divergence guardrail, **derived** from the append-only review ledger rather than stored, and fail-closed at cold start. Untimed signals (roster, membership) can never name anyone in any combination. Diarization is content-addressed by audio/transcript/recipe, so minutes and voice profiles never re-diarize; `speaker_identity` is always-revisit and skips per-episode I/O via a projection fingerprint over its own naming inputs. **Enabling switches** (`config/site_config.yml` → `speakers:`): `enabled` plus a non-empty `pilot_bodies` allowlist — an empty allowlist is deliberately *not* "all", and each row needs `city`, `body`/`body_prefixes`, and an explicit `capture_context` (changing it invalidates that cell's calibration). Then `model`/`embedding_model` (recipe keys, not HF repo ids), `workers` (blank/0 = one per vCPU), `memory_budget_mb` (0 disables the reservation), `minimum_match_score`, `weekly_review_limit`, optional `naming.min_verdicts`/`naming.min_precision`, and the `runtime_state_path` ledger. **Speaker data is private** (`speaker_store.py`, the only reader and writer): per-turn voiceprints are one compact object per meeting (`speakers/meetings/<uid>.npz`), so work on a meeting loads only that meeting; voice profiles and the review ledger are `speakers/registry.json.gz` and `speakers/evaluation.json.gz`, all in the private B2 bucket. `statesync` refuses to move the retired `state/r7_speaker_*.json` files, speaker lanes need the `B2_PRIVATE_*` secrets and never fall back to the public bucket, and they stop until `scripts/migrate_speaker_store.py --apply` (`migrate-speaker-store.yml`) has copied the old data. The two wall-clock tiers live under `defaults:` instead — `diarize_start_cutoff_minutes` (285) bounds what may *begin* and `diarize_backstop_minutes` (320) bounds an in-flight item, and they must stay ordered below the workflow's own `timeout-minutes` (330); `tests/test_workflows.py` pins that ordering so it cannot drift silently. Driven by `.github/workflows/r7-diarization.yml` (`--lane diarize`, then `--lane speaker-identity`); `speaker-calibration-review.yml` packages the weekly review issues. Design: [review/31](review/31-speaker-diarization-attendee-extraction.md). |
| **Video slides (review/61, GH#2707)** | `slides.py` (pure: ffmpeg command builders, `freezedetect` parser, edge trim, Pillow luma/edge/dHash checks, recurrence + duplicate selection, 1280×720 JPEG recipe, served-clock mapping, chapters merge) + `stages.SlidesStage` in the opt-in `slides` lane (`enrich --lane slides`, `.github/workflows/slides.yml` every 4 h). One keyframe-only 320 px gray ffmpeg read per source finds static spans ≥ 15 s; one PNG per span is captured, filtered and stored content-addressed at B2 `slides/<uid>/<sha256[:24]>.jpg` (never R2). `Episode.slides` is a lane-owned artifact block holding **source** times only; `feeds.chapters_json` maps them onto the served clock at render (`episode_served_slides`, same rules as `episode_served_chapters`) and merges them as `img` on a matching agenda chapter or as `"toc": false` entries plus image-less resets. Feed-only: `feed_content_hash` includes the block, `audio_spec_hash` and the M4A chapter atoms never see it. **On by default**; a feed opts out with `slides: {enabled: false}` in `config/feeds/*.yml`, and site `slides.enabled: false` is the kill switch. Per-run caps (`max_episodes_per_run`, `max_video_gb_per_run`) bound streamed video; remote reads pass the SSRF gate and an ffmpeg protocol whitelist without `file`. `referenced_audio_keys` keeps live slide keys and `gc_audio` manages `slides/*.jpg`. When the audio lane defers `art-unavailable` because a ready block's stored JPEG is missing, it records an `art_unavailable` marker on the MP3 record keyed to the slides block token; the slides lane prioritizes that episode, re-runs detection and re-uploads the missing content-addressed JPEGs, allowing the audio lane to retag the MP3 and clear the marker. |
| **Moments packet split** (GH#3223; GH#3272 stores the whole-meeting `episode_summary` as `Episode.moment_episode_summary` and bumps `MOMENTS_PIPELINE_VERSION` to "3", re-extracting episodes gradually, [review/68](review/68-moments-split-packet-design.md)) | Enabled for oversize packets (`CITYPODS_MOMENTS_SPLIT=1` in `.github/workflows/moments.yml`; `CITYPODS_MOMENTS_FIT_SMALLEST` stays off). `MomentsStage` splits only packets the unsplit path holds or the Worker refuses: after the fit test confirms split, `_moments_split_path` cancels and discards a pending unsplit v2 job before queuing parts (waits if cancellation is not confirmed; legacy unsubmitted capsules replan; fitting packets stay on the unsplit job), then `moments_split.plan_moment_windows` packs whole chapters into windows under a part budget from the measured lane caps, with a small overlap so a quotable moment at a cut sits fully inside one part; each part is an ordinary `r6-moments` job with a per-part split recipe, and a live structural refusal re-splits one level deeper (section 9). The code merge unions summary points (fully-containing part wins), dedupes decisions by chapter + matched transcript region, and dedupes pull quotes by transcript-match identity; two extra model calls then write the final `episode_summary` and rank all quotes globally (per-part scores are never compared across calls; an invalid ranking fails the merge, no silent fallback). Contracts register locally in `moments_split.ensure_merge_contracts`, so no Worker change was needed. The split itself adds no version bump; GH#3272's bump of `MOMENTS_PIPELINE_VERSION` to "3" re-extracts unsplit and split episodes gradually and stores the whole-meeting `episode_summary` (hard limit 3,000, asked 1,200; chapter points hard 1,200, asked 400; decisions cap 500). Offline mechanical scoring (coverage, validity, seam loss, dedupe) lives in `citypods/moments_split_scorer.py` + `evals/moments-split/eval_moments_split.py` with gold sets, CLI scripts, and validation results under `evals/moments-split/`; the round log is in `evals/moments-split/README.md`. Monitor tracker #3223 and roll back by removing the env var if quality regresses. |
| **Meeting resource links** (GH#2250, [review/64](review/64-meeting-resource-links.md)) | Default-off (`resource_links.enabled: false`), deterministic Tier 0 only, no LLM. `resource_links.py` finds statute/code cites and numbered instruments in the transcript, grounds each by verbatim quote (`moments.transcript_region`), screens commenter-privacy patterns, and resolves them with a closed resolver table (Texas statutes, config-only municipal code, the episode's own agenda attachments; Open Meetings §551.071–.089 denylisted); the model never emits URLs. `resource_verify.verify()` re-validates every redirect hop (`validate_source_url`), requires a final 200 with the cited section present (soft-404 rejection) and treats network errors as deferred. The flag-gated shadow `ResourcesStage` (moments lane) writes a content-addressed ledger sidecar `resources/<recipe>.json` (in the GC live set) and the ≤8 admitted rows into the `resources` record block (`resource_links_verified`, omitted when empty). `feeds.episode_resource_mentions_html` and the permalink block render them under their own "Referenced in this meeting (AI-extracted…)" heading, never in `ep.links`/`official_links`; feed and page hashes include the rows only while the flag is on, so output is byte-identical when off or empty. Scored offline by `scripts/eval_resource_links.py` (`evals/resource-links/`, gold pending human labels). |
| **Ops / QA** | `ops/backlog_trend.py` (GH#1968, review/50 PR1) reads scoped append-only `run_events/` for six LLM verbs: latest completed daily backlog, summed daily throughput, OLS trend/deadband, drain time and ingress-versus-route recommendations. It separates blocked/policy-held/errored work, reports unknown tokens, and writes optional JSON/Markdown reports without changing durable state; `.github/workflows/backlog-trend.yml` (GH#1969, review/50 PR2) runs daily at 00:20 UTC or manually with read-only repository permissions and only the nine storage secrets. It publishes the six-verb Markdown summary and a 30-day JSON artifact, reporting unclassified defer tokens without failing the schedule; the reader downloads listed event keys directly with up to eight concurrent reads, independently of the snapshot manifest. Live nine-secret reader validation passed for all six verbs; first live Actions acceptance passed on 2026-10-04 ([run 37179726987](https://github.com/BashfulBits/city-meeting-podcasts/actions/runs/37179726987)). Registry purposes and new LLM stage snapshots are discovered automatically; retired or unmeasured rows remain diagnostic, and unknown tokens suppress capacity recommendations. New purpose snapshots are generated by the registration-bound producer layer (review/52); legacy shared-stage events still use explicit defer-token attribution. `audit.py` (+ `scripts/audit_feeds.py`) feed-health (`stale_hints.py` links a stale or soon-stale feed to unmatched provider rows that resemble it: noted on the `stale` finding, resurfaced in `unexpected-body` past archive suppression, and passed to the remedy classifier as `stale_hint` evidence); `contracts.py` endpoint contracts; `report.py` + `projection.py` cost/throughput + `/admin/status` (including provider-transcript rollout slices for fetch, align, diarize, confidence, rollback history, recovery guidance, and the H15 transcript-quality trust/calibration panel, and an LLM lane table from `ops/lane_funnel.py`: one row per configured lane, classed per review/58 section 4 from the latest producer `llm_work` run event (`queue` split, `admission`, `packets`, run-local first-seen times, plus an "observed since" lower bound from consecutive runs that still held work). It reads only run history already loaded for the page; producers do not poll, so waiting-at-Worker versus completed-not-collected and the dispatcher-side slot productivity and failed-attempt share read "not measured" rather than guessing); `validate.py` feed validation. H4's lifecycle foundation implements committed `active` / `paused` / `dormant` / `retired` decisions, including finite pause rechecks, dormant-resumption detection, and archive-preserving retired rendering without provider polling. Stale and dormant-resumed findings reconcile into batch issues with one checklist line per feed (`citypods/stale_batch.py`, 40 per issue): hidden evidence including whether the current provider fetch responded, human-note-preserving updates, safe recovery or committed-lifecycle ticking, links to earlier reports, and rollover to a new issue. An unreachable or hard-empty active-feed audit is inconclusive and cannot masquerade as recovery. `commands.yml` + `scripts/stale_commands.py` accept `/stale pause|dormant|retire <feeds|all>` (and `activate` for dormant-resumed lines) on a batch issue, recreate the feed-YAML edits from fresh `main`, validate the catalog, and open or update one review PR for the named feeds; activation removes the dormant block so omitted lifecycle returns to `active`. Both this workflow and the R12 issue-command flow use the shared `github_permissions` policy with GitHub's repository-permission endpoint and require write, maintain, or admin access rather than trusting comment association alone. Comment text never enters executable shell syntax, the automation never pushes to `main`, and only the merged YAML decision resolves the line ([review/37](review/37-stale-feed-lifecycle-and-provider-migration.md), layout in [review/74](review/74-feed-health-design-and-update-log.md) §4.2). `report._classify_record` assigns each episode one **mutually-exclusive state** — `served` / `stale` (hosted; `stale` = the current recipe would re-encode it, computed by recomputing `audio_spec_hash` per record; a `legacy`/`None` spec hash counts as `served` only under the default profile, but classifies `stale` when a loudness or processing profile override is set) / `linked_video` (direct MP4, config says don't host) / `deferred` / `dead` / `transient_error` (in #120 backoff) / `pending` — which drives the dashboard taxonomy, `gb_exact` (false when any hosted record predates `audio.bytes`), and the archive-cap cost slider (#124). `asr_repair.py` + `ops/asr_audit.py` + the manual `asr-audit.yml` (review/67 §5.13) scan stored ASR transcripts for batched-decode loops and invented fragments, whichever worker produced them, flag low-confidence (unintelligible) stretches from stored word probabilities without changing them (GH#3215, review/67 §5.14; threshold in `config/asr_low_confidence.yml`, calibrated by `low_confidence_review.py` + the weekly `asr-low-confidence-review.yml` issue and its `/apply`, which opens a threshold PR only when the hide/keep labels are confident), and repair a looped span by sequential re-decode into a new content-addressed `{uid}-asr-{recipe}-fix{digest}` object pair the record is repointed at (append-only; no pipeline-version bump, so nothing is re-queued); scheduled every six hours (manual dispatch is a dry run unless asked), writes only from `main`; each audited transcript is marked in `state/asr_audit_ledger.json` by episode, transcript key and `REPAIR_VERSION`, so later runs read only new, replaced or not-yet-audited transcripts. On demand, `availability-report.yml` runs `scripts/availability_report.py`, a read-only history of available, unavailable and no-video meetings per city with a dated CSV (`availability_report.py`). |
| **Manual recovery** | `scripts/normalize_durations.py` + `.github/workflows/duration-normalize.yml` — manual dry-run-first catalog repair that probes hosted audio by object key (range reads only), leaves missing served duration unset when no canonical probe is available, uploads JSONL/summary artifacts, and on apply pushes only touched source records through the audio-lane-safe merge path. |

The one-time agenda/chapter recovery workflows were applied and then removed (git history keeps
them). Their null tombstones (`records.RESET_GUARDED_AGENDA_LINK_KEYS`) still stop a scoped merge
from resurrecting cleared values. The chapter workflows and the repair workflow coordinate through
CAS-backed mutexes on R2: `chapter-agenda`
claims `maintenance-leases/chapter-agenda.json` and `chapter-locator` claims
`maintenance-leases/chapter-locator.json` before starting. Their LLM work can overlap, but each
claims the shared `maintenance-leases/chapter-record-write.json` mutex around the complete
re-read/merge/upload commit to B2; the repair tool claims both lane leases as a composite
transaction before mutation. The Actions idle poll remains an operator-friendly wait diagnostic,
not the correctness boundary. A busy record-write lease is a deferral, not a failure: the lane
waits up to 10 minutes, then skips only its record commit (log line plus `record_write:
skipped_lease_busy` on the run event) and exits successfully, and the next run redoes the work;
`MaintenanceLeaseUnavailable` and storage errors still fail the run. The locator workflow's job
(240 min) and step (225 min) timeouts mirror chapter-agenda so the 204-minute stop budget fires
first, leaving room for the state push. The tagger producer runs every two hours. The moments
producer has no per-pass slot budget: it submits what the Worker admits (lane daily write units,
queue cap, reservations, DO row gates), and keeps the meeting-family rollout filter. All six LLM
producers (agenda, locator, tag, moments, judge, deferred sweep) are started by the dispatch Worker's cron
through `repository_dispatch`, with their GitHub `schedule:` kept as a self-skipping fallback
(review/58 WP6 part B; see the dispatch Worker's "Producer trigger" note).

The regular Audio workflow's own `lane=audio` scoped push is deliberately **not** made to claim
either chapter lease for its whole run (unlike chapter-agenda/chapter-locator, it is the
continuous, expensive, wall-clock-bounded production pipeline — fail-closed exclusion there would
mean a rare manual reset could abort hours of in-flight compute, or a reset could starve waiting on
an audio run that never finishes). Instead `records.merge_preserving_foreign`'s
`agenda_link_baseline` closes the same TOCTOU at the data level: `SourcePipeline.fetch_merge`
snapshots each uid's own `RESET_GUARDED_AGENDA_LINK_KEYS` values as pulled at the *start* of the
run, before any stage can touch them, and threads that snapshot through `push_records_merged` to
the audio lane's push only. A push whose local value for one of those keys still equals that
snapshot (`AgendaTextStage`'s reuse fast-path never touched it this run) defers to a `remote` value
that has since diverged — the reset's tombstone landing mid-run — instead of resurrecting the stale
pointer merely because the audio lane "owns" `links`; a run that actually (re)derived the key
(local differs from its own snapshot) always wins, so un-tombstoning on the next normal run still
works. This closes the gap for both reset tools without adding any lock acquisition to the hot
audio path.

Scoped workflow telemetry is append-only under `state/run_events/`. Sibling matrix events sharing
`GITHUB_RUN_ID` + phase + lane form one logical run; status/projection aggregates them only after every
declared shard reports, so a fast partial matrix cannot replace the last complete KPI. Each stage also
persists stable `defer_reasons` counters (`insufficient-budget`, `external-required`,
`timeout-backoff`, `alignment-disabled`, and `dispatched-prior-run`), surfaced beside the deferred
total on `/admin/status`.
| **Security** | `security.py` — SSRF gate (`validate_source_url`), host allowlists, redirect/size caps; `http.py` retry/backoff; ffmpeg protocol whitelist; defusedxml. |

Moments dispatch excludes the retired Kimi route while its historical large-packet recipe identity
retains that model name. This preserves completed artifacts and pending recipe identities; it does
not permit new dispatches to Kimi. Other input or recipe changes retain their normal invalidation.

### Purpose-bound LLM work telemetry (GH#2001, review/52)

`compute/llm_work.py` provides the run-local middle layer for production stages and research jobs.
Every `llm_lanes` entry must declare its telemetry producer, open-string accounting unit, `consumed`
completion rule and `retained_catalog` or `sample` scope. Registry compilation validates the contract.
Production stages extend `LLMProducerStage` and expose a storage-free eligibility census; the runner
requires that hook and runs it against eligible retained episodes before admission/stop gates can
hide work. Research traversals use the same tracker through `@tracked_producer`.

A purpose-bound work handle wraps recursive backend calls or binds prepared batch jobs. Shared
submission entry points reject unbound jobs inside producer scopes, mismatched purposes, foreign
runs and foreign producers before I/O. Existing standalone/manual backend callers stay compatible.
Work identities and recipe-specific job outcomes are deduplicated separately under a lock: several
jobs for one episode still represent one episode of backlog. Producers declare consumption only
after validation and installation; returned responses, cached reuse and rule-only processing do not
increase throughput. Cached batch replay cannot undo successful consumption.

Only aggregates enter the existing append-only `run_events/` channel after local result persistence;
no prompts, unit identities or recipe strings are serialized. Production attaches `llm_work` to the
existing final run event. Research synchronizes one additional aggregate event with its result state.
Coverage stays partial until traversal finishes, and producer exceptions keep it partial. Complete
catalog snapshots or a full set of disjoint shards feed daily backlog and consumed throughput;
source/city subsets, interrupted observations and research samples cannot establish catalog capacity.
Historical explicit purposes remain readable after retirement. This adds run snapshots, not review/49's
future incremental ledger; eligibility remains producer-owned and requires no custom report mapping.
Model budgets, job recipes, Worker schemas and canonical episode state remain unchanged.

## Key invariants (why it extends cleanly)

- **Provider Protocol + registry** — a new platform is a new adapter, no core change.
- **Stage Protocol + `default_stages()`** — a new per-episode feature is a new stage.
- **Split hashes** — `audio_spec_hash` (bytes) and `feed_content_hash` (RSS) invalidate independently.
- **Content-addressed audio + stable UID** — CDN cache-bust, rollback, and provider-migration safe.
- **Duplicate source views share audio work without changing durable identity** — feeds under one
  configured city entity are co-located on an audio shard; identical stable-uid + recipe candidates
  converge on one CAS object while retaining separate source records. No source-key or pipeline-version
  migration is required (GH#421).
- **Append-only archive** — meetings that drop off a provider feed are never lost (#52).
- **Durable media-availability verdict** — `availability.py` carries a versioned `media_availability`
  projection on the record (available / suspected-or-confirmed empty / missing / invalid / recovered
  + operator override). It rides the audio lane's `SilencePlanner` decode (no extra ffmpeg pass);
  withheld verdicts drop the episode from both feeds (`feeds.enclosure_url`) and from `AudioStage`,
  so an empty/missing source is never published while metadata stages keep flowing to the meeting
  page. A source the publisher removed (404/410, or an HTML error page stored as the file,
  on a repeat attempt with no hosted audio) is `missing`
  rather than an endless `timeline-cache` retry. Confirmation of silence needs two independent
  successful silent fetches — a transport failure never confirms — and re-evaluation (detector version / source fingerprint / detect profile / operator
  override) is decoupled from `AUDIO_PIPELINE_VERSION`, so re-classifying never re-encodes (H16 PR3).
  A **confirmed-dead** verdict (`confirmed_empty`/`missing`/`invalid`) polls on a flat 30-day cadence
  (`records.confirmed_dead_recheck_due`; daily for a `missing`/`invalid` meeting under 14 days old,
  whose video may not be up yet; a failed attempt also restarts that clock, and a recording that
  comes back drops its old failures) rather than the exponential #120 backoff, and the audit
  treats withheld media as terminal for timeline-audio repair — no `rendered-duration-mismatch`
  finding for a quarantined episode. A `timeline-replan` repair flag bypasses the exponential backoff
  for transient/broken-EDL episodes, but the flat confirmed-dead cadence takes precedence (the
  audit-owned integrity block can't be lane-cleared, so a flag never forces an every-run re-decode of
  quarantined media) (GH#795, [`review/20`](review/20-timeline-audio-integrity-repair.md)). Both
  cadences reach the planner through `records.availability_recheck_due`, which re-dirties the
  `timeline` stage-completion marker and bypasses EDL reuse when a recheck is due (`suspected_*`
  one backoff base after `last_check`, so the confirming fetch is independent; confirmed verdicts
  on the flat cadence). Without it the marker hid unchanged episodes and no verdict ever re-ran. The audio lane
  plans from the current provider listing, plus any full-artifact-tier meeting that has left it while
  holding an open audio failure or a `timeline-replan` / `audio-rematerialize` flag
  (`run._delisted_unfinished_episodes`). A stored failure also re-dirties the `audio` stage (and
  `timeline` for planning failures), so a completion marker cannot hide it; backoff alone decides
  when it is tried (GH#2781).
- **Timeline served↔source EDL** — silence-trim/concat/intro/transcripts/clips all reduce to one
  served-vs-source time map (see [`review/08`](review/08-timeline-and-content-transforms.md)).
- **Bucket-as-truth state** — derived artifacts survive Actions cache eviction.
- **Manifest/dirty durable state sync** — `citypods.statesync` publishes a versioned compact
  object manifest, conditionally restores only changed state files, and accepts exact dirty-path
  and tombstone registrations from state writers. Missing, corrupt, or incompatible manifests
  fall back to the existing full list/restore path; CAS-managed coordination keys remain outside
  the manifest.
  The remote manifest's digests for record files are only refreshed by whole-file pushes (the merge
  pushes never update it), so a pull rewrites the local copy with the digests of the bytes it
  downloaded; that local copy is the "changed since this pull" baseline for dirty selection.
- **Fail-soft durable restore** — `pull_state()` retries recognized transient per-object download
  failures, keeps successfully restored objects, and retains the failed object's existing local or
  cache copy for later self-healing instead of aborting the Audio run.
- **Observable exhausted storage reads** — S3-compatible object reads raise a typed
  `StorageReadUnavailable` error after bounded transient retries, preserving the object key and
  original cause. Multi-object recovery reports and skips only unavailable objects; strict callers
  still propagate authentication, configuration, and other non-transient errors. Failed downloads
  use unique per-call staging files, so a concurrent transfer cannot remove another transfer's
  partial file; deferred index repair leaves migration incomplete when any canonical read fails.
- **Wall-clock budget + graceful yield** — heavy work runs until a time window closes or a newer run
  queues; cheap idempotent bookkeeping always finishes (see `stages.py` "stop convention").
- **Graceful SIGTERM + mid-run checkpoint** — the CLI entry installs a SIGTERM handler
  (`install_signal_handlers`) that latches a process-wide interrupt the `StopSignal` predicate ORs
  in, so a GitHub cancel / lost-comms kill converts into the same graceful-stop path as a wall-clock
  yield: in-flight workers defer, then the run still persists records and writes its `run_history`
  entry instead of dying mid-queue. The global enrich queue persists every source once the **audio
  pass** drains (before the decoupled transcript pass) and again at the end, so the unpersisted
  window is one pass, not the whole run; the repeat persist is idempotent (append-only
  `merge_records`). An interrupted run is tagged `interrupted`/`outcome:"interrupted"` in
  `run_history.jsonl` and exits `143` (128+SIGTERM) so a cut-short run isn't mistaken for a clean
  success — a normal wall-clock/supersession yield is **not** an interrupt and still exits `0`.
- **Resource admission for expensive native work** — ffmpeg/ASR starts can wait for memory/load
  headroom; internal ASR workers have a 285m start cutoff and 350m backstop, and use the shared
  `state/compute_budget.json` runtime-estimate ledger to decide whether a new claim can still finish
  before the backstop before starting local transcription. That estimator is a time model, not a
  peak-memory model: a separate configurable local-only duration ceiling prevents multi-hour
  faster-whisper input from overflowing onto the GitHub runner after external dispatch declines.
  Internal workers also prefer shorter known-duration recordings for this reason. A timeout or
  supersession stops the killable local inference subprocess and abandons the claim back to the
  queue; the timed-out episode (not a merely-superseded one) records durable timeout backoff
  instead of becoming a terminal failure, and every worker's admission check refuses to re-claim
  it until that backoff window lapses.
- **Hosted-audio fetch reliability and cross-process decode-error quarantine** — `_download_audio_file`
  (`citypods/stages.py`, shared by `TranscriptStage` and `external_worker.py`) retries a
  `ChunkedEncodingError`/`ConnectionError` mid-stream (a transient storage/CDN connection drop while
  reading the hosted M4A) up to 4 attempts with exponential backoff (2s/4s/8s), re-downloading the
  whole file each attempt, and is capped at 1 GiB of streamed bytes per attempt (hosted audio is our
  own ≤96 kbps mono AAC encode, so a legitimate file is well under that) to bound disk use if a
  response is malformed or hangs open. Separately, `_is_deterministic_media_decode_error`
  (`external_worker.py`) quarantines a recording whose audio a decoder can never parse
  (`IndexError("tuple index out of range")`, `DecoderNotFoundError`, `InvalidDataError`,
  `StreamNotFoundError`) instead of leaving it to fail and re-fail every run. The killable local
  inference subprocess (`ProcessLocalBackend.run_inference`, `compute/local_process.py`) can't
  propagate the worker's original exception object across the process boundary, so it re-raises a
  `LocalInferenceWorkerError` carrying the worker exception's original name/message as attributes;
  the classifier unwraps that wrapper instead of inspecting its own `RuntimeError` type, so the
  quarantine also covers decode failures on the GitHub-internal ASR path, not just Modal/Beam.
  Audio encodes are admitted by a
  **memory reservation** (`MemoryReservation`): production `podcast-speech-v2` encodes reserve a fixed
  768 MiB because both passes are streaming and the lossless intermediate lives on disk, so even an
  all-day meeting has bounded RSS. Monotonic silence timelines use one streaming selector with
  one-sample frames only around cut boundaries, avoiding the old parallel-`atrim` buffering while
  preserving the 48 kHz sample count. The first pass reads provider media once and writes/measures a
  leveled mono FLAC; the second reads that local file and applies measured linear loudnorm or the
  bounded peak limiter + AAC. Fetch, measure, and finalization are admitted separately under the same
  native-process ceiling so provider slots and CPUs can remain occupied without exceeding
  `native_audio_max_active`. The old duration-scaled 64 MiB/min, 12,000 MiB max/unknown model remains
  only for the disabled legacy dynamic-loudnorm path. The mid-flight kill floor
  (`audio_ffmpeg_memory_floor_mb`) stays as the backstop. `TimelineStage`'s `SilencePlanner` runs
  before `AudioStage` and shells out to ffmpeg `silencedetect`, so its pass is admitted through the
  same `NativeWorkGate` (`kind="audio"`) and pinned to the same `-threads` count as `CommandFfmpeg`'s
  encodes — otherwise an unthreaded, ungated silencedetect call defaults to "all cores" and can
  oversubscribe the box alongside (or ahead of) the gated encodes it's meant to share CPU with.
- **Backlog prioritization + async-ready dispatch** — the enrich phase orders work
  *newest-everywhere-first* across all sources by a configurable `backlog_priority` policy; audio
  re-hosting runs on the runner while transcribe/diarize are modeled as **dispatch-not-await** work
  reconciled from the manifest across runs, so moving that compute to an external backend is an adapter
  swap (no change to the audio queue or feed rendering). See [`review/12` §H5](review/12-hardening-and-efficiency.md).

## Hosting & CI/CD

- **Workflow failure signal** → `workflow-health.yml` runs daily and reads the Actions API
  through `scripts/workflow_health.py`, reporting only runs that executed and failed -- grouped
  by (workflow, branch) -- in one rolling `Workflow health` issue that closes
  itself when the window is clean. Failures on merged/closed PR branches are counted but
  excluded; rows with a later success on the same branch are marked `recovered`; and runs past
  the job-lookup cap are marked unchecked, not shown as a dash. `skipped`, `cancelled` and
  `neutral` runs are counted and named but never filed: they outnumber real failures by roughly
  30:1 here, and GitHub has no setting to hide them from the run list. `startup_failure` is
  reported separately because it
  has no jobs and no log. A cancelled run (outside pull requests) whose job hit
  `timeout-minutes` is re-labelled `timed_out` from its annotation and filed. Operator
  commands distinguish a designed deferral (exit 78, sysexits
  `EX_CONFIG`) from an unexpected failure (exit 1), and the heavy lanes treat a bare SIGTERM
  (exit 143) as a runner reclaim rather than a failed shard. The ASR worker exits nonzero only
  when nothing completed or more than one attempted recording in four failed; fewer is a warning.
- **Blocked security upgrades** → `blocked-upgrades.yml` runs weekly
  (`scripts/check_blocked_upgrades.py`) and opens one issue per upgrade when the pin blocking it
  (WhisperX's `torch` and `huggingface-hub` bounds, review/22) is lifted. Blocked is a pass.
- **Static site** → Jinja2 templates render to `docs/`; Jekyll disabled (`docs/.nojekyll`); served by
  GitHub Pages at the configured custom domain.
- **Object storage** → Backblaze B2 (S3 API) fronted by a Cloudflare Worker/CDN (free egress) for
  audio + transcripts + slide images (`slides/`, review/61) + durable state. The coordination control-plane (budget/work/provider leases)
  routes to Cloudflare R2 for compare-and-swap (`RoutingStorage`, `COORDINATION_PREFIXES`).
  **Lifecycle backstops** (as-code, `scripts/apply_bucket_lifecycle.py`, GH#496): R2 expires the
  validator's scratch prefixes `work-leases/__validate__/` + `provider-leases/validate-` after **1 day**
  (so a crashed runner's un-run cleanup can't leak scratch); B2 keeps deleted/overwritten object
  **versions for `defaults.b2_retention_days` (default 30d)** before purge — the recoverable-delete
  window the resurrection watchdog relies on. **Invariant — R2 holds only ephemeral/derivable objects:**
  R2 has no soft-delete and is aggressively expired, and its keys are excluded from the B2 state backup,
  so a canonical record there would be unrecoverable; `routing.py` enforces this (`_EPHEMERAL_R2_PREFIXES`
  + an import-time/test guard fails if a coordination prefix isn't declared ephemeral).
- **LLM inference** → `citypods/compute/llm.py` is the LiteLLM-backed adapter for the reserved
  `summarize`, `tag`, and `soundbite-select` verbs. Direct calls use LiteLLM's provider translation;
  rate-limited calls enqueue the same OpenAI-shaped payload through `workers/llm-dispatch-v2` and
  reconcile its completed response into the normal `JobResult` shape. Provider API keys remain in
  environment/secret storage and are never persisted in catalog records or logs. **Structured output
  is shaped per route** (review/48 R10). Each route resolves one of four methods at compile time —
  `json_schema`, `json_schema_relaxed` (size/range keywords stripped; Gemini), `json_object` (schema in
  the prompt) or `prompt_only` (no `response_format`; schema in the prompt) — from its own verified
  `structured_output_method`, else a method verified for the same model elsewhere, else its
  provider's. A queued v2 job stores only `structured_output: {name, schema}`; the v2 Worker
  (`workers/llm-dispatch-v2/src/structured_output.js`) shapes it for the route it dispatches to, and
  fails a 200 whose content is empty or not JSON as `structured_output_empty`/`_invalid` (retried
  on another route, the route cooled down, counted in `route_failures`). Direct calls shape the same
  way (`citypods/compute/structured_shaping.py`) and validate locally with one corrective retry;
  both implementations are asserted against `tests/fixtures/structured_output_shaping.json`. **Output budgets and reasoning are also decided per route.** `max_tokens` only truncates, it
  never shortens an answer, so a job marked `max_tokens_mode: "route_max"` (agenda, locator, moments,
  tagger) is sent the chosen route's own output limit, bounded by the input room of the messages
  actually sent (in the route's tokenizer units) and capped at 65,536; the job's `max_tokens` is only the scheduling reservation. A lane may set a reasoning level
  per model (`llm_lanes[...].reasoning`), which the route expresses through `reasoning_controls`
  (e.g. NVIDIA DeepSeek v4.1's thinking switch); models without an entry keep their provider
  default. A reply that stops at its output limit (`finish_reason: length`) is never stored: it is
  `output_budget_exhausted`, counted, and uses up that route's turn without cooling the route. The daily `llm-reports.yml`
  turns those counts, empty/invalid JSON, own-rate 429s and oversized inputs -- plus `usage_today`
  (per lane/route output percentiles, reservation, slow calls, from the per-day `attempt_usage`
  cells each completion folds its calls into; reservation findings only on routes with a `tpm`/`tpd`
  quota) -- into one rolling issue that names the lane and the config key to change.
- **Rate-limited LLM dispatch** → `workers/llm-dispatch-v2` is a separate Cloudflare Worker whose
  SQLite Durable Object coordinator holds the queue, the per-route/per-account pacing ledger and the
  lease state ([`review/44`](review/44-bounded-bundled-llm-dispatch.md)). Per-model candidate
  selection reads the oldest head and at most one bounded extension while allowance remains.
  Its six-job per-model allowance matches the six-job bundle cap (the Free plan's six
  simultaneous outbound connections), so a single healthy model can fill the bundle, subject to
  `MAX_JOBS_PER_ROUTE_PER_BUNDLE` (1), which counts each route (e.g. AI Studio primary and
  secondary) separately.
  A route with `max_jobs_per_bundle` in `config/provider_limits.yml` (1-6; the four Flash Lite
  routes use 3, OrcaRouter GLM 2) takes that many instead, and runs them concurrently, one lane
  per job, at the coordinator's planned spacing. Its lanes share one 429 retry barrier.
  A bundle may span six route lanes, Cloudflare's six-connection limit per invocation; the
  same-invocation cleanup waits for the first lane to settle (and deletes sequentially) so it
  never opens a seventh.
  Advancing keyset frontiers checkpoint in existing claim diagnostics and resume after eviction;
  idle-write coalescing can lose up to ten minutes of uncheckpointed progress. Exact route quota
  checks still decide admission, and diagnostic timestamps distinguish retained empty snapshots
  from current claims. Producers enqueue through
  its authenticated OpenAI-shaped **asynchronous** API (`LLM_MODE=dispatch` or a `queue_only` lane
  policy) and reconcile completed results into the normal `JobResult` shape. Routes, provider
  configs and multiple accounts of one provider (e.g. `GEMINI_API_KEY`/`GEMINI_API_KEY_SECONDARY`)
  compile from `config/provider_limits.yml` into `dispatch_limits.json`, each account a separate
  `route_id` with its own ledger entry. `LLM_MODE=direct` is the synchronous GH Actions path;
  direct LiteLLM calls default to a 720 s `timeout` (`LLMBackendConfig.direct_timeout_seconds`, the
  Worker's `MAX_RESPONSE_SECONDS`) unless the job sets its own. Callers that must finish in the
  same run (city discovery, audit remedies) queue on the one `interactive-classify` lane at
  priority 0 and wait for the result (about a minute: the Worker claims jobs on a one-minute cron;
  #2249, `citypods/compute/interactive.py`), so the Worker's ledger sees their quota. They used
  to set `require_direct` (review/41 §incident), which spent quota the ledger could not see. The original R2-queue Worker (`workers/llm-dispatch-proxy`, review/41/review/43) was
  retired in 2026-09 and removed along with its queue maintenance scripts; handles it issued
  reconcile as terminal failures. `scripts/compile_llm_limits.py`'s default invocation is a pure,
  network-free YAML→JSON compile; a provider's live model/pricing discovery endpoint (OpenRouter
  today) is fetched only via an explicit, maintainer-run `--discover` flag, never in CI. The queue and
  ledger are ephemeral/derivable and are not part of the B2-backed catalog records or the Python
  `RoutingStorage` control-plane prefixes.

  **Input-size rejections** (`route_input_limit`: a provider's "input too long" answer, or one request
  larger than the whole minute quota, classified from "Limit L, Requested R" with no "Used"): the job
  records the rejecting route in `jobs.size_excluded_routes` and `routesEligibleFor` skips that route
  for that job only, so it requeues straight onto another eligible route. It spends no
  transient (5xx) retry and the route is *not* stood down for other jobs (that used to strand the
  small packets behind one large one). See review/55.

  **A job fails only when no eligible route is left** (review/78 §4.1). A route's turn is used by one
  size refusal, output cut-off, content-policy refusal, request defect or invalid reply, by two
  response timeouts (the second only after every other route has had a first try), or by three server
  errors (`jobs.route_turns`). Capacity, rate limit, gateway limit, payment and a withdrawn route
  never use a turn: the job waits, however long. A lane's backups join after
  `backup_after_attempts` failed calls, or at once when every primary route is down (health ladder
  rung 3 or higher, none paused), with the lane's current backup list. Learned ceilings only steer: a job they block on
  every route is tried anyway, and only configured limits make it `unadmissible`. A job that runs out
  of turns over size, timeouts or invalid replies fails as `split_required`. A lane that can still
  make that packet smaller never sends it again unchanged, and does the same after a content-policy
  refusal, which one item's words can cause for the whole packet: tags, moments, the chapter locator and
  the judges split it (review/78 §8.3); chapter titles and the audit remedy do not yet.

  **Google Gemma TPM recovery** (review/56): a packet restricted to one Gemma 4 model with no
  backup models records actual Google `own_tpm` refusals separately in
  `jobs.quota_excluded_routes`. Each refusing project is skipped for that packet, leaving the
  ordinary transient retry allowance available for other routes of the same model. Existing
  route cooldowns and quota charges remain in force. A busy, paused, or daily-exhausted overflow
  route leaves the packet queued; no policy pins, paid-route permissions, or capacity limits are
  widened. Exhausting the configured eligible routes returns `quota_recovery_exhausted`, rather
  than falsely claiming proven oversize. The nullable column is added without rewriting queued
  payloads; superseding a payload clears its exclusions. Already-failed jobs are not revived.
  Ambiguous quota refusals do not update size calibration or learned input ceilings.

  **Large packets on Gemini** (2026-12-27): for any lane, a packet of at least 80% of a Gemini
  route's `tpm` that gets an `own_tpm` refusal joins that job's `quota_excluded_routes`, but only
  while another eligible route remains. Such refusals use no retry and the size rule fires only
  above the full quota, so one 236k-token job had been sent to a 250k route 740 times.

  **Tagger TPM recovery** extends route exclusion to the tagger's declared multi-model policy.
  If every fitting route refuses with `own_tpm`, `tag_quota_recovery_exhausted` leaves the
  producer's failure budget unchanged and fences the original recipe. The tagger may split it
  at most twice into new child recipes; an unsplittable or twice-replanned refusal reports
  `tag-llm-quota-replan-limit` for operator review. A quota refusal is not proof of an input-size
  limit. Provider ceilings, paid-route policy, completed artifacts, and pipeline versions are
  unchanged; existing completed work is not invalidated.

  **Provider response deadlines** use a distinct `provider_response_timeout` failure only after
  the provider request starts and the executor's own abort timer fires. Explicit HTTP 504/524
  server errors use the same timeout accounting. Two recorded deadlines
  on a physical route exclude it for that packet via `jobs.response_timeout_routes`, leaving
  fitting permitted siblings eligible even when their capacity temporarily requires queueing.
  Timeout counts use the existing route cooldown ladder and preserve the 5xx allowance. They retain
  claim
  quota charges because client cancellation does not establish that upstream work consumed none.
  Other transport exceptions and pre-request failures retain their existing terminal behavior.
  Google quota exclusions survive the retry. Counts persist across lease expiry and reset when
  a new payload supersedes the job; no output, reasoning, or response-deadline setting changes.

As of the maintainer's 2026-10-09 reopening decision, OpenRouter's Gemma 4 31B/26B free routes
and NVIDIA's Gemma 4 31B route each had a 20-RPD allowance. On 2026-11-19, OpenRouter's Gemma,
Nemotron and Perplexity free routes moved to one 1,000-RPD pool shared across the account, matching
OpenRouter's published topped-up free-model limit; route-level daily caps were removed. They remain
eligible for ordinary dispatch and scarce-quota health observation; NVIDIA calls share the
provider's concurrency.
On 2026-10-16 NVIDIA's Gemma 4 31B allowance was raised to 800 RPD, and on 2026-10-17 the route got
two of the provider's four slots (`concurrency: 2`, provider `concurrency: 4`, `MAX_ACTIVE_BUNDLES:
5` then; 12 since 2026-11-05), to take the judge sibling packets AI Studio's 14,400-token
minute budget cannot admit.
This is a limited reopening for fresh monitoring, not evidence that the historical failures or
concurrency pressure have cleared. Routine scarce-route checks normally run 28 days apart; the
bounded daily early-failure path can check sooner. Slice 5 context calibration remains separately gated.

Slice 5's quota prerequisite extends authenticated `POST /v2/dispatch:reserve` with
`context_start` and `context_admit`; requests without an operation retain request-only behavior.
The server owns a Monday-UTC weekly allowance and one-hour session, with per-call and per-route
ceilings. Fresh weeks require a run id above retained sessions; expired runs cannot reopen budgets.
Two bounded SQLite tables retain eight weeks and at most 192 attempts. Attempts use clustered
`(week_start, attempt_id)` storage without secondary indexes, so current-week reads avoid history.
Start prunes at most one old week; all mutations are fenced by the optional row budget. Permission
is returned only after atomic token/request ledger and attempt commits. Replays and lost responses
cannot grant another permission, and skipped or failed calls keep their conservative charges.

The weekly client compares this checkout's compiled catalog with the deployed canonical digest
before session start and matches the exact provider/account/physical-model quota scope per route.
Stale deployment/configuration cannot borrow another physical route's allowance.

Context admission requires a drained provider pause, verified physical model/account quota scope,
and current rate/token headroom. Groq and Gemini scope mappings are supported; unknown/shared
mappings defer. Google charges input-only TPM, while other supported routes charge full input plus
requested output. Context-only exploration may stretch measured caps; ordinary job guards remain.
`GET /v2/dispatch:pause-status?context=1` is advisory and read-only. The typed pause client has no
admission retry. The reviewed input pilot enables only `groq_gpt_oss_120b_primary`, at most six weekly
input admissions with 8,192 input/256 output ceilings. Output remains disabled. The weekly
main schedule checks deployed catalog identity and exact quota scope before starting a session.
Output and broader recurring activation remain separately approved gates
(review/48 §8.11).

Manual context canaries use explicit main-only workflow dispatch and perform context measurement
only. Separate clustered manual week/attempt tables enforce 24 calls/2,097,152 input/131,072 output
per UTC week, eight per run and twelve per route weekly. Finished/expired sessions permit newer
runs without resetting charges; old runners and attempt replays cannot spend again. Typed
start/admit/finish operations use the existing reservation handler and read-only pause status.
Manual artifacts authenticate dispatch provenance independently and remain outside scheduled
cap-offer history. Route/dimension and provider quota approval remain mandatory.

Context calibration uses provider-reported token counts for fixture-local prompt correction and
separate input/output success/rejection intervals. Input fixtures check unpredictable sentinels at
three positions; output proof requires counted generation, an ordered sequence and length
termination. Groq supports documented chat input usage; OpenRouter supports chat input and output
usage with declared reasoning inclusion. Every other configured free endpoint explicitly defers
without documented count fixtures; native Gemini and BeatAPI JEV envelopes supply no chat proof.
Unknown shared quota scopes also defer independently of parser support. Ordinary production token
calibration and output forecasts retain their existing behavior.

Context calls share existing reconciliation request/time allowances and require new durable
admission before submission. A short-lived subprocess bounds HTTP collection to 120 seconds and
four MiB, with no retry or redirect; deadline termination retains charged reservations. Scans use
oldest-attempted rotation, 150% unbounded exploration, midpoint refinement to 0.5% or 128 tokens,
and 110% later boundary revalidation. Returned counts beyond reservation stop the route rather than
supplying cap proof. An unfit desired target remains budget-limited rather than becoming a maximum.
Uncertain counts stop the scan; the next week restarts at baseline and needs two fresh weekly
successes for cap proof. Unexpired anchors remain original observations within the bounded history.

Successful scheduled main artifacts authenticate run/workflow/head ancestry and bounded typed
observations. Search retains 16 observations per identity/dimension for 90 days; artifact summaries
and editable issue state cannot renew expired proof. Numeric cap/rate changes preserve measurement
identity; gateway, physical model, basis and fixture changes invalidate it. Two compatible weekly
successes can offer exact `/apply` choices for existing free-route input/output scalars only.
The writer reauthenticates history on fresh main, defers selected input/output pairs that would
exceed the final retained total window, preserves full production output/total-window
guards, and prepares a separate owned context branch. Different reviewed choices wait for the open
proposal. No extra blanket cap margin or automatic context-cap change is introduced. Experiment
budget limits cannot justify reductions to existing larger caps.

### LLM Model Catalog & Decision Matrix

**Which lane uses which model is declared in one place:** `config/site_config.yml`'s `llm_lanes`
block, keyed by the exact `LLMRequestPolicy.purpose` string a call site sends. Each entry carries
that lane's ordered model list *and* its Cloudflare Dispatch v2 ingress write budget, so a lane's
routes and what it may spend cannot describe different things.
[`scripts/compile_llm_lanes.py`](scripts/compile_llm_lanes.py) compiles the block into
`workers/llm-dispatch-v2/src/ingress_reservations.json` (drift-checked at deploy), and
[`citypods/compute/llm_lanes.py`](citypods/compute/llm_lanes.py) reads it on the client. A purpose
with no entry is rejected at ingress rather than drawing on shared headroom, so adding a verb or
task is a deliberate config edit; a sub-purpose does not inherit its prefix's
(`topic-tags:tagger`) budget. **The binding daily limit is the account's Durable Object
row-write budget** (Free plan: 100,000 billed rows/day; every index entry and trigger write is a
billed row), enforced at **runtime against the rows the coordinator actually writes**: every SQL
cursor's `rowsWritten` is persisted atomically inside each writing transaction, including
the singleton accounting write itself. Object hibernation cannot discard the tally.
Startup checks include the quota columns (`tpd_used`, `tpd_updated_at`, `prompt_cap_estimate`,
`input_window_json`). An otherwise-current object adds only its missing quota columns and verifies
readiness before serving RPCs; subsequent activations issue no schema or data writes. Before each
writing transaction, a `LIMIT 0` query prepares against those columns without reading route rows
or writing anything. A missing column/table blocks that instance's RPCs until recreation after
migration, before expired-lease reaping or job/index mutations can repeat and roll back. Transient
preflight read errors remain retryable. Partial quota upgrades resume at the missing columns.
Scheduled catalog early checks use authenticated `/v2/stats?rate_failures=1`: today's three
rate-failure cells per configured route, read by their complete SQLite primary keys. A 128-route
ceiling bounds reads to 384 cells; excessive configuration or unavailable storage defers checks.
This mode performs no job scans or storage writes and rejects combination with manual detailed stats.
`/v2/stats?routes=1` returns the route inventory alone (`routes.total`, `routes.all` with capacity,
`tpd_used` and block state) from the small routes table and a lease-state seek, so its cost does not
grow with retained or queued jobs; callers that need a route's capacity read it, not the detailed
snapshot. `/v2/stats?detail=1` scans every retained and queued job (about 80,000 rows read in
production), so it is metered: a copy younger than `DETAILED_STATS_CACHE_SECONDS` (300) is served
as is, at most `DETAILED_STATS_MAX_PER_UTC_DAY` (24) fresh snapshots are computed a day, and past
that the last copy is returned marked `cached.budget_exhausted` (HTTP 429 when there is none). The
modes are mutually exclusive. On 2026-10-13 an evaluation polling the detailed snapshot before
each request read 4.65 million rows in three hours and exhausted the free tier's 5,000,000 daily
rows, so the Worker refused every call until 00:00 UTC.

The compact queue keeps one ordered list per set of models a job may use, and a model is named by
many sets. Reading a model's next jobs merges those lists, fetching from each only as far as the
merge consumes it. The default `/v2/stats` reuses its per-lane pending breakdown for ten minutes,
because building it reads every queued job; its queued total stays current. The
`do_row_write_budget` log line carries `rows_read`, so a heavy call is visible in a live tail.

An idle Durable Object hibernates within seconds and loses everything in memory, so nothing held
in an instance field survives from one cron tick to the next. Timers and cursors for periodic work
(the retired-lane, down-primary, busy-model, stranding-probe and telemetry-prune passes, and the
`stats` pending breakdown) are stored on the scheduler row (`maintenance_json`,
`stats_pending_json`). Test such state on a freshly constructed instance.

The every-minute claim is the other large reader, so it does not read the queued jobs of a model
whose routes all have no lane, bundle or concurrency slot left this tick; a job that can go
elsewhere is indexed under that model too and is read there. Every ten minutes busy models are
read anyway, so a job waiting for a busy route still ends its stranding timer. Cooling and
out-of-quota routes are always read, because the stranded-job check needs those rows. The sweep that switches backups on
for models whose primary routes are all down runs every five minutes, and every thirty once a
whole pass over their queues has changed nothing, until the set of down models changes. A job that
arrives during the longer wait gets its backups at the next sweep.

`/v2/stats?health=1` is the bounded categorized health view used by the daily
`llm-reports.yml` workflow (`scripts/llm_worker_health.py`). It reuses the same
snapshot, route inventory and today's failure cells: each catalog route is classified as healthy,
backoff (route gone, rate-limit or capacity buffer, account/health/authority pause), exhausted
(daily or provider-pool quota), paused (operator route/provider pause), stood down (`rpd: 0`),
misconfigured (missing credential or catalog route), or half-open (health-ladder probe due);
ledger routes no longer in the catalog are reported as retired. A global pause is reported as its
own finding and does not hide the routes' real categories. The report adds queued jobs by lane
with oldest age and the models each lane's queued jobs can use (from the same partial-index scan
as `pending`, using the job's recorded `queue_models`, plus counts for legacy jobs with no
recorded models and for jobs indexed as unroutable), says whether a healthy route serves each
model in any catalog pool, and adds
the last empty-claim diagnostics, decision-batch queues, active and expired bundles/leases, today's
`route_failures` rows, row-budget and ingress state, unconfigured provider accounts, and
prioritized findings. Every finding carries its evidence and concrete actions (Worker API requests
with bodies and preconditions, waits until a known reset/recovery time, or config/human steps)
plus verification; actions that mutate Worker state say whether they are safe to automate. The
unblock action targets the authenticated `POST /v2/routes:unblock` repair endpoint, which clears a
route's stale cooldown while keeping its health-ladder entry so one half-open probe runs.
Identical actions shared by overlapping findings are collapsed into the first finding that lists
them, with later findings pointing back to it. Generating the report performs no writes and no
retained-history scan. The workflow opens/updates one rolling issue and uploads
`report.md`/`report.json` as an artifact, but it never executes the suggested actions itself, so
a scheduled remediation agent can dry-run and review them first.

A 10,000-row account reserve caps enqueue and optional-write admission at 90,000. Before each claim, the coordinator
reserves 28 rows per active leased job, 8 per active bundle, and worst-case headroom for the next
bundle; it refuses the claim if that projection reaches the 90,000 safe stop. Dispatch can
therefore stop below the configured `DO_ROWS_CLAIM_STOP` maximum (97,000) when outstanding work
needs more drain capacity. In-flight completions and retries remain allowed, and their worst-case
writes are included in the reserve. Structured `do_row_write_budget` Worker logs record the method,
per-RPC billed-row delta, running total, and effective stops. A separate, rate-limited
`do_row_budget_stop` log records the gate that deferred work, remaining headroom, and claim
projection; it is emitted at most once per gate per five minutes per DO instance. External account
writers can spend the 10,000-row reserve. An authenticated operator can raise the current-day
counter with `POST /v2/row-budget:reconcile` using `utc_day`, `minimum_rows_written`,
`observed_through_at` (UTC epoch milliseconds), and `reason`. The floor never decreases the
counter; stale/future observations are rejected and repairs emit `do_row_budget_reconciled`.
Cloudflare's lagged UTC-day aggregate is the source for historical repair; add explicit
headroom for the reporting gap, since short live-tail samples cannot reconstruct a full day.
There is no working daily lease cap
(`MAX_LEASES_PER_UTC_DAY` is a 7,000
backstop), so a cheap day dispatches until the safe projection closes admission. Ingress is bounded
by a shared daily quota (`MAX_JOBS_PER_UTC_DAY` 6,000,
`MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY` 38,400; raised from 4,000 / 25,600 after the
[review/57](review/57-llm-dispatch-row-efficiency.md) packed-state cutover) and a pending cap (`MAX_QUEUED_JOBS` 20,000).
These are shared free-tier safety ceilings, not capacity for 800 fully enriched meetings.
Tagging can split meetings into batches. Lane ceilings express an explicit planning scenario
(two tag batches per eligible meeting); the producer's tag caps count episodes.
See [capacity evidence](review/evidence/2026-10-02-llm-800-meeting-capacity.md) and
`scripts/llm_capacity_plan.py` for eligibility, retries, provider bottlenecks and lifecycle rows.
The planning scenario exceeds both the shared capacity and free Gemini judge quota. The model
policy or platform budget must change before 800 fully enriched meetings/day is achievable.
At most two billed ingress rows per unit means 51,200 rows for enqueue alone; dispatch, retries
and retirement still need additional headroom under the 90,000 account-safe stop.
These tunables are
compiled from `config/dispatch_tuning.yml`
into `src/dispatch_tuning.json` (a same-named Cloudflare variable still overrides), not declared as
Worker variables, to stay under Workers Free's 64 variable-plus-secret limit.
`enqueueBatch` reserves conservative row headroom for each new job and each supersede inside the
batch transaction, plus shared batch bookkeeping, so a request that starts below the stop cannot
commit a 1,000-job batch past it. Exact idempotent replays stay write-free. `build()` preflights
`GET /v2/ingress-status?purpose=` for each enabled lane and zeroes a closed lane's per-run cap, so
no prompts are built for refused work while the run still applies completed results
(`python -m citypods.cli llm-ingress-status` is the operator view). If the
configured preflight is unavailable, that lane closes for new dispatch work rather than assuming
unlimited headroom; builds and completed-result reconciliation continue.
Admission withholds every *other* lane's unspent `reserved_write_units` from a job's headroom, and
releases that reserve progressively as the UTC day ends — half with 12 hours left to the rollover,
all of it with 6 — because an unspent reservation past that point can no longer be used by the lane
it protects, so holding it back only refuses work the day still had budget for
(`_reservationBorrowFraction`). When the Worker does refuse a lane on its own admission arithmetic
(`purpose_write_budget_exceeded` / `ingress_write_budget_reserved`), the client marks that
*purpose* closed rather than the whole process: later batches for it yield retryable deferred
handles without staging a payload or making a request, while another lane running in the same
`build` keeps submitting.
Each lane carries two numbers (review/58 section 12.4, 2026-11-13).
- `reserved_write_units` is the guaranteed steady-state share: jobs per new meeting for the lane
  × 14 meetings a day (the p90 day) × a headroom factor that encodes priority when rows are short
  (feeders ×4, tagger and moments ×3, judge lanes ×2).
- `daily_write_units` is the ceiling: the reservation plus a backlog-drain allowance (the lane's
  one-time backlog over a stated drain target, at least 100 jobs a day), bounded by route supply.
  `max_queued_jobs` holds two days of it.
- Since review/58 section 12.11 the lanes do not state these numbers. Each states a
  `reservation_ratio`, and `llm_lanes.py` / `compile_llm_lanes.py` split the daily row cap
  (`DO_ROWS_ENQUEUE_STOP`, 90,000, in `config/dispatch_tuning.yml`) in those ratios using the row
  model in `llm_lane_budget`: live lanes (`live: true`, today `remedy:p3`) first share a fixed
  100-job pool by ratio, then reserved jobs = floor(ratio × k) where the reservations' rows plus
  1,500 fixed rows equal the cap. `daily_write_units` is the reserved total for every lane, and
  `max_queued_jobs` is two days of the lane's reservation. Adding or removing a lane re-splits
  every reservation. The Worker clamps its ingress budget to the reserved total, so a lane goes
  past its reservation only by borrowing other lanes' unspent share (half from 12:00 UTC, all from
  18:00 UTC).
Write units count enqueue only, at about 1.5 billed rows per unit. Claim, completion, retirement
and cleanup add about 12 rows per job. With today's ratios the reservations total 4,494 jobs and
23,046 units, about 89,997 rows including execution, so the row stop rather than the 6,000-job or
38,400-unit guard bounds the day. Judge packets are also bounded per run by
`judging.max_outstanding_packets` (per role, per sibling model).
`workers/llm-dispatch-v2/src/write_budget.js` records the measured per-phase costs
(`bench/rows-written/`): a completed first-try job is ~20 billed rows. Because every index entry is billed, the
coordinator's schema is kept minimal on purpose (2026-09-23 row-write tiers; see CHANGELOG): `jobs`
carries only the indexes a query uses (`idx_jobs_state_updated_id`), and nothing bumps its indexed
`updated_at` for a non-terminal job; `job_models` is a `WITHOUT ROWID` table clustered on its
admission scan key `(model, priority, created_at, job_id)` with no secondary index (1 row per
entry); a queued job records the models it is indexed under in `jobs.queue_models`, written by the
statement that already writes its row, so every unindex is a primary-key delete (the old unique
`(job_id, model)` index is dropped once no job queued before 2026-10-07 remains); there is no
per-attempt journal: each `completeBatch` folds its calls into one `attempt_usage` row per
(UTC day, lane, route), and a failed attempt's detail goes to Workers Logs (`attempt_outcome`); token calibration writes every completion until a
route/model/prompt-family window holds 32 samples, then a deterministic 1-in-4 sample by job id;
and same-row bookkeeping in one transaction (per-purpose ingress counters, a success's route
settlement, the claim-outcome scheduler row with its bundle/lease/queued counters) is folded into
one statement. Each recovery sweep persists cumulative checks and requeued-job counts on that
scheduler row, and folds the claim outcome into the same write; an idle sweep writes one scheduler
row. An unchanged empty claim without a recovery sweep can still be coalesced for ten minutes.
The executor makes no DO call before a provider call:
the claim counts the attempt in its lease UPDATE (a granted 429 retry counts its own; a result
that never reached a provider gives it back), and each call starts only if it can finish before
the claimed `lease_expires_at`, the only point at which the DO may reap the lease. The queued-job counter is maintained by those explicit deltas, not per-row
triggers, and recounted exactly once an hour by scheduled cleanup (`recountQueuedJobs`); it is
diagnostic only. A completed job is retired by *consumption*, never by age: after `poll_batch`
persists its result, the client deletes the job's B2 payload/result and calls
`/v2/jobs:retire-batch`, which deletes the row only while it is still `completed` with the same
`result_key` (anything else falls back to ack + scheduled cleanup). A job that ends `failed` is retired the same way once the deferred sweep has durably recorded its failure marker: the client deletes the payload and sends `{id, state: "failed", payload_key}`, and the row goes only while still `failed` with that key (schema correction reads `completed` rows only). An idle tick writes no scheduler row: recovery checks with nothing to reap are held in memory and persisted every ten minutes (`EMPTY_CLAIM_REFRESH_MS`) with the claim outcome, so `/v2/stats` `claim`/`recovery` counters are sampled (`claim.sampled`). A claim advances each route's
and provider's pacing ledger in memory and writes it once per claim, and `completeBatch` folds
same-route successes into one routes UPDATE per route, flushing a route's pending successes before
any non-success write to it so the final backoff state matches per-job order ([PR
#1843](https://github.com/BashfulBits/city-meeting-podcasts/pull/1843)). There is no
`bundles` table (2026-10-07): the few active bundles are a map in the scheduler row
(`active_bundles_json`; since review/58 WP4 an entry also carries `settled_job_ids` and
`partial_flushes`, and its `active_call_count` falls as partial commits settle calls), removed
when a bundle's last job settles or its lease expires, and every
scheduler change a transaction makes (claim outcome, bundles, the requeue counter) rides on that
transaction's one accounting UPDATE. A job may only name routes its own lane declares — ingress
rejects `model_not_in_lane` — so the block describes what actually runs, not merely what was
intended. The registry is repository-level policy read from the committed file and has no per-run
override: a `--site-config` chooses site content, but never which purposes
exist or what each may spend, because the deployed Worker's reservation map is compiled from the
committed file alone. `llm_lanes` chooses *among* the catalog below; the catalog itself — physical
routes, quotas, and capabilities — remains `config/provider_limits.yml`'s job.

**Packed scheduler state (dormant until an operator cutover; [review/57](review/57-llm-dispatch-row-efficiency.md)).**
Durable scheduler flags (`compact_queue_active`, `packed_providers_active`, `packed_state_active`)
select exactly one authoritative representation per ledger in every committed transaction; all
default to the legacy tables. Packed authority keeps the compact model-set queue, the provider and
route ledgers, calibration estimates and the active-lease registry as JSON sections on the scheduler
row (written by the one accounting `UPDATE` each transaction already issues), and attempt usage and
failure counters in eight route-hashed `packed_telemetry` shards (oldest days evicted past a size
cap, never aborting a completion). `POST /v2/packed-state` moves between the two representations in
one synchronous transaction, only under a drained global pause at least 15 minutes old with a
sufficient write reserve; rollback rebuilds the legacy tables. Measured in replay, packed authority
halves mean writes per cron at a modest read increase. Idle ticks now write one scheduler row
carrying recovery statistics.

A lane may also declare `backup_models`/`backup_after_attempts`: models eligible only once a
queued job has been dispatched that many times without a successful response, or has already
needed a JSON-schema-validation correction (`chapter-agenda` is the first lane to use this — see
its comment in `config/site_config.yml`). This is Worker (`queue_only`) dispatch only, gated on
the Worker's own durable `jobs.attempts`/`schema_retry_count` counters
(`workers/llm-dispatch-v2/src/routes.js`'s `backupModelsActive`/`modelsForJob`); direct-mode
dispatch has no equivalent persistent cross-run counter today and ignores these fields.
`backup_models` is enforced by the same ingress lane allowlist as `models`
(`_modelsOutsideLane`), but is never part of a job's indexed model set or per-job write-unit cost
at enqueue time — it only ever activates on an already-queued job's later lease attempts.

The pipeline routes LLM jobs across 12 independent providers via
[`config/provider_limits.yml`](config/provider_limits.yml) (compiled to both
`workers/llm-dispatch-v2/src/dispatch_limits.json` and the Python
`citypods/compute/llm_routes.json`). The generated catalog contains 62 physical provider/account
routes representing 33 logical model pools; every route supports direct LiteLLM and
asynchronous v2 dispatch. Structured-output profiles in the same YAML declare each route's JSON mode,
direct handler, schema relaxation, and prompt-schema behavior; runtime code consumes those
materialized capabilities rather than inferring them from model or route names. Input/output
context ceilings are mandatory on each physical route, because model families and gateways can
differ (for example, OpenRouter's free Gemma route has a lower effective input ceiling than the
native model). A route also declares a reviewed `hard_input_ceiling` where a per-request ceiling
has been verified; it may exceed `tpm`, and when unset the effective limit is
`input_context_limit` minus the request's output reserve. Direct Google AI Studio Gemma routes now
use the reviewed 16,000-token ceiling with no separate 14,400 quota guard; the old automatic
derivation from `tpm` is removed. `burst_tokens` is the maximum provider-token credit a route can
hold after idle (set only from reviewed evidence, default `tpm`), and `quota_accounting` selects
`rolling` or `refill` per route; provider identity does not select the mode. The Worker has one
provider-token quota ledger: admission reserves the full input-plus-output request, admits only
when the reservation fits available credit (including pending reservations), waits when short,
refuses or repacks above the reviewed ceiling or context, settles provider usage on every
provider, refunds unused or failed reservations, and skips the token gate when no `tpm` is set.
Burst credit above `tpm` requires a tokenizer count; uncounted jobs cap at `tpm`.
On a rolling route the burst sizes one request: a call alone in its window may use it, while calls
sharing a window are held to `tpm`, the provider's per-minute limit.
Ceilings, context windows, and `tpm` are in the provider's own tokenizer units, while every job
carries one tokenizer-agnostic `chars/4` estimate (`estimate_tokens`); a route's optional
`input_token_ratio` (measured from paired B2 payload/result samples) scales that estimate before
uncounted comparisons, and counted jobs use their provider-tokenizer count directly. The Worker
learns a bounded high-water tokenizer offset per canonical model from verified provider prompt
tokens above the tokenizer count (7-day TTL), adds it once to every size gate, packing, reservation
and refusal, and keeps the raw producer count unchanged. `GET /v2/calibration` returns that
`tokenizer_offset`; producers add the cached offset only for local packet sizing and splitting. An
offset above 20,000 tokens is treated as a misread error message and dropped, both when recorded
and when read. Request sizes are parsed only next to known wording (never from a request ID), and
a rate-quota limit is never read as a request-size bound. `POST /v2/routes:unblock` with
`clear_input_limit` drops a route's learned size refusal. Gemini quota 429s are sized with the claim's own estimate,
and each claim reports the queued jobs it read that no route would take
(`no_eligible_route` in the claim diagnostics and the `scheduled_claim` log; cloud batch jobs
are not counted). `GET /v2/stats?no_route=1` scans every queued job and states why each route
refuses the unroutable ones; `.github/workflows/llm-reports.yml` publishes it daily as
one rolling issue.
In a `per_model` lane, a job that names more than one model stays on the first and uses the others
only while none of the first model's routes can take it (route health cooling, or excluded for that
job after timeouts); the health ladder's probe hands the work back. Chapter-title jobs on MiniMax,
which has one route, name the rest of their chain this way.
The v2 Worker also learns, per route × model × prompt family, the p95 input ratio and p95 output
size of the last 32 completions (after 16 samples) and uses the calibrated output forecast for the
reservation's output part; the claim's eligibility filter reserves that same figure (never above
the job's `max_tokens`), so a job cannot be refused there yet pass the oversize check and stay
queued. Completion settles the route ledger to provider-reported usage. The
unified rolling ledger keeps pending reservations lease-tagged through the lease and window margin
(60 seconds plus the configured route margin), replaces only that lease's entry on settlement, and
ages entries out without a per-request start RPC.
An explicit requested token count above the whole quota is a job-local size rejection on HTTP 429
as well as 400/413; a quota message without a requested count remains rate exhaustion. `own_tpm`
honors the larger of the local token window and Google's retry delay plus one second, including
when the job has exhausted its retry budget. An in-flight Google success cannot erase that cooldown.
The primary and secondary Google keys belong to distinct projects (maintainer-confirmed 2026-10-19).
Google Gemma calls emit `gemma_provider_attempt` before batch settlement: job/lease/attempt
identity,
known attempt ordinal, start/end, raw/admitted/reserved input estimates, sent output cap, reported
usage (full, cached, and uncached input), HTTP status and response-shape validation, retry hints,
and bounded allowlisted quota facts.
Transport failures have no HTTP status; unstarted work emits no attempt. Configured gateway retry
policy is labelled as configuration, not an observed upstream call count. No prompt, completion,
full error body, or credential is logged, and no per-attempt SQL row or extra RPC is introduced.
`own_tpm_observed` includes job/lease/attempt identity for correlation. A quota limit without a
requested amount remains ambiguous between packet size and recent project usage; see
[review/56](review/56-gemma-aistudio-acceptance-plan.md) for the acceptance and feedback plan.
The dispatch Worker also logs two slot-use events (review/58 WP1a), one JSON line each, with no
DO read, row or subrequest added and no prompt, response or error text. `scheduled_claim`, once per
claimed tick: `bundle_id`, `claimed_jobs`, `route_ids`, `in_flight_calls_before` and
`active_bundles_before` (the DO's counts before this bundle, taken from the claim response),
`candidate_jobs`, and `admissible_calls` (WP3b: calls the routes the ranking scores above zero
could hold, capped per provider and by `MAX_IN_FLIGHT_LLM_CALLS`; computed in the claim from the
ranking it already made, so no read; null on a tick refused before ranking).
`bundle_completed`, once per bundle after the final commit: `bundle_id`, `bundle_duration_ms`
(claim to final commit), `commit_ok`, `partial_flushes` and `commits` (WP4: confirmed commits
only) and `partial_refused` (the DO's reason when it refused a partial, else null), and `calls[]` with
`route_id`, `purpose`, `final`, `outcome`, `failure_class`, `provider_status_code`,
`call_duration_ms`, `response_timeout_ms` (the timeout the call ran under), `hold_ms` (call end to
the commit that released its slot) and `released_by` (`partial` or `final`) for
every call on every route, including superseded attempts (`final: false`: 429 retries and
in-window Google 5xx retries) before each job's settled one (`final: true`). Empty ticks keep
`scheduled_claim_empty`.
Early slot release (review/58 B1, WP4; `workers/llm-dispatch-v2/src/early_release.js`): a bundle's
calls used to settle in one `completeBatch` after the slowest ended, so a fast call held its
in-flight slot and route lease for up to 12 minutes. The executor's settler now sends a
`completePartial` DO RPC when at least one call has settled, another still runs, and
`EARLY_SLOT_RELEASE_DEBOUNCE_SECONDS` have passed since the bundle started (or its last partial),
with at most `EARLY_SLOT_RELEASE_MAX_COMMITS` commits per bundle including the final (ceiling 3).
The debounce (55 s) is below the 60 s claim cron so the partial lands before the next claim.
Only a job's final result is flushed (in-window retries finish first). A partial settles its jobs
through the same code as `completeBatch` (requeue, failure cells, cooldowns, the route health
ladder, usage, logs), lowers the bundle entry's `active_call_count` and deletes those jobs' leases,
so the next claim counts the slot and the route free; lease expiry and stale tokens are unchanged
for the calls still running. Idempotency: the bundle entry records `settled_job_ids` (jobs a commit
actually settled; a stale result is not recorded) and every later commit of the bundle skips a
listed job (usage included), so a retried partial, or a final
repeating a job whose partial was still in flight, settles nothing twice; a commit for a closed or
reaped bundle is a no-op as before. The final is sent without waiting for an in-flight partial, so
a partial never delays it or eats `FINALIZATION_RESERVE_SECONDS`; a partial opens a connection only
when the open lanes plus the shared probe/cleanup slot leave one of the six free. Rows: a partial
costs one billed row (the accounting UPDATE; a second in packed mode when it and the final touch
the same telemetry shard), measured in `test/row-accounting.test.js`. The DO refuses a partial,
writing nothing, once the day's partials have used `EARLY_SLOT_RELEASE_DAILY_ROWS` (3,000; charged
at two rows each and prorated over the UTC day, in `scheduler.early_release_json`, which rides the
same read and UPDATE; above the 2,824 that `MAX_BUNDLES_PER_UTC_DAY` plus carried-over bundles
allow at `MAX_COMMITS` 2, so it is a hard bound that does not bind today), or while the day's rows are ahead of the `EARLY_SLOT_RELEASE_ROW_PACE` line; the
results then go in the final. `EARLY_SLOT_RELEASE_ENABLED: 0` (or `MAX_COMMITS: 1`) restores the
single commit without a rollback. Rollback is safe in flight: an older coordinator has no
`completePartial`, the call fails and the final carries those results; an older Worker against
this coordinator commits once, as before.
Response timeout (review/58 B2, §12.5): `MAX_RESPONSE_SECONDS` (780 since R2-F; was 720) is the
global ceiling, with `FINALIZATION_RESERVE_SECONDS` 45 and `LEASE_DURATION_SECONDS` 870
(30 + 780 + 45 = 855 ≤ 870 < 900). Every route sets `response_timeout_seconds` in
`config/provider_limits.yml` (a positive integer at most the ceiling, checked by
`scripts/compile_llm_limits.py`, which rejects a route without one while the ceiling is above
720): only OrcaRouter GLM 5.3 Flash, the three Nemotron 3 Ultra legs and the four streamed BeatAPI
DeepSeek and GLM routes (review/75) use 780, every other route 720 or lower, and catalog-added routes are written with 720. The B2 result write after a
successful call is bounded by `RESULT_WRITE_TIMEOUT_SECONDS` (30, below the reserve; checked by
`validateConfig`); a write that runs out settles as a retryable `server_error`. The executor's
start fence (`leaseCoversCall`) admits a call only if the response timeout plus that write fit in
the lease. The NVIDIA
Nemotron 3 Ultra routes (NVIDIA, Kilo, OpenRouter) declare a verified `reasoning_controls.off`,
which `chapter-agenda` sets for all three (golden eval 2026-11-15; review/58 §12.5, #2689). The Worker's
`effectiveResponseMs` uses the smaller of the two for every call on that route, including in-window
429 and Google 5xx retries, and clamps again at runtime. The failure class stays
`provider_response_timeout`; requeue, retry accounting, lease and bundle-deadline arithmetic are
unchanged (the lease check only gets easier). Set today on AI Studio Gemma 4 31B (240), Flash
Lite 3.5 and 3.1 (300) and DeepSeek V4 Flash (420); Nemotron 3.5 Super moved from 420 to 720
on 2026-12-22 (review/75 §5).
Producer trigger (review/58 WP6 part B): GitHub drops most scheduled runs of the LLM producer
workflows and the audio lane, so the dispatch Worker's per-minute cron starts them through
`repository_dispatch`
(`src/producer_trigger.js`, one `ctx.waitUntil` call at the top of the scheduled handler, before
the claim and independent of `validateConfig`). The schedule is `config/producer_triggers.yml`,
compiled by `scripts/compile_producer_triggers.py` into `src/producer_triggers.json` (explicit UTC
hours per entry; drift-checked in the deploy workflow) and matched against the cron event's
`scheduledTime` alone, so it costs no DO read, write, row or alarm: `llm-deferred-sweep` at :52
every hour, `chapter-agenda` :03 on even hours, `chapter-locator` :13 on odd hours, `tag` :14
on even hours, `moments` :23 on odd hours, `judge` :33 on even hours, `chapter-titles` :41 on
odd hours, `karpo-tick` :47 on even hours, and `audio` :43 every four hours, each 3 to 5 minutes
before the workflow's own GitHub cron minute (`moments` shares the
`r7-speaker-evaluation-state` concurrency group with speaker identity). The compiler rejects a cleanup minute (multiple of `CLEANUP_INTERVAL_MINUTES`) and more
than `max_triggers_per_tick` (3) entries on one minute; today no two share a minute, so a trigger
tick adds one subrequest (at most 3) and never coincides with cleanup's B2 deletes. Requests run one
at a time (`POST /repos/{GITHUB_DISPATCH_REPOSITORY}/dispatches`, 5 s timeout, `client_payload`
holds only `scheduled_time`), and the module never throws, so a slow or failing GitHub call cannot
delay or break the claim; it can hold one of the invocation's six connections for up to 5 s. Each
attempt logs one `producer_trigger` line (`event_type`, `scheduled_time`, `status`, `ok`,
`duration_ms`, and on failure only GitHub's `message` or an `error` name; never the token or body).
It is a silent no-op without the `GITHUB_DISPATCH_TOKEN` secret or with `PRODUCER_TRIGGER_ENABLED`
0 (a `dispatch_tuning.yml` key, default 1, overridable by a secret). A cron minute Cloudflare
never fires skips that trigger; a late tick keeps its `scheduledTime` and fires. The workflows keep
their `schedule:` as the fallback: a schedule-triggered run first runs
`scripts/producer_schedule_guard.sh`, which skips the rest of the workflow (green) when a
`repository_dispatch` or `workflow_dispatch` run of the same workflow on the same branch succeeded
and started within 45 min (sweep), 90 min (the two-hourly producers) or 230 min (audio); schedule
runs never count (a skipped run also ends green), and any API error runs the job normally.
For the enriched producer workflows (`audio`, `chapter-agenda`, `chapter-locator`, `chapter-titles`, `judge`, `moments` and `tag`), the graceful-yield check ignores a queued `schedule` run: it must wait behind the Worker-dispatched run and skip itself through the guard, not make the dispatched run yield early and then let the guard skip the fallback too. `llm-deferred-sweep` and `decision-batch` have no graceful-yield check.

Queued v2 jobs carry real token counts. For every model a job may run on (primary, additional and
backup), `citypods/compute/token_count.py` counts the messages and output contract with that
model's own tokenizer (`config/tokenizers.yml`: pinned public files, the Gemma 4 tokenizer for
Gemini) plus a measured per-model wrapper, and sends `policy.input_tokens_by_model` (marked
`policy.input_token_count_source: "tokenizer-v1"`). Since review/69 (PR #3243), with the Worker
gate `COUNTED_ADMISSION` on (compiled 1), a counted job's size at every gate is that count itself,
compared in provider tokens; the learned prompt cap for counted jobs is the provider-token
`prompt_cap_tokens`, while the raw chars/4 `prompt_cap_estimate` and the calibrated ratio remain
only the uncounted fallback. The preflight also states each route's `token_limit` (and, gate on,
`token_cap`), with an optional `output_budget` reserved inside the route's context and burst
limits; every packing producer (tagger, moments, locator split, judge anchor and sibling) packs
against those counted token limits while the Worker reports counted admission; they fall back to
raw limits when the Worker gate is off, a model has no tokenizer, or counting is disabled.

Variable-size producers read the same preflight (`GET /v2/calibration?model=`, per route: input
limit and daily request allowance). The chapter tagger mixes batch sizes across size tiers in
proportion to daily calls (`citypods/compute/packet_sizing.py`; routes under a third of the largest
limit are not packed down to), and the locator split caps parts at the overflow model's live limit
and re-splits a packet the Worker failed `unadmissible` (behind `CITYPODS_LOCATOR_SPLIT`). The claim
ranks routes of the same cost and tier smallest size class first (classes about 1.5x apart), then by
remaining capacity, so larger routes' calls stay free for the packets only they can take. A retired
route lowers the tiers on the next run; queued jobs no remaining route fits fail `unadmissible`.
Chat judge packing sizes the complete serialized messages and resolved structured-output contract
with the model's tokenizer when available, and reserves the sibling output budget in the Worker's
packing ceiling. Google Gemma packing preflight also returns a separate model/prompt-family
feedback target: Google successes and same-generation NVIDIA recoveries form a bounded 128-packet
resolved window. Per maintainer policy, a Google TPM refusal followed by NVIDIA input plus output
above 16k is correlated budget-overflow evidence, not a reclassification of Google's input quota.
After 20 relevant resolved packets and 20 fresh resolutions since a cut, a fraction of at least
5% permits a lower target using the p95 combined-usage ratio with 5% headroom. Cuts are capped
at 10%, with a 4,000 raw-unit safety floor. Indivisible Gemma items above the packing target are
isolated for normal larger-route admission, preserving evidence. There is no automatic growth;
older packets already above the bound cannot
repeatedly shrink it. Targets affect new packing only, not current admission or stored payloads.
Feedback uses one point-read/upsert in `estimates` per qualifying completion, no new schema or
queue scan. Generation digests accompany Google diagnostics; correlated logs retain separate full
input/output counts. HTTP success and resolved-window ratios do not establish usable completion
or full eligible-cohort coverage. The controller ignores unresolved quota refusals.

Queue estimates include response schemas. Gemma AI Studio routes retain their 14,400 input ceiling
without tolerance, preserving the 10% quota margin. Other routes may add
`hard_input_ceiling_tolerance`; near misses are tried only when nothing else can dispatch. A queued
job over every usable route's ceiling even
with that tolerance (and with any uncapped route's daily quota spent) is failed at claim time, recorded
as `input_over_route_ceiling`, so it cannot hold the claim's bounded lookahead and the producer re-plans
it into batches that fit; producers read the same ratio from the read-only `GET /v2/calibration`
(one row) and size batches to it.
Qwen 3.8 additionally declares `tpd: 200000` (180k after the quota safety buffer). The route's
`tpd_used` includes claim-time reservations, settles to actual input plus output on completion,
and refills continuously at the configured tokens/day rate, independently of the calendar-day
request counter. The observed 199,659 used + 1,089 requested against 200,000 yields a 748-token
deficit: exactly 323.136 seconds at 200,000/day, matching the provider's error. `own_tpd` imports
the provider's reported remaining allowance and honors Retry-After without exhausting RPD or
blocking until midnight. Unknown usage stays charged. Python's direct ledger enforces the same
refill axis and permits sibling routing after a TPD response.
OrcaRouter's unpublished free prompt cap is learned from an explicit `err_free_prompt_cap`
response: as a raw-estimate upper bound (`prompt_cap_estimate`) for uncounted jobs, and — for a
counted job under review/69 — as `prompt_cap_tokens = counted - 1` in provider tokens. Either
bound prevents that size or larger from being retried on the same route, requeues on the bounded
route-input retry budget, and leaves short work eligible. The bound is not an exact tokenizer
limit; progressively smaller requests can still discover a lower bound. The raw bound persists
until an operator clears `prompt_cap_estimate` after a tier change; the token bound expires
after 7 days like the other learned ceilings. A job
whose model has zero
configured routes at all is instead indexed under that model's own (unconfigured) name, so a later
catalog addition makes it searchable with no sweep needed (`scripts/reconcile_stuck_chapter_agenda.py
--lane any` reaches a job stuck this way permanently, e.g. one pinned to a model retired from its
panel). Only a job whose computed model set comes back empty entirely —
every one of its allowed models has configured routes, but none fits it via the coarser static
check (`routeFitsContext`: context/output limits, `hard_input_ceiling`, and paid-route eligibility,
checked once at enqueue) — is indexed under the `__unroutable__` sentinel: never a key in
`model_routes_map`, so the claim loop's per-model scan never reads it, however long it waits.
`_reconcileUnroutableJobs` re-checks a small bounded batch of these each claim tick against the
*current, unfiltered* catalog (`_dispatchLimits()`, not the pause-filtered one `claimDispatchWindow`
admits against, so a merely paused route still counts as a fit): one that now fits (a route was
added or widened since enqueue, or a paused one just needed the full catalog to be seen) is
reindexed under its real model; one that still doesn't is failed and recorded as `job_unroutable`,
the same way as `input_over_route_ceiling` above. One physical route
may serve several logical pools via `also_serves` (one `route_id`, one ledger — e.g. NVIDIA's
`deepseek-v4.1-flash` is the only route in `deepseek/deepseek-v4.1-flash` and `deepseek/deepseek-v4-pro`
and pools with OrcaRouter in `deepseek/deepseek-v4-flash`); the compiled Worker catalog records each
route's primary `model` so labels and calibration keys never depend on which pool lists it first.
A retired model ID can stay callable through a declared `model_aliases` entry in `config/provider_limits.yml`
(`to`, `reason`, `decided_on`): it resolves to a newer pool with at least one route, so queued and future jobs
naming it are served instead of failing as `route_retired` (review/48).
BeatAPI's free chat routes (2026-10-07) join pools by `model_key`, send one AI Gateway attempt per dispatch
(`ai_gateway_max_attempts: 1`) and share one account-wide
1-request-a-minute window with its `jev-1.13-free` judge, so the limit is declared on the `beatapi` provider.
Static catalog quotas are candidate capacity:
production routing records observed RPM, burst tolerance, input ceilings, and recovery timing
via automated probes (`citypods/llm_rate_probe.py`). Rate-limit and capacity errors are classified
across a 9-class failure taxonomy (`citypods/compute/llm_failure_class.py` and
`workers/llm-dispatch-v2/src/classify.js`): in direct mode, upstream capacity errors (including OpenCode
free-tier pool exhaustion with "free tier can only be used in opencode") apply a brief cooldown
(`UPSTREAM_CAPACITY_COOLDOWN_SECONDS`) and immediately retry on an available sibling route within the
same call without deferring the job, while daily quota exhaustion (`own_rpd`) blocks the route until the
provider's zoned midnight, and Mistral zero-provisioned limits (`x-ratelimit-limit-req-minute: 0`) trigger
a `payment_required` day-to-month backoff ladder. In the V2 Worker a route whose provider keeps
answering `upstream_capacity` (its pool is full) doubles its cooldown from 60 s up to one probe a day
(`UPSTREAM_CAPACITY_SATURATED_*`); its first success resets the ladder, while gateway limits and
unusable replies keep the 15 s to 5 minute ladder. V2 also unwraps Gemini's one-element error arrays
and structured retry delays in memory; actionable provider 503 overloads, 504 timeouts and 529
"Service temporarily overloaded" (rule `http-529-overloaded`, NVIDIA MiniMax) are
`upstream_capacity`. Since 2026-11-19 an `upstream_capacity` refusal requeues without limit and
without spending the job's `transient_retry_count`: the provider's pool is full, not the job
broken, and repeated calls do get through (4 of 7 MiniMax probes were 529, the rest admitted), so
the route cooldown and health ladder bound the call rate instead. Which other failures
use up a route's turn is set by the rule under review/78 §4.1 above. A
route may set `upstream_429_default: upstream_capacity` (MiniMax does) so a bare 429 is read as a
full pool rather than an account limit, while explicit input/context-limit failures briefly quarantine the route
and requeue once for sibling-route selection. A 410 Gone (retired model) is `route_unavailable`: the
job requeues on the upstream-capacity budget and the route is stood down for
`ROUTE_UNAVAILABLE_BLOCK_SECONDS`. A 404 is treated as a transient upstream fault (requeue plus the
escalating 15s-5min upstream cooldown), because providers and aggregators return 404 while a model's
backend is down. Google's HTTP 400 "User location is not supported for the API use." on any Gemini
route (both API shapes) is `upstream_capacity` with rule `google-location-unsupported` (review/58
12.10, #2672): it follows the Cloudflare location the invocation ran from (every one logged came
from the HKG colo), so the job requeues as a retryable attempt and the route takes the seconds-scale
Google availability cooldown, never the six-hour `route_unavailable` block nor a request defect;
consecutive refusals climb the route health ladder's capacity class. The response text fallback is
bounded and not stored.
The V2 coordinator also keeps a **route health ladder** (review/58 WP3b,
`workers/llm-dispatch-v2/src/route_health.js`). Per route it counts consecutive failures with no
success between, in three classes: response timeout (the Worker's deadline or a gateway 504/524),
upstream capacity (`upstream_capacity`, a retryable 400, a final 5xx) and request defect (a 4xx
`request_defect`, which still fails its own job). A class reaching its threshold (timeout 1,
capacity 2, defect 3) puts the route on rung 1; each rung is a `blocked_until` cooldown
(60 s, 300 s, 900 s, 3600 s), so the claim skips the route exactly as it skips any cooled route and
jobs move to other routes of their model or stay queued; the ladder never fails a job. When a
cooldown ends the route is half-open: the claim admits one call to it while that call holds a
lease. A failed probe climbs a rung (the top rung re-arms); the first success clears the ladder
and, as before, the route's cooldown. Failures of calls already in flight while the route cools are
counted but do not climb, however late they finish. 429 pacing, `gateway_limit`,
`route_unavailable` and unusable-reply classes are not tracked; pauses, `rpd: 0`, `yields_to`,
`tier: backup`, lease expiry and stale tokens are unchanged. State is one sparse JSON map, `scheduler.route_health_json` (failing routes
only): it rides the scheduler-authority SELECT every claim, completion and route view already
make and the accounting UPDATE every transaction already issues, so a healthy route costs no row
or read, and an escalation costs no row in packed mode (one `routes` UPDATE under the legacy
tables). Absent or unreadable state reads as every route healthy. Every rung change and reset logs
a `route_health` event; `/v2/stats?routes=1` lists `health_rung`, `health_class` and
`health_until`, and the claim diagnostics list `route_health` rejections. Thresholds and rungs are
`ROUTE_HEALTH_*` in `config/dispatch_tuning.yml`; `ROUTE_HEALTH_LADDER_ENABLED: 0` (or a Worker
variable of that name) switches it off without a rollback. An authenticated operator
`POST /v2/routes:unblock` (`{route_id, confirm: "unblock-<route_id>"}`) clears that route's
stored `blocked_until` cooldown after a dead upstream or a corrected route; the ladder entry is
left in place, so a laddered route still takes its single half-open probe before it runs freely.
With `clear_input_limit: true` it also drops the route's learned input-size refusal. With
`clear_daily_count: true` it zeroes the route's daily request count. That count and its reset follow
the provider's calendar day (`reset_timezone`, compiled onto every Worker route; Gemini is Pacific).

| Canonical Model Name (`model`) | Quality Tier & Architecture | Providers in Pool | Representative Context Window* | Combined Free Capacity (RPM / Daily Quota) | Current Wired Task in Citypods | Recommended Civic Tasks & Future Verbs |
|---|---|---|---|---|---|---|
| **`mistral/mistral-large-2512`** | 🏆 **Tier 1 (Frontier Flagship)**<br>123B Dense | Mistral AI | 256k tokens | 4 RPM<br>Shared 1B Tok/Mo pool | Direct or dispatch | Complex meeting synthesis, policy dispute resolution, high-stakes soundbite selection |
| **`mistral/mistral-large-3`** | 🏆 **Tier 1 (Frontier Flagship)**<br>123B+ Frontier | Mistral AI | 256k tokens | 4 RPM<br>Shared 1B Tok/Mo pool | Available in pool | Frontier civic reasoning, ordinance comparison, multi-speaker attribution |
| **`mistral/mistral-small-2603`** | ⭐ **Tier 2 (Advanced MoE)**<br>119B MoE (128 experts) | Mistral AI | 256k tokens | 49 RPM<br>50k TPM (1B Mo pool) | Available in pool | Full 3-hour meeting ingestion, narrative chapter summaries, legislative amendments |
| **`moonshotai/kimi-k2.7-code`** | ⭐ **Tier 2 (Code & Structured)**<br>High-Capacity Code | Airforce | 131k tokens | 1 RPM<br>1,000 Free RPD | Available in pool | Structured extraction, JSON validation, schema-constrained parsing |
| **`mistral/devstral-2512`** | ⭐ **Tier 2 (Agentic Reasoner)**<br>Agentic Fine-tuned | Mistral AI | 256k tokens | 49 RPM<br>1M TPM (1B Mo pool) | Available in pool | Multi-pass transcript cleanup, meeting action item tracking, tool calling |
| **`mistral/mistral-medium-latest`** | ⭐ **Tier 2 (Enterprise Workhorse)**<br>Large Dense | Mistral AI | 128k tokens | 50 RPM<br>25k TPM (1B Mo pool) | Agenda chapter extraction (`chapter_titles.py`) | Production agenda extraction, civic topic indexing, structured meeting summaries |
| **`mistral/mistral-medium-2508`** | ⭐ **Tier 2 (Enterprise Workhorse)**<br>Large Dense | Mistral AI | 128k tokens | 22 RPM<br>356.25k TPM | Agenda chapter extraction (`chapter_titles.py`) | Production agenda extraction, civic topic indexing, structured meeting summaries |
| **`mistral/mistral-medium-2505`** | ⭐ **Tier 2 (Enterprise Workhorse)**<br>Large Dense | Mistral AI | 128k tokens | 25 RPM<br>375k TPM | Available in pool | Fast enterprise chaptering, zoning case digest, secondary agenda verification |
| **`meta-llama/llama-3.3-70b-instruct`** | ⭐ **Tier 2 (Open Frontier 70B)**<br>70B Dense | Groq + SambaNova + OpenRouter | 128k tokens | 50 RPM<br>2,000 Free RPD | Available in pool | Low-latency meeting digests, civic discourse classification, speaker stance analysis |
| **`qwen/qwen-2.5-72b-instruct`** | ⭐ **Tier 2 (Open Frontier 72B)**<br>72B Dense | SambaNova + SiliconFlow | 128k SambaNova / 33k SiliconFlow | 20 RPM<br>1,000 Free RPD (+ Paid) | Available in pool | Detailed municipal ordinance analysis, multi-lingual transcripts, budgeting review |
| **`tencent/hy3`** | ⭐ **Tier 2 (Frontier-Adjacent MoE)**<br>295B MoE (21B active) | OrcaRouter | 256k tokens | 10 RPM<br>800 Free RPD (one pool shared by all OrcaRouter free models) | Available in pool | Complex agentic workflows, legislative debate analysis, multi-step ordinance reasoning |
| **`google/gemma-4-31b-it`** | ⚡ **Tier 3 (High-Capacity Core)**<br>31B Dense | Google AI Studio (2x) + OpenRouter | 256k native; gateway-specific | Catalog quota; verify at runtime | R5 independent pre-labeler | High-capacity evaluator overlay and batch categorization |
| **`google/gemma-4-26b-a4b-it`** | ⚡ **Tier 3 (Sparse Variant)**<br>26B A4B sparse variant | Google AI Studio (2x) + OpenRouter | 256k native; 128k OpenRouter free | Catalog quota; verify at runtime | R5 benchmark challenger | High-throughput tagging and independent free fallback where sparse-variant behavior is acceptable |
| **`gemini/gemini-3.5-flash-lite`** | ⚡ **Tier 3 (High-Throughput)**<br>High-Speed Flash | Google AI Studio (2x) | 1,000k tokens | 30 RPM<br>1,000 Free RPD | Agenda chapter extraction backup (`llm_lanes["chapter-agenda"].backup_models`) | Ultra-long context full-day hearings (1M tokens), fast transcript chunking & indexing |
| **`gemini/gemini-3.1-flash-lite`** | ⚡ **Tier 3 (High-Throughput)**<br>High-Speed Flash | Google AI Studio (2x) | 1,000k tokens | 30 RPM<br>1,000 Free RPD | Agenda chapter extraction backup (`llm_lanes["chapter-agenda"].backup_models`) | High-volume batch transcription refinement, metadata generation |
| **`zai/glm-5.3-flash`** | ⚡ **Tier 3 (High-Throughput Frontier Reasoner)**<br>320B MoE (18B active) | OrcaRouter | 1,000k tokens | 10 RPM<br>800 Free RPD (one pool shared by all OrcaRouter free models) | Available in pool | Ultra-long context full-day hearings (1M tokens), high-reasoning moments judging & analysis |
| **`zai/glm-4.7-flash`** | ⚡ **Tier 3 (Permanent Free MoE)**<br>Flash MoE | Z.AI (Zhipu AI) | 200k tokens | 15 RPM<br>500 Free RPD | Available in pool | Independent geo-redundant fallback for tagging, chaptering, and summarization |
| **`gemini/gemini-3-flash-preview`** | 🚀 **Tier 4 (Flash Burst Pool)**<br>Flagship Flash | Google AI Studio (2x) | 1,000k tokens | Account-dependent | Excluded from high-volume R5 | Low-volume research only while account limits remain unsuitable |
| **`gemini/gemini-3.6-flash` / `3.8-flash`** | 🚀 **Tier 4 (Flash Burst Pool)**<br>Flash Workhorses | Google AI Studio (2x) | 1,000k tokens | 10 RPM<br>40 Free RPD each | Direct fallback pool | Synchronous burst overflow for direct pipeline runs |
| **`deepseek/deepseek-v4-flash`** / **`-0731`** | 💰 **Tier 5 (Ultra Low-Cost Paid & Free)**<br>284B MoE (13B active), 0731 revision | SiliconFlow ($0.049/M) + DeepSeek Direct ($0.14/M, $0.0028 Cache) + NVIDIA build (Free) + OrcaRouter (Free) | 1,000k tokens | 10 Concurrency<br>(Pay-per-token + NVIDIA free route + OrcaRouter's one shared 800 Free RPD pool) | Direct paid / free fallback (off-peak routed) | Full-length meeting transcript summaries, agenda action item extraction, cost-capped overflow |
| **`deepseek/deepseek-v4-pro`** | 💰 **Tier 5 (Frontier Paid)**<br>Pro MoE Flagship | DeepSeek Direct ($0.435/M) | 1,000k tokens | 5 Concurrency | Direct paid fallback | Deep reasoning evaluation benchmark runs |
| **`openrouter/nvidia/nemotron-3-ultra-550b-a55b:free`** | 🏆 **Tier 1 (Frontier Open Free)**<br>550B MoE (55B active) | OpenRouter + Kilo + OpenCode (broker) + **NVIDIA build direct** | 1,000k tokens | Catalog quota; verify at runtime | **Agenda chapter extraction** (`llm_lanes["chapter-agenda"]`, NVIDIA-direct leg, `max_tokens=32768`) -- replaces `mistral/mistral-medium-latest` (blocked account-tier issue); 30-episode benchmark: 97% valid JSON, 87.4% precision (best of any model tested), see `scripts/research/agenda_chapters/audit_locator_crosswalk.py` | Elite reasoning verification and complex cross-examination validation. The NVIDIA-direct leg (added 2026-08-29) bypasses the broker hop after OpenRouter's free slot was observed returning 429/503 "no capacity" under load — see the `nvidia` provider block in `config/provider_limits.yml` for its self-imposed, unverified capacity caps |
| **`openrouter/nvidia/nemotron-3-super-120b-a12b:free`** | 🏆 **Tier 1 (Frontier Open Free)**<br>120B MoE (12B active) | OpenRouter (broker) + **NVIDIA build direct** | 262k tokens | Catalog quota; verify at runtime | Overflow target for Mistral Medium quota exhaustion (ahead of Gemini 3.5 Flash Lite) | Same broker-bypass rationale as Ultra above |
| **`deepseek/deepseek-v4-pro`** (NVIDIA build leg) | 💰 **Tier 5 (Frontier Paid)**, free here | NVIDIA build (free) + DeepSeek Direct (paid, $0.435-0.66/M) | 1,000k tokens | Catalog quota; verify at runtime | Overflow target for Mistral Medium quota exhaustion | Same model as the paid DeepSeek Direct route, free via NVIDIA's hosted catalog |
| **`moonshotai/kimi-k3`** | 🏆 **Tier 1 (Frontier Open Free)**<br>2.8T MoE (104B active) | NVIDIA build | 1,048k tokens | Available in pool | Complex multi-speaker attribution, long-horizon agentic extraction | No comparable free frontier model exists elsewhere in this pool |

\* The route-level values in `config/provider_limits.yml` are authoritative; this column summarizes
the main native/gateway ceilings and intentionally does not replace the per-route catalog.

### Unexpected-Body Remediation

Dallas and Fort Worth TIF boards use one aggregate subscription per city. Former district slugs
move through the existing alias feed stubs and page redirects. Boundary selectors and one reviewed
Dallas joint-meeting inclusion cover historical naming variants; source namespaces and episode
identities are unchanged. See [TIF coverage policy](review/tif-coverage-2026-10.md).

The daily audit's `unexpected-body` check reports provider labels no feed selector covers.
Resolving one is a taxonomy decision, and the repository applies a fixed three-way rule:

| Action | When | Effect |
|---|---|---|
| `union` | An alternate label or series name for a body that already has a feed | Appends to that feed's `source.body_any` |
| `single_uid_inclusion` | A genuine one-off: special event, typo, dated label | Appends `{provider_guid, body}` to `source.body_includes` |
| `new_feed` | A recurring, distinct board or commission | Creates `config/feeds/<slug>.yml` |

Two rules constrain the choice. A **joint meeting** whose two bodies both have feeds is listed on
both, so neither podcast loses it; when only one is configured it attaches there. When each body's
view posts its own recording, the two stores hold one uid with different media; the
`cross-source-audio-divergence` audit treats that as expected rather than drift (#2780). And a
body that is *not* a session of the target feed's own body — an independent advisory board, say —
belongs on its own feed or a boards/commissions feed, never on a City Council feed.

Labels a maintainer keeps out of every feed are recorded in `config/remedy_dispositions.yml`: one
dated entry per label, or a standing `rules` pattern for a whole class, such as San Antonio's
Spanish copies. A label's own entry overrides a rule.

Selectors match by **normalized substring** by default, or by a normalized glob when the selector
contains `*` or `?`. A glob is matched against the complete body label, so
`body_any: ["Purchasing Bids *"]` covers provider-generated dated variants without enumerating
each one. A broader ordinary selector strictly subsumes a narrower one: `body: "TIRZ"` already
matches `"TIRZ Board"`, so adding the latter to `body_any` is dead config. Conversely a bare label
like `"Special Meeting"` is only safe when no sibling feed on the same source carries it as a
substring — worth checking, because per-body feeds share one source.

#### Remedy evaluation

The varied challenge's evaluator-only controller under `evals/remedy/results/varied-2026-10-11/`
selects untouched and failed questions per candidate, persists quota/reset and cooldown waits,
and stops explicitly at bounded retry, call or time allowances. Gemini primary/secondary keys
share successful logical case identities. Immutable pre-call intents hold unknown interrupted
outcomes until reconciliation. Original sanitized provider errors remain visible even when a
backend attempt-budget exception replaces the outward error. Existing shared quota and production
headroom controls remain authoritative; this controller does not change production routing.

Named reasoning effort requires immediate execution; deferred and dispatch paths reject it
before side effects. Remedy admissions also support the explicit `provider-default` setting, which
adds no named reasoning override and fingerprints the compiled route parameters. P3's Worker lane
uses provider defaults by leaving per-model reasoning unset. Evaluation candidates interleave by
case under a total logical-case cap, and timeouts hold only their configuration. Each evaluation
case shares a two-invocation budget across
correction and capacity retries, with SDK retries disabled and attempt counts recorded. Remote
provider/gateway internal attempts are outside that client count. Git/version metadata is captured
before provider calls.

`scripts/eval_remedy.py` freezes schema-v2 evidence and produces immutable route-comparison and
rescoring artifacts; independently maintained gold never enters model messages. Production remedy
evaluation does not itself authorize publication. The selected production configuration uses
`manual` / `live` with two explicitly authorized human-reviewed proposers and no alias qualifications. Named high/max effort remains unavailable unless verified in the route catalog; an
explicit provider-default admission records an omitted override without claiming a named effort or
silently accepting a fallback.

`citypods.audit_remedy_report` and `scripts/report_p3_remedy.py` replay saved, route-bound P3 votes
through the pure consensus engine into a new local JSON report. The CLI has no provider, storage,
GitHub, feed-write or admission-override path; it supplies an empty trusted-admission set and
therefore fails closed. A future trusted dispatch integration must supply validated runtime
admissions and remains separate from this report-only replay tool.

The admission integration also provides an explicit `flash-deepseek-v2`
role plan (Flash/DeepSeek initial, Gemini/JEV adjudication) alongside strict legacy replay.
Requests, observations, A/B ordering and reports share that immutable plan. Version2 observations
bind its hash; version1 observations retain their original payload/ID and stage/route contracts.
Reviewed project-evidence loading checks repository-local SHA256 anchors, raw source hashes and
runtime prompt/schema/catalog/profile bindings. JEV's alternative evidence scope is limited to
manual report-only remedy choices; generic admission still requires comparable AA evidence.

`scripts/remedy_p3_daily.py --report-only-plan ... --plan-sha256 ...` selects a separate reviewed
manual/report-only configuration without modifying production config. It fails before backend or
storage initialization when admissions are absent. An admitted one-finding run writes immutable
local observations, intent/receipt files and Worker handles; inference stays queue-only through
the shared Worker DO. Unknown intents cannot be resubmitted. This path neither writes the
production ledger nor pretends a provider pause supplies CAS. Ordinary daily ledger writes keep
their existing CAS guard. The historical four-role plan has no production authorization. The local
Gemini free route is registered in its own `gemini/gemini-3.8-flash-free` pool, preserving
discovery and the shared Gemini pool. Its Worker deployment, serving-identity review and
runtime-contract transfer evidence are still gates. The offline adapter replay creates bounded
single-recording candidates or manual holds; source-wide policy validation remains mandatory.

`citypods.remedy_p3_observations` persists completed P3 Worker responses as strict,
content-addressed objects under `state/remedy/p3-observations/<source>/`. Appends and reconstruction
use the shared remedy maintenance lease and verify the object after writing. Repeated collection of
the same recipe/role is idempotent; a conflicting result is rejected. Pending Worker handles stay
in the existing deferred-request registry. P3 votes remain separate from
`citypods.remedy_ledger`'s human dispositions. The daily Worker caller and scheduled workflow
shipped in PR #2447. The selected role plan determines the exact physical routes; stable recipes
are submitted or reconciled and completed route identity is checked. Historical four-role plans
use the shared review/49 JEV adapter. The current two-proposer plan uses explicit hash-bound
manual-publication authorization; historical P1 calibration evidence alone grants no activation. The approved
three-route prompt comparison recorded provider-default reasoning, 900-second request timeouts,
950-second case deadlines, and 16,384-token output caps, with no temperature override. JEV's eight
completed local-pilot observations do not record equivalent effective parameter provenance. The
admission schema now represents provider-default settings and hashes compiled route parameters;
the P3 chat caller requests the evaluated 16,384 output tokens under the Worker's configured
720-second response ceiling (the 900-second evaluation timeout cannot be matched; the slowest scored
call took 162 seconds). Exact serving identity and JEV's effective Worker parameters still need
qualification for their historical four-role plan; JEV is not used by the current human-review
plan. A separate, write-scoped daily publisher job creates human-review proposal
PRs from the revalidated mutation plan or
reconciles keyed manual disposition issues. It preserves maintainer notes and carries checked
choices forward only when the evidence binding is unchanged. Manual choices include every feed
from locally collected, same-source evidence, even when no model suggested it.
`/body-disposition` reuses the
existing current-writer permission check and P2 ledger append path; per-feed include/exclude choices
are stored as an additive typed event field under the remedy lease. Old events omit that field and
retain their existing canonical IDs. A terminal disposition closes its issue; a future-evidence
hold stays open. The publisher does not merge PRs or write feed configuration on main. No P3 calls
or publication follow merely from these historical evaluation records; current two-route manual
authorization is recorded separately below.

The daily P3 pass records each generated recipe hash and, after processing current findings, sweeps
pending P3 chat handles for vanished findings: remote v2 jobs are cancelled and records are
discarded only for cancelled/not-found refs or synthetic deferred handles, while active recipes
and in-flight jobs stay untouched. A completed report is also saved under
`state/remedy/p3-ready/<hash(finding-id)>.json` with its exact finding evidence. Later daily runs
merge stored ready rows back into the report and evidence bundle so the publisher still publishes
them, and the publisher deletes each ready record only after the corresponding issue/PR outcome is
recorded or the finding already has a current terminal P2 disposition.
Four maintainer-approved JEV Worker observations on 2026-10-19 returned the pinned route and
upstream identity, each in one attempt. This evaluation lane uses the Worker's DO queue, local handles/receipts
and B2 payloads. An initial attempt to use the Python client's optional R2 registry failed after
Worker acceptance; read-only recovery retained the result without resubmission. No R2 bucket is
required for this operational lane. JEV systemone receives only model/state/questions; its 1,024
output tokens are a scheduling reservation, not an upstream cap. See review/51's qualification
record; this evidence does not itself admit routes or enable publication.

The subsequent approved three-chat-route observation set is incomplete: the pinned Sol job
remained queued after two Worker dispatch attempts without a result; GLM Flash and DeepSeek
were not submitted. This operational evidence does not admit the chat routes. Admission preflight
also found that `p3_enabled` supplies no evaluation context to a validator that requires it, while
the generic JEV benchmark and production storage/lease contracts need a scoped maintainer design
before activation. See review/51 and the retained `chat-summary.json` receipt history.

The maintainer subsequently authorized cancellation and an identical fresh Sol availability
retry. The DO confirmed cancellation before the new operational job identity was submitted;
payload/request digest equality is recorded. Availability failures are not calibration-quality
outcomes and do not invalidate accepted P1 evidence. See review/51 for the retry receipt chain.


Review/51 operational status, 2026-10-21: a fresh Worker poll reports the authorized Sol retry
`af2b9092-bddc-4c40-a289-6bb3ffb497d7` as failed, with one recorded dispatch attempt and no
returned model, answer or terminal reason. This supplies no quality score and does not change
accepted P1 calibration evidence. The local controller ended its 45-minute window on October 19;
it is no longer running. Resuming the already-approved GLM Flash observation was rejected at
enqueue with `ingress_write_budget_reserved`; no provider call was made. DeepSeek remains
unsubmitted at the shared admission gate. Keep the exact pins/settings and resume after Worker
ingress capacity is available, without bypassing its budget or creating another Sol retry.
Historically, the four JEV observations alone left admissions and shadow/report-only settings
unchanged. Latest receipts and status are retained in the results directory's `chat-summary.json`.

A separately authorized one-shot diagnostic uses exact-route Worker pauses at October 23
23:50 UTC and direct local observations from October 24 00:01 UTC. Local frozen requests reuse
shared structured shaping and DO reservation, with no R2 registry. One-hour expiry and owned-pause
restoration bound the window; direct receipts do not substitute for Worker-served admission.
See review/51 and `midnight-local-plan.md`. Production configuration remains unchanged.

The one-shot midnight local phase made zero provider calls: route-level drain succeeded, but
provider-wide in-flight checks remained busy. The controller preserved a no-call outcome for each
route and restored/readback-verified its owned pauses. Selected-route pauses do not establish
exclusive provider-account access; a primary BeatAPI provider pause would also affect JEV and
requires separate maintainer approval. No calibration quality or production admission changed.

Remedy publication planning (review/51 P4, report-only): `citypods/remedy_queue.py` plans what the
P3 publisher would open, update or leave queued within `config/remedy.yml`'s limits (packing, rolling
week, open caps, round-robin by city, stable decision markers and branches); the publisher records it
as `publication_plan`. With `publication_mode: live` in `config/remedy.yml` the publisher executes it:
one isolated worktree and branch per PR (manifest-limited staging, the repository gate on the exact
tree, stable decision markers and bindings in the body), a refinement issue for a rejected PR, and
`remedy-feedback.yml` (merge, close and reopen on `pull_request`/`issues`, plus a daily
reconciliation) and `/remedy reopen` record what people do as P2 decision events. All of it shares
the `remedy-taxonomy-writes` concurrency group.

Direct evaluation requests use physical route allowlists checked before quota reservation and pool
substitution. `run_immediate` enforces them locally; queue-only v2 dispatch now carries the same
allowlist in `policy_json`, where the Worker intersects it with the permitted logical models and
live route catalog. A pin only narrows eligible routes; if it is unavailable, the job waits rather
than falling back to another provider. Requests without a physical pin retain existing routing.
Synchronous `JobResult` adds selected route/upstream/parameter provenance and reports reasoning
effort only when the route applied its controls; evaluation also validates returned model identity.
Offline dry runs make zero model observations. Explicit live runs require CAS-capable shared
scheduler storage, bounded cases and quota bookkeeping; they do not mutate feeds or audio.

Claim-support and blind-owner runs have separate prompts, input hashes and scores. Blind runs
use opaque case IDs and remove proposal metadata; independently adjudicated owner truth stays
in gold, never requests. Every candidate supplies matching manifest/prompt/schema/catalog hashes.
No route is qualified by the seed corpus or this implementation alone.

[review/51](review/51-unexpected-body-remedy-flow.md) separately specifies publication selection
for verified duplicate observations. Inactive v1 machinery validates frozen proof declarations
and full source archives before feed or search writes, projecting reviewed existing UIDs without
changing records, audio or source identity. Failed proof preserves prior output and caches.
Meeting pages retain raw observations; public feed/archive/search views use reviewed winners.
Foundation's three reviewed historical groups use its existing dedicated-feed RSS UIDs and
equivalent combined-feed declarations; only the dedicated feed owns canonical search links.
Addison CPC has its own feed/search ownership and its approved July 9 UID; the July 10 record
is retained. Exact committee labels classify within the existing Addison source namespace.
Automatic future-member admission and other city activations remain evidence-gated;
the evaluation harness does not delete records or merge UIDs.

#### Exact feed-body labels

Search shard fingerprints include `body_exact` only when configured; changing exact rules
rebuilds cached destination links without invalidating caches for legacy selector views.
Optional `source.body_exact` is a nonempty list of complete labels. Matching applies the existing
body normalization and repeated complete-provider-label handling, without substring or glob
expansion. It unions with legacy `body`, `body_any` and GUID-specific `body_includes`; an exact-only
feed is restricted in both live and retained-record paths. This separates a bare committee name
from its Open House or Council-topic variants. Wildcards and blank labels fail config validation.

Exact labels are feed-local and excluded from source identity/transport, so source URL ordering,
author, archived records, episode UIDs and audio keys remain stable. Remedy includes exact labels
in evidence and treats an already covered exact identity as a no-op. Exact selection does not
approve unknown ownership; reviewed source-scoped remedy policies still govern new assignments.

#### Trust boundary

`citypods/audit_remedy.py` uses an LLM for the taxonomy judgement only. **The model proposes; the
module decides.** The response schema (`BodyProposal`) has no path or YAML field at all — the
model returns a feed *slug*, an action, and provider GUIDs — and `validate_proposals` re-derives
every value from the evidence bundle before anything is written:

- `unexpected_body` must be a label the audit actually observed for that source.
- `target_feeds` must be existing slugs **on that same source**, so a proposal cannot move a
  meeting onto an unrelated city's podcast.
- `provider_guids` must belong to episodes carrying that label.
- `new_feed_slug` must be well-formed and unused.

Feed-level `remedy_policy` is a binding subscription policy, validated at config load and included
in compact LLM evidence. `aggregate_family` supports TIF, PID, bond, charter, redistricting,
public-input and public-briefings families. Exact reviewed `identity_names` can also protect named
bodies without an aggregate family. Local validation reads same-source feed files and blocks
creation of duplicate district/program/body feeds or assignment to the wrong owner. For assignments,
exact reviewed owners take precedence over another policy's holding clues; multiple exact joint
owners remain required. Duplicate-feed creation remains blocked by any relevant policy.

Reviewed `member_names` and extended identity labels hold ambiguous cases for manual confirmation;
they never broaden selectors or authorize ownership on their own. Non-TIF ownership requires an
exact reviewed identity. TIF family markers retain their existing ownership rule, but unreviewed
listed Council, training, announcement, ceremony and related topic tokens require identity evidence.
Unknown public hearings/briefings are held instead of recreating approved aggregate families. This
applies to any city with a configured policy. The retained TIF marker rule is not general semantic
verification: unseen topic wording can still pass, and broad selector replay/new-match monitoring
remains P2 work. No dispatch/model changes are part of these guards;
the wider execution/model design remains review/51 work.

Anything failing is dropped with a reason and surfaced in the report rather than applied. The
applier resolves a slug to a path through a map built by scanning `config/feeds` itself, so no
write path ever originates from model output.

Edits go through `citypods/feed_yaml_edit.py`, which inserts lines rather than round-tripping
through `safe_dump` — feed YAML carries hand-written comments explaining individual selectors, and
a round-trip would erase them and reflow every quoted scalar. Each edit is re-parsed and diffed
(`assert_only_addition`) before the file is written, so a malformed insertion fails loudly.

Evidence comes from the audit's own run (`audit_feeds.py --unexpected-body-evidence`), reusing
its detection and provider fetch. The evidence artifact retains every finding and provider GUID.
Classification sends at most 12 findings and 12,000 estimated evidence tokens per batch, using
counts, month frequencies, date ranges, and up to six representative titles per finding. Short
finding/episode IDs map back to the full local evidence; the model can explicitly select every
observed episode of a label for a one-off inclusion. An oversized single finding is reported,
never silently discarded. The wire schema deliberately accepts partially populated decisions;
action-specific requirements are checked locally per finding, so one incomplete provider object
becomes manual review instead of invalidating the entire batch. `manual_review` records uncertainty
without inventing an owning body.

**Interactive execution (issue #1231, queued since #2249).** Remedy submits each call to the
Worker's `interactive-classify` lane at priority 0 (`citypods/compute/interactive.py`
`submit_and_wait`) and waits in the same process, ten minutes at most per call. It was direct
(`run_immediate`, `require_direct`) until #2249 and so spent provider quota the Worker's ledger
could not see. The recipe versions evidence, prompt, and schema, so an old unstructured cached
answer cannot be replayed for a changed contract. The maintainer explicitly requested
this same-run behavior on 2026-09-05 after the stale-cache/deferral incident: bounded synchronous
work gives immediate findings at the cost of reporting unfinished batches when free quota is spent.
No catalog audio/stage version changes or episode backfills are involved; only remedy is affected.

When that bounded wait expires while the Worker job is still queued, `classify_unexpected_bodies`
leaves a durable request under `state/remedy/interactive-recovery/<base-recipe-hash>.json` with
the exact batch evidence, issue, apply flag and evidence digest. A scheduled
`remedy-interactive-recovery.yml` pass checks whether the deferred registry already holds a
completed `JobResult` (and no pending repair handle), then resumes the original script with
`--batch-evidence` so the cached classification is reused through the same apply and PR flow.
It processes one ready request per run, never submits a replacement model call while one is
pending, and removes a request after a successful pass or a terminal invalid classification;
expired requests are pruned after 14 days.

The backend retries malformed structured replies once locally. Remedy additionally permits one
bounded correction for missing decisions or invalid evidence references, within a two-minute batch
admission window and a shared 30-minute classification budget. Every batch is written to the report
as it completes. Schema field/error types, capacity failures, and model names are reported without
provider response bodies or credentials. Failures, rejected proposals, and manual-review decisions
are separate outcomes; classification failures return nonzero even when other batches yield a PR.

`verify_remedy_mutations` gates accepted edits on config reload, repo-wide Ruff lint/format, and
`pytest -q`, with a nine-minute verification budget. The workflow installs the CI Python extras, research test dependencies, pinned ffmpeg, and OCR tools.
It allows eight minutes each for Python setup and evidence collection, bounds classification/verification
with a process deadline 55 minutes after the job starts, and reserves time for an `always()` fallback
issue comment and artifact upload before the 58-minute job limit. GitHub runner queue time/outages
are outside that bound. A fresh invocation cancels a superseded run for the same issue instead of
waiting behind its entire deadline. Comments link the full artifact when the report exceeds GitHub's size limit.
PRs contain the accepted/rejected report and reference the issue without a closing keyword; the
subsequent audit decides whether the incident has cleared.

#### Trigger: dispatched by the audit run, not by watching for the issue

`remedy-unexpected-bodies.yml` runs whenever `audit.yml`'s `reconcile()` *creates* a new
consolidated `unexpected-body` issue or adds one or more newly affected feed rows to an existing
one. It does not run for cosmetic refreshes or changed detail on an existing row, so remediation
is not restarted once per day the issue stays open. `_reconcile_grouped`'s `on_issue_created` and
`on_new_rows` hooks notify `scripts/audit_feeds.py`'s `main()`, which wires both to
the remedy dispatch collection and sends only `unexpected-body` events to
`_dispatch_remedy_workflow`, which runs
`gh workflow run remedy-unexpected-bodies.yml -f issue=N -f apply=true` — the same
`workflow_dispatch` entrypoint a human uses from the Actions tab, invoked with `audit.yml`'s own
narrowly-scoped `actions: write` permission. A dispatch failure only warns; the issue itself is
already correctly filed either way, and a maintainer can always run it manually.

This is deliberately **not** an `issues: opened` listener on the remedy workflow. That trigger
fires for every issue any GitHub user opens on this public repo, with a body that is entirely
attacker-controlled — the workflow itself would then have to re-verify who filed the triggering
issue and that its content actually matches before trusting it, and any lapse there is a
free-standing LLM-quota/CI-minutes/spurious-PR abuse vector. Dispatching from `audit.yml`'s own
job sidesteps that class of problem rather than defending against it: `workflow_dispatch` has no
externally reachable surface at all — only something already holding `actions: write` on the
repo can invoke it.

**Manually re-running an issue.** New rows on an already-open `unexpected-body` issue are now
automatically dispatched, but the `/remedy` job in `commands.yml` remains available when a
maintainer wants to re-dispatch `remedy-unexpected-bodies.yml` after a no-op/rejected pass or
for an issue that predates this automation. It follows the `/stale` job's established
slash-command shape exactly, including its permission gate — `scripts/remedy_commands.py` calls
the shared `citypods.github_permissions.require_repository_write`, the same policy `/stale` and
the R12 issue-command flow use, rather than trusting the comment's `author_association` alone —
and additionally confirms the commented-on issue actually carries the audit's own
`<!-- citypods:feed-health:key=unexpected-body -->` marker before dispatching, so `/remedy` does
nothing but explain itself when typed on an unrelated issue or by a non-collaborator.

Newly rendered issue bodies include this catch-up command and explain that a merged PR does not
close the incident until a later audit observes zero unmatched rows; this keeps the action visible
alongside the affected-row tables when a consolidated issue grows after its first pass.

Every gateway call sends `cf-aig-max-attempts: 1` unless the catalog raises it: the gateway's
default of three re-sent prompts outside the Worker's quota ledger. A route or provider override
above 1 (`ai_gateway_max_attempts`) brings that unrecorded retrying back.
Google Gemma-31B's two dispatch routes explicitly set `ai_gateway_max_attempts: 1`, carried
from the catalog into `cf-aig-max-attempts`, so worker-owned retries retain pacing and failure
classification. Route overrides take precedence over validated provider defaults. Other Google
routes inherit their existing defaults. The
[spaced replay evidence](review/evidence/2026-10-21-gemma-gateway-retries.md) supports retry
amplification as a cause of TPM refusals, without proving intrinsic packet size or 95% coverage.

#### Dispatch Worker placed egress (review/58 12.12)

Google AI Studio refuses calls that leave some Cloudflare colos (HKG). The dispatch Worker's cron
handler cannot be placed, so calls for the providers in its `PLACED_EGRESS_PROVIDERS` var (default
`gemini`) go through the Worker's own fetch handler over the `PLACED_EGRESS` self service binding
(`src/placed_egress.js`, private path `/__placed_egress`, bearer-token gated, AI Gateway and Google
hosts only). The Worker carries a `gcp:us-east4` placement hint, which also places the `/v2/*` API.

#### Cloudflare AI Gateway (direct transport only)

A direct provider call is proxied through a Cloudflare AI Gateway whenever the gateway is both
enabled and configured, so it lands in one analytics/log surface alongside the Worker's. The
gateway is a transparent proxy — same upstream, same response body — so enabling it must never
change a model's reply. It is therefore **on by default**, with `LLM_AI_GATEWAY=0` as the kill
switch for a gateway outage. A call falls back to the provider's own upstream — silently, not as
an error — whenever `LLM_AI_GATEWAY=0` is set, `CLOUDFLARE_ACCOUNT_ID`/`AI_GATEWAY_BASE_URL` is
unset, or a route has no `ai_gateway_slug`; the dispatch transport is always excluded (below).

The rewrite is scoped to the **direct** transport. Dispatch v2 requests are unaffected: the
Worker already fronts its own provider calls with the gateway on its side, and the payload sent to
it is a provider-neutral job description rather than a LiteLLM call, so injecting an `api_base`
there would double-proxy the request. `_provider_options(..., direct=…)` in
[`citypods/compute/llm.py`](citypods/compute/llm.py) is that seam; the dispatch payload builder
leaves it at its `False` default.

Each route contributes two generated fields (`ai_gateway_slug`, `ai_gateway_chat_path`, compiled
from `config/provider_limits.yml`). The slug names the gateway's provider segment — Cloudflare
requires a `custom-` prefix for custom providers, hence `custom-zai`, `custom-opencode`, and
`custom-airforce`. A provider with no `ai_gateway_slug` uses its own name as the slug, which only works for a
provider the gateway supports natively: `beatapi` was rejected with `400 Invalid provider` (code
2008) until `custom-beatapi` was registered (2026-10-08). Direct probes and the catalog reconciler
bypass the gateway, so only `tests/live/test_ai_gateway_contract.py` sees this class of fault. For OpenAI-compatible providers, **LiteLLM appends `/chat/completions`
itself**, so only the part *before* that suffix belongs in `api_base`. Gemini is distinct: LiteLLM
routes `gemini/...` models through its native Google AI Studio adapter (`VertexLLM`), which
appends `/models/{model}:{endpoint}` rather than `/chat/completions`, so its direct gateway path
prefix is `…/google-ai-studio/v1beta`:

| Provider | Direct gateway `api_base` | Resulting request URL |
|---|---|---|
| `gemini` | `…/google-ai-studio/v1beta` | `…/google-ai-studio/v1beta/models/{model}:generateContent` |
| `mistral` | `…/mistral/v1` | `…/mistral/v1/chat/completions` |
| `deepseek`, `zai`, … | `…/deepseek` | `…/deepseek/chat/completions` |

**API shapes and yielding routes (review/53 PR1).** A route speaks `api_shape: chat` (default),
`systemone` (BeatAPI's JEV judge endpoint: `{model, state, questions}` in, `{answers, usage}` out) or
`decisions` (Google's Gemini Decision 1, the anchor since 2026-11-12; see the judge paragraph below);
`workers/llm-dispatch-v2/src/api_shapes.js` holds each shape's request builder and reply checks,
keyed by shape, never by provider. `request_path` replaces the provider's chat path for one route
(JEV posts to `/systemone` under the same `custom-beatapi` base). A non-chat route has no `direct`
transport in the Python catalog. JEV's misleading `503 processing_failed` near the route's
`hard_input_ceiling` fails the job (`systemone-oversize-503`) instead of retrying it. `yields_to`
makes a route step aside while a named route's model has queued work; it is an ordering rule in the
claim, like `tier: backup`, never part of the structural fit, so a held job stays queued. The first
`systemone` route is `beatapi_jev_1_13_free` (logical model `typesafe/jev-1.13`), stood down since
review/58 WP3a (`rpd: 0`); the BeatAPI chat routes yield to it. `remedy:p3`'s adjudicator slot
moved to Gemini Decision 1 (`decisions` shape, `gemini_decision_1_primary`) on 2026-11-30, so no
lane names the JEV route any more. Chat-only tooling skips non-chat routes through
`citypods/compute/api_shape.py:route_speaks_chat`: the provider-catalog health canary, review/48's
context scan, `llm_rate_probe.py` and the weekly live gateway contract probe. Judge lanes
(`judge:anchor`, `judge:sibling`, `judge:adjudicator`) are `per_model`, carry `eligible_models`
(qualified substitutes that are never dispatched) and named `slots`; every lane model has a family
in `llm_families`, which the lane compiler enforces. The judge stack itself (`citypods/judging/`) runs as
`JudgeStage` in its own `judge` lane (`.github/workflows/judge.yml`, every two hours): a task-spec
registry (`tag`, `moment`, `summary`, `decision`), evidence by context tier, per-entry sibling choice by family, greedy
packing (JEV packets are sized as the producer estimates the request, the serialized questions, times
the Worker's learned input ratio for the route, so they stay under its 58,000-token ceiling; 60 questions).
A pass submits only into the room left under `judging.max_outstanding_packets` per judge, and a judge
lane the Worker's ingress preflight reports closed starts with no packets. Adjudication (review/53 PR5,
`judging.adjudication.enabled`) puts contested subject-questions and a 3% calibration sample to a
third, independent judge at the largest context tier, and a chat judge's or adjudicator's quoted
evidence is checked mechanically (`quote_valid`; false rows are kept but ignored as votes). The
per-pass parsed transcript cache retains eight episodes in memory and spills older snapshots to
private temporary storage; the existing quote-check read budget remains unchanged. 2% of
subjects are also re-asked, worded differently, as stability probes. New chat packets request the
typed `judge-answers-v5` reply contract: one list per value field (`checks`, `grades`, `picks`),
each entry requiring its field, over items numbered `q1`, `q2` in the packet's order, with grade levels sent with their numbers. A union of per-kind objects left Nemotron unable to answer `choose`,
and one flat object with optional fields had it writing `verdict` for `grade` and `choose`
(review/78 §9.1). An entry that fails its list's rules, or an id answered two ways, is dropped and
asked again; the rest of the reply is kept. The schema sent for a packet also gives each list a
minimum length, the number of its items answered there (`inputs["schema_min_items"]`); only the
decoder sees it, so a reply that falls short keeps its answers.
Historical v1 to v4 replies remain readable, and there
a shortened item id counts when only one question in the packet can be meant. The list names sort in
this order on purpose: the request is serialized with sorted keys, a guided decoder writes lists in
schema order, and the free-text list must not come first. Chat packet
request revision 6 (which also puts the item order in the packet's identity) prevents a newly planned packet from reusing an older completed result; it does
not invalidate stored judgments or existing pending pointers, and JEV identities do not change.
`scripts/eval_judge_contract.py` validates the frozen input set with local direct provider calls,
compiled schema shaping and the real parser; raw replies and quote checks are separate evidence.
All of it is data only: nothing
reads these judgments to decide until the calibration report (PR7). Human-verified probes
(`evals/judge/<task>/gold.json`) ride invisibly in each judge's live packets and are reported per judge
(non-gating until 20), and a weekly blind audit (`judge-audit.yml`, at most 12 claims chosen by
expected information, verdicts hidden, answers imported as `judge_role: "audit"` rows) gives a person
one vote that queues adjudication and never overrides. Judgments are an episode artifact
block of their own, `judging` (per subject: append-only `judgments`, `pending` recipe pointers,
`unbuildable` tiers), owned only by the `judge` lane, so candidates other lanes own are never
written. The stage runs once across every source (`run_judge_across_sources`), planning the newest
dirty episodes anywhere first until the run caps are spent, and is dirty only while a judgment is
pending or missing.
Like `tag`, the lane runs unsharded but is a scoped, lane-owned writer: it pushes through the
foreign-block-preserving `push_records_merged` (protecting every block but `judging`), skips the
full-run reconcile, and checkpoints after its pass once its batched jobs are submitted.

**Gemini Decision 1 anchor (review/58 WP9, 2026-11-12; canonical in review/49).** BeatAPI retired
free JEV on 2026-11-05, so `judge:anchor` names `gemini/gemini-decision-1` (family `google`) in the
same shadow state; JEV's route and family entry stay for its stored judgments. A third Worker API
shape, `decisions`, reads the same `payload.systemone` the producer already sends and posts
`{model, input, questions}` to `/v1beta/decisions` (`x-goog-api-key`; AI Gateway path
`…/google-ai-studio/v1beta/decisions`) on routes `gemini_decision_1_primary` / `_secondary` (the
existing two Gemini keys, `output_context_limit: 1`). Google admits a Decision request on its
characters / 4, not its real tokens, so these routes set `admits_on_estimate`: the Worker ignores
tokenizer counts and learned ratios for them, the judge packer sizes in characters / 4, and one
request may use 49,000 of the published 50,000 a minute (`hard_input_ceiling`, `burst_tokens`)
while calls sharing a minute are held to 45,000. It maps question keys to Google's `[A-Za-z0-9_-]{1,64}` charset and back,
drops `criteria` from `noul`, and reads `total_input_tokens`. Shapes may define `authHeaders`,
`normalizeReply` and `normalizeStatus`; `decisions` uses the last to report a quota 400 as 429 so it
takes the rate path, while `classifyDecisions400` makes a safety block `content_policy_violation`
(the packet's words, not the route's health), an input limit
`route_input_limit`, a location refusal `upstream_capacity` (above) and a bad key or missing model
`route_unavailable`. In Python,
`DecisionBackend` (a `JevBackend` subclass with its own route and ceiling) is chosen by
`anchor_backend_class(model)`; the anchor joins a plan only when its family is known and differs
from every producer's, and siblings and adjudicators exclude the anchor's family (so rule
candidates' siblings move from Gemma to Nemotron). A pending anchor marker for a retired anchor
model is dropped, and `report.py` keys anchor agreement, escalation and audit cells by anchor model
so JEV and Gemini telemetry never pool.
**Sibling roster (review/58 12.6; Decider added 2026-12-22, Kimi 2026-12-27).** `judge:sibling` is Nemotron 3.5
Super (slot `primary`, family `nvidia`) plus a `secondary` pool of Perplexity Decider V1.3 and
Qwen3.8-27B on Groq (both family `qwen`) and Kimi K3.2 Flash on BeatAPI's two free accounts
(family `moonshot`). Slots are tried in sorted name order, so the pool judges
only the entries Nemotron cannot judge, such as Nemotron-produced ones; rule subjects stay in the
first slot too (review/58 12.9). The Decider is a decision model: as a sibling it is sent the
anchor's typed questions through `DeciderBackend`, its yes/no probability is stored as a vote
(tag threshold 0.22, moments 0.5, with the probability kept on the row), and there is no quote to
check. Karpo answers the same questions but is wired as an anchor only; review/58 lists what adding
it as a sibling would take. Gemma 4 31B
left the lane because a Google sibling can never sit beside the Google anchor. A pending sibling
marker for a model the lane no longer lists is dropped in the same way as a retired anchor's
(`_retired_role`, counter `retired_sibling_pending_dropped`); its stored judgments keep their own
identity. `judging.max_outstanding_per_sibling` caps the outstanding packets of one sibling model
below the purpose limit, set to 40 for Qwen, whose Groq quota is about 200k tokens a day. On
DeepSeek V4.1 Flash for `judge:adjudicator`, the NVIDIA leg is stood down (`rpd: 0`) and the two
BeatAPI legs serve the model.
**Second anchor (review/58 12.9).** `judge:anchor` is an ordered list: each entry's anchor is the
first active model independent of its producers (`families.anchor_for`), and the runner,
adjudication and the dirtiness check use that per-entry anchor and exclude its family from the
sibling and adjudicator. A content block is one item's words refusing a whole packet, so the
packet is split; when a one-item packet is still refused, the subject records that anchor
(`anchor_refused` in the judging ledger) and takes the next independent one, or waits unjudged if
there is none (added 2026-12-26). `perplexity/pplx-decider-v1.3` (family `qwen`) is listed after Gemini as
an eligible model, for Google-produced entries, with `DeciderBackend`. The Worker speaks it through
the `openrouter_decisions` API shape (`POST /api/alpha/decisions`: JEV's body with the decisions
key map, Bearer auth) on provider `openrouter`, with route-level gateway slug
`custom-openrouter-api`. It shares the account's provider-wide 1,000-RPD pool with OpenRouter's
other free routes.
**Deferred decision batches (review/59).** Karpo 9B/12B FP8 decide tag questions as Cloud Run
Delayed Jobs on one L4. Private GCS objects pin request and result generations, a conditional
admission ledger reserves a bounded budget with one outstanding execution per model, and collection
validates every result ID and writes a receipt. Weights load through authenticated streaming
(`citypods/weight_streaming`, trusted manifests in `judging/weight_manifest.py`); a failed load
discards the partial model. A GPU launcher (`citypods/gpu_launch`) plans the GPU class, timeout and
reservation from measured calibrations (`config/gpu_profiles.json`) and applies the committed fla
autotune configs (`config/fla/<arch>`). The GLiDE pilot that preceded this was removed on
2026-12-10.
The opt-in Karpo batch routes use a separate claim and settlement fence in the existing LLM
coordinator. A protected bridge pins each model's Cloud Run Job and weight manifest, reserves
the shared gross budget in GCS, and reconciles exact execution and result identities before
settling the original LLM Jobs. It keeps job counts by model without tracking bundled question
counts. The Karpo L4 jobs run in Virginia (`us-east4`), where non-zonal L4 quota is approved.
Claim payloads and results use bounded pages with durable progress and atomic final
settlement. The 4-vCPU/16-GiB L4 profiles are measured from the `us-east4` 128-job envelope
canaries. After a successful collection the bridge lowers the reservation to the Cloud
Monitoring usage times the billed `us-east4` SKU rates (verified against the 2026-12-03..05
billing export, no safety multiplier). An optional `derived_fp8` manifest path in
`citypods/judging/karpo_stream.py` streams pre-quantized FP8 shards via `runai-model-streamer`
with GCS generation/size preflight and per-tensor SHA-256 verification before GPU copy. The
`image` job in `decision-batch.yml` rebuilds and redeploys both jobs when the dependency lock or
worker files change (`scripts/karpo_image.py`), rewriting the deployment pin each job carries. Each
model may start one execution a UTC day, of up to 5,000 questions and 256 packets. Both
`us-east4` Karpo L4 jobs run this path with `DECISION_BATCH_KARPO_LIVE_ENABLED=true`.
The judge stage's `judging.shadow_anchors` (site_config) adds a bounded shadow canary: each judge
run may send up to N first-tier "supported" tag packets per Karpo model (12 runs a day), re-asking
what the lane's anchor already judges. Shadow packets record under the Karpo model identity and are
not in `judge:anchor` models, so they never feed calibration, display or escalation.
The sample has been empty (`{}`) since 2026-12-30: Karpo runs only when something else queues
decisions for it. Shadow packets share `judge:anchor`'s outstanding limit, so remove a model's
entry (not set it to 0) to release the room its waiting packets hold.
The Worker's retired-lane-model sweep skips these jobs, and a packet blocked by its failure marker
does not hold a shadow slot. For diagnosis, `decision-batch.yml` action `karpo-inspect` lists one
model's jobs by state without payloads. The GLiDE pilot, probe and evaluation cloud resources were
removed on 2026-12-10; only the two Karpo jobs, their image, weights and run records remain.
[Design and acceptance gates](review/59-deferred-decision-batches.md)

Explicit immutable-public reads in the storage adapter can use the configured CDN; ordinary
state, conditional, and other storage reads continue to use their owning backend directly. For
B2-backed runs, judge transcript reads try the configured public CDN URL through the guarded HTTP
session first, then fall back to B2 on HTTP/network failure or a provider-transcript key hash
mismatch. If rebuilt evidence still has the wrong digest, quote checking retries from B2 before
deciding the row is unsupported. Per-pass judge counts report CDN cache status, bytes and elapsed
time, B2 fallback bytes, and the run-local parsed-text cache's hits/misses and conservative
estimated peak retained bytes (not process RSS). The 400-transcript quote-check cap is unchanged
pending measurements. An episode whose transcript read fails is skipped for the pass
(`texts_unavailable`) and stays incomplete.

Dropping the prefix is a silent 404 on Gemini and Mistral — the providers whose endpoints do not
live at the provider root — which is why the routing tests assert the full request URL rather than
`api_base` alone. Worker dispatch payloads (`direct=False`) retain Gemini's OpenAI-compatible
`…/v1beta/openai` upstream, matching the Worker's own HTTP dispatch implementation.

##### Custom-provider routing: the changing Cloudflare URL join

For **custom** providers (`custom-` slugs), the gateway's URL join is undocumented and changed
between the 2026-08-29 and 2026-09-15 live probes. It formerly rewrote the Base URL's **last path
segment to a hardcoded `v1`** before appending the caller path; it now honors the registered path,
matching [its documented](https://developers.cloudflare.com/ai-gateway/configuration/custom-providers/)
`{base_url}/{provider-path}` join. Because the registered Base URL lives in Cloudflare and not in
this repo, the mapping cannot be derived from config alone; each provider's Cloudflare-side
registration is therefore recorded in `CUSTOM_PROVIDER_GATEWAY_PATHS` in
[`tests/test_compute_llm.py`](tests/test_compute_llm.py), and a new custom provider fails a
completeness check until it is written down.

Three consequences shape the current configuration:

- Providers registered at their `api_base` keep their API version in the registered Base URL and
  use a root-relative `ai_gateway_chat_path` (`airforce`, `siliconflow`, `sambanova`, `nvidia` →
  `/chat/completions`). The old compensating `/v1` caller paths became double prefixes when the
  gateway began honoring the Base URL, producing the failures caught by the latest contract run.
- `kilo` is registered as `https://api.kilo.ai/api/gateway/v1` — a path Kilo also serves — so its
  caller path stays bare under either gateway join behavior.
- `airforce` is registered as `https://api.airforce/v1`; its caller path stays bare so it reaches
  `https://api.airforce/v1/chat/completions`. Its 4k output ceiling is separate from the model's
  256k input context limit.
- `zai`'s Cloudflare AI Gateway Base URL is configured to `https://api.z.ai/api/paas` with
  caller path `/v4/chat/completions` (verified live: HTTP 200), allowing it to route directly through
  AI Gateway without a shim. OpenCode's free routes were retired after OpenCode permanently gated its
  free tier behind proprietary IDE session tracking (`HTTP 400 MissingSessionID: OpenCode's free tier
  can only be used in OpenCode`). Where a custom provider requires prefix restoration or token injection,
  **`workers/llm-provider-shim`** remains available: it keeps traffic inside AI Gateway's logging,
  pins destinations to an allowlist, fails closed without its secret, refuses upstream redirects
  (`redirect: "manual"`), and returns one opaque 404 for every rejection. Its token lives in the
  registered Base URL path because the gateway strips `cf-aig-authorization` before the upstream sees it.

Because this behaviour is undocumented and can change without notice — and no offline test can
observe it — [`tests/live/test_ai_gateway_contract.py`](tests/live/test_ai_gateway_contract.py)
probes the real gateway weekly from `contracts.yml`, asserting each provider's configured URL
reaches its API and carrying a canary that detects another join change before it becomes a
production routing failure.

Configuration: `CLOUDFLARE_ACCOUNT_ID` + optional `AI_GATEWAY_ID` (default `citypods-dispatch`)
derive the standard URL, or `AI_GATEWAY_BASE_URL` overrides it outright.
`AI_GATEWAY_AUTH_TOKEN` supplies the `cf-aig-authorization` header an authenticated gateway
requires — but it is not itself a fallback condition. A configured gateway (base URL + slug both
present) with no token still routes through the gateway, just without that header: correct for a
gateway that doesn't require auth, and a genuine misconfiguration otherwise, surfacing as the
gateway rejecting the call rather than the provider seeing it. Set both together, as the four
direct-calling workflows below do. Provider credentials are unaffected either way — they're
unchanged and still sent per-route, since the gateway does not hold them. `llm-compat-probe.yml`
deliberately has no account id wired, so it keeps probing raw provider endpoints.

Gemini Live is not part of the R5 batch route: it is a persistent real-time multimodal/WebSocket model and
does not match the current structured JSON batch contract. Gemini 3 Flash Preview is also excluded from the
first high-volume R5 route because its account limit is too small. Both may be revisited for their intended
low-volume or real-time uses.

#### Task-to-Model Selection Matrix for New Verbs

When implementing or tuning LLM pipeline verbs, select candidate models based on task characteristics:

1. **Full-Meeting Summarization (`summarize`):** Requires massive context ($\ge 128\text{k}$) and high narrative coherence.
   - *Primary Candidates:* `mistral/mistral-small-2603` (256k context, 119B MoE), `gemini/gemini-3.5-flash-lite` (1M context), `meta-llama/llama-3.3-70b-instruct`.
2. **Civic & Topic Classification (`tag`):** High-volume, short prompt with rigid ontology outputs.
   - *Primary Candidates:* `google/gemma-4-31b-it` (29k RPD free capacity), `google/gemma-4-26b-a4b-it`, `gemini/gemini-3.1-flash-lite`.
3. **Structured Agenda Extraction & Crosswalk (`chapter_titles` / `agenda_crosswalk`):** Requires 100% strict JSON schema compliance and zero table-structure hallucination.
   - *Primary Candidates:* `mistral/devstral-2512`, `mistral/mistral-medium-latest`.
4. **Key Soundbite & Quote Selection (`soundbite-select`):** Requires speaker intent nuance, context bounding, and editorial judgment.
   - *Primary Candidates:* `mistral/mistral-large-2512`, `meta-llama/llama-3.3-70b-instruct`, `openrouter/nvidia/nemotron-3-ultra-550b-a55b:free`.
5. **High-Volume Backfills & Reprocessing:** Requires sub-cent token pricing or massive free quotas.
   - *Primary Candidates:* `google/gemma-4-31b-it` (Free), `deepseek/deepseek-v4-flash` via SiliconFlow ($0.049/M input) or DeepSeek Prompt Cache ($0.0028/M input).

- **Workflows** (`.github/workflows/`): `ci.yml` (ruff + pytest on PR/push), `preview.yml` (per-PR
  downloadable site preview), `deploy.yml` (**render-only** Pages publish on `main` push; retries
  `actions/deploy-pages` up to 3× with backoff on GitHub's own transient deploy failures),
  `search.yml` (bounded static-search index build, 4h, staged as an artifact and published by
  `deploy.yml`; own `pages-search` group so a multi-hour build never holds the `pages` slot),
  `audio.yml` (preflighted dynamic source-sharded audio materialization, 4h cron; own `audio` concurrency group),
  `asr.yml` (shared-ledger faster-whisper pull workers, every 5h; own `asr` concurrency group) — the
  two heavy record-writers, with `audio.yml` still a `--shard K/N` × `--lane` matrix while `asr.yml`
  runs identical `compute run-internal-worker` slots after a reconcile/manifest-rebuild job,
  `modal-deploy.yml` (path-scoped deploy of the
  Modal pull worker from `main`, protected by the `modal-production` GitHub Environment; Beam Cloud
  was decommissioned 2026-12-18 and its deploy workflow removed),
  `llm-provider-shim-deploy.yml` (path-scoped test/deploy for `workers/llm-provider-shim/`, the
  URL-rewriting shim described under "AI Gateway custom-provider routing" below),
  `llm-dispatch-v2-worker-deploy.yml` (path-scoped test/deploy for `workers/llm-dispatch-v2/`, the
  SQLite-Durable-Object-coordinator dispatch Worker from
  [`review/44`](review/44-bounded-bundled-llm-dispatch.md) and the only LLM dispatch transport),
  and its authenticated `GET /v2/stats` probe records the last scheduled-claim outcome in the
  coordinator's single `scheduler` row. The probe reports bounded daily reason counts, candidate
  rejection counters, route/provider concurrency rejections, and current leased counts, while an
  empty scheduled claim emits the same reason as a structured Worker log. This makes an idle cron
  distinguish global lease ceilings from route capacity or provider concurrency without a live
  provider call.
  `kaggle-asr.yml` (review/73: hourly harvest, six-hourly dispatch of one Kaggle GPU T4 x2 kernel
  run; the kernel decodes with the unchanged batched recipe and sends each result through the
  `kaggle-ingest` Worker, deployed by `kaggle-ingest-deploy.yml`, into R2 staging; the harvester
  validates, promotes to the final content-addressed keys and adopts through the existing worker
  path; the kernel downloads and decodes on separate threads ahead of the GPUs, hands each free
  GPU whichever item is decoded first, and holds decoded audio in tmpfs under a memory budget
  (review/73 §4.4). Inert until the `KAGGLE_ENABLED` repository variable is set after the manual
  `kaggle-canary.yml`; weekly quota is a `cycle: weekly` budget in `compute/budget.py` plus
  `kaggle quota`),
  `asr-worker-report.yml` (storage-only Modal/Beam/GitHub ASR completion, budget, and memory report; no GPU
  provider calls), `audit.yml` (daily feed-health → GitHub issues; on creating a new
  consolidated `unexpected-body` issue, dispatches `remedy-unexpected-bodies.yml` for it),
  `remedy-unexpected-bodies.yml` (classifies that issue's findings, applies what survives
  validation, and opens a PR; workflow_dispatch-only — see the trust-boundary note below for
  why it does not also listen for `issues: opened`), `remedy-interactive-recovery.yml`
  (hourly: resumes one timed-out interactive classification whose queued Worker result is ready),
  `commands.yml` (the `/remedy`
  slash command that re-dispatches it for an issue that grew rows after its first pass),
  `contracts.yml` (weekly live endpoint contracts), `asr-bench.yml` (manual ASR benchmark), `audio-integrity.yml` (daily rotating,
  wall-clock-bounded audit of trusted content-addressed audio pointers — full catalog sweep
  monthly), `audio-gc.yml` (**"Storage reclaim"**, weekly —
  the unified reclaim policy, GH#496): reconciles the R2/B2 lifecycle rules, runs the orphan GC
  (a scheduled run **auto-deletes only the double-confirmed subset** — orphans seen across ≥2 runs past
  `defaults.orphan_quarantine_days`, tracked in `state/orphan-ledger.json`; full deletion still needs a
  manual `apply=true` dispatch from `main`), and runs the **resurrection watchdog** — every delete is
  logged to `state/reclaim-log.jsonl` with a `recover_by` deadline and, if a live record references a
  still-restorable reaped key that is still missing from storage, opens an issue to restore the B2
  version before it purges (a key written again since its delete is not reported).
  The manual `prune-duplicate-uids.yml` removes duplicate records of one recording: it first moves
  work only the duplicate holds onto the kept record (`citypods/duplicate_carry.py`, re-filing
  transcripts under the kept UID), keeps any record whose timed work fits a different cut, and
  archives each removed record under `state/archive/pruned-duplicates/`, whose non-audio files the
  orphan GC treats as referenced. With `--resolve-unlisted-dups` it also resolves a duplicate pair
  with no live listing hit, keeping the record with the most retained work (ties: lowest UID).
  It also lists the removed UIDs under `state/archive/pruned-uids/`
  for 14 days: the merged record push drops a listed UID that the remote no longer has, so a run
  holding an older snapshot cannot restore it. Each kept record lists the UIDs it absorbed
  (`absorbed_uids`), and a push whose copy lacks one keeps the stored record whole, so that run
  cannot undo the moved work either (anything it made for that record is redone later). The prune therefore does not wait for other writers,
  and runs in its own concurrency group rather than `audio`.
  The manual `reparse-legacy-minutes-rosters.yml` (`scripts/reparse_legacy_minutes_rosters.py`,
  apply only from `main`) applies the archived stale-roster repair (stored minutes text only, no
  fetch or OCR) to records with an older `minutes_roster.status`: it re-parses when usable,
  otherwise clears stale roster and votes and marks `unverified@<current parser version>`, and
  restamps the completion marker. It writes under the per-source record write lock against a fresh
  remote snapshot; scoped merges keep remote's minutes blocks, artifact links, and `minutes_text`
  marker when remote has a newer roster parser version, so a stale audio snapshot cannot undo it.
  Opens/updates one rolling reclaimable-orphans issue + `orphans.tsv` artifact.
- **Tests** run fully offline against recorded fixtures; feeds have byte-for-byte snapshot tests.

## Provider notes & gotchas

Hard-won facts that bite anyone adding/debugging providers:

- **Granicus discovery is archive-first.** `ViewPublisherRSS.php` is hard-capped at 100 items per
  view; `ViewPublisher.php` is its uncapped native archive, so `GranicusProvider` derives archive URLs
  from the configured RSS view IDs and never fetches RSS at runtime. This preserves the existing
  provider/source-key and Granicus clip identity while adding historical recordings and native
  Agenda/Minutes links. One recording listed under several `view_id`s is deduped across views by
  clip identity (`host`, `clip_id`), keeping the first view's row (GH#3399). Some tenants repeat
  each name in a hidden "video only" link, which the archive parser skips; labels stored while it
  was read twice still match the single name (`bodies.undoubled`), and `pin_persisted_uids` keeps
  the record served under the doubled name. Optional explicit
  archive URLs cover a tenant whose public shape differs.
  The view-cap audit returns no finding for archive-first sources; calendar companions remain separately
  configured, verified sources for agenda-only records and archive-missing clips (R11).
- **Granicus archive pages carry no reliable `ETag`/`Last-Modified`**, so `detect_change` returns
  `None` and the incremental-build content hash in `state.py` performs the actual unchanged-work skip.
- **Swagit serves a "Carmel, IN" placeholder page for unknown subdomains** — a false-positive trap when
  probing/discovering. Cross-check the returned locality against the requested city before trusting it.
- **Swagit `/videos/{id}/download` is broken for older meetings.** The 302 presigns only the bucket
  *prefix* — no object key — so ffmpeg fails (age-correlated across the Dallas archive; the presign is
  freshly minted each call, so it is **not** URL expiry). `resolve_media_url` detects the keyless
  redirect (`_s3_object_key()` empty, issue #120) and falls back to the per-agenda-item `dfile` MP4
  segments scraped from the `/videos/{id}` page JSON (multi-segment meetings go through the #122 concat
  planner). Newer meetings return a proper keyed object and are fine. Details in `swagit.py`'s module
  docstring.
- **A migrated Swagit recording can have three copies.** The download bucket, Granicus's file
  archive (`archive-video.granicus.com`) and the HLS stream the video page plays
  (`archive-stream.granicus.com`) are tried in that order; only when all lack it is it removed. The
  stream is used unless the archive is readable: GitHub runners are refused the stream (403), which
  is never read as removed, while the archive's answer to them varies between requests. The
  stream copy is verified by decoding it, because ffmpeg skips failed segments and exits 0, and a
  copy that fails the check is never encoded straight from the URL. Where the relay is
  configured and serves the stream's URL shape, the source cache never reads it directly and fetches it through the Granicus
  Worker (`granicus_stream.py`), 15
  length-prefixed segments per request. That relay stops while the Cloudflare account is above 90%
  of the straight-line pace through its shared daily request allowance, which defers the recording.
- **A publisher can replace or trim a video after it is planned.** When an unhosted single-source
  plan cuts past the end of the fetched file, the audio step records `source-changed` and the
  timeline stage plans the meeting again, ignoring its backoff. The source's header must agree with
  the file, unless the file's bytes were verified complete. Hosted audio is never replaced by a
  shorter source this way.
- **Swagit's `/play/{id}/{t}` deep-link is a client-side SPA route** — the server `404`s it on a direct
  `HEAD`/`GET` (even the real chapter-anchor timestamps the watch page links), though it works in a
  browser. It's the correct user-facing format (the watch page's own anchors use it); just don't expect
  a 2xx when probing it. The endpoint-contract deep-link check handles this (`_is_spa_seek_url`).
- **CLI console-script can fail to import the editable package from a script dir** — prefer
  `python -m citypods.cli …` (and `PYTHONPATH=. python scripts/…`).
- **Granicus `DownloadFile.php` 302-redirects to a real MP4** even when the RSS `type` says WMV — that
  legacy type is metadata, not the actual media.
- **The Granicus media CDN `403`s non-browser User-Agents** — this, not signing or rate-limiting, is
  why Granicus audio `403`'d. `DownloadFile.php` 302-redirects to a plain (unsigned)
  `archive-video.granicus.com` URL; that URL serves fine to a `Mozilla/5.0 (compatible; …)` UA but
  `403`s our old bare `citypods/0.1` UA and ffmpeg's default `Lavf/…`. The fix: `USER_AGENT`
  (`http.py`) is browser-compatible, and `media.py` passes it to ffmpeg/ffprobe via `-user_agent`.
  *(History: PRs #245/#250/#251 misdiagnosed this as a signing/rate-limit problem — their tests
  mocked a **signed** redirect, so they passed CI while granicus never actually downloaded. The
  `tests/live` **media-fetch** check now truncated-downloads each provider's newest clip through the
  real fetch path, so a UA/endpoint regression fails loudly instead of silently.)* `resolve_media_url`
  still pre-follows `DownloadFile.php` (one redirect resolved in Python, not per ffmpeg process), and
  resolution stays at **fetch time**, never persisted.
- **Source-cache files are not podcast M4As.** The per-run cache stores provider audio as local
  Matroska audio (`.mka`) via stream-copy, preserving source codecs without re-fetching the CDN.
  Final materialization is the M4A boundary: only under-cap AAC is copied into the podcast file; other
  codecs are transcoded to AAC so the iPod/M4A muxer never sees incompatible source streams.
- **Per-host concurrency cap — `requests`, ffprobe, and ffmpeg share the local guard; media reads also
  use distributed leases**
  (`HostRateLimiter` in `http.py`; `DistributedProviderLeasePool` in `provider_leases.py`, issue #39
  follow-up). Sharded `audio.yml`/`asr.yml` (H6b) concentrate many workers on a few sources sharing one
  provider CDN; that burst throttles the tenant (Granicus `403`; Swagit short/truncated responses).
  `HostRateLimiter` caps simultaneous in-flight requests **per registrable domain** inside one process
  (`provider_rate_limits` in `site_config.yml`, currently `granicus.com: 1`) and is acquired by
  `GuardedHTTPAdapter.send`, ffprobe bitrate/duration probes, and ffmpeg fetch paths. The
  `provider_distributed_leases` layer adds **per-slot compare-and-swap leases** around ffprobe/ffmpeg
  media reads (H17 PR6), capping aggregate Granicus overlap across the four audio shard processes
  (reduced to 2 slots by the GH#300 Phase 1 reduction, then deliberately re-raised to 4 on 2026-06-23
  as a concurrency test after H16 disproved the concurrency-causes-403 hypothesis; the operative caps
  must match the declared `provider_audio_concurrency_ceiling` in `site_config.yml` — update both in
  lockstep, or the H16 `concurrency_ceiling` criterion flags the drift). A domain's N slots are N fixed keys
  `provider-leases/<domain>/slot-<i>.json` (`i` in `0..N-1`), each an independent CAS object; a worker
  claims a free slot with `put_cas(if_none_match="*")` or an expired one (a dead owner) with
  `put_cas(if_match=<etag>)`, walking the slots from a per-owner offset so workers don't all collide on
  slot 0. This replaced the earlier write-a-candidate-then-list-and-sort FIFO emulation, whose every
  poll spent an R2 Class-A *list*; the CAS model never lists, spending Class-A only on a claim,
  renewal, or release (waiting is read-only Class-B). The trade-off is the loss of strict FIFO arrival
  order — the contract is the concurrency *cap*, not fairness — and a soft cap that can briefly admit
  N+1 holders on a reap-vs-release race, which is acceptable for a rate limiter. A background thread
  renews the held slot via CAS; on a renewal conflict the holder has over-run its TTL and another
  worker reclaimed the slot, so it stops renewing. Release is an **atomic CAS handoff** — it
  conditionally writes an immediately-expired "released" tombstone with `if_match=<our ETag>` rather
  than deleting, so a holder that lapsed its TTL (a renewal error or stalled thread, not just an
  observed conflict) can never evict a slot another worker has since reclaimed: the `if_match` simply
  fails and leaves their lease alone. (A read-then-delete would race between the check and the delete;
  there is no conditional-DELETE primitive, so the tombstone reuses the conditional PUT R2 is
  validated to honor. At most N tombstones exist per domain — one per slot, reclaimed on next
  acquire.) Payload metadata
  identifies the GitHub run/job that held a stale claim (logged on reap). The pool needs a CAS-capable
  backend (R2 via `RoutingStorage` routing the `provider-leases/` coordination prefix); on a non-CAS
  backend (b2-only / local dev) the distributed layer disables and only the in-process `HostRateLimiter`
  applies. Keys are registrable domains so the Granicus-owned Swagit CDN (`*.granicus.com`) is matched
  by the host the tenant sees. Both `HostRateLimiter` and `DistributedProviderLeasePool`, plus `SourceCache`'s
  per-uid fetch lock, accept an optional `stop` predicate and raise `StopRequested` if it fires
  before the wait acquires its slot/lease/lock — so a worker idle past the run's wall-clock budget
  yields immediately instead of blocking out a full queue/lease cycle. `CommandFfmpeg` and
  `SourceCache` bind `stop` once at construction; `_encode_one`, `SwagitConcatPlanner`, and
  `SilencePlanner` treat `StopRequested` as a non-failure budget defer (retried next run). An
  already-running ffmpeg child on the memory-floor/monitored path (`_run_ffmpeg_popen_monitored`,
  the path production always uses since `audio_ffmpeg_memory_floor_mb` is configured) now also
  honors `stop()` on the same poll cadence as its own timeout and memory-floor checks (audio-
  workflow review, 2026-07-19) — terminating the child and raising `StopRequested` rather than
  polling out its full `timeout` regardless of the run budget. The non-memory-floor `subprocess.run`
  shortcut (only reached when the memory floor is disabled, effectively tests-only in production)
  remains genuinely unpreemptible; only its own `timeout=` bounds that path.
- **Granicus transport telemetry is recorded per tenant (no rate-limit circuit breaker).** Native
  archive paths identify their tenant (`archive-video.granicus.com/<tenant>/…`); tenant subdomains and
  the Granicus-owned Swagit media host receive stable tenant keys under the shared `granicus.com`
  domain. For each configured domain (`provider_transport_telemetry_domains`) the Audio lane counts,
  per tenant, direct-fetch success/403, Worker-fallback attempts/successes/failures, and truncations,
  and folds them into the H16 acceptance report's `transport` criterion. This is observational only —
  it never defers or gates media work. The storage-backed *circuit breaker* that used to trip / park /
  canary-recover here was removed in GH#353: it never tripped across Audio runs #51–#56 (the runner
  403s were shared GitHub-egress IP reputation, handled by the Worker, not request-shape or concurrency
  throttling), and aggregate load is already bound by the provider-lease ceiling and per-episode
  materialize backoff. Rollback to direct-only stays config-only (unset the two `GRANICUS_PROXY_*`
  secrets).
- **Swagit tenant-page fetches get the same Worker-fallback treatment as Granicus media, on a
  different host class.** `SwagitProvider.fetch_episodes`'s `<tenant>.new.swagit.com/views/...`
  GETs are a different fetch path than the Granicus-owned Swagit *media* host above — one that the
  Granicus Worker's fixed `archive-video.granicus.com` origin and MP4-only path validation can't
  cover. Diagnosed via paired local/GitHub-Actions probes (review/11 "Swagit list-page Worker
  fallback"): GitHub Actions egress returns a consistent `403` (`server: awselb/2.0`, an AWS load
  balancer) from every known Swagit tenant's list page while the same requests succeed from a
  residential network under heavier load. `workers/swagit-list-proxy` is a narrowly-scoped sibling
  Worker (bearer auth, tenant-hostname allowlist, narrow list/video/download path shapes, and a
  bounded `page` query param only for list pages). Download redirects are returned but never
  followed inside the Worker, preserving the provider's explicit SSRF validation of `Location`;
  `citypods/swagit_proxy.py`'s `get_with_worker_fallback` wraps the list-page GET with the same
  direct-first, single-Worker-attempt-on-403 shape for list, chapter/video, legacy-segment, and
  download-resolution requests, re-validating both the direct and Worker-proxied
  URL through the SSRF gate immediately before each request (a redirect target — or a Worker origin
  validated only once at construction — is not implicitly trusted just because an earlier point in
  the call chain checked it). Unset `SWAGIT_PROXY_BASE_URL`/`SWAGIT_PROXY_TOKEN` is a no-op. No
  per-tenant transport telemetry yet (`SwagitProvider` methods don't take `ctx`, unlike Granicus's
  ffmpeg call sites).
- **Planner throttles are the materialization attempt; Audio does not immediately repeat them.**
  `TimelineStage` can fetch provider media through `SilencePlanner`/`SourceCache` before `AudioStage`.
  A typed 403/429 there records one episode materialization attempt/backoff and halts that episode's
  remaining audio-stage chain, so AudioStage does not re-issue the same provider request that run.
- **Manual Granicus probes share Audio's workflow queue.** `granicus-probe.yml` uses the same `audio`
  concurrency group with cancellation disabled, then verifies no active/queued Audio run before
  touching provider media. Its low-volume transport mode alternates curl/ffmpeg ordering against the
  same archive objects, captures selected redacted HTTP timing/range metadata, and can prove one
  size-capped curl download through local ffprobe/ffmpeg. Its sustained mode retains the
  request-count/volume/cooldown/concurrency matrix. Its gated `worker` mode compares direct access
  with an authenticated Cloudflare Worker on the same GitHub runner, can prove one Worker-streamed
  file through local ffprobe/ffmpeg, and can optionally run one full Arlington/Pflugerville source
  through the production source-cache plus speech-mastering recipe. A Worker HTTP 200 that ignores
  Range is reported as access success with `range_unsupported`, not as a failed size cap. The Worker
  hard-codes the Granicus archive origin, requires a
  bearer secret, restricts tenants and tenant-prefixed MP4 names, refuses queries/redirects, forwards
  only range/cache validators, and streams `no-store`; it is not a general proxy. A scheduled Audio
  run therefore cannot slip into any experiment after its isolation check.
- **Native Granicus media uses one direct-first alternate-egress fallback.** Production ffmpeg first
  requests the validated canonical `archive-video.granicus.com` object normally. Only an HTTP 403
  can rewrite that strict tenant/filename input to the authenticated Worker; malformed/query URLs,
  other hosts, and other errors never route through it. The retry remains inside the original
  Granicus local limiter and distributed lease. Each attempt and its outcome are counted per tenant
  in the transport telemetry (`worker_fallback_attempts`/`successes`/`failures`),
  flowing through the per-run summary and cross-shard report merge so activation is measurable. A
  half-set or invalid `GRANICUS_PROXY_*` configuration disables the fallback for the run (warned once)
  rather than turning an already-handled 403 into a shard-aborting error. The bearer header is never
  logged, the Worker endpoint that ffmpeg echoes in stderr on error is scrubbed before any log line,
  and exceptions expose only the original direct command. Official episode URLs and audio artifact
  identity remain unchanged. The "is this file gone?" probe (`http.probe_source_media`) takes the
  same second route: a runner's 403 that does not show the archive's `AccessDenied` is asked again
  through the Worker, so a missing file is not retried as throttling. The probe asks without the
  shared session's retries (a 403 is its usual answer for a missing file) and remembers `ok` and
  `gone` for the life of the process, so a recording costs one Worker request rather than one per
  retry per step.
- **Every scheduled Audio run produces one H16 acceptance artifact after the matrix joins.** Each
  shard records per-tenant direct Granicus success/403 and truncation telemetry alongside the
  Worker-fallback counters, scans its own log for credential-shaped material, and uploads
  only the run event plus redacted scan findings. The `validate-h16` job merges all four shards,
  verifies the operative concurrency knobs against the **declared**
  `provider_audio_concurrency_ceiling` (`site_config.yml`; currently 1 local / 4 distributed — the
  config key exists so a deliberate tune passes while accidental drift between the knobs is caught,
  GH#421 run-#58 follow-up PR #449), and writes JSON plus a GitHub summary. The report is
  observational — `validate-h16` never exits non-zero, so an `identity`/`concurrency` failure shows
  as a report `fail`, not a red workflow run.
  The Audio lane also snapshots every Granicus record immediately after provider/persisted-record
  merge, then verifies post-media stable UID/GUID, official/source URLs, source duration, and
  deterministic content-addressed artifact identity — validating key/spec/url only for an artifact
  this run actually re-materialized, so an artifact retained unchanged across a transient (a
  deferred or upload-failed re-encode, or a reused `legacy` object) is not misreported (GH#353).
  Missing shard or Granicus activity yields
  `insufficient_activity`; transport, identity, concurrency, or secret findings yield `fail`. The
  report is observational and does not gate, mutate, or invalidate audio.
- **All media subprocess surfaces use generic credential redaction.** Before ffmpeg/ffprobe stderr,
  timeout/error payloads, or command arguments can reach a log or higher-level exception, media URL
  query strings are removed and bearer/credential-shaped values are replaced. Host, path, process
  status, and HTTP status remain visible for diagnosis. Worker endpoint redaction remains an
  additional layer because that origin is itself secret.
- **Worker deployment is path-scoped.** `granicus-worker-deploy.yml` runs Worker tests and deploys
  only when `main` changes the Worker source, Wrangler config, or deployment workflow (plus a manual
  dispatch escape hatch). A scoped Cloudflare API token/account ID authenticate deployment. The
  runtime `PROXY_TOKEN` remains Cloudflare-managed and is not copied into deployment CI.
- **The process-local slot is acquired before the distributed lease (issue #342).** The ffmpeg/ffprobe
  guard always enters `HOST_LIMITER` first and `provider_distributed_leases` second, for both
  monitored and unmonitored ffmpeg paths and the ffprobe probe. A thread still queued behind its own
  process's local cap must never already hold a cross-shard slot — acquiring distributed-first let one
  early-starting process's other threads win every distributed candidate while they waited locally,
  starving other shards of capacity they could otherwise use.
- **A throttled media fetch records the per-episode backoff at the subprocess boundary.**
  `_raise_if_rate_limited` classifies a throttled ffmpeg/ffprobe exit (HTTP 403/429) and raises
  `RateLimitedMediaFetchError` so the materialization caller records the normal exponential backoff
  (#120) and the episode retries next run. (A Granicus 403 normally never reaches here — the
  direct-first fetch falls back to the Worker first.)
- **A stored failure is retried once after audio handling changes.** Each failure records
  `records.AUDIO_HANDLING_REVISION`. One stored under an older revision ignores its backoff for one
  attempt, so a shipped fix does not wait up to 30 days. Bump it with any change that could let a
  failing recording succeed. A `missing` or `invalid` verdict whose stored failure is older (back
  to revision 7, `records.VERDICT_RECHECK_MIN_REVISION`) is also rechecked at once, and a recheck
  that finds it still absent restamps the failure so it is not repeated.
- **A failure only the planner can clear re-runs the planner.** `stages._is_timeline_failure` covers
  source-cache/decode failures and multi-part Swagit meetings (`deferred`, `concat-*`), so a
  timeline completion marker cannot strand them (#2781). A failed ffmpeg run is stored as
  `ffmpeg-error` and logged with its exit status and stderr. Silence-cut `aselect` expressions are
  built as balanced trees: ffmpeg refuses a flat chain of about 100 terms.
- **A multi-part meeting publishes without its unreadable parts.** A part that is missing, has no
  audio stream or does not decode is left out once a second run finds the same parts wrong, and the
  meeting carries the partial notice (`confirmed_partial`). At least half the parts, and at least
  two, must read; hosted audio never loses a part on a later check. Each stored failure also keeps
  a short redacted `audio.error_detail`.
- **A multi-part meeting publishes without its unreadable parts.** A part that is missing, has no
  audio stream or does not decode is left out once a second run finds the same parts wrong, and the
  meeting carries the partial notice (`confirmed_partial`). At least half the parts, and at least
  two, must read; hosted audio never loses a part on a later check. Each stored failure also keeps
  a short redacted `audio.error_detail`.
- **`403` is retried as a rate-limit signal** by the shared session (`403` in `_ClampedRetry`'s
  `status_forcelist`): media bytes never go through `requests`, so a `403` a `requests` call sees is a
  provider throttle, not auth — retrying with backoff generalizes the old bespoke Granicus loop.
- **A truncated source fetch is failed, not hosted** (`media.py`, issue #39). A throttled provider can
  return a short response ffmpeg copies and exits 0 on — a 5-second clip of a multi-hour meeting. When
  the feed declares a duration (Granicus/CivicClerk), an encode under 50 % of it is failed into the #120
  backoff instead of being published (Swagit declares none → the concurrency cap is its guard).
  One exception: a Granicus archive file that arrived through the Worker at exactly its declared
  size is how the recording is, so the source cache keeps its short audio and the silence planner's
  partial-recording check judges it against the declared duration (the cached copy is audio only,
  so its container length is no second opinion).
- **`Retry-After` is honored but clamped to 120s** by the shared HTTP session (`_ClampedRetry` in
  `http.py`). A Granicus 429 returning `Retry-After: 3600` once hung the whole build for an hour inside
  urllib3's retry sleep; capping keeps short legitimate backoffs without letting one header stall the run.

## Security boundary

Sources are maintainer-authored today, but the SSRF/abuse boundary is already firm for when onboarding
opens to submissions: https-only, per-provider host allowlists, private/loopback/link-local IP
rejection, bounded redirects + response size, ffmpeg `-protocol_whitelist`, defusedxml parsing. See
[SECURITY.md](SECURITY.md). **Any future LLM output is treated as untrusted** and must never overwrite
official links, titles, dates, or transcript text.

`MAX_RESPONSE_BYTES` only bounds fetches that go through `requests` (feeds/JSON/HTML) — ffmpeg reads
media URLs directly via libavformat, bypassing that cap entirely. `citypods.http.preflight_media_size()`
(issue #497) closes that gap with a `HEAD`/ranged-`GET` check against a separate, much larger
`source_media_max_bytes` ceiling before any ffmpeg process starts; a source that honestly discloses an
oversized total raises `MediaSourceTooLargeError` and is never retried unguarded. An unverifiable size is
logged and allowed through — nothing can enforce a cap on bytes ffmpeg itself will fetch regardless.

Addison's prepared public-input migration (#2009, unmerged) retains the Town Meetings slug/URL
while displaying Public Input. Its 2007 Citizen Advisory recording retains the same UID and audio;
the separately verified educational seminar uses Public Briefings. Five explicit ceremony/event
inclusions leave these podcast projections, with stored records and raw pages preserved.
Zoning Adjustment & Appeals remains one formally combined subscription at its existing URL.
Historical ambiguous recordings retain active census obligations; this does not implement the
separately gated P2 unresolved-episode sweep or claim complete Addison ownership correction.


Addison verified joint subscriptions (#2011, prepared/unmerged): GUID295839 and310072
now join the existing P&Z and CPAC subscriptions; GUID276855 joins P&Z only. Council
canonical search ownership, recording UIDs and audio are preserved. Complete822-record replay
adds exactly three P&Z and two CPAC memberships, with no removals or other feed changes.
Other historical assignments remain active evidence tasks; CodeRabbit requests remain held.


Offline unresolved-recording sweep (#2013) is prepared, unmerged. The committed case register
keeps known historical and false-inclusion cases visible; the CLI reads every cached source
once and reports unmatched raw recordings, assignment changes and missing registered records.
Feed assignments mean selector eligibility under the supplied config snapshot, not verified live
RSS exposure. Sources absent from local cache remain outside this snapshot. No legacy remedy
dispatch or scheduled notification is enabled; P2a model-policy schemas remain independently gated.


Council ownership correction (#2015) prepared/unmerged:25 proved exact aliases replace broad
substrings;549->501 selector replay removes47 P&Z-only work sessions and one ceremony,
preserving all genuine Council/joint memberships, records, UIDs and hosted audio. P&Z search
attribution is corrected where Council previously matched incorrectly. TIRZ stays in Council
until its separate #2017 correction. Registered cases remain open until human merge/deployment.
No audio invalidation, pipeline changes or backfill. Full checks precede push/review.


Bond family correction (#2016) prepared/unmerged: four verified committee recordings gain
Addison: Bond Committees subscriptions with original UIDs/audio. Existing other memberships
are unchanged; canonical search attribution corrects the erroneous unmatched BZA fallback to
Bond. Council recommendations remain Council-only. No audio backfill or stage invalidation.
Cases remain open for human merge and deployed projection verification.


TIRZ ownership correction (#2017) prepared/unmerged: official dated board agenda moves only
GUID394474/UID757ab2a4aaf9bbca from Council to Addison: TIF Meetings. Canonical search
attribution changes accordingly; original raw record, UID and hosted audio remain. After the
Council narrowing,500 original Council selections remain. No audio invalidation or backfill.
The case remains open pending human merge and deployed subscription verification.


### Archive-only publication visibility

Human-approved `archive_only` declarations bind exact UID/provider GUID pairs to an existing
source. They exclude those recordings from feed, browse, speaker and search projections across
that source while preserving raw records, audio and direct meeting pages. Independent official
calendar records remain retained. The policy hash invalidates derived render/search caches on
addition or reversal; audio specifications and processing stages are unchanged. Source-scoped
identity conflicts fail visibly instead of silently hiding an unrelated recording.


September 2016 joint correction (#2025), prepared/unmerged: exact GUID55634 adds Council
while retaining P&Z and UID383dfdfed6140400/audio. Full 822-record ownership replay adds
exactly one Council membership (500 to 501), with no other feed changes. Existing canonical
page attribution becomes Council; participant discovery remains the #2018 redesign follow-up.
Keep the evidence case open until human merge and deployed subscription verification.


Arlington CND #2038 prepared/unmerged: four verified committee recordings receive a dedicated
exact-label feed and leave Council, retaining the All Meetings aggregate and original UID/audio.
No stage invalidation or backfill. Cases remain open until deployed membership verification.
### Archive-only and 2016 joint shipped (2026-10-05)

Implemented in human-merged PR #2024 (archive visibility) and PR #2026 (joint subscription).
Their bounded implementation contracts are frozen. Main `ac0fa4bb` Build & Deploy succeeded.
CodeRabbit substantively reviewed #2024 head `56e2cb8e` with no remaining actionable issues;
#2026 was merged before its substantive review slot, an explicit review gap. No stage/audio
invalidation or backfill. Both joint feeds carry the same original UID/audio; its case is resolved.
The register now has seven open historical evidence cases, rather than eight.

Live verification: six archive UIDs absent from Public Input/Council/P&Z RSS and Public Input
browse. Five direct Public Input archive pages return 200. Luncheon UID35a78fa89c7c5c5c returns
404 at checked Public Input/Council/BZA/Briefings paths; its direct archive route remains unverified.
Public search and its expected manifest return 404; do not claim deployed search verification.
Retain these visibility/access checks and all independent historical content evidence obligations.

Denton #2042 prepared: four verified Health & Building Standards Commission records move
out of Council into their dedicated exact-GUID feed. UID/audio/raw records and Council/Library
joint are retained. Cases remain open until deployed verification; no stage invalidation/backfill.

Denton Library #2045 prepared: two standalone recordings leave Council for Library; the
Council/Library joint joins Library while retaining Council. Original UID/audio/raw records
retained, no stage invalidation/backfill. Deployment verification required before case closure.

Denton TIRZ #2048 prepared: eight standalone board recordings leave Council, six for Zone1
and two for Zone2 dedicated feeds; preserve raw UID/audio. No stage invalidation/backfill.
Cases remain open until deployed verification.

Denton Bond committee #2051 is prepared under the committed review/51 contract: exact GUID
28865 moves from Council to its dedicated feed; raw UID/audio remain unchanged. Deployment
verification is pending; no lifecycle or broader committee-family claim is made.

The Denton bounded ownership feeds are implemented on main through #2043–#2053: Health
Commission, Library, separate TIRZ boards and the exact 2019 Bond committee recording.
The Council/Library joint uses the same UID/audio in both feeds. Existing routing primitives
serve these exact selectors; no runtime or schema change was introduced.

Arlington ETF #2055 implementation is prepared under the exact six-record review/51
contract: dedicated feed, only Council ETF term removed, All Meetings/raw UID/audio
preserved. Deployed verification pending; no standing or dissolution inference.

Arlington's exact Environmental Task Force feed is implemented in #2058 using existing
GUID/body routing; Council omits those six, while All Meetings and raw identity remain intact.

Dallas 2024 Community Bond Task Force feed uses exact GUID/body inclusion for verified recording280220. Council removes only that override; source namespace and original recording identity remain unchanged.

Dallas2024 CBTF feed includes four additional proven recordings by exact original GUID, retaining provider/source/UID/audio identity. Body labels remain metadata; no broad task-force selector is added.

Dallas Economic Development uses complete normalized institutional aliases to separate its
standing Council committee (including proven joint labels) from the independently convened
2024 bond Economic Development/Housing/Homeless Solutions subcommittee. Both use existing
`source.body_exact`; stable-label recurrences route automatically without per-record pins.

Dallas Transportation ownership uses existing complete-label selectors for standing aliases
and the distinct 2024 bond Streets subcommittee; four historic GUID exceptions remain explicit.
Recurring same-label records need no new GUID admission. This changes subscription projection,
not raw source retention, UID/audio identity or stage invalidation. Prepared #2081 retains
independent evidence and deployment gates for case closure.

Dallas2017 bond publication uses source-bound GUID exceptions where the provider reused one
TownHall label for a formal taskforce meeting and two public-input sessions. Exact official
agenda hashes establish the distinction; raw provider labels/audio/UIDs remain unchanged (#2083).

Static search has a separate bounded deployment coordinator (#2084), owned by `search.yml` since the
search/deploy split: that workflow renders its own same-run inputs, then reads hosted sidecars
without provider refresh or record/storage writes, preserving prior public bytes on deferred/error
builds. It never publishes — a completed index is staged as an artifact and `deploy.yml` is asked to
publish it, overlaying it before rendering so a two-hour-old render can't overwrite a newer site and
index plus content go out together. Every publish resolves the index from the newest successful
search run rather than trusting the evictable `build-state-` cache, so eviction can't drop search
from the site. The 120-minute indexing budget and the 180-minute job ceiling around it apply to
`search.yml` alone; it persists its resumable checkpoint explicitly, so an upload or dispatch
failure after indexing never discards the run's progress.

Fort Worth EMSISD Board participant feed reuses the existing Granicus source and exact joint
institution label. Council ownership and original whole recording UID/audio are preserved.

Dallas 2024 bond Flood Control and Storm Drainage uses the existing complete institutional
label selector, admitting stable-label recurrences without GUID pins. Original source records,
UIDs and audio remain unchanged (#2089).

Search publication checkpoint (#2087): the independent search job restores and saves
.citypods-search-checkpoint with resumable working shards/cache and separate last-complete
search output. Deferrals retain completed-source progress and overlay only complete search files
on current rendered pages; non-search pages remain fresh. Storage remains read-only, with the
existing 20-minute indexing ceiling and no stage-version or backfill change.

The Fort Worth #3814 clarification in #2107 is a feed-local `publication_notes` config projected
onto shallow episode copies only after exact UID/provider-GUID validation. It renders separately
in RSS rich notes and raw meeting pages; the provider title, description, source record, UID and
audio are unchanged. The note participates in feed/page render hashes only when present, never in
audio hashes or persisted episode records. A present UID with a mismatched provider GUID returns
an error before replacing public output; a not-yet-present UID remains unannotated.

### Bounded search within-source checkpoint (#2173)

The existing private working search cache retains processed UID documents (including null
results), each tied to exact durable record inputs. Source-level policy hashes bind feed
configuration, base URL, archive policy and publication selection. Routine additions or record
changes reprocess only affected records; policy changes invalidate partial source progress.
Completed sources retain their per-record entries for later edits. The wrapper persists working
cache on graceful deferral, while public manifest/page publication still requires a complete build. The action
summary reports interrupted source, records and completed sources and explicitly distinguishes
a missing complete index from retained complete publication. Storage stays read-only.

Search record reuse also persists after source completion and unchanged whole-source cache hits.
The private `partials` map retains per-UID input hashes/documents for completed sources; subsequent
source edits reuse unchanged meetings, remove stale entries and convert only changed/new records.
Existing view/archive-policy invalidation and complete-index publication rules still apply.

Search-page engine/manifest URLs use origin-relative paths, including configured base paths.
On HTTPS pages, the client upgrades existing same-host HTTP shard URLs to HTTPS; old published
manifests remain usable without index regeneration. Other-host URLs are unchanged.


Reviewed remedy policy foundation lives in `citypods/remedy_policy.py`. Feed config validates
optional reviewed provenance with dependency-free helpers in citypods/config.py, reused by
the policy module; `RemedyConfig.policy_templates` references
its strict template model and defaults to empty. Immutable source-local policy/template indexes
serve the existing remedy guards and future onboarding callers. Typed supplied official proof
packets reuse P1 evidence-reference and recording schemas, bind exact city/source/name/GUID and
require available-history/case references; missing or contradictory proof remains unresolved.
No evaluation gold, models or network data are loaded implicitly, and no templates are activated.
Legacy policy declarations retain their guarded behavior and unversioned status.

### Opt-in source body coverage (implemented in #2215, issue #2216)

`remedy_policy.replay_coverage` exposes immutable replay rows and separate configured/verified
counts. `audit.collect_body_coverage` supplies retained records and fresh metadata from the audit's
existing provider fetch. `audit_feeds --body-coverage-report PATH` writes a source-scoped JSON
snapshot with material hashes and unknown completeness. This report path does not synchronize
or save state, inspect audio sidecars, alter feed definitions, or reconcile GitHub issues.

The body coverage report identifies its local state snapshot and warns that unsynchronized
state can omit retained history. Completeness stays unknown; selector counts are not publication
counts or official proof. Retained exclusions and publication filters are separate projections.

### Decision memory foundation (review/51 P2c1, shipped #2231)

`citypods/remedy_ledger.py` validates immutable source-local decision events and reconstructs
causal histories offline. These pure helpers perform no IO. The shipped P2c2a persistence (#2237)
helpers append verified events under the existing remedy maintenance lease and reconstruct only
explicit source prefixes through the existing storage API. They are not wired into scans or
production callers. Existing objects are validated rather than overwritten; invalid history or
failed reads stop reconstruction. Events stay on B2; lock ownership requires R2 CAS support.
Actor and approval references are provenance claims, not authentication. Contradictory branches
remain blocked until an explicit reconciliation; retries retain provenance while folding once.
Keep-watching outcomes remain pending. Later trusted persistence and audit integration will
attach new related meetings and avoid asking again when related evidence is unchanged.


Prepared review/51 trusted actions validate dedicated structured comments against fresh,
trusted GitHub author/permission responses and source-local replay context. Their recorder loads
history under the existing remedy lease and retries the original delivery without duplicate
writes. No workflow invokes these helpers; API authenticity belongs to the trusted caller.


Prepared remembered-decision comparison is a local report mode in `scripts/audit_feeds.py`.
It reads complete events, explicit reviewed city/source/body case projections and baseline/current
proof packets. It recommends review for new pending recordings or substantive proof changes;
unchanged watch cases recommend quiet. Missing evidence/history remains visible. The mode runs
before config/provider/storage/GitHub setup and writes only its requested report. It neither
projects aliases automatically nor changes recurring alerts; both integrations remain separate.

Review/51 admission preparation: existing direct-route reasoning controls can now declare high/max
in the compiled catalog; controls are applied only when a job explicitly requests a supported
level. Current production lanes do not set those levels. The evaluation lane keeps strict physical
route allowlists and shared CAS quota accounting; missing storage prevents provider calls.
Grounded holdout answers remain separate from model-visible inputs and do not activate admissions.

Local review/51 qualification CLI (prepared #2251) can publish immutable per-job observation
files and explicitly resume matching completed case/configuration pairs. Frozen input context
is checked before reuse. Read-only daily-cap preflight reserves retry headroom conceptually;
actual reservations remain owned by the existing CAS scheduler. No model activation is implied.

The review/51 evaluation lane can explicitly request NVIDIA Kimi K3 maximum reasoning through
its compiled capability metadata. This adds no production default or model admission; local
qualification uses the same shared CAS accounting and frozen evaluation provenance.

The varied P1 evaluation comparison was narrowed by maintainer decision on 2026-10-13 to
six models (678 questions), excluding Gemini 3.7/3.8 and Astra from future calls and aggregate
scores while retaining their immutable history. Per-case daily retry limits remain unchanged.

The independent body-selection evaluator under
`evals/remedy/results/body-selection-2026-10-13/` uses a separately frozen 60-recording
packet, opaque IDs, input-only evidence/taxonomy, and evaluation-local multi-feed answers.
Its controller shares the older evaluation call lock, preserves round/attempt limits and
quota headroom, and never reads gold. Explicit offline scoring keeps existing-body feed
choice, publication controls, and insufficient-proof guardrails separate. No production
model or feed activation follows from these historical challenge results.

The body-selection evaluator can explicitly prioritize a concurrently running older
comparison with persistent two-to-one contested call allocation. Failed submissions
count as slots; idle/cooldown reservations are borrowable, while changed or stale older
controller state holds new calls. The shared provider lock still prevents overlap, and
all existing quota, retry and original-deadline checks remain in force.

The body-selection challenge now has eight approved logical models after adding
existing Groq GPT-OSS120B and Qwen3.8 routes at explicit high reasoning. Capability
copies are evaluation-only; production catalogs remain unchanged. Persisted model
set migration adds120 pairs while retaining old results and the original deadline.
Groq execution checks local and Worker daily-token debt with production headroom,
and saves actual submitted controls and returned usage alongside immutable answers.

PR #2508 bounds per-purpose LLM queue depth through a partial SQLite index on queued jobs'
purpose. Admission counts seek that index rather than scanning other lanes. Ingress, lease and
cleanup row reservations include its additional writes; runtime billed-row accounting remains
authoritative. Moments candidates use feed body filters over shared archives, prioritize meeting
family before the configured backlog policy, and persist each source once.

H15 evaluation deduplicates shared-source sample identities before applying its batch limit.
Generated candidates retain local transcript/word references for scoring alongside their published
review URLs. Each sample has a ten-minute POSIX signal budget (native inference may delay delivery);
completed raw events and rollup evidence are saved incrementally. Rollup evidence has two stores —
an R2 CAS ledger that serializes concurrent writes and a B2 mirror that survives R2 expiry — so
every read is their union and every mirror write is a merge-push, never an overwrite of whichever
copy the current runner happened to pull; `transcript-quality merge-ledger` repairs evidence that a
B2-only evaluation run left in the mirror, `package-review` refuses a non-CAS store, and the review
resolver can target explicit issue numbers for a decision checked on an already-closed issue. The
Actions timeout remains the outer bound. Judge-audit scoped sync paths are relative to the state root; packaging owns items and
ingestion owns answers. Dispatch pause/resume/status transport failures retry once, while admission
and reservation remain single-attempt. Retirement failures expose only safe operation/status/error
categories, preserving exclusive-control verification before any removal.

Sibling quote policy (maintainer clarification, 2026-10-20): a parsed, structurally valid
sibling decision remains usable when its quote is missing or invalid. Quote checks remain
quality signals in reports and evaluation artifacts; they do not veto sibling decisions,
probe accuracy, stability comparisons, or disagreement selection. Adjudicator decisions
retain their evidence requirement. This applies to existing stored sibling rows on read;
it requires no packet re-submission and does not invalidate JEV records. Required typed
answer fields and valid option/grade bounds remain mandatory.

Using those stored sibling decisions can expose additional disagreements to the normal
adjudication selector after deployment. Stored sibling judgments remain in place. Normal
collection/replanning of unfinished questions can produce revision-3 packets when legacy
replies omit required answers. This local change has launched no production adjudication jobs.

P3 accepts one maintainer-approved returned-model alias: requested
`z-ai/glm-5.3-flash-free` may return `zai-org/glm-5.3-flash` only on
`orcarouter_zai_glm_5_3_flash_free`. This identity policy applies to report-only/live checks,
binds into runtime evidence and preserves the actual returned ID; it grants no admission.

The selected P3 remedy role plan's concise prompt revision sends source evidence once per
adjudicator. Gemini receives one A/B proposal pair; JEV receives one choice instruction plus
one evidence object. Legacy prompts remain readable/unchanged. JEV recipes include changed
instruction/data identity, and runtime qualification binds the context builder and revision.
The same shared factories generate evaluation and runtime payloads; the Python reevaluation
builder records frozen inputs/hashes and audits duplication offline. This does not admit any
role or authorize publication; current manual authority is separate. See review/51 and
`evals/remedy/qualification/runtime-v2/README.md`.

The selected remedy plan is `flash-deepseek-human-v3`: Flash and DeepSeek only. Validated complete
agreement can propose a human-reviewed PR; disagreement or a completed contract failure becomes
a human issue candidate. Request-bound terminal observations use explicitly unverified identity
and never fabricate votes. Capacity, transport and unknown-intent errors propagate without a
permanent failure observation; deferred handles remain pending and cannot be resubmitted blindly.
Local intent, receipt and observation JSON is published atomically with exclusive creation.
No Gemini/JEV inference is required. Earlier four-role plans and their legacy input hashes remain
replayable.

The maintainer authorized bounded production PR/issue creation. Config selects `manual` / `live`
with exactly Flash and DeepSeek. A hash-bound manual-review authorization permits these proposers
without claiming general AA or holdout qualification. Runtime/policy/evidence changes fail closed;
ordinary qualification remains unchanged. Existing budgets, freshness checks and R2 CAS remain.
Qualified alias types stay empty and remedy PRs require human merge. Authorization does not itself
establish a successful deployment or completed production cycle; review/51 owns operational status.

Terminal dispatch failure markers may include bounded, text-free outcome, status, route, model and
attempt diagnostics. Exhausted tag-marker resets archive the previous marker and assign a fresh
retry generation, so existing completed artifacts remain valid and a reset cannot replay a failed
Worker idempotency key. Deploy both the producer and dispatcher before applying such a reset.

Reference-only provider chapter candidates are generated offline by
`citypods/reference_chapters.py` using agenda outline markers. A separately persisted mapping keyed
by provider chapter identity can be projected by `episode_public_chapters` only with its explicit
`reference_chapter_overlays_enabled` site setting; it defaults off and is enabled in production
since 2026-12-17 (GH#2859). Provider chapter data remains
canonical. When enabled, newly extracted accepted agenda text builds candidates in the audio lane;
reused artifacts are not reprocessed. Candidate uniqueness is not
precision; independent review is required before activation. No pipeline backfill is triggered.

Agenda-grounded titles for provider chapters (review/62 §12.2) are written by the `chapter-titles`
lane (`ProviderChapterTitlesStage`, `citypods/provider_chapter_titles.py`) into their own lane-owned
block, `ep.provider_chapter_titles`, keyed by `chapter_id`. The lane is window-first (review/62
§14.15): code cuts each chapter's own agenda item text (`citypods/chapter_title_window.py`; it
stops at the next line any chapter claims and covers every item of a multi-item chapter, review/62
§14.31), and
the model only titles that text. It never searches the agenda, so it cannot pick the wrong item; a
chapter the agenda lacks is titled from its provider title. Each job is pinned to one model, and a
chapter whose answer fails the window checks (short title over 45 characters, clipped, an invented
outcome, or a name or number not in the item text) is sent to the next model of the lane's
ordered `models`. It keeps its provider title only when every model has failed it.
The stage is source-scoped (`_SOURCE_STAGE_NAMES`): one call per source builds one bulk
`dispatch_job_batch` for every meeting it has work for, not one enqueue request per episode.
Generation is behind `provider_chapter_titles_enabled`, on since 2026-12-02: the
`chapter-titles` workflow runs on odd UTC hours, fired by the dispatch Worker's producer trigger
with a GitHub schedule fallback. Every rejected answer is kept with its rejection
(`failures[cid][i].answer`: titles, ungrounded words, whether the chapter had agenda text, an
excerpt; review/62 §14.27) so fallbacks can be studied; it is never served. The Title Case
grounding rule measured in shadow (§14.20, GH#2966) was not adopted and its monitor removed. Behind `provider_chapter_titles_bundle_meetings` (on since
2026-12-03, review/62 §14.21) the stage packs several meetings' new jobs for one model into one
request (`build_bundle_job`, at most 30 chapters and 40,000 prompt characters, a meeting once per
bundle); chapter ids are namespaced `uid|chapter_id`, each member's entry carries the shared recipe
with `bundle: true`, and a stored bundle answer is applied without a rebuild. Serving is behind the
same `reference_chapter_overlays_enabled` flag (enabled 2026-12-17), and a validated standard title
takes precedence over the reference overlay. The M4A embeds provider titles only.

The one chapter renderer (review/62 §13.3–13.5, `citypods/embedded_chapters.py`) runs in the audio
lane after `materialize_audio`, behind `embedded_chapter_overlays_enabled` (on since 2026-12-06;
serving on since 2026-12-17). Its
**encode gate** passes an episode with provider chapters only when the `chapter-titles` state is
current (agenda artifact, `chapters_hash`, prompt and pipeline version) and completed. Each
chapter uses its LLM short title (at most 45 characters); a chapter every model failed or declined
(`provider_fallbacks`, an abstention, an overlong short title) uses `fallback_short_title`, the
provider title in headline case cut to 44 characters plus "…" (review/62 §14.19), so no episode
is held back by one chapter. There is no timeout fallback; gate counts by state and reason are on
`/admin/status`, with chapter-level title sources over finished episodes (`chapter_titles`: `llm`,
`position_only`, `provider_fallback`, `abstained`, `invalid_short`, plus fallback and position-only
shares; review/62 §14.30 item 6) so a title-quality regression is not hidden by episode completion,
and the served MP3 encoder/bitrate mix (`mp3_by_format`, e.g. `flame:64`, `lame:96`) so the
FLAME 64 kbps rollout shows its progress.
A transcript-window tier (`citypods/chapter_title_transcript.py`, review/62 §14.30, enabled
2026-12-22 via `provider_chapter_titles_transcript_fallback_enabled`, GH#3270) retitles fallback
and position-only chapters from their transcript section; its titles count as `transcript`.
Chapter art (`citypods/slide_art.py`, review/62 §13.7) is square 1400 px opaque JPEG drawn from each
stored slide at `slides/<uid>/sq2-<hash>.jpg`: the top and bottom bands continue the slide's own
background colour when it is one colour (a thin header or footer strip of another colour does not
count), else bands washed out from the rows beside them; capture junk rows are cropped first. Slides under 10 s and
repeats are skipped; art identity comes from the slide's content address, so a new slide set retags
the MP3 without a re-encode.
A passing episode's hosted M4A is transcoded once to MP3 (`<m4a key stem>-ch<chapter set>.mp3`,
stored in `audio.embedded` with the chapter plan, encoder (`lame` or `flame`) and bitrate (`kbps`)
it embeds, and kept live by `referenced_audio_keys`). Each transcode is limited to a twelfth of
the recording's length, between 20 and 100 minutes (`transcode_timeout_seconds`), so a hung
encoder cannot outlast the audio step's tail; a timeout is recorded and retried after 24 hours,
still with the configured encoder (no LAME fallback for a FLAME timeout; maintainer decision
2026-12-25).
The bitrate is
`embedded_chapters_mp3_kbps` (64 in production since 2026-12-21, default 96; separate from
`audio_max_kbps` so the M4A recipe does not change); the default LAME/96 key payload is
unchanged, while a different encoder or bitrate folds into the chapter-set hash so old MP3s
keep serving until replaced. `embedded_chapters_flame_enabled` (true in production since
2026-12-21, default false) passes ffmpeg's `-flame 1` on the pinned Clang FLAME bundle (built
from `FLAME_REPO` at `FLAME_COMMIT`; currently our fork's fix for an encode that never finished
after very quiet audio, marcoarment/flame#9); every
existing 96 kbps LAME MP3 is replaced newest-first under `embedded_chapters_per_run`, and old
objects are left to `audio-gc` after the orphan quarantine. The served encoder/bitrate mix is
on `/admin/status` (`mp3_by_format`). The plan is the C4 layout: agenda `CHAP` frames span to the next agenda
start and are listed in the top-level `CTOC`; slide entries (`<title> - s<n>`, from step (d) art)
nest outside it; `APIC` where art exists (`citypods/id3_chapters.py`, ID3v2.3). When titles reset
the current MP3 keeps serving, and once they finish again over the same audio it gets one tag
rewrite. Serving (MP3 enclosure as `audio/mpeg`, the sidecar rendered from the stored plan with
titled chapters only, and the agenda TOC appended to `<description>` and `content:encoded`) also
needs `reference_chapter_overlays_enabled` (on since 2026-12-17). Hosted enclosures advertise
`audio_bytes` as their `length`.
