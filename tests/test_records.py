"""Tests for stable identity, split hashes, the record store, and legacy migration."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from citypods.models import AgendaRecord, City, Episode
from citypods.records import (
    ARTIFACT_BLOCKS,
    _author_key,
    _capped_exponential_backoff,
    _in_backoff,
    _key_uid,
    assign_uids,
    attach_auxiliary_agenda_links,
    audio_object_key,
    audio_spec_hash,
    built_from_other_video,
    episode_to_record,
    estimate_audio_shard_work,
    estimate_transcribe_shard_work,
    feed_content_hash,
    iter_records,
    load_calendar_records,
    load_records,
    merge_calendar_backfill,
    merge_calendar_records,
    merge_persisted,
    merge_preserving_foreign,
    merge_records,
    migrate_legacy_manifests,
    pending_transcribe_items,
    pin_persisted_uids,
    project_body_retained_archive,
    project_calendar_records,
    project_retained_archive,
    protected_blocks_for_lane,
    prune_archive,
    reconcile_cross_feed_episodes,
    record_to_episode,
    rekey_claimed_aggregate_uids,
    save_calendar_records,
    save_records,
    shard_assignment,
    source_key,
    transcript_invalid_words_backoff_until,
    transcript_media_hash,
    transcript_timeout_backoff_until,
)
from citypods.timeline import Segment, SourceMedia, Timeline


def _city(provider="granicus", source=None, author="City of Denton, TX"):
    return City(
        slug="denton-tx",
        provider=provider,
        source=source or {"feed_url": "F"},
        podcast_title="t",
        podcast_author=author,
        podcast_email="",
        podcast_description="d",
    )


def _ep(guid, body="City Council", when=datetime(2026, 5, 19, 16, 0, tzinfo=UTC)):
    return Episode(
        guid=guid, title=body, published=when, video_url=f"https://x/{guid}.mp4", body=body
    )


def test_uid_is_stable_across_provider_migration():
    # Same meeting (author+body+date) from two different providers / guids -> same uid.
    granicus = _city(provider="granicus", source={"feed_url": "G"})
    swagit = _city(provider="swagit", source={"list_url": "S", "body": "City Council"})
    e1 = _ep("granicus-clip-1")
    e2 = _ep("swagit-video-9")
    assign_uids(granicus, [e1])
    assign_uids(swagit, [e2])
    assert e1.uid == e2.uid  # subscribers don't re-download on migration


def test_generated_chapter_blocks_round_trip_without_replacing_provider_chapters():
    ep = _ep("generated")
    ep.uid = "uid-generated"
    ep.chapters = [{"start": 12, "title": "Provider item"}]
    ep.generated_agenda_candidates = {"status": "completed", "recipe": "agenda-recipe"}
    ep.generated_chapters = [{"start": 24, "title": "Generated item", "generated": True}]
    ep.generated_chapters_spec_hash = "locator-recipe"

    restored = record_to_episode(episode_to_record(ep))

    assert restored.chapters == ep.chapters
    assert restored.generated_agenda_candidates == ep.generated_agenda_candidates
    assert restored.generated_chapters == ep.generated_chapters
    assert restored.generated_chapters_spec_hash == "locator-recipe"


def test_truncation_evidence_round_trips_through_records():
    """#3037: probed/declared seconds persist so stuck-episode triage can tell a short fetch
    from a too-large declared length."""
    ep = _ep("truncated")
    ep.uid = "uid-truncated"
    ep.materialize_error = "truncated"
    ep.materialize_error_probed_seconds = 5.0
    ep.materialize_error_declared_seconds = 7200.0

    rec = episode_to_record(ep)
    assert rec["audio"]["error_probed_seconds"] == 5.0
    assert rec["audio"]["error_declared_seconds"] == 7200.0

    restored = record_to_episode(rec)
    assert restored.materialize_error_probed_seconds == 5.0
    assert restored.materialize_error_declared_seconds == 7200.0

    # Old records without the fields load as None; healthy records omit them entirely.
    ep2 = _ep("healthy")
    rec2 = episode_to_record(ep2)
    assert "error_probed_seconds" not in rec2["audio"]
    assert record_to_episode(rec2).materialize_error_probed_seconds is None


def test_transient_fetch_failures_use_shorter_backoff_cap():
    """#3037: truncated/rate_limited/timeout episodes retry after at most 7 days, while other
    codes keep the 30-day cap. At 10 attempts the exponential delay hits the cap."""
    last = datetime(2026, 1, 1, tzinfo=UTC)
    due = last + timedelta(days=8)
    for code in ("truncated", "rate_limited", "timeout"):
        ep = _ep(f"t-{code}")
        ep.materialize_attempts = 10
        ep.materialize_last_attempt = last.isoformat()
        ep.materialize_error = code
        assert _in_backoff(ep, due) is False, code
    ep = _ep("t-dead")
    ep.materialize_attempts = 10
    ep.materialize_last_attempt = last.isoformat()
    ep.materialize_error = "dead"
    assert _in_backoff(ep, due) is True


def test_source_id_keeps_record_namespace_stable_across_provider_migration():
    granicus = _city(provider="granicus", source={"feed_url": "G"})
    old_key = source_key(granicus)
    granicus.source_id = old_key
    swagit = _city(provider="swagit", source={"list_url": "S"})
    swagit.source_id = old_key

    assert source_key(granicus) == old_key
    assert source_key(swagit) == old_key


def test_assign_uids_applies_reviewed_provider_guid_override():
    city = _city()
    city.uid_overrides = {"new-provider-guid": "0123456789abcdef"}
    ep = _ep("new-provider-guid")

    assign_uids(city, [ep])

    assert ep.uid == "0123456789abcdef"


def test_assign_uids_rejects_override_collision():
    city = _city()
    city.uid_overrides = {"a": "0123456789abcdef", "b": "0123456789abcdef"}
    episodes = [_ep("a"), _ep("b")]

    with pytest.raises(ValueError, match="same stable UID"):
        assign_uids(city, episodes)


def test_uid_disambiguates_same_day_sessions():
    morning = _ep("a", when=datetime(2026, 5, 19, 9, 0, tzinfo=UTC))
    evening = _ep("b", when=datetime(2026, 5, 19, 18, 0, tzinfo=UTC))
    assign_uids(_city(), [evening, morning])  # order-independent
    assert morning.uid != evening.uid


def test_auxiliary_agenda_links_attach_without_creating_or_overwriting_episodes():
    primary = [_ep("primary", body="City Council")]
    auxiliary = [_ep("auxiliary", body="City Council")]
    auxiliary[0].links = {
        "agenda": "https://agenda.example/official.pdf",
        "agenda_portal": "https://agenda.example/meeting/1",
    }
    primary[0].links = {"agenda": "https://primary.example/agenda.pdf"}
    city = _city()

    assign_uids(city, primary)
    assign_uids(city, auxiliary)
    attach_auxiliary_agenda_links(primary, auxiliary)

    assert len(primary) == 1
    assert primary[0].links == {
        "agenda": "https://primary.example/agenda.pdf",
        "agenda_portal": "https://agenda.example/meeting/1",
    }


def test_cross_feed_reconciliation_reuses_canonical_episode_and_drops_aggregate_duplicate():
    canonical = _ep("swagit-100")
    canonical.links = {"canonical_video": "https://swagit.example/videos/100"}
    aggregate_duplicate = _ep("swagit-100")
    aggregate_duplicate.links = {
        "canonical_video": "https://swagit.example/videos/100",
        "agenda": "https://swagit.example/videos/100/agenda",
    }
    aggregate_only = _ep("swagit-200", body="New Commission")

    kept, complete, reconciled = reconcile_cross_feed_episodes(
        [[canonical]], [aggregate_duplicate, aggregate_only]
    )

    assert reconciled == 1
    assert kept == [aggregate_only]
    assert len(complete) == 2
    assert complete[0].uid == canonical.uid
    assert complete[0].integrity["aggregate_suppressed"] is True
    assert canonical.links["agenda"] == "https://swagit.example/videos/100/agenda"


def test_cross_feed_reconciliation_does_not_use_uid_when_guid_differs():
    canonical = _ep("swagit-100")
    aggregate = _ep("swagit-101")
    aggregate.uid = canonical.uid
    kept, complete, reconciled = reconcile_cross_feed_episodes([[canonical]], [aggregate])
    assert reconciled == 0
    assert kept == [aggregate]
    assert complete == [aggregate]


def test_aggregate_recording_never_shares_a_canonical_meetings_uid():
    # GH#3054: the aggregate lists a second same-day recording first, so per-listing sequencing
    # hands it the canonical meeting's UID.
    city = _city(provider="swagit")
    canonical = _ep("225610")
    assign_uids(city, [canonical])

    def listing():
        rows = [_ep("225628"), _ep("225610")]
        assign_uids(city, rows)
        assert rows[0].uid == canonical.uid
        return rows

    kept, complete, _ = reconcile_cross_feed_episodes([[canonical]], listing())
    assert [ep.guid for ep in kept] == ["225628"]
    assert len({ep.uid for ep in complete}) == 2
    persisted = {ep.uid: episode_to_record(ep) for ep in complete}
    assert persisted[canonical.uid]["provider_guid"] == "225610"

    # Next run: the same UID is chosen before hydration, with no canonical feed needed.
    rows = listing()
    other_uid = rows[1].uid
    rekey_claimed_aggregate_uids(rows, persisted)
    assert [ep.uid for ep in rows] == [kept[0].uid, other_uid]


def test_stored_observation_does_not_rekey_reordered_canonical_recordings():
    persisted = {}
    for uid, guid in (("u1", "a"), ("u2", "b")):
        ep = _ep(guid)
        ep.uid = uid
        ep.integrity = {"aggregate_suppressed": True}
        persisted[uid] = episode_to_record(ep)
    first, second = _ep("b"), _ep("a")
    first.uid, second.uid = "u1", "u2"

    rekey_claimed_aggregate_uids([first, second], persisted)

    assert (first.uid, second.uid) == ("u1", "u2")


def test_cross_feed_reconciliation_does_not_match_guid_across_provider_sources():
    other_provider = _ep("100")
    other_provider.uid = "different-provider-uid"
    kept, complete, reconciled = reconcile_cross_feed_episodes([], [other_provider])
    assert reconciled == 0
    assert kept == [other_provider]
    assert complete == [other_provider]


def test_unmatched_auxiliary_agenda_record_is_dropped():
    primary = [_ep("primary", when=datetime(2026, 5, 19, tzinfo=UTC))]
    auxiliary = [_ep("auxiliary", when=datetime(2026, 5, 20, tzinfo=UTC))]
    auxiliary[0].links = {"agenda": "https://agenda.example/official.pdf"}
    city = _city()

    assign_uids(city, primary)
    assign_uids(city, auxiliary)
    attach_auxiliary_agenda_links(primary, auxiliary)

    assert primary[0].links == {}


def test_auxiliary_agenda_links_fall_back_to_unambiguous_title_meeting_date():
    """CivicMedia RSS dates uploads; title date safely joins its companion archive."""
    primary = [
        _ep("civicmedia-289", when=datetime(2026, 7, 23, 19, 39, tzinfo=UTC)),
    ]
    primary[0].title = "July 21 2026 Regular City Council Meeting"
    calendar = AgendaRecord(
        body="City Council",
        title="July 21, 2026 Regular City Council Meeting",
        published=datetime(2026, 7, 21, tzinfo=UTC),
        links={"agenda": "https://agenda.example/july-21.pdf"},
    )

    attach_auxiliary_agenda_links(
        primary,
        [calendar],
        allow_title_date_fallback=True,
        uid_overrides={"civicmedia-289": "0123456789abcdef"},
    )

    assert primary[0].published.date().isoformat() == "2026-07-21"
    assert primary[0].links == {"agenda": "https://agenda.example/july-21.pdf"}


def test_auxiliary_source_date_match_wins_over_conflicting_title_date():
    primary = [_ep("civicmedia-289", when=datetime(2026, 7, 22, 19, 39, tzinfo=UTC))]
    primary[0].title = "July 21, 2026 Regular City Council Meeting"
    calendar = AgendaRecord(
        body="City Council",
        title="July 22, 2026 Special City Council Meeting",
        published=datetime(2026, 7, 22, 18, tzinfo=UTC),
        links={"agenda": "https://agenda.example/july-22.pdf"},
    )

    attach_auxiliary_agenda_links(primary, [calendar])

    assert primary[0].published.isoformat() == "2026-07-22T19:39:00+00:00"
    assert primary[0].links == {"agenda": "https://agenda.example/july-22.pdf"}


def test_title_date_fallback_rejects_ambiguous_same_day_calendar_rows():
    primary = [_ep("civicmedia-289", when=datetime(2026, 7, 23, tzinfo=UTC))]
    primary[0].title = "July 21, 2026 Regular City Council Meeting"
    calendars = [
        AgendaRecord(
            body="City Council",
            title="Morning session",
            published=datetime(2026, 7, 21, 9, tzinfo=UTC),
            links={"agenda": "https://agenda.example/morning.pdf"},
        ),
        AgendaRecord(
            body="City Council",
            title="Evening session",
            published=datetime(2026, 7, 21, 18, tzinfo=UTC),
            links={"agenda": "https://agenda.example/evening.pdf"},
        ),
    ]

    attach_auxiliary_agenda_links(primary, calendars, allow_title_date_fallback=True)

    assert primary[0].links == {}


def test_video_linked_calendar_record_joins_by_canonical_guid_before_uid():
    """Calendar sessions may have a different same-day sequence than archive rows."""
    primary = [
        _ep("primary", when=datetime(2026, 5, 19, tzinfo=UTC)),
        _ep("archive-only", when=datetime(2026, 5, 19, 12, 0, tzinfo=UTC)),
    ]
    no_video_session = AgendaRecord(
        body="City Council",
        title="No-video session",
        published=datetime(2026, 5, 19, 9, 0, tzinfo=UTC),
    )
    calendar = AgendaRecord(
        body="City Council",
        title="Calendar row",
        # Deliberately a distinct time so date/body UID reconciliation cannot match.
        published=datetime(2026, 5, 19, 18, 0, tzinfo=UTC),
        links={"agenda": "https://agenda.example/official.pdf"},
        video_guid="primary",
        video_url="https://calendar.example/primary.mp4",
    )
    city = _city()

    assign_uids(city, primary)
    assign_uids(city, [no_video_session, calendar])
    assert primary[0].uid != calendar.uid

    attach_auxiliary_agenda_links(primary, [no_video_session, calendar])

    assert primary[0].links == {"agenda": "https://agenda.example/official.pdf"}


def test_calendar_video_rows_backfill_episodes_but_agenda_only_rows_do_not():
    primary = [_ep("archive", body="City Council")]
    calendar_rows = [
        AgendaRecord(
            body="City Council",
            title="City Council Meeting",
            published=primary[0].published,
            links={"agenda": "https://calendar.example/agenda.pdf"},
            video_guid="archive",
            video_url="https://calendar.example/archive.mp4",
        ),
        AgendaRecord(
            body="Library Board",
            title="Library Board Meeting",
            published=datetime(2026, 5, 20, tzinfo=UTC),
            links={"agenda": "https://calendar.example/library.pdf"},
        ),
        AgendaRecord(
            body="Planning Commission",
            title="Planning Commission Meeting",
            published=datetime(2026, 5, 21, tzinfo=UTC),
            video_guid="calendar-only",
            video_url="https://calendar.example/planning.mp4",
        ),
    ]

    merge_calendar_backfill(primary, calendar_rows)

    assert [episode.guid for episode in primary] == ["archive", "calendar-only"]
    assert primary[0].video_url == "https://x/archive.mp4"  # native archive wins
    assert primary[0].links["agenda"] == "https://calendar.example/agenda.pdf"
    assert all(episode.body != "Library Board" for episode in primary)


def test_calendar_records_are_append_only_and_preserve_old_links(tmp_path):
    city = _city()
    original = AgendaRecord(
        body="City Council",
        title="City Council Meeting",
        published=datetime(2020, 5, 1, tzinfo=UTC),
        links={"agenda": "https://calendar.example/original.pdf"},
    )
    assign_uids(city, [original])
    first = merge_calendar_records({}, [original])
    save_calendar_records(tmp_path, "source", first)

    refreshed = AgendaRecord(
        body="City Council",
        title="Council Meeting",
        published=original.published,
        links={"agenda": "", "minutes": "https://calendar.example/minutes.pdf"},
        uid=original.uid,
    )
    merged = merge_calendar_records(load_calendar_records(tmp_path, "source"), [refreshed])
    save_calendar_records(tmp_path, "source", merged)

    loaded = load_calendar_records(tmp_path, "source")
    assert set(loaded) == {original.uid}
    assert loaded[original.uid].links == {
        "agenda": "https://calendar.example/original.pdf",
        "minutes": "https://calendar.example/minutes.pdf",
    }


def test_source_key_ignores_body_so_feeds_share_storage():
    combined = _city(source={"feed_url": "F"})
    per_board = _city(source={"feed_url": "F", "body": "City Council"})
    assert source_key(combined) == source_key(per_board)


def test_source_key_ignores_alternative_body_selectors_so_feeds_share_storage():
    combined = _city(source={"feed_url": "F"})
    per_board = _city(
        source={
            "feed_url": "F",
            "body": "City Council Agenda Meetings",
            "body_any": ["Special Called City Council Meeting"],
        }
    )
    assert source_key(combined) == source_key(per_board)


def test_source_key_ignores_one_off_body_inclusions_so_feeds_share_storage():
    combined = _city(source={"feed_url": "F"})
    per_board = _city(
        source={
            "feed_url": "F",
            "body": "City Council",
            "body_includes": [{"provider_guid": "https://example/clip/1", "body": "Work Session"}],
        }
    )
    assert source_key(combined) == source_key(per_board)


def test_shard_assignment_is_deterministic_and_in_range():
    # Stable across calls/processes (sorted order, not salted hash()), and always 0 <= i < n.
    keys = ["abc123", "deadbeef", source_key(_city(source={"feed_url": "F"}))]
    for n in (1, 4, 7):
        a = shard_assignment(keys, n)
        assert set(a) == set(keys)
        assert all(0 <= v < n for v in a.values())
        assert shard_assignment(keys, n) == a  # deterministic
        assert shard_assignment(reversed(keys), n) == a  # order-independent (sorts internally)


def test_shard_assignment_is_disjoint_and_exhaustive():
    """The H6b acceptance: across k in range(N) the shards partition every source exactly once —
    so two concurrent shards never own (and never write) the same record file."""
    keys = [source_key(_city(source={"feed_url": f"F{i}"})) for i in range(50)]
    n = 4
    a = shard_assignment(keys, n)
    buckets = {k: [key for key in keys if a[key] == k] for k in range(n)}
    flat = [key for b in buckets.values() for key in b]
    assert sorted(flat) == sorted(keys)  # exhaustive
    assert len(flat) == len(set(flat)) == len(keys)  # disjoint (each source in exactly one shard)


def test_shard_assignment_fallback_is_balanced_and_never_empty():
    """With omitted/equal weights, assignment keeps every shard non-empty (within +/-1) until
    #sources < N, fixing the wasted empty ``audio (0)`` runner hash-mod produced."""
    # 10 distinct sources, N=4 (the catalog shape that left shards empty under hash-mod).
    keys = [source_key(_city(source={"feed_url": f"F{i}"})) for i in range(10)]
    n = 4
    a = shard_assignment(keys, n)
    sizes = [sum(1 for v in a.values() if v == k) for k in range(n)]
    assert min(sizes) >= 1  # no empty shard
    assert max(sizes) - min(sizes) <= 1  # balanced (10 over 4 → 3,3,2,2)
    assert sorted(sizes, reverse=True) == [3, 3, 2, 2]


