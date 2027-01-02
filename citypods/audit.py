"""Feed-health checks shared by ``citypods doctor`` (local) and the scheduled audit job.

Each check encodes a failure mode we actually hit while onboarding the first cities, so
the audit catches the next instance automatically instead of by manual investigation:

  * ``stale``          — Denton's Granicus silently stopped getting committee meetings.
  * ``view-cap``       — Granicus RSS is hard-capped at 100 items/view, so busy views drop
                         low-frequency bodies (the reason Denton/Fort Worth needed Swagit /
                         multi-view).
  * ``empty`` / ``drift`` — a wrong ``body`` filter, denylist, or provider HTML/API change
                         leaves a feed with too few / zero episodes.
  * ``unexpected-body`` — a source emits a new or repeated excluded body/title label not
                           covered by the city's configured body feeds or exact one-off inclusion.
  * ``rehost-backlog`` — the audio pipeline is wholly stalled (bad storage creds / ffmpeg),
                         so an HLS-only feed never gets a playable enclosure.
  * ``dead-enclosure`` — a served audio link that fails; rotates through the whole catalog
                         (:mod:`citypods.enclosure_rotation`).
  * ``dead-audio``     — one project-wide alert when too many episodes can't be materialized at
                         all (keyless Swagit source with no usable page media, issue #120).
  * ``deferred-audio`` — one project-wide tracker of episodes failing audio and waiting to
                         retry (any error code), so no failing population stays invisible.
  * ``media-too-large`` — the source-media size guard (issue #497) rejected an episode before
                         ffmpeg started; rare by design, so each is its own visible finding
                         rather than aggregate/backoff noise.
  * ``publisher-refused`` — one feed has many recordings the publisher keeps refusing and none of
                         them was ever hosted: a blocked host, which age-based settling would
                         otherwise keep quiet.
  * ``embedded-chapter-sync`` — chaptered MP3 ID3 tag, ``<podcast:chapters>`` JSON sidecar, and
                         notes TOC disagree (review/62 §13.1/§13.5).
  * ``agenda-quality-settled`` — report-only (never filed): the agenda rejections the
                         ``agenda-quality`` check excludes as settled, so a decision backlog stays
                         visible without keeping an issue open (#2779).

The check functions are pure (no network) so they unit-test from fixtures; ``audit_city``
does the one fetch and wires them together, taking injectable ``head`` / ``view_counts`` so
the network-touching checks stay testable too.

Issue #109 adds three-way triage so the audit only files actionable tickets:
  (a) pending backlog     — episodes in-flight but not yet materialized  → suppress
  (b) provider-dropped    — episodes left the provider window but are archived → expected
  (c) genuine regression  — previously-live content is now genuinely gone → file
Counts and the inferred cause appear in every filed finding's message.
"""

from __future__ import annotations

import copy
import itertools
import json
import math
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from citypods.agenda_text import (
    AGENDA_TEXT_QUALITY_VERSION,
    is_terminal_agenda_rejection,
    is_unpublished_agenda,
)
from citypods.bodies import (
    BodyInclusion,
    BodySelector,
    ExactBodyLabel,
    body_key,
    canonical_body,
    filter_by_body,
    matches,
    matches_exact_body_label,
    record_matches_body,
    source_body_filter,
    source_body_inclusions,
)
from citypods.chapters import (
    episode_served_chapters,
    served_chapters_current_plan,
    served_chapters_plan,
    served_chapters_plan_is_stale,
    served_chapters_plan_label,
)
from citypods.durations import set_served_duration_seconds
from citypods.integrity import (
    REPAIR_AUDIO_REMATERIALIZE,
    REPAIR_TIMELINE_REPLAN,
    REPAIR_TRANSCRIPT_REGENERATE,
    build_timeline_audio_integrity,
    clear_resolved_timeline_audio_integrity,
    set_timeline_audio_integrity,
    timeline_audio_integrity,
)
from citypods.media import AudioDurationProbe
from citypods.membership import (
    ROSTER_SOURCE_KINDS,
    MembershipClaim,
    MembershipSourceResult,
    compare_roll_calls,
    configured_membership_sources,
    departed_members,
    fetch_membership_source_outcomes,
    load_membership,
    newest_term_start,
    surname_key,
)
from citypods.models import City, Episode, MembershipRecord
from citypods.providers.base import MEDIA_DEAD, ProviderError
from citypods.records import (
    PUBLISHER_ARCHIVE_AGE,
    PUBLISHER_ARCHIVE_ATTEMPTS,
    RETRY_STALLED_AFTER,
    SETTLED_PERSISTENT_ATTEMPTS,
    SETTLED_TRANSIENT_ATTEMPTS,
    audio_failure_settled,
    audio_retry_due,
    audio_retry_stalled,
    audio_tries_to_settle,
    open_audio_failure,
)
from citypods.remedy_dispositions import (
    DispositionIndex,
    blocking_disposition,
    load_dispositions,
)
from citypods.remedy_dispositions import label_key as disposition_label_key
from citypods.security import MediaSourceTooLargeError, redact_subprocess_text
from citypods.stale_hints import (
    collect_stale_hints,
    describe_hint,
    stale_feed_notes,
    staleness_metrics,
)
from citypods.timeline import edl_duration, timeline_digest

ERROR = "error"
WARN = "warn"

# Report-only check naming the agenda rejections ``check_agenda_quality`` excludes as settled
# (#2779). `scripts/audit_feeds.py` lists it in ``_NON_ISSUE_CHECKS``, so it appears with the run's
# findings and files nothing.
AGENDA_SETTLED_CHECK = "agenda-quality-settled"

# A configured membership source that returns no rows is a silent roster failure: the sync is
# best-effort, so without this check the ledger simply stops updating.
MEMBERSHIP_SOURCE_EMPTY_CHECK = "membership-source-empty"
ROSTER_MISMATCH_CHECK = "roster-mismatch"

# Project-wide audio-failure alert (issue #120): file a single aggregate finding when the number
# of episodes that can't be materialized crosses this many across all feeds, so a creeping rise in
# dead audio surfaces as one auto-closing ticket rather than per-feed noise (deferred meetings are
# tracked separately by check_deferred_audio_aggregate).
# Override via defaults.dead_audio_alert_threshold.
DEAD_AUDIO_ALERT_THRESHOLD = 10


@dataclass(frozen=True)
class Finding:
    slug: str
    check: str
    severity: str
    message: str
    # Set on ``unreachable`` when the stored-data checks still had records to read.
    stored_checked: bool = False
    # Markdown too long for the issue table's cell; the tracker gives it its own section.
    detail: str = ""


@dataclass(frozen=True)
class UnexpectedBodyEvidence:
    """One source's ``unexpected-body`` rows plus the context needed to classify them.

    Collected during the audit's own fetch, so automated remediation
    (:mod:`citypods.audit_remedy`) never re-fetches a provider or re-derives which rows are
    unmatched. Holds live objects; the remedy tooling serializes them into an evidence bundle.
    """

    source_key: str
    city: City
    related_cities: list[City]
    rows: dict[str, dict[str, object]]
    records: dict[str, dict]


# ---------------------------------------------------------------------------
# Archive-diff triage (issue #109)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchiveDiff:
    """Counts from comparing what the provider returned this run with the append-only archive.

    Used to classify a suspicious finding into one of three buckets:
      (a) ``backlog``  > 0 and materialized == 0  → pipeline catching up, suppress
      (b) ``dropped``  > 0 and materialized  > 0  → window shifted, expected
      (c) neither                                 → genuine regression, file ticket
    """

    fetched: int  # episodes provider returned this run (after uid assignment)
    archived: int  # total unique episodes ever seen (fetched ∪ persisted)
    materialized: int  # archived episodes with a hosted audio URL
    dropped: int  # in archive but absent from this fetch (left provider window)
    backlog: int  # fetched but not yet materialized (HLS pipeline catching up)

    def summary(self) -> str:
        """Compact counts string embedded in filed finding messages."""
        return (
            f"fetched={self.fetched} archived={self.archived} "
            f"materialized={self.materialized} dropped={self.dropped} backlog={self.backlog}"
        )

    def cause(self) -> str:
        """Human-readable inferred cause for the ticket body."""
        if self.dropped > 0 and self.materialized > 0:
            return f"provider window shifted ({self.dropped} episode(s) archived, expected)"
        if self.backlog > 0 and self.materialized == 0:
            return f"pipeline catching up ({self.backlog} episode(s) not yet materialized)"
        return "genuine regression"


def compute_archive_diff(
    fetched_episodes: list[Episode],
    records: dict,
    *,
    body: BodySelector = None,
    inclusions: Iterable[BodyInclusion] = (),
) -> ArchiveDiff:
    """Compare freshly-fetched episodes against the append-only archive.

    The record store is shared across every body on the same source (``source_key`` strips the
    per-board body filter), so it holds *all* bodies' episodes. When ``body`` is given, scope
    both sides of the diff to that body's slice — otherwise one body's materialized episodes would
    make the diff suppress a genuine empty/too-few finding for a *different* body whose ``body:``
    filter has stopped matching (HTML/name change, typo) on the same shared view.
    """
    if body or inclusions:
        fetched_episodes = filter_by_body(fetched_episodes, body, inclusions)
        records = {uid: r for uid, r in records.items() if record_matches_body(r, body, inclusions)}
    fetched_uids = {e.uid for e in fetched_episodes if e.uid}
    archived_uids = set(records)
    materialized = sum(1 for r in records.values() if (r.get("audio") or {}).get("url"))
    dropped = len(archived_uids - fetched_uids)
    backlog = sum(1 for e in fetched_episodes if e.media_kind == "hls" and not e.hosted_audio_url)
    return ArchiveDiff(
        fetched=len(fetched_uids),
        archived=len(archived_uids),
        materialized=materialized,
        dropped=dropped,
        backlog=backlog,
    )


# ---------------------------------------------------------------------------
# Pure check functions
# ---------------------------------------------------------------------------


def check_empty(
    slug: str,
    episodes: list[Episode],
    min_meetings: int,
    *,
    diff: ArchiveDiff | None = None,
) -> Finding | None:
    """Flag a feed with zero or too-few episodes.

    With archive-diff triage (issue #109):
      - Provider window empty but archive has materialized episodes → window shift (b), suppress.
      - Fewer than min_meetings in window but archive meets the bar → backlog/windowing, suppress.
      - Genuinely empty with no archive either → regression (c), file.
    """
    n = len(episodes)
    if n == 0:
        if diff and diff.materialized > 0:
            return None  # (b) archived episodes exist — window is just empty
        msg = "feed has 0 episodes (source empty or parser broke)"
        if diff:
            msg += f"; {diff.summary()}; inferred: {diff.cause()}"
        return Finding(slug, "drift", ERROR, msg)
    if n < min_meetings:
        if diff and diff.archived >= min_meetings:
            return None  # (a/b) archive has enough — transient window or backlog
        msg = f"only {n} episode(s) (< min_meetings {min_meetings})"
        if diff:
            msg += f"; {diff.summary()}; inferred: {diff.cause()}"
        return Finding(slug, "empty", WARN, msg)
    return None


def check_staleness(
    slug: str,
    episodes: list[Episode],
    now: datetime,
    *,
    archive_newest: datetime | None = None,
    factor: float = 5.0,
    min_samples: int = 4,
    floor_days: float = 45.0,
) -> Finding | None:
    """Flag a feed whose newest episode is much older than its own typical cadence.

    Uses the median gap between consecutive meetings (robust to recess gaps), so a monthly
    board and a weekly council are each judged against their own rhythm. A ``floor_days``
    absolute minimum suppresses false positives on bursty feeds (e.g. a combined feed with
    several same-day meetings has a near-zero median, so a normal 10-day gap shouldn't flag).
    A feed that has had a long gap in the last three years also waits 1.25x that gap, up to 180
    days (:func:`citypods.stale_hints.staleness_metrics`).

    ``archive_newest`` (issue #109): when the provider window dropped a recent episode that IS
    in our archive, the most-recently-published date should come from the archive, not just the
    fetched list — otherwise a window shift falsely signals staleness. Cadence is still derived
    from the fetched episodes (stable, represents the current publishing pattern).
    """
    metrics = staleness_metrics(
        episodes,
        now,
        archive_newest=archive_newest,
        factor=factor,
        min_samples=min_samples,
        floor_days=floor_days,
    )
    if metrics is not None and metrics["stale"]:
        return Finding(
            slug,
            "stale",
            WARN,
            f"newest episode is {metrics['age_days']:.0f}d old; "
            f"typical cadence ~{metrics['cadence_days']:.0f}d",
        )
    return None


def check_dormant_resumed(
    slug: str,
    episodes: list[Episode],
    now: datetime,
    *,
    recent_days: float = 30.0,
) -> Finding | None:
    """Ask for review when a dormant feed has resumed recent publishing."""
    if not episodes:
        return None
    newest = max(episode.published for episode in episodes)
    age_days = (now - newest).total_seconds() / 86400
    if age_days <= recent_days:
        return Finding(
            slug,
            "dormant-resumed",
            WARN,
            f"dormant feed published {max(age_days, 0):.0f}d ago; review whether to reactivate",
        )
    return None


def _legacy_lifecycle_status(city: City) -> str:
    """Return the legacy ``audit.lifecycle`` status, if any.

    This compatibility read predates review/37's validated top-level lifecycle. Keep it during
    rollout so an older inactive/superseded config does not unexpectedly re-file alerts.
    """
    audit_cfg = city.extra.get("audit")
    if not isinstance(audit_cfg, dict):
        return "active"
    lifecycle = audit_cfg.get("lifecycle")
    if not isinstance(lifecycle, dict):
        return "active"
    status = lifecycle.get("status")
    if not isinstance(status, str):
        return "active"
    status = status.strip().lower()
    return status if status in {"active", "inactive", "superseded"} else "active"


def check_view_cap(slug: str, view_counts: list[int], *, cap: int = 100) -> Finding | None:
    """A Granicus view returning exactly the 100-item cap is probably truncated, so
    low-frequency bodies may be missing — consider multi-view (``feed_urls``) or Swagit."""
    saturated = [c for c in view_counts if c >= cap]
    if saturated:
        return Finding(
            slug,
            "view-cap",
            WARN,
            f"{len(saturated)} view(s) at the {cap}-item cap; bodies may be missing",
        )
    return None


def collect_body_coverage(episodes, records, *, related_cities, policies=None, dispositions=None):
    """Include retained history and fresh observations without mutating either input."""
    from citypods.records import source_key
    from citypods.remedy_policy import material_evidence_hash, replay_coverage

    if dispositions is not None:
        raise ValueError("coverage dispositions are not supported in this slice")
    cities = list(related_cities)
    if not cities:
        raise ValueError("coverage requires an explicit source context")
    key = source_key(cities[0])
    if any(source_key(city) != key for city in cities):
        raise ValueError("coverage context must contain exactly one source")
    observations = []
    for uid, record in sorted(records.items()):
        observations.append(
            {
                "source_key": key,
                "uid": uid,
                "provider_guid": record.get("provider_guid"),
                "body": record.get("body"),
                "title": record.get("title"),
                "date": record.get("published"),
                "observation_refs": ["record:" + uid],
            }
        )
    for episode in episodes:
        observation = {
            "source_key": key,
            "uid": episode.uid or None,
            "provider_guid": episode.guid or None,
            "body": episode.body,
            "title": episode.title,
            "date": episode.published.isoformat(),
        }
        observation["observation_refs"] = ["fetch:" + material_evidence_hash(observation)]
        observations.append(observation)
    return observations, replay_coverage(observations, cities, policies)


def _body_coverage_source(city, episodes, records, related_cities, diagnostics=()):
    from dataclasses import asdict

    from citypods.records import source_key
    from citypods.remedy_policy import PolicyIndex, _instance

    policies = PolicyIndex(
        tuple(_instance(feed, None) for feed in related_cities if "remedy_policy" in feed.extra)
    )
    observations, replay = collect_body_coverage(
        episodes,
        records,
        related_cities=related_cities,
        policies=policies,
    )
    return {
        "source_key": source_key(city),
        "city": city.city_entity or city.slug,
        "completeness": "unknown",
        "observations": observations,
        "rows": [asdict(row) for row in replay.rows],
        "totals": dict(replay.totals),
        "diagnostics": list(diagnostics),
    }


