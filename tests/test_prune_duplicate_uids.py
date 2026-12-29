"""Tests for scripts/prune_duplicate_uids.py."""

from __future__ import annotations

from scripts.prune_duplicate_uids import has_duplicate_candidates, plan_removals


def _granicus_rec(
    uid: str,
    clip_id: int,
    *,
    built_clip_id: int | None = None,
    body: str = "City Council",
    published: str = "2026-10-21T00:00:00+00:00",
    suppressed: bool = False,
) -> dict:
    guid = f"https://fortworthgov.granicus.com/DownloadFile.php?view_id=10&clip_id={clip_id}"
    src_clip = built_clip_id if built_clip_id is not None else clip_id
    rec: dict = {
        "uid": uid,
        "provider_guid": guid,
        "video_url": guid,
        "body": body,
        "published": published,
        "sources": [
            {
                "id": "s0",
                "provider": "granicus",
                "ref": (
                    "https://fortworthgov.granicus.com/DownloadFile.php"
                    f"?view_id=10&clip_id={src_clip}"
                ),
            }
        ],
    }
    if suppressed:
        rec["integrity"] = {"aggregate_suppressed": True}
    return rec


def test_plan_removals_mismatched_duplicate() -> None:
    records = {
        "stale1": _granicus_rec("stale1", 6430, built_clip_id=6427),
        "good1": _granicus_rec("good1", 6430, built_clip_id=6430),
        # Mismatched with NO valid counterpart must be left alone.
        "solo_bad": _granicus_rec("solo_bad", 9999, built_clip_id=9998),
    }
    assert has_duplicate_candidates(records)
    planned = plan_removals(records, live_guids_by_uid={}, include_orphaned_dups=False)
    assert [p.uid for p in planned] == ["stale1"]
    assert planned[0].reason == "mismatched-duplicate"
    assert planned[0].kept_uids == ("good1",)


def test_plan_removals_orphaned_duplicate_guid() -> None:
    records = {
        "old_uid": _granicus_rec("old_uid", 1001, body="Parks and Recreation Commission"),
        "live_uid": _granicus_rec("live_uid", 1001, body="Parks & Rec"),
        # Both absent from live listing -> do not guess.
        "unlisted_a": _granicus_rec("unlisted_a", 1002),
        "unlisted_b": _granicus_rec("unlisted_b", 1002),
        # Suppressed aggregate copy should not trigger removal.
        "sup_a": _granicus_rec("sup_a", 1003, suppressed=True),
        "sup_b": _granicus_rec("sup_b", 1003),
    }
    guid_1001 = records["live_uid"]["provider_guid"]
    planned = plan_removals(records, live_guids_by_uid={"live_uid": guid_1001})
    assert [p.uid for p in planned] == ["old_uid"]
    assert planned[0].reason == "orphaned-duplicate-guid"
    assert planned[0].kept_uids == ("live_uid",)


def test_plan_removals_requires_matching_recording_identity() -> None:
    records = {
        "uid_a": _granicus_rec("uid_a", 1001),
        "uid_b": _granicus_rec("uid_b", 1001),
    }
    # A different recording H happens to compute uid_a while clip 1001 is absent from live.
    other_guid = "https://fortworthgov.granicus.com/DownloadFile.php?view_id=10&clip_id=9999"
    planned = plan_removals(records, live_guids_by_uid={"uid_a": other_guid})
    assert planned == []


def test_plan_removals_resolves_unlisted_pair_to_richest_record_when_enabled() -> None:
    views = "https://fortworthgov.granicus.com/DownloadFile.php?view_id={}&clip_id=6426"
    richer = _granicus_rec("rich_uid", 6426)
    richer["provider_guid"] = richer["video_url"] = views.format(9)
    richer["judging"] = {"subjects": {"a": {}, "b": {}, "c": {}}}
    poorer = _granicus_rec("poor_uid", 6426)
    poorer["provider_guid"] = poorer["video_url"] = views.format(5)
    poorer["judging"] = {"subjects": {"a": {}}}
    records = {"rich_uid": richer, "poor_uid": poorer}

    assert plan_removals(records, {}) == []
    planned = plan_removals(records, {}, resolve_unlisted_dups=True)
    assert [p.uid for p in planned] == ["poor_uid"]
    assert planned[0].reason == "unlisted-duplicate-recording"
    assert planned[0].kept_uids == ("rich_uid",)


def test_plan_removals_unlisted_resolution_skips_a_live_uid_with_changed_guid() -> None:
    records = {
        "live_uid": _granicus_rec("live_uid", 1001),
        "archived_uid": _granicus_rec("archived_uid", 1001),
    }
    records["archived_uid"]["judging"] = {"subjects": {"a": {}}}
    changed_guid = "https://fortworthgov.granicus.com/DownloadFile.php?view_id=10&clip_id=9999"
    assert plan_removals(records, {"live_uid": changed_guid}, resolve_unlisted_dups=True) == []


def test_plan_removals_unlisted_tie_keeps_lowest_uid() -> None:
    records = {
        "b_uid": _granicus_rec("b_uid", 6427),
        "a_uid": _granicus_rec("a_uid", 6427),
    }
    planned = plan_removals(records, {}, resolve_unlisted_dups=True)
    assert [p.uid for p in planned] == ["b_uid"]
    assert planned[0].kept_uids == ("a_uid",)