def test_shard_assignment_balances_weighted_sources():
    """Weighted assignment keeps source ownership atomic while packing heavy sources first."""
    keys = ["heavy", "mid", "small-a", "small-b"]
    weights = {"heavy": 8, "mid": 7, "small-a": 6, "small-b": 5}
    a = shard_assignment(reversed(keys), 2, weights=weights)
    loads = [sum(weights[k] for k, shard in a.items() if shard == i) for i in range(2)]
    assert sorted(loads) == [13, 13]
    assert a["heavy"] != a["mid"]
    assert shard_assignment(keys, 2, weights=weights) == a  # input-order independent


def test_audio_spec_hash_and_key_track_only_audio_inputs():
    ep = _ep("g1")
    ep.uid = "u1"
    base = audio_spec_hash(ep, max_kbps=96)
    # A feed-only change (summary) does NOT change the audio spec...
    ep.summary = "a summary"
    assert audio_spec_hash(ep, max_kbps=96) == base
    # ...but chapters or a bitrate change does.
    ep.chapters = [{"start": 0, "title": "x"}]
    assert audio_spec_hash(ep, max_kbps=96) != base
    assert audio_object_key(_city(), ep, base).endswith(f"u1-{base}.m4a")


def test_audio_spec_hash_prefers_source_chapters_over_stale_served_copy():
    from citypods.timeline import Segment, Timeline

    ep = _ep("g1")
    ep.uid = "u1"
    ep.source_chapters = [{"start": 600, "title": "Agenda"}]
    ep.chapters = [{"start": 9999, "title": "Stale served"}]
    ep.chapters_basis = "served:old"
    ep.timeline = Timeline(
        version="silence-v1",
        segments=(
            Segment(
                served_start=0,
                served_end=300,
                kind="source",
                source_id="s0",
                source_start=0,
                source_end=300,
            ),
            Segment(
                served_start=300,
                served_end=3300,
                kind="source",
                source_id="s0",
                source_start=600,
                source_end=3600,
            ),
        ),
    )

    stale_hash = audio_spec_hash(ep, max_kbps=96)
    ep.chapters = [{"start": 300.0, "title": "Agenda"}]
    expected_hash = audio_spec_hash(ep, max_kbps=96)
    assert stale_hash == expected_hash


def test_transcript_media_hash_ignores_audio_only_inputs_but_tracks_timeline():
    ep = _ep("g1")
    ep.uid = "u1"
    base = transcript_media_hash(ep)
    ep.chapters = [{"start": 0, "title": "x"}]
    ep.audio_rebuild = "force-audio-only"
    assert transcript_media_hash(ep) == base

    ep.timeline = Timeline(
        version="trim-v1",
        segments=[
            Segment(
                kind="source",
                source_id="s0",
                served_start=0,
                served_end=10,
                source_start=5,
                source_end=15,
            )
        ],
    )
    assert transcript_media_hash(ep) != base


def test_audio_spec_hash_loudness_profile_changes_hash():
    ep = _ep("g1")
    ep.uid = "u1"
    base = audio_spec_hash(ep, max_kbps=96)
    with_loudness = audio_spec_hash(ep, max_kbps=96, loudness_profile="ebuR128:-16LUFS")
    assert base != with_loudness


def test_audio_spec_hash_loudness_empty_string_matches_default():
    # Empty string and omitted loudness_profile must produce identical hashes (backward-compat).
    ep = _ep("g1")
    ep.uid = "u1"
    assert audio_spec_hash(ep, max_kbps=96) == audio_spec_hash(ep, max_kbps=96, loudness_profile="")


def test_audio_spec_hash_different_loudness_targets_differ():
    ep = _ep("g1")
    ep.uid = "u1"
    assert audio_spec_hash(ep, max_kbps=96, loudness_profile="ebuR128:-16LUFS") != audio_spec_hash(
        ep, max_kbps=96, loudness_profile="ebuR128:-23LUFS"
    )


def test_audio_spec_hash_processing_profile_changes_hash():
    ep = _ep("g1")
    ep.uid = "u1"
    base = audio_spec_hash(ep, max_kbps=96, loudness_profile="ebuR128:-16LUFS")
    processed = audio_spec_hash(
        ep,
        max_kbps=96,
        loudness_profile="ebuR128:-16LUFS",
        processing_profile="podcast-speech-v2",
    )
    assert base != processed


def test_feed_hash_reacts_to_notes_but_audio_spec_does_not():
    ep = _ep("g1")
    ep.uid = "u1"
    before = feed_content_hash([ep], "fp")
    ep.summary = "new summary"
    assert feed_content_hash([ep], "fp") != before  # summary re-renders the feed


def test_feed_hash_reacts_to_generated_chapters_publication_flag():
    ep = _ep("g1")
    ep.uid = "u1"
    ep.generated_chapters = [{"start": 10, "title": "Gen Chapter", "generated": True}]

    hash_disabled = feed_content_hash([ep], "fp", include_generated_chapters=False)
    hash_enabled = feed_content_hash([ep], "fp", include_generated_chapters=True)
    assert hash_disabled != hash_enabled


def test_record_store_roundtrip(tmp_path):
    ep = _ep("g1")
    ep.uid = "u1"
    ep.summary = "s"
    ep.hosted_audio_url = "https://cdn/u1.m4a"
    ep.audio_key = "k"
    ep.audio_spec_hash = "spec"
    save_records(tmp_path, "src", {"u1": episode_to_record(ep)})

    loaded = load_records(tmp_path, "src")
    fresh = _ep("g1-new-guid")  # provider guid changed; uid is what matches
    fresh.uid = "u1"
    merge_persisted([fresh], loaded)
    assert fresh.summary == "s"
    assert fresh.hosted_audio_url == "https://cdn/u1.m4a"
    assert fresh.audio_spec_hash == "spec"
    # Envelope carries a schema version for future migrations.
    raw = json.loads((tmp_path / "sources" / "src" / "episodes.json").read_text())
    assert raw["schema_version"] >= 1


def test_iter_records_decodes_episode_values_without_materializing_the_envelope(tmp_path):
    records = {
        "first": {"uid": "first", "published": "2026-01-01T00:00:00+00:00"},
        "second": {"uid": "second", "published": "2026-01-02T00:00:00+00:00"},
    }
    save_records(tmp_path, "src", records)

    assert list(iter_records(tmp_path, "src")) == list(records.values())


def test_merge_persisted_restores_tag_fields(tmp_path):
    """merge_persisted() is the path a normal enrich run actually takes (unlike
    record_to_episode, used only on the fetch-failure fallback and full-archive render), so it
    must restore R5's tag fields too or TagsStage's recipe-hash cache can never hit and every
    episode gets silently re-tagged (and re-dispatched to the LLM) on every single run."""
    ep = _ep("g1")
    ep.uid = "u1"
    ep.tags = [{"id": "housing", "source": "rule", "confidence": 1.0, "evidence": []}]
    ep.chapter_tags = [{"chapter_id": "ch-1", "tags": []}]
    ep.llm_tag_candidates = [{"id": "housing", "source": "llm", "confidence": 0.7}]
    ep.tags_llm_recipe_hash = "llm-recipe-1"
    ep.tags_spec_hash = "spec-1"
    ep.tags_input_fingerprint = "fingerprint-1"
    save_records(tmp_path, "src", {"u1": episode_to_record(ep)})

    loaded = load_records(tmp_path, "src")
    fresh = _ep("g1-new-guid")
    fresh.uid = "u1"
    merge_persisted([fresh], loaded)

    assert fresh.tags == ep.tags
    assert fresh.chapter_tags == ep.chapter_tags
    assert fresh.llm_tag_candidates == ep.llm_tag_candidates
    assert fresh.tags_llm_recipe_hash == "llm-recipe-1"
    assert fresh.tags_spec_hash == "spec-1"
    assert fresh.tags_input_fingerprint == "fingerprint-1"


def test_record_to_episode_prefers_canonical_duration_helpers():
    rec = {
        "uid": "u1",
        "provider_guid": "g1",
        "title": "Meeting",
        "published": "2026-07-01T00:00:00+00:00",
        "video_url": "https://x/g1.mp4",
        "source_duration_seconds": "601.2",
        "served_duration_seconds": "599.5",
        "audio": {"duration_served": 400.0},
    }

    ep = record_to_episode(rec)

    assert ep.source_duration_seconds == pytest.approx(601.2)
    assert ep.duration == 601
    assert ep.served_duration_seconds == pytest.approx(599.5)
    assert ep.audio_duration_served == pytest.approx(599.5)


def test_merge_persisted_keeps_fresh_provider_source_duration():
    fresh = _ep("g-source-fresh")
    fresh.uid = "u-source-fresh"
    fresh.duration = 900
    fresh.source_duration_seconds = 900.0

    rec = {
        "uid": fresh.uid,
        "duration": 1200,
        "source_duration_seconds": 1200.0,
    }

    merge_persisted([fresh], {fresh.uid: rec})

    assert fresh.source_duration_seconds == pytest.approx(900.0)
    assert fresh.duration == 900


def test_merge_persisted_restores_canonical_served_duration():
    fresh = _ep("g-served-restore")
    fresh.uid = "u-served-restore"

    rec = {
        "uid": fresh.uid,
        "served_duration_seconds": 1200.5,
        "audio": {"key": "audio/u-served-restore.m4a"},
    }

    merge_persisted([fresh], {fresh.uid: rec})

    assert fresh.served_duration_seconds == pytest.approx(1200.5)
    assert fresh.audio_duration_served == pytest.approx(1200.5)


def test_estimate_audio_shard_work_weights_pending_encodes_by_duration(tmp_path):
    done = _ep("g-done")
    done.uid = "u-done"
    done.hosted_audio_url = "https://cdn/u-done.m4a"
    done.audio_spec_hash = audio_spec_hash(done, max_kbps=96)

    stale_spec = _ep("g-stale")
    stale_spec.uid = "u-stale"
    stale_spec.duration = 3600
    stale_spec.hosted_audio_url = "https://cdn/u-stale.m4a"
    stale_spec.audio_spec_hash = "an-old-spec-that-no-longer-matches"

    backing_off = _ep("g-backoff")
    backing_off.uid = "u-backoff"
    backing_off.materialize_attempts = 1
    backing_off.materialize_last_attempt = datetime.now(UTC).isoformat()

    never_attempted = _ep("g-new")
    never_attempted.uid = "u-new"
    never_attempted.duration = 1800

    errored = _ep("g-errored")
    errored.uid = "u-errored"
    errored.duration = 900
    errored.hosted_audio_url = "https://cdn/u-errored.m4a"
    errored.audio_spec_hash = audio_spec_hash(errored, max_kbps=96)
    errored.materialize_error = "duration"

    save_records(
        tmp_path,
        "src",
        {
            "u-done": episode_to_record(done),
            "u-stale": episode_to_record(stale_spec),
            "u-backoff": episode_to_record(backing_off),
            "u-new": episode_to_record(never_attempted),
            "u-errored": episode_to_record(errored),
        },
    )

    weight = estimate_audio_shard_work(
        tmp_path, "src", extract_audio=True, max_kbps=96, loudness_profile="", processing_profile=""
    )
    # The stale-spec, never-attempted, and current-spec-but-errored episodes still need an encode:
    # "done" is current and healthy, while "backoff" won't be retried this run.
    assert weight == 6300


def test_estimate_audio_shard_work_skips_direct_episodes_when_extraction_disabled(tmp_path):
    direct = _ep("g-direct")
    direct.uid = "u-direct"
    direct.media_kind = "direct"
    direct.duration = 1200
    save_records(tmp_path, "src", {"u-direct": episode_to_record(direct)})

    assert (
        estimate_audio_shard_work(
            tmp_path,
            "src",
            extract_audio=False,
            max_kbps=96,
            loudness_profile="",
            processing_profile="",
        )
        == 0
    )
    assert (
        estimate_audio_shard_work(
            tmp_path,
            "src",
            extract_audio=True,
            max_kbps=96,
            loudness_profile="",
            processing_profile="",
        )
        == 1200
    )


def test_estimate_audio_shard_work_is_zero_for_unknown_source(tmp_path):
    assert (
        estimate_audio_shard_work(
            tmp_path,
            "no-such-src",
            extract_audio=False,
            max_kbps=96,
            loudness_profile="",
            processing_profile="",
        )
        == 0
    )


def test_estimate_audio_shard_work_uses_timeline_and_source_average(tmp_path):
    from citypods.timeline import Segment, Timeline

    planned = _ep("g-planned")
    planned.uid = "u-planned"
    planned.duration = 7200
    planned.timeline = Timeline(
        version="trimmed",
        segments=(
            Segment(
                served_start=0,
                served_end=1800,
                kind="source",
                source_id="s0",
                source_start=0,
                source_end=1800,
            ),
        ),
    )
    unknown = _ep("g-unknown")
    unknown.uid = "u-unknown"

    save_records(
        tmp_path,
        "src",
        {
            "u-planned": episode_to_record(planned),
            "u-unknown": episode_to_record(unknown),
        },
    )

    assert (
        estimate_audio_shard_work(
            tmp_path,
            "src",
            extract_audio=True,
            max_kbps=96,
            loudness_profile="",
            processing_profile="",
        )
        == 3600
    )