def collect_unexpected_bodies(
    episodes: list[Episode],
    records: Mapping[str, dict],
    *,
    related_cities: Iterable[City],
) -> dict[str, dict[str, object]]:
    """The structured rows behind the ``unexpected-body`` finding, keyed by normalized label.

    Split out of :func:`check_unexpected_bodies` so automated remediation
    (:mod:`citypods.audit_remedy`) classifies exactly the rows the audit reports, rather than
    re-deriving "unmatched" with its own subtly different rules. Each value carries the provider's
    verbatim ``body``, any ``one_offs`` sharing that label, and the ``episodes`` themselves.
    """
    specs: list[tuple[BodySelector, tuple[BodyInclusion, ...]]] = []
    one_offs: list[BodyInclusion] = []
    for city in related_cities:
        body = source_body_filter(city.source)
        inclusions = source_body_inclusions(city.source)
        if body is not None or inclusions:
            specs.append((body, inclusions))
            one_offs.extend(inclusions)
    if not specs:
        return {}

    archived_labels = {body_key(record.get("body")) for record in records.values()}
    # A one-word name the old hidden link doubled ("Foo Foo") keys as two words under body_key.
    archived_labels |= {
        disposition_label_key(record.get("body") or "") for record in records.values()
    }
    unexpected: dict[str, dict[str, object]] = {}
    for episode in episodes:
        if any(
            matches(episode.body, body)
            or any(episode.guid == inclusion.provider_guid for inclusion in inclusions)
            for body, inclusions in specs
        ):
            continue
        if not episode.body:
            continue
        label_key = body_key(episode.body)
        matching_one_offs = [
            inclusion
            for inclusion in one_offs
            if matches_exact_body_label(episode.body, inclusion.body)
        ]
        if not matching_one_offs and records and label_key in archived_labels:
            continue
        row = unexpected.setdefault(
            label_key,
            {"body": episode.body, "one_offs": matching_one_offs, "episodes": []},
        )
        row["episodes"].append(episode)

    return unexpected


def drop_decided_rows(
    rows: dict[str, dict[str, object]],
    dispositions: DispositionIndex | None,
    source_key: str,
) -> dict[str, dict[str, object]]:
    """Drop recordings a maintainer already decided not to assign to a feed.

    A blocking decision in ``config/remedy_dispositions.yml`` covers recordings published on or
    before ``decided_at``. A newer recording under the same label is still reported, so a body
    that starts meeting again is not missed. A standing rule covers every date.
    """
    kept: dict[str, dict[str, object]] = {}
    for key, row in rows.items():
        decision = blocking_disposition(dispositions, source_key, str(row["body"]))
        if decision is None:
            kept[key] = row
            continue
        if decision.standing:
            continue
        newer = [ep for ep in row["episodes"] if ep.published.date() > decision.decided_at]
        if newer:
            kept[key] = {**row, "episodes": newer}
    return kept


def check_unexpected_bodies(
    slug: str,
    episodes: list[Episode],
    records: Mapping[str, dict],
    *,
    related_cities: Iterable[City],
) -> Finding | None:
    """Find new or repeated provider labels not covered by any feed on this source.

    Historical excluded labels are ignored to avoid turning every known committee into an issue.
    A label listed in ``body_includes`` is treated specially: a later provider row with the same
    label but a different GUID is a useful signal that a one-off naming exception became a pattern.
    """
    rows = collect_unexpected_bodies(episodes, records, related_cities=related_cities)
    return _unexpected_body_finding(slug, rows)


def _unexpected_body_finding(slug: str, rows: dict[str, dict[str, object]]) -> Finding | None:
    """Render collected rows as the ``unexpected-body`` finding, or None when there are none."""
    if not rows:
        return None

    details: list[str] = []
    for row in rows.values():
        row_episodes = row["episodes"]
        examples = "; ".join(
            f"title={episode.title!r}, published={episode.published.date()}, "
            f"provider_guid={episode.guid!r}"
            for episode in row_episodes[:3]
        )
        matching_one_offs = row["one_offs"]
        if matching_one_offs:
            known = ", ".join(inclusion.provider_guid for inclusion in matching_one_offs)
            context = (
                f"same label as a configured one-off inclusion ({known}), but this row is not "
                "included"
            )
        else:
            context = "new label not present in the append-only archive"
        hint = row.get("stale_hint")
        if hint:
            context += "; " + describe_hint(hint)
        details.append(f"body={row['body']!r}: {len(row_episodes)} row(s); {context}; {examples}")
    return Finding(
        slug,
        "unexpected-body",
        WARN,
        "provider returned body/title labels not covered by the configured body feeds: "
        + " | ".join(details),
    )


def aggregate_view_cap_findings(
    findings: list[Finding],
    contexts: Mapping[str, tuple[str, str]],
) -> list[Finding]:
    """Collapse per-feed ``view-cap`` findings into one issue per provider.

    ``contexts`` maps feed slug -> ``(provider, city/entity slug)``. The raw check is still
    per-feed because the saturated view counts are source-specific, but GitHub issue noise is
    provider-shaped: "Granicus RSS is capped" with the affected feeds listed.
    """
    grouped: dict[str, list[tuple[str, str, str]]] = {}
    kept: list[Finding] = []
    for finding in findings:
        if finding.check != "view-cap":
            kept.append(finding)
            continue
        context = contexts.get(finding.slug)
        if context is None:
            kept.append(finding)
            continue
        provider, city_slug = context
        grouped.setdefault(provider, []).append((city_slug, finding.slug, finding.message))

    for provider, hits in sorted(grouped.items()):
        rows = "\n".join(
            f"- `{city_slug}` / `{feed_slug}` — {message}"
            for city_slug, feed_slug, message in sorted(hits)
        )
        kept.append(
            Finding(
                provider,
                "view-cap",
                WARN,
                f"{provider} has {len(hits)} feed(s) with provider views at the 100-item "
                "cap; provider windows may be truncated until the affected feeds move to a "
                f"full-history source.\n\nAffected feeds:\n{rows}",
            )
        )
    return kept


def count_audio_failures(records: dict) -> tuple[int, int]:
    """Count records currently failing materialization, as ``(deferred, dead)`` (issue #120).

    ``deferred`` = failing and still being retried (:func:`open_audio_failure`); ``dead`` = no
    usable media exists (``MEDIA_DEAD``). Reads the persisted record store, so it reflects every
    parked episode regardless of whether it's in this run's fetch window."""
    deferred = dead = 0
    for rec in records.values():
        if open_audio_failure(rec):
            deferred += 1
        elif (rec.get("audio") or {}).get("error") == MEDIA_DEAD:
            dead += 1
    return deferred, dead


def count_audio_failure_codes(records: dict, now: datetime | None = None) -> Counter[str]:
    """Open audio failures per error code, for the ``deferred-audio`` breakdown.

    Only backlog counts (:func:`audio_failure_is_backlog`), matching the total it explains.
    """
    now = now or datetime.now(UTC)
    return Counter(
        str(open_audio_failure(rec))
        for rec in records.values()
        if audio_failure_is_backlog(rec, now)
    )


# A failure is backlog once it has failed this often: earlier ones are ordinary retries, about
# three days of them at the daily backoff.
DEFERRED_AUDIO_MIN_ATTEMPTS = 3


def audio_failure_is_backlog(rec: dict, now: datetime) -> bool:
    """True when ``rec``'s open failure counts toward the ``deferred-audio`` tracker."""
    if not open_audio_failure(rec) or audio_failure_settled(rec, now):
        return False
    return int((rec.get("audio") or {}).get("attempts") or 0) >= DEFERRED_AUDIO_MIN_ATTEMPTS


_AUDIO_EXAMPLES_PER_CODE = 2


def unique_audio_records(records_by_source: Mapping[str, dict]) -> dict[str, dict]:
    """The same record stores with every failing or dead recording kept in one of them only.

    Two sources of one city can hold the same recording, and counting both copies doubled the
    catalog totals (#2781). The copy tried most often is kept. An aggregate-suppressed record is a
    deliberately stale snapshot of another one and is dropped.
    """
    records_by_source = {
        src_key: {
            uid: rec
            for uid, rec in records.items()
            if not (rec.get("integrity") or {}).get("aggregate_suppressed")
        }
        for src_key, records in records_by_source.items()
    }
    owner: dict[tuple[str, str], tuple[int, str]] = {}
    for src_key, records in records_by_source.items():
        for uid, rec in records.items():
            audio = rec.get("audio") or {}
            if not audio.get("error"):
                continue
            key = (uid, str(rec.get("video_url") or ""))
            attempts = int(audio.get("attempts") or 0)
            if key not in owner or attempts > owner[key][0]:
                owner[key] = (attempts, src_key)
    return {
        src_key: {
            uid: rec
            for uid, rec in records.items()
            if not (rec.get("audio") or {}).get("error")
            or owner[(uid, str(rec.get("video_url") or ""))][1] == src_key
        }
        for src_key, records in records_by_source.items()
    }


# Query keys that name a recording on a publisher's player page. Any other key is dropped: the
# issue is public, and a query can carry a session or access token.
_PLAYER_ID_KEYS = frozenset({"view_id", "clip_id", "event_id"})


def _public_player_link(rec: dict) -> str:
    """The publisher's watch page for a record, or ``""`` when unusable in an issue."""
    link = str((rec.get("links") or {}).get("canonical_video") or "")
    if not link.startswith(("https://", "http://")) or any(c in link for c in '<>" \n'):
        return ""
    page = _redact_agenda_source_url(link)
    ids = [
        (key, value)
        for key, value in parse_qsl(urlsplit(link).query)
        if key in _PLAYER_ID_KEYS and value.isdigit()
    ]
    return f"{page}?{urlencode(ids)}" if ids else page


_AUDIO_BREAKDOWN_ROWS = 20


def open_audio_breakdown(
    records_by_source: Mapping[str, dict],
    names: Mapping[str, str],
    now: datetime | None = None,
) -> str:
    """A Markdown table of the open audio failures per error code and source.

    It says how far each group is from settling, so the tracker shows whether it will close on its
    own without anyone reading the record stores.
    """
    now = now or datetime.now(UTC)
    groups: dict[tuple[str, str], list[tuple[int, int, datetime | None]]] = {}
    for src_key, records in records_by_source.items():
        for rec in records.values():
            if not audio_failure_is_backlog(rec, now):
                continue
            code = str(open_audio_failure(rec))
            tries = int((rec.get("audio") or {}).get("attempts") or 0)
            groups.setdefault((code, names.get(src_key, src_key)), []).append(
                (tries, audio_tries_to_settle(rec, now), audio_retry_due(rec))
            )
    if not groups:
        return ""
    lines = [
        "| Error code | Source | Recordings | Tries so far | Settles at | Next retry |",
        "|---|---|---|---|---|---|",
    ]
    ranked = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    for (code, name), rows in ranked[:_AUDIO_BREAKDOWN_ROWS]:
        due = [when for _tries, _limit, when in rows if when is not None and when > now]
        retry = "now" if len(due) < len(rows) else f"{min(due):%Y-%m-%d}"
        lines.append(
            f"| `{code}` | `{name}` | {len(rows)} | {_span(t for t, _, _ in rows)} "
            f"| {_span(limit for _, limit, _ in rows)} | {retry} |"
        )
    if len(ranked) > _AUDIO_BREAKDOWN_ROWS:
        lines.append(f"| _...and {len(ranked) - _AUDIO_BREAKDOWN_ROWS} more groups_ | | | | | |")
    return "\n".join(lines)


def _span(values: Iterable[int]) -> str:
    seen = sorted(set(values))
    return str(seen[0]) if len(seen) == 1 else f"{seen[0]}-{seen[-1]}"


def open_audio_examples(
    records_by_source: Mapping[str, dict], now: datetime | None = None
) -> dict[str, list[str]]:
    """Source links for the most-retried open failures of each error code, for the tracker."""
    now = now or datetime.now(UTC)
    found: dict[str, list[tuple[int, str, str]]] = {}
    for records in records_by_source.values():
        for uid, rec in records.items():
            code = open_audio_failure(rec)
            attempts = int((rec.get("audio") or {}).get("attempts") or 0)
            # The player page first: redaction drops the query that names a Granicus clip.
            url = _public_player_link(rec) or _redact_agenda_source_url(rec.get("video_url"))
            if code and url.startswith("http") and audio_failure_is_backlog(rec, now):
                found.setdefault(code, []).append((-attempts, uid, url))
    return {
        code: [url for _attempts, _uid, url in sorted(rows)[:_AUDIO_EXAMPLES_PER_CODE]]
        for code, rows in found.items()
    }


def check_dead_audio_aggregate(
    deferred_total: int, dead_total: int, *, threshold: int = DEAD_AUDIO_ALERT_THRESHOLD
) -> Finding | None:
    """Project-wide alert: one finding when ``dead_total`` crosses ``threshold`` (issue #120).

    Filed against the pseudo-slug ``(all)`` so the feed-health reconciler keeps it as a single
    deduplicated, auto-closing issue. Deferred episodes are reported for context but don't trip
    the alert — they're in backoff and will re-attempt automatically."""
    if dead_total < threshold:
        return None
    msg = (
        f"{dead_total} episode(s) across all feeds have no materializable audio "
        f"(keyless source with no usable page media — issue #120)."
    )
    if deferred_total:
        msg += f" Separately, {deferred_total} episode(s) are failing audio and will retry."
    return Finding("(all)", "dead-audio", ERROR, msg)


def check_meetings_url(
    slug: str,
    url: str,
    probe: Callable[[str], tuple[int, str]],
) -> Finding | None:
    """Probe the city's configured ``meetings_url`` and flag browser-visible breakage.

    ``probe(url)`` returns ``(status_code, final_url)`` — the final URL after any redirects.

    Two failure modes:
      * ``meetings-url-dead``    (ERROR) — hard browser-visible dead statuses.
      * ``meetings-url-changed`` (WARN)  — the server redirected to a dramatically different
        path (e.g. the configured deep link now bounces to the site root), which is a strong
        signal the city reorganised its meeting pages and the YAML needs a human update.

    Browser/WAF/rate-limit responses (403/429) and probe-layer exceptions are inconclusive for
    this check: the page may still be the correct public URL for humans, so do not file.

    "Dramatically different" is judged by path depth: if the configured URL has ≥ 3 path
    segments and the final URL has ≤ 1, it has almost certainly been redirected to the
    homepage and the original meeting page no longer exists at that URL.
    """
    from urllib.parse import urlsplit

    try:
        status, final_url = probe(url)
    except Exception:
        return None

    if status in {404, 410, 451}:
        return Finding(
            slug,
            "meetings-url-dead",
            ERROR,
            f"meetings_url returned HTTP {status}: {url}",
        )

    orig_depth = len([s for s in urlsplit(url).path.split("/") if s])
    final_depth = len([s for s in urlsplit(final_url).path.split("/") if s])
    if orig_depth >= 3 and final_depth <= 1 and final_url.rstrip("/") != url.rstrip("/"):
        return Finding(
            slug,
            "meetings-url-changed",
            WARN,
            f"meetings_url redirected to a much shorter path — city may have reorganised "
            f"its meeting pages (configured: {url!r} → final: {final_url!r}). "
            "Verify and update meetings_url in the city YAML.",
        )

    return None


# A deferred backlog is normal operation: backoff exists so transient failures retry themselves.
# Only two shapes are worth an issue -- a backlog large enough to look like a provider outage, or
# an episode that has burned through this many retries without recovering. A tracker that fires on
# any count at all can never close, so a single straggler re-filed it indefinitely (#2781).
DEFERRED_AUDIO_ALERT_THRESHOLD = 5
DEFERRED_AUDIO_STUCK_ATTEMPTS = 8
AUDIO_SETTLED_CHECK = "deferred-audio-settled"


def count_settled_deferred(records: dict, now: datetime | None = None) -> int:
    """Failing records that are settled (:func:`audio_failure_settled`): not open backlog."""
    now = now or datetime.now(UTC)
    return sum(1 for rec in records.values() if audio_failure_settled(rec, now))


def check_settled_audio(settled: list[tuple[str, int]]) -> Finding | None:
    """Name the settled audio failures the ``deferred-audio`` tracker leaves out (#2781).

    Reported under :data:`AUDIO_SETTLED_CHECK`, which the audit script prints without filing an
    issue, so the population stays visible without holding a tracker open forever.
    """
    total = sum(count for _, count in settled)
    if not total:
        return None
    top = sorted(settled, key=lambda kv: kv[1], reverse=True)[:5]
    return Finding(
        "(all)",
        AUDIO_SETTLED_CHECK,
        WARN,
        f"{total} episode(s) keep failing audio materialization and are not counted as backlog "
        f"({SETTLED_PERSISTENT_ATTEMPTS}+ attempts, {SETTLED_TRANSIENT_ATTEMPTS}+ for rate "
        "limits, timeouts and truncations, or a publisher error on a meeting over "
        f"{PUBLISHER_ARCHIVE_AGE.days // 365} years old). They are still retried: "
        + ", ".join(f"{slug} ({count})" for slug, count in top if count)
        + ".",
    )


def count_stuck_deferred(records: dict, *, attempts: int = DEFERRED_AUDIO_STUCK_ATTEMPTS) -> int:
    """Deferred records whose retry count reached *attempts* without recovering (#2781).

    Backoff retries forever, so a count alone cannot separate a backlog that is draining from one
    that has been parked for weeks: the second keeps climbing `audio.attempts` while the first
    clears on its next attempt. Reads the persisted store, so archived episodes count too.
    """
    return sum(
        1
        for rec in records.values()
        if open_audio_failure(rec)
        and int((rec.get("audio") or {}).get("attempts") or 0) >= attempts
    )


