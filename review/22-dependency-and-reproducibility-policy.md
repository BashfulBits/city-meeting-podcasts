# 22 — Dependency Pinning & Update Policy

> **Status:** Shipped (living policy). Executes the `review/11` Phase-R item
> *"Runtime/dependency maintenance automation"* (ROADMAP R9). Tracked by the umbrella issue for
> GH#498 (HF model revisions), GH#734 (SHA-pin GitHub Actions), and GH#804 (Renovate maintenance).

## Why this exists

This project's identity model is **content-addressed and pipeline-versioned**: an artifact's storage key
is a hash of its *recipe*, and a stage only re-processes when its version bumps (see `AGENTS.md`
"pipeline-version bumps", `ARCHITECTURE.md`). That guarantee is only as strong as the **inputs** to the
recipe — the ffmpeg build, the Python inference libraries, the Whisper model bytes. If those drift
silently, two runs (or the GitHub-Actions runner vs. a Modal/Beam worker) can produce different output
while the store still treats them as the same recipe.

Before this policy the repo had reproducibility holes on every dependency axis at once:

- **Python** — `pyproject.toml` declared only `>=` floors with **no lockfile**; every `pip install -e`
  resolved whatever PyPI served that minute.
- **GitHub Actions** — a mix of SHA-pinned and tag-pinned `uses:` (movable = supply-chain risk, GH#734).
- **HF Whisper models** — `scripts/prepare_whisper.py` downloaded via mutable `main` (GH#498 / CR-SC-38).
- **External workers** — `scripts/compute/modal_app.py` / `beam_app.py` re-declared a hand-maintained
  `>=` dep list, installed `ffmpeg` via unpinned `apt-get`, and loaded the model with no revision pin.

**Goal:** pins are the *default* so builds are reproducible, and an automated bot (Renovate) opens PRs to
move pins forward on a cadence — so we do **not** stall past security or beneficial updates. Determinism
without freezing.

## The contract

Every dependency class has a **source-of-truth pin location**, a **pin granularity**, an **update
mechanism**, and a **determinism class**. The determinism class is the local nuance that ties this policy
to the existing content-addressed model.

| Class | Pin location | Granularity | Update mechanism | Determinism class |
|---|---|---|---|---|
| Python libraries | `constraints/<lane>.txt` compiled from a generated `constraints/<lane>.in` (itself rendered from `pyproject.toml`), consumed via `pip install … -c` | exact `==` version pins (hash-verified `--require-hashes` for the immutable images is a documented follow-up) | Renovate (pip-compile, one project per lane) → lock-only bump | **output-affecting:** the Renovate output-affecting group (`faster-whisper`, `ctranslate2`, `whisperx`, `torch`, `Pillow`, …); **LLM stack:** kept at latest; **hygiene:** everything else |
| Python interpreter | `.python-version` (fleet) and `.github/python/asr/.python-version` (ASR lane); every `actions/setup-python` reads one of them | `major.minor` | Renovate (pyenv) → **Dashboard approval** | hygiene, gated by `python-compat.yml` |
| GitHub Actions | `.github/workflows/*.yml` | full 40-hex commit SHA + `# vN` comment | Renovate (github-actions) | hygiene (build-time) |
| Base runner image | `.github/audio-runner/Dockerfile` | `@sha256:` digest | Renovate (docker) | output-affecting (toolchain) |
| Static ffmpeg | `constraints/ffmpeg.env` (`FFMPEG_VERSION` + `FFMPEG_BUNDLE_VERSION` + `FFMPEG_SHA256`), loaded by `scripts/ci/ffmpeg_pin.sh` | version, bundle identity + SHA256 of the self-built B2 archive (runtime libraries bundled under `lib/`) | Renovate custom regex (github-tags) bumps only numeric `FFMPEG_VERSION` under Dashboard approval; `tests/test_workflows.py` requires the bundle version's numeric base to match, so the bump fails CI until a maintainer dispatches `build-ffmpeg.yml` (Clang FLAME) with the new version, pins `FFMPEG_BUNDLE_VERSION` + `FFMPEG_SHA256` from the job summary, then smoke gate (runbook in the workflow header) | output-affecting (encode) |
| Ubuntu noble apt pins | `constraints/ubuntu-noble-apt.txt` (`package=version`), consumed by `scripts/ci/apt_pinned.sh` (FFmpeg build deps, Audio image, OCR tools) | exact Debian/Ubuntu version | Renovate (`deb` datasource against noble, noble-updates, noble-security) → Dashboard approval | output-affecting (FFmpeg build toolchain); version-pinned hygiene for image/OCR |
| HF Whisper models | `HF_*_REVISION` constants in `scripts/prepare_whisper.py` | pinned commit-SHA revision | Renovate custom regex → **Dashboard approval** | output-affecting (transcripts) |
| MMS_FA aligner model | `MMS_FA_URL` + `MMS_FA_SHA256` in `citypods/ctc_align.py` | URL + exact SHA256 | Manual / review-driven | output-affecting (evaluation) |
| Node / Cloudflare Worker | `workers/*/package-lock.json`, `wranglerVersion`, `setup-node` node version | exact / lockfile | Renovate (npm) | hygiene |

The self-built static ffmpeg archive bundles its runtime shared-library closure under `lib/`
(`ldd` + `patchelf` with `$ORIGIN`-relative RPATH, built by `build-ffmpeg.yml`). Host jobs need
no apt FFmpeg runtime packages, and adding a codec library does not require a hand-maintained
runtime list. OCR tools are the only apt packages left on that path; every apt package is pinned
in `constraints/ubuntu-noble-apt.txt` and installed through `scripts/ci/apt_pinned.sh`, which
fails closed on an unpinned package. Renovate tracks both the FFmpeg version and the apt pins.
FFmpeg bundle recipe rebuilds (for example the Clang FLAME libmp3lame) keep the numeric
`FFMPEG_VERSION` and give the archive a suffixed `FFMPEG_BUNDLE_VERSION` with its own
`FFMPEG_SHA256`; a later FFmpeg bump must rebuild the Clang FLAME bundle and update both values
(`build-ffmpeg.yml` runbook, guarded by `tests/test_workflows.py`).

### Two rules that make it fit the repo

1. **Output-affecting bumps are deliberate and version-coupled.** A change to an inference lib, ffmpeg,
   the base image, or a model revision must pass the per-source image smoke test and — per the
   `AGENTS.md` pipeline-version-bump contract — the PR must state whether it bumps the relevant version
   (`ASR_PIPELINE_VERSION`, `SilencePlanner.version`, `AUDIO_PIPELINE_VERSION`) and whether stored artifacts are
   invalidated. **Pinning a *current* version is a no-op reproducibility fix: it must NOT bump any
   pipeline version or reprocess artifacts** (explicit in GH#498).
   MMS_FA follows the same rule: a digest change must use a new cache/mirror identity and state
   whether retained H15 evaluation data is re-scored. The current checksum pin verifies the
   already-used bundle, so it does neither.
2. **One source of truth per class.** External workers do not re-declare dependencies — they install
   from the same compiled constraints and load the same model revision as the runner.

### Internal ↔ external consistency: what pinning does and doesn't guarantee

Pinning the determinism-critical layer makes the **recipe** identical on the GitHub-Actions runner *and*
the Modal/Beam workers — same exact `faster-whisper` + `ctranslate2` (from the shared constraints) and
the same HF model revision. It does **not** force bit-identical output across *different
hardware/compute_type* (runner CPU `int8` vs. GPU `fp16`); FP kernels differ by device. That axis is
already keyed on purpose: `asr_spec_hash()` includes `compute_type` and `beam_size`, so CPU-int8 and
GPU-fp16 are distinct recipes. Pinning aligns every axis meant to match; the deliberately-different
hardware axis stays explicitly keyed rather than drifting silently.

## Python constraints — how it works

`pyproject.toml` remains the **abstract** declaration (`>=` floors only — never pin exact versions
there). Concrete, fully-resolved pins live in compiled constraint files:

- `constraints/prod.txt` — core runtime + `storage`, `wer`, `llm`
- `constraints/asr.txt` — core + `storage`, `asr`, `asr-align2` (faster-whisper, WhisperX, torch)
- `constraints/dev.txt` — core + `storage`, `dev`, `wer`, `llm`
- `constraints/chapter-research.txt` — core + `chapter-research`

Each lock compiles from its own **generated** input, `constraints/<lane>.in` (base dependencies plus
the lane's extras), written by `scripts/lane_inputs.py`, which also owns the lane → extras map.
`pyproject.toml` stays the only place dependencies are declared. The per-lane inputs exist because
Renovate's pip-compile manager treats every lock sharing a source file as one project and reads
current versions from the first lock only (`asr.txt`); with `pyproject.toml` as the shared source,
packages absent from `asr.txt` (the whole LLM stack) never got an update.

Every install site adds `-c constraints/<profile>.txt`. Constraints are **version-pinned** (exact `==`)
rather than hashed: they are consumed alongside editable `pip install -e .`, and pip's hash-checking
mode is incompatible with an unhashable editable install. Adding hash verification for the immutable
container/worker images (a `--require-hashes -r` install of a non-editable build) is a documented
follow-up hardening, not a blocker for version reproducibility.

**Constraints are compiled in the pinned target environment, not on a contributor laptop.** The deploy
target is linux / CPython 3.12; resolving on a different OS or Python version yields wrong platform
wheels. The canonical compile runs inside `python:3.12-slim-bookworm` (the runner base) via
`scripts/compile_constraints.sh`, driven by the `lock.yml` workflow (and reproducible locally with
Docker). See `constraints/README.md`.

### Python versions and lanes

Workflows never pin a Python literal. Every `actions/setup-python` step reads
`python-version-file:` — `.python-version` for the fleet, or `.github/python/asr/.python-version`
for the ASR stack, which lags because WhisperX pins `torch~=2.8.0` (no newer-Python wheels). A
**lane** is a (version file, constraints file) pair some job actually uses; `scripts/python_lanes.py`
derives them from the workflows and fails on a literal pin, a mixed or unknown version file,
`asr.txt` installed off the ASR Python, or any Python set outside setup-python (the compile image,
Modal/Beam/audio-runner images, lock headers, Renovate's `constraints.python`) that disagrees with
the ASR version file. `python-compat.yml` dry-run installs every lane on its own interpreter, wheels
only, so a Python or dependency bump that cannot install fails on the PR instead of in production.

To move a lane to a new Python: let Renovate propose the version-file bump (Dashboard approval),
approve it, and let `python-compat.yml` decide. An ASR bump also means recompiling the locks on the
new Python (`compile_constraints.sh`'s image, the worker images and Renovate's `constraints.python`
move with it; `python_lanes.py --check` lists every place).

### Accepted risk: torch 2.8 under WhisperX (#2318)

OSV flags `torch==2.8.0` in `asr.txt` (CVE-2025-55551/55552/55554, GHSA-vgrw, GHSA-qfhq,
CVE-2026-24747, GHSA-rrmf; fixes in 2.9.0–2.13.0), but WhisperX 3.8.x pins `torch~=2.8.0`, so no
fixed torch resolves and Renovate's security PR fails (#2298, closed). Accepted on 2026-10-12 because:
torch runs only in batch ASR workers, never on a request path; its inputs are decoded meeting audio
fed to fixed alignment models, never user-supplied tensors, TorchScript or pickles. The one
meaningful class is CVE-2026-24747 (malicious checkpoint): the MMS_FA judge model is SHA256-pinned
(`ctc_align.MMS_FA_SHA256`), and WhisperX's default `WAV2VEC2_ASR_BASE_960H` bundle comes from
download.pytorch.org over HTTPS but is not hash-pinned by us.

Revisit when WhisperX relaxes its torch pin (then let Renovate bump torch and retry ASR Python
3.14), an advisory becomes reachable from audio input or our model loading, we load a checkpoint
from a new source, or on **2027-01-12** at the latest. Dropping WhisperX alignment for the in-repo
MMS_FA aligner would remove the pin; it is in the review/11 §6 deferred backlog, not planned.

### Accepted risk: transformers and Pillow advisories (2026-12-29)

`opentelemetry-api` in `asr.txt` moved to 1.45.2. Renovate could not do it: the OpenTelemetry
packages pin each other exactly, so a one-package upgrade does not resolve. The rest of that day's
Dependabot alerts (other than torch, above) stay open for these reasons.

- **`transformers` 4.57.6 in `asr.txt`** (GHSA-69w3, GHSA-29pf, GHSA-fgcw, GHSA-xrqw, GHSA-x9r9,
  GHSA-p9cj). No fixed version resolves: every 5.x release needs `huggingface-hub>=1.3` (5.25.0
  needs 2.4), and WhisperX 3.8.6 (latest) requires `huggingface-hub<1.0.0`. The affected paths are `Trainer`,
  `save_pretrained`, LightGlue, custom generation code, `transformers serve`, and loading a model
  repository with a malicious config. ASR runs none of the first five. Whisper runs on CTranslate2,
  and English alignment loads a torchaudio bundle. **A non-English `asr_language` would make
  WhisperX load a Hugging Face alignment model through `transformers`; re-review before setting one.**
- **`transformers` 5.17.0 in `decision-gpu.txt`** (GHSA-p9cj). Affects `transformers serve` only,
  which the Karpo job never starts. 5.25.0 resolves, but the live Karpo pin records this lock's
  SHA-256, so it is taken with the next planned image rebuild and requalification.
- **Pillow 13.0.0, all lanes** (GHSA-rr9w). No fixed release exists. The fault needs `ImageMath`
  division or modulo, which this repository does not call.

Revisit when WhisperX relaxes `huggingface-hub` (or torch), when a fixed Pillow is published (take
it through the output-affecting lane), when the Karpo image is next rebuilt, or on **2027-01-12**
with the torch review.

**How we hear about a fix.** The alerts stay open: dismissing one also silences it when the fix
becomes installable, and an open alert fails no workflow. `blocked-upgrades.yml` reads WhisperX's
latest release weekly and opens an issue when its pins admit the fixed torch or transformers
(`scripts/check_blocked_upgrades.py`). A first Pillow fix reaches us as an ordinary Renovate
security PR.

**TPU VM pins.** `scripts/compute/tpu-requirements.txt` holds the VM's torch 2.8.0 and
transformers 4.57.1, outside the lock lanes. Renovate and GitHub now read it, so expect alerts for
it. CI cannot run a TPU: no update to that file merges without a trial on one.

### Planned upgrade: Ubuntu 26.04 and FFmpeg (#2522, backlog, L0)

`ubuntu-latest` moving to 26.04 broke the vendored FFmpeg bundle (it needs noble's `libvpx9` and
TLS SONAMEs); PR #2521 pinned the remaining FFmpeg host consumers and the source-build job to Ubuntu
24.04. Upgrading is a deliberate, coordinated change, not a runner-label drift. This is backlog, not
authorization to change production, rebuild dependencies or spend provider quota.

Scope when it is picked up:
- Choose a supported FFmpeg release; verify upstream tag, license and build flags, the Ubuntu 26.04
  codec/TLS packages, and the resulting shared-library dependencies. Do not assume swapping
  `libvpx9` makes the current binary compatible.
- Move together: source-build runner, checksum-pinned FFmpeg/ffprobe archive (URL and SHA pins),
  cache identities, audio-runner container base/digest and image identity, and every host
  install/fallback job; audit external-worker assumptions. Keep explicit Ubuntu version pins and
  update the ABI contract tests.
- Verify clean install, `ffmpeg`/`ffprobe` loading, the container and host fallback, ASR decoding
  and the relevant workflow checks on 26.04.

- **Revisit the remote workers' FFmpeg (maintainer, 2026-12-29).** The preference is one FFmpeg
  version across all dispatchers and remote workers, moved only for a pressing need. That is not
  yet true: Actions jobs and the audio runner use the pinned bundle, while the TPU VM and the
  Modal, Beam and GCP batch images install their distro's apt `ffmpeg`, unpinned. They are left as
  they are because the remote work decodes audio for inference. When this upgrade is picked up,
  decide whether they move to the bundle; it is built for one Ubuntu release, so check that it
  loads on each worker's image.

Required evidence: compare 24.04 + FFmpeg 7.1.6 against 26.04 + the candidate build with identical
inputs and production settings, freezing both build checksums. Use retained short fixtures from every
provider family (Granicus, Swagit, CivicPlus, CivicClerk); a missing fixture or failed comparison is
incomplete evidence, never "unchanged". Exercise the real materialization path (extraction,
concatenation, timeline cuts, loudness normalization, encoding, chapters), and publish a per-source
before/after table with output SHA-256, duration/sample counts, integrated loudness and peak metrics.
Separate byte-identity from decoded-audio equivalence, state any numerical tolerance before using it,
and investigate metadata-only differences. Include ASR/decode and timeline/chapter regression checks.
`scripts/dep_bump_smoke.py` is a starting point only (simplified AAC encode, tolerates missing
fixtures, ASR `n/a`).

Decision: byte-identical output permits a reproducibility-only upgrade without a pipeline-version
bump; any output change needs a reviewed version/identity decision and an explicit stored-artifact
invalidation or backfill policy. The upgrade PR must state rollback to the 24.04/bundle/image pins
and cover build, container and host fallback together, plus ARCHITECTURE, review/11 and a changelog
fragment.

## Manual-approval flow (light-touch, issue-driven)

Hygiene updates flow through with ~zero attention; output-affecting updates cost a human exactly **one
checkbox + one bot comment**, and everything after approval is automated. Built on Renovate's native
**Dependency Dashboard** (one self-updating issue), so pending bumps are unified in one place.

**Hygiene lane** (`ruff`, `pytest`, `boto3`, `requests`, `PyYAML`, `Jinja2`, `defusedxml`, `jiwer`, Node
dev tools): Renovate opens grouped PRs weekly; patch/minor of dev/test tools auto-merge on green CI.
Actions / workflow-file PRs are **never** auto-merged (a compromised update could move a pinned SHA).

**LLM stack lane** (`litellm`, `instructor`, `pydantic`, and the transitive `openai`, `tiktoken`):
kept at the latest release. Renovate bumps the locks only (`rangeStrategy: update-lockfile`; the
`pyproject.toml` floors stay put) at any time once a release is 3 days old, and automerges minor/patch
on green CI, including `python-compat.yml`. Majors open a PR for review.

**Security lane:** GitHub (Dependabot) and OSV advisories open a `security`-labeled PR immediately,
skipping schedules and release age, for direct and transitive pins in every lane. None automerge: a fix
in the ASR lane is still output-affecting, and one that conflicts with an upstream pin (e.g. a torch
fix vs. WhisperX's `torch~=2.8.0`) shows up as a failed lock update that needs a human decision.

**Python and full lock refresh:** Python version-file bumps and the monthly full lock refresh
(`lockFileMaintenance`, which moves every transitive pin) wait for Dashboard approval. Renovate skips
releases whose `requires_python` excludes the compile Python (`constraintsFiltering: strict`).

Renovate never edits `pyproject.toml`: the pep621/poetry managers are disabled for it, since a floor
change there would leave the generated `.in` files stale.

**Output-affecting lane** (`faster-whisper`, `ctranslate2`, `stable-ts`, `Pillow`, the ffmpeg URL+SHA,
the base-image digest, the HF model revision): grouped with `dependencyDashboardApproval: true`. Renovate
lists the candidate under **"Pending Approval"** on the Dashboard and opens **no PR** until a human ticks
the box.

**The loop — propose → prove → approve → automate:**

1. **Propose.** Renovate adds a checkbox row to the Dashboard issue. Nothing else happens.
2. **Approve (light touch #1).** A human ticks the checkbox — the entire approval gesture.
3. **PR opens**, labeled `output-affecting`.
4. **Prove (automated artifacts).** `dep-bump-smoke.yml` builds the affected image and runs an
   output-drift smoke over a **per-source golden fixture set — one short clip from every provider
   family** (`granicus`, `swagit`, `civicplus`, `civicclerk`). ffmpeg/base-image bumps change
   *materialization* (extract → concat → trim → encode) and source families differ in
   container/codec/stream quirks, so a single-source clip could miss a regression. For each source the
   smoke compares the full materialize path (encode **hash + duration + loudness**) and, for
   inference-lib/model bumps, the ASR path (the `asr-bench` jiwer harness + `tests/snapshots`). A bot
   comments a **per-source before/after table** whose key column is *did output change: yes/no*, and
   uploads the artifacts.
5. **Decide (light touch #2).** The reviewer reads that one comment:
   - *Output unchanged* → pure reproducibility bump; **merge**, no version change.
   - *Output changed* → the PR-body checklist (from the `AGENTS.md` bump contract) forces the call:
     adopt (add the pipeline-version bump + state invalidation) or hold.
6. **Automate the rest.** On merge, existing triggers rebuild/publish the images
   (`audio-runner-image.yml` and the external-worker deploys) from the same constraints.

Net approver effort per output-affecting bump: **tick one box, read one comment, click merge.**

## Adding or changing a dependency (contract for future contributors & agents)

1. Edit **`pyproject.toml`** only — add the abstract `>=` floor. Never pin exact versions there.
2. **Recompile constraints** (`scripts/compile_constraints.sh`, which also regenerates
   `constraints/*.in`) and commit the updated `constraints/*.in` and `constraints/*.txt`. A new
   lane is a new `LANES` entry in `scripts/lane_inputs.py` plus a Renovate `managerFilePatterns` entry.
3. **Classify it.** Hygiene, LLM stack, or output-affecting (touches produced audio/transcript bytes)?
   If output-affecting, add it to the Renovate `output-affecting` group **and** the table above.
4. **Do not** re-list it in `scripts/compute/modal_app.py` / `beam_app.py` — external workers install
   from the same constraints automatically.
5. Open the PR; CI does the rest.

### CI validator tooling

The `deps` job pins its npm Renovate validator in `.github/workflows/ci.yml` (44.151.5 as of 2026-10-12).
The custom npm regex manager tracks that pin as reviewed hygiene tooling alongside Wrangler;
it is excluded from the output-affecting group and is never auto-merged. Validate upgrades with
CI's Node 24 runtime and the exact validator invocation before merging. This tool does not change
pipeline versions or invalidate stored artifacts.

The 2026-10-02 failure reproduced with CI's Node **24.21.0** / npm **11.19.0**: Renovate
**44.132.1** pins `@yarnpkg/core@4.9.2`, whose published `got` dependency is
`patch:got@npm%3A11.8.2#~/.yarn/patches/got-npm-11.8.2-c1eb105458.patch`.
npm rejects that Yarn-only protocol (`EUNSUPPORTEDPROTOCOL`) before the validator starts. A local
Node `unhandledRejection` listener exposed the error that npm's default output omitted. The
originally verified 44.125.1 validator uses `@yarnpkg/core@4.9.1` instead. CI uses a temporary cache,
verbose install output, and prints its debug logs on failure while retaining the failing exit code.

### Enforcement (the anti-staleness mechanism)

CI guards keep the policy live rather than aspirational (see `scripts/check_dependency_policy.py`,
the `deps` job in `ci.yml`, and `python-compat.yml`):

- **Constraints-drift gate** — recompile in the pinned env and `git diff --exit-code`; fails if
  `pyproject.toml` changed without a matching `constraints/*.in` / `*.txt` update, or the lock is stale.
- **Python compatibility gate** (`python-compat.yml`) — stale `.in` inputs, Python pins that bypass the
  version files, and a wheels-only dry-run install of every lane on its own interpreter.
- **Pinned-Actions guard** — every `uses:` in `.github/workflows/*.yml` must match
  `@[0-9a-f]{40} # v…`; any tag-pin fails the build (OpenSSF pinned-dependencies posture).
- **External-worker-dep guard** — `modal_app.py` / `beam_app.py` must not declare ad-hoc
  `pip_install` / `add_python_packages` entries outside the shared constraints.

## References

- GH#498 — pin HF Whisper model revisions (`scripts/prepare_whisper.py`); CR-SC-38 in `review/19`.
- GH#734 — audit and SHA-pin all third-party GitHub Actions.
- `review/11` — Phase-R "Runtime/dependency maintenance automation" (this doc executes it).
- `AGENTS.md` — pipeline-version-bump contract; `SECURITY.md` — supply-chain posture.
- OpenSSF Scorecard *Pinned-Dependencies*; GitHub Docs *Security hardening for GitHub Actions*.

### Bounded 2026-10-06 workflow maintenance contract (#2041)

The maintainer authorized fixing this existing Renovate PR. Scope is its workflow tooling pins,
this policy, and changelog only. Retain selected Wrangler 4.147.0 and synchronize the smoke exact
version assertion. The current head's Node 24 dependency check passed with Renovate 44.139.0; update
the documented validator pin accordingly. Validate workflow tests, whole Ruff, and four credential-free
package smoke jobs. Do not change Python 3.12, constraints, runtime source, worker bindings, secrets,
permissions, pipeline versions, production ceilings, or stored artifacts. Human merges only.

### Bounded 2026-10-06 workflow maintenance contract (PRs #2036 and #2041)

The maintainer authorized addressing these existing Renovate PRs. Before implementation, scope is
limited to their workflow tooling pins, `tests/test_workflows.py`, this policy, and the changelog.
Restore Python 3.12 in ASR, bench, quality, and diarization lanes to preserve the existing compiled
constraints contract. Retain the selected Wrangler 4.147.0 pin and synchronize the package-smoke
exact-version assertion; update the Granicus test's exact action SHA to the selected pinned revision.
For #2041, reconcile the validator documentation only after its Node 24 dependency check succeeds.
Validate workflow tests, all-repository Ruff checks, and four credential-free package smoke jobs.
Do not change runtime source, worker bindings, secrets, permissions, dependency constraints, pipeline
versions, production ceilings, or stored artifacts. Human merges only; no deployment is performed.