def test_estimate_audio_shard_work_gives_withheld_media_only_recheck_cost(tmp_path):
    from citypods.availability import MediaAvailability
    from citypods.records import AUDIO_WITHHELD_RECHECK_WEIGHT_SECONDS

    available = _ep("g-available")
    available.uid = "u-available"
    available.duration = 3600
    available.media_availability = MediaAvailability(state="available")

    recovered = _ep("g-recovered")
    recovered.uid = "u-recovered"
    recovered.duration = 1800
    recovered.media_availability = MediaAvailability(state="recovered")

    withheld = _ep("g-withheld")
    withheld.uid = "u-withheld"
    withheld.duration = 8 * 3600
    withheld.media_availability = MediaAvailability(state="confirmed_empty")

    save_records(
        tmp_path,
        "src",
        {
            "u-available": episode_to_record(available),
            "u-recovered": episode_to_record(recovered),
            "u-withheld": episode_to_record(withheld),
        },
    )

    assert (
        estimate_audio_shard_work(
            tmp_path,
            "src",
            extract_audio=True,
            max_kbps=96,
            loudness_profile="",
            processing_profile="",
        )
        == 5400 + AUDIO_WITHHELD_RECHECK_WEIGHT_SECONDS
    )


def test_estimate_audio_shard_work_handles_extreme_backoff_attempts(tmp_path):
    pending = _ep("g-pending")
    pending.uid = "u-pending"
    pending.duration = 1800

    backing_off = _ep("g-backoff")
    backing_off.uid = "u-backoff"
    backing_off.duration = 7200
    backing_off.materialize_attempts = 1 << 30
    backing_off.materialize_last_attempt = datetime.now(UTC).isoformat()

    save_records(
        tmp_path,
        "src",
        {
            "u-pending": episode_to_record(pending),
            "u-backoff": episode_to_record(backing_off),
        },
    )

    assert (
        estimate_audio_shard_work(
            tmp_path,
            "src",
            extract_audio=True,
            max_kbps=96,
            loudness_profile="",
            processing_profile="",
        )
        == 1800
    )


def test_transcribe_shard_work_separates_local_duration_from_blocked_work(tmp_path):
    no_audio_yet = _ep("g-no-audio")
    no_audio_yet.uid = "u-no-audio"
    no_audio_yet.duration = 9999  # would dominate the sum if counted — must be excluded

    synced_provider = _ep("g-provider")
    synced_provider.uid = "u-provider"
    synced_provider.audio_key = "audio/src/u-provider.m4a"
    synced_provider.audio_spec_hash = "spec"
    synced_provider.hosted_audio_url = "https://cdn/u-provider.m4a"
    synced_provider.audio_duration_served = 1200.0
    synced_provider.transcript_key = "transcripts/src/u-provider-officialminutes.vtt"
    synced_provider.transcript_synced = True

    synced_current_asr = _ep("g-current-asr")
    synced_current_asr.uid = "u-current-asr"
    synced_current_asr.audio_key = "audio/src/u-current-asr.m4a"
    synced_current_asr.audio_spec_hash = "spec"
    synced_current_asr.hosted_audio_url = "https://cdn/u-current-asr.m4a"
    synced_current_asr.audio_duration_served = 1800.0
    synced_current_asr.transcript_key = "transcripts/src/u-current-asr-asr-recipe.vtt"
    synced_current_asr.transcript_synced = True
    synced_current_asr.transcript_pipeline_version = "3"

    stale_asr = _ep("g-stale-asr")
    stale_asr.uid = "u-stale-asr"
    stale_asr.audio_key = "audio/src/u-stale-asr.m4a"
    stale_asr.audio_spec_hash = "spec"
    stale_asr.hosted_audio_url = "https://cdn/u-stale-asr.m4a"
    stale_asr.audio_duration_served = 2400.0
    stale_asr.transcript_key = "transcripts/src/u-stale-asr-asr-recipe.vtt"
    stale_asr.transcript_synced = True
    stale_asr.transcript_pipeline_version = "2"  # superseded by ASR_PIPELINE_VERSION="5"

    never_transcribed = _ep("g-pending")
    never_transcribed.uid = "u-pending"
    never_transcribed.audio_key = "audio/src/u-pending.m4a"
    never_transcribed.audio_spec_hash = "spec"
    never_transcribed.hosted_audio_url = "https://cdn/u-pending.m4a"
    never_transcribed.audio_duration_served = 3600.0

    no_served_duration = _ep("g-fallback")
    no_served_duration.uid = "u-fallback"
    no_served_duration.audio_key = "audio/src/u-fallback.m4a"
    no_served_duration.audio_spec_hash = "spec"
    no_served_duration.hosted_audio_url = "https://cdn/u-fallback.m4a"
    no_served_duration.duration = 600  # falls back to the source-feed duration

    oversized = _ep("g-oversized")
    oversized.uid = "u-oversized"
    oversized.audio_key = "audio/src/u-oversized.m4a"
    oversized.audio_spec_hash = "spec"
    oversized.hosted_audio_url = "https://cdn/u-oversized.m4a"
    oversized.audio_duration_served = 5 * 3600.0

    unknown_duration = _ep("g-unknown")
    unknown_duration.uid = "u-unknown"
    unknown_duration.audio_key = "audio/src/u-unknown.m4a"
    unknown_duration.audio_spec_hash = "spec"
    unknown_duration.hosted_audio_url = "https://cdn/u-unknown.m4a"

    save_records(
        tmp_path,
        "src",
        {
            "u-no-audio": episode_to_record(no_audio_yet),
            "u-provider": episode_to_record(synced_provider),
            "u-current-asr": episode_to_record(synced_current_asr),
            "u-stale-asr": episode_to_record(stale_asr),
            "u-pending": episode_to_record(never_transcribed),
            "u-fallback": episode_to_record(no_served_duration),
            "u-oversized": episode_to_record(oversized),
            "u-unknown": episode_to_record(unknown_duration),
        },
    )

    estimate = estimate_transcribe_shard_work(
        tmp_path,
        "src",
        asr_enabled=True,
        asr_pipeline_version="3",
        local_max_duration_hours=4,
    )
    # Excluded: no hosted audio yet, a synced provider transcript, and a synced ASR transcript
    # already on the current pipeline version. Included: the stale-pipeline ASR transcript (redo)
    # and locally eligible never-transcribed episodes. The >4h item contributes only a cheap
    # blocked/defer cost; the unknown-duration item is weighted by the average *known* local
    # duration in this source ((2400+3600+600)/3 = 2200), not a flat 2h fallback.
    known_local_seconds = 2400.0 + 3600.0 + 600.0
    assert estimate.local_items == 4
    assert estimate.local_seconds == known_local_seconds + known_local_seconds / 3
    assert estimate.blocked_items == 1
    assert estimate.dispatch_items == 0
    assert estimate.inflight_items == 0
    assert estimate.shard_weight() == estimate.local_seconds + 1.0

    no_ceiling = estimate_transcribe_shard_work(
        tmp_path,
        "src",
        asr_enabled=True,
        asr_pipeline_version="3",
        local_max_duration_hours=0,
    )
    # With no ceiling the 5h item routes local too, so it joins the known-duration set and the
    # unknown item is now averaged against four known durations ((2400+3600+600+18000)/4 = 6150).
    no_ceiling_known = 2400.0 + 3600.0 + 600.0 + 5 * 3600.0
    assert no_ceiling.local_items == 5
    assert no_ceiling.local_seconds == no_ceiling_known + no_ceiling_known / 4
    assert no_ceiling.blocked_items == 0


def test_pending_transcribe_items_matches_aggregate_and_excludes_non_pending(tmp_path):
    # Per-episode plan input must agree with the aggregate estimate: same pending uids, and the
    # per-uid weights sum to the source's shard weight (review/18 §3.1).
    synced = _ep("done")
    synced.uid = "u-done"
    synced.audio_key = "audio/src/u-done.m4a"
    synced.audio_spec_hash = "spec"
    synced.hosted_audio_url = "https://cdn/u-done.m4a"
    synced.audio_duration_served = 1200.0
    synced.transcript_key = "transcripts/src/u-done-asr-recipe.vtt"
    synced.transcript_synced = True
    synced.transcript_pipeline_version = "3"

    pending = _ep("pend")
    pending.uid = "u-pend"
    pending.audio_key = "audio/src/u-pend.m4a"
    pending.audio_spec_hash = "spec"
    pending.hosted_audio_url = "https://cdn/u-pend.m4a"
    pending.audio_duration_served = 3600.0

    oversized = _ep("big")
    oversized.uid = "u-big"
    oversized.audio_key = "audio/src/u-big.m4a"
    oversized.audio_spec_hash = "spec"
    oversized.hosted_audio_url = "https://cdn/u-big.m4a"
    oversized.audio_duration_served = 5 * 3600.0

    no_audio = _ep("noaud")
    no_audio.uid = "u-noaud"  # not transcribable this run → never pending

    from citypods.availability import MediaAvailability

    withheld = _ep("empty")
    withheld.uid = "u-empty"
    withheld.audio_key = "audio/src/u-empty.m4a"
    withheld.audio_spec_hash = "spec"
    withheld.hosted_audio_url = "https://cdn/u-empty.m4a"
    withheld.audio_duration_served = 2 * 3600.0
    withheld.media_availability = MediaAvailability(state="confirmed_empty")

    save_records(
        tmp_path,
        "src",
        {
            "u-done": episode_to_record(synced),
            "u-pend": episode_to_record(pending),
            "u-big": episode_to_record(oversized),
            "u-noaud": episode_to_record(no_audio),
            "u-empty": episode_to_record(withheld),
        },
    )
    kwargs = dict(asr_enabled=True, asr_pipeline_version="3", local_max_duration_hours=4)
    items = pending_transcribe_items(tmp_path, "src", **kwargs)
    estimate = estimate_transcribe_shard_work(tmp_path, "src", **kwargs)

    assert {uid for uid, _ in items} == {"u-pend", "u-big"}  # synced, no-audio, withheld excluded
    assert sum(w for _, w in items) == estimate.shard_weight()
    weights = dict(items)
    assert weights["u-pend"] == 3600.0  # local: recording-duration proxy
    assert weights["u-big"] == 1.0  # blocked (>4h): minimal defer cost


def test_pending_transcribe_items_empty_when_asr_disabled(tmp_path):
    ep = _ep("x")
    ep.uid = "u-x"
    ep.audio_key = "audio/src/u-x.m4a"
    ep.audio_spec_hash = "spec"
    ep.hosted_audio_url = "https://cdn/u-x.m4a"
    ep.audio_duration_served = 600.0
    save_records(tmp_path, "src", {"u-x": episode_to_record(ep)})
    assert (
        pending_transcribe_items(
            tmp_path, "src", asr_enabled=False, asr_pipeline_version="3", local_max_duration_hours=4
        )
        == []
    )


def test_transcribe_shard_work_accepts_canonical_gpu_route_classification(tmp_path):
    local = _ep("g-local")
    local.uid = "u-local"
    local.audio_key = "audio/src/u-local.m4a"
    local.audio_spec_hash = "spec"
    local.hosted_audio_url = "https://cdn/u-local.m4a"
    local.audio_duration_served = 3600.0

    dispatch = _ep("g-dispatch")
    dispatch.uid = "u-dispatch"
    dispatch.audio_key = "audio/src/u-dispatch.m4a"
    dispatch.audio_spec_hash = "spec"
    dispatch.hosted_audio_url = "https://cdn/u-dispatch.m4a"
    dispatch.audio_duration_served = 8 * 3600.0

    inflight = _ep("g-inflight")
    inflight.uid = "u-inflight"
    inflight.audio_key = "audio/src/u-inflight.m4a"
    inflight.audio_spec_hash = "spec"
    inflight.hosted_audio_url = "https://cdn/u-inflight.m4a"
    inflight.audio_duration_served = 6 * 3600.0

    save_records(
        tmp_path,
        "src",
        {
            "u-local": episode_to_record(local),
            "u-dispatch": episode_to_record(dispatch),
            "u-inflight": episode_to_record(inflight),
        },
    )

    routes = {"u-local": "local", "u-dispatch": "dispatch", "u-inflight": "inflight"}
    estimate = estimate_transcribe_shard_work(
        tmp_path,
        "src",
        asr_enabled=True,
        asr_pipeline_version="3",
        local_max_duration_hours=4,
        route_classifier=lambda ep, _duration: routes[ep.uid],
    )

    assert estimate.local_seconds == 3600.0
    assert estimate.local_items == 1
    assert estimate.dispatch_items == 1
    assert estimate.blocked_items == 0
    assert estimate.inflight_items == 1
    assert estimate.shard_weight() == 3660.0


def test_transcribe_shard_work_treats_timeout_backoff_as_blocked(tmp_path):
    ep = _ep("g-timeout")
    ep.uid = "u-timeout"
    ep.audio_key = "audio/src/u-timeout.m4a"
    ep.audio_spec_hash = "spec"
    ep.hosted_audio_url = "https://cdn/u-timeout.m4a"
    ep.audio_duration_served = 3 * 3600.0
    ep.transcript_timeout_attempts = 1
    ep.transcript_timeout_last_attempt = datetime.now(UTC).isoformat()
    save_records(tmp_path, "src", {ep.uid: episode_to_record(ep)})

    estimate = estimate_transcribe_shard_work(
        tmp_path,
        "src",
        asr_enabled=True,
        asr_pipeline_version="3",
        local_max_duration_hours=4,
    )

    assert estimate.local_items == 0
    assert estimate.local_seconds == 0
    assert estimate.blocked_items == 1
    assert estimate.shard_weight() == 1


def test_transcribe_shard_work_skips_audio_error_episodes(tmp_path):
    """An episode whose audio failed to materialize is not transcribable this run — it must not
    count toward the shard weight or the backlog (run #25: ~600 errored episodes inflated both)."""
    healthy = _ep("g-ok")
    healthy.uid = "u-ok"
    healthy.audio_key = "audio/src/u-ok.m4a"
    healthy.audio_spec_hash = "spec"
    healthy.hosted_audio_url = "https://cdn/u-ok.m4a"
    healthy.audio_duration_served = 1800.0

    errored = _ep("g-err")
    errored.uid = "u-err"
    errored.audio_key = "audio/src/u-err.m4a"
    errored.audio_spec_hash = "spec"
    errored.hosted_audio_url = "https://cdn/u-err.m4a"  # bytes uploaded but flagged broken
    errored.materialize_error = "error"

    save_records(
        tmp_path,
        "src",
        {"u-ok": episode_to_record(healthy), "u-err": episode_to_record(errored)},
    )

    estimate = estimate_transcribe_shard_work(
        tmp_path,
        "src",
        asr_enabled=True,
        asr_pipeline_version="3",
        local_max_duration_hours=4,
    )

    assert estimate.local_items == 1
    assert estimate.local_seconds == 1800.0


def test_transcribe_shard_work_falls_back_to_constant_when_no_known_durations(tmp_path):
    """With no known durations to average against, unknown-duration locals use the constant
    fallback so an all-unknown source still registers as work rather than weighing ~0."""
    unknown = _ep("g-unknown")
    unknown.uid = "u-unknown"
    unknown.audio_key = "audio/src/u-unknown.m4a"
    unknown.audio_spec_hash = "spec"
    unknown.hosted_audio_url = "https://cdn/u-unknown.m4a"
    save_records(tmp_path, "src", {"u-unknown": episode_to_record(unknown)})

    estimate = estimate_transcribe_shard_work(
        tmp_path,
        "src",
        asr_enabled=True,
        asr_pipeline_version="3",
        local_max_duration_hours=4,
        unknown_local_seconds=1234.0,
    )

    assert estimate.local_items == 1
    assert estimate.local_seconds == 1234.0


def test_transcribe_shard_work_is_empty_when_asr_disabled(tmp_path):
    pending_ep = _ep("g-pending")
    pending_ep.uid = "u-pending"
    pending_ep.audio_key = "audio/src/u-pending.m4a"
    pending_ep.audio_spec_hash = "spec"
    pending_ep.hosted_audio_url = "https://cdn/u-pending.m4a"
    pending_ep.audio_duration_served = 3600.0
    save_records(tmp_path, "src", {"u-pending": episode_to_record(pending_ep)})

    assert (
        estimate_transcribe_shard_work(
            tmp_path,
            "src",
            asr_enabled=False,
            asr_pipeline_version="3",
            local_max_duration_hours=4,
        ).shard_weight()
        == 0
    )


def test_transcribe_shard_work_is_empty_for_unknown_source(tmp_path):
    assert (
        estimate_transcribe_shard_work(
            tmp_path,
            "no-such-src",
            asr_enabled=True,
            asr_pipeline_version="3",
            local_max_duration_hours=4,
        ).shard_weight()
        == 0
    )