def check_deferred_audio_aggregate(
    deferred_total: int,
    *,
    examples: list[tuple[str, int]] | None = None,
    stuck: int = 0,
    stalled: int = 0,
    codes: Mapping[str, int] | None = None,
    links: Mapping[str, list[str]] | None = None,
    breakdown: str = "",
    threshold: int = DEFERRED_AUDIO_ALERT_THRESHOLD,
    issue: int = 122,
) -> Finding | None:
    """Project-wide prevalence tracker for deferred (recoverable) audio.

    Filed as ``severity:warn`` against pseudo-slug ``(all)``; the feed-health reconciler keeps it a
    single deduplicated issue that auto-closes once the backlog drains. ``deferred_total`` counts
    only :func:`audio_failure_is_backlog` records. Fires when
    ``deferred_total`` reaches ``threshold``, when any episode is ``stuck`` past
    :data:`DEFERRED_AUDIO_STUCK_ATTEMPTS` retries, or when any failure is ``stalled`` (not retried
    for longer than any backoff, settled ones included) -- under that bar the backlog is ordinary
    transient backoff, not a signal."""
    if not stalled and (deferred_total <= 0 or (deferred_total < threshold and stuck <= 0)):
        return None
    # ``deferred_total`` leaves settled failures out, so it can be zero while one of those stalls.
    msg = (
        f"{deferred_total} episode(s) across all feeds have failed audio materialization "
        f"{DEFERRED_AUDIO_MIN_ATTEMPTS}+ times and are waiting to retry."
        if deferred_total
        else "Audio failures are no longer being retried."
    )
    if stuck:
        msg += (
            f" {stuck} of them have already failed {DEFERRED_AUDIO_STUCK_ATTEMPTS}+ attempts "
            "without recovering, so this is not draining on its own -- check the source URLs."
        )
    if stalled:
        msg += (
            f" {stalled} have not been retried in over {RETRY_STALLED_AFTER.days} days, longer "
            "than any backoff: the audio job is not reaching them."
        )
    if codes:
        ranked = sorted(codes.items(), key=lambda kv: (-kv[1], kv[0]))
        msg += " By error code: " + ", ".join(f"{c} ({n})" for c, n in ranked) + "."
    if examples:
        top = sorted(examples, key=lambda kv: kv[1], reverse=True)[:3]
        msg += " Most affected sources: " + ", ".join(f"{s} ({n})" for s, n in top) + "."
    if links:
        # ``source=`` puts each link in the issue's Documents section.
        msg += " Examples: " + " ".join(
            f"{code} source={url};" for code in sorted(links) for url in links[code]
        )
    return Finding("(all)", "deferred-audio", WARN, msg, detail=breakdown)


# A publisher that blocks the audio job fails recording after recording. Old ones settle after
# three tries, out of the ``deferred-audio`` backlog, so a whole blocked host would raise nothing.
PUBLISHER_REFUSED_ALERT_THRESHOLD = 10
_REFUSAL_CODES = frozenset({"rate_limited", "source-http-401", "source-http-403"})


def check_publisher_refused(
    slug: str, records: dict, *, threshold: int = PUBLISHER_REFUSED_ALERT_THRESHOLD
) -> Finding | None:
    """One finding when a feed's publisher keeps refusing recordings that were never hosted.

    Settled failures count: they are the ones no other check names.
    """
    refused = sorted(
        uid
        for uid, rec in records.items()
        if open_audio_failure(rec) in _REFUSAL_CODES
        # A suppressed aggregate copy keeps the failure its canonical record has moved past.
        and not (rec.get("integrity") or {}).get("aggregate_suppressed")
        and int((rec.get("audio") or {}).get("attempts") or 0) >= PUBLISHER_ARCHIVE_ATTEMPTS
        and not (rec.get("audio") or {}).get("url")
    )
    if len(refused) < threshold:
        return None
    links = [link for uid in refused if (link := _public_player_link(records[uid]))][:2]
    msg = (
        f"The publisher has refused {len(refused)} never-hosted recording(s) "
        f"{PUBLISHER_ARCHIVE_ATTEMPTS}+ times each."
    )
    if links:
        msg += " Examples: " + " ".join(f"source={link};" for link in links)
    return Finding(slug, "publisher-refused", WARN, msg)


def check_media_too_large(slug: str, records: dict) -> list[Finding]:
    """One finding per episode the source-media size guard rejected (issue #497).

    This should be rare by design (the cap is a very conservative multiple of the longest known
    meeting), so unlike a transient network error it must never be silently swallowed into the
    generic backoff/retry noise — each occurrence is filed as its own always-visible, human-
    reviewed finding rather than folded into an aggregate count, and the feed-health reconciler
    consolidates same-named findings across feeds into one issue (see ``scripts/audit_feeds.py``).
    Reads the persisted record store, so it reflects every rejection regardless of whether the
    episode is in this run's fetch window.
    """
    findings: list[Finding] = []
    for uid, rec in records.items():
        audio = rec.get("audio") or {}
        if audio.get("error") != MediaSourceTooLargeError.code:
            continue
        title = rec.get("title") or uid
        links = rec.get("links") or {}
        link = links.get("canonical_video") or links.get("agenda")
        ref = f" — {link}" if link else f" (uid={uid!r}; no public link on record for verification)"
        findings.append(
            Finding(
                slug,
                "media-too-large",
                ERROR,
                f"{title!r}{ref} was rejected before ffmpeg started: the source honestly "
                "advertised a size over the configured `source_media_max_bytes` ceiling. Verify "
                "whether this is a genuinely oversized/misencoded source or the cap needs "
                "raising — see the comment on `source_media_max_bytes` in "
                "`config/site_config.yml` for how it was derived.",
            )
        )
    return findings


_STALL_LOOK_BACK = 5  # examine this many recent runs
_STALL_THRESHOLD = 3  # pipeline is "active" when >= this many of those runs encoded audio

_PROVIDER_ERR_LOOK_BACK = 5
_PROVIDER_ERR_THRESHOLD = 2  # warn when a provider has errors in >= this many recent runs
_AGENDA_AMBIGUITY_ATTEMPTS = 3
_AGENDA_FEED_MIN_AFFECTED = 3
_AGENDA_FEED_MIN_ASSESSED = 5
_AGENDA_FEED_RATIO = 0.20
_AGENDA_AUDIT_RECENT_DAYS = 90
# A rejected agenda for a meeting older than this is archive history, not actionable work: the
# chapters/agenda text feed new episodes, and a 2009 agenda that is a viewer shell cannot be fixed
# by tuning today's extractor (GH#2989). The record keeps its diagnostic; it is counted as
# assessed and mentioned in the finding note instead of holding the issue open.
_AGENDA_AUDIT_MEETING_MAX_AGE_DAYS = 730


def _active_encode_runs(run_history: list[dict], *, limit: int = _STALL_LOOK_BACK) -> int:
    """Count how many of the last *limit* runs had at least one real encode."""
    return sum(1 for r in run_history[-limit:] if r.get("materialize_encoded", 0) > 0)


def check_rehost_backlog(
    slug: str,
    episodes: list[Episode],
    *,
    run_history: list[dict] | None = None,
) -> Finding | None:
    """Triage the HLS audio backlog into three outcomes:

    * **suppress** — feed is catching-up (some episodes hosted, or pipeline not yet active
      enough to call anything stalled).  No issue filed; normal operation.
    * **warn** — feed is stalled: zero hosted audio despite the pipeline running actively
      in recent runs (other feeds are encoding; this one is not).
    * Provider failures (dead enclosure, unreachable source) are separate checks and stay
      at ERROR — ``check_rehost_backlog`` never touches those.

    ``run_history`` is the decoded ``run_history.jsonl`` tail (newest-last).  When absent
    the check silently suppresses rather than false-positive on new deployments.
    """
    hls = [e for e in episodes if e.media_kind == "hls"]
    if not hls:
        return None
    hosted = sum(1 for e in hls if e.hosted_audio_url)

    if hosted > 0:
        # At least one episode is hosted — pipeline is working for this feed.  Suppress.
        return None

    # Nothing hosted yet.  Only warn when we have enough evidence that the pipeline IS
    # running (encodes happening elsewhere) but this feed is getting nothing.
    active = _active_encode_runs(run_history) if run_history is not None else 0
    if active < _STALL_THRESHOLD:
        # Too few runs to distinguish "new city" from "stalled" — suppress.
        return None

    backlog = len(hls)
    return Finding(
        slug,
        "rehost-backlog",
        WARN,
        f"0 of {backlog} HLS episode(s) hosted; pipeline has encoded audio in {active} of the "
        f"last {_STALL_LOOK_BACK} runs but none for this feed — pipeline may be stalled.",
    )


def check_provider_error_rates(
    run_history: list[dict],
    *,
    look_back: int = _PROVIDER_ERR_LOOK_BACK,
    threshold: int = _PROVIDER_ERR_THRESHOLD,
) -> list[Finding]:
    """Return a WARN finding for each provider with source-fetch failures in >= *threshold*
    of the last *look_back* runs.

    Provider errors are recorded in ``run_history.jsonl`` under ``provider_errors``
    (e.g. ``{"granicus": 2, "swagit": 0}``) by ``_record_run_history`` in ``run.py``.
    Signals provider drift before a deploy goes red.
    """
    if not run_history:
        return []
    recent = run_history[-look_back:]
    runs_with_errors: dict[str, int] = {}
    for row in recent:
        for provider, count in (row.get("provider_errors") or {}).items():
            if count > 0:
                runs_with_errors[provider] = runs_with_errors.get(provider, 0) + 1
    findings = []
    for provider, n in sorted(runs_with_errors.items()):
        if n >= threshold:
            findings.append(
                Finding(
                    "(all)",
                    f"provider-errors:{provider}",
                    WARN,
                    f"{provider} had source-fetch failures in {n} of the last "
                    f"{len(recent)} run(s); provider endpoint may be drifting.",
                )
            )
    return findings


def check_agenda_quality(
    slug: str,
    records: dict,
    *,
    body: str | None = None,
    inclusions: Iterable[BodyInclusion] = (),
    ambiguity_attempts: int = _AGENDA_AMBIGUITY_ATTEMPTS,
    recent_days: int = _AGENDA_AUDIT_RECENT_DAYS,
    meeting_max_age_days: int = _AGENDA_AUDIT_MEETING_MAX_AGE_DAYS,
    now: datetime | None = None,
) -> Finding | None:
    """Warn when agenda quality rejection persists for an episode or across a feed.

    This check is deliberately record-only: the enrichment stage stores the last assessment and
    its attempt counter, while the daily audit turns repeated failures into one actionable issue.
    It therefore covers archived episodes outside the provider's current fetch window and does
    not create network/OCR work in the audit job.
    """
    now = now or datetime.now(UTC)
    inclusions = tuple(inclusions)
    cutoff = now.timestamp() - recent_days * 86400
    affected: list[tuple[str, dict, dict]] = []
    meeting_cutoff = now.timestamp() - meeting_max_age_days * 86400
    assessed = 0
    terminal = 0
    archival = 0
    for uid, record in records.items():
        if (body or inclusions) and not record_matches_body(record, body, inclusions):
            continue
        agenda = record.get("agenda_text") or {}
        quality = agenda.get("quality") if isinstance(agenda.get("quality"), dict) else {}
        if not quality:
            continue
        # A rejected replacement assessment must not hide a previously accepted artifact from
        # chapters, but its diagnostic still needs to count toward the quality alert.
        assessment = quality.get("last_assessment")
        if not isinstance(assessment, dict):
            assessment = quality
        if is_unpublished_agenda(assessment):
            # The publisher has no agenda for this meeting; there is nothing to inspect or fix.
            continue
        if is_terminal_agenda_rejection(assessment):
            # A settled verdict on unchanged bytes: no retry can change it, so reporting it again
            # only keeps this issue open without a human decision (#2779). The record keeps the
            # diagnostic; it is counted as assessed, not as work pending a fix.
            terminal += 1
            assessed += 1
            continue
        published = _published_timestamp(record)
        if float("-inf") < published < meeting_cutoff and assessment.get("status") == "rejected":
            archival += 1
            assessed += 1
            continue
        last_seen = assessment.get("last_seen")
        if last_seen:
            try:
                observed = datetime.fromisoformat(str(last_seen))
                if observed.tzinfo is None:
                    observed = observed.replace(tzinfo=UTC)
                if observed.timestamp() < cutoff:
                    continue
            except ValueError:
                pass
        attempts = int(assessment.get("assessment_attempts", 0) or 0)
        if attempts:
            assessed += 1
        if assessment.get("status") != "rejected" or attempts < ambiguity_attempts:
            continue
        affected.append((uid, record, assessment))

    episode_threshold = any(
        int(quality.get("assessment_attempts", 0) or 0) >= ambiguity_attempts
        for _, _, quality in affected
    )
    feed_threshold = (
        episode_threshold
        or len(affected) >= _AGENDA_FEED_MIN_AFFECTED
        or (
            assessed >= _AGENDA_FEED_MIN_ASSESSED and len(affected) / assessed >= _AGENDA_FEED_RATIO
        )
    )
    if not affected or not feed_threshold:
        return None
    rows = []
    for uid, record, quality in affected[:20]:
        reason = quality.get("reason") or "unknown"
        source = _redact_agenda_source_url(
            quality.get("source_url") or (record.get("links") or {}).get("agenda") or ""
        )
        rows.append(
            f"source={source or 'unknown'}, uid={uid}, "
            f"date={record.get('published', 'unknown')}, body={record.get('body') or 'unknown'}, "
            f"attempts={quality.get('assessment_attempts', 0)}, "
            f"reason={reason}, native={quality.get('native_chars', 0)}, "
            f"ocr={quality.get('ocr_chars', 0)}, "
            f"similarity={quality.get('native_ocr_similarity')}, "
            f"confidence={quality.get('ocr_mean_confidence')}"
        )
    overflow = len(affected) - len(rows)
    suffix = f"; +{overflow} more" if overflow > 0 else ""
    terminal_note = (
        f" Excluded: {terminal} document(s) re-rejected identically under agenda quality pipeline "
        f"v{AGENDA_TEXT_QUALITY_VERSION} (settled verdict on unchanged bytes -- a decision, not a "
        "retry; see review/29)."
        if terminal
        else ""
    )
    if archival:
        terminal_note += (
            f" Excluded: {archival} rejected agenda(s) for meetings older than "
            f"{meeting_max_age_days}d (archive history, not actionable)."
        )
    return Finding(
        slug,
        "agenda-quality",
        WARN,
        f"{len(affected)} of {assessed} assessed agenda(s) remain rejected after "
        f"{ambiguity_attempts}+ attempts; inspect OCR/native-text quality. "
        + "; ".join(rows)
        + suffix
        + terminal_note,
    )


def check_settled_agenda(
    slug: str,
    records: dict,
    *,
    body: str | None = None,
    inclusions: Iterable[BodyInclusion] = (),
    limit: int = 10,
) -> Finding | None:
    """Name the settled agenda rejections ``check_agenda_quality`` excludes (#2779).

    A terminal assessment is a decision, not pending work, so it must not keep the
    ``agenda-quality`` issue open. Dropping it from the report entirely would hide the population a
    human may still choose to act on (accept the native-text layer, widen the OCR budget, or retire
    the link), so it is reported under :data:`AGENDA_SETTLED_CHECK`: the audit script prints the
    finding with the run's own findings and lists that check in ``_NON_ISSUE_CHECKS``, so it files
    nothing. Deliberately not bounded by recency -- unlike the open-rejection alert, a settled
    document does not age out of the decision it represents.
    """
    inclusions = tuple(inclusions)
    settled: list[tuple[str, dict, dict]] = []
    for uid, record in records.items():
        if (body or inclusions) and not record_matches_body(record, body, inclusions):
            continue
        agenda = record.get("agenda_text") or {}
        quality = agenda.get("quality") if isinstance(agenda.get("quality"), dict) else {}
        if not quality:
            continue
        assessment = quality.get("last_assessment")
        if not isinstance(assessment, dict):
            assessment = quality
        if is_unpublished_agenda(assessment):
            continue
        if not is_terminal_agenda_rejection(assessment):
            continue
        settled.append((uid, record, assessment))
    if not settled:
        return None
    by_reason: dict[str, int] = {}
    for _uid, _record, assessment in settled:
        reason = str(assessment.get("reason") or "unknown")
        by_reason[reason] = by_reason.get(reason, 0) + 1
    reasons = ", ".join(f"{reason}={count}" for reason, count in sorted(by_reason.items()))
    rows = []
    for uid, record, assessment in settled[:limit]:
        source = _redact_agenda_source_url(
            assessment.get("source_url") or (record.get("links") or {}).get("agenda") or ""
        )
        rows.append(
            f"uid={uid}, date={record.get('published', 'unknown')}, source={source or 'unknown'}"
        )
    overflow = len(settled) - len(rows)
    suffix = f"; +{overflow} more" if overflow > 0 else ""
    return Finding(
        slug,
        AGENDA_SETTLED_CHECK,
        WARN,
        f"{len(settled)} settled agenda rejection(s) under agenda quality pipeline "
        f"v{AGENDA_TEXT_QUALITY_VERSION} ({reasons}): a decision, not a retry, so no issue is "
        f"filed; reported for visibility only. {'; '.join(rows)}{suffix}",
    )


