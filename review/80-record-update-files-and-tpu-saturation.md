# review/80: Record update files, and a TPU worker that keeps the chip busy

**Status:** built 2026-12-31, dry run passed (§5), record updates switched **on**
the same day (`statesync.RECORD_UPDATES_ENABLED`, §2.1).
**Follows:** [review/72](72-tpu-whisper-spot-transcription-plan.md) §14 and §16,
[review/18](18-work-distribution-and-sharding.md), [review/76](76-diarization-sidecar-and-recut.md).

## 1. What was wrong

Measured on 2026-12-30 and 31, from Google's TPU metrics, worker logs and B2 object versions.

| Finding | Number |
|---|---|
| Record files (`state/sources/<source>/episodes.json`) | 49 files, 2.92 GB; the largest 440 MB |
| Typical change in one save of a 172 MiB file | about 2 KiB |
| Uploaded by all lanes as whole record files | about 358 GiB a day |
| Sent by the two transcription VMs in 18 h | about 170 GiB, against 2.55 GiB of transcripts |
| Google's price for it (Premium tier, to B2) | $0.12/GiB; the Bandwidth Alliance does not cover it |
| Transcription chip fully idle for 60 s or more | 31-37% of 10 h |
| Diarization worker, per recording | the 440 MB file parsed 1-3 times, about 14 s each |

Two causes. A save rewrites a whole source to change a few KB. And the thread that feeds the chip
also parses those files, claims, reserves budget and writes telemetry. `json.loads` of a large file
holds Python's global lock for seconds, so moving it to another thread does not help.

## 2. Record update files

`citypods/record_updates.py`:

    state/sources/<source>/episodes.json             the base, plain JSON as before
    state/record-updates/<source>/<seq>.json.gz      changes made after it, applied in order

* The current records are the base with every update after its `updates_through` applied.
* A save still takes the source's record write lock, reads the current records, and merges with the
  same lane rules (`records.merge_preserving_foreign`). Only the last step differs: it uploads the
  difference between what it read and what it merged.
* A writer stores a new base after 64 updates or 24 MB of them. Workers whose uploads are billed pass
  `compact=False` and never do; the GitHub lanes compact as part of their normal saves.
* An update already in the base is deleted after 2 h, for a reader that listed it earlier. The newest
  one always stays, so numbers are never reused.
* Downloaded bases are kept in the state directory (`.record-base/`, checked by digest), so a push
  does not download again what the run restored.

On the 440 MB file with five edited records: 439.8 MB uploaded and 879.5 MB downloaded before, 0.0002 MB
and 0 after; 16.6 s before, 10.6 s after.

### 2.1 Turning it on

Older code neither reads updates nor keeps `updates_through`: it would miss changes, and its whole-file
save would erase them. So:

1. Merge with the switch off. A save still reads updates, and folds them into the base.
2. Wait until no run of older code is left. GitHub lanes run for hours; TPU VMs stay on their commit
   for up to 24 h.
3. Set `RECORD_UPDATES_ENABLED = True` in a separate change.

To go back, set it to `False`: the next save of each source writes a whole base that contains the
updates. Do not revert to code from before step 1 until every source has been saved that way.

## 3. The TPU worker

`citypods/compute/tpu_records.py` and `deferred_work.py` (transcription and diarization),
`diarize_worker.py`, `tpu_asr_worker.py`:

| Work | Before | Now |
|---|---|---|
| Building the queue | parsed every source in the worker | in its own process, once per run; the worker keeps only the queued records, as bytes |
| Saving records | in the worker, between recordings | `record_commit`, a separate process |
| Saves | every 5 records (diarization), once per run (transcription) | 256 records or 20 min with updates; 1,024 or 3 h without |
| Quarantine and retry delays | a whole-file save each | part of the batch |
| Budget settlement and leases | one by one at the end of the run | per batch, one ledger write, in the background |
| Telemetry | a write per recording | a write per batch |
| Model load and compile | after the state restore | during it |
| Claims, budget, storage checks, uploads | between two recordings on the chip | while the chip works |
| Run length (transcription VMs) | 128 recordings | 512 with updates; the worker stops itself 10 min before the VM's deadline |