def test_record_to_episode_roundtrips_with_episode_to_record():
    ep = _ep("g1")
    ep.uid = "u1"
    ep.summary = "s"
    ep.duration = 3723
    ep.media_kind = "hls"
    ep.hosted_audio_url = "https://cdn/u1.m4a"
    ep.audio_key = "k"
    ep.audio_spec_hash = "spec"
    ep.links = {"agenda": "https://x/a"}
    ep.chapters = [{"start": 0, "title": "x"}]
    ep.transcript_url = "https://x/t.vtt"
    ep.materialize_attempts = 2
    ep.materialize_last_attempt = "2026-06-01T00:00:00+00:00"
    ep.transcript_timeout_attempts = 3
    ep.transcript_timeout_last_attempt = "2026-06-02T00:00:00+00:00"
    ep.transcript_invalid_words_attempts = 2
    ep.transcript_invalid_words_last_attempt = "2026-06-03T00:00:00+00:00"
    ep.provider_transcript = {
        "known_good": {
            "url": "https://city.example/transcript.pdf",
            "key": "transcripts/src/u1-provider-abc.pdf",
            "spec_hash": "abc",
            "format": "pdf",
            "basis": "source:s0",
            "synced": False,
            "confidence": None,
        }
    }
    ep.speakers_key = "transcripts/src/u1-provider-diarize-abc.speakers.json"
    ep.speakers_url = "https://cdn/transcripts/src/u1-provider-diarize-abc.speakers.json"
    ep.speakers_spec_hash = "speaker-spec"
    ep.speakers_format = "json"
    ep.speakers_synced = True
    ep.speakers_confidence = 0.9
    ep.speakers_pipeline_version = "1"
    ep.speakers_source = "native"

    back = record_to_episode(episode_to_record(ep))
    for attr in (
        "uid",
        "guid",
        "title",
        "published",
        "body",
        "media_kind",
        "video_url",
        "duration",
        "links",
        "chapters",
        "summary",
        "tags",
        "chapter_tags",
        "llm_tag_candidates",
        "tags_llm_recipe_hash",
        "tags_spec_hash",
        "transcript_key",
        "hosted_audio_url",
        "audio_key",
        "audio_spec_hash",
        "materialize_attempts",
        "materialize_last_attempt",
        "transcript_timeout_attempts",
        "transcript_timeout_last_attempt",
        "transcript_invalid_words_attempts",
        "transcript_invalid_words_last_attempt",
        "provider_transcript",
        "speakers_key",
        "speakers_url",
        "speakers_spec_hash",
        "speakers_format",
        "speakers_synced",
        "speakers_confidence",
        "speakers_pipeline_version",
        "speakers_source",
    ):
        assert getattr(back, attr) == getattr(ep, attr), attr


def test_record_to_episode_timeline_tolerates_unknown_segment_keys():
    # CR2-CP-27: a legacy/newer record's segment dict may carry keys this version's Segment
    # doesn't declare — filter like the sibling _source_media_from_dict/_availability_from_rec
    # rebuilders, rather than raising and failing episode load entirely.
    rec = {
        "provider_guid": "g1",
        "timeline": {
            "version": "v1",
            "segments": [
                {
                    "served_start": 0,
                    "served_end": 10,
                    "kind": "source",
                    "source_id": "s0",
                    "source_start": 0,
                    "source_end": 10,
                    "from_a_future_schema_version": "ignore me",
                }
            ],
        },
    }
    ep = record_to_episode(rec)
    assert ep.timeline is not None
    assert ep.timeline.version == "v1"
    assert ep.timeline.segments[0].source_id == "s0"


def test_record_to_episode_timeline_tolerates_missing_version_key():
    rec = {
        "provider_guid": "g1",
        "timeline": {"segments": []},
    }
    ep = record_to_episode(rec)
    assert ep.timeline is not None
    assert ep.timeline.version == ""


def test_record_to_episode_timeline_tolerates_non_dict_segment_entry():
    # CodeRabbit (PR #877): a non-dict item in the stored segments list (e.g. corrupted JSON)
    # raised AttributeError at s.items(), escaping the (TypeError, ValueError) catch and aborting
    # the whole episode load instead of falling back to None like other malformed-timeline cases.
    rec = {
        "provider_guid": "g1",
        "timeline": {
            "version": "v1",
            "segments": [
                {
                    "served_start": 0,
                    "served_end": 10,
                    "kind": "source",
                    "source_id": "s0",
                    "source_start": 0,
                    "source_end": 10,
                },
                "not-a-dict",
            ],
        },
    }
    ep = record_to_episode(rec)
    assert ep.timeline is not None
    assert len(ep.timeline.segments) == 1  # the malformed entry is dropped, not fatal
    assert ep.timeline.segments[0].source_id == "s0"


def test_record_to_episode_timeline_falls_back_to_none_on_inconsistent_segment():
    # A segment that's internally inconsistent for its own kind (Segment.__post_init__,
    # CR2-CP-13) makes this episode's timeline unrecoverable from the record -- fall back to
    # None (identity/re-plan) rather than raising and aborting the whole episode-list load.
    rec = {
        "provider_guid": "g1",
        "timeline": {
            "version": "v1",
            "segments": [{"served_start": 0, "served_end": 10, "kind": "source"}],
        },
    }
    ep = record_to_episode(rec)
    assert ep.timeline is None


def test_provider_transcript_registry_persists_and_merges():
    ep = _ep("g-provider-transcript")
    ep.uid = "u-provider-transcript"
    ep.provider_transcript = {
        "known_good": {
            "url": "https://city.example/transcript.pdf",
            "key": "transcripts/src/u-provider-transcript-provider-abc.pdf",
            "spec_hash": "abc",
            "format": "pdf",
            "basis": "source:s0",
            "synced": False,
            "confidence": 0.8,
        },
        "candidate": {
            "url": "https://city.example/transcript.pdf",
            "key": "transcripts/src/u-provider-transcript-provider-def.pdf",
            "spec_hash": "def",
            "format": "pdf",
            "basis": "source:s0",
            "synced": False,
            "confidence": None,
        },
    }

    rec = episode_to_record(ep)
    assert rec["provider_transcript"] == ep.provider_transcript
    assert record_to_episode(rec).provider_transcript == ep.provider_transcript

    fresh = _ep("g-provider-transcript")
    fresh.uid = ep.uid
    merge_persisted([fresh], {ep.uid: rec})
    assert fresh.provider_transcript == ep.provider_transcript


def test_timeout_backoff_persists_without_a_transcript_artifact():
    ep = _ep("g-timeout")
    ep.uid = "u-timeout"
    ep.transcript_timeout_attempts = 1
    ep.transcript_timeout_last_attempt = "2026-06-20T12:00:00+00:00"

    rec = episode_to_record(ep)
    assert rec["transcript"]["key"] is None
    back = record_to_episode(rec)
    assert back.transcript_key is None
    assert back.transcript_timeout_attempts == 1
    assert back.transcript_timeout_last_attempt == "2026-06-20T12:00:00+00:00"


def test_invalid_words_backoff_persists_without_a_transcript_artifact():
    ep = _ep("g-invalid-words")
    ep.uid = "u-invalid-words"
    ep.transcript_invalid_words_attempts = 2
    ep.transcript_invalid_words_last_attempt = "2026-06-20T12:00:00+00:00"

    rec = episode_to_record(ep)
    assert rec["transcript"]["key"] is None
    back = record_to_episode(rec)
    assert back.transcript_invalid_words_attempts == 2
    assert back.transcript_invalid_words_last_attempt == "2026-06-20T12:00:00+00:00"


def test_invalid_words_backoff_caps_at_thirty_days():
    ep = _ep("g-invalid-words-huge")
    ep.transcript_invalid_words_attempts = 1 << 30
    ep.transcript_invalid_words_last_attempt = "2026-06-20T12:00:00+00:00"

    assert transcript_invalid_words_backoff_until(ep) == datetime(2026, 7, 20, 12, tzinfo=UTC)


def test_media_decode_quarantine_persists_without_a_transcript_artifact():
    ep = _ep("g-media-decode")
    ep.uid = "u-media-decode"
    ep.transcript_media_error = "decode"
    ep.transcript_media_error_last_attempt = "2026-07-17T12:00:00+00:00"
    ep.transcript_media_error_audio_identity = "audio-key-v1"

    rec = episode_to_record(ep)
    back = record_to_episode(rec)
    assert back.transcript_key is None
    assert back.transcript_media_error == "decode"
    assert back.transcript_media_error_last_attempt == "2026-07-17T12:00:00+00:00"
    assert back.transcript_media_error_audio_identity == "audio-key-v1"


def test_timeout_backoff_accepts_legacy_naive_timestamp_as_utc():
    ep = _ep("g-timeout-naive")
    ep.transcript_timeout_attempts = 1
    ep.transcript_timeout_last_attempt = "2026-06-20T12:00:00"

    assert transcript_timeout_backoff_until(ep) == datetime(2026, 6, 21, 12, tzinfo=UTC)


def test_capped_exponential_backoff_does_not_clamp_fractional_caps_early():
    assert _capped_exponential_backoff(timedelta(days=1), timedelta(hours=36), 1) == timedelta(
        days=1
    )
    assert _capped_exponential_backoff(timedelta(days=1), timedelta(hours=36), 2) == timedelta(
        hours=36
    )


def test_timeout_backoff_caps_extreme_attempt_counts():
    ep = _ep("g-timeout-huge")
    ep.transcript_timeout_attempts = 1 << 30
    ep.transcript_timeout_last_attempt = "2026-06-20T12:00:00+00:00"

    assert transcript_timeout_backoff_until(ep) == datetime(2026, 7, 20, 12, tzinfo=UTC)


def test_timeout_attempts_coerce_malformed_persisted_values_to_zero():
    ep = _ep("g-timeout-malformed")
    ep.uid = "u-timeout-malformed"
    rec = episode_to_record(ep)
    rec["transcript"] = {"timeout_attempts": "not-an-integer"}

    restored = record_to_episode(rec)
    assert restored.transcript_timeout_attempts == 0

    fresh = _ep("g-timeout-malformed")
    fresh.uid = "u-timeout-malformed"
    merge_persisted([fresh], {fresh.uid: rec})
    assert fresh.transcript_timeout_attempts == 0


def test_word_json_pointer_round_trips_without_a_feed_transcript_key():
    ep = _ep("g-search-sidecar")
    ep.transcript_words_key = "transcripts/g-search-sidecar.words.json"
    ep.transcript_words_url = "https://objects.test/transcripts/g-search-sidecar.words.json"

    rec = episode_to_record(ep)
    restored = record_to_episode(rec)
    assert rec["transcript"]["words_key"] == ep.transcript_words_key
    assert restored.transcript_words_key == ep.transcript_words_key


def test_merge_records_is_append_only_with_fresh_winning():
    persisted = {"a": {"uid": "a", "title": "old-a"}, "b": {"uid": "b", "title": "old-b"}}
    fresh = {"b": {"uid": "b", "title": "new-b"}, "c": {"uid": "c", "title": "new-c"}}
    merged = merge_records(persisted, fresh)
    assert set(merged) == {"a", "b", "c"}  # nothing dropped (a left the window but is kept)
    assert merged["b"]["title"] == "new-b"  # fresh wins on collision
    assert merged["a"]["title"] == "old-a"  # persisted-only carried forward


def _rec(uid, days_old):
    when = datetime.now(UTC) - timedelta(days=days_old)
    return {"uid": uid, "published": when.isoformat()}


def test_prune_archive_keeps_everything_at_default_caps():
    records = {f"u{i}": _rec(f"u{i}", i * 30) for i in range(20)}
    assert prune_archive(records, max_items=5000, max_age_years=1000) == records


def test_prune_archive_keeps_newest_n_by_max_items():
    records = {f"u{i}": _rec(f"u{i}", i) for i in range(10)}  # u0 newest, u9 oldest
    kept = prune_archive(records, max_items=3, max_age_years=1000)
    assert set(kept) == {"u0", "u1", "u2"}


def test_prune_archive_drops_records_older_than_max_age():
    records = {"recent": _rec("recent", 10), "ancient": _rec("ancient", 800)}
    kept = prune_archive(records, max_items=5000, max_age_years=1.0)
    assert set(kept) == {"recent"}


def test_prune_archive_keeps_undated_records():
    records = {"dated": _rec("dated", 5), "undated": {"uid": "undated"}}
    kept = prune_archive(records, max_items=5000, max_age_years=1.0)
    assert "undated" in kept  # fail-safe: never drop content we can't date


def test_project_retained_archive_matches_final_merge_then_prune_boundary():
    now = datetime(2026, 7, 24, tzinfo=UTC)
    persisted = {
        "old": {"uid": "old", "published": "2026-07-01T00:00:00+00:00"},
        "updated": {
            "uid": "updated",
            "published": "2026-07-20T00:00:00+00:00",
            "title": "stale",
        },
    }
    fresh = {
        "updated": {
            "uid": "updated",
            "published": "2026-07-23T00:00:00+00:00",
            "title": "fresh",
        },
        "new": {"uid": "new", "published": "2026-07-24T00:00:00+00:00"},
    }

    kept = project_retained_archive(
        persisted,
        fresh,
        max_items=2,
        max_age_years=1000,
        now=now,
    )

    assert set(kept) == {"new", "updated"}
    assert kept["updated"]["title"] == "fresh"


def test_project_retained_archive_preserves_undated_fail_safe():
    now = datetime(2026, 7, 24, tzinfo=UTC)
    kept = project_retained_archive(
        {
            "undated": {"uid": "undated"},
            "old": {"uid": "old", "published": "2020-01-01T00:00:00+00:00"},
        },
        {"new": {"uid": "new", "published": "2026-07-24T00:00:00+00:00"}},
        max_items=5000,
        max_age_years=1,
        now=now,
    )

    assert set(kept) == {"new", "undated"}


def test_body_retention_is_independent_and_demotes_only_audio():
    now = datetime(2026, 7, 24, tzinfo=UTC)
    records = {
        "c-new": {
            "uid": "c-new",
            "body": "Council",
            "published": "2026-07-24T00:00:00+00:00",
            "audio": {"key": "c-new.m4a"},
            "transcript": {"key": "c-new.vtt"},
        },
        "c-old": {
            "uid": "c-old",
            "body": "Council",
            "published": "2026-07-23T00:00:00+00:00",
            "audio": {"key": "c-old.m4a"},
            "transcript": {"key": "c-old.vtt"},
        },
        "c-drop": {
            "uid": "c-drop",
            "body": "Council",
            "published": "2026-07-22T00:00:00+00:00",
        },
        "l-new": {
            "uid": "l-new",
            "body": "Library",
            "published": "2026-07-24T00:00:00+00:00",
            "audio": {"key": "l-new.m4a"},
        },
    }
    kept = project_body_retained_archive(
        records,
        {},
        full_artifact_episodes=1,
        metadata_retention_episodes=2,
        max_age_years=1000,
        now=now,
    )
    assert set(kept) == {"c-new", "c-old", "l-new"}
    assert kept["c-new"]["audio"]["key"] == "c-new.m4a"
    assert "audio" not in kept["c-old"]
    assert kept["c-old"]["transcript"]["key"] == "c-old.vtt"
    assert kept["l-new"]["audio"]["key"] == "l-new.m4a"


def test_calendar_retention_is_per_body():
    when = datetime(2026, 7, 24, tzinfo=UTC)
    records = {
        "c1": AgendaRecord(body="Council", published=when),
        "c2": AgendaRecord(body="Council", published=when - timedelta(days=1)),
        "l1": AgendaRecord(body="Library", published=when),
    }
    assert set(project_calendar_records(records, metadata_retention_episodes=1)) == {"c1", "l1"}


# --- cross-lane write isolation (review/12 §H6) ----------------------------------------


