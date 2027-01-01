"""Tests for the H5 backlog ordering engine (citypods/ops/workqueue.py)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from citypods.models import City, Episode
from citypods.ops.workqueue import (
    BUCKET_DEEP_ARCHIVE,
    BUCKET_FEED_VISIBLE,
    DURATION_AWARE_WORK_CLASSES,
    BacklogPolicy,
    WorkItem,
    build_manifest,
    is_leased,
    lease,
    load_manifest,
    manifest_counts,
    order,
    order_cities_by_policy,
    overlay_persisted_operational_state,
    rebuild_manifest_from_state,
    release,
    save_manifest,
    workitem_from_episode,
)
from citypods.records import load_records, save_records
from citypods.records import source_key as record_source_key
from citypods.transcript_quality import TranscriptQualityRoute
from citypods.transcript_versions import ASR_PIPELINE_VERSION

NOW = datetime(2026, 6, 11, tzinfo=UTC)


def _wi(
    uid,
    *,
    days_ago=0,
    city="",
    body="",
    bucket=BUCKET_FEED_VISIBLE,
    work_class="audio",
    duration_hours=0.0,
):
    return WorkItem(
        source_key=city or "s",
        episode_uid=uid,
        work_class=work_class,
        published=NOW - timedelta(days=days_ago),
        city_slug=city,
        body=body,
        priority_bucket=bucket,
        duration_hours=duration_hours,
    )


def _policy(*entries, city_order=None):
    cfg = {"backlog_priority": list(entries)}
    if city_order is not None:
        cfg["city_order"] = city_order
    return BacklogPolicy.from_site_config(cfg, now=NOW)


def _uids(items):
    return [it.episode_uid for it in items]


# --------------------------------------------------------------------------------------------
# order() — identity / stability
# --------------------------------------------------------------------------------------------


def test_order_identity_when_no_policy():
    items = [_wi("a", days_ago=5), _wi("b", days_ago=1), _wi("c", days_ago=9)]
    assert order(items, None) == items
    assert order(items, BacklogPolicy()) == items  # empty policy == identity


def test_order_returns_new_list_not_alias():
    items = [_wi("a")]
    assert order(items, None) is not items


def test_order_is_stable_on_ties():
    # All same day ⇒ recency can't differentiate ⇒ input order preserved.
    items = [_wi("a", days_ago=2), _wi("b", days_ago=2), _wi("c", days_ago=2)]
    assert _uids(order(items, _policy({"recency": "desc"}))) == ["a", "b", "c"]


# --------------------------------------------------------------------------------------------
# recency
# --------------------------------------------------------------------------------------------


def test_recency_desc_newest_first():
    items = [_wi("old", days_ago=10), _wi("new", days_ago=1), _wi("mid", days_ago=5)]
    assert _uids(order(items, _policy({"recency": "desc"}))) == ["new", "mid", "old"]


def test_recency_asc_oldest_first():
    items = [_wi("old", days_ago=10), _wi("new", days_ago=1), _wi("mid", days_ago=5)]
    assert _uids(order(items, _policy({"recency": "asc"}))) == ["old", "mid", "new"]


def test_recency_bare_string_defaults_desc():
    items = [_wi("old", days_ago=10), _wi("new", days_ago=1)]
    assert _uids(order(items, _policy("recency"))) == ["new", "old"]


def test_recency_missing_date_sorts_last():
    none_item = WorkItem("s", "nodate", "audio", published=None)
    items = [none_item, _wi("new", days_ago=1), _wi("old", days_ago=20)]
    assert _uids(order(items, _policy({"recency": "desc"}))) == ["new", "old", "nodate"]


def test_recency_within_days_collapses_old_to_tiebreak():
    # Within 30d: newest-first. Beyond 30d: collapse to a tie so the NEXT key (city_order) governs.
    items = [
        _wi("recent_b", days_ago=3, city="dallas-tx"),
        _wi("recent_a", days_ago=1, city="dallas-tx"),
        _wi("old_dallas", days_ago=100, city="dallas-tx"),
        _wi("old_denton", days_ago=200, city="denton-tx"),
    ]
    policy = _policy(
        {"recency": {"order": "desc", "within_days": 30}},
        "city_order",
        city_order=["denton-tx", "dallas-tx"],
    )
    # recent ones newest-first; then the OLD ones ordered by city_order (denton before dallas)
    assert _uids(order(items, policy)) == ["recent_a", "recent_b", "old_denton", "old_dallas"]


def test_recency_within_days_zero_rejected():
    with pytest.raises(ValueError):
        _policy({"recency": {"order": "desc", "within_days": 0}})


# --------------------------------------------------------------------------------------------
# recent_first (boolean bucket)
# --------------------------------------------------------------------------------------------


def test_recent_first_buckets_then_next_key():
    items = [
        _wi("old1", days_ago=40, city="b"),
        _wi("recent_old", days_ago=20, city="z"),
        _wi("recent_new", days_ago=2, city="a"),
    ]
    # recent bucket first; WITHIN the bucket the next key (city_order) governs (not date).
    policy = _policy({"recent_first": 30}, "city_order", city_order=["a", "z", "b"])
    assert _uids(order(items, policy)) == ["recent_new", "recent_old", "old1"]


def test_recent_first_requires_count():
    with pytest.raises(ValueError):
        _policy("recent_first")


# --------------------------------------------------------------------------------------------
# city_order
# --------------------------------------------------------------------------------------------


def test_city_order_full_list():
    items = [_wi("d", city="dallas-tx"), _wi("e", city="denton-tx"), _wi("f", city="fort-worth-tx")]
    policy = _policy("city_order", city_order=["denton-tx", "dallas-tx", "fort-worth-tx"])
    assert _uids(order(items, policy)) == ["e", "d", "f"]


def test_city_order_partial_list_falls_through_to_next_key():
    # denton + dallas named; fort-worth + arlington unnamed → share a sentinel rank → ordered by
    # the next key (recency desc) among themselves, AFTER the named cities.
    items = [
        _wi("arlington_new", days_ago=1, city="arlington-tx"),
        _wi("fortworth_old", days_ago=9, city="fort-worth-tx"),
        _wi("dallas", days_ago=5, city="dallas-tx"),
        _wi("denton", days_ago=5, city="denton-tx"),
    ]
    policy = _policy("city_order", {"recency": "desc"}, city_order=["denton-tx", "dallas-tx"])
    assert _uids(order(items, policy)) == ["denton", "dallas", "arlington_new", "fortworth_old"]


def test_city_order_inline_list_overrides_top_level():
    items = [_wi("a", city="a-tx"), _wi("b", city="b-tx")]
    policy = _policy({"city_order": ["b-tx", "a-tx"]})
    assert _uids(order(items, policy)) == ["b", "a"]


# --------------------------------------------------------------------------------------------
# body_order / feed_visible_first
# --------------------------------------------------------------------------------------------


def test_body_order_alphabetical_default():
    items = [_wi("z", body="Zoning Commission"), _wi("c", body="City Council")]
    assert _uids(order(items, _policy("body_order"))) == ["c", "z"]


def test_body_order_inline_list():
    items = [_wi("z", body="Zoning Commission"), _wi("c", body="City Council")]
    policy = _policy({"body_order": ["Zoning Commission", "City Council"]})
    assert _uids(order(items, policy)) == ["z", "c"]


def test_feed_visible_first():
    items = [
        _wi("archive", bucket=BUCKET_DEEP_ARCHIVE),
        _wi("visible", bucket=BUCKET_FEED_VISIBLE),
    ]
    assert _uids(order(items, _policy("feed_visible_first"))) == ["visible", "archive"]


# --------------------------------------------------------------------------------------------
# long_first
# --------------------------------------------------------------------------------------------


def test_long_first_catalog_wide_ahead_of_recency():
    # A 5h item published last week outranks a 10-minute item published today: long_first is the
    # PRIMARY key, so duration band beats recency entirely (the stated policy: drain the >4h
    # backlog catalog-wide before falling back to site-config order for <4h).
    items = [
        _wi("short_new", days_ago=0, work_class="transcript-asr", duration_hours=0.2),
        _wi("long_old", days_ago=7, work_class="transcript-asr", duration_hours=5.0),
    ]
    policy = _policy({"long_first": 4}, {"recency": "desc"})
    assert _uids(order(items, policy)) == ["long_old", "short_new"]


def test_long_first_within_band_falls_through_to_next_key():
    items = [
        _wi("long_old", days_ago=10, work_class="transcript-asr", duration_hours=5.0),
        _wi("long_new", days_ago=1, work_class="transcript-asr", duration_hours=6.0),
        _wi("short", days_ago=0, work_class="transcript-asr", duration_hours=1.0),
    ]
    policy = _policy({"long_first": 4}, {"recency": "desc"})
    # Both long items precede the short one; within the long band, recency still governs.
    assert _uids(order(items, policy)) == ["long_new", "long_old", "short"]


def test_long_first_exactly_at_threshold_is_not_long():
    items = [
        _wi("at_threshold", work_class="transcript-asr", duration_hours=4.0),
        _wi("over_threshold", work_class="transcript-asr", duration_hours=4.01),
    ]
    policy = _policy({"long_first": 4})
    assert _uids(order(items, policy)) == ["over_threshold", "at_threshold"]


def test_long_first_does_not_reorder_audio():
    # audio is excluded from DURATION_AWARE_WORK_CLASSES: a long audio item must not jump ahead
    # of a short one just because it happens to carry a duration_hours value.
    items = [
        _wi("short_audio", days_ago=0, work_class="audio", duration_hours=0.2),
        _wi("long_audio", days_ago=5, work_class="audio", duration_hours=5.0),
    ]
    policy = _policy({"long_first": 4}, {"recency": "desc"})
    # Both fall through long_first's constant rank ⇒ recency alone governs ⇒ newest first.
    assert _uids(order(items, policy)) == ["short_audio", "long_audio"]


def test_long_first_includes_reserved_diarize_only_lane():
    assert "transcript-diarize" in DURATION_AWARE_WORK_CLASSES

    items = [
        _wi("short", work_class="transcript-diarize", duration_hours=1.0),
        _wi("long", work_class="transcript-diarize", duration_hours=5.0),
    ]
    policy = _policy({"long_first": 4})
    assert _uids(order(items, policy)) == ["long", "short"]


def test_long_first_requires_positive_threshold():
    with pytest.raises(ValueError, match="long_first hours must be > 0"):
        _policy({"long_first": 0})


def test_long_first_bare_defaults_to_asr_local_max_duration_hours():
    cfg = {
        "backlog_priority": ["long_first"],
        "defaults": {"asr_local_max_duration_hours": 2},
    }
    items = [
        _wi("just_over_2h", work_class="transcript-asr", duration_hours=2.5),
        _wi("under_2h", work_class="transcript-asr", duration_hours=1.0),
    ]
    policy = BacklogPolicy.from_site_config(cfg, now=NOW)
    assert _uids(order(items, policy)) == ["just_over_2h", "under_2h"]


def test_long_first_bare_falls_back_to_4_hours_with_no_config():
    cfg = {"backlog_priority": ["long_first"]}
    items = [
        _wi("4h5", work_class="transcript-asr", duration_hours=4.5),
        _wi("3h5", work_class="transcript-asr", duration_hours=3.5),
    ]
    policy = BacklogPolicy.from_site_config(cfg, now=NOW)
    assert _uids(order(items, policy)) == ["4h5", "3h5"]


# --------------------------------------------------------------------------------------------
# Worked examples from review/12 §H5
# --------------------------------------------------------------------------------------------


def test_worked_example_recency_first_same_day_tie_breaks_by_city():
    # recency:desc + city_order ⇒ newest meeting from EITHER city first; a same-day tie ⇒
    # Denton before Dallas.
    items = [
        _wi("dallas_same", days_ago=2, city="dallas-tx"),
        _wi("denton_same", days_ago=2, city="denton-tx"),
        _wi("newest", days_ago=0, city="dallas-tx"),
    ]
    policy = _policy({"recency": "desc"}, "city_order", city_order=["denton-tx", "dallas-tx"])
    assert _uids(order(items, policy)) == ["newest", "denton_same", "dallas_same"]


def test_worked_example_city_greedy_order():
    # city_order FIRST ⇒ all Denton (newest-first), then all Dallas, then the rest by recency.
    items = [
        _wi("dallas_new", days_ago=1, city="dallas-tx"),
        _wi("denton_old", days_ago=30, city="denton-tx"),
        _wi("denton_new", days_ago=2, city="denton-tx"),
        _wi("other", days_ago=0, city="arlington-tx"),
    ]
    policy = _policy("city_order", {"recency": "desc"}, city_order=["denton-tx", "dallas-tx"])
    assert _uids(order(items, policy)) == ["denton_new", "denton_old", "dallas_new", "other"]


# --------------------------------------------------------------------------------------------
# from_site_config parsing
# --------------------------------------------------------------------------------------------


def test_from_site_config_production_policy_parses():
    cfg = {"backlog_priority": [{"recency": {"order": "desc", "within_days": 30}}]}
    policy = BacklogPolicy.from_site_config(cfg, now=NOW)
    assert len(policy.keys) == 1
    assert policy.keys[0].name == "recency"


def test_from_site_config_empty_is_identity():
    assert BacklogPolicy.from_site_config({}).keys == ()
    assert BacklogPolicy.from_site_config({"backlog_priority": []}).keys == ()


def test_from_site_config_reads_from_defaults_block():
    cfg = {"defaults": {"backlog_priority": ["recency"], "city_order": ["a"]}}
    assert len(BacklogPolicy.from_site_config(cfg, now=NOW).keys) == 1


def test_from_site_config_unknown_key_raises():
    with pytest.raises(ValueError, match="unknown backlog_priority comparator"):
        BacklogPolicy.from_site_config({"backlog_priority": ["nonsense"]}, now=NOW)


def test_from_site_config_reserved_key_raises():
    with pytest.raises(ValueError, match="reserved but not yet implemented"):
        BacklogPolicy.from_site_config({"backlog_priority": ["population"]}, now=NOW)


def test_from_site_config_bad_entry_raises():
    with pytest.raises(ValueError, match="invalid backlog_priority entry"):
        BacklogPolicy.from_site_config({"backlog_priority": [{"a": 1, "b": 2}]}, now=NOW)


# --------------------------------------------------------------------------------------------
# workitem_from_episode adapter
# --------------------------------------------------------------------------------------------


def _ep(guid, days_ago, body=None, uid=None):
    return Episode(
        guid=guid,
        title="Meeting",
        published=NOW - timedelta(days=days_ago),
        video_url="https://x/v.mp4",
        body=body,
        uid=uid,
    )


def test_workitem_from_episode_prefers_uid_then_guid():
    assert workitem_from_episode(_ep("g1", 1, uid="u1")).episode_uid == "u1"
    assert workitem_from_episode(_ep("g1", 1)).episode_uid == "g1"


def test_workitem_from_episode_carries_fields():
    wi = workitem_from_episode(_ep("g1", 3, body="City Council"), city_slug="denton-tx")
    assert wi.city_slug == "denton-tx"
    assert wi.body == "City Council"
    assert wi.priority_bucket == BUCKET_FEED_VISIBLE


def test_workitem_from_episode_duration_prefers_served_over_source():
    ep = _ep("g1", 1)
    ep.source_duration_seconds = 7200.0
    ep.served_duration_seconds = 5400.0
    assert workitem_from_episode(ep).duration_hours == pytest.approx(1.5)


def test_workitem_from_episode_duration_falls_back_to_source():
    ep = _ep("g1", 1)
    ep.source_duration_seconds = 7200.0
    assert workitem_from_episode(ep).duration_hours == pytest.approx(2.0)


def test_workitem_from_episode_duration_unknown_is_zero():
    assert workitem_from_episode(_ep("g1", 1)).duration_hours == 0.0


# --------------------------------------------------------------------------------------------
# Integration with _materialize_set
# --------------------------------------------------------------------------------------------


def test_materialize_set_default_is_legacy_order():
    from citypods.stages import _materialize_set

    # Two bodies; bodyA appears first in input. Legacy order = body-grouped, newest-first per body.
    eps = [
        _ep("a_old", 10, body="City Council"),
        _ep("b_one", 5, body="Zoning Commission"),
        _ep("a_new", 1, body="City Council"),
    ]
    out = _materialize_set(eps, 50)  # no policy
    assert [e.guid for e in out] == ["a_new", "a_old", "b_one"]


def test_materialize_set_windowed_recency_reorders_across_bodies():
    from citypods.stages import _materialize_set

    eps = [
        _ep("a_old", 10, body="City Council"),
        _ep("b_one", 5, body="Zoning Commission"),
        _ep("a_new", 1, body="City Council"),
    ]
    policy = BacklogPolicy.from_site_config(
        {"backlog_priority": [{"recency": {"order": "desc", "within_days": 30}}]}, now=NOW
    )
    out = _materialize_set(eps, 50, policy=policy, city_slug="denton-tx")
    # Now globally newest-first across both bodies (all within the 30d window).
    assert [e.guid for e in out] == ["a_new", "b_one", "a_old"]


def test_materialize_set_long_first_requires_transcript_work_class():
    """``_materialize_set`` always labels its ordering WorkItem 'audio' unless the caller passes
    an explicit ``work_class`` — TranscriptStage must pass a transcript-lane value (e.g.
    'transcript-asr') or `long_first` silently no-ops for its own per-run dispatch order, even
    though the WHOLE point is to reorder transcript work ahead of short episodes."""
    from citypods.stages import _materialize_set

    eps = [
        _ep("short", days_ago=0, body="City Council"),
        _ep("long", days_ago=10, body="City Council"),
    ]
    eps[0].duration = 1800  # 0.5h
    eps[1].duration = 5 * 3600  # 5h
    policy = BacklogPolicy.from_site_config(
        {"backlog_priority": [{"long_first": 4}, {"recency": "desc"}]}, now=NOW
    )

    # Default work_class="audio" (AudioStage's call shape): long_first never engages.
    audio_order = [e.guid for e in _materialize_set(eps, 50, policy=policy)]
    assert audio_order == ["short", "long"]  # recency alone governs

    # An explicit transcript work_class (TranscriptStage's call shape): long_first engages.
    transcript_order = [
        e.guid for e in _materialize_set(eps, 50, policy=policy, work_class="transcript-asr")
    ]
    assert transcript_order == ["long", "short"]


def test_materialize_set_selection_unchanged_by_policy():
    from citypods.stages import _materialize_set

    # max_per_body cap still applies identically regardless of policy (selection, not just order).
    eps = [_ep(f"c{i}", i, body="City Council") for i in range(5)]
    policy = BacklogPolicy.from_site_config({"backlog_priority": ["recency"]}, now=NOW)
    base = {e.guid for e in _materialize_set(eps, 2)}
    with_policy = {e.guid for e in _materialize_set(eps, 2, policy=policy)}
    assert base == with_policy
    assert len(base) == 2


def test_feed_visible_first_precedes_active_archive_backfill():
    from citypods.stages import _materialize_set

    # Two distinct bodies competing for the wall-clock budget: feed-visible work for BOTH bodies
    # must precede either body's archive-backfill work — a single pre-sorted body would pass even
    # if feed_visible_per_body were silently ignored, since it's already newest-first.
    eps = [
        _ep("a0", 0, body="City Council"),
        _ep("a1", 1, body="City Council"),
        _ep("b0", 0, body="Library Board"),
        _ep("b1", 1, body="Library Board"),
    ]
    policy = BacklogPolicy.from_site_config({"backlog_priority": ["feed_visible_first"]}, now=NOW)
    ordered = _materialize_set(eps, 2, feed_visible_per_body=1, policy=policy)
    assert [ep.guid for ep in ordered] == ["a0", "b0", "a1", "b1"]


# --------------------------------------------------------------------------------------------
# Manifest derivation (build_manifest / manifest_counts)
# --------------------------------------------------------------------------------------------


def _city(
    slug,
    *,
    max_episodes=50,
    full_artifact_episodes=2000,
    extract_audio=False,
    asr_enabled=True,
    asr_alignment_enabled=False,
):
    return City(
        slug=slug,
        provider="granicus",
        source={},
        podcast_title="t",
        podcast_author="a",
        podcast_email="",
        podcast_description="d",
        max_episodes=max_episodes,
        full_artifact_episodes=full_artifact_episodes,
        extract_audio=extract_audio,
        asr_enabled=asr_enabled,
        asr_alignment_enabled=asr_alignment_enabled,
    )


def _rec(
    days_ago,
    *,
    hosted=False,
    body="City Council",
    provider_text=False,
    transcript_key=None,
    media_kind="hls",
    duration=None,
    duration_served=None,
    source_duration_seconds=None,
    served_duration_seconds=None,
):
    audio = {}
    if hosted:
        audio["url"] = "https://x/a.m4a"
        if duration_served is not None:
            audio["duration_served"] = duration_served
    rec = {
        "published": (NOW - timedelta(days=days_ago)).isoformat(),
        "body": body,
        "media_kind": media_kind,
        "links": {"transcript": "https://x/t.vtt"} if provider_text else {},
        "audio": audio,
    }
    if duration is not None:
        rec["duration"] = duration
    if source_duration_seconds is not None:
        rec["source_duration_seconds"] = source_duration_seconds
    if served_duration_seconds is not None:
        rec["served_duration_seconds"] = served_duration_seconds
    if transcript_key:
        rec["transcript"] = {"key": transcript_key, "basis": "source:s0"}
    return rec


def _provider_rec(days_ago, *, align_spec="align-new", transcript_spec=None, diarize_spec=None):
    rec = _rec(days_ago, hosted=True)
    rec["provider_transcript"] = {
        "candidate": {
            "key": "transcripts/s/u-provider-abc.vtt",
            "spec_hash": "abc",
            "format": "vtt",
            "synced": True,
            "align_spec_hash": align_spec,
            "align_pipeline_version": "7",
        }
    }
    if diarize_spec is not None:
        rec["provider_transcript"]["candidate"]["diarize_spec_hash"] = diarize_spec
    if transcript_spec is not None:
        rec["transcript"] = {
            "key": f"transcripts/s/u-provider-align-{transcript_spec}.vtt",
            "spec_hash": transcript_spec,
            "basis": "served",
            "synced": True,
            "words_key": f"transcripts/s/u-provider-align-{transcript_spec}.words.json",
            "selection": "provider-aligned",
        }
    if diarize_spec is not None:
        rec["speakers"] = {
            "key": f"transcripts/s/u-provider-diarize-{diarize_spec}.speakers.json",
            "spec_hash": diarize_spec,
            "synced": True,
        }
    return rec


def _tx_items(items):
    return [it for it in items if "transcript" in it.work_class]


def test_build_manifest_carries_duration_hours_preferring_served():
    recs = {
        "served": _rec(
            1,
            hosted=True,
            source_duration_seconds=7200.0,
            served_duration_seconds=5400.0,
        ),
        "source_only": _rec(1, hosted=True, source_duration_seconds=3600.0),
        "unknown": _rec(1, hosted=True),
    }
    items = {it.episode_uid: it for it in build_manifest([("s", _city("d"), recs)])}
    assert items["served"].duration_hours == pytest.approx(1.5)
    assert items["source_only"].duration_hours == pytest.approx(1.0)
    assert items["unknown"].duration_hours == 0.0


def test_build_manifest_long_first_prioritizes_long_transcript_backlog():
    # A 5h episode published two weeks ago must precede a 20-minute episode published today once
    # long_first leads the policy — the manifest both H14a dispatch and pull workers read.
    recs = {
        "short_new": _rec(0, hosted=True, duration_served=1200.0),
        "long_old": _rec(14, hosted=True, duration_served=5 * 3600.0),
    }
    policy = BacklogPolicy.from_site_config(
        {"backlog_priority": [{"long_first": 4}, {"recency": "desc"}]}, now=NOW
    )
    items = build_manifest([("s", _city("d"), recs)], policy=policy)
    asr_order = [it.episode_uid for it in items if it.work_class == "transcript-asr"]
    assert asr_order == ["long_old", "short_new"]


def test_build_manifest_audio_queued_vs_done():
    recs = {"u1": _rec(1, hosted=False, media_kind="hls"), "u2": _rec(2, hosted=True)}
    items = build_manifest([("s", _city("d"), recs)])
    audio = {it.episode_uid: it for it in items if it.work_class == "audio"}
    assert audio["u1"].state == "queued"
    assert audio["u2"].state == "done"


def test_build_manifest_direct_provider_no_host_no_audio_item():
    # A direct (non-HLS) episode with no hosting and extract_audio off → no audio work item.
    recs = {"u": _rec(1, hosted=False, media_kind="direct")}
    items = build_manifest([("s", _city("d", extract_audio=False), recs)])
    assert not [it for it in items if it.work_class == "audio"]


def test_build_manifest_transcript_asr_when_no_source_text():
    recs = {"u": _rec(1, hosted=True, provider_text=False)}
    tx = _tx_items(build_manifest([("s", _city("d"), recs)]))
    assert len(tx) == 1 and tx[0].work_class == "transcript-asr" and tx[0].state == "queued"


def test_build_manifest_alignment_disabled():
    recs = {"u": _rec(1, hosted=True, provider_text=True)}
    tx = _tx_items(build_manifest([("s", _city("d", asr_alignment_enabled=False), recs)]))
    assert tx[0].work_class == "provider-transcript-align" and tx[0].state == "queued"


def test_build_manifest_align_queued_when_enabled():
    recs = {"u": _rec(1, hosted=True, provider_text=True)}
    tx = _tx_items(build_manifest([("s", _city("d", asr_alignment_enabled=True), recs)]))
    assert tx[0].work_class == "provider-transcript-align" and tx[0].state == "queued"


def test_build_manifest_ineligible_provider_align_requires_full_asr_artifact():
    rec = _rec(1, hosted=True, provider_text=True)
    rec["provider_transcript"] = {
        "candidate": {
            "key": "transcripts/s/u-provider-abc.txt",
            "synced": False,
            "align_ineligible_pipeline_version": "provider-align:7",
        }
    }
    rec["transcript"] = {
        "key": "transcripts/s/u-provider-align-old.vtt",
        "pipeline_version": "provider-align:7",
    }
    tx = _tx_items(build_manifest([("s", _city("d", asr_alignment_enabled=True), {"u": rec})]))
    assert tx[0].work_class == "transcript-asr"
    assert tx[0].state == "queued"

    rec["transcript"] = {"key": "transcripts/s/u-asr-fresh.vtt", "pipeline_version": "3"}
    tx = _tx_items(build_manifest([("s", _city("d", asr_alignment_enabled=True), {"u": rec})]))
    assert tx[0].work_class == "transcript-asr"
    assert tx[0].state == "done"


def test_build_manifest_transcript_quality_route_unblocks_align_lane():
    """H15's routing payoff: a trusted provider-align route schedules the align lane for that
    source/body even while asr_alignment_enabled stays off site-wide."""
    recs = {"u": _rec(1, hosted=True, provider_text=True)}
    tx = _tx_items(
        build_manifest(
            [("s", _city("d", asr_alignment_enabled=False), recs)],
            transcript_quality_routes={
                ("s", "city-council"): TranscriptQualityRoute(
                    source_key="s",
                    body_key="city-council",
                    body_name="City Council",
                    route_mode="provider-align",
                )
            },
        )
    )
    assert tx[0].work_class == "provider-transcript-align"
    assert tx[0].state == "queued"


def test_build_manifest_transcript_quality_route_can_force_fresh_asr():
    recs = {"u": _rec(1, hosted=True, provider_text=True)}
    tx = _tx_items(
        build_manifest(
            [("s", _city("d", asr_alignment_enabled=True), recs)],
            transcript_quality_routes={
                ("s", "city-council"): TranscriptQualityRoute(
                    source_key="s",
                    body_key="city-council",
                    body_name="City Council",
                    route_mode="fresh-asr",
                )
            },
        )
    )
    assert tx[0].work_class == "transcript-asr"
    assert tx[0].state == "queued"


def test_build_manifest_provider_transcript_align_queued_for_timed_registry():
    recs = {"u": _provider_rec(1)}
    tx = _tx_items(build_manifest([("s", _city("d"), recs)]))
    assert tx[0].work_class == "provider-transcript-align"
    assert tx[0].state == "queued"


def test_build_manifest_provider_transcript_align_done_when_active_spec_matches():
    recs = {"u": _provider_rec(1, align_spec="align-new", transcript_spec="align-new")}
    tx = _tx_items(build_manifest([("s", _city("d"), recs)]))
    assert tx[0].work_class == "provider-transcript-align"
    assert tx[0].state == "done"


def test_build_manifest_requeues_legacy_txt_provider_alignment_for_coarse_recipe():
    recs = {"u": _provider_rec(1, align_spec="align-new", transcript_spec="align-new")}
    provider = recs["u"]["provider_transcript"]["candidate"]
    provider["format"] = "txt"
    provider["key"] = "transcripts/s/u-provider-abc.txt"
    provider["align_pipeline_version"] = "2"
    recs["u"]["transcript"]["key"] = "transcripts/s/u-provider-align-align-new.vtt"
    recs["u"]["transcript"]["pipeline_version"] = "provider-align:2"

    tx = _tx_items(build_manifest([("s", _city("d"), recs)]))

    assert tx[0].work_class == "provider-transcript-align"
    assert tx[0].state == "queued"


def test_build_manifest_provider_transcript_align_not_marked_done_by_stale_asr_key():
    # CR2-CP-23: an old ASR-produced transcript.key (no "-provider-align-" marker) is not proof
    # the provider-transcript-align work is done just because a provider transcript is now
    # available — the episode still needs the provider-align artifact itself.
    recs = {"u": _provider_rec(1)}
    recs["u"]["transcript"] = {
        "key": "transcripts/s/u-asr-oldhash.vtt",
        "spec_hash": "oldhash",
        "basis": "source:s0",
    }
    tx = _tx_items(build_manifest([("s", _city("d"), recs)]))
    assert tx[0].work_class == "provider-transcript-align"
    assert tx[0].state == "queued"


def test_build_manifest_still_emits_provider_transcript_align_after_selection():
    recs = {"u": _provider_rec(1, align_spec="align-new", transcript_spec="align-new")}
    tx = _tx_items(build_manifest([("s", _city("d"), recs)]))
    assert [(it.work_class, it.state) for it in tx] == [
        ("provider-transcript-align", "done"),
        ("transcript-asr-comparison", "queued"),
    ]


def test_build_manifest_provider_transcript_align_waits_for_selected_align():
    recs = {"u": _provider_rec(1, align_spec="align-new", transcript_spec="align-old")}
    tx = _tx_items(build_manifest([("s", _city("d"), recs)]))
    assert [(it.work_class, it.state) for it in tx] == [("provider-transcript-align", "queued")]


def test_build_manifest_never_emits_provider_transcript_diarize_work():
    """ProviderTranscriptDiarizeStage is retired (review/31 §A.5): build_manifest must not keep
    reporting a "queued" backlog for a stage that will never run, even when a record still
    carries a stale pre-retirement diarize_spec_hash/speakers block."""
    recs = {
        "u": _provider_rec(
            1,
            align_spec="align-new",
            transcript_spec="align-new",
            diarize_spec="speaker-new",
        )
    }
    tx = _tx_items(build_manifest([("s", _city("d"), recs)]))
    assert [it.work_class for it in tx] == [
        "provider-transcript-align",
        "transcript-asr-comparison",
    ]


def test_build_manifest_transcript_done():
    recs = {"u": _rec(1, hosted=True, transcript_key="k1")}
    tx = _tx_items(build_manifest([("s", _city("d"), recs)]))
    assert tx[0].state == "done"


def test_build_manifest_no_transcript_without_hosted_audio():
    recs = {"u": _rec(1, hosted=False)}
    assert not _tx_items(build_manifest([("s", _city("d"), recs)]))


def test_build_manifest_no_transcript_when_asr_disabled():
    recs = {"u": _rec(1, hosted=True)}
    assert not _tx_items(build_manifest([("s", _city("d", asr_enabled=False), recs)]))


def test_build_manifest_deep_archive_beyond_cap():
    recs = {f"u{i}": _rec(i, hosted=True, body="City Council") for i in range(5)}
    items = build_manifest([("s", _city("d", max_episodes=2, full_artifact_episodes=3), recs)])
    audio = {it.episode_uid: it for it in items if it.work_class == "audio"}
    assert audio["u0"].priority_bucket == BUCKET_FEED_VISIBLE
    assert audio["u1"].priority_bucket == BUCKET_FEED_VISIBLE
    assert audio["u2"].priority_bucket == "recent_archive"
    assert audio["u3"].priority_bucket == BUCKET_DEEP_ARCHIVE
    assert audio["u4"].priority_bucket == BUCKET_DEEP_ARCHIVE


def test_rebuild_manifest_from_state_dedupes_cities_sharing_a_source(tmp_path):
    """Regression: build_manifest() requires the caller to dedupe cities sharing a source_key
    (its own docstring: "board feeds sharing a source must be deduplicated by the caller, else
    episodes double-count") — rebuild_manifest_from_state fed it one entry per City unconditionally,
    so two per-board configs of one entity (same feed, different body filter) would double-count
    every episode into the discovery index."""
    council = City(
        slug="city-council-board",
        provider="granicus",
        source={"feed_url": "F", "body": "City Council"},
        podcast_title="t",
        podcast_author="a",
        podcast_email="",
        podcast_description="d",
    )
    planning = City(
        slug="city-planning-board",
        provider="granicus",
        source={"feed_url": "F", "body": "Planning Commission"},
        podcast_title="t",
        podcast_author="a",
        podcast_email="",
        podcast_description="d",
    )
    assert record_source_key(council) == record_source_key(planning), (
        "test setup must share one source_key to exercise the dedup path"
    )
    src = record_source_key(council)
    save_records(tmp_path, src, {"u1": _rec(1, hosted=True)})

    manifest = rebuild_manifest_from_state([council, planning], site_config={}, state_dir=tmp_path)

    audio_items = [wi for wi in manifest if wi.work_class == "audio" and wi.episode_uid == "u1"]
    assert len(audio_items) == 1


def test_rebuild_manifest_one_source_at_a_time_matches_all_at_once(tmp_path):
    """Records are loaded per source to bound memory; order across sources must not change."""
    cities, sources = [], []
    for name, days in (("a", (1, 5, 9)), ("b", (2, 4, 12))):
        city = City(
            slug=name,
            provider="granicus",
            source={"feed_url": name},
            podcast_title="t",
            podcast_author="a",
            podcast_email="",
            podcast_description="d",
        )
        key = record_source_key(city)
        save_records(tmp_path, key, {f"{name}{d}": _rec(d, hosted=True) for d in days})
        cities.append(city)
        sources.append((key, city, load_records(tmp_path, key)))
    site_config = {"backlog_priority": [{"recency": {"order": "desc"}}]}

    whole = build_manifest(sources, policy=BacklogPolicy.from_site_config(site_config))
    streamed = rebuild_manifest_from_state(cities, site_config=site_config, state_dir=tmp_path)
    audio = rebuild_manifest_from_state(
        cities,
        site_config=site_config,
        state_dir=tmp_path,
        keep=lambda item: item.work_class == "audio",
    )

    assert streamed == whole
    assert audio == [item for item in whole if item.work_class == "audio"]


def test_rebuild_manifest_keep_applies_to_the_saved_list_without_cities(tmp_path):
    save_manifest(
        tmp_path,
        [
            WorkItem(work_class="audio", source_key="s", episode_uid="a"),
            WorkItem(work_class="transcript-asr", source_key="s", episode_uid="b"),
        ],
    )

    kept = rebuild_manifest_from_state(
        [], site_config={}, state_dir=tmp_path, keep=lambda item: item.work_class == "audio"
    )

    assert [item.episode_uid for item in kept] == ["a"]


def test_rebuild_manifest_from_state_applies_quality_routes(tmp_path):
    city = _city("d", asr_alignment_enabled=True)
    src = record_source_key(city)
    save_records(tmp_path, src, {"u1": _rec(1, hosted=True, provider_text=True)})
    (tmp_path / "transcript_quality_rollups.json").write_text(
        json.dumps(
            {
                "version": 1,
                "rows": [
                    {
                        "source_key": src,
                        "body_key": "city-council",
                        "body_name": "City Council",
                        "evidence": {
                            "sample-1": {
                                "sample_id": "sample-1",
                                "manual_decision": "a_better",
                                "blind_mapping": {
                                    "A": {"role": "asr-challenger", "recipe_hash": "r-new"},
                                    "B": {
                                        "role": "provider-align",
                                        "recipe_hash": "r-align",
                                    },
                                },
                            },
                            "sample-2": {
                                "sample_id": "sample-2",
                                "manual_decision": "b_better",
                                "blind_mapping": {
                                    "A": {
                                        "role": "provider-align",
                                        "recipe_hash": "r-align",
                                    },
                                    "B": {"role": "asr-challenger", "recipe_hash": "r-old"},
                                },
                            },
                        },
                    }
                ],
            }
        )
        + "\n"
    )

    manifest = rebuild_manifest_from_state([city], site_config={"defaults": {}}, state_dir=tmp_path)
    tx = [wi for wi in manifest if wi.work_class.startswith("transcript")]
    assert [(wi.work_class, wi.state) for wi in tx] == [("transcript-asr", "queued")]


def test_manifest_counts():
    recs = {
        "u0": _rec(0, hosted=True, provider_text=True),  # audio done + align alignment-disabled
        "u1": _rec(1, hosted=False, media_kind="hls"),  # audio queued
        "u2": _rec(2, hosted=True, provider_text=False),  # audio done + transcript-asr queued
    }
    counts = manifest_counts(build_manifest([("s", _city("d", asr_alignment_enabled=False), recs)]))
    assert counts["by_work_class"]["audio"]["done"] == 2
    assert counts["by_work_class"]["audio"]["queued"] == 1
    assert counts["by_work_class"]["transcript-asr"]["queued"] == 1
    assert counts["by_work_class"]["provider-transcript-align"]["queued"] == 1
    assert counts["alignment_disabled"] == 0
    # queued only — alignment-disabled is NOT counted as actionable backlog
    assert counts["feed_visible_pending"] == 3
    assert counts["archive_backfill_pending"] == 0
    assert counts["deep_archive_items"] == 0


def test_manifest_counts_deep_archive_excluded_from_actionable():
    recs = {f"u{i}": _rec(i, hosted=False, media_kind="hls") for i in range(4)}
    counts = manifest_counts(
        build_manifest([("s", _city("d", max_episodes=2, full_artifact_episodes=3), recs)])
    )
    # feed-visible (ranks 0-1) and archive backfill (rank 2) are both actionable, but counted
    # separately so `feed_visible_pending` keeps meaning exactly what its name says.
    assert counts["feed_visible_pending"] == 2
    assert counts["archive_backfill_pending"] == 1
    assert counts["deep_archive_items"] == 1


# --------------------------------------------------------------------------------------------
# Sidecar persistence + lease API
# --------------------------------------------------------------------------------------------


def test_manifest_save_load_round_trip(tmp_path):
    items = [
        WorkItem(
            "s",
            "u1",
            "audio",
            published=NOW,
            city_slug="d",
            body="City Council",
            priority_bucket=BUCKET_FEED_VISIBLE,
            duration_hours=3.25,
            state="queued",
        ),
        WorkItem("s", "u2", "transcript-align", published=None, state="alignment-disabled"),
    ]
    save_manifest(tmp_path, items)
    loaded = load_manifest(tmp_path)
    assert len(loaded) == 2
    assert loaded[0].episode_uid == "u1" and loaded[0].published == NOW
    assert loaded[0].priority_bucket == BUCKET_FEED_VISIBLE and loaded[0].state == "queued"
    # ``duration_hours`` must survive the round trip: it feeds ``long_first`` and the report
    # duration-band, both of which read it back off the persisted manifest. Dropping it here reset
    # every reloaded item to 0.0h ("unknown duration") regardless of the real served length.
    assert loaded[0].duration_hours == pytest.approx(3.25)
    assert loaded[1].published is None and loaded[1].state == "alignment-disabled"
    assert loaded[1].duration_hours == 0.0


def test_overlay_persisted_operational_state_preserves_live_sidecar_only():
    derived = [
        WorkItem("s", "u1", "transcript-asr", state="queued", duration_hours=5.0),
        WorkItem("s", "u2", "transcript-asr", state="done", duration_hours=1.0),
    ]
    persisted = [
        WorkItem(
            "s",
            "u1",
            "transcript-asr",
            state="running",
            duration_hours=0.0,
            lease_owner="modal:abc",
            est_seconds=123.0,
        ),
        WorkItem(
            "s",
            "u2",
            "transcript-asr",
            state="running",
            duration_hours=0.0,
            lease_owner="modal:def",
        ),
    ]

    overlaid = overlay_persisted_operational_state(derived, persisted)

    assert overlaid[0].state == "running"
    assert overlaid[0].lease_owner == "modal:abc"
    assert overlaid[0].duration_hours == pytest.approx(5.0)
    assert overlaid[1].state == "done"
    assert overlaid[1].lease_owner == ""


def test_load_manifest_absent_returns_empty(tmp_path):
    assert load_manifest(tmp_path) == []


def test_lease_acquire_and_expire():
    wi = WorkItem("s", "u", "audio")
    lease(wi, "runner-1", ttl_seconds=300, now=NOW)
    assert wi.lease_owner == "runner-1" and wi.state == "running"
    assert is_leased(wi, now=NOW)
    assert is_leased(wi, now=NOW + timedelta(seconds=299))
    assert not is_leased(wi, now=NOW + timedelta(seconds=301))


def test_lease_release():
    wi = WorkItem("s", "u", "audio")
    lease(wi, "r", ttl_seconds=60, now=NOW)
    release(wi)
    assert wi.lease_owner == "" and wi.lease_expires is None
    assert not is_leased(wi, now=NOW)


def test_is_leased_false_when_unleased():
    assert not is_leased(WorkItem("s", "u", "audio"), now=NOW)


# --------------------------------------------------------------------------------------------
# order_cities_by_policy (light cross-source ordering)
# --------------------------------------------------------------------------------------------


def test_order_cities_by_policy_newest_first():
    a, b, c = _city("a-tx"), _city("b-tx"), _city("c-tx")
    recs_by_slug = {
        "a-tx": {"u": _rec(10, hosted=True)},
        "b-tx": {"u": _rec(1, hosted=True)},
        "c-tx": {"u": _rec(5, hosted=True)},
    }
    ordered = order_cities_by_policy([a, b, c], recs_by_slug, _policy({"recency": "desc"}))
    assert [c.slug for c in ordered] == ["b-tx", "c-tx", "a-tx"]


def test_order_cities_by_policy_normalizes_mixed_published_timestamps():
    a, b = _city("a-tx"), _city("b-tx")
    aware = _rec(1, hosted=True)
    naive = _rec(2, hosted=True)
    naive["published"] = (NOW - timedelta(days=2)).replace(tzinfo=None).isoformat()
    recs_by_slug = {
        "a-tx": {"aware": aware, "naive": naive},
        "b-tx": {"u": _rec(5, hosted=True)},
    }

    ordered = order_cities_by_policy([b, a], recs_by_slug, _policy({"recency": "desc"}))

    assert [c.slug for c in ordered] == ["a-tx", "b-tx"]


def test_order_cities_by_policy_identity_without_policy():
    a, b = _city("a-tx"), _city("b-tx")
    assert order_cities_by_policy([a, b], {}, None) == [a, b]
    assert order_cities_by_policy([a, b], {}, BacklogPolicy()) == [a, b]


def test_build_manifest_marks_only_older_version_fresh_asr_for_refresh():
    def done(uid, *, version, infix="asr"):
        rec = _rec(1, hosted=True)
        rec["transcript"] = {
            "key": f"transcripts/s/{uid}-{infix}-abc.vtt",
            "pipeline_version": version,
            "words_key": "w",
        }
        return rec

    recs = {
        "old": done("old", version="3"),
        "current": done("current", version=ASR_PIPELINE_VERSION),
        "new": _rec(1, hosted=True),
    }
    items = {it.episode_uid: it for it in _tx_items(build_manifest([("s", _city("d"), recs)]))}
    assert {uid: (it.state, it.refresh) for uid, it in items.items()} == {
        "old": ("done", True),
        "current": ("done", False),
        "new": ("queued", False),
    }


# ---------------------------------------------------------------------------------------------
# review/76 §6.2: transcript-diarize work items (gated; absent unless the flag passes a version)
# ---------------------------------------------------------------------------------------------
def test_manifest_emits_no_diarize_items_unless_enabled():
    recs = {"u": _rec(1, hosted=True)}
    items = build_manifest([("s", _city("d"), recs)])
    assert not [it for it in items if it.work_class == "transcript-diarize"]


def test_manifest_queues_diarize_for_hosted_episodes_without_a_transcript():
    recs = {
        "hosted": _rec(1, hosted=True),
        "not_hosted": _rec(1, hosted=False),
    }
    items = build_manifest([("s", _city("d"), recs)], diarize_pipeline_version="4")
    diar = {it.episode_uid: it for it in items if it.work_class == "transcript-diarize"}
    assert set(diar) == {"hosted"}  # needs the audio, never the transcript
    assert diar["hosted"].state == "queued"
    # and it does not disturb the transcript item the episode already had
    assert [it.state for it in items if it.work_class == "transcript-asr"] == ["queued"]


def test_manifest_diarize_done_only_at_the_current_pipeline_version():
    recs = {
        "current": _rec(1, hosted=True),
        "stale": _rec(2, hosted=True),
        "none": _rec(3, hosted=True),
    }
    block = {"key": "diarization/s/x-engine-a.json", "pipeline_version": "4", "engine": "tpu-jax"}
    recs["current"]["diarization"] = dict(block)
    recs["stale"]["diarization"] = {**block, "pipeline_version": "3"}
    items = build_manifest([("s", _city("d"), recs)], diarize_pipeline_version="4")
    diar = {it.episode_uid: it.state for it in items if it.work_class == "transcript-diarize"}
    assert diar == {"current": "done", "stale": "queued", "none": "queued"}


def test_diarize_class_stays_out_of_the_transcript_reap_set():
    """If it joined WORK_CLASSES, reconcile's transcript reaper would probe transcript leases for
    diarize items and apply transcript callbacks to them."""
    from citypods.compute.dispatch import REAPABLE_WORK_CLASSES
    from citypods.ops.workqueue import WORK_CLASSES

    assert "transcript-diarize" not in WORK_CLASSES
    assert "transcript-diarize" not in REAPABLE_WORK_CLASSES


def test_manifest_counts_report_the_diarize_class_separately():
    recs = {"a": _rec(1, hosted=True), "b": _rec(2, hosted=True)}
    items = build_manifest([("s", _city("d"), recs)], diarize_pipeline_version="4")
    counts = manifest_counts(items)["by_work_class"]
    assert counts["transcript-diarize"] == {"queued": 2}


def test_rebuild_manifest_from_state_emits_diarize_work_only_when_enabled(tmp_path):
    from citypods.stages import DIARIZE_PIPELINE_VERSION

    city = _city("d")
    src = record_source_key(city)
    done = _rec(1, hosted=True)
    done["diarization"] = {
        "key": "diarization/s/u-engine-a.json",
        "pipeline_version": DIARIZE_PIPELINE_VERSION,
    }
    save_records(tmp_path, src, {"queued": _rec(2, hosted=True), "done": done})

    off = rebuild_manifest_from_state([city], site_config={}, state_dir=tmp_path)
    assert not [wi for wi in off if wi.work_class == "transcript-diarize"]

    on = rebuild_manifest_from_state(
        [city],
        site_config={"speakers": {"diarize_work_enabled": True}},
        state_dir=tmp_path,
    )
    states = {wi.episode_uid: wi.state for wi in on if wi.work_class == "transcript-diarize"}
    assert states == {"queued": "queued", "done": "done"}