**Chip hand-over (diarization).** The claim loop hands each decoded recording to a pool of four
threads. One lock lets a single recording's device phase run at a time; clustering, turn voiceprints
and the upload follow on the same thread, outside the lock. A device phase that fails is tried twice.

**Voiceprints.** The turns' voiceprints were most of a diarization upload, as JSON numbers. They are
stored as base64 float32 (`embedding_f32`), about a quarter of the size and exact. The schema number
is unchanged because it is part of the spec hash. Old artifacts still read.

**Lost work.** A VM that dies loses no transcript or diarization: artifacts are uploaded at once, and
the next run adopts those whose records were not committed.

**Measuring it.** `host-wait` at the end of a run prints `chip_s`, `run_s`, `commit_wait_s` and, for
diarization, `chip_idle_s` and `chip_idle_max_s` between device phases. `chip_s` counts the time a
recording held the chip, not device utilization; use the TPU duty cycle metric for that.

## 4. Upload price

Google offers no free path to B2 from a VM. The Standard network tier gives 200 GiB a month free per
billing account, then $0.085/GiB. TPU VMs take no tier option; the project default should apply, which
the billing report has to confirm. If it does not, the fallback is a bucket in the VM's region and a
GitHub job that copies to B2 (100 GB a month free from US regions).

## 5. Acceptance: one diarization run

One Spot VM, at most $2, on the source with the 440 MB file:

* the chip is busy at least 85% of the time after warm-up, with no idle gap of 60 s or more;
* turns match the earlier results for the same recordings;
* record uploads are close to nothing.

**Results (2026-12-31, one Spot v5e in us-east1-c, record updates still off):**

| Check | Result |
|---|---|
| Recordings | 542 of 542 claimed, 751 h of audio, on the 440 MB source |
| Chip held by a recording | 97.1% of the working time; longest gap 4.0 s |
| Google's idle metric | 0 s in every minute of work |
| Speed while working | about 1,340x realtime |
| Same turns as earlier results | 4 of 4 recordings, voiceprints identical |
| Memory | at most 29 of 47 GB, level |
| Uploads | about 1.9 MB per recording, plus the whole record file once (442 MB) |
| Outside the working time | 5 to 7 min to start, 2.7 min to save the records at the end |

At that speed the remaining 50,000 h need about 37 VM-hours, $14 to $15 at $0.38/h, plus about 50 GB of
uploads. An earlier run of 128 recordings ended early because a claim lost eight races for the budget
ledger in a row and read that as a refusal; the worker now keeps trying. Near-zero record uploads are
still to be shown on a VM once updates are on.

**First transcription VM (2026-12-31, us-south1-a): out of memory.** Warm-up compiled only the word
timing. It left the worker at 22.7 GB, the queue made that 27 GB, and compiling the decoder at the
first recording needs up to 17 GB more for a few seconds. The old worker did the same compile from
10 GB. The VM has no swap, so it froze rather than failing. Warm-up now compiles both steps, freed
memory is returned to the system, and the VM agent stops a worker with less than 2 GB left.

**First full diarization run (2026-12-31, us-east1-c, update files still off):** 982 recordings in
90 min, longest chip gap 4.4 s. Then the chip idled about 9 min: 3 min saving whole record files, 4
restoring the state, 2.5 reading the queue. The run ended because the ledger's 1,000 unsettled
reservations, shared by both TPU classes, were used up (983 held by the run, 17 stale). The limit is
now 5,000, and with update files on a diarization run lasts as long as its VM.

**Transcription overlap (2026-12-31).** The first working transcription VM (us-east1-c, 27 recordings
in a row) kept the chip busy 88.9% of the time, with a typical gap of 3 s: upload, record, claim and
budget for the next recording. `deferred_work.py` now holds what the diarization worker did about
that, and both use it: the chip and the upload run on finisher threads, and the next recording is
claimed and decoded meanwhile. At most two transcriptions are handed over at once, with 3 GB of
decoded audio (`CITYPODS_ASR_FINISH_GB`). That is not a limit on total memory: the recording on the
claim thread and the prefetched ones come on top, and one recording is let through above it. In a
local simulation with a 3 s chip phase and 120 ms storage calls the idle time over 24 recordings went
from 34 s to 0.