def test_protected_blocks_for_lane():
    # A lane preserves the artifact block(s) it does NOT own from the freshest remote. The audio
    # lane owns both the audio bytes and the media-availability verdict it derives (H16 PR3), plus
    # agenda/minutes artifacts extracted against its complete source archive.
    assert protected_blocks_for_lane("audio") == frozenset(
        {
            "transcript",
            "provider_transcript",
            "speakers",
            "integrity",
            "tags",
            "chapter_tags",
            "llm_tag_candidates",
            "tags_llm_call_attempts",
            "tags_llm_recipe_hash",
            "tags_spec_hash",
            "tags_input_fingerprint",
            "generated_agenda_candidates",
            "generated_chapters",
            "generated_chapters_spec_hash",
            "provider_chapter_titles",
            "judging",
            "moments",
            "resources",
            "slides",
            "diarization",
        }
    )
    assert protected_blocks_for_lane("transcribe") == frozenset(
        {
            "audio",
            "speakers",
            "media_availability",
            "integrity",
            "agenda_text",
            "agenda_backup",
            "minutes_text",
            "minutes_votes",
            "minutes_roster",
            "tags",
            "chapter_tags",
            "llm_tag_candidates",
            "tags_llm_call_attempts",
            "tags_llm_recipe_hash",
            "tags_spec_hash",
            "tags_input_fingerprint",
            "generated_agenda_candidates",
            "generated_chapters",
            "generated_chapters_spec_hash",
            "provider_chapter_titles",
            "reference_chapter_overlays",
            "judging",
            "moments",
            "resources",
            "slides",
            "diarization",
        }
    )
    assert protected_blocks_for_lane("align") == frozenset(
        {
            "audio",
            "speakers",
            "media_availability",
            "integrity",
            "agenda_text",
            "agenda_backup",
            "minutes_text",
            "minutes_votes",
            "minutes_roster",
            "tags",
            "chapter_tags",
            "llm_tag_candidates",
            "tags_llm_call_attempts",
            "tags_llm_recipe_hash",
            "tags_spec_hash",
            "tags_input_fingerprint",
            "generated_agenda_candidates",
            "generated_chapters",
            "generated_chapters_spec_hash",
            "provider_chapter_titles",
            "reference_chapter_overlays",
            "judging",
            "moments",
            "resources",
            "slides",
            "diarization",
        }
    )
    assert protected_blocks_for_lane("diarize") == frozenset(
        {
            "audio",
            "transcript",
            "provider_transcript",
            "media_availability",
            "integrity",
            "agenda_text",
            "agenda_backup",
            "minutes_text",
            "minutes_votes",
            "minutes_roster",
            "tags",
            "chapter_tags",
            "llm_tag_candidates",
            "tags_llm_call_attempts",
            "tags_llm_recipe_hash",
            "tags_spec_hash",
            "tags_input_fingerprint",
            "generated_agenda_candidates",
            "generated_chapters",
            "generated_chapters_spec_hash",
            "provider_chapter_titles",
            "reference_chapter_overlays",
            "judging",
            "moments",
            "resources",
            "slides",
            "diarization",
        }
    )
    assert protected_blocks_for_lane("speaker-identity") == frozenset(
        {
            "audio",
            "transcript",
            "provider_transcript",
            "speakers",
            "media_availability",
            "integrity",
            "agenda_text",
            "agenda_backup",
            "minutes_text",
            "minutes_votes",
            "minutes_roster",
            "tags",
            "chapter_tags",
            "llm_tag_candidates",
            "tags_llm_call_attempts",
            "tags_llm_recipe_hash",
            "tags_spec_hash",
            "tags_input_fingerprint",
            "generated_agenda_candidates",
            "generated_chapters",
            "generated_chapters_spec_hash",
            "provider_chapter_titles",
            "reference_chapter_overlays",
            "judging",
            "resources",
            "slides",
            "diarization",
        }
    )
    assert protected_blocks_for_lane("tag") == frozenset(
        {
            "audio",
            "transcript",
            "provider_transcript",
            "speakers",
            "media_availability",
            "integrity",
            "agenda_text",
            "agenda_backup",
            "minutes_text",
            "minutes_votes",
            "minutes_roster",
            "generated_agenda_candidates",
            "generated_chapters",
            "generated_chapters_spec_hash",
            "provider_chapter_titles",
            "reference_chapter_overlays",
            "judging",
            "moments",
            "resources",
            "slides",
            "diarization",
        }
    )
    # review/53: the judge lane owns only its judging block and preserves every other artifact.
    assert protected_blocks_for_lane("judge") == ARTIFACT_BLOCKS - {"judging"}
    # A full/unscoped run (None) or an unknown lane owns every artifact → protects nothing.
    assert protected_blocks_for_lane(None) == frozenset()
    assert protected_blocks_for_lane("mystery") == frozenset()


def test_merge_preserving_foreign_asr_lane_keeps_remote_audio():
    # The reported regression: an ASR (transcribe) shard pulled state before an audio run wrote a
    # new hosted-audio URL, so its local audio block is the stale start-of-run snapshot. On push it
    # must keep the remote's newer audio and write only its own fresh transcript.
    remote = {"u1": {"uid": "u1", "title": "old", "audio": {"url": "NEW", "key": "kNEW"}}}
    local = {
        "u1": {
            "uid": "u1",
            "title": "fresh",
            "audio": {"url": None, "key": None},
            "transcript": {"key": "t1", "url": "T", "synced": True},
        }
    }
    merged = merge_preserving_foreign(remote, local, protected_blocks_for_lane("transcribe"))
    assert merged["u1"]["audio"] == {"url": "NEW", "key": "kNEW"}  # remote audio preserved
    assert merged["u1"]["transcript"]["synced"] is True  # local transcript written
    assert merged["u1"]["title"] == "fresh"  # provider/render fields are fresh (local wins)


def test_merge_preserving_foreign_audio_lane_keeps_remote_transcript():
    # Symmetric: an audio run finishing after an ASR run must not erase the fresh transcript.
    remote = {"u1": {"uid": "u1", "audio": {"url": "OLD"}, "transcript": {"key": "tNEW"}}}
    local = {"u1": {"uid": "u1", "audio": {"url": "NEW"}, "transcript": None}}
    merged = merge_preserving_foreign(remote, local, protected_blocks_for_lane("audio"))
    assert merged["u1"]["transcript"] == {"key": "tNEW"}  # remote transcript preserved
    assert merged["u1"]["audio"]["url"] == "NEW"  # local audio written (this lane owns it)


def test_merge_preserving_foreign_audio_lane_keeps_newer_remote_minutes_repair():
    remote = {
        "u1": {
            "uid": "u1",
            "links": {
                "minutes_text_artifact": "https://cdn/new-text",
                "minutes_text_artifact_key": "documents/src/u1/minutes-text-new",
            },
            "minutes_text": {"url": "https://city/minutes", "last_attempt": "new"},
            "minutes_votes": {"url": "https://cdn/new-votes", "items": [{"new": True}]},
            "minutes_roster": {
                "url": "https://cdn/new-roster",
                "members": [{"name": "Ann Lee", "status": "present"}],
                "status": "parsed@8",
            },
            "stage_completion": {
                "minutes_text": {"state": "complete-empty", "version": "3", "output": None}
            },
        }
    }
    local = {
        "u1": {
            "uid": "u1",
            "links": {
                "minutes_text_artifact": "https://cdn/old-text",
                "minutes_text_artifact_key": "documents/src/u1/minutes-text-old",
            },
            "minutes_text": {"url": "https://city/minutes", "last_attempt": "old"},
            "minutes_votes": {"url": "https://cdn/old-votes", "items": []},
            "minutes_roster": {
                "url": "https://cdn/old-roster",
                "members": [],
                "status": "parsed@4",
            },
            "stage_completion": {
                "minutes_text": {"state": "complete-empty", "version": "3", "output": None}
            },
        }
    }
    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("audio"), lane="audio"
    )
    rec = merged["u1"]
    assert rec["minutes_roster"] == remote["u1"]["minutes_roster"]
    assert rec["minutes_votes"] == remote["u1"]["minutes_votes"]
    assert rec["minutes_text"] == remote["u1"]["minutes_text"]
    assert rec["links"] == remote["u1"]["links"]
    assert rec["stage_completion"] == remote["u1"]["stage_completion"]


def test_merge_preserving_foreign_audio_lane_defers_to_reset_tombstone_for_unchanged_local():
    # TOCTOU regression: AgendaTextStage's reuse fast-path decided this uid's
    # agenda_text_artifact_key was already present and left it byte-for-byte unchanged for the
    # rest of the run. A concurrent agenda/chapter maintenance reset tombstoned it in `remote`
    # (an explicit `None`) after that decision but before this push. Without `agenda_link_baseline`
    # the audio lane "owns" `links` and would resurrect the stale key; with it, it must not.
    remote = {"u1": {"uid": "u1", "links": {"agenda_text_artifact_key": None}}}
    local = {"u1": {"uid": "u1", "links": {"agenda_text_artifact_key": "stale-key"}}}
    baseline = {"u1": {"agenda_text_artifact_key": "stale-key"}}  # what this run started from
    merged = merge_preserving_foreign(
        remote,
        local,
        protected_blocks_for_lane("audio"),
        lane="audio",
        agenda_link_baseline=baseline,
    )
    assert merged["u1"]["links"]["agenda_text_artifact_key"] is None


def test_merge_preserving_foreign_audio_lane_keeps_fresh_local_value_over_stale_baseline():
    # The very next normal run after a reset: local re-derived a genuinely fresh value this run
    # (it differs from the baseline it started from), so it must win even though `remote` still
    # shows the reset's tombstone — un-tombstoning must still work.
    remote = {"u1": {"uid": "u1", "links": {"agenda_text_artifact_key": None}}}
    local = {"u1": {"uid": "u1", "links": {"agenda_text_artifact_key": "fresh-key"}}}
    baseline = {"u1": {"agenda_text_artifact_key": None}}  # null at the start of this run too
    merged = merge_preserving_foreign(
        remote,
        local,
        protected_blocks_for_lane("audio"),
        lane="audio",
        agenda_link_baseline=baseline,
    )
    assert merged["u1"]["links"]["agenda_text_artifact_key"] == "fresh-key"


def test_merge_preserving_foreign_audio_lane_without_baseline_keeps_prior_behavior():
    # No baseline supplied (e.g. a caller that hasn't been updated, or a non-reset-adjacent push):
    # behavior is byte-for-byte the pre-existing "owned links always win" rule.
    remote = {"u1": {"uid": "u1", "links": {"agenda_text_artifact_key": None}}}
    local = {"u1": {"uid": "u1", "links": {"agenda_text_artifact_key": "stale-key"}}}
    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("audio"), lane="audio"
    )
    assert merged["u1"]["links"]["agenda_text_artifact_key"] == "stale-key"


def test_merge_preserving_foreign_ignores_agenda_link_baseline_for_other_link_keys():
    # The tombstone-deferral rule is scoped to RESET_GUARDED_AGENDA_LINK_KEYS only; an unrelated
    # links key that happens to equal its "baseline" is unaffected even if remote diverged.
    remote = {"u1": {"uid": "u1", "links": {"agenda_portal": "https://remote.example/portal"}}}
    local = {"u1": {"uid": "u1", "links": {"agenda_portal": "https://local.example/portal"}}}
    baseline = {"u1": {"agenda_portal": "https://local.example/portal"}}
    merged = merge_preserving_foreign(
        remote,
        local,
        protected_blocks_for_lane("audio"),
        lane="audio",
        agenda_link_baseline=baseline,
    )
    assert merged["u1"]["links"]["agenda_portal"] == "https://local.example/portal"


def test_merge_preserving_foreign_non_audio_lane_ignores_agenda_link_baseline():
    # The deferral rule only ever applies to the audio lane (the sole owner of these keys); an
    # unscoped/full run (lane=None, owns everything, so the "not owned" short-circuit doesn't
    # apply either) must not activate it even given a baseline that would otherwise trigger it.
    remote = {"u1": {"uid": "u1", "links": {"agenda_text_artifact_key": None}}}
    local = {"u1": {"uid": "u1", "links": {"agenda_text_artifact_key": "stale-key"}}}
    baseline = {"u1": {"agenda_text_artifact_key": "stale-key"}}
    merged = merge_preserving_foreign(
        remote,
        local,
        protected_blocks_for_lane(None),
        lane=None,
        agenda_link_baseline=baseline,
    )
    assert merged["u1"]["links"]["agenda_text_artifact_key"] == "stale-key"


def test_merge_preserving_foreign_keeps_remote_decoded_plan_over_stale_audio_snapshot():
    remote = {
        "u1": {
            "uid": "u1",
            "title": "old title",
            "sources": [{"id": "s0", "duration": 100.0, "duration_basis": "decoded"}],
            "timeline": {"version": "silence:2+swagit-concat:1", "segments": []},
            "chapters": [{"title": "remote chapter", "start": 1.0}],
            "chapters_basis": "served:silence:2+swagit-concat:1",
            "audio": {"url": "REMOTE", "key": "decoded-key", "spec_hash": "decoded-spec"},
            "transcript": {"key": "remote-transcript"},
        },
        "u2": {
            "uid": "u2",
            "sources": [{"id": "s0", "duration": 200.0, "duration_basis": "decoded"}],
            "timeline": {"version": "silence:2+swagit-concat:1", "segments": []},
            "audio": {"url": "REMOTE2", "key": "decoded-key-2", "spec_hash": "decoded-spec-2"},
        },
    }
    local = {
        "u1": {
            "uid": "u1",
            "title": "fresh title",
            "sources": [{"id": "s0", "duration": 101.0, "duration_basis": "container"}],
            "timeline": {"version": "silence:2+swagit-concat:1", "segments": []},
            "chapters": [{"title": "local stale chapter", "start": 2.0}],
            "chapters_basis": "served:silence:2+swagit-concat:1",
            "audio": {"url": "LOCAL", "key": "container-key", "spec_hash": "container-spec"},
            "transcript": {"key": "local-stale-transcript"},
        },
        "u2": {
            "uid": "u2",
            "sources": [],
            "timeline": {"version": "silence:2+swagit-concat:1", "segments": []},
            "chapters": [{"title": "stale local chapter", "start": 3.0}],
            "audio": {"url": "LOCAL2", "key": "missing-source-key", "spec_hash": "missing-spec"},
            "transcript": {"key": "stale-local-transcript"},
        },
    }

    merged = merge_preserving_foreign(remote, local, protected_blocks_for_lane("audio"))

    assert merged["u1"]["title"] == "fresh title"
    assert merged["u1"]["sources"] == remote["u1"]["sources"]
    assert merged["u1"]["timeline"] == remote["u1"]["timeline"]
    assert merged["u1"]["chapters"] == remote["u1"]["chapters"]
    assert merged["u1"]["audio"] == remote["u1"]["audio"]
    assert merged["u1"]["transcript"] == remote["u1"]["transcript"]
    assert merged["u2"]["sources"] == remote["u2"]["sources"]
    assert merged["u2"]["audio"] == remote["u2"]["audio"]
    assert "chapters" not in merged["u2"]
    assert "transcript" not in merged["u2"]


def test_merge_preserving_foreign_writes_local_decoded_plan_over_remote_container_plan():
    remote = {
        "u1": {
            "uid": "u1",
            "sources": [{"id": "s0", "duration": 101.0, "duration_basis": "container"}],
            "timeline": {"version": "silence:2+swagit-concat:1", "segments": []},
            "audio": {"url": "REMOTE", "key": "container-key", "spec_hash": "container-spec"},
        }
    }
    local = {
        "u1": {
            "uid": "u1",
            "sources": [{"id": "s0", "duration": 100.0, "duration_basis": "decoded"}],
            "timeline": {"version": "silence:2+swagit-concat:1", "segments": []},
            "audio": {"url": "LOCAL", "key": "decoded-key", "spec_hash": "decoded-spec"},
        }
    }

    merged = merge_preserving_foreign(remote, local, protected_blocks_for_lane("audio"))

    assert merged["u1"]["sources"] == local["u1"]["sources"]
    assert merged["u1"]["timeline"] == local["u1"]["timeline"]
    assert merged["u1"]["audio"] == local["u1"]["audio"]


def test_merge_preserving_foreign_audio_lane_keeps_remote_provider_transcript():
    remote = {
        "u1": {
            "uid": "u1",
            "provider_transcript": {"known_good": {"key": "provider", "confidence": 0.8}},
        }
    }
    local = {"u1": {"uid": "u1", "audio": {"url": "NEW"}, "provider_transcript": None}}
    merged = merge_preserving_foreign(remote, local, protected_blocks_for_lane("audio"))
    assert merged["u1"]["provider_transcript"] == {
        "known_good": {"key": "provider", "confidence": 0.8}
    }
    assert merged["u1"]["audio"]["url"] == "NEW"


def test_merge_preserving_foreign_transcribe_lane_keeps_remote_availability():
    # An ASR (transcribe) shard does not own the audio-derived availability verdict; on push it must
    # preserve the freshest remote one rather than regress it with its stale snapshot (H16 PR3).
    remote = {"u1": {"uid": "u1", "media_availability": {"state": "confirmed_empty"}}}
    local = {"u1": {"uid": "u1", "media_availability": None, "transcript": {"key": "t1"}}}
    merged = merge_preserving_foreign(remote, local, protected_blocks_for_lane("transcribe"))
    assert merged["u1"]["media_availability"] == {"state": "confirmed_empty"}
    assert merged["u1"]["transcript"] == {"key": "t1"}


