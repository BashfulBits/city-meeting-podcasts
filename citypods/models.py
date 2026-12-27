"""Normalized data models shared across providers and the rest of the pipeline.

Downstream code (feed building, site rendering, artwork, audio extraction) depends
only on these models and never on a concrete provider's wire format.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Literal

from citypods.timeline import SourceMedia, Timeline

if TYPE_CHECKING:
    from citypods.availability import MediaAvailability

# Single source of truth for the body-aware tiered retention policy (review/39). config.py,
# run.py, and report.py all import these rather than re-declaring the same three integers.
DEFAULT_MAX_EPISODES = 500
DEFAULT_FULL_ARTIFACT_EPISODES = 2000
DEFAULT_METADATA_RETENTION_EPISODES = 10000


@dataclass(frozen=True)
class FeedLifecycle:
    """Operator-reviewed polling/staleness policy for one public feed.

    Omitted config is represented by the default ``active`` instance.  Date-shape validation
    belongs at config load; these helpers centralize the runtime policy so polling and audits
    cannot drift into subtly different interpretations of an expired pause.
    """

    status: Literal["active", "paused", "dormant", "retired"] = "active"
    recheck_after: date | None = None
    reason: str = ""
    evidence_url: str | None = None

    def polls_provider(self) -> bool:
        return self.status != "retired"

    def checks_staleness(self, on: date) -> bool:
        if self.status == "active":
            return True
        if self.status == "paused":
            return self.recheck_after is not None and on >= self.recheck_after
        return False


@dataclass(frozen=True)
class ChangeToken:
    """An opaque marker a provider can compare to decide if a city changed.

    For feed-based providers this is the HTTP ETag / Last-Modified. Scraper-based
    providers may use a content hash. Equality is all the caller relies on.
    """

    etag: str | None = None
    last_modified: str | None = None
    content_hash: str | None = None

    def is_empty(self) -> bool:
        return not (self.etag or self.last_modified or self.content_hash)


@dataclass
class Episode:
    """A single meeting recording, normalized across providers.

    ``media_kind`` describes ``video_url``:
      - ``"direct"``: a progressive MP4 usable as a podcast enclosure as-is (Granicus).
      - ``"hls"``: a (typically tokenized, expiring) HLS manifest that CANNOT be an
        enclosure; it must be materialized to a hosted M4A by the media pipeline, which
        then sets ``hosted_audio_url`` (CivicPlus / CivicMedia).
    """

    guid: str  # provider-native id (volatile across provider migrations)
    title: str
    published: datetime
    video_url: str
    description: str = ""
    audio_url: str | None = None  # falls back to video_url (audio/mp4) when None
    # Legacy source-duration scalar; canonical = source_duration_seconds.
    duration: int | None = None  # seconds
    source_duration_seconds: float | None = None
    served_duration_seconds: float | None = None
    media_kind: Literal["direct", "hls"] = "direct"
    hosted_audio_url: str | None = None  # set by the materialization pipeline
    body: str | None = None  # committee/meeting body, e.g. "City Council" (for per-body feeds)
    # --- stable identity + persisted derived artifacts (the EpisodeRecord, see records.py) ---
    # uid is a provider-independent identity (author+body+date) used as the RSS <guid> so that
    # provider migrations (Granicus<->Swagit) don't re-download a subscriber's back catalog.
    uid: str | None = None
    # Content-addressed audio: the key embeds the audio_spec_hash, so the object/URL changes
    # only when the audio *bytes* would change (codec/bitrate/chapters), enabling cache-bust,
    # rollback, and orphan detection. audio_spec_hash records the recipe the file was made with.
    audio_key: str | None = None
    audio_spec_hash: str | None = None
    # Storage verification for the immutable audio pointer.  The marker is intentionally a
    # record-compatible dict so older records can be upgraded lazily and future storage backends
    # can add an epoch without changing the Episode constructor again.
    audio_verification: dict = field(default_factory=dict)
    # Enrichment artifacts populated by later stages (transcript/summary/chapters/links).
    links: dict = field(default_factory=dict)  # {"agenda": url, "canonical_video": url, ...}
    # Document enrichment sidecars. URLs are the effective source links (provider links remain
    # canonical; agenda-derived minutes links carry provenance in ``links``).
    agenda_text_url: str | None = None
    agenda_text_attempts: int = 0
    agenda_text_last_attempt: str | None = None
    # Bounded, explainable quality decision for the agenda text artifact.  The text itself stays
    # in the content-addressed sidecar; this small envelope lets chapter extraction and the
    # feed-health audit distinguish trustworthy agenda text from notices/placeholders without
    # rereading the document.
    agenda_text_quality: dict = field(default_factory=dict)
    agenda_backup_url: str | None = None
    agenda_backup_attempts: int = 0
    agenda_backup_last_attempt: str | None = None
    minutes_text_url: str | None = None
    minutes_text_attempts: int = 0
    minutes_text_last_attempt: str | None = None
    # Minutes URL that answered HTTP 404/410 repeatedly: a permanent miss, not an outage. While the
    # episode still points at this URL the stage stops retrying; a changed URL retries immediately.
    minutes_text_dead_url: str | None = None
    # {"url": ..., "count": n}: consecutive 404/410 answers for that URL only (timeouts, OCR retries
    # and storage failures never count toward declaring a link dead).
    minutes_text_miss: dict = field(default_factory=dict)
    minutes_votes_url: str | None = None
    minutes_roster_url: str | None = None
    minutes_votes: list[dict] = field(default_factory=list)
    minutes_roster: list[dict] = field(default_factory=list)
    # How the last roster parse went, so the daily audit can tell three cases apart that all look
    # like an empty `minutes_roster` downstream: minutes not published yet (None), parsed cleanly
    # ("parsed"), minutes present but nothing name-shaped found ("empty"), and parsed names that
    # share nobody with this body's own prior meetings ("disjoint" -- a parse that succeeded on
    # the wrong text). Only the last two are defects. An archived old-version roster that could
    # not be re-parsed from stored minutes text is recorded as "unverified@<version>" and
    # skipped by the audit. See review/31 §B.3b.
    minutes_roster_status: str | None = None
    # Source-time provider chapter markers retained durably so a later timeline change can
    # reproject them onto a new served clock. Empty for synthetic served-only planners like concat.
    source_chapters: list = field(default_factory=list)
    chapters: list = field(default_factory=list)  # [{"start": secs, "title": str}, ...]
    # Generated agenda chapters are additive and provenance-bearing.  They are intentionally
    # separate from ``source_chapters``/``chapters`` so provider markers remain canonical and
    # audio materialization cannot accidentally consume an unreviewed LLM result.
    generated_agenda_candidates: dict = field(default_factory=dict)
    generated_chapters: list[dict] = field(default_factory=list)
    generated_chapters_spec_hash: str | None = None
    reference_chapter_overlays: dict[str, str] = field(default_factory=dict)
    # review/62 (GH#2859): agenda-grounded titles for provider chapters, with provenance, keyed by
    # ``tags.chapter_id``. Display text only: provider chapters stay canonical, and audio never
    # embeds these. Its own block, written only by the chapter-titles lane (see
    # ``citypods.provider_chapter_titles``).
    provider_chapter_titles: dict = field(default_factory=dict)
    summary: str = ""
    # R6 moment candidates are additive and remain separate from the provider/legacy summary.
    moment_summary_candidates: list[dict] = field(default_factory=list)
    # GH#3272: the whole-meeting summary the moments call already writes. {text, provider_model,
    # prompt_version, pipeline_version, source: "single-call" | "split-merge", recipe_hash}. Stored
    # as-is (no trimming); empty if none was returned. Not wired to ``summary`` (RSS, search).
    moment_episode_summary: dict = field(default_factory=dict)
    moment_pullquote_candidates: list[dict] = field(default_factory=list)
    moment_decision_candidates: list[dict] = field(default_factory=list)
    # review/64 (GH#2250): verified AI-extracted resource links, ≤8 render-ready rows, plus the
    # recipe hash and content-addressed ledger sidecar they came from. Own block ("resources");
    # never merged into ``links``/official links. Empty (and omitted from the record) while the
    # flag is off.
    resource_links_verified: list[dict] = field(default_factory=list)
    resources_recipe_hash: str | None = None
    resources_sidecar_key: str | None = None
    # review/53: the judge stack's own artifact block, owned only by the `judge` lane. Keyed by the
    # judged subject's id ({"subjects": {id: {"judgments": [...], "pending": [...]}}}), never
    # written into the tag/moment candidate dicts that other lanes own and rebuild.
    judging: dict = field(default_factory=dict)
    moments_llm_recipe_hash: str | None = None
    moments_llm_call_attempts: list[dict] = field(default_factory=list)
    # The selected admitted quote and rendered social-video artifact are projections of the
    # candidate ledger, not replacements for official episode text.
    moment_video_clip: dict = field(default_factory=dict)
    # review/61: static presentation slides detected in the meeting video, stored in source time
    # ({"status", "recipe", "detect_fingerprint", "items": [...], ...}). Owned only by the `slides`
    # lane; merged into the chapters JSON at render time and never into the M4A chapter atoms.
    slides: dict = field(default_factory=dict)
    # review/76 §6.2: where this episode's private diarization engine artifact lives
    # ({"key", "sidecar", "spec", "engine", "pipeline_version", "embedding_version", "at"}). Holds
    # storage keys and versions only, never voiceprints; written only by the `diarize-engine`
    # lane (a pull worker) and read by the diarize stage and the work manifest.
    diarization: dict = field(default_factory=dict)
    # Versioned catalog taxonomy output.  ``tags_spec_hash`` prevents an enabled LLM path from
    # repeating the same inference when its inputs and taxonomy have not changed.
    tags: list[dict] = field(default_factory=list)
    # Per-chapter annotations are the source of the chapter-level UI/search detail. ``tags`` is
    # always recomputed as their taxonomy-ordered union plus any episode-scope annotations.
    chapter_tags: list[dict] = field(default_factory=list)
    # Validated LLM tag suggestions, including shadow-only candidates.  This is kept separate
    # from visible tags so calibration policy changes can re-project admission without recalling
    # the model.  Future LLM features should use the generic evaluator state rather than adding
    # feature-specific confidence gates to this model.
    llm_tag_candidates: list[dict] = field(default_factory=list)
    # Durable telemetry for tagger/evaluator calls that produced no candidate or were deferred.
    # Successful candidate calls also copy this metadata onto their candidate rows; this compact
    # attempt ledger closes the provenance gap for empty, pending, oversized, and failed calls.
    tags_llm_call_attempts: list[dict] = field(default_factory=list)
    tags_llm_recipe_hash: str | None = None
    tags_spec_hash: str | None = None
    # Cheap (I/O-free) stand-in for the inputs `tag_recipe_hash` hashes -- content-addressed
    # artifact keys + chapter boundaries instead of the decoded agenda/transcript text they point
    # at. Set only when tagging reaches a terminal state (LLM resolved or disabled) for the current
    # inputs, so TagsStage can skip the storage fetch + full recipe hash on an unchanged episode
    # instead of proving nothing changed by re-reading and re-hashing its text every run.
    tags_input_fingerprint: str | None = None

    # Durable per-stage completion envelope.  Missing entries are lazily inferred from legacy
    # artifact fields by the scheduler; once written, they let unchanged episodes bypass the
    # stage entirely (including legitimate empty/identity results).
    stage_completion: dict[str, dict] = field(default_factory=dict)

    # --- content-addressed transcript artifact (INFRA-8, #149) ---------------------
    # Active podcast transcript artifact.  ASR / provider-aligned served-time transcripts live
    # here and drive <podcast:transcript>.  Provider-supplied source documents are retained
    # separately in ``provider_transcript`` below so ASR/alignment can supersede the podcast
    # tag without losing the city-provided download or its re-alignment/rollback history.
    transcript_key: str | None = None  # storage object key
    transcript_hosted_url: str | None = None  # public CDN URL
    transcript_spec_hash: str | None = None  # invalidation hash (source + version)
    transcript_format: str | None = None  # "vtt" | "srt" | "json" | "txt"
    # Time basis of cue timestamps: "source:s0" (from provider) or "served" (after remap).
    transcript_basis: str = "source:s0"
    # True = timestamps are present and correct against the enclosure; False = untimed
    # (plain text, PDF, or not yet remapped) — rendered as notes-only, never mis-aligned.
    transcript_synced: bool = False
    # Word-level JSON sidecar (H12): clean segment VTT above is served to apps;
    # this holds per-word timings for server-side search / clips / diarization.
    transcript_words_key: str | None = None  # storage object key for the word JSON
    transcript_words_url: str | None = None  # public CDN URL for the word JSON
    # Independent provenance of the feed-facing transcript.  A provider document can supply
    # wording while our aligner supplies timing, so one boolean (``transcript_synced``) is not
    # enough for downstream filtering or H15 routing.
    transcript_text_source: str | None = None  # "provider" | "asr"
    transcript_timing_source: str | None = None  # "provider" | "computed"
    transcript_selection: str | None = None  # "provider-native" | "provider-aligned" | "asr"
    # Deferred full-ASR rendition of a provider-selected episode.  This stays separate from the
    # feed-facing transcript until H15 has comparative evidence to change the quality route.
    transcript_asr_comparison: dict = field(default_factory=dict)
    # ASR pipeline version that produced this transcript (None = provider-supplied or
    # pre-versioning). Drives version-aware re-transcription: an ASR transcript from an
    # older version is re-done; provider transcripts are never invalidated by a bump.
    transcript_pipeline_version: str | None = None
    # Consecutive local-inference timeouts and the ISO8601 timestamp of the latest one. Persisted
    # per episode so a pathological recording backs off across scheduled ASR runs instead of
    # repeatedly consuming the full item timeout. Reset after successful local inference.
    transcript_timeout_attempts: int = 0
    transcript_timeout_last_attempt: str | None = None
    # Consecutive external-ASR outputs without usable timed words and the ISO8601 timestamp of the
    # latest one. Persisted separately from timeout telemetry so malformed/silent output gets its
    # own retry cooldown and does not masquerade as an inference timeout.
    transcript_invalid_words_attempts: int = 0
    transcript_invalid_words_last_attempt: str | None = None
    # Deterministic media-decode failures are quarantined against the current hosted-audio
    # identity so a malformed recording does not consume every ASR run. A changed audio key or
    # URL clears the quarantine naturally on the next admission attempt.
    transcript_media_error: str | None = None
    transcript_media_error_last_attempt: str | None = None
    transcript_media_error_audio_identity: str | None = None
    # City/provider supplied transcript document registry (PR1 schema).  Shape is intentionally
    # record-compatible and implementation-neutral until the follow-up stages consume it:
    # {
    #   "known_good": {url, key, spec_hash, format, basis, synced, confidence, checked_at, ...},
    #   "candidate": {same shape, queued for provider-transcript-align review},
    #   "history": [{prior known_good/candidate entries, newest first}],
    # }
    # The active transcript fields above remain the feed-facing transcript.  This block backs the
    # separate "Original city-provided transcript" download link and prevents ASR/alignment from
    # erasing provider source material.
    provider_transcript: dict = field(default_factory=dict)

    # Speaker/diarization artifact. PT-PR6 starts with provider-transcript-derived speaker turns;
    # later ML diarization writes the same independent block without disturbing transcript text.
    speakers_key: str | None = None
    speakers_url: str | None = None
    speakers_spec_hash: str | None = None
    speakers_format: str | None = None
    speakers_synced: bool = False
    speakers_confidence: float | None = None
    speakers_pipeline_version: str | None = None
    speakers_error: str | None = None
    # Explicit provenance keeps native R7 output distinct from the pre-existing provider-label
    # parser.  Both still share one artifact pointer/schema for render consumers.
    speakers_source: Literal["provider", "native"] | None = None
    # Materialization backoff: when audio re-hosting fails (e.g. a Swagit ``/download`` that
    # redirects to a keyless S3 URL with no usable page media), the count of consecutive failed
    # attempts and the ISO8601 time of the last one are persisted so the media pipeline backs
    # off exponentially instead of re-trying — and burning the run budget — every run. Reset to
    # ``(0, None)`` on a successful host.
    materialize_attempts: int = 0
    materialize_last_attempt: str | None = None
    # Why the last attempt failed, for monitoring (feed-health audit + resource report): a
    # ``citypods.providers.base`` media category (``"deferred"`` = recoverable once a pending
    # feature ships, e.g. multi-segment Swagit concat #122; ``"dead"`` = no usable media) or
    # ``"error"`` for a transient/uncategorized failure. ``None`` once hosted successfully.
    materialize_error: str | None = None
    # Audio spec hash that was attempted when ``materialize_error`` was recorded. This lets targeted
    # repair specs get one fresh attempt without disabling backoff for the same broken recipe.
    materialize_error_spec_hash: str | None = None
    # ``records.AUDIO_HANDLING_REVISION`` when the failure was recorded. A stored failure from an
    # older revision gets one retry without waiting for its backoff.
    materialize_error_revision: str | None = None
    # Evidence for a truncated fetch (issue #3037): the probed output length and the declared
    # source length, in seconds, at the moment the truncation guard fired. Persisted so the
    # stuck-episode triage can tell a short fetch from a too-large declared length. ``None``
    # for every other failure code and for records written before this field existed.
    materialize_error_probed_seconds: float | None = None
    materialize_error_declared_seconds: float | None = None
    materialize_error_detail: str | None = None  # the failure message, redacted and short
    # Byte size of the hosted audio object, captured at put_file time (issue #124). Drives
    # exact per-feed and per-city GB totals in the status dashboard without a storage round-trip.
    # Older records carry ``None`` until re-hosted; the dashboard shows "~estimated" in that case.
    audio_bytes: int | None = None
    # review/62 §13.5 (GH#2859): the chaptered MP3 made from the hosted M4A once the episode's LLM
    # chapter titles are finished (``citypods.embedded_chapters``): key, url, bytes, duration_ms,
    # source_key (the M4A it came from), chapter_set and the stored chapter plan. Empty until then.
    embedded_audio: dict = field(default_factory=dict)

    # --- v2 schema fields (INFRA-2, #143) -----------------------------------------------
    # SourceMedia registry: one entry per source file contributing to this episode's audio.
    # Empty list = single un-registered source (identity path; populated by TimelineStage).
    sources: list[SourceMedia] = field(default_factory=list)
    # Edit Decision List: None means identity (no manipulation). Set by TimelineStage.
    timeline: Timeline | None = None
    # Transient, per-run TimelineStage defer marker. Not persisted; it prevents AudioStage from
    # encoding stale/weak-basis timelines when planning could not safely complete this run.
    timeline_defer_reason: str = ""
    # Basis of ep.chapters: "source:s0" (provider time, before remap) or "served" (after).
    chapters_basis: str = "source:s0"
    # Surgical re-encode nonce (§4): when non-empty it's mixed into audio_spec_hash so only
    # stamped episodes get a new key and re-encode. Empty string = no effect on the hash.
    audio_rebuild: str = ""
    # ISO8601 timestamp recorded at encode time so rebuild-audio --encoded-after/before can
    # select a precise window without touching unaffected episodes. None for pre-v2 records.
    audio_encode_time: str | None = None
    # The *probed* duration in seconds of the actual hosted enclosure (the served/hosted clock,
    # review/20). Differs from the source ``duration`` after trim/concat, and is kept distinct from
    # the EDL/cue clock (``timeline.edl_duration``): a render that disagrees with the EDL must stay
    # visible to the audit rather than being reconciled into this field. None for pre-v2 records;
    # set from the post-encode ffprobe (or a reused artifact's recorded duration) on each success.
    # Legacy served-duration mirror; canonical = served_duration_seconds.
    audio_duration_served: float | None = None

    # Audit-owned repair/diagnostic metadata.  ``integrity.timeline_audio`` is consumed by
    # timeline/audio/transcript stages as targeted rebuild input; other lanes preserve it.
    integrity: dict = field(default_factory=dict)
    # UIDs of pruned duplicates whose work was moved onto this record. A pushed record lacking one
    # the stored record lists was loaded before that prune (records.merge_preserving_foreign).
    absorbed_uids: list[str] = field(default_factory=list)

    # --- durable media-availability projection (H16 PR3, GH#353) -----------------------
    # Versioned verdict on whether this meeting's source media is usable: available / suspected
    # or confirmed empty / missing / invalid / recovered, plus operator overrides. Withheld
    # verdicts keep bad/empty enclosures out of feeds and the media-affecting stages while
    # metadata stages continue (review/12 PR3, review/13). None = never classified (e.g. direct
    # enclosures we don't re-host, or pre-PR3 records). See citypods/availability.py.
    media_availability: MediaAvailability | None = None
    # Feed-local presentation annotation. Never persisted in EpisodeRecord or used for audio.
    publication_note: str | None = None

    def resolved_audio_url(self) -> str:
        return self.audio_url or self.video_url

    def needs_materialization(self) -> bool:
        """True when no playable enclosure exists without re-hosting audio."""
        return self.media_kind == "hls" and not self.hosted_audio_url


@dataclass(frozen=True)
class MembershipRecord:
    """One person's appointment to a public body, normalized across providers.

    Providers return these as best-effort name sources for diarization, metadata and
    transcripts.  Dates describe the appointment term, so a record can be current or
    historical without a separate status flag.  ``person_id`` is the provider's native
    identifier when it has one; it is only meaningful within that provider.
    """

    body: str
    full_name: str
    title: str = ""
    start_date: date | None = None
    end_date: date | None = None
    person_id: str | None = None
    member_type: str = ""
    source_url: str | None = None
    # Provider that produced the row (e.g. "legistar", "granicus").  Merged rows carry
    # every contributing provider in ``sources``.
    provider: str = ""
    sources: tuple[str, ...] = ()
    # Date the claim was observed when the source gives no term dates (minutes/agenda rows).
    observed_on: date | None = None
    # True when the row is one current-roster snapshot, not a dated appointment term.
    snapshot: bool = False

    def is_current(self, on: date | None = None) -> bool:
        """Return whether the term covers ``on`` (today by default).

        Missing dates count as current because the source does not say otherwise.
        """
        day = on or date.today()
        if self.start_date is not None and day < self.start_date:
            return False
        if self.end_date is not None and day > self.end_date:
            return False
        return True


@dataclass
class AgendaRecord:
    """A durable calendar row, optionally linked to a separately recorded meeting.

    This is intentionally not an :class:`Episode`: rows without a recording are
    meeting metadata, not synthetic podcast items.  A verified companion may set
    ``video_guid`` alone to attach this row's links to an existing provider
    recording, or set both ``video_guid`` and ``video_url`` when the companion itself
    identifies the playable media; the pipeline can then materialize that recording
    as an Episode while retaining this richer calendar record independently.
    """

    body: str
    published: datetime
    title: str = ""
    links: dict = field(default_factory=dict)
    video_guid: str | None = None
    video_url: str | None = None
    # Assigned with the primary provider-independent identity algorithm before
    # reconciliation and used as the append-only calendar-store key.
    uid: str | None = None


@dataclass
class CalendarIndex:
    """One companion fetch's recorded-meeting backfill and full calendar metadata."""

    episodes: list[Episode] = field(default_factory=list)
    records: list[AgendaRecord] = field(default_factory=list)