_ROSTER_FEED_MIN_AFFECTED = 3
_ROSTER_FEED_RATIO = 0.5
# The aggregate empty-roster test is bounded by recency, like `check_agenda_quality`. Without it
# an append-only archive dilutes the ratio permanently: hundreds of historical rosters swamp a
# genuine regression in the last few meetings, and records left by a parser gap that has since
# been fixed keep the finding alive until every affected uid is re-run. The `disjoint` test is
# deliberately *not* bounded by recency -- it reports on sight -- but it is bounded by how far
# back it looks for the body's membership (below).
_ROSTER_AUDIT_RECENT_DAYS = 90
# How far back a roster is compared against the same body's earlier rosters (#2782). Archives are
# sparse: Fort Worth holds minutes from 2009, 2017 and 2026 with nothing between, and a council
# that shares nobody with its roster from nine years earlier turned over, it did not mis-parse.
# Two years is shorter than any full turnover of a staggered-term body seen in the archive.
_ROSTER_DISJOINT_LOOKBACK_DAYS = 730
# A baseline is only evidence when it is a real roster. A presider cue yields one surname per
# meeting ("Cluck", then "Capehart"), and one junk entry ("I)", "Community Services Department")
# is a roster too; two such rosters share nobody without anything having gone wrong, and a junk
# roster as the *baseline* condemns the next correct one (Arlington P&Z, #2782). Three is the
# smallest body the archive holds that is also a council or board rather than a presider.
_ROSTER_DISJOINT_MIN_BASELINE = 3
_ROSTER_ABSENT_STATUSES = frozenset({"absent", "excused", "recused"})
_JOINT_MEETING_RE = re.compile(r"\bjoint\b", re.I)


def _roster_body_key(record: Mapping[str, object], body: BodySelector | None) -> str:
    """The body a roster belongs to, for the disjoint comparison.

    A combined feed carries several bodies, so its Library Board roster must not be compared with
    its Council's, and a per-body feed's one-off inclusions (a joint meeting with another board)
    are not its own body either. Rows the feed's own selector matches are one body however the
    provider labels its sessions ("Evening Meeting", "Afternoon Council"); other labels are keyed
    on their normalized name, which drops an embedded meeting time ("Mobility Committee on
    2020-10-28 9:00 AM").
    """
    if body and record_matches_body(record, body):
        return ""
    return body_key(canonical_body(str(record.get("body") or "")))


def check_membership_sources(
    slug: str,
    outcomes: Iterable[MembershipSourceResult],
) -> Finding | None:
    """Warn when any explicitly configured membership source returns zero rows."""
    empty = [outcome for outcome in outcomes if outcome.count == 0]
    if not empty:
        return None
    details: list[str] = []
    for outcome in empty:
        reference = redact_subprocess_text(outcome.reference)
        detail = f"provider={outcome.provider} source={reference}"
        if outcome.error:
            detail += f" error={redact_subprocess_text(outcome.error)}"
        details.append(detail)
    label = "source" if len(empty) == 1 else "sources"
    return Finding(
        slug,
        MEMBERSHIP_SOURCE_EMPTY_CHECK,
        WARN,
        f"Configured membership {label} returned 0 rows: " + "; ".join(details),
    )


def check_roster_mismatch(
    slug: str,
    records: dict,
    listed: Iterable[MembershipRecord],
    *,
    body: BodySelector,
    history: Iterable[MembershipClaim] = (),
    now: datetime | None = None,
) -> Finding | None:
    """Warn when recent roll calls name a member the configured roster sources do not list."""
    wanted = {
        body_key(canonical_body(label if isinstance(label, str) else label.label))
        for label in ([body] if isinstance(body, str | ExactBodyLabel) else body or ())
    }
    if slug.endswith("-city-council"):
        wanted.add(body_key("City Council"))
    today = (now or datetime.now(UTC)).date()
    rows = [row for row in listed if body_key(canonical_body(row.body)) in wanted]
    claims: dict[str, list[MembershipClaim]] = {}
    for claim in (
        *(item for item in history if item.source_kind in ROSTER_SOURCE_KINDS),
        # A term source states its own past terms, with or without a stored ledger.
        *(
            MembershipClaim(
                city=slug, body=row.body, full_name=row.full_name, end_date=row.end_date
            )
            for row in rows
            if not row.snapshot
        ),
    ):
        key = body_key(canonical_body(claim.body))
        if key in wanted:
            claims.setdefault(key, []).append(claim)
    departed_by_body = {key: departed_members(found, on=today) for key, found in claims.items()}
    departed: dict[str, date] = {}
    for found in departed_by_body.values():
        for name, day in found.items():
            departed[name] = max(day, departed.get(name, day))
    # Legistar lists every term a body ever had; only today's members are its roster.
    active = [
        row
        for row in rows
        if (row.start_date is None or row.start_date <= today)
        and (row.end_date is None or row.end_date >= today)
    ]
    names = [row.full_name for row in active]
    roll_calls = []
    for record in records.values():
        roster = record.get("minutes_roster")
        if not isinstance(roster, Mapping):
            continue
        # The feed's own selector, never its one-off inclusions: those can be another body's
        # meetings. An unfiltered feed holds every body, so only this body's records count.
        if body:
            if not record_matches_body(record, body):
                continue
        elif body_key(canonical_body(str(record.get("body") or ""))) not in wanted:
            continue
        if _JOINT_MEETING_RE.search(str(record.get("body") or "")):
            continue
        published = _published_timestamp(record)
        if math.isfinite(published):  # -inf marks an undated record
            day = datetime.fromtimestamp(published, UTC).date()
            members = roster.get("members") or []
            roll_calls.append((day, members))
            # Leaving one body says nothing about another whose list still has to name them.
            left_here = departed_by_body.get(
                body_key(canonical_body(str(record.get("body") or "")))
            )
            if left_here is not None:
                for row in members:
                    if isinstance(row, Mapping) and row.get("status") == "present":
                        name = surname_key(str(row.get("name") or row.get("full_name") or ""))
                        if name not in left_here:
                            departed.pop(name, None)
    # With several bodies, judge by the one whose list changed longest ago.
    starts: dict[str, list[date | None]] = {}
    for row in active:
        starts.setdefault(body_key(canonical_body(row.body)), []).append(row.start_date)
    newest = [newest_term_start(found, on=today) for found in starts.values()]
    comparison = compare_roll_calls(
        names,
        roll_calls,
        on=today,
        departed=departed,
        changed=None if None in newest else min(newest, default=None),
    )
    if comparison is None or not comparison.unlisted:
        return None
    unnamed = (
        f" Listed but named in none of them: {', '.join(comparison.unnamed)}."
        if comparison.unnamed
        else ""
    )
    return Finding(
        slug,
        ROSTER_MISMATCH_CHECK,
        WARN,
        f"Attending but not on the configured roster: {', '.join(comparison.unlisted)}, in "
        f"{comparison.meetings} roll calls from {comparison.first} to {comparison.last}."
        f"{unnamed} Effect: the roster source is stale or incomplete. Resolution: check the "
        "city's own council page; if the minutes are right, fix or replace the city's "
        "`membership_sources`. Background: review/74.",
    )


def check_roster_quality(
    slug: str,
    records: dict,
    *,
    body: str | None = None,
    inclusions: Iterable[BodyInclusion] = (),
    min_affected: int = _ROSTER_FEED_MIN_AFFECTED,
    ratio: float = _ROSTER_FEED_RATIO,
    recent_days: int = _ROSTER_AUDIT_RECENT_DAYS,
    now: datetime | None = None,
) -> Finding | None:
    """Warn when minutes are published but their attendance roster does not parse usably.

    Record-only, like :func:`check_agenda_quality`: the enrichment stages store how each parse
    went and the daily audit turns a repeated failure into one actionable issue, so archived
    episodes outside the provider's fetch window are covered and the audit does no new work.

    This exists because a roster failure is *silent* by nature. Downstream, "minutes not published
    yet" and "minutes published but unparseable" are both an empty ``minutes_roster``, so R7
    member naming simply never progresses and nothing says why. The ``disjoint`` case is worse
    than silence: a roster that parsed names sharing nobody with the body's own prior meetings is
    a parse that succeeded on the *wrong* text, and because a roster acts as a correction
    constraint it then suppresses correct speaker attribution for that meeting.
    """
    from citypods.stages import MINUTES_ROSTER_PARSER_VERSION

    empty: list[tuple[str, dict]] = []
    disjoint: list[tuple[str, dict]] = []
    considered = 0
    scoped: list[tuple[str, dict, set[str]]] = []
    cutoff = (now or datetime.now(UTC)).timestamp() - recent_days * 86400
    for uid, record in records.items():
        if (body or inclusions) and not record_matches_body(record, body, inclusions):
            continue
        roster = record.get("minutes_roster")
        raw_status = (roster or {}).get("status") if isinstance(roster, dict) else None
        if not raw_status:
            continue  # minutes never fetched: not a roster problem
        # Statuses carry the parser version that produced them ("empty@8"), so a parser bump can
        # re-extract cached minutes. The outcome is the part before it. An explicit older version
        # is parser debt the stage passes to the archive re-parse, not a current defect (#2782);
        # legacy statuses without "@" stay checked as before.
        raw = str(raw_status)
        status, sep, version = raw.partition("@")
        if sep and version != MINUTES_ROSTER_PARSER_VERSION:
            continue
        if status == "unverified":
            # Archived stored text could not be re-parsed here; there is no current roster to judge.
            continue
        if status == "empty":
            if _published_timestamp(record) >= cutoff:
                considered += 1
                empty.append((uid, record))
            continue
        if _published_timestamp(record) >= cutoff:
            considered += 1
        rows = [
            row
            for row in (roster or {}).get("members") or []
            if isinstance(row, Mapping) and str(row.get("name") or "").strip()
        ]
        members = {surname_key(str(row["name"])) for row in rows} - {""}
        attending = {
            surname_key(str(row["name"]))
            for row in rows
            if str(row.get("status") or "").casefold() not in _ROSTER_ABSENT_STATUSES
        } - {""}
        if members and not attending:
            # Only absentees parsed ("Commissioners Absent: Melissa Carr" with the present line
            # missed, or a narrative "was not present" caught). That is no usable roster, not a
            # wrong one: it names nobody who attended, so it cannot be tested against the body's
            # membership, and it is counted with the empty rosters instead.
            if _published_timestamp(record) >= cutoff:
                empty.append((uid, record))
            continue
        if members:
            scoped.append((uid, record, members))

    # Derived here rather than persisted by the enrichment stage: `minutes_roster` belongs to the
    # audio lane, so a diagnostic written by the speaker-identity lane is discarded by
    # foreign-block protection before it ever reaches a record. Records already hold every
    # roster this body has published, which is all the comparison needs.
    # Per body, the (published time, surnames) of each *trusted* roster seen so far, oldest first.
    seen_before: dict[str, list[tuple[float, set[str]]]] = {}
    # Rosters that shared nobody with a trusted baseline, held out of it until a later roster
    # settles what they were: if that one shares a name with them the body simply turned over (a
    # new mayor, an election), and if not they stay reported as parsed from the wrong text. A
    # wrong-text roster therefore never becomes the baseline the next correct roster is judged
    # against (Fort Worth 2009 -> 2011), and a real turnover is reported at most until the next
    # meeting rather than on every one.
    quarantined: dict[str, list[tuple[float, str, dict, set[str]]]] = {}
    lookback = _ROSTER_DISJOINT_LOOKBACK_DAYS * 86400
    disjoint_uids: dict[str, tuple[str, dict]] = {}
    for uid, record, members in sorted(
        scoped, key=lambda item: str(item[1].get("published") or "")
    ):
        if _JOINT_MEETING_RE.search(str(record.get("body") or "")):
            # A joint meeting's roster lists the other body's members too, or only theirs: it is
            # neither evidence against this body's membership nor a baseline for it (#2782).
            continue
        if len(members) < _ROSTER_DISJOINT_MIN_BASELINE:
            continue  # a presider cue or a stray entry is neither judged nor a baseline
        published = _published_timestamp(record)
        key = _roster_body_key(record, body)
        history = seen_before.setdefault(key, [])
        held = quarantined.setdefault(key, [])
        held[:] = [item for item in held if published - item[0] <= lookback]
        # A later roster that shares anyone with a held outlier corroborates it: the body turned
        # over (or the typo was one meeting's), so the outlier joins the baseline and is no
        # longer reported.
        for item in [item for item in held if members & item[3]]:
            held.remove(item)
            disjoint_uids.pop(item[1], None)
            history.append((item[0], item[3]))
        recent = set().union(*(names for when, names in history if published - when <= lookback))
        if len(recent) >= _ROSTER_DISJOINT_MIN_BASELINE and not (members & recent):
            held.append((published, uid, record, members))
            disjoint_uids[uid] = (uid, record)
            continue
        history.append((published, members))
    disjoint = list(disjoint_uids.values())

    affected = disjoint + empty
    # A disjoint roster is reported on sight -- it actively corrupts attribution, so one is
    # already worth a look. Empty rosters only matter in aggregate: a single unparsed document is
    # normal variation, a feed-wide pattern is a parser gap.
    if not disjoint and not (
        len(empty) >= min_affected and considered and len(empty) / considered >= ratio
    ):
        return None

    rows = []
    for uid, record in affected[:10]:
        status = (record.get("minutes_roster") or {}).get("status")
        source = _redact_agenda_source_url((record.get("minutes_text") or {}).get("url") or "")
        rows.append(
            f"uid={uid}, date={record.get('published', 'unknown')}, "
            f"body={record.get('body') or 'unknown'}, status={status}, "
            f"minutes={source or 'unknown'}"
        )
    overflow = len(affected) - len(rows)
    headline = (
        f"{len(disjoint)} roster(s) parsed names that share nobody with this body's prior "
        f"meetings, and {len(empty)} of {considered} published minutes yielded no usable roster"
    )
    return Finding(
        slug,
        "roster-quality",
        WARN,
        f"{headline}. Effect: R7 cannot name council/board members without a roster, and a "
        "'disjoint' roster is worse than none -- it narrows the allowed speaker set and "
        "suppresses correct attribution for that meeting. "
        "Resolution: (1) open one of the minutes documents below and find its attendance line; "
        "(2) if the line exists but did not parse, extend `_ATTENDANCE_STATUS_RE` / the "
        "qualifier vocabulary in `citypods/agenda_text.py` to cover its wording; "
        "(3) if names parsed from the wrong text ('disjoint'), tighten `_clean_roster_name` or "
        "`_ROSTER_EXCLUDED_WORDS` so that section is skipped; "
        "(4) if the document genuinely has no roster, no code change is needed -- R7 member "
        "naming for this body will rely on chair/self-introduction cues plus review instead; "
        "(5) re-run the minutes lane for the affected uids to clear the status. "
        "Background: review/31 §B.3a-B.3b. "
        + "; ".join(rows)
        + (f"; +{overflow} more" if overflow > 0 else ""),
    )


def _published_timestamp(record: Mapping[str, object]) -> float:
    """Best-effort publication time, or -inf when it cannot be read (never counted as recent)."""
    try:
        value = datetime.fromisoformat(str(record.get("published") or ""))
    except ValueError:
        return float("-inf")
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()


def _redact_agenda_source_url(value: object) -> str:
    """Keep an agenda source useful for diagnosis without leaking signed URL material."""
    raw = str(value or "")
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        hostname = parts.hostname
        if not parts.scheme or not hostname:
            return raw
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        port = f":{parts.port}" if parts.port is not None else ""
        return urlunsplit((parts.scheme, f"{hostname}{port}", parts.path, "", ""))
    except ValueError:
        return "[invalid-url]"


# Matches the S3 client's default connection pool.
_TAG_READ_WORKERS = 10
_SLOW_FEED_SECONDS = 30


def check_embedded_chapters_sync(
    slug: str,
    episodes: Iterable[Episode],
    *,
    storage: object | None = None,
) -> list[Finding]:
    """Verify each chaptered MP3's ID3 tag, JSON sidecar and notes TOC agree (review/62 §13.5)."""
    from citypods.embedded_chapters import audit_episode_sync

    embedded = [ep for ep in episodes if getattr(ep, "embedded_audio", None)]
    # Each recording costs a storage round trip or two, and there are tens of thousands: read them
    # concurrently. One at a time was nearly the whole run.
    with ThreadPoolExecutor(max_workers=_TAG_READ_WORKERS) as pool:
        results = list(pool.map(lambda ep: audit_episode_sync(ep, storage=storage), embedded))
    findings: list[Finding] = []
    for ep, issues in zip(embedded, results, strict=True):
        if issues:
            label = ep.uid or ep.guid
            findings.append(
                Finding(
                    slug,
                    "embedded-chapter-sync",
                    ERROR,
                    f"{label}: {'; '.join(issues)}",
                )
            )
    return findings


# ---------------------------------------------------------------------------
# Timeline integrity (INFRA-9, #150)
# ---------------------------------------------------------------------------

# Tolerance for floating-point duration comparisons (one video frame at 30fps ≈ 33ms).
_FRAME_TOLERANCE = 0.1

