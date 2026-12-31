#!/usr/bin/env python
"""Run the feed-health audit and reconcile findings to GitHub issues (idempotently).

**Consolidated checks** (most checks — see ``_PER_SLUG_CHECKS`` for the exception): one issue
per *check*, covering every affected feed — title ``[feed-health] <check>: N feed(s) [across M
cit(ies)]``. The body lists each affected feed with when it was first observed failing (tracked
in a hidden JSON block in the issue body itself — no external state file) and a representative
example, plus check-specific guidance on causes and resolution. This replaces the old one-issue-
per-``(slug, check)`` model, which could file dozens of near-duplicate issues for one systemic
problem (e.g. a single code regression affecting every feed's timeline check).

**Per-slug checks** (``meetings-url-dead`` / ``meetings-url-changed``): kept on the original
one-issue-per-``(slug, check)`` model. Each broken ``meetings_url`` is typically a genuinely
distinct problem needing a specific human to verify a specific city's page and update that
city's YAML — consolidating them would make the ``needs:human-verification`` label ambiguous
when some but not all affected cities are fixed.

Issue matching uses a hidden ``<!-- citypods:feed-health:key=... -->`` marker in the body, not
the title — so the title can show a live, changing affected-count without breaking run-to-run
matching. On each run:

  * a check with newly-affected feeds and no matching open issue -> create it;
  * a check whose issue exists and whose affected-feed set or detail changed -> update it;
  * an open feed-health issue whose check now affects zero feeds -> close it.

Designed for the daily ``audit.yml`` cron (GITHUB_TOKEN -> ``gh``), but runs locally with
``--dry-run`` to preview without touching GitHub.

Usage:
    PYTHONPATH=. python scripts/audit_feeds.py [--dry-run] [--enclosures] [--city SLUG]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from citypods import stale_batch
from citypods.audit import (
    AGENDA_SETTLED_CHECK,
    AUDIO_SETTLED_CHECK,
    ERROR,
    WARN,
    Finding,
    audit_all,
    is_stored_data_check,
)
from citypods.audit_confirm import apply_confirmation, load_pending, save_pending
from citypods.bodies import source_body_filter, source_body_inclusions
from citypods.config import load_city_configs, load_site_config
from citypods.records import source_key
from citypods.security import iter_source_urls
from citypods.state import pull_canonical_state
from citypods.statesync import push_record_changes, snapshot_records
from citypods.storage import make_storage

LABELS = {
    "signal:feed-health": ("0E8A16", "Automated feed-health finding"),
    "type:operations": ("5319E7", "Operational work, not a feature or bug"),
    "severity:error": ("B60205", "A feed is broken (no/dead episodes)"),
    "severity:warn": ("FBCA04", "A feed may be degraded or incomplete"),
    "needs:human-verification": ("C5DEF5", "Requires manual investigation before auto-closing"),
}
TITLE_PREFIX = "[feed-health]"
MARKER = "<!-- citypods:feed-health -->"
_KEY_RE = re.compile(r"<!-- citypods:feed-health:key=(\S+) -->")
_STATE_RE = re.compile(r"<!-- citypods:feed-health:state\n(.*?)\n-->", re.DOTALL)
_STALE_COHORT_MARKER = "<!-- citypods:stale-cohort:v1 -->"
_STALE_INCIDENT_RE = re.compile(
    r"<!-- citypods:stale-incident:v1 check=(\S+) slug=(\S+) incident=(\S+) parent=(\d+) -->"
)
_STALE_STATE_RE = re.compile(r"<!-- citypods:stale-state\n(.*?)\n-->", re.DOTALL)
_GENERATED_START = "<!-- citypods:generated:start -->"
_GENERATED_END = "<!-- citypods:generated:end -->"

# Checks that stay on the legacy one-issue-per-(slug, check) model. Every other check is
# consolidated into one issue per check, covering every affected feed. See the module docstring.
_PER_SLUG_CHECKS = frozenset({"meetings-url-dead", "meetings-url-changed"})
_LIFECYCLE_INCIDENT_CHECKS = frozenset({"stale", "dormant-resumed"})
_DEAD_MEETINGS_URL_STATUSES = frozenset({404, 410, 451})

# How many affected feeds get a full row before the table is truncated with a "+N more" note.
# Keeps a systemic, catalog-wide regression from producing an unreadably long single issue body —
# exactly the "chatty" outcome this redesign exists to avoid, just moved from many issues to one
# overlong issue instead. The hidden state block (below) still tracks every affected feed's
# first-seen date regardless of the display cap, so nothing is lost across runs.
# The visible document section has its own cap: a check failing on dozens of feeds would
# otherwise spend the whole GitHub body budget on source URLs alone, leaving no room for the
# table and the hidden state block, and createIssue would fail.
_MAX_DOCUMENTS_CHARS = 8000
_MAX_DETAIL_CHARS = 6000
_MAX_ROWS = 60
# GitHub rejects issue bodies over 65,536 characters; leave headroom under that.
_MAX_BODY_CHARS = 60000
_MAX_EXAMPLE_CHARS = 180
# Checks whose example carries the whole diagnosis (affected rows *and* the resolution steps) get
# room for it; a 180-char cut left those issues with only a headline and no way to act on it.
_LONG_MAX_EXAMPLE_CHARS = 500
_LONG_EXAMPLE_CHECKS = frozenset({"agenda-quality", "deferred-audio", "roster-quality"})
# `agenda-quality-settled` is report-only on purpose: it names the agenda rejections the
# `agenda-quality` check excludes as settled (#2779), so that population stays in the run's
# findings without an issue that could never close.
_NON_ISSUE_CHECKS = frozenset({"empty", AGENDA_SETTLED_CHECK, AUDIO_SETTLED_CHECK})
_AUDIT_WORKFLOW_URL = (
    "https://github.com/BashfulBits/city-meeting-podcasts/actions/workflows/audit.yml"
)


def _timeline_repair_workflow_guidance(*, default_min_delta: str = "1.0") -> str:
    return (
        f"\n\n**Repair action:** open the "
        f"[Feeds: health audit workflow]({_AUDIT_WORKFLOW_URL}), choose **Run workflow** on "
        "`main`, set `timeline_repair=true` and set `issue` to this issue's number, which "
        "limits the run to the affected sources (an unscoped repair probes the whole catalog "
        "and does not finish in time). Leave "
        f"`timeline_repair_min_delta={default_min_delta}` unless you intentionally want a "
        "different repair threshold, and set `timeline_repair_cohort` to a short label such as "
        "`issue-<number>-YYYYMMDD`. That dispatch stamps targeted repair flags; the normal "
        "build/audio stages then re-plan, re-materialize, and re-generate dependent transcripts. "
        "This issue auto-closes after a later feed-health audit sees no remaining failures."
    )


# Per-check guidance: what usually causes it, and how an operator should investigate/resolve it.
# Shown in every issue body (consolidated or per-slug) beneath the severity/summary line.
_GUIDANCE: dict[str, str] = {
    "unreachable": (
        "**What this means:** the provider's source feed/API itself could not be fetched or "
        "parsed this run.\n\n"
        "**Common causes:** the provider's website is down or changed its page/API structure, a "
        "transient network error, rate limiting, or a malformed response.\n\n"
        "**Resolution:** run `citypods doctor --city <slug>` locally to reproduce. If the "
        "provider changed its markup/API, the adapter in `citypods/providers/<provider>.py` "
        "needs an update. Transient failures usually clear on their own by the next run."
    ),
    "drift": (
        "**What this means:** the feed returned zero episodes this run.\n\n"
        "**Common causes:** a parser regression, a misconfigured source URL/`view_id`, or the "
        "provider genuinely changed/removed the source.\n\n"
        "**Resolution:** verify the configured source resolves in a browser and still lists "
        "meetings. Compare against the archive-diff summary in each feed's detail row below — "
        "if the archive still has materialized episodes, this may be a transient window shift "
        "rather than real data loss."
    ),
    "empty": (
        "**What this means:** the feed has fewer episodes than `min_meetings_per_body` in its "
        "current window.\n\n"
        "**Common causes:** a genuinely low-frequency board, a provider window that doesn't "
        "reach back far enough, or a `body:` filter that's too narrow or misspelled.\n\n"
        "**Resolution:** confirm the `body:` filter matches the provider's actual "
        "committee/body naming. If the provider's window is too short, consider a Legistar "
        "calendar provider or Swagit multi-part coverage to extend it."
    ),
    "stale": (
        "**What this means:** the feed's newest episode is much older than its own typical "
        "meeting cadence.\n\n"
        "**Common causes:** the board is in recess or was dissolved, the provider feed broke "
        "silently, or a stale/incorrect `view_id`/body filter is excluding recent meetings.\n\n"
        "**Resolution:** check the city's public meeting calendar for a real gap. If meetings "
        "are happening but not appearing here, check the provider config for a stale view or "
        "filter."
    ),
    "unexpected-body": (
        "**What this means:** the provider returned a body/title label that is not covered by "
        "any body-specific feed selector or exact one-off provider inclusion. The finding "
        "distinguishes a repeated one-off label from a label newly observed in the append-only "
        "archive.\n\n"
        "**Common causes:** the city added a committee, renamed a meeting type, or used a "
        "one-off provider label for a recording.\n\n"
        "**Resolution:** inspect the title, date, and provider GUID in the finding. If the label "
        "is a recurring body, add or update its feed YAML and adapter mapping. If it is a true "
        "one-off, add only that exact provider GUID under `source.body_includes`. The audit will "
        "continue to flag later rows with the same one-off label.\n\n"
        "**Need a fresh automated pass?** A merged PR does not close this issue by itself; a "
        "later feed-health audit must observe zero unmatched rows. If this issue has gained new "
        "rows since its first remediation pass, comment `/remedy` on this issue. That re-fetches "
        "the current evidence, re-classifies the labels in the tables below, and posts the "
        "accepted/rejected results with a pull-request link when applicable. Only repository "
        "write, maintain, or admin users may invoke the command."
    ),
    "dormant-resumed": (
        "**What this means:** a feed committed as `dormant` has published recently.\n\n"
        "**Resolution:** verify whether regular meetings have resumed. If so, open a YAML PR "
        "that returns the feed lifecycle to `active`; otherwise record the evidence in this "
        "incident and leave the durable lifecycle unchanged."
    ),
    "rehost-backlog": (
        "**What this means:** the feed has HLS episodes but none have been hosted, even though "
        "the audio pipeline is actively encoding other feeds.\n\n"
        "**Common causes:** materialization is repeatedly failing for this specific source "
        "(unreachable media, a geo/DRM block, a source-specific auth/token issue), or a "
        "sharding/backlog-priority quirk is starving this source of budget.\n\n"
        "**Resolution:** check `materialize_attempts`/`materialize_error` on this source's "
        "records for a specific error signature, and check recent `audio.yml` run logs for "
        "this `source_key`."
    ),
    "publisher-refused": (
        "**What this means:** a publisher keeps refusing this feed's recordings (HTTP 401, 403 or "
        "429), so they were never hosted. Old ones stop counting in `deferred-audio` after three "
        "tries, so this finding names them.\n\n"
        "**Common causes:** the host blocks GitHub's runners while still answering elsewhere, or "
        "it changed what a request must send (user agent, referrer, signed address).\n\n"
        "**Resolution:** fetch one listed recording from a laptop with the pipeline's user agent. "
        "If it answers there, the runners are blocked: route that host through a Worker (see "
        "review/74, the stream relay). The issue closes once fewer than 10 recordings are refused."
    ),
    "media-too-large": (
        "**What this means:** the source-media size guard (issue #497) rejected this episode "
        "before ffmpeg started — the source honestly advertised (via HEAD or a ranged GET) a "
        "size over the configured `source_media_max_bytes` ceiling.\n\n"
        "**Common causes:** a genuinely oversized/misencoded source (e.g. an accidental "
        "high-bitrate or unusually long recording), a provider serving the wrong/full-length "
        "asset for this episode, or the cap simply needs raising for a legitimately long "
        "meeting.\n\n"
        "**Resolution:** verify the meeting via the link in this finding (or the recorded `uid` if "
        "no public link is on record). If it's a real, legitimate meeting, raise "
        "`source_media_max_bytes` in `config/site_config.yml` (see the comment there for how the "
        "current value was derived) and re-run. If it's a broken/mislabeled source, fix or "
        "exclude it upstream — this finding will clear automatically once the episode is no "
        "longer rejected."
    ),
    "dead-enclosure": (
        "**What this means:** audio links these feeds serve failed on two or more runs. A daily "
        "run probes a slice of the catalog and re-probes every link that failed before.\n\n"
        "**Common causes:** a signed/presigned URL expired, the object was deleted from storage "
        "(e.g. by orphan-GC before a re-check), or — for directly-hosted, non-rehosted audio — "
        "the provider took the file down.\n\n"
        "**Resolution:** the finding clears when the link answers again or the feed stops "
        "serving it. For a hosted file, check the bucket for the key and re-run `audio.yml` for "
        "the source; for a publisher link, confirm the publisher removed it."
    ),
    "timeline-empty": (
        "**What this means:** an episode's non-identity timeline has zero segments — this "
        "should be structurally impossible.\n\n"
        "**Common causes:** a `TimelinePlanner` implementation returned a `Timeline` with no "
        "segments instead of `None`/an identity timeline.\n\n"
        "**Resolution:** this is a code bug, not a data issue. Check `timeline_version` on the "
        "affected episode(s) to identify which planner combination produced it."
    ),
    "timeline-overlap": (
        "**What this means:** two served-time segments in an episode's EDL overlap.\n\n"
        "**Common causes:** a planner produced non-monotonic segments — most likely a bug in a "
        "concat/insert planner's ordering.\n\n"
        "**Resolution:** code bug. Inspect the affected episode's stored EDL and the planner "
        "version that produced it."
    ),
    "timeline-gap": (
        "**What this means:** there's a hole in served time between two adjacent EDL segments.\n\n"
        "**Common causes:** a planner failed to account for some served audio, often at a "
        "concat/insert boundary.\n\n"
        "**Resolution:** code bug. Inspect the affected episode's stored EDL and the planner "
        "version that produced it."
    ),
    "timeline-gap-start": (
        "**What this means:** an episode's EDL doesn't start at served time 0.\n\n"
        "**Common causes:** a planner bug — the served clock should always start at 0.\n\n"
        "**Resolution:** code bug. Inspect the affected episode's stored EDL and the planner "
        "version that produced it."
    ),
    "timeline-duration-mismatch": (
        "**What this means:** the stored EDL's segment total doesn't match the recorded "
        "`audio_duration_served` (the cheap record-field check, used when no live audio probe "
        "was available this run).\n\n"
        "**Common causes:** `audio_duration_served` and the EDL fell out of sync — typically a "
        "stale record from before a repair, or a materialize step that didn't refresh the "
        "served-duration field.\n\n"
        "**Resolution:** force a re-materialize for the affected episode(s) (a "
        "`timeline-replan`/`audio-rematerialize` repair flag). If a live audio probe becomes "
        "available on a later run, the more precise `rendered-duration-mismatch` check "
        "supersedes this one for the same episode." + _timeline_repair_workflow_guidance()
    ),
    "timeline-short-coverage": (
        "**What this means:** an episode's last EDL segment doesn't reach "
        "`audio_duration_served`.\n\n"
        "**Common causes:** same as `timeline-duration-mismatch` — the EDL and the recorded "
        "served duration have fallen out of sync.\n\n"
        "**Resolution:** force a re-materialize for the affected episode(s)."
        + _timeline_repair_workflow_guidance()
    ),
    "rendered-duration-mismatch": (
        "**What this means:** the *live-probed* rendered audio duration disagrees with the "
        "stored EDL beyond tolerance (GH#702).\n\n"
        "**Common causes:** the silence planner's source-duration basis (container vs. decoded "
        "vs. stream-sample) overstating the true playable audio, a PTS discontinuity in the "
        "source stream, or an unresolved render-filtergraph bug. The `is_degenerate_served_"
        "duration` safety net can also leave a stale, uncorrected EDL in place when a "
        "legitimately-short corrected EDL trips it.\n\n"
        "**Resolution:** see the GH#702 runbook in `review/20`. Typically requires re-stamping "
        "`timeline-replan` + `audio-rematerialize` repair flags via a manual `timeline_repair` "
        "dispatch of the feed-health workflow, then letting the audio lane drain and "
        "re-auditing." + _timeline_repair_workflow_guidance()
    ),
    "timeline-audio-probe-divergence": (
        "**What this means:** the cheap header-only duration probe (range-reads just the "
        "MP4 `moov` box instead of downloading the whole hosted file) disagreed with a "
        "full-download probe of the same file beyond floating-point noise.\n\n"
        "**Common causes:** this is a code bug, not a data issue — the header-only fast path "
        "assumes the hosted `.m4a` is a single, non-fragmented, `moov`-before-`mdat` "
        "(faststart) file, so `format.duration`/stream `duration_ts`/`time_base` are fully "
        "contained in `moov` and identical to what a full download would report. A divergence "
        "means that assumption broke for this file — e.g. a new encode path stopped writing "
        "`-movflags +faststart`, a fragmented/multi-moov MP4 slipped through, or the `moov`-"
        "location box walk mis-parsed a malformed/unusual object.\n\n"
        "**Resolution:** code bug. Check `audio_spec_hash`/the encode path that produced this "
        "episode's `audio_key` for a missing `+faststart`, and inspect the object's box layout "
        "directly (e.g. `ffprobe -show_entries format` vs. a manual `moov` box scan) to see "
        "where the header-only read diverged."
    ),
    "cross-source-audio-divergence": (
        "**What this means:** the same uid lives in more than one per-source record store "
        "under one `city_entity` (e.g. a combined feed and a per-board feed), and their "
        "`audio_key`/`audio_spec_hash`/`audio_duration_served`/integrity fields disagree "
        "(GH#850), and/or their `chapters`/`chapters_basis`/`timeline` fields disagree "
        "(GH#854). Copies backed by different upstream recordings (a joint meeting posted "
        "once per body's provider view, #2780) are expected to differ and are not reported.\n\n"
        "**Common causes:** a combined feed's `feed_urls` doesn't exactly match its per-board "
        "siblings', so it hashes to a different `source_key` and gets its own independent "
        "record store instead of sharing one. `AudioArtifactCache.canonical_source` (GH#421) "
        "only synchronizes the two stores' audio fields at the moment both need a fresh "
        "encode/credit in the very same run; a later run touching only one of the sources "
        "leaves the other stale with nothing to reconcile it afterward. The same gap applies "
        "to chapters/timeline: each store's `TimelineStage`/`ChaptersStage` plans once and "
        "never recomputes, so two stores can independently derive different chapters/timeline "
        "for the same physical meeting — which is what actually produces the audio_spec_hash "
        "divergence above in the first place.\n\n"
        "**Resolution:** this self-heals automatically on the next `timeline_repair=true` "
        "feed-health dispatch (or any run with repair persistence enabled) — the canonical "
        "copy is chosen from the freshest live-probe `ok` result, falling back to the newest "
        "`audio_encode_time`. If the finding names a specific `canonical` and recurs, verify "
        "the feed configs listed actually intend to share one source; if they should, align "
        "their `feed_urls` (see `config/feeds/fort-worth-tx.yml` for the GH#850 fix)."
        + _timeline_repair_workflow_guidance()
    ),
    "timeline-source-duration-mismatch": (
        "**What this means:** for a multi-source (concat) episode, a source segment's actual "
        "duration disagrees with its registered `SourceMedia.duration`.\n\n"
        "**Common causes:** the concat planner measured a source's duration from a stale probe, "
        "or (for legacy multi-part meetings) a part was re-uploaded/replaced upstream after "
        "being measured.\n\n"
        "**Resolution:** re-plan the episode's timeline to force a fresh source-duration probe, "
        "then re-materialize." + _timeline_repair_workflow_guidance()
    ),
    "timeline-source-underrun": (
        "**What this means:** an EDL segment's source-time span starts before 0.\n\n"
        "**Common causes:** a stale/incorrect `SourceMedia.duration`, or a planner bug computing "
        "segment bounds.\n\n"
        "**Resolution:** re-plan the episode's timeline to refresh the source-duration "
        "measurement." + _timeline_repair_workflow_guidance()
    ),
    "timeline-source-overrun": (
        "**What this means:** an EDL segment's source-time span extends past "
        "`SourceMedia.duration`.\n\n"
        "**Common causes:** a stale/incorrect `SourceMedia.duration` recorded before the actual "
        "source changed, or a planner bug computing segment bounds.\n\n"
        "**Resolution:** re-plan the episode's timeline to refresh the source-duration "
        "measurement." + _timeline_repair_workflow_guidance()
    ),
    "timeline-chapter-out-of-range": (
        "**What this means:** a served-time chapter marker falls outside "
        "`[0, served_duration]`.\n\n"
        "**Common causes:** chapters were remapped against an EDL that has since changed (a "
        "silence re-plan moved the served clock without a fresh chapter remap); a *generated* "
        "served-only chapter set (concat's per-segment markers) was built for an older plan; or "
        "the provider-supplied chapter timestamps are simply wrong.\n\n"
        "**Resolution:** chapters remapped from retained source-time markers self-heal when "
        "`RemapStage` re-runs against the current EDL. A *generated* set (no `source_chapters`, "
        "`chapters_basis` `served:<plan-signature>`) is write-once and will **not** self-heal: if "
        "the signature in the finding no longer matches the timeline, re-plan the episode's "
        "timeline and re-materialize so the markers are re-derived for the current audio."
        + _timeline_repair_workflow_guidance()
    ),
    "view-cap": (
        "**What this means:** a provider's RSS view is returning exactly the item cap — the "
        "window is likely truncated.\n\n"
        "**Common causes:** the provider's feed/view has more items than its page size allows, "
        "silently dropping older or less-frequent bodies from the window.\n\n"
        "**Resolution:** split the source into multiple `feed_urls` (per-view), or migrate "
        "low-frequency bodies to a provider/method with full history (a Legistar calendar "
        "provider, or Swagit)."
    ),
    "dead-audio": (
        "**What this means:** episodes across feeds have no materializable audio at all "
        "(`MEDIA_DEAD`).\n\n"
        "**Common causes:** keyless/legacy sources with no usable page media, or the provider "
        "permanently removed a recording.\n\n"
        "**Resolution:** mostly unrecoverable per-episode (already durably marked). Review the "
        "`/admin/status` repair backlog to distinguish a genuine new regression from known, "
        "accepted legacy gaps."
    ),
    "deferred-audio": (
        "**What this means:** episodes across feeds are failing audio materialization "
        "(any error code) and will retry automatically. A recording counts after its third "
        "failed try. This finding is filed only when that backlog reaches the alert threshold, "
        "an episode has failed 8+ times, or a failure has stopped being retried.\n\n"
        "**Common causes:** transient fetch failures, rate limiting, a temporarily unreachable "
        "provider CDN, or one source whose media genuinely cannot be materialized.\n\n"
        "**Resolution:** a draining backlog clears itself and this issue closes automatically. "
        "The stuck-episode count in the message names the case that will not drain: check those "
        "source URLs (dead enclosure, provider throttle, rejected concat segment) rather than "
        "waiting."
    ),
    "agenda-quality": (
        "**What this means:** agenda extraction has been rejected repeatedly for one or more "
        "meetings in this feed. The pipeline is withholding the text rather than publishing a "
        "placeholder or an untrustworthy embedded PDF text layer.\n\n"
        "**Common causes:** a publisher viewer shell, a changed agenda endpoint, an image-only "
        "PDF that needs OCR, or native text that conflicts with the visible page.\n\n"
        "**Resolution:** inspect the listed source URLs and quality metrics, then add a fixture "
        "or adjust the provider/source handling if the document is valid. The finding closes "
        "automatically after later assessments stop rejecting the affected documents.\n\n"
        "**Note on `ambiguous-native-and-ocr` / `corrupted-native-text`:** these are deterministic "
        "for identical bytes, so after three identical rejections the document is marked a "
        "*terminal* rejection: the pipeline stops re-OCRing it, the audit stops listing it here, "
        "and only a changed document or an agenda-quality pipeline version bump reopens it. That "
        "leftover population is a decision backlog (accept the native text layer, or widen the "
        "OCR budget), tracked in review/29 -- not something a re-run will fix."
    ),
    "meetings-url-dead": (
        "**What this means:** the configured `meetings_url` returned a browser-visible dead "
        "status (404/410/451).\n\n"
        "**Common causes:** the city reorganized its website or removed the meeting-archive "
        "page.\n\n"
    ),
    "meetings-url-changed": (
        "**What this means:** the configured `meetings_url` redirected to a much shorter "
        "path — likely the site root, not a real meeting-archive page.\n\n"
        "**Common causes:** the city reorganized its website's page structure.\n\n"
    ),
    "membership-source-empty": (
        "**What this means:** a configured membership source in the city YAML returned zero "
        "rows when the audit fetched it, so the city roster may have silently stopped updating.\n\n"
        "**Common causes:** the city changed its roster page or API markup, moved or blocked the "
        "URL, or the provider adapter no longer matches the page.\n\n"
        "**Resolution:** check the configured source in the city YAML and run "
        "`citypods doctor --city <slug>` locally to reproduce. Update the source URL or the "
        "provider parser, then confirm a sync returns rows again."
    ),
    "embedded-chapter-sync": (
        "**What this means:** a chaptered MP3's ID3 chapter tag, `<podcast:chapters>` JSON "
        "sidecar, notes TOC, or stored chapter plan disagree (or the hosted MP3 is unreadable).\n\n"
        "**Common causes:** an ID3 tag rewrite or MP3 upload failed or drifted from the stored "
        "plan, or `APIC` slide art does not match the plan digest.\n\n"
        "**Resolution:** inspect the affected episode's `audio.embedded` block and re-run "
        "`audio.yml` for the source; keep `reference_chapter_overlays_enabled` off until green."
    ),
}


def _provider_errors_guidance(provider: str) -> str:
    return (
        f"**What this means:** `{provider}` has had source-fetch failures in multiple recent "
        "runs.\n\n"
        "**Common causes:** a provider-side outage, rate-limiting/blocking (e.g. a WAF), or an "
        "API/markup contract change.\n\n"
        "**Resolution:** check `run_history.jsonl` for the failure pattern. If persistent, the "
        f"`{provider}` provider adapter likely needs a fix (auth, headers, endpoint change)."
    )


def _guidance_for(check: str) -> str:
    if check.startswith("provider-errors:"):
        return _provider_errors_guidance(check.split(":", 1)[1])
    return _GUIDANCE.get(check, "")


def _title(slug: str, check: str) -> str:
    return f"{TITLE_PREFIX} {slug}: {check}"


def _label_note(to_add: set[str], to_remove: set[str]) -> str:
    if not (to_add or to_remove):
        return ""
    return f"  +{sorted(to_add)} -{sorted(to_remove)}"


def _grouped_title(check: str, *, n_feeds: int, n_cities: int) -> str:
    feeds = f"{n_feeds} feed{'s' if n_feeds != 1 else ''}"
    if n_cities and n_cities != n_feeds:
        cities = f"{n_cities} cit{'ies' if n_cities != 1 else 'y'}"
        return f"{TITLE_PREFIX} {check}: {feeds} across {cities}"
    return f"{TITLE_PREFIX} {check}: {feeds}"


def _issue_key(slug: str, check: str) -> str:
    """The stable identifier embedded in an issue body for run-to-run matching.

    Consolidated checks key on the check name alone (one issue covers every feed); per-slug
    checks key on ``slug::check`` (double colon — check names may themselves contain a single
    colon, e.g. ``provider-errors:granicus``, so this can't collide)."""
    if check in _PER_SLUG_CHECKS:
        return f"{slug}::{check}"
    return check


def _key_marker(key: str) -> str:
    return f"<!-- citypods:feed-health:key={key} -->"


def _state_comment(check: str, message: str, *, severity: str = "") -> str:
    """A comment posted when a check's substantive state changes (a feed newly affected,
    cleared, or a severity change) — not on every cosmetic body refresh (e.g. a day-count
    ticking over), which would just recreate the "chatty" problem as noisy edits instead of
    noisy issues."""
    date = datetime.now(UTC).strftime("%Y-%m-%d")
    sev = f"`{severity}` — " if severity else ""
    return (
        f"**Audit update {date}:** {sev}{message}\n\n"
        "_Added automatically when the affected-feed set changed. "
        "The issue body has been updated with the current state._"
    )


def _footer(check: str) -> str:
    if check in _PER_SLUG_CHECKS:
        return (
            "**Action required:** verify the city's current meeting archive page and update "
            "`meetings_url` in the city YAML. This issue will NOT auto-close while it has "
            "the `needs:human-verification` label — remove the label once the YAML has "
            "been updated and verified."
        )
    return (
        "_Filed automatically by the feed-health audit. It auto-closes once no feed fails this "
        "check. See `citypods doctor` to reproduce locally._"
    )


def _body(message: str, severity: str, check: str, slug: str) -> str:
    """Body for a per-slug-model issue (currently only meetings-url-*)."""
    guidance = _guidance_for(check)
    parts = [MARKER, _key_marker(_issue_key(slug, check)), "", f"**Severity:** {severity}", ""]
    if guidance:
        parts.append(guidance)
    parts.append(message)
    parts.append("")
    parts.append(_footer(check))
    return "\n".join(parts)


def _gh(*args: str, check: bool = True) -> str:
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _issue_number_from_url(url: str) -> int | None:
    """Parse the trailing issue number off ``gh issue create``'s stdout URL, or None."""
    tail = url.strip().rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None


def _dispatch_remedy_workflow(issue_number: int, *, github_repo: str | None) -> None:
    """Kick off ``remedy-unexpected-bodies.yml`` for a new or newly-expanded unexpected-body issue.

    Uses this job's own ``actions: write`` permission to trigger the remedy workflow's ordinary
    ``workflow_dispatch`` entrypoint -- the same one a human uses from the Actions tab -- rather
    than having that workflow also listen for ``issues: opened``. An issue-opened listener would
    fire for any issue any GitHub user opens on this public repo, with an entirely
    attacker-controlled body, forcing the remedy workflow itself to re-verify who filed the
    triggering issue and what it said before trusting it. Dispatching from here needs none of
    that: only something already holding write access to this repo's Actions can reach this call
    at all, so there's no external trigger surface to spoof.

    Best-effort: a failure here does not fail the audit run. The issue and its findings are
    already correctly filed regardless of whether the remedy workflow could be kicked off; a
    maintainer can always dispatch it manually.
    """
    repo = github_repo or os.environ.get("GITHUB_REPOSITORY", "")
    if not repo:
        print(
            "::warning::GITHUB_REPOSITORY unset; cannot dispatch the remedy workflow",
            file=sys.stderr,
        )
        return
    try:
        _gh(
            "workflow",
            "run",
            "remedy-unexpected-bodies.yml",
            "--repo",
            repo,
            "-f",
            f"issue={issue_number}",
            "-f",
            "apply=true",
        )
    except RuntimeError as exc:
        print(f"::warning::failed to dispatch the remedy workflow: {exc}", file=sys.stderr)
        return
    print(f"dispatched remedy-unexpected-bodies.yml for issue #{issue_number}")


def _resolve_affected_sources(
    issue_number: int,
    *,
    github_repo: str | None = None,
) -> set[str] | None:
    """Fetch the feed-health issue and return affected feed slugs from its embedded state block."""
    repo = github_repo or os.environ.get("GITHUB_REPOSITORY", "")
    args = ["issue", "view", str(issue_number)]
    if repo:
        args.extend(["--repo", repo])
    args.extend(["--json", "body"])
    try:
        stdout = _gh(*args)
        data = json.loads(stdout)
        body = data.get("body", "") if isinstance(data, dict) else ""
    except Exception as exc:
        print(
            f"::warning::failed to fetch issue #{issue_number} state: {exc}",
            file=sys.stderr,
        )
        return None

    state = _parse_state(body)
    first_seen = state.get("first_seen") if isinstance(state.get("first_seen"), dict) else {}
    rows = state.get("rows") if isinstance(state.get("rows"), dict) else {}
    slugs = set(first_seen.keys()) | set(rows.keys())
    return slugs or None


def _ensure_labels() -> None:
    for name, (color, desc) in LABELS.items():
        _gh(
            "label", "create", name, "--color", color, "--description", desc, "--force", check=False
        )


def _open_issues() -> dict[str, dict]:
    """Open feed-health issues keyed by their embedded ``key=`` marker (not title — the title of
    a consolidated issue changes every run as its affected-feed count changes)."""
    out = _gh(
        "issue",
        "list",
        "--label",
        "signal:feed-health",
        "--state",
        "open",
        "--json",
        "number,title,body,labels",
        "--limit",
        "1000",
    )
    issues = json.loads(out or "[]")
    result: dict[str, dict] = {}
    for issue in issues:
        if not issue["title"].startswith(TITLE_PREFIX):
            continue
        match = _KEY_RE.search(issue.get("body") or "")
        if match:
            result[match.group(1)] = issue
    return result


def _label_names(issue: dict) -> set[str]:
    names: set[str] = set()
    for label in issue.get("labels") or []:
        if isinstance(label, dict):
            name = label.get("name")
        else:
            name = str(label)
        if name:
            names.add(name)
    return names


@dataclass
class _StaleCatalog:
    """Stale-feed batch issues, the per-feed issues they replace, and each feed's history."""

    batches: list[dict]  # open batch issues, oldest first, each with its parsed "incidents"
    legacy_open: dict[tuple[str, str], dict]  # per-feed child issues not yet folded into a batch
    legacy_parents: list[dict]  # open parents of those children
    history: dict[tuple[str, str], list[int]]  # issue numbers that reported this feed before


def _open_stale_catalog() -> _StaleCatalog:
    """Load lifecycle issues separately from the legacy feed-health key namespace."""
    out = _gh(
        "issue",
        "list",
        "--label",
        "signal:feed-health",
        "--state",
        "all",
        "--json",
        "number,title,body,labels,state,url",
        "--limit",
        "1000",
    )
    catalog = _StaleCatalog([], {}, [], {})
    for issue in sorted(json.loads(out or "[]"), key=lambda item: int(item["number"])):
        body = issue.get("body") or ""
        number = int(issue["number"])
        is_open = str(issue.get("state") or "").lower() == "open"
        if stale_batch.MARKER in body:
            incidents = stale_batch.parse_incidents(body)
            for row in incidents:
                if row.get("resolved") or not is_open:
                    catalog.history.setdefault((row["check"], row["slug"]), []).append(number)
            if is_open:
                catalog.batches.append({**issue, "incidents": incidents})
            continue
        if _STALE_COHORT_MARKER in body:
            if is_open:
                catalog.legacy_parents.append(issue)
            continue
        match = _STALE_INCIDENT_RE.search(body)
        if not match:
            continue
        check, slug, incident_id, _parent = match.groups()
        if is_open:
            catalog.legacy_open[(check, slug)] = {**issue, "incident_id": incident_id}
        else:
            catalog.history.setdefault((check, slug), []).append(number)
    return catalog


def _parse_stale_state(body: str) -> dict:
    match = _STALE_STATE_RE.search(body or "")
    if not match:
        return {}
    try:
        state = json.loads(match.group(1))
    except (TypeError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _replace_generated(body: str, generated: str) -> str:
    """Replace only the automation-owned section, preserving maintainer notes verbatim."""
    start = body.find(_GENERATED_START)
    end = body.find(_GENERATED_END)
    if start < 0 or end < start:
        # Fail toward duplication, never data loss: a maintainer may have accidentally edited or
        # removed a marker, but their unparseable prior text must survive the next reconciliation.
        return generated + "\n\n### Maintainer notes\n\n" + body
    end += len(_GENERATED_END)
    return body[:start] + generated + body[end:]


def _is_obsolete_meetings_url_issue(issue: dict, check_name: str) -> bool:
    if check_name != "meetings-url-dead":
        return False
    match = re.search(r"meetings_url returned HTTP (\d{3}):", issue.get("body") or "")
    if not match:
        return False
    return int(match.group(1)) not in _DEAD_MEETINGS_URL_STATUSES


# ---------------------------------------------------------------------------
# Consolidated (one-issue-per-check) model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _FeedRow:
    """One affected feed's detail within a consolidated check's issue, for this run."""

    slug: str
    count: int  # number of underlying findings (e.g. episodes) this run
    severity: str
    example: str
    # Per-uid agenda/minutes document URLs the rows name. The check's guidance says to inspect
    # "the documents below", so they get their own section instead of being buried (and truncated)
    # in the example cell (#2779).
    documents: tuple[str, ...] = ()
    # Markdown for the body's ``### Detail`` section (``Finding.detail``).
    detail: str = ""


@dataclass(frozen=True)
class _FeedContext:
    city: str
    feed_config_url: str | None = None
    city_config_url: str | None = None
    meetings_url: str | None = None
    source_url: str | None = None
    lifecycle_status: str = "active"
    checks_staleness: bool = True


_DOCUMENT_URL_RE = re.compile(r"\b(?:source|minutes)=(https?://\S+)")


def _document_links(message: str) -> list[str]:
    """The agenda/minutes document URLs one finding's rows name, in row order."""
    links = []
    for match in _DOCUMENT_URL_RE.finditer(message or ""):
        url = match.group(1).rstrip(",;)")
        if url not in links:
            links.append(url)
    return links


def _group_by_check(findings: list[Finding]) -> dict[str, dict[str, _FeedRow]]:
    """Group consolidated-model findings into ``{check: {slug: _FeedRow}}``."""
    by_check: dict[str, dict[str, list[Finding]]] = {}
    for f in findings:
        if f.check in _PER_SLUG_CHECKS or f.check in _LIFECYCLE_INCIDENT_CHECKS:
            continue
        by_check.setdefault(f.check, {}).setdefault(f.slug, []).append(f)
    result: dict[str, dict[str, _FeedRow]] = {}
    for check, by_slug in by_check.items():
        rows: dict[str, _FeedRow] = {}
        for slug, fs in by_slug.items():
            severity = ERROR if any(f.severity == ERROR for f in fs) else fs[0].severity
            example = fs[0].message
            max_example_chars = (
                _LONG_MAX_EXAMPLE_CHARS if check in _LONG_EXAMPLE_CHECKS else _MAX_EXAMPLE_CHARS
            )
            if len(example) > max_example_chars:
                example = example[: max_example_chars - 1] + "…"
            rows[slug] = _FeedRow(
                slug=slug,
                count=len(fs),
                severity=severity,
                example=example,
                documents=tuple(
                    dict.fromkeys(link for f in fs for link in _document_links(f.message))
                ),
                detail="\n\n".join(f.detail for f in fs if f.detail),
            )
        result[check] = rows
    return result


def _parse_state(body: str) -> dict:
    match = _STATE_RE.search(body or "")
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    first_seen = data.get("first_seen")
    if first_seen is not None and not isinstance(first_seen, dict):
        return {}
    if isinstance(first_seen, dict):
        cleaned = {
            slug: seen
            for slug, seen in first_seen.items()
            if isinstance(slug, str) and isinstance(seen, str)
        }
        if len(cleaned) != len(first_seen):
            data = {**data, "first_seen": cleaned}
    # A malformed `rows` value is handled by _parse_state_rows() itself (returns {} for it
    # alone) -- rejecting the whole state here would also discard an otherwise-valid first_seen.
    return data


def _parse_state_rows(state: dict) -> dict[str, _FeedRow]:
    """Recover full per-slug row detail (severity/count/example) from the hidden state block,
    independent of the visible table's ``_MAX_ROWS`` cap -- so a feed beyond the display cap in
    a prior run doesn't fall back to fabricated detail when carried forward in a scoped run."""
    raw = state.get("rows")
    if not isinstance(raw, dict):
        return {}
    rows: dict[str, _FeedRow] = {}
    for slug, detail in raw.items():
        if not isinstance(slug, str) or not isinstance(detail, dict):
            continue
        severity = detail.get("severity")
        count = detail.get("count")
        example = detail.get("example")
        if (
            not isinstance(severity, str)
            or not isinstance(count, int)
            or not isinstance(example, str)
        ):
            continue
        documents = detail.get("documents")
        rows[slug] = _FeedRow(
            slug=slug,
            count=count,
            severity=severity,
            example=example,
            documents=tuple(str(url) for url in documents) if isinstance(documents, list) else (),
            detail=str(detail.get("detail") or ""),
        )
    return rows


def _render_state_block(
    check: str,
    first_seen: dict[str, str],
    rows: dict[str, _FeedRow],
    *,
    example_chars: int | None = None,
    include_rows: bool = True,
) -> str:
    state: dict = {"check": check, "first_seen": dict(sorted(first_seen.items()))}
    if include_rows:
        state["rows"] = {
            slug: {
                "severity": r.severity,
                "count": r.count,
                "example": r.example if example_chars is None else r.example[:example_chars],
                "documents": list(r.documents),
                **({"detail": r.detail} if r.detail and example_chars is None else {}),
            }
            for slug, r in sorted(rows.items())
        }
    payload = json.dumps(state, sort_keys=True)
    # A feed-derived example (an upstream error/response message) could contain a literal "-->",
    # which would prematurely terminate this HTML comment and corrupt the state block. "-->" can
    # only appear inside a JSON string value here (it isn't valid bare JSON syntax), so replacing
    # it with the equivalent > escape for ">" changes no parsed value on the read side.
    payload = payload.replace("-->", "--\\u003e")
    return f"<!-- citypods:feed-health:state\n{payload}\n-->"


def _blob_url(github_repo: str | None, path: str) -> str | None:
    if not github_repo:
        return None
    return f"https://github.com/{github_repo}/blob/main/{path}"


def _first_source_url(source: dict) -> str | None:
    for key in ("list_url", "feed_url"):
        value = source.get(key)
        if isinstance(value, str) and value:
            return value
    return next(iter(iter_source_urls(source)), None)


def _feed_context(city, *, github_repo: str | None, now: datetime | None = None) -> _FeedContext:
    entity = getattr(city, "city_entity", None)
    city_slug = entity or city.slug
    source = getattr(city, "source", {}) or {}
    meetings_url = getattr(city, "meetings_url", None)
    city_website = getattr(city, "city_website", None)
    lifecycle = getattr(city, "lifecycle", None)
    now = now or datetime.now(UTC)
    return _FeedContext(
        city=city_slug,
        feed_config_url=_blob_url(github_repo, f"config/feeds/{city.slug}.yml"),
        city_config_url=_blob_url(github_repo, f"config/cities/{entity}.yml") if entity else None,
        meetings_url=meetings_url or city_website,
        source_url=_first_source_url(source),
        lifecycle_status=getattr(lifecycle, "status", "active"),
        checks_staleness=(
            lifecycle.checks_staleness(now.date()) if lifecycle is not None else True
        ),
    )


def _batch_title(opened: str, incidents: list[dict]) -> str:
    open_count = sum(not row.get("resolved") for row in incidents)
    return f"{TITLE_PREFIX} stale feeds {opened}: {open_count} open / {len(incidents)} total"


def _batch_date(issue: dict, now: datetime) -> str:
    match = re.search(r"stale feeds (\d{4}-\d{2}-\d{2})", issue.get("title") or "")
    return match.group(1) if match else f"{now:%Y-%m-%d}"


def _lifecycle_command_guidance() -> str:
    return "\n".join(
        [
            "## Maintainer lifecycle commands",
            "",
            "Comment on this issue. Name one or more feeds, or `all` for every open one "
            "(`activate` applies only to dormant-resumed feeds):",
            "",
            "```text",
            '/stale pause <feed|all> --until YYYY-MM-DD --reason "..." [--evidence URL]',
            '/stale dormant <feed|all> --reason "..." [--evidence URL]',
            '/stale retire <feed|all> --reason "..." [--evidence URL]',
            '/stale activate <feed|all> --reason "..."',
            "```",
            "",
            "Only users with repository write, maintain, or admin permission may invoke these "
            "commands. One command creates or updates one validated lifecycle YAML review PR for "
            "every feed it names; it does not directly change a feed or close this issue. Merging "
            "that PR is the human approval, and a later audit ticks each feed off after observing "
            "the committed disposition.",
            "",
            "For a broken filter, source repair, or provider migration, open a manual PR from the "
            "feed's YAML link instead. A feed that publishes again is ticked off after a "
            "conclusive check.",
        ]
    )


def _incident_line(row: dict, context: _FeedContext | None) -> str:
    slug = row["slug"]
    if row.get("resolved"):
        return f"- [x] `{slug}`: resolved {row['resolved']}"
    links: list[str] = []
    if context and context.feed_config_url:
        links.append(f"[feed YAML]({context.feed_config_url})")
    else:
        links.append(f"`config/feeds/{slug}.yml`")
    if context and context.city_config_url:
        links.append(f"[city YAML]({context.city_config_url})")
    if context and context.meetings_url:
        links.append(f"[meetings page]({context.meetings_url})")
    if context and context.source_url:
        links.append(f"[provider source]({context.source_url})")
    if row.get("prior"):
        links.append("reported before in " + ", ".join(f"#{n}" for n in row["prior"]))
    silent = "" if row.get("provider_responded", True) else " **Provider did not respond.**"
    kind = "dormant feed resumed" if row["check"] == "dormant-resumed" else "stale"
    example = str(row["example"]).replace("\n", " ")
    return (
        f"- [ ] `{slug}` ({kind}, since {row['first_seen'][:10]}): {example}{silent}<br>"
        + ", ".join(links)
    )


def _render_batch_body(
    incidents: list[dict], feed_context: Mapping[str, _FeedContext] | None
) -> str:
    open_count = sum(not row.get("resolved") for row in incidents)
    ordered = sorted(incidents, key=lambda row: (bool(row.get("resolved")), row["slug"]))
    generated = "\n".join(
        [
            _GENERATED_START,
            f"**{open_count} open** of {len(incidents)} (up to {stale_batch.CAPACITY} per issue)",
            "",
            *(_incident_line(row, (feed_context or {}).get(row["slug"])) for row in ordered),
            "",
            _guidance_for("stale"),
            "",
            _lifecycle_command_guidance(),
            "",
            stale_batch.state_block(incidents),
            _GENERATED_END,
        ]
    )
    return f"{stale_batch.MARKER}\n\n{generated}\n\n### Maintainer notes\n\n"


def _created_issue_number(output: str) -> int:
    match = re.search(r"/issues/(\d+)(?:\s*)$", output.strip())
    if not match:
        raise RuntimeError(f"could not parse created issue URL: {output!r}")
    return int(match.group(1))


def _merge_first_seen(
    prior_first_seen: dict[str, str],
    prior_slugs: set[str],
    this_run_slugs: set[str],
    *,
    audited_slugs: set[str] | None,
    now: datetime,
) -> tuple[set[str], dict[str, str]]:
    """Resolve the affected-feed set and first-seen timestamps for one check this run.

    ``audited_slugs`` is the set of feed slugs this run actually re-evaluated (``None`` means
    every feed was evaluated, e.g. a full unscoped run). A slug outside that scope must be left
    exactly as the prior issue had it — a ``--city``-scoped run must never appear to "clear" or
    silently drop feeds it never looked at (mirrors the existing per-slug ``audited_slugs``
    guard, generalized to a set of rows within one issue instead of a set of issues)."""
    if audited_slugs is None:
        keep_slugs = this_run_slugs
    else:
        out_of_scope = prior_slugs - audited_slugs
        keep_slugs = (this_run_slugs & audited_slugs) | out_of_scope

    first_seen: dict[str, str] = {}
    for slug in keep_slugs:
        if audited_slugs is not None and slug not in audited_slugs:
            # Out of scope this run: carry the prior timestamp forward unchanged.
            if slug in prior_first_seen:
                first_seen[slug] = prior_first_seen[slug]
            continue
        first_seen[slug] = prior_first_seen.get(slug, now.isoformat())
    return keep_slugs, first_seen


def _since_label(iso: str, *, now: datetime) -> str:
    try:
        seen = datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return "unknown"
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    days = max(0, (now - seen).days)
    date_label = seen.strftime("%Y-%m-%d")
    return f"{date_label} ({days}d)" if days > 0 else f"{date_label} (today)"


def _render_grouped_body(
    check: str,
    *,
    rows: dict[str, _FeedRow],
    first_seen: dict[str, str],
    city_of: Mapping[str, str],
    feed_context: Mapping[str, _FeedContext] | None,
    severity: str,
    now: datetime,
) -> str:
    n_feeds = len(rows)
    n_cities = len({city_of.get(slug, slug) for slug in rows})
    key = _issue_key("", check)
    guidance = _guidance_for(check)

    feeds_word = "feed" if n_feeds == 1 else "feeds"
    summary = f"**{n_feeds} {feeds_word}"
    if n_cities and n_cities != n_feeds:
        cities_word = "city" if n_cities == 1 else "cities"
        summary += f" across {n_cities} {cities_word}"
    summary += "** currently fail this check."

    parts = [MARKER, _key_marker(key), "", f"**Severity:** {severity}", "", summary]
    if guidance:
        parts += ["", guidance]

    # Tie-break by slug: `keep_slugs`/`rows` are built from sets, so without a deterministic
    # secondary key, feeds sharing an identical first-seen timestamp (e.g. several newly stamped
    # in the same run) could shuffle order between runs purely from set-iteration order, causing
    # a spurious body diff (and edit call) with no real state change.
    ordered_slugs = sorted(rows, key=lambda s: (first_seen.get(s, ""), s))
    parts += ["", "### Affected feeds", ""]
    parts.append("| Feed | City | Since | Severity | Count | Example |")
    parts.append("|---|---|---|---|---|---|")
    shown = ordered_slugs[:_MAX_ROWS]
    for slug in shown:
        row = rows[slug]
        since = _since_label(first_seen.get(slug, now.isoformat()), now=now)
        city = city_of.get(slug, slug)
        example = row.example.replace("|", "\\|").replace("\n", " ")
        parts.append(f"| `{slug}` | {city} | {since} | {row.severity} | {row.count} | {example} |")
    if len(ordered_slugs) > _MAX_ROWS:
        parts.append(f"| _...and {len(ordered_slugs) - _MAX_ROWS} more_ | | | | | |")

    documents = [(slug, rows[slug].documents) for slug in shown if rows[slug].documents]

    if check == "stale":
        parts += ["", "### Audit links", ""]
        for slug in shown:
            ctx = (feed_context or {}).get(slug)
            if ctx is None:
                continue
            links = []
            if ctx.feed_config_url:
                links.append(f"[feed config]({ctx.feed_config_url})")
            if ctx.city_config_url:
                links.append(f"[city config]({ctx.city_config_url})")
            if ctx.meetings_url:
                links.append(f"[city meetings page]({ctx.meetings_url})")
            if ctx.source_url:
                links.append(f"[provider source]({ctx.source_url})")
            if links:
                parts.append(f"- `{slug}` ({ctx.city}): " + ", ".join(links))

    parts += ["", _footer(check)]
    # The hidden state block carries every row, not just the displayed ones, so a check failing
    # on hundreds of feeds can push the body past GitHub's limit (createIssue then fails and the
    # whole audit run goes red). Shed state detail, least valuable first: long examples, then rows
    # (first_seen alone still preserves the "since" column).
    # A scoped run later falls back to the visible table, then to an explicit "(not re-evaluated
    # this run)" placeholder, for rows the state block no longer carries; it never invents detail.
    # The visible table is capped at _MAX_ROWS rows, so the last resort (first_seen for only the
    # displayed feeds) is bounded and always fits.
    head = "\n".join(parts)
    # Document links are as long as the source URLs they name, so they are capped here too:
    # keeping them in ``head`` would let no size-recovery attempt (which only sheds state
    # detail) ever make the body fit. The last resort drops them with a count instead.
    documents_block = _render_documents_block(documents)
    detail_block = _render_detail_block([rows[slug].detail for slug in shown])
    shown_first_seen = {slug: first_seen[slug] for slug in shown if slug in first_seen}
    attempts = (
        (first_seen, {}, True),
        (first_seen, {"example_chars": 120}, True),
        (first_seen, {"include_rows": False}, True),
        (shown_first_seen, {"include_rows": False}, True),
        (shown_first_seen, {"include_rows": False}, False),
    )
    for seen, kwargs, include_documents in attempts:
        body = head
        if include_documents:
            body += detail_block + documents_block
        body += "\n\n" + _render_state_block(check, seen, rows, **kwargs)
        if len(body) <= _MAX_BODY_CHARS:
            break
    return body


def _render_detail_block(details: list[str]) -> str:
    """The ``### Detail`` section, cut at a line break when it exceeds its budget."""
    text = "\n\n".join(d for d in details if d)
    if not text:
        return ""
    if len(text) > _MAX_DETAIL_CHARS:
        text = text[:_MAX_DETAIL_CHARS].rsplit("\n", 1)[0] + "\n\n_...detail cut off_"
    return f"\n\n### Detail\n\n{text}\n"


def _render_documents_block(documents: list, *, budget: int = _MAX_DOCUMENTS_CHARS) -> str:
    """The ``### Documents`` section, bounded so the issue body can always fit.

    Each feed contributes up to six full source URLs, so a check failing on dozens of feeds
    would otherwise exceed GitHub's body limit on its own. Feeds the budget cannot carry are
    omitted with a count, the same way the feed table caps at ``_MAX_ROWS``.
    """
    if not documents:
        return ""
    parts = ["", "### Documents", ""]
    omitted = 0
    used = 0
    for slug, links in documents:
        line = f"- `{slug}`: " + ", ".join(f"<{url}>" for url in links[:6])
        if used + len(line) + 1 > budget:
            omitted += 1
            continue
        parts.append(line)
        used += len(line) + 1
    if omitted:
        parts.append(f"- _...and {omitted} more feed(s) with document links omitted_")
    return "\n".join(parts)


def _sources_with_record_store(state_dir: Path) -> set[str]:
    """Source keys whose record store this run actually read (review/29, GH#2779).

    A run that restored no canonical state still names the cities it "audited", so this decides
    whether that run may close an issue on zero rows.
    """
    if not state_dir:
        return set()  # the pull degraded without a directory at all
    try:
        return {path.parent.name for path in Path(state_dir).glob("sources/*/episodes.json")}
    except OSError:
        return set()


# Checks whose rows are keyed by something other than the feed that was fetched (``view-cap`` rows
# are per provider), so any failed fetch leaves every prior row unverified.
_PROVIDER_KEYED_CHECKS = frozenset({"view-cap"})
# One "(all)" row counted across every source, so a scoped run only ever sees part of it.
_CATALOG_TOTAL_CHECKS = frozenset({"deferred-audio", "dead-audio"})


def _unevaluated_slugs(findings: list[Finding]) -> set[str]:
    """Feeds whose provider fetch failed: only the stored-data checks ran for them."""
    return {finding.slug for finding in findings if finding.check == "unreachable"}


def _stored_checked_slugs(findings: list[Finding]) -> set[str]:
    """Unreachable feeds whose stored-data checks still ran."""
    return {f.slug for f in findings if f.check == "unreachable" and f.stored_checked}


def _reconcile_grouped(
    findings: list[Finding],
    *,
    dry_run: bool,
    audited_slugs: set[str] | None,
    city_of: Mapping[str, str],
    feed_context: Mapping[str, _FeedContext] | None,
    existing: dict[str, dict],
    now: datetime,
    on_issue_created: Callable[[str, int], None] | None = None,
    on_new_rows: Callable[[str, int], None] | None = None,
    close_allowed: bool = True,
    skipped_checks: Collection[str] = (),
) -> tuple[int, int, int]:
    """Reconcile the consolidated (one-issue-per-check) model.

    ``on_issue_created(check, issue_number)`` fires only when this run *creates* a new issue for
    ``check``. ``on_new_rows(check, issue_number)`` fires when an existing issue gains one or
    more newly affected feed rows. Neither callback fires for cosmetic refreshes or changed
    detail on an existing row. Automated remediation uses both hooks so a fresh finding and a
    later table expansion each get one dispatch, not one dispatch per day the issue stays open.

    ``close_allowed=False`` (no record store was restored) reports ``SKIP-CLOSE`` instead of
    closing: an issue with zero rows is only "resolved" if the run actually read its records.

    Returns ``(created, updated, closed)``."""
    wanted = {
        check: rows
        for check, rows in _group_by_check(findings).items()
        if check not in _NON_ISSUE_CHECKS
    }
    unevaluated = _unevaluated_slugs(findings)
    created = updated = closed = 0

    all_checks = set(wanted) | {
        key
        for key in existing
        if not _is_per_slug_key(key) and key not in _LIFECYCLE_INCIDENT_CHECKS
    }
    for check in sorted(all_checks):
        # Not evaluated this run, so its open issue is neither rewritten nor closed.
        if check in skipped_checks:
            continue
        key = _issue_key("", check)
        rows = wanted.get(check, {})
        issue = existing.get(key)
        prior_body = issue.get("body", "") if issue else ""
        prior_state = _parse_state(prior_body)
        prior_first_seen: dict[str, str] = prior_state.get("first_seen") or {}
        prior_slugs = set(prior_first_seen)

        keep_slugs, first_seen = _merge_first_seen(
            prior_first_seen,
            prior_slugs,
            set(rows),
            audited_slugs=audited_slugs,
            now=now,
        )
        # Provider rows and catalog totals are not feed slugs, so a scoped run's feed scope would
        # discard them. It also only saw part of what they count: keep every prior row as it was,
        # and add only a provider it newly observed. A partial catalog total is never filed.
        partial_view = audited_slugs is not None and check in (
            _PROVIDER_KEYED_CHECKS | _CATALOG_TOTAL_CHECKS
        )
        if partial_view:
            if check in _CATALOG_TOTAL_CHECKS:
                rows = {}
            keep_slugs = prior_slugs | set(rows)
            first_seen = {s: prior_first_seen.get(s, now.isoformat()) for s in keep_slugs}
            rows = {s: row for s, row in rows.items() if s not in prior_slugs}
        # A feed that could not be fetched was not re-checked, so its prior row is neither
        # cleared nor closed: otherwise one provider outage resolves every open issue and the
        # next healthy run files them all again (#3302-#3304 -> #3322-#3324).
        if unevaluated and check != "unreachable":
            missed = unevaluated
            if is_stored_data_check(check):
                missed = unevaluated - _stored_checked_slugs(findings)
            not_checked = (
                prior_slugs if check in _PROVIDER_KEYED_CHECKS else prior_slugs & missed
            ) - set(rows)
            keep_slugs |= not_checked
            first_seen.update({s: prior_first_seen[s] for s in not_checked})
        # Rows for out-of-scope slugs that are being carried forward have no fresh Finding this
        # run (their source feed wasn't evaluated) — reuse the prior example/count/severity from
        # the hidden state block (full detail, unaffected by the visible table's _MAX_ROWS cap),
        # falling back to the visible table for older bodies that predate the state-row map, else
        # a placeholder that still shows the feed is affected without fabricating detail we don't
        # have this run.
        prior_rows_by_slug = _parse_state_rows(prior_state) or _parse_prior_rows(prior_body)
        merged_rows: dict[str, _FeedRow] = {}
        for slug in keep_slugs:
            if slug in rows:
                merged_rows[slug] = rows[slug]
            else:
                merged_rows[slug] = prior_rows_by_slug.get(
                    slug,
                    _FeedRow(
                        slug=slug, count=0, severity=WARN, example="(not re-evaluated this run)"
                    ),
                )

        if not merged_rows:
            if issue is None:
                continue
            if not close_allowed:
                # No record store was restored, so this run never read this check's records: it
                # cannot conclude "no feed currently fails this check" (#2779 closed that way).
                print(
                    f"SKIP-CLOSE {_grouped_title(check, n_feeds=0, n_cities=0)}: no record "
                    "store for the audited feeds this run"
                )
                continue
            if dry_run:
                print(f"CLOSE   {_grouped_title(check, n_feeds=0, n_cities=0)}")
            else:
                _gh(
                    "issue",
                    "close",
                    str(issue["number"]),
                    "--comment",
                    "✅ Resolved — no feed currently fails this check.",
                )
            closed += 1
            continue

        n_feeds = len(merged_rows)
        n_cities = len({city_of.get(s, s) for s in merged_rows})
        title = _grouped_title(check, n_feeds=n_feeds, n_cities=n_cities)
        severity = ERROR if any(r.severity == ERROR for r in merged_rows.values()) else WARN
        body = _render_grouped_body(
            check,
            rows=merged_rows,
            first_seen=first_seen,
            city_of=city_of,
            feed_context=feed_context,
            severity=severity,
            now=now,
        )
        sev_label = f"severity:{severity}"

        if issue is None:
            human_label = (
                ["--label", "needs:human-verification"] if check == "agenda-quality" else []
            )
            if dry_run:
                human_note = " [needs:human-verification]" if human_label else ""
                print(f"CREATE  {title}  [{sev_label}]{human_note}")
            else:
                created_url = _gh(
                    "issue",
                    "create",
                    "--title",
                    title,
                    "--body",
                    body,
                    "--label",
                    "signal:feed-health",
                    "--label",
                    "type:operations",
                    "--label",
                    sev_label,
                    *human_label,
                )
                if on_issue_created is not None:
                    number = _issue_number_from_url(created_url)
                    if number is not None:
                        on_issue_created(check, number)
            created += 1
            continue

        current_labels = _label_names(issue)
        desired_labels = {"signal:feed-health", "type:operations", sev_label}
        if check == "agenda-quality":
            desired_labels.add("needs:human-verification")
        to_remove = {
            lbl for lbl in current_labels if lbl.startswith("severity:") and lbl != sev_label
        }
        to_add = desired_labels - current_labels
        # A visible activity-log comment is posted only when the AFFECTED-FEED SET changes (a
        # feed newly failing or clearing) — not on every cosmetic body refresh (e.g. a "since"
        # day-count ticking over daily), which would just recreate the "chatty" problem as noisy
        # edits/comments instead of noisy issues.
        stable_changed = set(prior_slugs) != set(keep_slugs)
        title_changed = issue.get("title", "") != title
        body_changed = prior_body.strip() != body.strip()

        if not (body_changed or title_changed or to_add or to_remove):
            continue

        if dry_run:
            print(f"UPDATE  {title}{_label_note(to_add, to_remove)}")
        else:
            num = str(issue["number"])
            if body_changed or title_changed:
                _gh("issue", "edit", num, "--title", title, "--body", body)
                if stable_changed:
                    newly = sorted(set(keep_slugs) - set(prior_slugs))
                    cleared = sorted(set(prior_slugs) - set(keep_slugs))
                    msg_parts = []
                    if newly:
                        msg_parts.append(f"newly affected: {', '.join(newly)}")
                    if cleared:
                        msg_parts.append(f"cleared: {', '.join(cleared)}")
                    _gh(
                        "issue",
                        "comment",
                        num,
                        "--body",
                        _state_comment(check, "; ".join(msg_parts) or "state changed"),
                    )
            if to_add or to_remove:
                label_args = []
                for lbl in sorted(to_add):
                    label_args += ["--add-label", lbl]
                for lbl in sorted(to_remove):
                    label_args += ["--remove-label", lbl]
                _gh("issue", "edit", num, *label_args)
            if on_new_rows is not None and stable_changed:
                newly = set(keep_slugs) - set(prior_slugs)
                if newly:
                    on_new_rows(check, int(issue["number"]))
        updated += 1

    return created, updated, closed


def _group_lifecycle_incidents(findings: list[Finding]) -> dict[tuple[str, str], _FeedRow]:
    grouped: dict[tuple[str, str], list[Finding]] = {}
    for finding in findings:
        if finding.check in _LIFECYCLE_INCIDENT_CHECKS:
            grouped.setdefault((finding.check, finding.slug), []).append(finding)
    rows: dict[tuple[str, str], _FeedRow] = {}
    for key, group in grouped.items():
        example = group[0].message
        if len(example) > _MAX_EXAMPLE_CHARS:
            example = example[: _MAX_EXAMPLE_CHARS - 1] + "…"
        rows[key] = _FeedRow(
            slug=key[1],
            count=len(group),
            severity=ERROR if any(item.severity == ERROR for item in group) else group[0].severity,
            example=example,
        )
    return rows


def _reconcile_stale_incidents(
    findings: list[Finding],
    *,
    dry_run: bool,
    audited_slugs: set[str] | None,
    feed_context: Mapping[str, _FeedContext] | None,
    catalog: _StaleCatalog,
    now: datetime,
    suppressed_checks: set[str] | None = None,
    close_allowed: bool = True,
) -> tuple[int, int, int]:
    """Reconcile lifecycle findings into batch issues, one checklist line per feed.

    ``close_allowed=False`` (no record store was restored) reports ``SKIP-CLOSE`` instead of
    resolving a line: these checks read records too, so an empty pull is not a recovery.
    """
    suppressed_checks = suppressed_checks or set()
    wanted = {
        key: row
        for key, row in _group_lifecycle_incidents(findings).items()
        if key[0] not in suppressed_checks
    }
    findings_by_slug: dict[str, list[Finding]] = {}
    for finding in findings:
        findings_by_slug.setdefault(finding.slug, []).append(finding)
    today = f"{now:%Y-%m-%d}"
    created = updated = closed = 0

    def _responded(slug: str) -> bool:
        return not any(f.check == "unreachable" for f in findings_by_slug.get(slug, []))

    def _recovered(check: str, slug: str) -> bool:
        """Whether an incident that produced no finding this run is really over."""
        if audited_slugs is not None and slug not in audited_slugs:
            return False
        context = (feed_context or {}).get(slug)
        if check == "stale":
            suppressed_by_config = context is not None and not context.checks_staleness
        else:
            suppressed_by_config = context is not None and context.lifecycle_status != "dormant"
        inconclusive = any(
            f.check == "unreachable" or (f.check == "empty" and f.severity == ERROR)
            for f in findings_by_slug.get(slug, [])
        )
        if inconclusive and not suppressed_by_config:
            return False
        if not close_allowed:
            print(f"SKIP-CLOSE {slug}: no record store for the audited feeds")
            return False
        return True

    def _refreshed(row: dict) -> dict:
        key = (row["check"], row["slug"])
        fresh = wanted.get(key)
        if fresh is None and _recovered(*key):
            return {**row, "resolved": today}
        if audited_slugs is not None and key[1] not in audited_slugs:
            return row
        update = {**row, "provider_responded": _responded(key[1])}
        if fresh is not None:
            evidence = {"severity": fresh.severity, "count": fresh.count, "example": fresh.example}
            if any(row.get(name) != value for name, value in evidence.items()):
                update.update(evidence, last_observed=now.isoformat())
        return update

    for batch in catalog.batches:
        batch["incidents"] = [
            row if row.get("resolved") or row["check"] in suppressed_checks else _refreshed(row)
            for row in batch["incidents"]
        ]

    listed = {
        (row["check"], row["slug"])
        for batch in catalog.batches
        for row in batch["incidents"]
        if not row.get("resolved")
    }

    def _place(incident: dict) -> None:
        for batch in reversed(catalog.batches):
            if len(batch["incidents"]) < stale_batch.CAPACITY:
                batch["incidents"].append(incident)
                return
        catalog.batches.append({"number": None, "title": "", "body": "", "incidents": [incident]})

    def _new_incident(key: tuple[str, str], row: _FeedRow, first_seen: str) -> dict:
        return {
            "check": key[0],
            "slug": key[1],
            "first_seen": first_seen,
            "last_observed": now.isoformat(),
            "severity": row.severity,
            "count": row.count,
            "example": row.example,
            "provider_responded": _responded(key[1]),
            "prior": catalog.history.get(key, []),
        }

    # Per-feed issues from before batches: fold each open one into a batch, then close it.
    folded: list[dict] = []
    skipped_parents: set[int] = set()
    for key, issue in sorted(catalog.legacy_open.items()):
        if key[0] in suppressed_checks:
            continue
        if audited_slugs is not None and key[1] not in audited_slugs:
            match = _STALE_INCIDENT_RE.search(str(issue.get("body") or ""))
            if match:
                skipped_parents.add(int(match.group(4)))
            continue
        state = _parse_stale_state(issue.get("body") or "")
        row = wanted.get(key)
        if row is None and not _recovered(*key):
            row = _FeedRow(
                slug=key[1],
                count=int(state.get("count") or 1),
                severity=str(state.get("severity") or WARN),
                example=str(state.get("example") or "(not re-evaluated this run)"),
            )
        if row is None:
            folded.append({**issue, "reason": "✅ Resolved — the feed no longer fails this check."})
            continue
        if key not in listed:
            _place(_new_incident(key, row, str(state.get("first_seen") or now.isoformat())))
            listed.add(key)
        folded.append({**issue, "reason": "Folded into the stale-feed batch issue."})

    for key, row in sorted(wanted.items()):
        if key not in listed and key not in catalog.legacy_open:
            _place(_new_incident(key, row, now.isoformat()))

    for batch in catalog.batches:
        incidents = batch["incidents"]
        if not incidents:
            continue
        opened = _batch_date(batch, now)
        title = _batch_title(opened, incidents)
        body = _render_batch_body(incidents, feed_context)
        open_rows = [row for row in incidents if not row.get("resolved")]
        severity = ERROR if any(r["severity"] == ERROR for r in open_rows) else WARN
        labels = {
            "signal:feed-health",
            "type:operations",
            f"severity:{severity}",
            "needs:human-verification",
        }
        if batch["number"] is None:
            if not open_rows:
                continue
            if dry_run:
                print(f"CREATE  {title}")
            else:
                output = _gh(
                    "issue",
                    "create",
                    "--title",
                    title,
                    "--body",
                    body,
                    *(arg for label in sorted(labels) for arg in ("--label", label)),
                )
                batch["number"] = _created_issue_number(output)
            created += 1
            continue
        prior_body = batch.get("body") or ""
        start = body.index(_GENERATED_START)
        end = body.index(_GENERATED_END) + len(_GENERATED_END)
        body = _replace_generated(prior_body, body[start:end])
        current = _label_names(batch)
        to_add = labels - current
        to_remove = {x for x in current if x.startswith("severity:") and x not in labels}
        changed = body.strip() != prior_body.strip() or batch.get("title") != title
        number = str(batch["number"])
        if changed or to_add or to_remove:
            if dry_run:
                print(f"UPDATE  {title}{_label_note(to_add, to_remove)}")
            else:
                args = ["issue", "edit", number]
                if changed:
                    args += ["--title", title, "--body", body]
                for label in sorted(to_add):
                    args += ["--add-label", label]
                for label in sorted(to_remove):
                    args += ["--remove-label", label]
                _gh(*args)
            updated += 1
        if not open_rows:
            if dry_run:
                print(f"CLOSE   {title}")
            else:
                _gh("issue", "close", number, "--comment", "✅ Every feed here is resolved.")
            closed += 1

    # Only after the batch holds them, so a failed write never drops an incident.
    for issue in folded + [
        {**parent, "reason": "Replaced by the single stale-feed batch issue."}
        for parent in (catalog.legacy_parents if not suppressed_checks else [])
        if int(parent["number"]) not in skipped_parents
    ]:
        if dry_run:
            print(f"CLOSE   {issue.get('title', issue['number'])}")
        else:
            _gh("issue", "close", str(issue["number"]), "--comment", issue["reason"])
        closed += 1

    return created, updated, closed


def _is_per_slug_key(key: str) -> bool:
    return "::" in key


_ROW_RE = re.compile(r"^\| `([^`]+)` \| [^|]* \| [^|]* \| (\w+) \| (\d+) \| (.*) \|$", re.MULTILINE)


def _parse_prior_rows(body: str) -> dict[str, _FeedRow]:
    """Best-effort recovery of a prior run's per-feed detail from the rendered table, used only
    to avoid fabricating a severity/example/count for an out-of-scope feed being carried forward
    -- notably severity, so a carried-forward ERROR-severity feed can't silently downgrade an
    issue to `severity:warn` just because it wasn't re-evaluated this run."""
    rows: dict[str, _FeedRow] = {}
    for match in _ROW_RE.finditer(body or ""):
        slug, severity, count, example = match.groups()
        rows[slug] = _FeedRow(slug=slug, count=int(count), severity=severity, example=example)
    return rows


# ---------------------------------------------------------------------------
# Per-slug (one-issue-per-(slug, check)) model — meetings-url-* only
# ---------------------------------------------------------------------------


def _reconcile_per_slug(
    findings: list[Finding],
    *,
    dry_run: bool,
    audited_slugs: set[str] | None,
    existing: dict[str, dict],
) -> tuple[int, int, int]:
    relevant = [f for f in findings if f.check in _PER_SLUG_CHECKS]
    wanted = {
        _issue_key(f.slug, f.check): (f, _body(f.message, f.severity, f.check, f.slug))
        for f in relevant
    }
    scoped_existing = {
        key: issue
        for key, issue in existing.items()
        if "::" in key and (audited_slugs is None or key.split("::", 1)[0] in audited_slugs)
    }

    created = updated = closed = 0
    for key, (finding, body) in wanted.items():
        title = _title(finding.slug, finding.check)
        sev_label = f"severity:{finding.severity}"
        if key in scoped_existing:
            issue = scoped_existing[key]
            desired_labels = {
                "signal:feed-health",
                "type:operations",
                sev_label,
                "needs:human-verification",
            }
            current_labels = _label_names(issue)
            to_remove = {
                lbl for lbl in current_labels if lbl.startswith("severity:") and lbl != sev_label
            }
            to_add = desired_labels - current_labels
            body_changed = issue.get("body", "").strip() != body.strip()
            if body_changed or to_add or to_remove:
                if dry_run:
                    print(f"UPDATE  {title}{_label_note(to_add, to_remove)}")
                else:
                    num = str(issue["number"])
                    if body_changed:
                        _gh("issue", "edit", num, "--body", body)
                        comment = _state_comment(
                            finding.check, finding.message, severity=finding.severity
                        )
                        _gh("issue", "comment", num, "--body", comment)
                    if to_add or to_remove:
                        label_args = []
                        for lbl in sorted(to_add):
                            label_args += ["--add-label", lbl]
                        for lbl in sorted(to_remove):
                            label_args += ["--remove-label", lbl]
                        _gh("issue", "edit", num, *label_args)
                updated += 1
        else:
            if dry_run:
                print(f"CREATE  {title}  [{sev_label}] [needs:human-verification]")
            else:
                _gh(
                    "issue",
                    "create",
                    "--title",
                    title,
                    "--body",
                    body,
                    "--label",
                    "signal:feed-health",
                    "--label",
                    "type:operations",
                    "--label",
                    sev_label,
                    "--label",
                    "needs:human-verification",
                )
            created += 1

    for key, issue in scoped_existing.items():
        if key in wanted:
            continue
        check_name = key.split("::", 1)[1] if "::" in key else ""
        title = issue.get("title", key)
        if (
            check_name in _PER_SLUG_CHECKS
            and "needs:human-verification" in _label_names(issue)
            and not _is_obsolete_meetings_url_issue(issue, check_name)
        ):
            if dry_run:
                print(f"SKIP-CLOSE (needs:human-verification)  {title}")
            continue
        if dry_run:
            print(f"CLOSE   {title}")
        else:
            _gh(
                "issue",
                "close",
                str(issue["number"]),
                "--comment",
                "✅ Resolved — the feed-health check now passes.",
            )
        closed += 1

    return created, updated, closed


def reconcile(
    findings: list[Finding],
    *,
    dry_run: bool,
    audited_slugs: set[str] | None = None,
    city_of: Mapping[str, str] | None = None,
    feed_context: Mapping[str, _FeedContext] | None = None,
    github_repo: str | None = None,
    now: datetime | None = None,
    on_issue_created: Callable[[str, int], None] | None = None,
    on_new_rows: Callable[[str, int], None] | None = None,
    close_allowed: bool = True,
    pending_storage: object | None = None,
    skipped_checks: Collection[str] = (),
) -> int:
    """Reconcile the current findings against open GitHub issues.

    ``pending_storage`` enables the confirm-before-open gate (:mod:`citypods.audit_confirm`):
    transient-prone checks must be bad on two runs ~a day apart before a *new* issue opens.

    ``city_of`` maps feed slug -> owning city/entity slug (for the consolidated model's
    per-city count and display column); feeds absent from the mapping display under their own
    slug. ``audited_slugs`` restricts which feeds this run may create/update/close rows or
    issues for (``None`` = every feed was evaluated, e.g. an unscoped run).
    ``on_issue_created`` and ``on_new_rows`` only apply to the consolidated (grouped) model;
    per-slug and stale-cohort checks have no remediation hook. ``close_allowed=False`` (the run
    restored no record store for the audited feeds) keeps grouped and stale-cohort issues open:
    ``reconcile`` cannot report "no feed currently fails this check" for records it never read.
    The per-slug checks are live probes, not record checks, so they still close normally."""
    now = now or datetime.now(UTC)
    city_of = city_of or {}
    github_repo = github_repo or os.environ.get("GITHUB_REPOSITORY")
    # _open_issues() is read-only (gh issue list), so it's safe to call in dry-run too -- forcing
    # existing={} there collapsed every UPDATE/CLOSE/SKIP-CLOSE branch into CREATE, making the
    # preview useless for telling a stamping-everything-new run from a real reconcile.
    existing = _open_issues()
    stale_catalog = _open_stale_catalog()
    if pending_storage is not None:
        open_checks = {k.split("::")[-1] for k in existing}
        pending = load_pending(pending_storage)
        findings, new_pending, held = apply_confirmation(
            findings,
            pending or {},
            now=now,
            checks_with_open_issue=open_checks,
            audited_slugs=audited_slugs,
            skipped_checks=skipped_checks,
            unevaluated_slugs=_unevaluated_slugs(findings),
            stored_checked_slugs=_stored_checked_slugs(findings),
        )
        for f in held:
            print(f"  HOLD  {f.slug} [{f.check}] awaiting a second bad run before opening")
        if not dry_run and pending is not None:
            save_pending(pending_storage, new_pending)

    c0, u0, cl0 = _reconcile_stale_incidents(
        findings,
        dry_run=dry_run,
        audited_slugs=audited_slugs,
        feed_context=feed_context,
        catalog=stale_catalog,
        now=now,
        # GH#975 performs the one-time conversion of legacy GH#774 with its historical
        # first-seen values. Until that open marker-owned issue is converted/closed, do not
        # create a duplicate native stale cohort. Dormant-resumed incidents can proceed now.
        suppressed_checks={"stale"} if _issue_key("", "stale") in existing else set(),
        close_allowed=close_allowed,
    )
    c1, u1, cl1 = _reconcile_grouped(
        findings,
        dry_run=dry_run,
        audited_slugs=audited_slugs,
        city_of=city_of,
        feed_context=feed_context,
        existing=existing,
        now=now,
        on_issue_created=on_issue_created,
        on_new_rows=on_new_rows,
        close_allowed=close_allowed,
        skipped_checks=skipped_checks,
    )
    c2, u2, cl2 = _reconcile_per_slug(
        findings,
        dry_run=dry_run,
        audited_slugs=audited_slugs,
        existing=existing,
    )
    created, updated, closed = c0 + c1 + c2, u0 + u1 + u2, cl0 + cl1 + cl2
    print(f"\n{created} created, {updated} updated, {closed} closed.")
    return created + updated  # nonzero exit-ish signal handled by caller if desired


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="print actions; touch nothing")
    ap.add_argument(
        "--enclosures",
        action="store_true",
        help="also probe each feed's newest enclosures, on top of the budget",
    )
    ap.add_argument(
        "--enclosure-budget",
        type=int,
        default=0,
        help="served enclosure links to probe this run, rotating through the catalog",
    )
    ap.add_argument(
        "--meetings-urls",
        action="store_true",
        help="HEAD-probe each city's meetings_url (one probe per unique URL)",
    )
    ap.add_argument("--city", help="audit only this slug")
    ap.add_argument(
        "--confirm-findings",
        action="store_true",
        help="hold transient checks until bad on two runs; first-bad times live in storage",
    )
    ap.add_argument(
        "--timeline-diagnostics",
        help="write timeline/audio duration diagnostics as JSONL for review/PR6 gating",
    )
    ap.add_argument(
        "--persist-timeline-integrity",
        action="store_true",
        help="persist confirmed timeline/audio repair flags to durable state",
    )
    ap.add_argument(
        "--timeline-repair-min-delta",
        type=float,
        help=(
            "when persisting timeline/audio repair flags, select only rows whose stream "
            "duration delta is at least this many seconds"
        ),
    )
    ap.add_argument(
        "--timeline-repair-cohort",
        help="stamp selected timeline/audio repair flags with this cohort label",
    )
    ap.add_argument(
        "--timeline-finding-min-delta",
        type=float,
        default=1.0,
        help=(
            "minimum stream duration delta, in seconds, before rendered-duration-mismatch "
            "becomes a feed-health finding"
        ),
    )
    ap.add_argument(
        "--unexpected-body-evidence",
        help=(
            "write the rows behind each unexpected-body finding to this JSON path, for "
            "scripts/remedy_unexpected_bodies.py (read-only; adds no provider fetches)"
        ),
    )
    ap.add_argument(
        "--issue",
        type=int,
        help="scope audit/evidence collection to sources affected by this issue number",
    )
    ap.add_argument("--site-config", default="config/site_config.yml")
    ap.add_argument("--config-dir", default="config")
    ap.add_argument("--body-coverage-report", help="write retained/current body coverage only")
    ap.add_argument("--decision-comparison-input", help="read a local reviewed-case/history bundle")
    ap.add_argument(
        "--decision-comparison-report", help="write remembered-decision comparison only"
    )
    args = ap.parse_args(argv)
    if args.decision_comparison_input or args.decision_comparison_report:
        if not (args.decision_comparison_input and args.decision_comparison_report):
            ap.error("decision comparison requires both input and report paths")
        if (
            args.body_coverage_report
            or args.dry_run
            or args.city
            or args.enclosures
            or args.meetings_urls
            or args.timeline_diagnostics
            or args.persist_timeline_integrity
            or args.timeline_repair_min_delta is not None
            or args.timeline_repair_cohort
            or args.timeline_finding_min_delta != 1.0
            or args.issue
            or args.unexpected_body_evidence
        ):
            ap.error("decision comparison cannot combine with other audit/action modes")
        from citypods.remedy_ledger import (
            _unique_json_object,
            compare_decisions,
            fold_events,
            parse_event,
        )

        input_path = Path(args.decision_comparison_input)
        output_path = Path(args.decision_comparison_report)
        if input_path.resolve() == output_path.resolve():
            ap.error("decision report cannot overwrite its input")
        bundle = json.loads(input_path.read_text(), object_pairs_hook=_unique_json_object)
        if not isinstance(bundle, dict) or set(bundle) != {
            "schema_version",
            "coverage",
            "events",
            "evidence",
            "config_hash",
            "policy_hash",
        }:
            raise ValueError("comparison bundle: missing or unknown fields")
        if type(bundle["schema_version"]) is not int or bundle["schema_version"] != 1:
            raise ValueError("comparison bundle: unsupported schema")
        if not isinstance(bundle["events"], list):
            raise ValueError("comparison bundle: events must be a list")
        groups = {}
        for payload in bundle["events"]:
            event = parse_event(payload)
            groups.setdefault(event.decision_id, []).append(event)
        decisions = {key: fold_events(events) for key, events in groups.items()}
        rows = compare_decisions(
            bundle["coverage"],
            decisions,
            evidence=bundle["evidence"],
            config_hash=bundle["config_hash"],
            policy_hash=bundle["policy_hash"],
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=output_path.parent, delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(
                    json.dumps({"schema_version": 1, "rows": rows}, indent=2, sort_keys=True) + "\n"
                )
            os.replace(temporary_path, output_path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        print(f"decision comparison: wrote {len(rows)} case(s) to {output_path}")
        return 0
    if args.body_coverage_report and (
        args.persist_timeline_integrity
        or args.timeline_diagnostics
        or args.issue
        or args.unexpected_body_evidence
        or args.enclosures
        or args.meetings_urls
    ):
        ap.error("--body-coverage-report cannot combine with other audit/action modes")
    if args.enclosure_budget and args.enclosure_budget < 10:
        ap.error("--enclosure-budget must be 0 or at least 10 so the rotation can advance")
    if args.persist_timeline_integrity and not args.timeline_diagnostics:
        ap.error("--persist-timeline-integrity requires --timeline-diagnostics")
    if args.persist_timeline_integrity and args.timeline_repair_min_delta is None:
        ap.error("--persist-timeline-integrity requires --timeline-repair-min-delta")
    if args.persist_timeline_integrity and not args.timeline_repair_cohort:
        ap.error("--persist-timeline-integrity requires --timeline-repair-cohort")
    if args.timeline_repair_min_delta is not None and args.timeline_repair_min_delta < 0:
        ap.error("--timeline-repair-min-delta must be >= 0")
    if args.timeline_finding_min_delta < 0:
        ap.error("--timeline-finding-min-delta must be >= 0")

    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    if args.city:
        cities = [c for c in cities if c.slug == args.city or c.city_entity == args.city]
    elif args.issue:
        affected_slugs = _resolve_affected_sources(
            args.issue, github_repo=site_config.get("github_repo")
        )
        if affected_slugs:
            affected_keys = {source_key(c) for c in cities if c.slug in affected_slugs}
            cities = [c for c in cities if source_key(c) in affected_keys]
            print(
                f"issue #{args.issue}: scoped audit to {len(cities)} feed(s) across "
                f"{len(affected_keys)} source(s)"
            )
        elif args.unexpected_body_evidence:
            cities = [
                c
                for c in cities
                if source_body_filter(c.source) is not None or source_body_inclusions(c.source)
            ]
        else:
            ap.error(f"could not resolve affected feeds from issue #{args.issue}")
    elif args.unexpected_body_evidence:
        cities = [
            c
            for c in cities
            if source_body_filter(c.source) is not None or source_body_inclusions(c.source)
        ]

    # Pull the canonical record store from the bucket before auditing it. Without this, the
    # audit only ever saw whatever actions/cache/restore's "build-state-" prefix match happened
    # to land on — which collides with audio.yml's per-shard caches and preview.yml's PR caches,
    # so it could compare an EDL and a served-duration captured at two different points in the
    # pipeline's history and file a false-positive timeline-duration-mismatch/
    # timeline-short-coverage finding.
    output_dir = "docs"
    if args.body_coverage_report:
        from citypods.remedy_policy import material_evidence_hash
        from citypods.state import resolve_state_dir

        local_state = resolve_state_dir(site_config, Path(output_dir))
        snapshot_notice = (
            f"local-state-snapshot:{local_state}; canonical state was not synchronized; "
            "locally available state may omit retained history; completeness remains unknown"
        )
        evidence = []
        now = datetime.now(UTC)
        audit_all(
            cities,
            site_config=site_config,
            output_dir=output_dir,
            now=now,
            body_coverage_evidence=evidence,
            body_coverage_only=True,
        )
        for source in evidence:
            source["diagnostics"].append(snapshot_notice)
        evidence.sort(key=lambda source: source["source_key"])
        selectors = [
            {"slug": city.slug, "source_key": source_key(city), "source": city.source}
            for city in cities
        ]
        policies = [
            {"slug": city.slug, "policy": city.extra.get("remedy_policy")} for city in cities
        ]
        catalog = [observation for source in evidence for observation in source["observations"]]
        totals = {}
        for source in evidence:
            for name, value in source["totals"].items():
                totals[name] = totals.get(name, 0) + value
        payload = {
            "schema_version": 1,
            "observed_at": now.isoformat(),
            "config_hash": material_evidence_hash(selectors),
            "policy_hash": material_evidence_hash(policies),
            "catalog_hash": material_evidence_hash(catalog),
            "material_hash": material_evidence_hash(
                {
                    "selectors": selectors,
                    "policies": policies,
                    "catalog": catalog,
                }
            ),
            "sources": evidence,
            "totals": totals,
        }
        path = Path(args.body_coverage_report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        print(f"body coverage: {snapshot_notice}")
        print(f"body coverage: wrote {len(evidence)} source(s) to {path}")
        return 0
    state_dir = pull_canonical_state(site_config, output_dir)
    # A state pull that restored nothing must not be read as "every check is clean": closing an
    # issue claims "no feed currently fails this check", which needs the record store it reads.
    audited_sources = {source_key(city) for city in cities}
    missing_stores = audited_sources - _sources_with_record_store(state_dir)
    close_allowed = not missing_stores
    if missing_stores:
        names = sorted({c.city_entity or c.slug for c in cities if source_key(c) in missing_stores})
        print(
            f"::warning::no record store for {', '.join(names)} "
            f"({', '.join(sorted(missing_stores))}); no issue will close"
        )

    unexpected_evidence_only = bool(args.unexpected_body_evidence and args.dry_run)
    timeline_diagnostics: list[dict] | None = [] if args.timeline_diagnostics else None
    unexpected_evidence: list | None = [] if args.unexpected_body_evidence else None
    now = datetime.now(UTC)
    baseline = None
    if args.persist_timeline_integrity and not args.dry_run:
        baseline = tempfile.TemporaryDirectory()
        snapshot_records(
            Path(state_dir),
            [source_key(city) for city in cities],
            Path(baseline.name),
        )
    skipped_checks: set[str] = set()
    findings = audit_all(
        cities,
        site_config=site_config,
        output_dir=output_dir,
        check_enclosures_net=args.enclosures,
        enclosure_budget=args.enclosure_budget,
        persist_enclosure_state=not args.dry_run,
        skipped_checks=skipped_checks,
        check_meetings_urls_net=args.meetings_urls,
        timeline_diagnostics=timeline_diagnostics,
        unexpected_evidence=unexpected_evidence,
        unexpected_evidence_only=unexpected_evidence_only,
        persist_timeline_integrity=args.persist_timeline_integrity and not args.dry_run,
        timeline_repair_min_delta=args.timeline_repair_min_delta,
        timeline_repair_cohort=args.timeline_repair_cohort,
        timeline_finding_min_delta=args.timeline_finding_min_delta,
        now=now,
    )
    if args.timeline_diagnostics and timeline_diagnostics is not None:
        path = Path(args.timeline_diagnostics)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w") as f:
            for row in timeline_diagnostics:
                f.write(json.dumps(row, sort_keys=True) + "\n")
        print(f"timeline diagnostics: wrote {len(timeline_diagnostics)} row(s) to {path}")
    if args.unexpected_body_evidence and unexpected_evidence is not None:
        from citypods.audit_remedy import write_evidence_file

        path = Path(args.unexpected_body_evidence)
        count = write_evidence_file(unexpected_evidence, path, repo_root=".")
        print(f"unexpected-body evidence: wrote {count} source bundle(s) to {path}")
    if args.persist_timeline_integrity and not args.dry_run:
        storage = make_storage(site_config, site_config.get("base_url", ""), output_dir)
        pushed = push_record_changes(
            storage,
            Path(state_dir),
            Path(baseline.name),
            [source_key(city) for city in cities],
        )
        baseline.cleanup()
        print(f"timeline integrity: pushed {pushed} state file(s)")
    for f in findings:
        print(f"  {f.severity:5} {f.slug} [{f.check}] {f.message}")

    if unexpected_evidence_only:
        # Evidence collection is fail-closed: a source whose provider could not be fetched
        # contributed no bundle, so a "0 bundles" result is not proof that nothing was
        # unexpected (issue #2280: missing provider-proxy secrets silently produced exactly that).
        unreachable = sorted(f.slug for f in findings if f.check == "unreachable")
        if unreachable:
            print(
                f"unexpected-body evidence: INCOMPLETE; {len(unreachable)} source(s) unreachable: "
                + ", ".join(unreachable),
                file=sys.stderr,
            )
            return 3
        return 0

    if not args.dry_run:
        _ensure_labels()
    # Any run that audited only part of the catalog may only touch that part's rows: without this
    # an ``--issue`` run reads every unaudited feed as "clear" and closes its findings.
    audited_slugs = {c.slug for c in cities} if (args.city or args.issue) else None
    city_of = {c.slug: (c.city_entity or c.slug) for c in cities}
    github_repo = site_config.get("github_repo")
    feed_context = {c.slug: _feed_context(c, github_repo=github_repo, now=now) for c in cities}
    newly_created: dict[str, int] = {}
    newly_affected: dict[str, int] = {}
    reconcile(
        findings,
        pending_storage=(
            make_storage(site_config, site_config.get("base_url", ""), output_dir)
            if args.confirm_findings
            else None
        ),
        skipped_checks=skipped_checks,
        dry_run=args.dry_run,
        audited_slugs=audited_slugs,
        city_of=city_of,
        feed_context=feed_context,
        github_repo=github_repo,
        now=now,
        on_issue_created=newly_created.__setitem__,
        on_new_rows=newly_affected.__setitem__,
        close_allowed=close_allowed,
    )
    remedy_issues = {
        issue_number
        for check, issue_number in (*newly_created.items(), *newly_affected.items())
        if check == "unexpected-body"
    }
    for issue_number in sorted(remedy_issues):
        _dispatch_remedy_workflow(issue_number, github_repo=github_repo)
    return 0


if __name__ == "__main__":
    sys.exit(main())