@dataclass
class City:
    """A configured city, after merging site-level defaults."""

    slug: str
    provider: str
    source: dict
    podcast_title: str
    podcast_author: str
    podcast_email: str
    podcast_description: str
    # Stable logical record namespace.  When omitted, records.source_key retains the legacy
    # provider+source hash.  A provider migration pins this to the pre-migration source key.
    source_id: str | None = None
    # Reviewed migration escape hatch: replacement-provider GUID -> existing stable UID.
    # Empty for ordinary feeds; applied centrally by records.assign_uids after default identity.
    uid_overrides: dict[str, str] = field(default_factory=dict)
    lifecycle: FeedLifecycle = field(default_factory=FeedLifecycle)
    # Optional verified calendar/agenda companion.  It enriches primary-provider
    # episodes, can backfill explicitly linked recordings, and owns a separate
    # durable calendar-metadata store; it never turns no-video rows into episodes.
    aux_provider: str | None = None
    aux_source: dict | None = None
    # Optional public board/commission membership source.  Membership is additive and
    # best-effort; it is independent of the meeting provider and auxiliary agenda source.
    membership_provider: str | None = None
    membership_source: dict | None = None
    # Ordered list of membership sources: [{"provider": str, "source": dict}, ...].
    # Single-source configs mirror their one source here as well as in the legacy pair.
    membership_sources: list[dict] = field(default_factory=list)
    # Slug of the config/cities/<slug>.yml entity that supplied
    # city_website / meetings_url / state / colors.
    city_entity: str | None = None
    state: str | None = None
    city_website: str | None = None
    # Canonical meetings/agenda-portal URL, shown on every episode so listeners can reach the
    # city's own ground-truth site. Falls back to ``city_website`` when unset.
    meetings_url: str | None = None
    podcast_language: str = "en-us"
    podcast_category: str = "Government"
    # The recent window published in RSS and shown on the feed landing page.
    max_episodes: int = DEFAULT_MAX_EPISODES
    # Retention is deliberately deeper than the RSS window.  The first tier keeps
    # every artifact, including hosted audio; the second retains the record and
    # non-audio artifacts only.  Both limits are applied per canonical body in a
    # shared source archive (never source-wide).
    full_artifact_episodes: int = DEFAULT_FULL_ARTIFACT_EPISODES
    metadata_retention_episodes: int = DEFAULT_METADATA_RETENTION_EPISODES
    extract_audio: bool = False
    # body substrings to skip when generating per-board feeds
    body_exclude: list[str] = field(default_factory=list)
    # 1-2 brand hex colors for cover art (e.g. ["#0B5", "#fff"]); empty -> derived from name
    colors: list[str] = field(default_factory=list)
    # Former slugs this feed used to live at. Each gets a permanent redirect (an
    # itunes:new-feed-url stub feed + an HTML redirect page) so subscribers don't have to
    # re-subscribe if a feed must move. Slugs should otherwise never change.
    aliases: list[str] = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    # --- ASR config (#110) --------------------------------------------------
    # These mirror the site_config defaults and can be overridden per feed.
    asr_enabled: bool = True
    asr_model: str = "large-v3-turbo"  # faster-whisper model name; overridden at runtime
    # by ASR_MODEL_PATH env var (scripts/prepare_whisper.py cascade)
    asr_compute_type: str = "int8"  # int8 = fastest/most mem-efficient on CPU
    asr_language: str = "en"  # Whisper language hint; empty string = auto-detect
    asr_workers: int = 1  # episode-level parallelism (1 model instance per worker)
    asr_beam_size: int = 1  # greedy; beam 5 was 0.4 pp worse on the gold set and slower
    asr_alignment_model: str = "WAV2VEC2_ASR_BASE_960H"  # WhisperX CTC model
    asr_alignment_interpolate: str = "linear"  # nearest, linear, or ignore after raw gate
    # Temporarily disabled in production while Phase H moves alignment into its own
    # resource lane; untimed provider transcripts remain notes-only when false.
    asr_alignment_enabled: bool = False
    # Exact stable-UID/provider-GUID presentation annotations, scoped to this feed.
    publication_notes: list[dict[str, str]] = field(default_factory=list)