# Structural timeline checks (ordering, coverage, chapter range) use _FRAME_TOLERANCE: a single
# sample boundary. The rendered-vs-EDL duration comparison needs a looser floor, because a clean
# re-encode legitimately differs from the EDL sum by AAC encoder priming/padding plus per-cut sample
# rounding (~0.1-0.4s observed) without any cue-integrity problem. Classifying that band as an ERROR
# produced a long tail of sub-finding `rendered-duration-mismatch` diagnostics that were never filed
# (findings gate at finding_min_delta, default 1.0s) — pure artifact noise. Real divergences in the
# GH#702 cohort are ≥1s, so a 0.5s floor cleanly separates padding noise from genuine drift while
# leaving the 1s finding/repair thresholds untouched (GH#702 de-noise).
_RENDERED_DURATION_TOLERANCE = 0.5

# Tolerance for comparing the header-only probe against a full-download reconciliation probe
# (this task). Both reads should derive the same numbers from the same `moov` bytes, so this is
# just float/string round-trip slack — not the structural/encoder-padding slack the constants
# above cover. Anything beyond this is a real disagreement between the two probe methods.
_PROBE_RECONCILE_TOLERANCE = 0.02


def _probe_reconcile_delta(header: AudioDurationProbe, full: AudioDurationProbe) -> float | None:
    """Largest disagreement between the header-only and full-download probes' duration fields,
    or ``None`` if there's no comparable pair (e.g. one side lacks a value)."""
    deltas: list[float] = []
    if header.container_duration is not None and full.container_duration is not None:
        deltas.append(abs(header.container_duration - full.container_duration))
    if header.stream_sample_duration is not None and full.stream_sample_duration is not None:
        deltas.append(abs(header.stream_sample_duration - full.stream_sample_duration))
    return max(deltas) if deltas else None


def _timeline_duration(ep: Episode) -> float | None:
    return edl_duration(ep.timeline)


def _source_duration_delta(ep: Episode) -> float | None:
    if not ep.sources or len(ep.sources) <= 1:
        return None
    src_by_id = {s.id: s for s in ep.sources if s.duration is not None}
    deltas: list[float] = []
    for seg in ep.timeline.segments if ep.timeline else ():
        if seg.kind != "source" or seg.source_id not in src_by_id:
            continue
        if seg.source_start is None or seg.source_end is None:
            continue
        expected = max(0.0, seg.source_end - seg.source_start)
        actual = float(src_by_id[seg.source_id].duration or 0)
        deltas.append(actual - expected)
    if not deltas:
        return None
    return sum(deltas)


def _source_media_telemetry(ep: Episode) -> dict:
    sources = list(ep.sources or [])
    source_count = len(sources)
    if source_count > 1:
        source_mode = "multi-part"
    elif source_count == 1:
        source_mode = "single-file"
    else:
        source_mode = "unregistered"

    source_media = [
        {
            "id": src.id,
            "duration": src.duration,
            "duration_basis": src.duration_basis,
            "media_kind": src.media_kind,
        }
        for src in sources
    ]
    known_source_durations = [float(src.duration) for src in sources if src.duration is not None]
    source_duration_total = (
        sum(known_source_durations)
        if source_count and len(known_source_durations) == source_count
        else None
    )
    segment_source_span_total = None
    if ep.timeline is not None and ep.timeline.segments:
        spans = [
            float(seg.source_end - seg.source_start)
            for seg in ep.timeline.segments
            if seg.kind == "source" and seg.source_start is not None and seg.source_end is not None
        ]
        if spans:
            segment_source_span_total = sum(spans)

    return {
        "timeline_version": ep.timeline.version if ep.timeline is not None else None,
        "source_mode": source_mode,
        "source_count": source_count,
        "source_media": source_media,
        "source_duration_bases": [src.duration_basis for src in sources],
        "source_duration_total": source_duration_total,
        "segment_source_span_total": segment_source_span_total,
    }


def _classify_timeline_audio_duration(
    ep: Episode,
    probe: AudioDurationProbe | None,
) -> tuple[str, str, list[str]]:
    # Withheld media (silent/quarantined or unreachable) is terminal for timeline-audio repair:
    # the stale hosted object no longer represents anything we will serve, so a stream-vs-EDL
    # mismatch is expected and must not drive a repair finding (GH#795). The availability lane owns
    # the episode's lifecycle from here; the audit only records the observation.
    if ep.media_availability is not None and ep.media_availability.is_withheld():
        return "media-withheld", WARN, []

    # Confirmed-partial (genuinely short/incomplete source, GH#851) is also terminal for repair:
    # the episode is real and published (unlike withheld), its EDL is built from the same decoded
    # length used to confirm it, and re-selecting timeline-replan/audio-rematerialize against a
    # source we already know is short would just churn the same repair loop forever. The
    # availability lane's flat recheck (stages.py) owns picking it back up if the city later
    # posts a complete file.
    if ep.media_availability is not None and ep.media_availability.is_confirmed_partial():
        return "media-partial", WARN, []
    timeline_duration = _timeline_duration(ep)
    if timeline_duration is None:
        return "duration-probe-inconclusive", WARN, []
    if probe is None:
        return "duration-probe-inconclusive", WARN, []

    stream = probe.stream_sample_duration
    container = probe.container_duration
    if stream is None:
        return "duration-probe-inconclusive", WARN, []

    stream_delta = abs(stream - timeline_duration)
    container_delta = abs(container - timeline_duration) if container is not None else None
    if stream_delta > _RENDERED_DURATION_TOLERANCE:
        source_delta = _source_duration_delta(ep)
        if source_delta is not None and abs(source_delta) > _FRAME_TOLERANCE:
            return (
                "timeline-source-duration-mismatch",
                ERROR,
                [
                    REPAIR_TIMELINE_REPLAN,
                    REPAIR_AUDIO_REMATERIALIZE,
                    REPAIR_TRANSCRIPT_REGENERATE,
                ],
            )
        return (
            "rendered-duration-mismatch",
            ERROR,
            [
                REPAIR_TIMELINE_REPLAN,
                REPAIR_AUDIO_REMATERIALIZE,
                REPAIR_TRANSCRIPT_REGENERATE,
            ],
        )
    if container_delta is not None and container_delta > _RENDERED_DURATION_TOLERANCE:
        return "container-duration-drift", WARN, []
    return "ok", WARN, []


def _timeline_audio_diagnostic(
    slug: str,
    ep: Episode,
    probe: AudioDurationProbe | None,
    status: str,
    severity: str,
    repair: list[str],
    *,
    max_kbps: int,
) -> dict:
    from citypods.records import audio_spec_hash, transcript_media_hash

    timeline_duration = _timeline_duration(ep)
    container = probe.container_duration if probe else None
    stream = probe.stream_sample_duration if probe else None
    probe_error = probe.probe_error if probe else "probe-not-run"
    container_delta_signed = (
        container - timeline_duration
        if container is not None and timeline_duration is not None
        else None
    )
    stream_delta_signed = (
        stream - timeline_duration if stream is not None and timeline_duration is not None else None
    )
    media_availability = ep.media_availability
    availability_state = (
        media_availability.effective_state() if media_availability is not None else None
    )
    return {
        "slug": slug,
        "uid": ep.uid or ep.guid,
        "check": status,
        "severity": severity,
        "timeline_duration": timeline_duration,
        "audio_duration_served": ep.audio_duration_served,
        "container_duration": container,
        "stream_sample_duration": stream,
        "container_delta": (
            abs(container_delta_signed) if container_delta_signed is not None else None
        ),
        "stream_delta": (abs(stream_delta_signed) if stream_delta_signed is not None else None),
        "container_delta_signed": container_delta_signed,
        "stream_delta_signed": stream_delta_signed,
        "duration_drift_kind": (
            "container-only"
            if status == "container-duration-drift"
            else ("stream" if status == "rendered-duration-mismatch" else None)
        ),
        "source_duration_delta": _source_duration_delta(ep),
        "repair": repair,
        "audio_key": ep.audio_key,
        "audio_spec_hash": audio_spec_hash(ep, max_kbps=max_kbps),
        "transcript_key": ep.transcript_key,
        "transcript_media_hash": transcript_media_hash(ep),
        "timeline_digest": timeline_digest(ep.timeline, ep.sources) if ep.timeline else "",
        "prior_integrity": timeline_audio_integrity(ep) or None,
        "probe_error": probe_error,
        "media_availability_state": availability_state,
        "media_withheld": bool(media_availability and media_availability.is_withheld()),
        **_source_media_telemetry(ep),
    }


def _diagnostic_delta(diag: dict) -> float | None:
    delta = diag.get("stream_delta")
    if not isinstance(delta, (int, float)):
        return None
    return abs(float(delta))


def _select_timeline_audio_repair(
    diag: dict,
    repair: list[str],
    *,
    min_delta: float | None,
) -> bool:
    if not repair:
        return False
    if min_delta is None:
        return True
    delta = _diagnostic_delta(diag)
    return delta is not None and delta >= min_delta


def _emit_timeline_audio_finding(
    status: str,
    diag: dict,
    *,
    min_delta: float,
) -> bool:
    if status in {
        "ok",
        "container-duration-drift",
        "duration-probe-inconclusive",
        "media-withheld",
        "media-partial",
    }:
        return False
    if status == "rendered-duration-mismatch":
        delta = _diagnostic_delta(diag)
        return delta is not None and delta >= min_delta
    return True


def _stale_served_chapters_cause(ep: Episode) -> str:
    """Explain a served-time chapter set built for a different plan, or ``""`` (#2783).

    The stamp records the planner-set signature (``Timeline.version``) *and* the EDL digest it was
    built from, because the signature alone is identical across a re-plan by the same planner set.
    Parsing and the comparison come from :mod:`citypods.chapters`, the same helpers
    ``_needs_chapter_remap`` uses, so the audit and the remap trigger cannot drift.

    What can repair the set differs: a generated served-only set (concat) is write-once, while a
    set with retained source-time originals is only a projection of them — nothing is re-authored,
    but nothing recomputes it on its own either, so the message asks for the recompute rather than
    implying it has already happened.
    """
    if not served_chapters_plan_is_stale(ep):
        return ""
    recorded = served_chapters_plan(ep)
    current = served_chapters_current_plan(ep)
    if recorded is None or current is None:
        return ""
    remedy = (
        "the source-time originals are retained, so this is a stale projection: recompute the "
        "served chapters from them against the current plan"
        if ep.source_chapters
        else "a generated served-only set is write-once, so this will not self-heal: re-plan the "
        "timeline and re-materialize"
    )
    return (
        f"; chapters were built for timeline {served_chapters_plan_label(recorded)!r}, current is "
        f"{served_chapters_plan_label(current)!r} -- {remedy}"
    )


