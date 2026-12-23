"""Rechecking hosted recordings that are shorter than declared (GH#851)."""

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from citypods.availability import (
    AVAILABLE,
    CONFIRMED_PARTIAL,
    PLAYABLE,
    SUSPECTED_PARTIAL,
    TRANSPORT_FAILED,
    MediaAvailability,
    Observation,
    classify,
)
from citypods.integrity import (
    REPAIR_TIMELINE_REPLAN,
    clear_resolved_timeline_audio_integrity,
    needs_timeline_audio_repair,
)
from citypods.models import Episode, SourceMedia
from citypods.records import episode_to_record
from citypods.statesync import _apply_changes

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "flag_short_recordings.py"
SPEC = importlib.util.spec_from_file_location("flag_short_recordings", SCRIPT)
flags = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(flags)


def _record(
    decoded: float = 600.0, *, state: str | None = AVAILABLE, uid: str = "u1", **extra
) -> dict:
    return {
        "uid": uid,
        "duration": 1000,
        "audio": {"url": "https://cdn.example/u1.m4a"},
        "sources": [{"duration": decoded, "duration_basis": "decoded"}],
        "media_availability": {"state": state} if state else None,
        **extra,
    }


def _flagged_episode(state: str, *, checked: timedelta) -> Episode:
    records = {"u1": _record()}
    flags.flag_records(records, uids=None, cohort="c")
    now = datetime.now(UTC)
    ep = Episode(guid="g", uid="u1", title="t", published=now, video_url="https://x/v.mp4")
    ep.integrity = records["u1"]["integrity"]
    at = (now + checked).isoformat()
    ep.media_availability = MediaAvailability(state=state, last_check=at, last_verdict=at)
    return ep


def test_flags_only_hosted_short_recordings_awaiting_a_verdict():
    assert flags.short_ratio(_record()) == pytest.approx(0.6)
    assert flags.short_ratio(_record(950.0)) is None
    assert flags.short_ratio(_record(state=CONFIRMED_PARTIAL)) is None
    assert flags.short_ratio(_record(state="confirmed_empty")) is None
    assert flags.short_ratio(_record(audio={})) is None


def test_reads_the_persisted_record_shape():
    ep = Episode(
        guid="g", uid="u1", title="t", published=datetime.now(UTC), video_url="https://x/v.mp4"
    )
    ep.duration = 1000
    ep.hosted_audio_url = "https://cdn.example/u1.m4a"
    ep.sources = [
        SourceMedia(
            id="s0",
            provider="granicus",
            ref=ep.video_url,
            media_kind="direct",
            watch_url=None,
            duration=600.0,
            duration_basis="decoded",
        )
    ]
    assert flags.short_ratio(episode_to_record(ep)) == pytest.approx(0.6)


def test_another_active_repair_is_left_alone():
    other = {"timeline_audio": {"status": "rendered-duration-mismatch", "repair": ["x"]}}
    records = {"u1": _record(integrity=other)}
    rows = flags.flag_records(records, uids=None, cohort="c")
    assert rows[0][2].startswith("skipped")
    assert records["u1"]["integrity"] == other


@pytest.mark.parametrize(
    ("state", "checked", "active"),
    [
        (AVAILABLE, timedelta(days=-30), True),  # not re-read yet
        (SUSPECTED_PARTIAL, timedelta(hours=1), True),  # needs the second fetch
        (CONFIRMED_PARTIAL, timedelta(hours=1), False),
        (AVAILABLE, timedelta(hours=1), False),  # re-read and found complete
    ],
)
def test_flag_expires_once_a_newer_verdict_settles_it(state, checked, active):
    ep = _flagged_episode(state, checked=checked)
    assert needs_timeline_audio_repair(ep, REPAIR_TIMELINE_REPLAN) is active


def test_healthy_rendered_audio_does_not_clear_a_pending_recheck():
    ep = _flagged_episode(AVAILABLE, checked=timedelta(days=-30))
    assert clear_resolved_timeline_audio_integrity(ep, "ok") is False
    assert needs_timeline_audio_repair(ep, REPAIR_TIMELINE_REPLAN)


def test_a_failed_fetch_does_not_end_a_pending_recheck():
    ep = _flagged_episode(AVAILABLE, checked=timedelta(days=-30))
    ep.media_availability = classify(ep.media_availability, Observation(kind=TRANSPORT_FAILED))
    assert needs_timeline_audio_repair(ep, REPAIR_TIMELINE_REPLAN)
    ep.media_availability = classify(ep.media_availability, Observation(kind=PLAYABLE))
    assert not needs_timeline_audio_repair(ep, REPAIR_TIMELINE_REPLAN)


def test_a_named_record_is_rechecked_whatever_its_length_or_verdict():
    records = {
        "u1": _record(950.0),
        "u2": _record(uid="u2", state=CONFIRMED_PARTIAL),
    }
    assert flags.flag_records(dict(records), uids=None, cohort="c") == []

    rows = flags.flag_records(records, uids={"u1", "u2"}, cohort="c")

    assert [outcome for *_, outcome in rows] == ["flagged", "flagged, partial verdict cleared"]
    assert records["u1"]["media_availability"] == {"state": AVAILABLE}
    assert records["u2"]["media_availability"] is None


def test_a_named_record_that_is_withheld_or_overridden_is_left_alone():
    assert flags.short_ratio(_record(state="confirmed_empty"), named=True) is None
    overridden = _record(media_availability={"state": AVAILABLE, "operator_override": AVAILABLE})
    assert flags.short_ratio(overridden, named=True) is None


def test_a_cleared_verdict_survives_the_durable_state_merge():
    before = _record(state=CONFIRMED_PARTIAL)
    records = {"u1": dict(before)}
    flags.flag_records(records, uids={"u1"}, cohort="c")
    remote = dict(before)

    _apply_changes(remote, before, records["u1"])

    assert remote["media_availability"] is None
