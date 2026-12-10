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
    planned = plan_removals(records, live_uids=set(), include_orphaned_dups=False)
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
    planned = plan_removals(records, live_uids={"live_uid"})
    assert [p.uid for p in planned] == ["old_uid"]
    assert planned[0].reason == "orphaned-duplicate-guid"
    assert planned[0].kept_uids == ("live_uid",)


def test_plan_removals_skips_when_multiple_live_hits() -> None:
    records = {
        "uid_a": _granicus_rec("uid_a", 2001),
        "uid_b": _granicus_rec("uid_b", 2001),
    }
    planned = plan_removals(records, live_uids={"uid_a", "uid_b"})
    assert planned == []