def check_timeline_integrity(
    slug: str,
    episodes: list[Episode],
    *,
    probe_audio: Callable[[Episode], AudioDurationProbe | None] | None = None,
    probe_audio_full: Callable[[Episode], AudioDurationProbe | None] | None = None,
    diagnostics: list[dict] | None = None,
    mutate_integrity: bool = False,
    max_kbps: int = 96,
    repair_min_delta: float | None = None,
    repair_cohort: str | None = None,
    finding_min_delta: float = 1.0,
) -> list[Finding]:
    """Validate the Edit Decision Lists stored on episodes that have non-identity timelines.

    ``probe_audio`` is the cheap header-only (range-read) duration probe. ``probe_audio_full``,
    when given, is only ever invoked for an episode ``probe_audio`` already flagged as non-"ok"
    (inconclusive, drifted, or mismatched) — it re-measures the same file with a full download
    and (a) supersedes the header probe as the authoritative reading for that episode's finding/
    repair decision, and (b) files a distinct ``timeline-audio-probe-divergence`` alert if the two
    disagree beyond noise, since the header-only probe's core assumption (moov alone matches a
    full read) would then be broken for a file class we should know about immediately. This never
    fires for episodes the header probe already found "ok", so the expensive path stays scoped to
    exactly the files worth double-checking.

    Checks (per episode with a non-identity Timeline):
      1. **Segment ordering**: segments are monotonically ordered and non-overlapping.
      2. **Coverage start**: first segment starts at 0.
      3. **Duration match / end coverage**: stored and probed served duration data agree with the
         EDL within the applicable tolerance. The stored-field fallback defaults to
         ``max(_FRAME_TOLERANCE, finding_min_delta)``; live probe reconciliation uses the
         stream/container tolerances documented above.
      4. **Source span bounds**: source segment ``[source_start, source_end]`` lies within
         ``SourceMedia.duration`` (when the source duration is known).
      5. **Chapter alignment**: served-time chapters (``chapters_basis == "served"``) fall
         within ``[0, audio_duration_served]``.

    Pure (no network) — safe to run offline.
    """
    findings: list[Finding] = []
    for ep in episodes:
        if ep.timeline is None or timeline_digest(ep.timeline, ep.sources) == "":
            continue  # identity timeline — nothing to verify

        tl = ep.timeline
        segs = tl.segments
        uid = ep.uid or ep.guid

        if not segs:
            findings.append(
                Finding(slug, "timeline-empty", ERROR, f"{uid}: timeline.segments is empty")
            )
            continue

        # 1. Monotonicity, non-overlap, and no internal gaps (served time is contiguous)
        prev_end = 0.0
        for i, s in enumerate(segs):
            if s.served_start < prev_end - _FRAME_TOLERANCE:
                findings.append(
                    Finding(
                        slug,
                        "timeline-overlap",
                        ERROR,
                        f"{uid}: segment {i} starts at {s.served_start:.3f}s "
                        f"before previous end {prev_end:.3f}s",
                    )
                )
            elif i > 0 and s.served_start > prev_end + _FRAME_TOLERANCE:
                # Served time is the continuous enclosure clock, so a hole between segments
                # means the EDL fails to account for some served audio (a planner bug). This is
                # the mirror image of the overlap check above; together they enforce contiguity.
                # (The start gap at i==0 is reported separately by check #2.)
                findings.append(
                    Finding(
                        slug,
                        "timeline-gap",
                        ERROR,
                        f"{uid}: gap before segment {i}: previous end {prev_end:.3f}s "
                        f"→ next start {s.served_start:.3f}s",
                    )
                )
            prev_end = s.served_end

        # 2. Coverage starts at 0
        if segs[0].served_start > _FRAME_TOLERANCE:
            findings.append(
                Finding(
                    slug,
                    "timeline-gap-start",
                    ERROR,
                    f"{uid}: first segment starts at {segs[0].served_start:.3f}s (expected 0)",
                )
            )

        # Resolve the live probe up front — including reconciliation against a full download
        # when the header-only probe already flags trouble (see the docstring on
        # ``probe_audio_full``) — *before* §3 decides whether to suppress the cheap stored-field
        # fallback. §3 defers to §3b only when the probe actually yields a usable stream clock;
        # that decision must be made from the *final* (post-reconciliation) probe, not the raw
        # header-only one — otherwise a header probe that looked usable but got overridden by an
        # inconclusive full-probe reconciliation would suppress §3 without §3b having a usable
        # clock either, and a real stored-duration mismatch could vanish from both checks.
        # Withheld media is terminal for timeline-audio repair (GH#795): the cheap header probe
        # still runs for the diagnostic record, but classification is forced to `media-withheld`
        # (no finding, no repair), the expensive full-download reconciliation is skipped (the stale
        # object will be ignored either way), and the §3 stored-field checks below are suppressed so
        # they cannot re-file the same EDL-vs-hosted-file mismatch under a different key.
        # Confirmed-partial media (GH#851) gets the same reconciliation/§3 suppression — it is
        # published, not stale, but re-selecting repair against a source already known to be short
        # would just churn the same loop forever; see _classify_timeline_audio_duration.
        withheld = bool(ep.media_availability and ep.media_availability.is_withheld())
        confirmed_partial = bool(
            ep.media_availability and ep.media_availability.is_confirmed_partial()
        )
        probe = probe_audio(ep) if probe_audio is not None else None
        status = severity = repair = None
        probe_divergence: float | None = None
        if probe_audio is not None:
            status, severity, repair = _classify_timeline_audio_duration(ep, probe)

            # Reconciliation: the header-only probe just flagged this episode as non-"ok", so
            # re-measure it with a full download and let that (ground-truth) reading decide the
            # actual finding/repair — and separately alert if the two methods disagree, since
            # that means the header-only fast path's core assumption broke for this file.
            if (
                status != "ok"
                and not withheld
                and not confirmed_partial
                and probe_audio_full is not None
            ):
                full_probe = probe_audio_full(ep)
                if full_probe is not None:
                    if probe is not None:
                        probe_divergence = _probe_reconcile_delta(probe, full_probe)
                    probe = full_probe
                    status, severity, repair = _classify_timeline_audio_duration(ep, probe)
                    if (
                        probe_divergence is not None
                        and probe_divergence > _PROBE_RECONCILE_TOLERANCE
                    ):
                        findings.append(
                            Finding(
                                slug,
                                "timeline-audio-probe-divergence",
                                ERROR,
                                f"{uid}: header-only probe disagrees with full-download probe "
                                f"by {probe_divergence:.3f}s — the moov-only fast-path "
                                "assumption has broken for this file; do not trust header-only "
                                "probes until this is root-caused",
                            )
                        )
        probe_has_stream = probe is not None and probe.stream_sample_duration is not None

        # 2b. Self-heal a stale audio_duration_served (issue #849): when this run actually probed
        # the hosted object, the probe is ground truth for what's served — whatever its
        # relationship to the EDL, which is §3b's concern, not this one. Nothing else reliably
        # rewrites this field once an object is reused rather than freshly re-encoded (the encode
        # and ASR paths only set it on their own write), so a pre-repair value can fossilize
        # indefinitely and the no-probe §3 check below re-files a mismatch against reality forever.
        # Gated on mutate_integrity so this only ever writes during an explicit
        # ``--persist-timeline-integrity`` pass, mirroring how repair blocks are persisted; skipped
        # for withheld media, whose served duration is moot (GH#795 keeps that lifecycle
        # audit-only).
        if (
            mutate_integrity
            and not withheld
            and probe is not None
            and probe.stream_sample_duration is not None
            and (
                ep.audio_duration_served is None
                or abs(ep.audio_duration_served - probe.stream_sample_duration) > _FRAME_TOLERANCE
            )
        ):
            set_served_duration_seconds(ep, probe.stream_sample_duration)

        # 3. Cheap record-only duration match + end coverage, from stored fields alone.
        # audio_duration_served is now the *probed hosted-stream* duration (review/20 / GH#702), so
        # a mismatch against the EDL means the real file diverged from the cue clock — the same
        # condition §3b classifies as `rendered-duration-mismatch`, but far more precisely (it
        # separates container-only drift from real stream drift). To avoid double-filing the same
        # slug, this stored-field check is suppressed only when §3b has a usable live stream clock;
        # if the probe is absent OR inconclusive (no stream_sample_duration), the cheap check still
        # runs so a real mismatch is not silently dropped.
        served_dur = ep.audio_duration_served
        stored_integrity_stamped = False
        if (
            served_dur is not None
            and not probe_has_stream
            and not withheld
            and not confirmed_partial
        ):
            seg_total = sum(s.served_end - s.served_start for s in segs)
            delta = abs(seg_total - served_dur)
            end_delta = abs(segs[-1].served_end - served_dur)
            stored_duration_delta = max(delta, end_delta)
            stored_duration_threshold = max(_FRAME_TOLERANCE, finding_min_delta)
            if delta >= stored_duration_threshold:
                findings.append(
                    Finding(
                        slug,
                        "timeline-duration-mismatch",
                        ERROR,
                        f"{uid}: segment total {seg_total:.3f}s != "
                        f"audio_duration_served {served_dur:.3f}s "
                        f"(delta {delta:.3f}s)",
                    )
                )
            # End coverage: the last segment must reach the served duration. Sum-vs-duration
            # alone can be fooled by an internal gap plus an equal overrun; this pins the end.
            if end_delta >= stored_duration_threshold:
                findings.append(
                    Finding(
                        slug,
                        "timeline-short-coverage",
                        ERROR,
                        f"{uid}: last segment ends at {segs[-1].served_end:.3f}s != "
                        f"audio_duration_served {served_dur:.3f}s",
                    )
                )
            if mutate_integrity and stored_duration_delta >= stored_duration_threshold:
                stored_repair = [
                    REPAIR_TIMELINE_REPLAN,
                    REPAIR_AUDIO_REMATERIALIZE,
                    REPAIR_TRANSCRIPT_REGENERATE,
                ]
                stored_status = (
                    "timeline-duration-mismatch"
                    if delta >= stored_duration_threshold
                    else "timeline-short-coverage"
                )
                stored_block = build_timeline_audio_integrity(
                    status=stored_status,
                    timeline_duration=seg_total,
                    container_duration=None,
                    stream_sample_duration=None,
                    repair=stored_repair,
                    source_duration_delta=_source_duration_delta(ep),
                )
                if repair_min_delta is not None:
                    stored_block["repair_min_delta"] = repair_min_delta
                if repair_cohort:
                    stored_block["repair_cohort"] = repair_cohort
                if _select_timeline_audio_repair(
                    {"stream_delta": stored_duration_delta},
                    stored_repair,
                    min_delta=repair_min_delta,
                ):
                    set_timeline_audio_integrity(ep, stored_block)
                    stored_integrity_stamped = True

        # 3b. Rendered audio duration diagnostics. This compares the EDL to the stream sample
        # clock when the caller provides a probe; container-only drift is reported separately so
        # it does not masquerade as cue drift. Classification/reconciliation already happened
        # above (before §3's suppression decision); this just emits the diagnostic/finding.
        if probe_audio is not None:
            diag = _timeline_audio_diagnostic(
                slug,
                ep,
                probe,
                status,
                severity,
                repair,
                max_kbps=max_kbps,
            )
            if probe_divergence is not None:
                diag["probe_reconciled"] = True
                diag["probe_divergence_delta"] = probe_divergence
            repair_selected = _select_timeline_audio_repair(
                diag,
                repair,
                min_delta=repair_min_delta,
            )
            diag["repair_selected"] = repair_selected
            if repair_min_delta is not None:
                diag["repair_min_delta"] = repair_min_delta
            if repair_cohort:
                diag["repair_cohort"] = repair_cohort
            if diagnostics is not None:
                diagnostics.append(diag)
            timeline_duration = diag.get("timeline_duration")
            block = build_timeline_audio_integrity(
                status=status,
                timeline_duration=(
                    float(timeline_duration)
                    if isinstance(timeline_duration, (int, float))
                    else None
                ),
                container_duration=diag.get("container_duration"),
                stream_sample_duration=diag.get("stream_sample_duration"),
                repair=repair,
                source_duration_delta=diag.get("source_duration_delta"),
            )
            if repair_min_delta is not None:
                block["repair_min_delta"] = repair_min_delta
            if repair_cohort:
                block["repair_cohort"] = repair_cohort
            if status == "ok":
                if mutate_integrity:
                    clear_resolved_timeline_audio_integrity(ep, status)
            elif mutate_integrity and repair_selected and not stored_integrity_stamped:
                set_timeline_audio_integrity(ep, block)
            if _emit_timeline_audio_finding(
                status,
                diag,
                min_delta=finding_min_delta,
            ):
                duration_label = (
                    f"{timeline_duration:.3f}s"
                    if isinstance(timeline_duration, (int, float))
                    else "unknown"
                )
                findings.append(
                    Finding(
                        slug,
                        status,
                        severity,
                        f"{uid}: timeline={duration_label} "
                        f"stream={diag.get('stream_sample_duration')} "
                        f"container={diag.get('container_duration')} "
                        f"probe_error={diag.get('probe_error')} repair={repair or []}",
                    )
                )

        # 4. Source spans within SourceMedia.duration
        src_by_id = {s.id: s for s in (ep.sources or [])}
        for i, seg in enumerate(segs):
            if seg.kind != "source" or seg.source_id not in src_by_id:
                continue
            src = src_by_id[seg.source_id]
            if src.duration is None:
                continue
            if seg.source_start is not None and seg.source_start < -_FRAME_TOLERANCE:
                findings.append(
                    Finding(
                        slug,
                        "timeline-source-underrun",
                        ERROR,
                        f"{uid}: segment {i} source_start {seg.source_start:.3f}s < 0",
                    )
                )
            if seg.source_end is not None and seg.source_end > src.duration + _FRAME_TOLERANCE:
                findings.append(
                    Finding(
                        slug,
                        "timeline-source-overrun",
                        ERROR,
                        f"{uid}: segment {i} source_end {seg.source_end:.3f}s > "
                        f"SourceMedia.duration {src.duration:.3f}s",
                    )
                )

        # 5. Served-time chapters within [0, served_duration]. Basis is "served" or
        # "served:<plan-signature>" / "served:<plan-signature>@<edl-digest>" (the signature, and
        # then the digest, are what make a re-plan detectable), so match the prefix here and let
        # `citypods.chapters` parse the rest.
        # Withheld media is out of every feed, so its stale hosted object's length says nothing
        # about where chapters land; skip it like §3 does (GH#795) instead of filing an
        # out-of-range finding that can never drain while the verdict stands.
        if ep.chapters_basis.startswith("served") and served_dur is not None and not withheld:
            # A stamp that no longer matches the episode's plan means these chapters were authored
            # for a previous timeline (#2783).
            stale_cause = _stale_served_chapters_cause(ep)
            for ch in episode_served_chapters(ep):
                start = ch.get("start")
                if start is None:
                    continue
                if start < -_FRAME_TOLERANCE or start > served_dur + _FRAME_TOLERANCE:
                    findings.append(
                        Finding(
                            slug,
                            "timeline-chapter-out-of-range",
                            WARN,
                            f"{uid}: chapter '{ch.get('title', '')}' at "
                            f"{start:.1f}s outside served "
                            f"[0, {served_dur:.1f}]{stale_cause}",
                        )
                    )

    return findings


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def audit_city(
    city: City,
    *,
    provider,
    now: datetime,
    min_meetings: int = 3,
    records: dict | None = None,
    view_counts: list[int] | None = None,
    run_history: list[dict] | None = None,
    related_cities: Iterable[City] | None = None,
    probe_timeline_audio: Callable[[Episode], AudioDurationProbe | None] | None = None,
    probe_timeline_audio_full: Callable[[Episode], AudioDurationProbe | None] | None = None,
    timeline_diagnostics: list[dict] | None = None,
    mutate_timeline_integrity: bool = False,
    max_kbps: int = 96,
    timeline_repair_min_delta: float | None = None,
    timeline_repair_cohort: str | None = None,
    timeline_finding_min_delta: float = 1.0,
    unexpected_evidence: list[UnexpectedBodyEvidence] | None = None,
    unexpected_evidence_only: bool = False,
    body_coverage_evidence: list[dict] | None = None,
    body_coverage_only: bool = False,
    embedded_storage: object | None = None,
    stale_notes: dict[str, str] | None = None,
    dispositions: DispositionIndex | None = None,
) -> list[Finding]:
    """Fetch a city once and run every applicable check, returning all findings.

    ``records`` is the full append-only archive (issue #109): it drives the three-way triage
    (backlog / dropped / regression) and the archive_newest staleness correction.
    """
    from citypods.records import assign_uids, merge_persisted, pin_persisted_uids, source_key
    from citypods.seeds import merge_seed_episodes

    try:
        episodes = merge_seed_episodes(city, provider.fetch_episodes(city.source))
    except ProviderError as exc:
        error = redact_subprocess_text(str(exc))
        if body_coverage_evidence is not None:
            body_coverage_evidence.append(
                _body_coverage_source(
                    city,
                    [],
                    records or {},
                    list(related_cities or [city]),
                    ("provider-unavailable:" + error,),
                )
            )
        if body_coverage_only:
            return []
        # An empty store may simply not have been restored, which proves nothing has cleared.
        stored = bool(records) and not unexpected_evidence_only
        findings = [Finding(city.slug, "unreachable", ERROR, error, stored_checked=stored)]
        if stored:
            findings += _check_unreachable_feed(
                city,
                records,
                embedded_storage=embedded_storage,
                probe_audio=probe_timeline_audio,
                probe_audio_full=probe_timeline_audio_full,
                diagnostics=timeline_diagnostics,
                mutate_integrity=mutate_timeline_integrity,
                max_kbps=max_kbps,
                repair_min_delta=timeline_repair_min_delta,
                repair_cohort=timeline_repair_cohort,
                finding_min_delta=timeline_finding_min_delta,
            )
        return findings

    if body_coverage_evidence is not None:
        body_coverage_evidence.append(
            _body_coverage_source(
                city,
                episodes,
                records or {},
                list(related_cities or [city]),
            )
        )
    if body_coverage_only:
        return []

    # Stable identity + persisted artifacts (hosted audio) so the backlog check can tell a
    # stalled pipeline from a normal in-progress backfill.
    assign_uids(city, episodes)
    pin_persisted_uids(city, episodes, records or {})
    unexpected = None
    if related_cities is not None:
        related_cities = list(related_cities)
        rows = collect_unexpected_bodies(episodes, records or {}, related_cities=related_cities)
        # Stale-feed hints (GH#2982): unmatched rows resembling a stale/soon-stale sibling feed
        # are surfaced even when their label is already archived, annotated with that feed, so
        # the finding, the remedy evidence and the stale issue all point at the likely rename.
        hint_rows = collect_stale_hints(
            episodes,
            records or {},
            related_cities=related_cities,
            now=now,
            exclude_target=lambda c: _legacy_lifecycle_status(c) in {"inactive", "superseded"},
        )
        decided_key = source_key(city)
        rows = drop_decided_rows(rows, dispositions, decided_key)
        hint_rows = drop_decided_rows(hint_rows, dispositions, decided_key)
        for hint_key, hint_row in hint_rows.items():
            if hint_key in rows:
                rows[hint_key]["stale_hint"] = hint_row["stale_hint"]
            else:
                rows[hint_key] = hint_row
        if stale_notes is not None:
            stale_notes.update(stale_feed_notes(hint_rows))
        unexpected = _unexpected_body_finding(city.slug, rows)
        if rows and unexpected_evidence is not None:
            # Same fetch, same rows the finding reports. Automated remediation consumes this
            # rather than re-deriving "unmatched" with its own rules.
            from citypods.records import source_key

            unexpected_evidence.append(
                UnexpectedBodyEvidence(
                    source_key=source_key(city),
                    city=city,
                    related_cities=related_cities,
                    rows=rows,
                    records=dict(records or {}),
                )
            )
    if unexpected_evidence_only:
        return [unexpected] if unexpected else []
    if records is not None:
        merge_persisted(episodes, records)

    # Scope the archive diff to this feed's own body: the record store is shared across every body
    # on the same source, so an unscoped diff would let other bodies' materialized episodes suppress
    # a genuine per-body regression (its ``body:`` filter stopped matching, dropping it to 0).
    body = source_body_filter(city.source)
    body_inclusions = source_body_inclusions(city.source)
    diff = (
        compute_archive_diff(episodes, records, body=body, inclusions=body_inclusions)
        if records is not None
        else None
    )

    # Newest publication date in the archive (across all episodes, pre-filter) for staleness
    # correction (CR2-CP-24: comment previously said "Oldest" but the code below is `max(dates)`).
    archive_newest: datetime | None = None
    if records:
        dates = []
        for rec in records.values():
            if (body or body_inclusions) and not record_matches_body(rec, body, body_inclusions):
                continue
            pub = rec.get("published")
            if pub:
                try:
                    dates.append(datetime.fromisoformat(pub))
                except ValueError:
                    pass
        if dates:
            archive_newest = max(dates)

    episodes = filter_by_body(episodes, body, body_inclusions)
    episodes.sort(key=lambda e: e.published, reverse=True)
    episodes = episodes[: city.max_episodes]
    legacy_lifecycle_status = _legacy_lifecycle_status(city)
    suppress_legacy_lifecycle_checks = legacy_lifecycle_status in {"inactive", "superseded"}

    findings: list[Finding] = []
    if unexpected:
        findings.append(unexpected)
    if city.lifecycle.status == "dormant":
        resumed = check_dormant_resumed(city.slug, episodes, now)
        if resumed:
            findings.append(resumed)
    empty = None
    if not suppress_legacy_lifecycle_checks:
        empty = check_empty(city.slug, episodes, min_meetings, diff=diff)
    if empty:
        findings.append(empty)
    if not empty or empty.severity != ERROR:  # skip further checks on a totally empty feed
        stale = None
        if not suppress_legacy_lifecycle_checks and city.lifecycle.checks_staleness(now.date()):
            stale = check_staleness(city.slug, episodes, now, archive_newest=archive_newest)
        if stale:
            findings.append(stale)
        if view_counts is not None:
            cap = check_view_cap(city.slug, view_counts)
            if cap:
                findings.append(cap)
        if records is not None:
            findings.extend(_check_stored_documents(city, records))
            backlog = check_rehost_backlog(city.slug, episodes, run_history=run_history)
            if backlog:
                findings.append(backlog)
        if records is not None:
            findings.extend(
                _check_stored_artifacts(
                    city,
                    episodes,
                    records,
                    embedded_storage=embedded_storage,
                    probe_audio=probe_timeline_audio,
                    probe_audio_full=probe_timeline_audio_full,
                    diagnostics=timeline_diagnostics,
                    mutate_integrity=mutate_timeline_integrity,
                    max_kbps=max_kbps,
                    repair_min_delta=timeline_repair_min_delta,
                    repair_cohort=timeline_repair_cohort,
                    finding_min_delta=timeline_finding_min_delta,
                )
            )
    return findings


def is_stored_data_check(check: str) -> bool:
    """True for checks that read only stored records, so they also run when a fetch fails.

    Checks that need an audio probe are left out: without one they cannot clear a finding.
    """
    if check == "timeline-audio-probe-divergence":
        return False
    stored = {"agenda-quality", "roster-quality", "embedded-chapter-sync", "publisher-refused"}
    return check in stored or check.startswith("timeline-")