def test_merge_preserving_foreign_transcribe_lane_keeps_remote_speakers():
    remote = {"u1": {"uid": "u1", "speakers": {"key": "speaker-json", "synced": True}}}
    local = {"u1": {"uid": "u1", "speakers": None, "transcript": {"key": "t1"}}}
    merged = merge_preserving_foreign(remote, local, protected_blocks_for_lane("transcribe"))
    assert merged["u1"]["speakers"] == {"key": "speaker-json", "synced": True}
    assert merged["u1"]["transcript"] == {"key": "t1"}


def test_merge_preserving_foreign_diarize_lane_keeps_remote_transcript():
    remote = {"u1": {"uid": "u1", "transcript": {"key": "provider-align", "synced": True}}}
    local = {"u1": {"uid": "u1", "transcript": None, "speakers": {"key": "speaker-json"}}}
    merged = merge_preserving_foreign(remote, local, protected_blocks_for_lane("diarize"))
    assert merged["u1"]["transcript"] == {"key": "provider-align", "synced": True}
    assert merged["u1"]["speakers"] == {"key": "speaker-json"}


def test_merge_preserving_foreign_chapter_agenda_lane_merges_candidates_and_preserves_locator():
    remote = {
        "u1": {
            "uid": "u1",
            "generated_agenda_candidates": {
                "status": "old",
                "recipe": "r-old",
                "items": [{"index": 0, "title": "Old Item"}],
                "locator_status": "completed",
                "boundary_artifact_key": "boundary/u1/b1.json",
                "transcript_unit_source": "words",
            },
            "generated_chapters": [{"start": 10.0, "title": "Old Item"}],
            "generated_chapters_spec_hash": "b1",
        }
    }
    local = {
        "u1": {
            "uid": "u1",
            "generated_agenda_candidates": {
                "status": "completed",
                "recipe": "r-new",
                "items": [{"index": 0, "title": "New Item"}],
            },
            "generated_chapters": None,
        }
    }
    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("chapter-agenda"), lane="chapter-agenda"
    )
    cand = merged["u1"]["generated_agenda_candidates"]
    assert cand["status"] == "completed"
    assert cand["recipe"] == "r-new"
    assert cand["items"] == [{"index": 0, "title": "New Item"}]
    assert cand["locator_status"] == "completed"
    assert cand["boundary_artifact_key"] == "boundary/u1/b1.json"
    assert cand["transcript_unit_source"] == "words"
    assert merged["u1"]["generated_chapters"] == [{"start": 10.0, "title": "Old Item"}]
    assert merged["u1"]["generated_chapters_spec_hash"] == "b1"


def test_merge_preserving_foreign_chapter_locator_lane_merges_candidates_and_preserves_agenda():
    remote = {
        "u1": {
            "uid": "u1",
            "generated_agenda_candidates": {
                "status": "completed",
                "recipe": "r-agenda",
                "items": [{"index": 0, "title": "Agenda Item"}],
            },
            "generated_chapters": None,
        }
    }
    local = {
        "u1": {
            "uid": "u1",
            "generated_agenda_candidates": {
                "status": "stale-ignore",
                "recipe": "r-stale",
                "items": [{"index": 0, "title": "Stale Item"}],
                "locator_status": "completed",
                "boundary_artifact_key": "boundary/u1/b2.json",
                "boundary_artifact_url": "https://cdn/b2.json",
                "transcript_unit_source": "vtt",
            },
            "generated_chapters": [{"start": 25.0, "title": "Agenda Item"}],
            "generated_chapters_spec_hash": "b2",
        }
    }
    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("chapter-locator"), lane="chapter-locator"
    )
    cand = merged["u1"]["generated_agenda_candidates"]
    assert cand["status"] == "completed"
    assert cand["recipe"] == "r-agenda"
    assert cand["items"] == [{"index": 0, "title": "Agenda Item"}]
    assert cand["locator_status"] == "completed"
    assert cand["boundary_artifact_key"] == "boundary/u1/b2.json"
    assert cand["boundary_artifact_url"] == "https://cdn/b2.json"
    assert cand["transcript_unit_source"] == "vtt"
    assert merged["u1"]["generated_chapters"] == [{"start": 25.0, "title": "Agenda Item"}]
    assert merged["u1"]["generated_chapters_spec_hash"] == "b2"


def test_merge_preserving_foreign_chapter_lane_keeps_candidate_deletion():
    remote = {
        "u1": {
            "uid": "u1",
            "generated_agenda_candidates": {
                "status": "completed",
                "recipe": "old-agenda-recipe",
                "locator_status": "completed",
                "boundary_artifact_key": "boundary/u1/old.json",
            },
        }
    }
    local = {"u1": {"uid": "u1"}}

    merged = merge_preserving_foreign(
        remote,
        local,
        protected_blocks_for_lane("chapter"),
        lane="chapter",
        owned_uids=frozenset({"u1"}),
    )

    assert "generated_agenda_candidates" not in merged["u1"]


def test_merge_preserving_foreign_unrelated_lane_preserves_entire_agenda_block():
    remote = {
        "u1": {
            "uid": "u1",
            "generated_agenda_candidates": {
                "status": "completed",
                "recipe": "r1",
                "locator_status": "completed",
            },
            "generated_chapters": [{"start": 5.0, "title": "Item"}],
        }
    }
    local = {
        "u1": {
            "uid": "u1",
            "generated_agenda_candidates": None,
            "generated_chapters": None,
            "transcript": {"key": "t1"},
        }
    }
    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("transcribe"), lane="transcribe"
    )
    assert merged["u1"]["generated_agenda_candidates"] == {
        "status": "completed",
        "recipe": "r1",
        "locator_status": "completed",
    }
    assert merged["u1"]["generated_chapters"] == [{"start": 5.0, "title": "Item"}]
    assert merged["u1"]["transcript"] == {"key": "t1"}


def test_availability_block_round_trips():
    from citypods.availability import CONFIRMED_EMPTY, MediaAvailability

    ep = _ep("g")
    ep.media_availability = MediaAvailability(
        state=CONFIRMED_EMPTY,
        reason="silence confirmed",
        source_fingerprint="abc123",
        profile="noise=-40",
        silent_confirmations=2,
    )
    back = record_to_episode(episode_to_record(ep))
    assert back.media_availability == ep.media_availability


def test_availability_absent_on_unclassified_record():
    ep = _ep("g")
    rec = episode_to_record(ep)
    assert rec["media_availability"] is None
    assert record_to_episode(rec).media_availability is None


def test_merge_preserving_foreign_unions_new_and_remote_only_uids():
    remote = {"r": {"uid": "r", "audio": {"url": "R"}}}
    local = {"newbie": {"uid": "newbie", "audio": {"url": "L"}}}
    merged = merge_preserving_foreign(remote, local, frozenset({"audio"}))
    assert set(merged) == {"r", "newbie"}  # remote-only uid kept; new local uid added
    assert merged["r"]["audio"]["url"] == "R"
    assert merged["newbie"]["audio"]["url"] == "L"  # taken whole (no remote counterpart to protect)


def test_merge_preserving_foreign_never_drops_a_block_remote_lacks():
    # Protected block, but remote lacks it → keep local's so an artifact is never lost.
    remote = {"u1": {"uid": "u1", "audio": {"url": "NEW"}}}  # no transcript on remote
    local = {"u1": {"uid": "u1", "audio": {"url": "OLD"}, "transcript": {"key": "t1"}}}
    merged = merge_preserving_foreign(remote, local, frozenset({"transcript"}))
    assert merged["u1"]["transcript"] == {"key": "t1"}  # local transcript kept (remote had none)
    assert merged["u1"]["audio"]["url"] == "OLD"  # audio not protected here → local value


def test_merge_preserving_foreign_preserves_remote_cleared_protected_blocks():
    # When remote explicitly clears or empties a protected block (None, [], {}), that
    # cleared state must be preserved over a stale local runner's snapshot value.
    remote = {
        "u1": {
            "uid": "u1",
            "generated_chapters": None,
            "generated_chapters_spec_hash": "hash_new",
            "tags": [],
            "llm_tag_candidates": None,
        }
    }
    local = {
        "u1": {
            "uid": "u1",
            "generated_chapters": [{"start": 10.0, "title": "Stale"}],
            "generated_chapters_spec_hash": "hash_old",
            "tags": ["stale_tag"],
            "llm_tag_candidates": [{"tag": "candidate"}],
            "audio": {"url": "AUDIO_FRESH"},
        }
    }
    protected = protected_blocks_for_lane("audio")
    merged = merge_preserving_foreign(remote, local, protected)
    assert merged["u1"]["generated_chapters"] is None
    assert merged["u1"]["generated_chapters_spec_hash"] == "hash_new"
    assert merged["u1"]["tags"] == []
    assert merged["u1"]["llm_tag_candidates"] is None
    assert merged["u1"]["audio"] == {"url": "AUDIO_FRESH"}


def test_merge_preserving_foreign_owned_uids_none_is_unchanged_behavior():
    # owned_uids=None must reproduce today's source-atomic merge byte-for-byte (audio/align/full).
    remote = {"u1": {"uid": "u1", "audio": {"url": "R"}, "transcript": {"key": "tR"}}}
    local = {"u1": {"uid": "u1", "audio": {"url": "L"}, "transcript": {"key": "tL"}}}
    protected = protected_blocks_for_lane("transcribe")
    assert merge_preserving_foreign(remote, local, protected) == merge_preserving_foreign(
        remote, local, protected, owned_uids=None
    )


def test_merge_preserving_foreign_owned_uids_prevents_sibling_uid_regression():
    # The reviewer's race (review/18 §2.1): two transcribe shards split one source. Both pulled the
    # full snapshot, so shard B's `local` carries a snapshot-stale transcript for uid1 (owned by A).
    # Shard A already wrote uid1's fresh transcript into remote. Shard B owns only uid2 — its merge
    # must NOT regress uid1's fresh transcript with B's stale snapshot copy.
    remote = {
        "uid1": {"uid": "uid1", "transcript": {"key": "FRESH-from-A", "synced": True}},
        "uid2": {"uid": "uid2", "transcript": None},
    }
    local = {  # shard B's whole-source view, stale for uid1
        "uid1": {"uid": "uid1", "transcript": {"key": "STALE-snapshot", "synced": False}},
        "uid2": {"uid": "uid2", "transcript": {"key": "FRESH-from-B", "synced": True}},
    }
    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("transcribe"), owned_uids=frozenset({"uid2"})
    )
    assert merged["uid1"]["transcript"]["key"] == "FRESH-from-A"  # sibling not regressed
    assert merged["uid2"]["transcript"]["key"] == "FRESH-from-B"  # owned uid written


def test_merge_preserving_foreign_unowned_new_uid_carries_no_artifact_block():
    # §2.2 unowned-uid rule: a uid discovered this run but owned by no one contributes provider/
    # render fields but NO artifact block (a sibling will own and write it).
    remote: dict = {}
    local = {
        "newbie": {
            "uid": "newbie",
            "title": "T",
            "audio": {"url": "L"},
            "transcript": {"key": "tL"},
        }
    }
    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("transcribe"), owned_uids=frozenset()
    )
    assert merged["newbie"]["title"] == "T"  # provider/render fields kept
    assert "audio" not in merged["newbie"]  # artifact blocks dropped
    assert "transcript" not in merged["newbie"]


def test_merge_preserving_foreign_better_remote_plan_keeps_owned_transcript():
    """Regression (GH#831 first long Modal canary): a transcribe worker's just-written transcript
    was silently deleted when remote's plan rank advanced mid-run and remote had no transcript.
    The VTT/words artifact is already uploaded (lease reaper infers done from artifact presence),
    so a null transcript block is a permanent, invisible loss. The owned block must survive a
    better-but-transcript-less remote plan."""
    remote = {
        "u1": {
            "uid": "u1",
            # Strictly-better remote plan (decoded > container) — triggers the preservation path.
            "sources": [{"id": "s0", "duration": 100.0, "duration_basis": "decoded"}],
            "timeline": {"version": "silence:2", "segments": []},
            "audio": {"url": "REMOTE", "key": "decoded-key", "spec_hash": "decoded-spec"},
            # ...but remote has NO transcript yet (this is the first transcription).
        }
    }
    local = {
        "u1": {
            "uid": "u1",
            "sources": [{"id": "s0", "duration": 101.0, "duration_basis": "container"}],
            "timeline": {"version": "silence:2", "segments": []},
            "audio": {"url": "LOCAL", "key": "container-key", "spec_hash": "container-spec"},
            "transcript": {"key": "transcripts/src/u1-asr-abc.vtt", "synced": True},
        }
    }

    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("transcribe"), owned_uids=frozenset({"u1"})
    )

    # The freshly-written, owned transcript survives...
    assert merged["u1"]["transcript"] == {"key": "transcripts/src/u1-asr-abc.vtt", "synced": True}
    # ...while the non-owned audio + the better remote plan still win (protected/planning behavior).
    assert merged["u1"]["audio"] == remote["u1"]["audio"]
    assert merged["u1"]["sources"] == remote["u1"]["sources"]


def test_merge_preserving_foreign_better_remote_plan_still_replaces_owned_from_truthy_remote():
    """The preservation path must still REPLACE an owned block when remote actually has a fresher
    value for it (the legitimate audio-lane case: a stale container-plan audio yields to remote's
    decoded-plan audio). Only *dropping* an owned block remote lacks is disallowed."""
    remote = {
        "u1": {
            "uid": "u1",
            "sources": [{"id": "s0", "duration": 100.0, "duration_basis": "decoded"}],
            "timeline": {"version": "silence:2", "segments": []},
            "audio": {"url": "REMOTE-DECODED", "key": "decoded-key", "spec_hash": "decoded-spec"},
        }
    }
    local = {
        "u1": {
            "uid": "u1",
            "sources": [{"id": "s0", "duration": 101.0, "duration_basis": "container"}],
            "timeline": {"version": "silence:2", "segments": []},
            "audio": {"url": "LOCAL-CONTAINER", "key": "container-key", "spec_hash": "c-spec"},
        }
    }

    merged = merge_preserving_foreign(remote, local, protected_blocks_for_lane("audio"))

    assert merged["u1"]["audio"] == remote["u1"]["audio"]  # owned audio yields to fresher remote


def _dallas_landmark_records() -> tuple[dict, dict]:
    """Dallas Landmark a1de3377 (Nov 2026): the moments lane's start-of-run snapshot (stale
    decoded plan + old audio) against remote after the audio lane re-planned (fresh concat plan,
    stream-sample basis) and rendered new audio from it."""
    stale = {
        "uid": "u1",
        "sources": [{"id": "s0", "duration": 7720.37, "duration_basis": "decoded"}],
        "timeline": {"version": "silence:3+swagit-concat:1", "segments": ["stale"]},
        "source_chapters": [{"title": "a", "start": 0}],
        "chapters": [{"title": "a", "start": 0}],
        "chapters_basis": "served",
        "audio": {"key": "old-key", "duration_served": 7114.857},
        "moments": {"items": ["fresh-moment"]},
    }
    fresh = {
        "uid": "u1",
        "sources": [
            {"id": "s0", "duration": 7000.0, "duration_basis": "stream-sample"},
            {"id": "s1", "duration": 343.46, "duration_basis": "stream-sample"},
        ],
        "timeline": {"version": "silence:3+swagit-concat:1", "segments": ["fresh"]},
        "source_chapters": [{"title": "a", "start": 0}],
        "chapters": [{"title": "a", "start": 12.0}],
        "chapters_basis": "served",
        "audio": {"key": "new-key", "duration_served": 7248.995},
    }
    return stale, fresh


def test_merge_preserving_foreign_non_audio_lane_keeps_remote_plan_with_remote_audio():
    """Regression (Dallas Landmark a1de3377): a lane that does not own audio keeps remote's audio,
    so it must keep the plan that audio was rendered from. Before the fix the moments lane's stale
    decoded plan outranked the fresh stream-sample plan and won, leaving new audio under the old
    timeline -- re-flagged by the integrity audit on every run."""
    stale, fresh = _dallas_landmark_records()

    merged = merge_preserving_foreign(
        {"u1": fresh}, {"u1": stale}, protected_blocks_for_lane("moments"), lane="moments"
    )["u1"]

    assert merged["audio"] == fresh["audio"]
    for key in ("sources", "timeline", "source_chapters", "chapters", "chapters_basis"):
        assert merged[key] == fresh[key], key
    assert merged["moments"] == stale["moments"]  # the lane's own block is still written