Measured on VMs the same day, from the worker logs:

| VM | Window | Work | Chip busy |
|---|---|---|---|
| Transcription 1 | 14:54-15:50 UTC | 189 recordings, 268 h of audio | 95.0% |
| Transcription 1 | 15:48-16:50 UTC | 224 recordings, 290 h of audio | 95.6% |
| Transcription 2 (hourly tick) | 16:47-17:10 UTC, from its first recording | 52 recordings, 84 h of audio | 90.6% |

Transcription 2 lost 89 of its 129 idle seconds before its second and fourth recordings. The typical
gap is now about 0.01 s. What remains is a few gaps of 15 to 50 s, mostly just before long recordings,
probably while they were still being downloaded and decoded. Saves came to about 14 KB in the first
window, and no VM uploaded a whole record file. The diarization VM finished about 1,000 recordings an
hour in the same period; its chip was idle 1 to 2 s in 49 minutes by Google's metric.

## 6. Not done

* Restoring a VM still downloads every source. It costs time, not money.
* Splitting `episodes.json` itself (review/72 §16) would help every lane's parsing; updates only
  remove the uploads.
* Long recordings can still make the chip wait 15 to 50 s, probably while they are downloaded and
  decoded.
* A new VM spends about 15 minutes installing, compiling, restoring the state and reading the queue
  before its first recording.
* The network tier: the project default is Standard since 2026-12-31, and Cloud Monitoring's
  `external_rtt` metric shows only Standard traffic since 08:00 UTC that day. The charge itself has
  not been checked in the billing report. The plan if it is billed as Premium: VM to Cloud Storage,
  then a GitHub job to B2.

## 7. Finishing within the credit

The credit expires 2027-01-06. The dispatcher creates no VM after 2027-01-05 18:00 UTC and none runs
past 23:00 UTC. The `gcp-tpu` cap ($158 usable) counts VM time only; uploads draw on the same credit.
Standard tier is free for the first 200 GiB a month per billing account, reset at midnight Pacific.

`python -m scripts.compute.tpu_budget_report` prints the spending, the estimated credit left, the
work left and what it would cost. A Paseo schedule runs it every 12 hours until the credit ends. It
needs B2 and R2 read access and a logged-in `gcloud`. Its speeds are the ones measured on 2026-12-31.

**Order of work on `gcp-tpu`.** Untranscribed feed-visible episodes, then untranscribed
recent-archive episodes (past the newest 500 of their body), then comparison transcriptions.
Diarization takes feed-visible, then recent archive. Until 2026-12-31 the workers stopped at the feed
window, leaving 915 transcriptions (mostly Denton County commissioners) and 935 diarizations, and
comparisons waited behind quarantined episodes that could never be claimed: transcription VMs
completed nothing and ended as failed. Other backends keep the feed window.

**Optional last step: 3,561 meetings waiting for provider alignment** (3,338 in San Antonio). They
get a comparison transcript only after `provider-transcript-align`, which runs on GitHub at about 100
a day and will not finish in time. Transcribing them on the TPU for comparison only needs a change in
`citypods/ops/workqueue.py`: queue `transcript-asr-comparison` for an episode whose
`provider-transcript-align` item is still queued, not only for a finished one. The result goes to
`transcript.asr_comparison` and must not become the served transcript or mark the alignment done; a
later alignment has to keep it. Do this only if the maintainer approves, once diarization and the
new transcription are finished and the report shows room for it (`room_after`, `new_work_and_unaligned`
above 0).

**Old-recipe transcripts compete for the same money.** On 2026-12-31 7,182 transcripts (10,314 h) of
recipe versions before 6 were waiting to be redone, about $17 of VM time. The budget does not cover
both groups, so the maintainer turned the automatic redo off for every worker
(`defaults.asr_refresh_stale_transcripts: false`). The older transcripts stay served. Turning it back
on is safe at any time, at that cost.

Cleanup after the campaign is listed in GH#3334, section C.