def _check_stored_documents(city: City, records: dict) -> list[Finding]:
    """Agenda and roster checks over this feed's records."""
    body = source_body_filter(city.source)
    inclusions = source_body_inclusions(city.source)
    checks = (check_agenda_quality, check_settled_agenda, check_roster_quality)
    found = (check(city.slug, records, body=body, inclusions=inclusions) for check in checks)
    return [finding for finding in found if finding]


def _check_stored_artifacts(
    city: City,
    episodes: list[Episode],
    records: dict,
    *,
    embedded_storage: object | None,
    mutate_integrity: bool,
    **timeline_options,
) -> list[Finding]:
    """Checks on the hosted audio and timelines of ``episodes``."""
    findings = list(check_embedded_chapters_sync(city.slug, episodes, storage=embedded_storage))
    findings.extend(
        check_timeline_integrity(
            city.slug, episodes, mutate_integrity=mutate_integrity, **timeline_options
        )
    )
    if mutate_integrity:
        sync_timeline_integrity_mutations(episodes, records)
    return findings


def _check_unreachable_feed(city: City, records: dict, **artifact_options) -> list[Finding]:
    """Everything that can still be checked for a feed whose provider could not be fetched."""
    from citypods.records import record_to_episode

    episodes = filter_by_body(
        [
            record_to_episode(rec)
            for rec in records.values()
            if not (rec.get("integrity") or {}).get("aggregate_suppressed")
        ],
        source_body_filter(city.source),
        source_body_inclusions(city.source),
    )
    episodes.sort(key=lambda e: e.published, reverse=True)
    return _check_stored_documents(city, records) + _check_stored_artifacts(
        city, episodes[: city.max_episodes], records, **artifact_options
    )


def sync_timeline_integrity_mutations(episodes: list[Episode], records: dict) -> None:
    """Copy back the two fields ``check_timeline_integrity`` may mutate in place on an
    ``Episode`` when ``mutate_integrity`` is set, into the raw ``records`` dict that actually
    gets persisted.

    ``episodes`` here is a fresh provider fetch overlaid with ``merge_persisted``, not a
    round-trip-safe copy of ``records`` — so a mutation left only on the ``Episode`` object
    (the ``integrity`` block, and issue #849's ``audio_duration_served`` self-heal) is silently
    lost the moment ``audit_city`` returns unless it is copied back here first.
    """
    for ep in episodes:
        uid = ep.uid or ""
        if not uid or uid not in records:
            continue
        if ep.integrity:
            records[uid] = {**records[uid], "integrity": ep.integrity}
        elif records[uid].get("integrity"):
            records[uid] = {**records[uid], "integrity": None}
        # Write both served-duration fields. ``served_duration_seconds`` (H21) takes precedence
        # over the legacy ``audio.duration_served`` on read (``record_served_duration_seconds``),
        # and lane merges re-derive the legacy field from it. Healing only the legacy field
        # therefore left the stale top-level value in charge, and the next merge copied it
        # back (Denton 3ebb6a9a: probed 4006.614s, record stuck at 4009.972s).
        served = ep.audio_duration_served
        stored_audio = records[uid].get("audio") or {}
        if (
            stored_audio.get("duration_served") != served
            or records[uid].get("served_duration_seconds") != served
        ):
            healed = {**records[uid], "audio": dict(stored_audio)}
            set_served_duration_seconds(healed, served)
            records[uid] = healed


def _load_run_history(state_dir: Path, *, limit: int = _STALL_LOOK_BACK) -> list[dict]:
    """Return the last *limit* entries from ``run_history.jsonl``, newest-last."""
    import json

    path = Path(state_dir) / "run_history.jsonl"
    if not path.exists():
        return []
    rows: list[dict] = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows[-limit:]


def _net_probe() -> Callable[[str], tuple[int, str]]:
    """HEAD probe that returns ``(status_code, final_url)`` after following redirects."""
    from citypods.http import DEFAULT_TIMEOUT, make_session

    session = make_session()
    session.headers.update(
        {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Upgrade-Insecure-Requests": "1",
        }
    )

    def probe(url: str) -> tuple[int, str]:
        resp = session.head(url, timeout=DEFAULT_TIMEOUT, allow_redirects=True)
        if resp.status_code in (403, 405, 501):
            resp = session.get(url, timeout=DEFAULT_TIMEOUT, allow_redirects=True, stream=True)
            resp.close()
        return resp.status_code, resp.url

    return probe


def _net_head() -> Callable[[str], int]:
    """A HEAD probe that follows redirects (Granicus DownloadFile 302) and falls back to a
    ranged GET for CDNs that reject HEAD."""
    from citypods.http import DEFAULT_TIMEOUT, make_session

    session = make_session()

    def head(url: str) -> int:
        resp = session.head(url, timeout=DEFAULT_TIMEOUT, allow_redirects=True)
        if resp.status_code in (403, 405, 501):  # some CDNs disallow HEAD
            resp = session.get(url, timeout=DEFAULT_TIMEOUT, allow_redirects=True, stream=True)
            resp.close()
        return resp.status_code

    return head


# Audio-lane-owned fields that a shared/coalesced artifact (GH#421's audio_artifact_cache) can
# leave inconsistent across two source-key stores of one uid (issue #850). Deliberately excludes
# ``attempts``/``last_attempt``/``error``/``error_spec_hash`` (per-source materialize backoff
# state, not a property of the shared artifact) and ``rebuild`` (a per-source repair nonce).
_CROSS_SOURCE_AUDIO_FIELDS = ("key", "url", "spec_hash", "bytes", "encode_time", "duration_served")

# Planning-lane fields (records.PLANNING_FIELDS, minus ``sources``) that should converge to one
# canonical copy alongside the audio fields above (issue #854). TimelineStage/ChaptersStage plan
# once per source-key store and never recompute ("chapters don't change once set"), so two stores
# sharing one physical uid can derive genuinely different chapters/timeline independently, with
# nothing to notice — this is also what produces #850-style audio_spec_hash divergence in the
# first place, since the spec hash is derived from these same fields.
_CROSS_SOURCE_PLANNING_FIELDS = ("source_chapters", "chapters", "chapters_basis", "timeline")


def _cross_source_media_identity(record: dict) -> tuple[str, ...]:
    """Upstream media a record's audio is encoded from: its source refs, else its video URL.

    ``audio_spec_hash`` hashes these refs, so two copies with different upstream media can never
    share an audio spec. Empty when the record names no media (no comparison is possible).
    """
    refs = tuple(
        str(source.get("ref"))
        for source in record.get("sources") or []
        if isinstance(source, dict) and source.get("ref")
    )
    if refs:
        return refs
    video_url = record.get("video_url")
    return (str(video_url),) if video_url else ()


def reconcile_cross_source_audio(
    records_by_source: dict[str, dict],
    entity_of_source: dict[str, str | None],
    status_by_source_uid: dict[tuple[str, str], str],
    *,
    mutate: bool,
) -> tuple[list[Finding], set[str]]:
    """Detect (and, when ``mutate``, correct) a uid whose audio-lane-owned or planning-lane-owned
    fields disagree across two or more source-key stores that share one ``city_entity``
    (issues #850 and #854).

    A combined feed and its per-board siblings are meant to share one record store
    (``source_key()`` deliberately ignores ``body``), but a combined feed's ``feed_urls`` can
    still legitimately or accidentally differ from its siblings', landing the same uid in two
    separate ``sources/<key>/episodes.json`` files. ``AudioArtifactCache.canonical_source``
    (GH#421) only synchronizes the audio-key *namespace* at the moment both sources need a
    fresh encode/credit in the very same run; it does not durably reconcile the two stores on
    every later run, so once each store looks internally consistent on its own, they can drift
    apart forever with nothing to notice. The same gap applies one layer upstream to
    ``chapters``/``chapters_basis``/``timeline`` (issue #854): each store's ``TimelineStage``/
    ``ChaptersStage`` plans once and never recomputes, so two stores can independently derive
    different chapters/timeline for what is the same physical meeting, which is what actually
    produces a different ``audio_spec_hash`` (and thus a different independently-encoded
    ``audio_key``) on each side in the first place.

    Canonical selection, per a uid's present-in sources: prefer whichever source this run's
    live probe classified ``"ok"`` (ground truth for what's actually served); if none or more
    than one source qualifies, fall back to the source with the newest ``audio_encode_time``;
    if that is also tied or unavailable, leave the uid unresolved (a finding is still emitted,
    no record is mutated) rather than guess.

    Returns ``(findings, touched_source_keys)`` — ``touched_source_keys`` is empty unless
    ``mutate`` is set, letting the caller persist only the sources actually corrected.
    """
    findings: list[Finding] = []
    touched: set[str] = set()

    by_entity: dict[str, list[str]] = {}
    for src_key, entity in entity_of_source.items():
        if not entity:
            continue
        by_entity.setdefault(entity, []).append(src_key)

    for entity, src_keys in by_entity.items():
        if len(src_keys) < 2:
            continue
        uid_sources: dict[str, list[str]] = {}
        for src_key in src_keys:
            for uid, record in records_by_source.get(src_key, {}).items():
                # City-wide aggregate feeds retain a complete observation archive, but mark
                # rows already represented by a dedicated feed as suppressed.  Those rows are
                # deliberately stale snapshots of the canonical record, not independent
                # source-key peers: comparing them here produces a false cross-source
                # divergence every time the canonical record subsequently changes.
                if (record.get("integrity") or {}).get("aggregate_suppressed"):
                    continue
                uid_sources.setdefault(uid, []).append(src_key)

        for uid, all_present in uid_sources.items():
            if len(all_present) < 2:
                continue
            # Distinct upstream recordings (#2780): a joint meeting posted once per body's
            # provider view lands the same uid in each body's store with different media refs.
            # Their audio specs differ by construction, and copying one side's audio onto the
            # other would be re-encoded away by that side's own AudioStage, so copies are only
            # compared with copies of the same recording. A copy naming no media cannot be
            # placed, so then the whole set is compared as before.
            media_of = {
                sk: _cross_source_media_identity(records_by_source[sk][uid]) for sk in all_present
            }
            if () in media_of.values():
                groups = [all_present]
            else:
                by_media: dict[tuple[str, ...], list[str]] = {}
                for sk in all_present:
                    by_media.setdefault(media_of[sk], []).append(sk)
                groups = [group for group in by_media.values() if len(group) >= 2]
            for present_in in groups:
                audio_copies = {
                    sk: (records_by_source[sk][uid].get("audio") or {}) for sk in present_in
                }
                integrity_copies = {
                    sk: records_by_source[sk][uid].get("integrity") for sk in present_in
                }
                signatures = [
                    (
                        tuple(audio_copies[sk].get(f) for f in _CROSS_SOURCE_AUDIO_FIELDS),
                        integrity_copies[sk],
                        tuple(
                            records_by_source[sk][uid].get(f) for f in _CROSS_SOURCE_PLANNING_FIELDS
                        ),
                    )
                    for sk in present_in
                ]
                # Plain equality, not a set: integrity_copies/chapters/timeline values are
                # dicts/lists (unhashable).
                if all(sig == signatures[0] for sig in signatures):
                    continue  # already converged
                ok_sources = [
                    sk for sk in present_in if status_by_source_uid.get((sk, uid)) == "ok"
                ]
                canonical: str | None = ok_sources[0] if len(ok_sources) == 1 else None
                if canonical is None:
                    candidates = ok_sources if ok_sources else present_in
                    dated = sorted(
                        (audio_copies[sk].get("encode_time"), sk)
                        for sk in candidates
                        if audio_copies[sk].get("encode_time")
                    )
                    if dated:
                        newest_time = dated[-1][0]
                        newest = [sk for t, sk in dated if t == newest_time]
                        if len(newest) == 1:
                            canonical = newest[0]

                slugs = ", ".join(sorted(present_in))
                if canonical is None:
                    findings.append(
                        Finding(
                            entity,
                            "cross-source-audio-divergence",
                            WARN,
                            f"{uid}: audio and/or planning fields disagree across sources sharing "
                            f"city_entity {entity!r} ({slugs}) and no live-probe/encode-time "
                            "tiebreak resolved a canonical copy; left unresolved.",
                        )
                    )
                    continue

                findings.append(
                    Finding(
                        entity,
                        "cross-source-audio-divergence",
                        WARN if mutate else ERROR,
                        f"{uid}: audio and/or planning fields disagree across sources sharing "
                        f"city_entity {entity!r} ({slugs}); canonical source is {canonical!r}"
                        + ("" if mutate else " (dry run: rerun with repair persistence to fix)"),
                    )
                )
                if not mutate:
                    continue

                canonical_audio = audio_copies[canonical]
                canonical_integrity = integrity_copies[canonical]
                canonical_rec = records_by_source[canonical][uid]
                for sk in present_in:
                    if sk == canonical:
                        continue
                    rec = records_by_source[sk][uid]
                    new_audio = dict(rec.get("audio") or {})
                    for f in _CROSS_SOURCE_AUDIO_FIELDS:
                        new_audio[f] = canonical_audio.get(f)
                    # A credited-from-canonical follower's own materialize backoff/error history no
                    # longer applies to the object it now points at (mirrors media._apply_artifact's
                    # reset semantics for the same "adopt a shared artifact" situation).
                    new_audio["attempts"] = 0
                    new_audio["last_attempt"] = None
                    new_audio["error"] = None
                    new_audio["error_spec_hash"] = None
                    records_by_source[sk][uid] = {
                        **rec,
                        "audio": new_audio,
                        "integrity": canonical_integrity,
                        **{f: canonical_rec.get(f) for f in _CROSS_SOURCE_PLANNING_FIELDS},
                    }
                    touched.add(sk)

    return findings, touched


def _published_episodes(
    records_by_source: Mapping[str, dict], cities_by_source: Mapping[str, list[City]]
) -> Iterator[tuple[str, City, list[Episode]]]:
    """Per polled feed, the episodes its RSS publishes: body-filtered, newest ``max_episodes``."""
    from citypods.records import record_to_episode

    for key, records in records_by_source.items():
        cities = [c for c in cities_by_source[key] if c.lifecycle.polls_provider()]
        if not cities or not records:
            continue
        episodes = []
        for uid, record in records.items():
            if (record.get("integrity") or {}).get("aggregate_suppressed"):
                continue
            episode = record_to_episode(record)
            episode.uid = uid
            episodes.append(episode)
        episodes.sort(key=lambda e: e.published, reverse=True)
        for city in cities:
            selected = filter_by_body(
                episodes, source_body_filter(city.source), source_body_inclusions(city.source)
            )
            yield key, city, selected[: city.max_episodes]


def _check_dead_enclosures(
    records_by_source: Mapping[str, dict],
    cities_by_source: Mapping[str, list[City]],
    storage: object | None,
    *,
    budget: int,
    newest: bool,
    persist: bool,
    now: datetime,
    embedded_chapters: bool = False,
) -> list[Finding] | None:
    """One ``dead-enclosure`` finding per source with confirmed failures, or ``None`` if the
    probe state could not be read."""
    from citypods import enclosure_rotation as rotation

    state = rotation.load_state(storage)
    if state is None:
        print("enclosure rotation: skipped, probe state unavailable")
        return None
    published: dict[tuple[str, str], Episode] = {}
    extra: list[str] = []
    for key, _city, episodes in _published_episodes(records_by_source, cities_by_source):
        published.update({(key, e.uid): e for e in episodes})
        if newest:
            urls = (rotation.served_url(e, embedded_chapters=embedded_chapters) for e in episodes)
            extra.extend(itertools.islice((url for url in urls if url), 3))
    served = rotation.served_enclosures(
        ((key, e) for (key, _), e in published.items()), embedded_chapters=embedded_chapters
    )
    # A source whose feeds are all retired is audited too, so its old entries are dropped. One
    # with no restored records is not: that says nothing about what it serves.
    audited = {key for key, records in records_by_source.items() if records}
    state, probes = rotation.run_rotation(
        served,
        state,
        _net_head(),
        audited_sources=audited,
        budget=budget,
        now=now,
        extra=extra,
    )
    if persist:
        rotation.save_state(storage, state)
    print(
        f"enclosure rotation: {probes} probe(s) of {len(served)} served link(s), "
        f"{len(state['failing'])} remembered as failing"
    )
    findings = [
        Finding(
            min((c.slug for c in cities_by_source[key]), key=lambda s: (len(s), s)),
            "dead-enclosure",
            ERROR,
            rotation.describe_failures(rows),
        )
        for key, rows in rotation.confirmed_failures(state).items()
        # A source whose records did not restore keeps reporting what it last confirmed.
        if any(c.lifecycle.polls_provider() for c in cities_by_source.get(key, []))
    ]
    # Failures still awaiting their second run are not a clean result: an open issue must not
    # close on them, for instance after the stored state was lost.
    if state["failing"] and not findings:
        return None
    return findings


# Providers whose listing fetch ignores the per-feed body selectors, so feeds that differ only by
# them download the same pages.
_SHARED_LISTING_PROVIDERS = frozenset({"granicus", "swagit"})
_BODY_SELECTOR_KEYS = frozenset({"body", "body_any", "body_exact", "body_includes"})