def test_plan_removals_skips_when_multiple_live_hits() -> None:
    records = {
        "uid_a": _granicus_rec("uid_a", 2001),
        "uid_b": _granicus_rec("uid_b", 2001),
    }
    guid_2001 = records["uid_a"]["provider_guid"]
    planned = plan_removals(
        records,
        live_guids_by_uid={"uid_a": guid_2001, "uid_b": guid_2001},
    )
    assert planned == []


def test_plan_removals_same_clip_under_two_views_keeps_live_view() -> None:
    view = "https://fortworthgov.granicus.com/DownloadFile.php?view_id={}&clip_id=6454"
    kept = _granicus_rec("keep_uid", 6454)
    kept["provider_guid"] = view.format(5)
    kept["video_url"] = view.format(5)
    stale = _granicus_rec("stale_uid", 6454)
    stale["provider_guid"] = view.format(9)
    stale["video_url"] = view.format(9)
    records = {"keep_uid": kept, "stale_uid": stale}

    assert has_duplicate_candidates(records)
    planned = plan_removals(records, live_guids_by_uid={"keep_uid": view.format(5)})
    assert [p.uid for p in planned] == ["stale_uid"]
    assert planned[0].reason == "orphaned-duplicate-recording"
    assert planned[0].kept_uids == ("keep_uid",)


def test_plan_removals_same_clip_skips_when_both_views_are_live() -> None:
    view = "https://fortworthgov.granicus.com/DownloadFile.php?view_id={}&clip_id=6454"
    first = _granicus_rec("uid_a", 6454)
    first["provider_guid"] = first["video_url"] = view.format(5)
    second = _granicus_rec("uid_b", 6454)
    second["provider_guid"] = second["video_url"] = view.format(9)
    records = {"uid_a": first, "uid_b": second}

    planned = plan_removals(
        records,
        live_guids_by_uid={"uid_a": view.format(5), "uid_b": view.format(9)},
    )
    assert planned == []


def test_live_uids_cover_every_feed_sharing_one_source_key(monkeypatch) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import scripts.prune_duplicate_uids as prune
    from citypods.models import Episode

    guid = "https://fortworthgov.granicus.com/MediaPlayer.php?view_id=5&clip_id=6454"
    source = {"feed_urls": ["https://fortworthgov.granicus.com/ViewPublisherRSS.php?view_id=5"]}

    class FakeProvider:
        calls = 0

        def fetch_episodes(self, city_source):
            FakeProvider.calls += 1
            return [
                Episode(
                    guid=guid,
                    title="Bid Opening",
                    published=datetime(2026, 11, 12, tzinfo=UTC),
                    video_url=guid.replace("MediaPlayer", "DownloadFile"),
                    body="Bid Opening",
                )
            ]

    def city(slug: str, author: str):
        return SimpleNamespace(
            slug=slug,
            provider="granicus",
            source={**source, "body": "Bid Opening"},
            podcast_author=author,
            uid_overrides={},
        )

    monkeypatch.setattr(prune, "get_provider", lambda name: FakeProvider())
    live, ambiguous = prune._live_uids_for_cities(
        [
            city("fort-worth-tx-bid-opening", "City of Fort Worth, TX"),
            city("fort-worth-tx-city-council", "Fort Worth Council"),
        ],
        {},
    )

    assert FakeProvider.calls == 1
    assert len(live) == 2
    assert not ambiguous
    assert set(live.values()) == {guid}


def test_publish_manifest_entries_updates_cas(tmp_path) -> None:
    import json

    from citypods.statesync import MANIFEST_KEY, MANIFEST_VERSION, publish_manifest_entries

    rel = "sources/abc123/episodes.json"
    target = tmp_path / rel
    target.parent.mkdir(parents=True)
    target.write_text('{"episodes": {}}\n')

    class _FakeCASStorage:
        cas_capable = True

        def __init__(self) -> None:
            self.objects: dict[str, bytes] = {
                MANIFEST_KEY: json.dumps(
                    {
                        "version": MANIFEST_VERSION,
                        "generation": 4,
                        "objects": {rel: {"size": 999, "digest": "stale"}},
                        "tombstones": [rel],
                    }
                ).encode()
            }

        def get_file(self, key: str, dest) -> None:
            raise NotImplementedError

        def list_objects(self, prefix: str = ""):
            return []

        def get_bytes(self, key: str):
            data = self.objects.get(key)
            return (data, "etag-1") if data is not None else None

        def put_cas(self, key: str, payload: bytes, content_type: str, **kwargs) -> None:
            assert kwargs.get("if_match") == "etag-1"
            self.objects[key] = payload

    storage = _FakeCASStorage()
    assert publish_manifest_entries(storage, tmp_path, [rel])
    updated = json.loads(storage.objects[MANIFEST_KEY])
    assert updated["generation"] == 5
    assert updated["objects"][rel]["size"] == target.stat().st_size
    assert updated["objects"][rel]["digest"] != "stale"
    assert rel not in updated["tombstones"]


def test_plan_removals_never_removes_a_uid_the_feeds_disagree_about() -> None:
    view = "https://x.granicus.com/MediaPlayer.php?view_id={}&clip_id=701"
    records = {
        "a": {"provider_guid": view.format(5)},
        "b": {"provider_guid": view.format(9)},
    }
    planned = plan_removals(records, {"b": view.format(9)}, protected=frozenset({"a"}))
    assert planned == []


def test_plan_removals_matches_an_opaque_guid_exactly() -> None:
    record = {"provider_guid": "701", "video_url": "https://x.swagit.com/videos/701/download"}
    planned = plan_removals({"live": record, "old": dict(record)}, {"live": "701"})
    assert [item.uid for item in planned] == ["old"]