def test_merge_preserving_foreign_non_audio_lane_keeps_remote_plan_on_equal_rank():
    # Same race once concat planning stamps a decoded basis: ranks tie, and a tie must not hand
    # the plan to the stale non-audio snapshot either.
    stale, fresh = _dallas_landmark_records()
    for src in fresh["sources"]:
        src["duration_basis"] = "decoded"

    merged = merge_preserving_foreign(
        {"u1": fresh}, {"u1": stale}, protected_blocks_for_lane("transcribe")
    )["u1"]

    assert merged["timeline"] == fresh["timeline"]
    assert merged["sources"] == fresh["sources"]


def test_merge_preserving_foreign_better_remote_plan_still_reconciles_owned_transcript():
    # Ordering guard: the rank check runs before the audio-protected planning copy, so a strictly
    # better remote plan still replaces a transcript the lane built on the old plan.
    stale, fresh = _dallas_landmark_records()
    for src in fresh["sources"]:
        src["duration_basis"] = "decoded"
    stale["sources"][0]["duration_basis"] = "container"
    stale["transcript"] = {"key": "old-plan-transcript"}
    fresh["transcript"] = {"key": "new-plan-transcript"}

    merged = merge_preserving_foreign(
        {"u1": fresh}, {"u1": stale}, protected_blocks_for_lane("transcribe")
    )["u1"]

    assert merged["transcript"] == fresh["transcript"]
    assert merged["timeline"] == fresh["timeline"]


def test_merge_preserving_foreign_audio_lane_still_writes_its_fresh_plan():
    # The audio lane owns planning: its fresh re-plan replaces remote's equal-rank plan.
    stale, fresh = _dallas_landmark_records()
    for src in fresh["sources"]:
        src["duration_basis"] = "decoded"

    merged = merge_preserving_foreign(
        {"u1": stale}, {"u1": fresh}, protected_blocks_for_lane("audio"), lane="audio"
    )["u1"]

    assert merged["audio"] == fresh["audio"]
    assert merged["timeline"] == fresh["timeline"]
    assert merged["sources"] == fresh["sources"]


def test_merge_preserving_foreign_scoped_lane_does_not_clobber_fresher_links_key():
    # The reported regression (confirmed live via audio.yml diagnostics, Aug 16): chapter-agenda
    # never writes any `links` key, but it still merges the whole record for sources it also
    # touches. Its own local `links` snapshot, pulled before a concurrent/interleaved audio run
    # wrote a fresh agenda_text_artifact_key, must not overwrite remote's fresher value with that
    # stale copy on push.
    remote = {
        "u1": {
            "uid": "u1",
            "links": {
                "agenda": "https://x/agenda",
                "agenda_text_artifact_key": "documents/x/u1/agenda-abc",
            },
        }
    }
    local = {"u1": {"uid": "u1", "links": {"agenda": "https://x/agenda"}}}  # predates the key

    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("chapter-agenda"), lane="chapter-agenda"
    )

    assert merged["u1"]["links"]["agenda_text_artifact_key"] == "documents/x/u1/agenda-abc"


def test_merge_preserving_foreign_audio_lane_writes_its_own_new_links_key():
    remote = {"u1": {"uid": "u1", "links": {"agenda": "https://x/agenda"}}}
    local = {
        "u1": {
            "uid": "u1",
            "links": {
                "agenda": "https://x/agenda",
                "agenda_text_artifact_key": "documents/x/u1/agenda-fresh",
            },
        }
    }

    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("audio"), lane="audio"
    )

    assert merged["u1"]["links"]["agenda_text_artifact_key"] == "documents/x/u1/agenda-fresh"


def test_merge_preserving_foreign_transcribe_lane_updates_transcript_link_but_not_others():
    # transcribe/align own only the `transcript` link key -- a stale local snapshot of any other
    # key (e.g. `agenda`, which transcribe never writes) must not regress remote's fresher value,
    # exactly like every other scoped lane that doesn't own `links` at all.
    remote = {"u1": {"uid": "u1", "links": {"agenda": "REMOTE-AGENDA", "transcript": "OLD-T"}}}
    local = {"u1": {"uid": "u1", "links": {"agenda": "STALE-LOCAL-AGENDA", "transcript": "NEW-T"}}}

    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("transcribe"), lane="transcribe"
    )

    assert merged["u1"]["links"]["transcript"] == "NEW-T"  # owned by transcribe: local wins
    assert merged["u1"]["links"]["agenda"] == "REMOTE-AGENDA"  # not owned: remote preserved


def test_merge_preserving_foreign_unscoped_run_still_unions_remote_only_links_keys():
    # An unscoped/full run owns every key already in its own local `links`, but -- symmetric with
    # stage_completion's identical merge shape just above -- must not destructively drop a
    # remote-only key this run's `links` simply never touched.
    remote = {"u1": {"uid": "u1", "links": {"agenda": "REMOTE", "transcript": "REMOTE-T"}}}
    local = {"u1": {"uid": "u1", "links": {"agenda": "LOCAL"}}}

    merged = merge_preserving_foreign(remote, local, frozenset())

    assert merged["u1"]["links"] == {"agenda": "LOCAL", "transcript": "REMOTE-T"}


def test_legacy_manifest_carryover(tmp_path):
    # Old per-slug manifest keyed by provider guid.
    slug_dir = tmp_path / "denton-tx"
    slug_dir.mkdir()
    (slug_dir / "audio_manifest.json").write_text(
        json.dumps({"clip-1": {"key": "old/k.m4a", "url": "https://cdn/old.m4a"}})
    )
    ep = _ep("clip-1")
    ep.uid = "u1"
    seeded = migrate_legacy_manifests(tmp_path, [ep])
    assert seeded == 1
    assert ep.hosted_audio_url == "https://cdn/old.m4a"
    assert ep.audio_spec_hash == "legacy"  # reused, not re-encoded


def test_confirmed_dead_recheck_due_flat_interval():
    from citypods.availability import CONFIRMED_EMPTY, MediaAvailability
    from citypods.records import CONFIRMED_DEAD_RECHECK_INTERVAL, confirmed_dead_recheck_due

    now = datetime.now(UTC)
    ep = _ep("g1")

    # Inside the flat window → not due (poll on the flat cadence, no re-download).
    ep.media_availability = MediaAvailability(
        state=CONFIRMED_EMPTY,
        last_check=(now - CONFIRMED_DEAD_RECHECK_INTERVAL / 2).isoformat(),
    )
    assert not confirmed_dead_recheck_due(ep, now)

    # Past the flat window → due for its one periodic recheck.
    ep.media_availability = MediaAvailability(
        state=CONFIRMED_EMPTY,
        last_check=(now - CONFIRMED_DEAD_RECHECK_INTERVAL - timedelta(days=1)).isoformat(),
    )
    assert confirmed_dead_recheck_due(ep, now)

    # No verdict / no anchor → treated as due so a freshly-confirmed episode rechecks once.
    ep.media_availability = None
    assert confirmed_dead_recheck_due(ep, now)


@pytest.mark.parametrize(
    ("state", "age_days", "since_check", "due"),
    [
        ("missing", 3, 2, True),
        ("invalid", 3, 2, True),
        ("missing", 3, 0.5, False),
        ("missing", 15, 2, False),
        # Silence was decoded twice; only absent media is worth asking about again soon.
        ("confirmed_empty", 3, 2, False),
    ],
)
def test_a_new_meeting_with_no_media_is_rechecked_daily(state, age_days, since_check, due):
    from citypods.availability import MediaAvailability
    from citypods.records import confirmed_dead_recheck_due

    now = datetime.now(UTC)
    ep = _ep("g1")
    ep.published = now - timedelta(days=age_days)
    ep.media_availability = MediaAvailability(
        state=state, last_check=(now - timedelta(days=since_check)).isoformat()
    )

    assert confirmed_dead_recheck_due(ep, now) is due


def test_a_failed_recheck_is_not_repeated_on_the_next_run():
    from citypods.availability import MediaAvailability
    from citypods.records import confirmed_dead_recheck_due

    now = datetime(2027, 1, 20, tzinfo=UTC)
    ep = _ep("g1")
    ep.media_availability = MediaAvailability(
        state="missing", last_check=(now - timedelta(days=40)).isoformat()
    )
    ep.materialize_last_attempt = (now - timedelta(hours=1)).isoformat()

    assert not confirmed_dead_recheck_due(ep, now)
    assert confirmed_dead_recheck_due(ep, now + timedelta(days=30))

    # A partial recording's failure can be a render's, so it does not move the recheck.
    ep.media_availability = MediaAvailability(
        state="confirmed_partial", last_check=ep.media_availability.last_check
    )
    assert confirmed_dead_recheck_due(ep, now)


def test_availability_recheck_due_by_verdict():
    from citypods.availability import (
        AVAILABLE,
        CONFIRMED_EMPTY,
        CONFIRMED_PARTIAL,
        SUSPECTED_EMPTY,
        SUSPECTED_PARTIAL,
        MediaAvailability,
    )
    from citypods.records import BACKOFF_BASE, availability_recheck_due

    now = datetime.now(UTC)
    ep = _ep("g1")

    def verdict(state, age):
        ep.media_availability = MediaAvailability(state=state, last_check=(now - age).isoformat())
        return availability_recheck_due(ep, now)

    ep.media_availability = None
    assert not availability_recheck_due(ep, now)
    # Unconfirmed verdicts wait one backoff base so the confirming fetch is independent.
    for state in (SUSPECTED_EMPTY, SUSPECTED_PARTIAL):
        assert not verdict(state, BACKOFF_BASE / 2)
        assert verdict(state, BACKOFF_BASE + timedelta(minutes=1))
    # Confirmed verdicts keep the flat 30-day cadence.
    for state in (CONFIRMED_EMPTY, CONFIRMED_PARTIAL):
        assert not verdict(state, timedelta(days=2))
        assert verdict(state, timedelta(days=31))
    # Playable media never forces a refetch.
    assert not verdict(AVAILABLE, timedelta(days=365))


def test_exact_body_selectors_do_not_change_source_namespace_or_episode_uids():
    original = _city(source={"feed_url": "F"})
    exact = _city(source={"feed_url": "F", "body_exact": ["UDC Advisory Committee"]})
    assert source_key(original) == source_key(exact)
    episode = _ep("clip", body="UDC Advisory Committee")
    comparison = _ep("clip", body="UDC Advisory Committee")
    assign_uids(original, [episode])
    assign_uids(exact, [comparison])
    assert episode.uid == comparison.uid


# review/58 §12.3: the chapter-locator lane owns every locator key, result metadata included.
_STALE_LOCATOR_META = {
    "locator_model": "gemini/gemini-3.5-flash-lite",
    "locator_prompt_version": "locator-v2",
    "locator_routing_version": "size-split-v1",
}
_CURRENT_LOCATOR_META = {
    "locator_model": "deepseek/deepseek-v4-flash",
    "locator_prompt_version": "locator-baseline-v3",
    "locator_routing_version": "size-split-v1",
}


def _agenda_block(**extra):
    return {"status": "completed", "recipe": "r-agenda", "items": [], **extra}


def _push(remote, local, lane):
    return merge_preserving_foreign(
        {"u1": {"uid": "u1", "generated_agenda_candidates": remote}},
        {"u1": {"uid": "u1", "generated_agenda_candidates": local}},
        protected_blocks_for_lane(lane),
        lane=lane,
    )["u1"]["generated_agenda_candidates"]


def test_locator_save_replaces_stale_locator_metadata_on_the_remote():
    remote = _agenda_block(locator_status="completed", locator_recipe="r1", **_STALE_LOCATOR_META)
    local = _agenda_block(locator_status="completed", locator_recipe="r1", **_CURRENT_LOCATOR_META)
    merged = _push(remote, local, "chapter-locator")
    for key, value in _CURRENT_LOCATOR_META.items():
        assert merged[key] == value


def test_locator_save_then_agenda_save_keeps_the_locator_metadata():
    # The locator lane restamps; the agenda lane then pushes its snapshot from before that save.
    remote = _agenda_block(locator_status="completed", locator_recipe="r1", **_STALE_LOCATOR_META)
    after_locator = _push(
        remote,
        _agenda_block(locator_status="completed", locator_recipe="r1", **_CURRENT_LOCATOR_META),
        "chapter-locator",
    )
    agenda_snapshot = _agenda_block(
        locator_status="completed", locator_recipe="r1", **_STALE_LOCATOR_META
    )
    agenda_snapshot["recipe"] = "r-agenda-2"
    after_agenda = _push(after_locator, agenda_snapshot, "chapter-agenda")
    assert after_agenda["recipe"] == "r-agenda-2"  # the agenda lane's own key lands
    for key, value in _CURRENT_LOCATOR_META.items():
        assert after_agenda[key] == value


def test_agenda_save_then_locator_save_keeps_both_lanes_keys():
    remote = _agenda_block(locator_status="completed", locator_recipe="r1", **_STALE_LOCATOR_META)
    after_agenda = _push(
        remote,
        {**remote, "recipe": "r-agenda-2", "locator_model": "stale/other"},
        "chapter-agenda",
    )
    assert after_agenda["recipe"] == "r-agenda-2"
    assert after_agenda["locator_model"] == _STALE_LOCATOR_META["locator_model"]
    locator_snapshot = _agenda_block(
        locator_status="completed", locator_recipe="r1", **_CURRENT_LOCATOR_META
    )
    after_locator = _push(after_agenda, locator_snapshot, "chapter-locator")
    assert after_locator["recipe"] == "r-agenda-2"  # agenda key preserved from the remote
    for key, value in _CURRENT_LOCATOR_META.items():
        assert after_locator[key] == value


def test_locator_lane_removal_of_its_keys_propagates():
    remote = _agenda_block(
        locator_status="completed",
        locator_retry_count=1,
        locator_retry_hint="repair anchors",
        locator_retry_policy="p",
        **_STALE_LOCATOR_META,
    )
    local = _agenda_block(locator_status="completed", **_CURRENT_LOCATOR_META)
    merged = _push(remote, local, "chapter-locator")
    for key in ("locator_retry_count", "locator_retry_hint", "locator_retry_policy"):
        assert key not in merged


def test_agenda_lane_does_not_resurrect_a_locator_key_the_locator_lane_removed():
    remote = _agenda_block(locator_status="completed", **_CURRENT_LOCATOR_META)
    stale_agenda_snapshot = _agenda_block(
        locator_status="repair_pending", locator_retry_hint="old hint", **_STALE_LOCATOR_META
    )
    merged = _push(remote, stale_agenda_snapshot, "chapter-agenda")
    assert "locator_retry_hint" not in merged
    assert merged["locator_status"] == "completed"
    for key, value in _CURRENT_LOCATOR_META.items():
        assert merged[key] == value


def test_agenda_lane_may_still_add_locator_status_where_the_remote_has_none():
    remote = _agenda_block()
    local = _agenda_block(status="not_applicable", locator_status="not_applicable")
    merged = _push(remote, local, "chapter-agenda")
    assert merged["status"] == "not_applicable"
    assert merged["locator_status"] == "not_applicable"


def test_agenda_lane_removes_spent_retry_bookkeeping_from_the_remote_copy():
    """A corrective retry that succeeded must not leave its count and hint on the remote record,
    where a later failure would read the count as already spent."""
    remote = {
        "u1": {
            "uid": "u1",
            "generated_agenda_candidates": {
                "status": "retry_pending",
                "agenda_retry_count": 1,
                "agenda_retry_hint": "Fix the quotes.",
            },
        }
    }
    local = {
        "u1": {
            "uid": "u1",
            "generated_agenda_candidates": {"status": "completed", "recipe": "r"},
        }
    }

    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("chapter-agenda"), lane="chapter-agenda"
    )

    agenda = merged["u1"]["generated_agenda_candidates"]
    assert agenda["status"] == "completed"
    assert "agenda_retry_count" not in agenda and "agenda_retry_hint" not in agenda


def test_locator_lane_leaves_agenda_retry_bookkeeping_alone():
    remote = {
        "u1": {
            "uid": "u1",
            "generated_agenda_candidates": {"status": "retry_pending", "agenda_retry_count": 1},
        }
    }
    local = {"u1": {"uid": "u1", "generated_agenda_candidates": {"status": "retry_pending"}}}

    merged = merge_preserving_foreign(
        remote, local, protected_blocks_for_lane("chapter-locator"), lane="chapter-locator"
    )

    assert merged["u1"]["generated_agenda_candidates"]["agenda_retry_count"] == 1