class _SharedListing:
    """A provider that downloads each shared listing once per audit run.

    The audit walks feeds, and one city can have 70 on the same listing: fetching it per feed was
    most of a 90-minute run. Callers get their own copies, and a failed fetch is not remembered, so
    one bad response does not make every feed on the listing unreachable.
    """

    def __init__(self, provider, name: str, cache: dict) -> None:
        self._provider = provider
        self._name = name
        self._cache = cache

    def __getattr__(self, attr: str):
        return getattr(self._provider, attr)

    def fetch_episodes(self, source: dict) -> list:
        listing = {k: v for k, v in source.items() if k not in _BODY_SELECTOR_KEYS}
        key = (self._name, json.dumps(listing, sort_keys=True, default=str))
        if key not in self._cache:
            self._cache[key] = self._provider.fetch_episodes(source)
        return copy.deepcopy(self._cache[key])


def shared_listing(provider, name: str, cache: dict):
    """``provider``, downloading each listing once per ``cache`` where feeds can share one."""
    return _SharedListing(provider, name, cache) if name in _SHARED_LISTING_PROVIDERS else provider


def audit_all(
    cities: list[City],
    *,
    site_config: dict,
    output_dir: str | Path = "docs",
    check_enclosures_net: bool = False,
    check_meetings_urls_net: bool = False,
    now: datetime | None = None,
    timeline_diagnostics: list[dict] | None = None,
    persist_timeline_integrity: bool = False,
    timeline_repair_min_delta: float | None = None,
    timeline_repair_cohort: str | None = None,
    timeline_finding_min_delta: float = 1.0,
    unexpected_evidence: list[UnexpectedBodyEvidence] | None = None,
    unexpected_evidence_only: bool = False,
    body_coverage_evidence: list[dict] | None = None,
    body_coverage_only: bool = False,
    embedded_storage: object | None = None,
    enclosure_budget: int = 0,
    persist_enclosure_state: bool = False,
    skipped_checks: set[str] | None = None,
) -> list[Finding]:
    """Run every check across all cities. One fetch per city; ``view_counts`` and the
    per-source record store are gathered so the provider-specific checks apply.

    Passing ``unexpected_evidence`` collects the per-source rows behind each ``unexpected-body``
    finding for automated remediation, without a second provider fetch.

    ``enclosure_budget`` probes that many served links (:mod:`citypods.enclosure_rotation`);
    ``check_enclosures_net`` also probes each feed's newest three. When neither ran, or the probe
    state could not be read, ``dead-enclosure`` is added to ``skipped_checks`` so the caller does
    not read the missing findings as "no dead links"."""
    import tempfile

    from citypods.media import _probe_audio_duration_details, _probe_audio_duration_header
    from citypods.providers import get_provider
    from citypods.records import load_records, save_records, source_key
    from citypods.state import resolve_state_dir
    from citypods.storage import make_storage

    now = now or datetime.now(UTC)
    state_dir = resolve_state_dir(site_config, Path(output_dir))
    defaults = site_config.get("defaults", {})
    min_meetings = int(defaults.get("min_meetings_per_body", 3))
    max_kbps = int(defaults.get("audio_max_kbps", 96))
    dead_threshold = int(defaults.get("dead_audio_alert_threshold", DEAD_AUDIO_ALERT_THRESHOLD))
    run_history = [] if body_coverage_only else _load_run_history(state_dir)
    timeline_storage = None
    if not body_coverage_only and not unexpected_evidence_only:
        if timeline_diagnostics is not None:
            try:
                timeline_storage = make_storage(
                    site_config, site_config.get("base_url", ""), output_dir
                )
                if embedded_storage is None:
                    embedded_storage = timeline_storage
            except Exception as exc:  # noqa: BLE001 - diagnostics must not take down the audit
                print(f"timeline diagnostics: storage unavailable ({exc})")
        elif embedded_storage is None:
            try:
                embedded_storage = make_storage(
                    site_config, site_config.get("base_url", ""), output_dir
                )
            except Exception:  # noqa: BLE001 - offline runs still verify plan/JSON/TOC sync
                embedded_storage = None

    def _probe_timeline_audio_full(ep: Episode) -> AudioDurationProbe | None:
        """Full-download probe: ground truth, and the only path when the header-only probe
        can't be used. Also invoked by ``check_timeline_integrity`` to reconcile against the
        header-only probe for episodes it already flagged as non-"ok"."""
        if timeline_storage is None:
            return AudioDurationProbe(probe_error="storage-unavailable")
        if not ep.audio_key:
            return AudioDurationProbe(probe_error="missing-audio-key")
        if not hasattr(timeline_storage, "get_file"):
            return AudioDurationProbe(probe_error="storage-read-unsupported")
        with tempfile.TemporaryDirectory() as t:
            dest = Path(t) / "audio.m4a"
            try:
                if not timeline_storage.get_file(ep.audio_key, dest):
                    return AudioDurationProbe(probe_error="download-failed")
                return _probe_audio_duration_details(dest)
            except Exception:  # noqa: BLE001 - one bad object becomes inconclusive diagnostics
                return AudioDurationProbe(probe_error="download-exception")

    def _probe_timeline_audio_header(ep: Episode) -> AudioDurationProbe | None:
        """Cheap default probe: range-read just the MP4 header (ftyp+moov) instead of
        downloading the whole hosted file — see ``media._probe_audio_duration_header``.
        Returns ``None`` (not an error probe) whenever that isn't possible — missing
        storage/key, a backend without ``get_range``, or the box walk giving up — so
        ``check_timeline_integrity``'s reconciliation step falls back to
        ``_probe_timeline_audio_full`` for that one episode instead of reporting a false
        result."""
        if timeline_storage is None or not ep.audio_key:
            return None
        if not hasattr(timeline_storage, "get_range"):
            return None

        def _get_range(start: int, end: int) -> bytes | None:
            try:
                return timeline_storage.get_range(ep.audio_key, start, end)
            except Exception:  # noqa: BLE001 - a read hiccup just falls back to full download
                return None

        try:
            return _probe_audio_duration_header(_get_range)
        except Exception:  # noqa: BLE001 - the fast path must never take down the audit
            return None

    findings: list[Finding] = []
    # A representative slug per source labels the audio-failure examples. Retired sources are not
    # polled and are left out of the tally (issue #120).
    slug_by_source: dict[str, str] = {}
    media_too_large_sources: set[str] = set()
    view_cap_contexts: dict[str, tuple[str, str]] = {}
    # issue #850: cross-source audio-field reconciliation needs every source's final records
    # dict, which city_entity groups them, and (when diagnostics ran) each source's per-uid
    # live-probe verdict as the canonical-copy tiebreak.
    records_by_source: dict[str, dict] = {}
    entity_of_source: dict[str, str | None] = {}
    status_by_source_uid: dict[tuple[str, str], str] = {}
    cities_by_source: dict[str, list[City]] = {}
    for city in cities:
        cities_by_source.setdefault(source_key(city), []).append(city)
    unexpected_checked_sources: set[str] = set()
    stale_notes: dict[str, str] = {}
    dispositions = load_dispositions()
    listings: dict = {}
    started = time.monotonic()
    for city in cities:
        city_started = time.monotonic()
        src_key = source_key(city)
        if (
            unexpected_evidence_only or body_coverage_only
        ) and src_key in unexpected_checked_sources:
            continue
        # One parsed copy per source: feeds share these files, which run to hundreds of MB, and
        # re-parsing one for every feed was most of the audit's run time.
        records = records_by_source.get(src_key)
        if records is None:
            records = load_records(state_dir, src_key)
        entity_of_source[src_key] = city.city_entity
        records_by_source[src_key] = records
        if body_coverage_only:
            unexpected_checked_sources.add(src_key)
            related = cities_by_source[src_key]
            active = next((feed for feed in related if feed.lifecycle.polls_provider()), None)
            if active is None:
                if body_coverage_evidence is not None:
                    body_coverage_evidence.append(
                        _body_coverage_source(
                            city,
                            [],
                            records,
                            related,
                            ("retired-source-not-fetched",),
                        )
                    )
            else:
                audit_city(
                    active,
                    provider=get_provider(active.provider),
                    now=now,
                    records=records,
                    related_cities=related,
                    body_coverage_evidence=body_coverage_evidence,
                    body_coverage_only=True,
                )
            continue
        if not city.lifecycle.polls_provider():
            # Retired is archive-preserving and non-polling. Do not instantiate/call its
            # provider or turn historical backlog state into a fresh operational finding.
            continue

        provider = get_provider(city.provider)
        provider = shared_listing(provider, city.provider, listings)
        view_cap_contexts[city.slug] = (city.provider, city.city_entity or city.slug)

        view_counts = None
        if not unexpected_evidence_only and hasattr(provider, "fetch_view_counts"):
            try:
                view_counts = provider.fetch_view_counts(city.source)
            except ProviderError:
                view_counts = None  # an unreachable source is caught by audit_city's fetch
        slug_by_source.setdefault(src_key, city.slug)
        # Per-body feeds share one record store (issue #120's dedup shape); only scan a given
        # source once so a shared media-too-large rejection doesn't file once per body.
        if src_key not in media_too_large_sources:
            media_too_large_sources.add(src_key)
            findings.extend(check_media_too_large(city.slug, records))
            if refused := check_publisher_refused(city.slug, records):
                findings.append(refused)
        _diag_before = len(timeline_diagnostics) if timeline_diagnostics is not None else 0
        city_findings = audit_city(
            city,
            provider=provider,
            now=now,
            min_meetings=min_meetings,
            records=records,
            view_counts=view_counts,
            run_history=run_history,
            probe_timeline_audio=(
                _probe_timeline_audio_header if timeline_diagnostics is not None else None
            ),
            probe_timeline_audio_full=(
                _probe_timeline_audio_full if timeline_diagnostics is not None else None
            ),
            timeline_diagnostics=timeline_diagnostics,
            mutate_timeline_integrity=persist_timeline_integrity,
            max_kbps=max_kbps,
            timeline_repair_min_delta=timeline_repair_min_delta,
            timeline_repair_cohort=timeline_repair_cohort,
            timeline_finding_min_delta=timeline_finding_min_delta,
            related_cities=(
                cities_by_source[src_key] if src_key not in unexpected_checked_sources else None
            ),
            unexpected_evidence=unexpected_evidence,
            unexpected_evidence_only=unexpected_evidence_only,
            body_coverage_evidence=(
                body_coverage_evidence if src_key not in unexpected_checked_sources else None
            ),
            embedded_storage=embedded_storage,
            stale_notes=stale_notes,
            dispositions=dispositions,
        )
        findings.extend(city_findings)
        if unexpected_evidence_only or body_coverage_evidence is not None:
            unexpected_checked_sources.add(src_key)
        elif src_key not in unexpected_checked_sources and not any(
            finding.check == "unreachable" for finding in city_findings
        ):
            unexpected_checked_sources.add(src_key)
        if timeline_diagnostics is not None:
            for diag in timeline_diagnostics[_diag_before:]:
                status_by_source_uid[(src_key, diag["uid"])] = diag["check"]
        if persist_timeline_integrity and records:
            save_records(state_dir, src_key, records)
        # Last write for a src_key wins: multiple cities sharing one source_key each load+save
        # it independently in this same sequential loop, so the last one reflects every prior
        # sibling's self-heal by the time we get here.
        records_by_source[src_key] = records
        if (elapsed := time.monotonic() - city_started) >= _SLOW_FEED_SECONDS:
            print(f"audit timing: {city.slug} took {elapsed:.0f}s", flush=True)

    if stale_notes:
        findings = [
            replace(f, message=f.message + stale_notes[f.slug])
            if f.check == "stale" and f.slug in stale_notes
            else f
            for f in findings
        ]
    if unexpected_evidence_only or body_coverage_only:
        return findings

    # Membership sources are configured per city entity, and a sibling feed may override them:
    # fetch every distinct source once and attribute the finding to one feed slug per entity.
    membership_slugs: dict[str, str] = {}
    membership_sources: dict[str, list[tuple[str, dict]]] = {}
    for city in cities:
        if not city.lifecycle.polls_provider():
            continue
        sources = configured_membership_sources(city)
        if not sources:
            continue
        entity = city.city_entity or city.slug
        existing_slug = membership_slugs.get(entity)
        if existing_slug is None or (len(city.slug), city.slug) < (
            len(existing_slug),
            existing_slug,
        ):
            membership_slugs[entity] = city.slug
        entity_sources = membership_sources.setdefault(entity, [])
        for provider_name, source in sources:
            if any(
                previous_provider == provider_name and previous_source == source
                for previous_provider, previous_source in entity_sources
            ):
                continue
            entity_sources.append((provider_name, source))
    listed_by_entity: dict[str, list[MembershipRecord]] = {}
    for entity, slug in sorted(membership_slugs.items()):
        outcomes = fetch_membership_source_outcomes(membership_sources[entity])
        finding = check_membership_sources(slug, outcomes)
        if finding:
            findings.append(finding)
        else:  # a partial list would report every member of the missing part
            listed_by_entity[entity] = [row for outcome in outcomes for row in outcome.rows]
    for city in cities:
        if not city.lifecycle.polls_provider():
            continue
        listed = listed_by_entity.get(city.city_entity or city.slug)
        records = records_by_source.get(source_key(city))
        if not listed or not records:
            continue
        finding = check_roster_mismatch(
            city.slug,
            records,
            listed,
            body=source_body_filter(city.source),
            history=load_membership(state_dir, city.city_entity or city.slug).claims,
            now=now,
        )
        if finding:
            findings.append(finding)

    print(f"audit timing: feed checks {time.monotonic() - started:.0f}s", flush=True)
    started = time.monotonic()
    cross_findings, cross_touched = reconcile_cross_source_audio(
        records_by_source,
        entity_of_source,
        status_by_source_uid,
        mutate=persist_timeline_integrity,
    )
    findings.extend(cross_findings)
    for touched_key in cross_touched:
        save_records(state_dir, touched_key, records_by_source[touched_key])

    findings = aggregate_view_cap_findings(findings, view_cap_contexts)

    enclosure_findings = None
    if enclosure_budget > 0 or check_enclosures_net:
        enclosure_findings = _check_dead_enclosures(
            records_by_source,
            cities_by_source,
            embedded_storage,
            budget=enclosure_budget,
            newest=check_enclosures_net,
            persist=persist_enclosure_state,
            now=now,
            embedded_chapters=bool(site_config.get("embedded_chapter_overlays_enabled", False)),
        )
    if enclosure_findings is None:
        if skipped_checks is not None:
            skipped_checks.add("dead-enclosure")
    else:
        findings.extend(enclosure_findings)

    # Tallied over unique recordings: per-body feeds share a store, and two stores of one city
    # can hold the same recording.
    counted = unique_audio_records({key: records_by_source[key] for key in slug_by_source})
    failures_by_source = {key: count_audio_failures(records) for key, records in counted.items()}
    settled_by_source = {k: count_settled_deferred(r, now) for k, r in counted.items()}
    deferred_total = sum(d for d, _ in failures_by_source.values())
    dead_total = sum(d for _, d in failures_by_source.values())
    dead = check_dead_audio_aggregate(deferred_total, dead_total, threshold=dead_threshold)
    if dead:
        findings.append(dead)
    # Settled episodes are reported on their own and are not open backlog.
    open_by_source = {
        key: sum(audio_failure_is_backlog(rec, now) for rec in records.values())
        for key, records in counted.items()
    }
    deferred_examples = [(slug_by_source[k], n) for k, n in open_by_source.items() if n > 0]
    deferred_stuck = sum(
        count_stuck_deferred(
            {uid: rec for uid, rec in r.items() if not audio_failure_settled(rec, now)}
        )
        for r in counted.values()
    )
    deferred = check_deferred_audio_aggregate(
        sum(open_by_source.values()),
        examples=deferred_examples,
        stuck=deferred_stuck,
        stalled=sum(audio_retry_stalled(rec, now) for r in counted.values() for rec in r.values()),
        codes=sum((count_audio_failure_codes(r, now) for r in counted.values()), Counter()),
        links=open_audio_examples(counted, now),
        breakdown=open_audio_breakdown(counted, slug_by_source, now),
    )
    if deferred:
        findings.append(deferred)
    settled_audio = check_settled_audio(
        [(slug_by_source[k], n) for k, n in settled_by_source.items() if n]
    )
    if settled_audio:
        findings.append(settled_audio)

    print(f"audit timing: cross-source and enclosure checks {time.monotonic() - started:.0f}s")
    findings.extend(check_provider_error_rates(run_history))

    # meetings_url health — one probe per unique URL, attributed to the shortest slug so
    # cities with many boards (e.g. Dallas's 38 feeds) don't produce 38 identical issues.
    if check_meetings_urls_net:
        probe = _net_probe()
        seen_urls: dict[str, str] = {}  # url → representative slug (shortest)
        for city in cities:
            if not city.lifecycle.polls_provider():
                continue
            url = city.meetings_url or city.city_website
            if not url:
                continue
            existing = seen_urls.get(url)
            if existing is None or len(city.slug) < len(existing):
                seen_urls[url] = city.slug
        for url, slug in seen_urls.items():
            finding = check_meetings_url(slug, url, probe)
            if finding:
                findings.append(finding)

    return findings