def test_every_agenda_owning_lane_removes_spent_retry_bookkeeping():
    remote = {
        "u1": {
            "uid": "u1",
            "generated_agenda_candidates": {
                "status": "retry_pending",
                "agenda_retry_count": 1,
                "agenda_retry_hint": "Fix the quotes.",
                "agenda_retry_source": "documents/x",
                "agenda_retry_pipeline": "v",
            },
        }
    }
    local = {"u1": {"uid": "u1", "generated_agenda_candidates": {"status": "completed"}}}

    for lane in ("chapter", None):
        merged = merge_preserving_foreign(remote, local, protected_blocks_for_lane(lane), lane=lane)
        agenda = merged["u1"]["generated_agenda_candidates"]
        assert agenda["status"] == "completed"
        assert not [key for key in agenda if key.startswith("agenda_retry_")], lane


def test_save_records_skips_rewrite_and_dirty_journal_when_unchanged(tmp_path):
    from citypods.models import AgendaRecord
    from citypods.records import (
        calendar_records_path,
        records_path,
        save_calendar_records,
    )
    from citypods.statesync import DIRTY_JOURNAL_NAME, clear_state_dirty

    rec = {"u1": {"uid": "u1", "tags": ["budget"]}}
    save_records(tmp_path, "src", rec)
    dirty_path = tmp_path / DIRTY_JOURNAL_NAME
    assert "sources/src/episodes.json" in dirty_path.read_text()

    clear_state_dirty(tmp_path, "sources/src/episodes.json")
    assert not dirty_path.exists()
    ep_file = records_path(tmp_path, "src")
    ep_file.write_text(ep_file.read_text())  # ensure file exists without touching dirty journal
    save_records(tmp_path, "src", rec)
    assert not dirty_path.exists()

    cal = {
        "u1": AgendaRecord(
            body="Council",
            title="Meeting",
            published=datetime(2020, 5, 1, tzinfo=UTC),
            uid="u1",
        )
    }
    save_calendar_records(tmp_path, "src", cal)
    assert "sources/src/calendar.json" in dirty_path.read_text()
    clear_state_dirty(tmp_path, "sources/src/calendar.json")
    assert not dirty_path.exists()
    assert calendar_records_path(tmp_path, "src").is_file()
    save_calendar_records(tmp_path, "src", cal)
    assert not dirty_path.exists()

    # Invalid UTF-8 bytes on disk are replaced rather than raising UnicodeDecodeError.
    ep_file.write_bytes(b"\xff\xfeinvalid")
    save_records(tmp_path, "src", rec)
    assert "sources/src/episodes.json" in dirty_path.read_text()
    assert load_records(tmp_path, "src") == rec


def _sessions(city, *guids):
    rows = [_ep(guid) for guid in guids]
    assign_uids(city, rows)
    return rows


def test_pinned_uids_follow_the_recording_through_a_reorder_and_an_insert():
    city = _city()
    persisted = {ep.uid: episode_to_record(ep) for ep in _sessions(city, "a", "b")}
    uid_of = {rec["provider_guid"]: uid for uid, rec in persisted.items()}

    rows = _sessions(city, "new", "b", "a")
    pin_persisted_uids(city, rows, persisted)

    assert {ep.guid: ep.uid for ep in rows if ep.guid != "new"} == uid_of
    assert len({ep.uid for ep in rows}) == 3


def test_unknown_guid_keeps_the_computed_uid_for_provider_migration():
    city = _city()
    (old,) = _sessions(city, "granicus-1")
    (new,) = _sessions(city, "swagit-9")
    pin_persisted_uids(city, [new], {old.uid: episode_to_record(old)})
    assert new.uid == old.uid


def _built_from(video_url, built_ref):
    ep = _ep("g")
    ep.uid, ep.video_url = "u1", video_url
    ep.audio_key = "old.m4a"
    ep.sources = [
        SourceMedia(
            id="s0",
            provider="granicus",
            ref=built_ref,
            media_kind="direct",
            duration=None,
            watch_url=None,
        )
    ]
    return episode_to_record(ep)


_CLIP = "https://c.granicus.com/DownloadFile.php?view_id=2&clip_id={}"


@pytest.mark.parametrize(
    "built_ref, foreign",
    [
        (_CLIP.format(5218), True),
        ("https://c.granicus.com/MediaPlayer.php?view_id=9&clip_id=5219", False),
        ("https://other.granicus.com/DownloadFile.php?clip_id=5218", False),
        ("https://media.example/abc.mp4", False),
    ],
)
def test_built_from_other_video_needs_a_provable_mismatch(built_ref, foreign):
    url = _CLIP.format(5219)
    assert built_from_other_video(_built_from(url, built_ref), url) is foreign


def test_data_built_from_another_video_is_neither_attached_nor_preserved():
    url = _CLIP.format(5219)
    stale = _built_from(url, _CLIP.format(5218))
    stale["transcript"] = {"key": "old.vtt"}
    fresh = _ep("g")
    fresh.uid, fresh.video_url = "u1", url

    merge_persisted([fresh], {"u1": stale})
    assert fresh.audio_key is None and not fresh.sources

    merged = merge_preserving_foreign(
        {"u1": stale},
        {"u1": episode_to_record(fresh)},
        protected_blocks_for_lane("audio"),
        lane="audio",
    )
    assert not (merged["u1"].get("transcript") or {}).get("key")
    assert not (merged["u1"].get("audio") or {}).get("key")
    assert not merged["u1"].get("sources")


@pytest.mark.parametrize(
    "local_url, local_built",
    [
        (5219, 5218),  # snapshot taken before the repair
        (5218, 5218),  # snapshot taken before a URL correction
    ],
)
def test_stale_non_audio_lane_cannot_write_another_videos_data(local_url, local_built):
    repaired = _built_from(_CLIP.format(5219), _CLIP.format(5219))
    stale = _built_from(_CLIP.format(local_url), _CLIP.format(local_built))
    stale["transcript"] = {"key": "wrong.vtt"}

    merged = merge_preserving_foreign(
        {"u1": repaired},
        {"u1": stale},
        protected_blocks_for_lane("transcribe"),
        lane="transcribe",
    )

    assert merged["u1"] == repaired


@pytest.mark.parametrize("override_first", [True, False])
def test_stored_uid_is_never_restored_on_top_of_an_override(override_first):
    city = _city()
    (a,) = _sessions(city, "a")
    persisted = {"taken": episode_to_record(a)}
    city.uid_overrides = {"b": "taken"}
    rows = _sessions(city, "b", "a") if override_first else _sessions(city, "a", "b")

    pin_persisted_uids(city, rows, persisted)

    uids = {ep.guid: ep.uid for ep in rows}
    assert uids["b"] == "taken" and uids["a"] != "taken"


def test_same_clip_under_another_view_url_does_not_move_between_uids():
    city = _city()
    view = "https://c.granicus.com/MediaPlayer.php?view_id={}&clip_id=1162"
    (listed,) = _sessions(city, view.format(10))
    twin = _ep(view.format(12))
    twin.uid = "older-twin"
    persisted = {ep.uid: episode_to_record(ep) for ep in (listed, twin)}
    (relisted,) = _sessions(city, view.format(12))

    pin_persisted_uids(city, [relisted], persisted)

    assert relisted.uid == listed.uid


def test_stale_lane_without_a_source_list_cannot_write_over_a_repaired_record():
    repaired = _built_from(_CLIP.format(5219), _CLIP.format(5219))
    stale = _built_from(_CLIP.format(5218), _CLIP.format(5218))
    stale["sources"] = []  # a legacy record: only its video URL says which video it was
    stale["transcript"] = {"key": "wrong.vtt"}

    merged = merge_preserving_foreign(
        {"u1": repaired},
        {"u1": stale},
        protected_blocks_for_lane("transcribe"),
        lane="transcribe",
    )

    assert merged["u1"] == repaired


def test_a_changed_listing_url_does_not_discard_a_concatenations_completed_work():
    def concatenated(url):
        rec = _built_from(url, _CLIP.format(5218))
        rec["sources"] = rec["sources"] * 2  # two source segments, one stored plan
        return rec

    remote = concatenated(_CLIP.format(5219))
    local = concatenated(_CLIP.format(5218))
    local["transcript"] = {"key": "new.vtt"}

    merged = merge_preserving_foreign(
        {"u1": remote}, {"u1": local}, protected_blocks_for_lane("transcribe"), lane="transcribe"
    )

    assert merged["u1"]["transcript"] == {"key": "new.vtt"}


def test_stale_legacy_record_cannot_write_over_a_repair_that_became_a_concatenation():
    remote = _built_from(_CLIP.format(5219), _CLIP.format(5219))
    remote["sources"] = remote["sources"] * 2
    stale = _built_from(_CLIP.format(5218), _CLIP.format(5218))
    stale["sources"] = []
    stale["transcript"] = {"key": "wrong.vtt"}

    merged = merge_preserving_foreign(
        {"u1": remote}, {"u1": stale}, protected_blocks_for_lane("transcribe"), lane="transcribe"
    )

    assert merged["u1"] == remote


def test_transient_backoff_restarts_after_cycle():
    from datetime import UTC, datetime, timedelta

    from citypods import records
    from citypods.models import Episode

    now = datetime(2026, 12, 13, tzinfo=UTC)
    ep = Episode.__new__(Episode)
    ep.materialize_error = "truncated"
    ep.materialize_last_attempt = (now - timedelta(days=2)).isoformat()
    ep.materialize_attempts = 8  # capped 7d delay -> still waiting
    assert records._in_backoff(ep, now) is True
    ep.materialize_attempts = 9  # cycle restarts at 1 day -> 2 days ago is due
    assert records._in_backoff(ep, now) is False
    ep.materialize_error = "decode_error"  # non-transient keeps the long curve
    assert records._in_backoff(ep, now) is True


def test_moment_episode_summary_round_trips_and_older_records_load_empty():
    ep = _ep("moments-summary")
    ep.uid = "uid-moments-summary"
    ep.moment_episode_summary = {
        "text": "The council met.",
        "provider_model": "zai/glm-5.3-flash",
        "source": "single-call",
        "pipeline_version": "3",
        "recipe_hash": "abc",
    }
    rec = episode_to_record(ep)
    assert rec["moments"]["episode_summary"]["text"] == "The council met."
    assert record_to_episode(rec).moment_episode_summary == ep.moment_episode_summary
    # Records written before GH#3272 have no such key and load as an empty dict.
    rec["moments"].pop("episode_summary")
    assert record_to_episode(rec).moment_episode_summary == {}


# ---------------------------------------------------------------------------------------------
# review/76 §6.2: the `diarization` block belongs to the diarize-engine lane
# ---------------------------------------------------------------------------------------------
def test_diarization_block_round_trips_through_the_record():
    from citypods.records import episode_to_record, record_to_episode

    block = {"key": "diarization/s/u-engine-a.json", "pipeline_version": "4", "engine": "tpu-jax"}
    ep = record_to_episode(
        {"uid": "u1", "title": "t", "published": "2026-01-01T00:00:00+00:00", "diarization": block}
    )
    assert ep.diarization == block
    assert episode_to_record(ep)["diarization"] == block
    assert episode_to_record(record_to_episode({"uid": "u2", "title": "t"}))["diarization"] is None


def test_diarize_engine_lane_owns_only_the_diarization_block():
    assert "diarization" in ARTIFACT_BLOCKS
    assert protected_blocks_for_lane("diarize-engine") == ARTIFACT_BLOCKS - {"diarization"}
    # every other lane, including the diarize *stage*, must preserve a worker's commit
    for lane in ("diarize", "transcribe", "audio", "tag", "slides", "speaker-identity"):
        assert "diarization" in protected_blocks_for_lane(lane), lane
    assert "speakers" in protected_blocks_for_lane("diarize-engine")  # and vice versa


def test_a_stale_diarize_stage_snapshot_cannot_overwrite_a_workers_diarization_commit():
    remote = {"u1": {"uid": "u1", "diarization": {"key": "NEW", "pipeline_version": "4"}}}
    stale_local = {
        "u1": {"uid": "u1", "speakers": {"key": "s", "synced": True}, "diarization": None}
    }
    merged = merge_preserving_foreign(remote, stale_local, protected_blocks_for_lane("diarize"))
    assert merged["u1"]["diarization"] == {"key": "NEW", "pipeline_version": "4"}  # preserved
    assert merged["u1"]["speakers"]["synced"] is True  # the stage's own block still lands


def test_a_workers_commit_never_overwrites_the_stages_speakers_block():
    remote = {"u1": {"uid": "u1", "speakers": {"key": "NEWER", "synced": True}}}
    local = {
        "u1": {"uid": "u1", "speakers": None, "diarization": {"key": "k", "pipeline_version": "4"}}
    }
    merged = merge_preserving_foreign(
        remote,
        local,
        protected_blocks_for_lane("diarize-engine"),
        owned_uids=frozenset({"u1"}),
        lane="diarize-engine",
    )
    assert merged["u1"]["speakers"] == {"key": "NEWER", "synced": True}
    assert merged["u1"]["diarization"]["key"] == "k"


def test_pin_keeps_the_record_served_under_the_old_doubled_name():
    city = _city()
    name = "Zoning Commission"
    single = _ep("a")
    single.title = single.body = name
    assign_uids(city, [single])
    old = _ep("a")
    old.title = old.body = f"{name} {name}"
    # Before the parser fix the key held both copies, unlike today's collapsed key.
    date = single.published.date().isoformat()
    old.uid = _key_uid(_author_key(city), "zoning commission zoning commission", date, 0)
    persisted = {e.uid: episode_to_record(e) for e in (single, old)}
    assert len(persisted) == 2

    fresh = _ep("a")
    fresh.title = fresh.body = name
    assign_uids(city, [fresh])
    pin_persisted_uids(city, [fresh], persisted)

    assert fresh.uid == old.uid


def test_failure_stored_under_older_audio_handling_is_retried_once():
    """A shipped fetch fix left failures waiting up to 30 days for their next try."""
    from citypods.media import record_materialize_failure
    from citypods.records import AUDIO_HANDLING_REVISION

    now = datetime(2026, 12, 24, tzinfo=UTC)
    ep = _ep("g1")
    ep.uid = "u1"
    record_materialize_failure(ep, "timeline-cache", now=now)
    assert _in_backoff(ep, now) is True
    stored = episode_to_record(ep)
    assert stored["audio"]["error_revision"] == AUDIO_HANDLING_REVISION

    del stored["audio"]["error_revision"]  # written before the stamp existed
    old = record_to_episode(stored)
    assert _in_backoff(old, now) is False

    record_materialize_failure(old, "timeline-cache", now=now)
    assert _in_backoff(old, now) is True


def test_a_failure_detail_is_stored_redacted_and_cleared_on_success(monkeypatch):
    from citypods.media import clear_materialize_failure, record_materialize_failure

    monkeypatch.setenv("SWAGIT_PROXY_BASE_URL", "https://worker.example/")
    ep = Episode(
        guid="g",
        uid="u",
        title="t",
        published=datetime(2026, 1, 1, tzinfo=UTC),
        video_url="https://src/x.m3u8",
        media_kind="hls",
    )
    record_materialize_failure(
        ep, "timeline-cache", detail="GET https://worker.example/v1?sig=secret failed " + "x" * 400
    )
    audio = episode_to_record(ep)["audio"]
    assert audio["error_detail"].startswith("GET <worker>/v1 failed x")
    assert len(audio["error_detail"]) == 300
    assert record_to_episode({**episode_to_record(ep)}).materialize_error_detail

    clear_materialize_failure(ep)
    assert "error_detail" not in episode_to_record(ep)["audio"]


@pytest.mark.parametrize(
    ("state", "error", "revision", "due"),
    [
        ("missing", "timeline-cache", "7", True),
        ("invalid", "timeline-cache", "9", True),
        # Older verdicts wait for the flat cadence, and current ones have had their look.
        ("missing", "timeline-cache", "6", False),
        ("missing", "timeline-cache", "current", False),
        ("missing", None, "9", False),
        ("confirmed_empty", "timeline-cache", "9", False),
    ],
)
def test_missing_media_is_rechecked_after_audio_handling_changes(state, error, revision, due):
    from citypods.availability import MediaAvailability
    from citypods.records import AUDIO_HANDLING_REVISION, confirmed_dead_recheck_due

    now = datetime.now(UTC)
    ep = _ep("g1")
    ep.media_availability = MediaAvailability(state=state, last_check=now.isoformat())
    ep.materialize_error = error
    ep.materialize_error_revision = AUDIO_HANDLING_REVISION if revision == "current" else revision

    assert confirmed_dead_recheck_due(ep, now) is due
