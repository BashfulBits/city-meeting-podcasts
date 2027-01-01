"""Tests for durable state sync + reconciliation against the LocalStorage backend."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import UTC, datetime

import pytest

from citypods import statesync
from citypods.models import AgendaRecord
from citypods.records import (
    calendar_records_path,
    load_calendar_records,
    load_records,
    protected_blocks_for_lane,
    save_calendar_records,
    save_records,
)
from citypods.statesync import (
    STATE_PREFIX,
    TransientStateSyncError,
    _apply_changes,
    ensure_remote_manifest,
    fetch_remote_records,
    mark_state_deleted,
    mark_state_dirty,
    pull_state,
    push_asr_runtime_log_merged,
    push_calendar_records_merged,
    push_record_changes,
    push_records_merged,
    push_state,
    push_transcript_quality_log_merged,
    push_transcript_quality_rollups_merged,
    reconcile_state,
    record_write_lock,
    snapshot_records,
    unsaved_record_sources,
)
from citypods.storage import StorageReadUnavailable
from citypods.storage.local import LocalStorage


def _age(store: LocalStorage, key: str, days: float) -> None:
    """Backdate a remote object's mtime so the age guard treats it as old."""
    path = store._path(key)
    old = time.time() - days * 86400
    os.utime(path, (old, old))


def test_push_then_reconcile_reclaims_orphans_keeps_current(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"

    # A current local record + a stale remote-only one (e.g. left by an old source_key).
    (state_dir / "sources" / "current").mkdir(parents=True)
    (state_dir / "sources" / "current" / "episodes.json").write_text("{}")
    bucket.put_file(
        f"{STATE_PREFIX}/sources/stale/episodes.json",
        _tmpfile(tmp_path, "{}"),
        "application/json",
    )
    _age(bucket, f"{STATE_PREFIX}/sources/stale/episodes.json", days=30)

    assert push_state(bucket, state_dir) == 1
    assert reconcile_state(bucket, state_dir) == 1

    # Stale remote-only object is gone; the current one survives the sweep...
    assert not bucket.exists(f"{STATE_PREFIX}/sources/stale/episodes.json")
    assert bucket.exists(f"{STATE_PREFIX}/sources/current/episodes.json")
    # ...and pull no longer restores the stale record.
    restored = pull_state(bucket, tmp_path / "restored")
    assert (tmp_path / "restored" / "sources" / "current" / "episodes.json").exists()
    assert not (tmp_path / "restored" / "sources" / "stale" / "episodes.json").exists()
    assert restored == 1


def test_reconcile_age_guard_keeps_young_orphans(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    # Remote-only object with no local counterpart, but freshly written: must be kept,
    # mirroring gc_audio's floor (a build may not have written its local copy yet).
    bucket.put_file(
        f"{STATE_PREFIX}/sources/fresh/episodes.json",
        _tmpfile(tmp_path, "{}"),
        "application/json",
    )

    assert reconcile_state(bucket, state_dir, min_age_days=7.0) == 0
    assert bucket.exists(f"{STATE_PREFIX}/sources/fresh/episodes.json")

    # Once it ages past the floor it becomes reclaimable.
    _age(bucket, f"{STATE_PREFIX}/sources/fresh/episodes.json", days=10)
    assert reconcile_state(bucket, state_dir, min_age_days=7.0) == 1
    assert not bucket.exists(f"{STATE_PREFIX}/sources/fresh/episodes.json")


def test_push_state_only_prefixes_scopes_to_owned_sources(tmp_path):
    """H6b scope hook: a source-sharded job pulls the whole prefix for render context but must push
    back ONLY the source_keys it owns, or it re-uploads its stale copy of a sibling shard's record
    (the cross-shard clobber). ``only_prefixes`` restricts the push to the owned paths."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    for key in ("mine", "theirs"):
        (state_dir / "sources" / key).mkdir(parents=True)
        (state_dir / "sources" / key / "episodes.json").write_text("{}")
    # A non-source state file (run history) must also be excluded by a sources-only scope.
    (state_dir / "run_summary.json").write_text("{}")

    pushed = push_state(bucket, state_dir, only_prefixes=["sources/mine/"])

    assert pushed == 1
    assert bucket.exists(f"{STATE_PREFIX}/sources/mine/episodes.json")
    assert not bucket.exists(f"{STATE_PREFIX}/sources/theirs/episodes.json")
    assert not bucket.exists(f"{STATE_PREFIX}/run_summary.json")

    # The default (no scope) still pushes everything — the single-writer / full-run case.
    assert push_state(bucket, state_dir) == 3
    assert bucket.exists(f"{STATE_PREFIX}/sources/theirs/episodes.json")


def test_push_state_only_paths_uploads_exact_files(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    events = state_dir / "run_events"
    events.mkdir(parents=True)
    (events / "current.json").write_text("{}")
    (events / "historical.json").write_text("{}")

    assert push_state(bucket, state_dir, only_paths=["run_events/current.json"]) == 1
    assert bucket.exists(f"{STATE_PREFIX}/run_events/current.json")
    assert not bucket.exists(f"{STATE_PREFIX}/run_events/historical.json")

    with pytest.raises(ValueError):
        push_state(
            bucket,
            state_dir,
            only_prefixes=["run_events/"],
            only_paths=["run_events/current.json"],
        )
    with pytest.raises(ValueError):
        push_state(bucket, state_dir, only_paths=["../outside.json"])

    # Interior dot segments must canonicalize before the CAS guard and upload key are selected.
    (state_dir / "llm_budget.json").write_text("{}")
    assert push_state(bucket, state_dir, only_paths=["run_events/../llm_budget.json"]) == 1
    assert bucket.exists(f"{STATE_PREFIX}/llm_budget.json")


def test_scoped_run_event_push_does_not_delete_prior_events(tmp_path):
    """Scoped shard pushes are upload-only, so later ASR events do not erase audio events."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    events = state_dir / "run_events"
    events.mkdir(parents=True)

    old_event = _tmpfile(tmp_path, '{"lane":"audio"}')
    bucket.put_file(f"{STATE_PREFIX}/run_events/audio.json", old_event, "application/json")

    (events / "asr.json").write_text('{"lane":"transcribe"}')
    pushed = push_state(bucket, state_dir, only_prefixes=["run_events/"])

    assert pushed == 1
    assert bucket.exists(f"{STATE_PREFIX}/run_events/audio.json")
    assert bucket.exists(f"{STATE_PREFIX}/run_events/asr.json")


def test_reconcile_state_full_run_guard(tmp_path):
    """A source-sharded job owns only a subset, so reconcile (which reaps every remote object with
    no local counterpart) would delete its siblings' records. ``full_run=False`` makes it a no-op;
    the periodic full run does the sweep."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    bucket.put_file(
        f"{STATE_PREFIX}/sources/stale/episodes.json",
        _tmpfile(tmp_path, "{}"),
        "application/json",
    )
    _age(bucket, f"{STATE_PREFIX}/sources/stale/episodes.json", days=30)

    # A shard must not sweep — the orphan survives.
    assert reconcile_state(bucket, state_dir, full_run=False) == 0
    assert bucket.exists(f"{STATE_PREFIX}/sources/stale/episodes.json")

    # The full run reaps it as before.
    assert reconcile_state(bucket, state_dir, full_run=True) == 1
    assert not bucket.exists(f"{STATE_PREFIX}/sources/stale/episodes.json")


# --- cross-lane write isolation: foreign-block-preserving push (review/12 §H6) ----------


def _seed_remote(bucket: LocalStorage, src_key: str, episodes: dict) -> None:
    """Write a source's records straight into the bucket's ``state/`` layout (the 'remote')."""
    path = bucket.root / STATE_PREFIX / "sources" / src_key / "episodes.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": 2, "episodes": episodes}))


def test_fetch_remote_records_absent_returns_empty_not_none(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    # No remote file yet → {} (first writer, no clobber possible), distinct from None (read error).
    assert fetch_remote_records(bucket, "nope") == {}


def test_fetch_remote_records_reads_existing(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    _seed_remote(bucket, "s", {"u": {"uid": "u", "audio": {"url": "R"}}})
    assert fetch_remote_records(bucket, "s") == {"u": {"uid": "u", "audio": {"url": "R"}}}


def test_push_transcript_quality_log_merged_caps_and_unions(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    remote = _tmpfile(
        tmp_path,
        json.dumps(
            {
                "version": 1,
                "events": [
                    {"id": "e1", "created_at": "2026-07-10T00:00:00+00:00"},
                    {"id": "e2", "created_at": "2026-07-10T00:01:00+00:00"},
                ],
            }
        ),
    )
    bucket.put_file(f"{STATE_PREFIX}/transcript_quality_log.json", remote, "application/json")
    (state_dir / "transcript_quality_log.json").write_text(
        json.dumps(
            {
                "version": 1,
                "events": [
                    {"id": "e2", "created_at": "2026-07-10T00:01:00+00:00"},
                    {"id": "e3", "created_at": "2026-07-10T00:02:00+00:00"},
                ],
            }
        )
    )
    assert push_transcript_quality_log_merged(bucket, state_dir, max_events=2) == 1
    restored = tmp_path / "restored"
    pull_state(bucket, restored)
    merged = json.loads((restored / "transcript_quality_log.json").read_text())
    assert [event["id"] for event in merged["events"]] == ["e2", "e3"]


def test_push_transcript_quality_rollups_merged_preserves_stable_evidence(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    remote = _tmpfile(
        tmp_path,
        json.dumps(
            {
                "version": 1,
                "rows": [
                    {
                        "source_key": "src-1",
                        "body_key": "city-council",
                        "body_name": "City Council",
                        "evidence": {"sample-a": {"sample_id": "sample-a"}},
                    }
                ],
            }
        ),
    )
    bucket.put_file(f"{STATE_PREFIX}/transcript_quality_rollups.json", remote, "application/json")
    (state_dir / "transcript_quality_rollups.json").write_text(
        json.dumps(
            {
                "version": 1,
                "rows": [
                    {
                        "source_key": "src-1",
                        "body_key": "city-council",
                        "body_name": "City Council",
                        "evidence": {"sample-b": {"sample_id": "sample-b"}},
                    }
                ],
            }
        )
    )
    assert push_transcript_quality_rollups_merged(bucket, state_dir) == 1
    restored = tmp_path / "restored"
    pull_state(bucket, restored)
    merged = json.loads((restored / "transcript_quality_rollups.json").read_text())
    assert sorted(merged["rows"][0]["evidence"]) == ["sample-a", "sample-b"]


def test_push_records_merged_preserves_concurrent_audio(tmp_path):
    """The reported regression: an ASR (transcribe) shard pulled state before an audio run wrote a
    new hosted-audio URL. On push it must preserve the remote's newer audio block while writing its
    own fresh transcript — not re-upload its stale start-of-run audio (cross-lane lost update)."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    sk = "src1"
    # Remote (freshest): an audio run hosted audio AFTER this ASR run's pull_state.
    _seed_remote(bucket, sk, {"u1": {"uid": "u1", "audio": {"url": "NEW", "key": "kNEW"}}})
    # Local (this ASR shard): stale audio from its start-of-run snapshot + a fresh transcript.
    save_records(
        state_dir,
        sk,
        {"u1": {"uid": "u1", "audio": {"url": None}, "transcript": {"key": "t1", "synced": True}}},
    )

    pushed = push_records_merged(
        bucket, state_dir, [sk], protected_blocks=protected_blocks_for_lane("transcribe")
    )
    assert pushed == 1

    # What landed in the bucket: audio preserved (not clobbered), transcript written.
    restored = tmp_path / "restored"
    pull_state(bucket, restored)
    final = load_records(restored, sk)["u1"]
    assert final["audio"] == {"url": "NEW", "key": "kNEW"}
    assert final["transcript"]["synced"] is True
    # The local on-disk copy is rewritten to match what was pushed (so a later reuse sees the URL).
    assert load_records(state_dir, sk)["u1"]["audio"]["url"] == "NEW"


def test_push_records_merged_pushes_independent_sources_concurrently(tmp_path):
    class ConcurrentLocalStorage(LocalStorage):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._lock = threading.Lock()
            self._upload_barrier = threading.Barrier(2)
            self._active = 0
            self.peak_uploads = 0

        def put_file(self, key, local_path, content_type):
            if key.startswith("state/record-updates/"):
                with self._lock:
                    self._active += 1
                    self.peak_uploads = max(self.peak_uploads, self._active)
                self._upload_barrier.wait(timeout=2)
                with self._lock:
                    self._active -= 1
            return super().put_file(key, local_path, content_type)

    bucket = ConcurrentLocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    for source_key in ("source-a", "source-b"):
        _seed_remote(bucket, source_key, {"u1": {"uid": "u1"}})
        save_records(state_dir, source_key, {"u1": {"uid": "u1", "tags": [source_key]}})

    assert (
        push_records_merged(bucket, state_dir, ["source-a", "source-b"], protected_blocks=()) == 2
    )
    assert bucket.peak_uploads == 2


def test_push_records_merged_checks_maintenance_lease_before_writing(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    save_records(state_dir, "src1", {"u1": {"uid": "u1"}})

    class _Lease:
        def __init__(self):
            self.checked = 0

        def assert_held(self):
            self.checked += 1

    lease = _Lease()
    assert (
        push_records_merged(
            bucket,
            state_dir,
            ["src1"],
            protected_blocks=protected_blocks_for_lane("chapter"),
            lane="chapter",
            maintenance_lease=lease,
        )
        == 1
    )
    assert lease.checked == 2  # on entry, and again just before the upload (the lock may wait)


def test_push_calendar_records_merged_preserves_concurrent_history(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    sk = "src1"
    when = datetime(2020, 5, 1, tzinfo=UTC)

    remote_state = tmp_path / "remote-state"
    save_calendar_records(
        remote_state,
        sk,
        {
            "u1": AgendaRecord(
                body="City Council",
                title="Council meeting",
                published=when,
                links={"agenda": "https://calendar.example/agenda.pdf"},
                uid="u1",
            )
        },
    )
    bucket.put_file(
        f"{STATE_PREFIX}/sources/{sk}/calendar.json",
        calendar_records_path(remote_state, sk),
        "application/json",
    )
    save_calendar_records(
        state_dir,
        sk,
        {
            "u1": AgendaRecord(
                body="City Council",
                title="Council meeting",
                published=when,
                links={"minutes": "https://calendar.example/minutes.pdf"},
                uid="u1",
            ),
            "u2": AgendaRecord(
                body="Library Board",
                title="Library meeting",
                published=when,
                uid="u2",
            ),
        },
    )

    assert push_calendar_records_merged(bucket, state_dir, [sk]) == 1
    restored = tmp_path / "restored"
    pull_state(bucket, restored)
    records = load_calendar_records(restored, sk)
    assert set(records) == {"u1", "u2"}
    assert records["u1"].links == {
        "agenda": "https://calendar.example/agenda.pdf",
        "minutes": "https://calendar.example/minutes.pdf",
    }


def test_push_calendar_records_merged_skips_missing_local_calendar(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")

    assert push_calendar_records_merged(bucket, tmp_path / "state", ["src1"]) == 0
    assert not bucket.exists(f"{STATE_PREFIX}/sources/src1/calendar.json")


def test_push_calendar_records_merged_skips_remote_listing_failure(tmp_path):
    class _ListingFailsStorage(LocalStorage):
        def list_objects(self, prefix=""):
            raise RuntimeError("remote listing failed")

    bucket = _ListingFailsStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    record = AgendaRecord(
        body="City Council",
        title="Council meeting",
        published=datetime(2020, 5, 1, tzinfo=UTC),
        uid="u1",
    )
    save_calendar_records(state_dir, "src1", {record.uid: record})

    assert push_calendar_records_merged(bucket, state_dir, ["src1"]) == 0
    assert load_calendar_records(state_dir, "src1") == {record.uid: record}


@pytest.mark.parametrize("wrapped", [False, True])
def test_calendar_transient_read_defers_source_without_overwrite(tmp_path, wrapped):
    from citypods.storage.base import StorageReadUnavailable

    error = AttributeError("'StreamingChecksumBody' object has no attribute 'strip'")

    class FailingReadStorage(LocalStorage):
        def get_file(self, key, local_path):
            if "/src1/" in key:
                raise StorageReadUnavailable(key, error) if wrapped else error
            return super().get_file(key, local_path)

    bucket = FailingReadStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    record = AgendaRecord(
        body="Council", title="Meeting", published=datetime(2020, 5, 1, tzinfo=UTC), uid="new"
    )
    for sk in ["src1", "src2"]:
        save_calendar_records(state_dir, sk, {record.uid: record})
    key = f"{STATE_PREFIX}/sources/src1/calendar.json"
    original = b'{"records": {"remote-only": {}}}'
    bucket._path(key).parent.mkdir(parents=True, exist_ok=True)
    bucket._path(key).write_bytes(original)
    local_before = calendar_records_path(state_dir, "src1").read_bytes()
    messages = []

    assert (
        push_calendar_records_merged(bucket, state_dir, ["src1", "src2"], log=messages.append) == 1
    )
    assert bucket._path(key).read_bytes() == original
    assert calendar_records_path(state_dir, "src1").read_bytes() == local_before
    assert bucket.exists(f"{STATE_PREFIX}/sources/src2/calendar.json")
    assert "skipping push" in messages[0]


@pytest.mark.parametrize("error", [AttributeError("unrelated bug"), PermissionError("denied")])
def test_calendar_nontransient_read_failure_propagates(tmp_path, error):
    class FailingReadStorage(LocalStorage):
        def get_file(self, key, local_path):
            raise error

    bucket = FailingReadStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    record = AgendaRecord(
        body="Council", title="Meeting", published=datetime(2020, 5, 1, tzinfo=UTC), uid="u1"
    )
    save_calendar_records(state_dir, "src1", {record.uid: record})
    key = f"{STATE_PREFIX}/sources/src1/calendar.json"
    bucket.put_file(key, calendar_records_path(state_dir, "src1"), "application/json")
    with pytest.raises(type(error)):
        push_calendar_records_merged(bucket, state_dir, ["src1"])


def test_push_calendar_records_merged_skips_malformed_remote_calendar(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    record = AgendaRecord(
        body="City Council",
        title="Council meeting",
        published=datetime(2020, 5, 1, tzinfo=UTC),
        uid="u1",
    )
    save_calendar_records(state_dir, "src1", {record.uid: record})
    malformed = _tmpfile(tmp_path, "not json", "malformed-calendar.json")
    key = f"{STATE_PREFIX}/sources/src1/calendar.json"
    bucket.put_file(key, malformed, "application/json")

    assert push_calendar_records_merged(bucket, state_dir, ["src1"]) == 0
    assert bucket._path(key).read_text() == "not json"
    assert load_calendar_records(state_dir, "src1") == {record.uid: record}


def test_push_records_merged_transcribe_lane_preserves_remote_served_duration(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    sk = "src1"
    _seed_remote(
        bucket,
        sk,
        {
            "u1": {
                "uid": "u1",
                "served_duration_seconds": 1200.0,
                "audio": {"url": "REMOTE", "key": "k1", "duration_served": 1200.0},
            }
        },
    )
    save_records(
        state_dir,
        sk,
        {
            "u1": {
                "uid": "u1",
                "served_duration_seconds": 900.0,
                "audio": {"url": "LOCAL", "key": "k1", "duration_served": 900.0},
                "transcript": {"key": "t1", "synced": True},
            }
        },
    )

    pushed = push_records_merged(
        bucket, state_dir, [sk], protected_blocks=protected_blocks_for_lane("transcribe")
    )

    assert pushed == 1
    restored = tmp_path / "restored"
    pull_state(bucket, restored)
    final = load_records(restored, sk)["u1"]
    assert final["served_duration_seconds"] == 1200.0
    assert final["audio"]["duration_served"] == 1200.0
    assert final["transcript"]["key"] == "t1"


def test_push_records_merged_transcribe_lane_can_add_missing_served_duration(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    sk = "src1"
    _seed_remote(
        bucket,
        sk,
        {"u1": {"uid": "u1", "audio": {"url": "REMOTE", "key": "k1"}, "transcript": None}},
    )
    save_records(
        state_dir,
        sk,
        {
            "u1": {
                "uid": "u1",
                "served_duration_seconds": 900.0,
                "audio": {"url": "REMOTE", "key": "k1", "duration_served": 900.0},
                "transcript": {"key": "t1", "synced": True},
            }
        },
    )

    pushed = push_records_merged(
        bucket, state_dir, [sk], protected_blocks=protected_blocks_for_lane("transcribe")
    )

    assert pushed == 1
    restored = tmp_path / "restored"
    pull_state(bucket, restored)
    final = load_records(restored, sk)["u1"]
    assert final["served_duration_seconds"] == 900.0
    assert final["transcript"]["key"] == "t1"


def test_push_records_merged_preserves_remote_decoded_plan_from_stale_audio_lane(tmp_path):
    """An audio shard that started from stale state must not overwrite a repaired decoded plan."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    sk = "src1"
    _seed_remote(
        bucket,
        sk,
        {
            "u1": {
                "uid": "u1",
                "sources": [{"id": "s0", "duration": 100.0, "duration_basis": "decoded"}],
                "timeline": {"version": "silence:2+swagit-concat:1", "segments": []},
                "audio": {"url": "REMOTE", "key": "decoded-key", "spec_hash": "decoded-spec"},
            }
        },
    )
    save_records(
        state_dir,
        sk,
        {
            "u1": {
                "uid": "u1",
                "sources": [{"id": "s0", "duration": 101.0, "duration_basis": "container"}],
                "timeline": {"version": "silence:2+swagit-concat:1", "segments": []},
                "audio": {"url": "LOCAL", "key": "container-key", "spec_hash": "container-spec"},
            }
        },
    )

    pushed = push_records_merged(
        bucket, state_dir, [sk], protected_blocks=protected_blocks_for_lane("audio")
    )

    assert pushed == 1
    restored = tmp_path / "restored"
    pull_state(bucket, restored)
    final = load_records(restored, sk)["u1"]
    assert final["sources"][0]["duration_basis"] == "decoded"
    assert final["audio"]["key"] == "decoded-key"
    assert load_records(state_dir, sk)["u1"]["sources"][0]["duration_basis"] == "decoded"


def test_push_records_merged_audio_lane_defers_to_reset_tombstone(tmp_path):
    """End-to-end version of the TOCTOU regression (GH#1627 CodeRabbit review): a concurrent
    agenda/chapter maintenance reset tombstones ``links.agenda_text_artifact_key`` in remote after
    this audio run's local snapshot was taken. Without ``agenda_link_baseline`` the audio lane
    "owns" `links` and would resurrect the stale key on push; with it, remote's tombstone wins."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    sk = "src1"
    _seed_remote(
        bucket,
        sk,
        {"u1": {"uid": "u1", "links": {"agenda_text_artifact_key": None}}},
    )
    # This run's local copy still carries the pre-reset value: AgendaTextStage's reuse fast-path
    # never touched it, since the field was still present when this run started.
    save_records(
        state_dir,
        sk,
        {"u1": {"uid": "u1", "links": {"agenda_text_artifact_key": "stale-key"}}},
    )
    baseline = {sk: {"u1": {"agenda_text_artifact_key": "stale-key"}}}

    pushed = push_records_merged(
        bucket,
        state_dir,
        [sk],
        protected_blocks=protected_blocks_for_lane("audio"),
        lane="audio",
        agenda_link_baseline=baseline,
    )

    assert pushed == 1
    restored = tmp_path / "restored"
    pull_state(bucket, restored)
    final = load_records(restored, sk)["u1"]
    assert final["links"]["agenda_text_artifact_key"] is None
    assert load_records(state_dir, sk)["u1"]["links"]["agenda_text_artifact_key"] is None


def test_push_records_merged_owned_uids_no_sibling_shard_clobber(tmp_path):
    """Two transcribe shards split ONE source per-episode (review/18 §3.2). Each pulled the whole
    source, so each local carries a snapshot-stale transcript for the uid it does not own. Pushing
    with owned_uids must let each shard write only its uid and preserve the sibling's fresh one."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    sk = "src1"
    _seed_remote(
        bucket,
        sk,
        {"uid1": {"uid": "uid1", "transcript": None}, "uid2": {"uid": "uid2", "transcript": None}},
    )
    protected = protected_blocks_for_lane("transcribe")

    # Shard A owns uid1: writes uid1's transcript; its uid2 copy is the start-of-run snapshot.
    state_a = tmp_path / "state_a"
    save_records(
        state_a,
        sk,
        {
            "uid1": {"uid": "uid1", "transcript": {"key": "A", "synced": True}},
            "uid2": {"uid": "uid2", "transcript": None},
        },
    )
    assert (
        push_records_merged(
            bucket, state_a, [sk], protected_blocks=protected, owned_uids={sk: frozenset({"uid1"})}
        )
        == 1
    )

    # Shard B owns uid2. It pulled BEFORE A's push, so its uid1 transcript is stale (None). On push
    # it re-reads the freshest remote (now carrying A's uid1) and must preserve it.
    state_b = tmp_path / "state_b"
    save_records(
        state_b,
        sk,
        {
            "uid1": {"uid": "uid1", "transcript": None},
            "uid2": {"uid": "uid2", "transcript": {"key": "B", "synced": True}},
        },
    )
    assert (
        push_records_merged(
            bucket, state_b, [sk], protected_blocks=protected, owned_uids={sk: frozenset({"uid2"})}
        )
        == 1
    )

    restored = tmp_path / "restored"
    pull_state(bucket, restored)
    final = load_records(restored, sk)
    assert final["uid1"]["transcript"]["key"] == "A"  # sibling shard not regressed
    assert final["uid2"]["transcript"]["key"] == "B"


def test_push_records_merged_first_write_when_remote_absent(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    save_records(state_dir, "fresh", {"u": {"uid": "u", "audio": {"url": "A"}}})
    # No remote yet → push the local record whole (no clobber risk).
    assert push_records_merged(bucket, state_dir, ["fresh"], protected_blocks=frozenset()) == 1
    assert bucket.exists(f"{STATE_PREFIX}/sources/fresh/episodes.json")


class _UnreadableBucket(LocalStorage):
    """A backend whose objects list as present but fail to download — a transient read error."""

    def get_file(self, key, local_path) -> bool:
        return False


def test_push_records_merged_skips_unreadable_remote_rather_than_clobber(tmp_path):
    bucket = _UnreadableBucket(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    sk = "src1"
    _seed_remote(bucket, sk, {"u1": {"uid": "u1", "audio": {"url": "NEW"}}})
    save_records(state_dir, sk, {"u1": {"uid": "u1", "audio": {"url": None}}})

    # Remote is present but unreadable → fail safe: skip the push, never clobber the newer remote.
    pushed = push_records_merged(bucket, state_dir, [sk], protected_blocks=frozenset({"audio"}))
    assert pushed == 0
    remote_file = bucket.root / STATE_PREFIX / "sources" / sk / "episodes.json"
    assert json.loads(remote_file.read_text())["episodes"]["u1"]["audio"]["url"] == "NEW"


def test_push_records_merged_can_requeue_on_unreadable_remote(tmp_path):
    bucket = _UnreadableBucket(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    sk = "src1"
    _seed_remote(bucket, sk, {"u1": {"uid": "u1"}})
    save_records(state_dir, sk, {"u1": {"uid": "u1"}})

    with pytest.raises(TransientStateSyncError, match="unreadable"):
        push_records_merged(
            bucket,
            state_dir,
            [sk],
            protected_blocks=frozenset({"audio"}),
            raise_on_transient=True,
        )


def _runtime_log(samples):
    return {"version": 1, "samples": samples}


def _runtime_sample(sample_id, finished_at, transcribe_seconds):
    return {
        "id": sample_id,
        "finished_at": finished_at,
        "transcribe_seconds": transcribe_seconds,
        "recording_seconds": 100,
    }


def test_push_asr_runtime_log_merged_unions_remote_and_local_samples(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    remote_file = _tmpfile(
        tmp_path,
        json.dumps(_runtime_log([_runtime_sample("remote", 10, 10)])),
    )
    bucket.put_file(f"{STATE_PREFIX}/asr_runtime_log.json", remote_file, "application/json")
    (state_dir / "asr_runtime_log.json").write_text(
        json.dumps(_runtime_log([_runtime_sample("local", 20, 20)]))
    )

    assert push_asr_runtime_log_merged(bucket, state_dir) == 1

    restored = tmp_path / "restored"
    pull_state(bucket, restored)
    samples = json.loads((restored / "asr_runtime_log.json").read_text())["samples"]
    assert {s["id"] for s in samples} == {"remote", "local"}


def test_push_asr_runtime_log_merged_keeps_newest_100(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    samples = [_runtime_sample(f"s{i}", i, i + 1) for i in range(101)]
    (state_dir / "asr_runtime_log.json").write_text(json.dumps(_runtime_log(samples)))

    assert push_asr_runtime_log_merged(bucket, state_dir) == 1

    data = json.loads((state_dir / "asr_runtime_log.json").read_text())
    assert len(data["samples"]) == 100
    assert data["samples"][0]["id"] == "s1"


def test_push_asr_runtime_log_merged_skips_unreadable_remote(tmp_path):
    bucket = _UnreadableBucket(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    remote_file = _tmpfile(
        tmp_path,
        json.dumps(_runtime_log([_runtime_sample("remote", 10, 10)])),
    )
    bucket.put_file(f"{STATE_PREFIX}/asr_runtime_log.json", remote_file, "application/json")
    (state_dir / "asr_runtime_log.json").write_text(
        json.dumps(_runtime_log([_runtime_sample("local", 20, 20)]))
    )

    assert push_asr_runtime_log_merged(bucket, state_dir) == 0

    remote_path = bucket.root / STATE_PREFIX / "asr_runtime_log.json"
    samples = json.loads(remote_path.read_text())["samples"]
    assert {s["id"] for s in samples} == {"remote"}


def _tmpfile(tmp_path, text: str, name: str = "_payload.json"):
    # CR2-TS-04: name defaults to the historical single-file behavior (safe for every existing
    # caller that only ever writes one payload per test), but a test writing more than one
    # payload before either gets uploaded (LocalStorage.put_file copies immediately, but a test
    # may stage multiple sources first) must pass distinct names — reusing the default here
    # would silently clobber an earlier payload before it's ever read.
    p = tmp_path / name
    p.write_text(text)
    return p


# ── coordination-key exclusion from the bulk sync (H17 PR3) ───────────────────────


class _CASLocal(LocalStorage):
    """A LocalStorage that advertises CAS (like an R2-backed routing storage) so statesync treats
    coordination keys (state/compute_budget.json) as CAS-managed and skips them in the bulk sync."""

    cas_capable = True

    def get_bytes(self, key):
        path = self._path(key)
        if not path.exists():
            return None
        return path.read_bytes(), str(path.stat().st_mtime_ns)

    def put_cas(self, key, data, content_type, *, if_none_match=None, if_match=None):
        from citypods.storage.s3 import CASConflict

        current = self.get_bytes(key)
        if if_none_match == "*" and current is not None:
            raise CASConflict(key)
        if if_match is not None and (current is None or current[1] != if_match):
            raise CASConflict(key)
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return self.public_url(key), self.get_bytes(key)[1]


def test_push_state_excludes_cas_managed_budget(tmp_path):
    bucket = _CASLocal(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "compute_budget.json").write_text('{"month": "2026-06", "backends": {}}')
    save_records(state_dir, "src1", {"u1": {"uid": "u1"}})

    pushed = push_state(bucket, state_dir)
    # The CAS-managed ledger is NOT bulk-pushed (it would clobber the R2 CAS object); records are.
    assert not bucket.exists(f"{STATE_PREFIX}/compute_budget.json")
    assert bucket.exists(f"{STATE_PREFIX}/sources/src1/episodes.json")
    assert pushed == 1


def test_scoped_push_does_not_publish_partial_manifest_when_remote_manifest_is_missing(tmp_path):
    from citypods.storage.routing import COORDINATION_PREFIXES, RoutingStorage

    b2 = LocalStorage(root=tmp_path / "b2", url_prefix="https://b2")
    r2 = _CASLocal(root=tmp_path / "r2", url_prefix="https://r2")
    storage = RoutingStorage(
        primary=b2, coordination=r2, coordination_prefixes=COORDINATION_PREFIXES
    )
    state_dir = tmp_path / "state"
    save_records(state_dir, "src", {"u1": {"uid": "u1"}})
    (state_dir / "work.json").write_text("[]")

    assert push_state(storage, state_dir, only_prefixes=["work.json"]) == 1
    assert b2.exists(f"{STATE_PREFIX}/work.json")
    assert not r2.exists(f"{STATE_PREFIX}/catalog/manifest.json")


def test_ensure_remote_manifest_seeds_complete_snapshot_before_scoped_push(tmp_path):
    from citypods.storage.routing import COORDINATION_PREFIXES, RoutingStorage

    b2 = LocalStorage(root=tmp_path / "b2", url_prefix="https://b2")
    r2 = _CASLocal(root=tmp_path / "r2", url_prefix="https://r2")
    storage = RoutingStorage(
        primary=b2, coordination=r2, coordination_prefixes=COORDINATION_PREFIXES
    )
    state_dir = tmp_path / "state"
    save_records(state_dir, "src", {"u1": {"uid": "u1"}})
    (state_dir / "work.json").write_text("[]")

    assert ensure_remote_manifest(storage, state_dir) is True
    manifest = json.loads((r2._path(f"{STATE_PREFIX}/catalog/manifest.json")).read_text())
    assert set(manifest["objects"]) == {"sources/src/episodes.json", "work.json"}

    # A later scoped reconcile push must preserve the complete seed rather than replacing it with
    # the one file it owns.
    assert push_state(storage, state_dir, only_prefixes=["work.json"]) == 1
    manifest = json.loads((r2._path(f"{STATE_PREFIX}/catalog/manifest.json")).read_text())
    assert set(manifest["objects"]) == {"sources/src/episodes.json", "work.json"}


def test_push_state_includes_budget_for_non_cas_backend(tmp_path):
    # A plain B2/local backend (no real CAS) keeps the prior behavior: the ledger rides the sync.
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "compute_budget.json").write_text('{"month": "2026-06", "backends": {}}')

    push_state(bucket, state_dir)
    assert bucket.exists(f"{STATE_PREFIX}/compute_budget.json")


def test_pull_state_skips_cas_managed_budget(tmp_path):
    bucket = _CASLocal(root=tmp_path / "bucket", url_prefix="https://x")
    # Seed a budget + a record on the remote.
    import tempfile

    for key, body in (
        (f"{STATE_PREFIX}/compute_budget.json", '{"month": "2026-06", "backends": {}}'),
        (f"{STATE_PREFIX}/sources/src1/episodes.json", '{"episodes": {}}'),
    ):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            tf.write(body)
            tmp = tf.name
        bucket.put_file(key, tmp, "application/json")

    state_dir = tmp_path / "state"
    restored = pull_state(bucket, state_dir)
    # The CAS-managed ledger is not restored into the local snapshot; the record is.
    assert not (state_dir / "compute_budget.json").exists()
    assert (state_dir / "sources" / "src1" / "episodes.json").exists()
    assert restored == 1


class _FlakyKeyError(Exception):
    """Stand-in for a real backend's connectivity-level error (timeout, dropped connection)."""


class _FlakyBucket(LocalStorage):
    """A backend where one specific key raises on every ``get_file`` — simulating the Backblaze
    B2 object that reproducibly failed with ``RetriesExceededError`` in build 452-455 (GH#455)."""

    flaky_key: str | None = None
    flaky_error: type[BaseException] = _FlakyKeyError

    def get_file(self, key, local_path) -> bool:
        if key == self.flaky_key:
            raise self.flaky_error("connection reset by peer")
        return super().get_file(key, local_path)


def test_pull_state_skips_key_with_transient_download_error(tmp_path, monkeypatch):
    from citypods.storage import s3 as s3_module

    monkeypatch.setattr(s3_module, "transient_download_errors", lambda: (_FlakyKeyError,))

    bucket = _FlakyBucket(root=tmp_path / "bucket", url_prefix="https://x")
    bucket.flaky_key = f"{STATE_PREFIX}/sources/bad/episodes.json"
    _seed_remote(bucket, "bad", {"u": {"uid": "u"}})
    _seed_remote(bucket, "good", {"u": {"uid": "u"}})

    state_dir = tmp_path / "state"
    local_copy = state_dir / "sources" / "bad" / "episodes.json"
    local_copy.parent.mkdir(parents=True)
    local_copy.write_text('{"old": {}}')
    warnings = []
    restored = pull_state(bucket, state_dir, log=warnings.append)

    # The flaky key is skipped (not raised through) and the rest of the snapshot still restores.
    assert restored == 1
    assert (state_dir / "sources" / "good" / "episodes.json").exists()
    assert local_copy.read_text() == '{"old": {}}'
    assert any("bad" in w for w in warnings)


def test_pull_state_fails_when_a_record_file_has_no_local_copy(tmp_path, monkeypatch):
    """Without it the run would rebuild the source from the listing and overwrite the records."""
    from citypods.storage import s3 as s3_module

    monkeypatch.setattr(s3_module, "transient_download_errors", lambda: (_FlakyKeyError,))

    bucket = _FlakyBucket(root=tmp_path / "bucket", url_prefix="https://x")
    bucket.flaky_key = f"{STATE_PREFIX}/sources/bad/episodes.json"
    _seed_remote(bucket, "bad", {"u": {"uid": "u"}})

    with pytest.raises(StorageReadUnavailable, match="sources/bad/episodes.json"):
        pull_state(bucket, tmp_path / "state", log=lambda _: None)


def test_pull_state_propagates_non_transient_error(tmp_path, monkeypatch):
    """Only the transient set is swallowed — a real (operator) error still surfaces, so a
    regression that made ``pull_state`` catch everything wouldn't slip past this suite."""
    from citypods.storage import s3 as s3_module

    monkeypatch.setattr(s3_module, "transient_download_errors", lambda: (_FlakyKeyError,))

    bucket = _FlakyBucket(root=tmp_path / "bucket", url_prefix="https://x")
    bucket.flaky_key = f"{STATE_PREFIX}/sources/bad/episodes.json"
    bucket.flaky_error = RuntimeError
    _seed_remote(bucket, "bad", {"u": {"uid": "u"}})

    with pytest.raises(RuntimeError):
        pull_state(bucket, tmp_path / "state")


def test_pull_state_downloads_in_parallel(tmp_path):
    """The durable snapshot is thousands of small latency-bound objects; downloading them one at a
    time made build start-up dominate the `tag` lane's short job budget (a ~11-minute serial
    restore of ~3.5k files, ahead of the wall-clock `stop()` window, was cancelling that lane
    outright). ``pull_state`` must fan the per-object GETs across a pool so independent round trips
    overlap: a serial restore of N artificially-slowed gets would take ~N*delay, the pool must be a
    small fraction of that, and peak in-flight concurrency must exceed one."""
    import threading

    n = 24
    delay = 0.05
    live = {"cur": 0, "peak": 0}
    lock = threading.Lock()

    class _SlowBucket(LocalStorage):
        def get_file(self, key, local_path) -> bool:
            with lock:
                live["cur"] += 1
                live["peak"] = max(live["peak"], live["cur"])
            try:
                time.sleep(delay)
                return super().get_file(key, local_path)
            finally:
                with lock:
                    live["cur"] -= 1

    bucket = _SlowBucket(root=tmp_path / "bucket", url_prefix="https://x")
    for i in range(n):
        _seed_remote(bucket, f"src{i:02d}", {"u": {"uid": f"u{i}"}})

    start = time.monotonic()
    restored = pull_state(bucket, tmp_path / "state")
    elapsed = time.monotonic() - start

    assert restored == n
    # The deterministic proof of overlap: peak in-flight concurrency > 1 can only happen if calls
    # actually ran concurrently, regardless of CI runner speed/contention.
    assert live["peak"] > 1, f"pull_state ran serially (peak concurrency {live['peak']})"
    # A generous, non-flaky backstop against a full regression to serial (which would take
    # >= n * delay): loose enough to tolerate a heavily contended CI runner's scheduling overhead,
    # while still failing if pull_state stopped overlapping calls altogether.
    assert elapsed < (n * delay) * 0.85, (
        f"pull_state took {elapsed:.2f}s, close to the serial bound {n * delay:.2f}s"
    )
    # Every file lands intact — no cross-thread path/content mixups under the fan-out.
    for i in range(n):
        path = tmp_path / "state" / "sources" / f"src{i:02d}" / "episodes.json"
        assert json.loads(path.read_text())["episodes"]["u"]["uid"] == f"u{i}"


def test_pull_state_only_paths_skips_unrequested_objects(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    _seed_remote(bucket, "wanted", {"u": {"uid": "wanted"}})
    _seed_remote(bucket, "unwanted", {"u": {"uid": "unwanted"}})

    restored = pull_state(
        bucket,
        tmp_path / "state",
        only_paths=["sources/wanted/episodes.json"],
    )

    assert restored == 1
    assert (tmp_path / "state" / "sources" / "wanted" / "episodes.json").exists()
    assert not (tmp_path / "state" / "sources" / "unwanted" / "episodes.json").exists()


def test_pull_state_only_paths_avoids_full_listing_without_a_manifest(tmp_path):
    class NoListBucket(LocalStorage):
        def list_objects(self, _prefix):
            raise AssertionError("a scoped restore must not list the full state snapshot")

    bucket = NoListBucket(root=tmp_path / "bucket", url_prefix="https://x")
    bucket.put_file(
        f"{STATE_PREFIX}/sources/wanted/episodes.json",
        _tmpfile(tmp_path, '{"episodes": {}}'),
        "application/json",
    )

    restored = pull_state(
        bucket,
        tmp_path / "state",
        only_paths=["sources/wanted/episodes.json"],
    )

    assert restored == 1
    assert (tmp_path / "state" / "sources" / "wanted" / "episodes.json").exists()


def test_pull_state_only_paths_restores_object_missing_from_manifest(tmp_path):
    """A stale or degraded manifest must not silently empty a scoped restore (#3133)."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    manifest_dir = tmp_path / "bucket" / "state" / "catalog"
    manifest_dir.mkdir(parents=True)
    manifest = {
        "version": 1,
        "generation": 1,
        "objects": {},
        "tombstones": ["ledger_b.json"],
    }
    (manifest_dir / "manifest.json").write_text(json.dumps(manifest))
    wanted = tmp_path / "bucket" / "state" / "ledger_a.json"
    wanted.write_text('{"reference_candidates": {"a": {}}}')
    deleted = tmp_path / "bucket" / "state" / "ledger_b.json"
    deleted.write_text('{"people": {}}')

    restored = pull_state(
        bucket,
        tmp_path / "state",
        only_paths=["ledger_a.json", "ledger_b.json"],
    )

    assert restored == 1
    assert (tmp_path / "state" / "ledger_a.json").exists()
    assert not (tmp_path / "state" / "ledger_b.json").exists()


def test_reconcile_state_skips_cas_managed_budget(tmp_path):
    bucket = _CASLocal(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    budget = _tmpfile(tmp_path, '{"month": "2026-06", "backends": {}}', name="_budget.json")
    stale = _tmpfile(tmp_path, '{"episodes": {}}', name="_stale.json")
    bucket.put_file(f"{STATE_PREFIX}/compute_budget.json", budget, "application/json")
    bucket.put_file(f"{STATE_PREFIX}/sources/stale/episodes.json", stale, "application/json")
    _age(bucket, f"{STATE_PREFIX}/compute_budget.json", days=30)
    _age(bucket, f"{STATE_PREFIX}/sources/stale/episodes.json", days=30)

    assert reconcile_state(bucket, state_dir) == 1
    assert bucket.exists(f"{STATE_PREFIX}/compute_budget.json")
    assert not bucket.exists(f"{STATE_PREFIX}/sources/stale/episodes.json")


def test_cas_managed_uses_router_instance_prefixes_not_global(tmp_path):
    # A RoutingStorage built with CUSTOM coordination_prefixes must drive the bulk-sync exclusion
    # from its own config, not the module-level COORDINATION_PREFIXES (which could diverge).
    from citypods.statesync import _is_cas_managed
    from citypods.storage.routing import COORDINATION_PREFIXES, RoutingStorage

    class _CASPrimary(LocalStorage):
        cas_capable = True

    primary = LocalStorage(root=tmp_path / "b2", url_prefix="https://b2")
    coord = _CASPrimary(root=tmp_path / "r2", url_prefix="https://r2")
    router = RoutingStorage(
        primary=primary,
        coordination=coord,
        coordination_prefixes=("state/custom_coord.json",),
    )
    # The router's own prefix is CAS-managed; the global default budget key is NOT (this router
    # doesn't manage it) — proving statesync consults the instance, not the constant.
    assert _is_cas_managed(router, "state/custom_coord.json") is True
    assert _is_cas_managed(router, "state/compute_budget.json") is False
    assert "state/compute_budget.json" in COORDINATION_PREFIXES  # would be excluded if using global


def test_manifest_warm_pull_skips_unchanged_object_gets(tmp_path):
    class CountingStorage(LocalStorage):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.gets = []

        def get_file(self, key, local_path):
            self.gets.append(key)
            return super().get_file(key, local_path)

    bucket = CountingStorage(root=tmp_path / "bucket", url_prefix="https://x")
    source = tmp_path / "source"
    save_records(source, "src", {"u1": {"uid": "u1"}})
    push_state(bucket, source)
    bucket.gets.clear()
    restored = tmp_path / "restored"
    assert pull_state(bucket, restored) == 1
    assert bucket.gets == ["state/catalog/manifest.json", "state/sources/src/episodes.json"]
    bucket.gets.clear()
    assert pull_state(bucket, restored) == 0
    assert bucket.gets == ["state/catalog/manifest.json"]


def test_dirty_push_uploads_only_registered_mutation(tmp_path):
    class CountingStorage(LocalStorage):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.puts = []

        def put_file(self, key, local_path, content_type):
            self.puts.append(key)
            return super().put_file(key, local_path, content_type)

    bucket = CountingStorage(root=tmp_path / "bucket", url_prefix="https://x")
    source = tmp_path / "source"
    save_records(source, "src", {"u1": {"uid": "u1"}})
    event = source / "run_events" / "one.json"
    event.parent.mkdir(parents=True)
    event.write_text("{}")
    mark_state_dirty(source, "run_events/one.json")
    push_state(bucket, source)
    bucket.puts.clear()
    event.write_text('{"changed": true}')
    mark_state_dirty(source, "run_events/one.json")
    assert push_state(bucket, source) == 1
    assert bucket.puts == ["state/run_events/one.json", "state/catalog/manifest.json"]


def test_tombstone_deletes_remote_object_and_is_applied_on_pull(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state = tmp_path / "state"
    save_records(state, "src", {"u1": {"uid": "u1"}})
    push_state(bucket, state)
    mark_state_deleted(state, "sources/src/episodes.json")
    (state / "sources" / "src" / "episodes.json").unlink()
    push_state(bucket, state)
    assert not bucket.exists(f"{STATE_PREFIX}/sources/src/episodes.json")
    restored = tmp_path / "restored"
    assert pull_state(bucket, restored) == 0
    assert not (restored / "sources" / "src" / "episodes.json").exists()


def test_invalid_remote_manifest_falls_back_to_full_push(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state = tmp_path / "state"
    save_records(state, "src", {"u1": {"uid": "u1"}})
    corrupt = _tmpfile(tmp_path, "not json", name="manifest.json")
    bucket.put_file(f"{STATE_PREFIX}/catalog/manifest.json", corrupt, "application/json")
    push_state(bucket, state)
    restored = tmp_path / "restored"
    assert pull_state(bucket, restored) == 1
    assert (restored / "sources" / "src" / "episodes.json").exists()


def test_cas_manifest_conflict_remerges_disjoint_updates(tmp_path):
    from citypods.storage.s3 import CASConflict

    class CASStorage(LocalStorage):
        cas_capable = True

        def get_bytes(self, key):
            path = self._path(key)
            if not path.exists():
                return None
            data = path.read_bytes()
            return data, str(path.stat().st_mtime_ns)

        def put_cas(self, key, data, content_type, *, if_none_match=None, if_match=None):
            current = self.get_bytes(key)
            if if_none_match == "*" and current is not None:
                raise CASConflict(key)
            if if_match is not None and (current is None or current[1] != if_match):
                raise CASConflict(key)
            path = self._path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return self.public_url(key), self.get_bytes(key)[1]

    bucket = CASStorage(root=tmp_path / "bucket", url_prefix="https://x")
    first = tmp_path / "first"
    second = tmp_path / "second"
    save_records(first, "one", {"u1": {"uid": "u1"}})
    push_state(bucket, first)
    save_records(second, "two", {"u2": {"uid": "u2"}})
    push_state(bucket, second)
    manifest = json.loads((bucket._path(f"{STATE_PREFIX}/catalog/manifest.json")).read_text())
    assert set(manifest["objects"]) == {"sources/one/episodes.json", "sources/two/episodes.json"}


def test_routed_manifest_is_published_on_r2_not_b2(tmp_path):
    from citypods.storage.routing import COORDINATION_PREFIXES, RoutingStorage
    from citypods.storage.s3 import CASConflict

    class CASLocal(LocalStorage):
        cas_capable = True

        def get_bytes(self, key):
            path = self._path(key)
            if not path.exists():
                return None
            return path.read_bytes(), str(path.stat().st_mtime_ns)

        def put_cas(self, key, data, content_type, *, if_none_match=None, if_match=None):
            current = self.get_bytes(key)
            if if_none_match == "*" and current is not None:
                raise CASConflict(key)
            if if_match is not None and (current is None or current[1] != if_match):
                raise CASConflict(key)
            path = self._path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return self.public_url(key), self.get_bytes(key)[1]

    b2 = LocalStorage(root=tmp_path / "b2", url_prefix="https://b2")
    r2 = CASLocal(root=tmp_path / "r2", url_prefix="https://r2")
    storage = RoutingStorage(
        primary=b2, coordination=r2, coordination_prefixes=COORDINATION_PREFIXES
    )
    state_dir = tmp_path / "state"
    save_records(state_dir, "src", {"u1": {"uid": "u1"}})

    assert push_state(storage, state_dir) == 1
    assert b2.exists(f"{STATE_PREFIX}/sources/src/episodes.json")
    assert not b2.exists(f"{STATE_PREFIX}/catalog/manifest.json")
    assert r2.exists(f"{STATE_PREFIX}/catalog/manifest.json")


def test_pull_state_only_prefixes_scopes_to_owned_sources(tmp_path):
    """Review/45 Initiative 1: sparse pull only restores files matching only_prefixes."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    src = tmp_path / "seed"
    for key in ("mine", "theirs"):
        (src / "sources" / key).mkdir(parents=True)
        (src / "sources" / key / "episodes.json").write_text(f'{{"src": "{key}"}}')
    (src / "run_summary.json").write_text('{"run": 1}')
    assert push_state(bucket, src) == 3

    dest = tmp_path / "dest"
    restored = pull_state(bucket, dest, only_prefixes=["sources/mine/"])
    assert restored == 1
    assert (dest / "sources" / "mine" / "episodes.json").exists()
    assert not (dest / "sources" / "theirs" / "episodes.json").exists()
    assert not (dest / "run_summary.json").exists()


def test_pull_state_only_prefixes_and_only_paths_mutually_exclusive(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    dest = tmp_path / "dest"
    with pytest.raises(ValueError, match="mutually exclusive"):
        pull_state(bucket, dest, only_prefixes=["sources/mine/"], only_paths=["run_summary.json"])


def test_pull_state_exclude_prefixes_skips_matching_objects_and_tombstones(tmp_path):
    """exclude_prefixes skips matching downloads (alone or with only_prefixes) and tombstones."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    src = tmp_path / "seed"
    (src / "sources" / "mine").mkdir(parents=True)
    (src / "sources" / "mine" / "episodes.json").write_text('{"src": "mine"}')
    (src / "run_events").mkdir(parents=True)
    (src / "run_events" / "old.json").write_text('{"event": 1}')
    (src / "run_summary.json").write_text('{"run": 1}')
    assert push_state(bucket, src) == 3

    dest = tmp_path / "dest"
    restored = pull_state(bucket, dest, exclude_prefixes=("run_events/",))
    assert restored == 2
    assert (dest / "sources" / "mine" / "episodes.json").exists()
    assert (dest / "run_summary.json").exists()
    assert not (dest / "run_events" / "old.json").exists()

    # Combining with only_prefixes (e.g. shard_pull_prefixes) still excludes run_events/.
    sharded = tmp_path / "sharded"
    restored_sharded = pull_state(
        bucket,
        sharded,
        only_prefixes=["sources/mine/", "run_events/", "run_summary.json"],
        exclude_prefixes=("run_events/",),
    )
    assert restored_sharded == 2
    assert not (sharded / "run_events" / "old.json").exists()

    # Tombstones under an excluded prefix do not unlink local files (e.g. an event written locally).
    manifest_path = bucket.root / statesync.MANIFEST_KEY
    manifest = json.loads(manifest_path.read_text())
    manifest["tombstones"].append("run_events/local.json")
    manifest_path.write_text(json.dumps(manifest))
    local_event = dest / "run_events" / "local.json"
    local_event.parent.mkdir(parents=True, exist_ok=True)
    local_event.write_text('{"local": true}')
    pull_state(bucket, dest, exclude_prefixes=("run_events/",))
    assert local_event.exists()

    # Excluded entries requested via only_paths are also skipped without noisy direct checks.
    logs: list[str] = []
    only_dest = tmp_path / "only"
    assert (
        pull_state(
            bucket,
            only_dest,
            only_paths=["run_events/missing.json", "run_summary.json"],
            exclude_prefixes=("run_events/",),
            log=logs.append,
        )
        == 1
    )
    assert (only_dest / "run_summary.json").exists()
    assert not (only_dest / "run_events" / "missing.json").exists()
    assert not any("run_events/missing.json" in line for line in logs)


def test_shard_pull_prefixes_includes_owned_and_global_controls():
    from citypods.statesync import GLOBAL_CONTROL_PREFIXES, shard_pull_prefixes

    prefixes = shard_pull_prefixes(["source-b", "source-a"])
    assert prefixes[:2] == ["sources/source-a/", "sources/source-b/"]
    assert set(prefixes[2:]) == set(GLOBAL_CONTROL_PREFIXES)


def test_push_records_merged_skips_unchanged_sources(tmp_path):
    """Review/45 Initiative 4: push_records_merged skips unchanged sources on second push."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"

    for sk in ("src1", "src2"):
        _seed_remote(bucket, sk, {"u1": {"uid": "u1", "tags": []}})
        save_records(state_dir, sk, {"u1": {"uid": "u1", "tags": [sk]}})

    # First push: both sources are dirty -> pushes 2
    pushed1 = push_records_merged(bucket, state_dir, ["src1", "src2"], protected_blocks=())
    assert pushed1 == 2

    # Second push: neither source modified -> pushes 0 (skipped)
    pushed2 = push_records_merged(bucket, state_dir, ["src1", "src2"], protected_blocks=())
    assert pushed2 == 0

    # Unchanged files are saved; a changed or absent one is not.
    assert unsaved_record_sources(state_dir, ["src1", "src2"]) == []
    assert unsaved_record_sources(state_dir, ["src1", "gone"]) == ["gone"]

    # Modify only src1
    save_records(state_dir, "src1", {"u1": {"uid": "u1", "tags": ["src1", "updated"]}})

    assert unsaved_record_sources(state_dir, ["src1", "src2"]) == ["src1"]

    # Third push: only src1 is dirty -> pushes 1
    pushed3 = push_records_merged(bucket, state_dir, ["src1", "src2"], protected_blocks=())
    assert pushed3 == 1


def test_manifest_validation_rejects_escaping_and_absolute_paths():
    """#1972: _validate_manifest rejects manifests containing escaping or absolute paths."""
    from citypods.statesync import _validate_manifest

    valid_manifest = {
        "version": 1,
        "generation": 1,
        "objects": {"sources/denton/episodes.json": {"size": 10, "digest": "abc"}},
        "tombstones": ["sources/old/episodes.json"],
    }
    assert _validate_manifest(valid_manifest) is not None

    for bad_path in (
        "/etc/passwd.json",
        "\\windows\\system.json",
        "../../outside.json",
        "sources/../../evil.json",
        "./episodes.json",
        "catalog/manifest.json",
        ".dirty.json",
        ".tombstones.json",
        "file.txt",
        "",
        123,
    ):
        bad_obj_manifest = dict(valid_manifest)
        bad_obj_manifest["objects"] = {bad_path: {"size": 10, "digest": "abc"}}
        assert _validate_manifest(bad_obj_manifest) is None

        bad_tomb_manifest = dict(valid_manifest)
        bad_tomb_manifest["tombstones"] = [bad_path]
        assert _validate_manifest(bad_tomb_manifest) is None


def test_pull_state_rejects_absolute_and_escaping_only_paths(tmp_path):
    """#1972: pull_state rejects only_paths entries that are absolute or escape."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    dest = tmp_path / "dest"
    for bad_path in ("/etc/passwd.json", "../outside.json", "sources/../../outside.json"):
        with pytest.raises(ValueError):
            pull_state(bucket, dest, only_paths=[bad_path])


def test_pull_state_confinement_protects_external_sentinels_from_manifest_escapes(tmp_path):
    """#1972: Malicious manifest entries cannot overwrite or delete files outside state_dir."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.json"
    sentinel.write_text("external-sentinel-data")

    state_dir = tmp_path / "state"

    # Malicious manifest with absolute path and traversal path
    malicious_manifest = {
        "version": 1,
        "generation": 1,
        "objects": {
            str(sentinel): {"size": 100, "digest": "fake"},
            "../../outside/sentinel.json": {"size": 100, "digest": "fake"},
        },
        "tombstones": [str(sentinel), "../../outside/sentinel.json"],
    }
    (tmp_path / "bucket" / "state" / "catalog").mkdir(parents=True)
    (tmp_path / "bucket" / "state" / "catalog" / "manifest.json").write_text(
        json.dumps(malicious_manifest)
    )

    warnings = []
    restored = pull_state(bucket, state_dir, log=warnings.append)
    assert restored == 0
    # The external sentinel must remain untouched
    assert sentinel.read_text() == "external-sentinel-data"


def test_pull_state_confinement_protects_against_existing_symlinks(tmp_path):
    """#1972: Existing symlinks in state_dir cannot be used to escape or modify external files."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.json"
    sentinel.write_text("sentinel-safe-bytes")

    state_dir = tmp_path / "state"
    state_dir.mkdir()

    # Create symlink pointing directly to external sentinel
    (state_dir / "symlink.json").symlink_to(sentinel)

    # Create symlinked directory pointing to outside
    (state_dir / "ext_dir").symlink_to(outside)

    # 1. Attempt tombstone deletion via symlink
    manifest_tomb = {
        "version": 1,
        "generation": 1,
        "objects": {},
        "tombstones": ["symlink.json", "ext_dir/sentinel.json"],
    }
    (tmp_path / "bucket" / "state" / "catalog").mkdir(parents=True, exist_ok=True)
    (tmp_path / "bucket" / "state" / "catalog" / "manifest.json").write_text(
        json.dumps(manifest_tomb)
    )

    warnings = []
    pull_state(bucket, state_dir, log=warnings.append)
    # Sentinel was not deleted
    assert sentinel.exists()
    assert sentinel.read_text() == "sentinel-safe-bytes"

    # 2. Attempt download overwrite via symlink
    (tmp_path / "bucket" / "state" / "symlink.json").write_text('{"pwned": 1}')
    (tmp_path / "bucket" / "state" / "ext_dir").mkdir(parents=True, exist_ok=True)
    (tmp_path / "bucket" / "state" / "ext_dir" / "new_file.json").write_text('{"pwned": 2}')

    manifest_obj = {
        "version": 1,
        "generation": 2,
        "objects": {
            "symlink.json": {"size": 12, "digest": "xyz"},
            "ext_dir/new_file.json": {"size": 12, "digest": "xyz"},
        },
        "tombstones": [],
    }
    (tmp_path / "bucket" / "state" / "catalog" / "manifest.json").write_text(
        json.dumps(manifest_obj)
    )

    pull_state(bucket, state_dir, log=warnings.append)
    # External sentinel was not overwritten, and new_file.json was not created in outside dir
    assert sentinel.read_text() == "sentinel-safe-bytes"
    assert not (outside / "new_file.json").exists()


def test_pull_state_scoped_restore_never_unlinks_unrelated_tombstones(tmp_path):
    """#1972: Scoped pull_state (only_paths/only_prefixes) does not unlink unrelated files."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    (state_dir / "sources" / "denton").mkdir(parents=True)
    (state_dir / "sources" / "dallas").mkdir(parents=True)
    (state_dir / "sources" / "denton" / "episodes.json").write_text('{"city": "denton"}')
    (state_dir / "sources" / "dallas" / "episodes.json").write_text('{"city": "dallas"}')

    # Remote manifest has a tombstone for denton and valid object for dallas
    manifest = {
        "version": 1,
        "generation": 1,
        "objects": {
            "sources/dallas/episodes.json": {"size": 16, "digest": "dallas_digest"},
        },
        "tombstones": ["sources/denton/episodes.json"],
    }
    (tmp_path / "bucket" / "state" / "catalog").mkdir(parents=True)
    (tmp_path / "bucket" / "state" / "catalog" / "manifest.json").write_text(json.dumps(manifest))
    (tmp_path / "bucket" / "state" / "sources" / "dallas").mkdir(parents=True)
    (tmp_path / "bucket" / "state" / "sources" / "dallas" / "episodes.json").write_text(
        '{"city": "dallas", "updated": true}'
    )

    # 1. Scoped pull by only_paths: denton is unrelated and must NOT be unlinked
    pull_state(bucket, state_dir, only_paths=["sources/dallas/episodes.json"])
    assert (state_dir / "sources" / "denton" / "episodes.json").exists()
    assert (state_dir / "sources" / "dallas" / "episodes.json").exists()

    # 2. Scoped pull by only_prefixes: denton must NOT be unlinked
    pull_state(bucket, state_dir, only_prefixes=["sources/dallas/"])
    assert (state_dir / "sources" / "denton" / "episodes.json").exists()

    # 3. Download-only restore with apply_tombstones=False: denton is preserved even on full pull
    pull_state(bucket, state_dir, apply_tombstones=False)
    assert (state_dir / "sources" / "denton" / "episodes.json").exists()


def test_pull_state_fallback_listing_drops_escaping_keys(tmp_path):
    """#1972: Absent-manifest fallback restore filters out any escaping keys in storage."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.json"
    sentinel.write_text("sentinel-original")

    # Seed bucket directly without a manifest
    (tmp_path / "bucket" / "state" / "valid").mkdir(parents=True)
    (tmp_path / "bucket" / "state" / "valid" / "episodes.json").write_text('{"valid": true}')

    # Fake listing to simulate malicious/corrupt keys returned by storage
    def list_with_escapes(prefix):
        yield f"{STATE_PREFIX}/valid/episodes.json", 16
        yield f"{STATE_PREFIX}/../../outside/sentinel.json", 16
        yield f"{STATE_PREFIX}//outside/sentinel.json", 16

    bucket.list_objects = list_with_escapes

    dest = tmp_path / "dest"
    warnings = []
    restored = pull_state(bucket, dest, log=warnings.append)
    assert restored == 1
    assert (dest / "valid" / "episodes.json").exists()
    # Sentinel was not modified
    assert sentinel.read_text() == "sentinel-original"


def test_push_records_merged_bounds_concurrency(tmp_path, monkeypatch):
    """push_records_merged must use _MERGE_PUSH_MAX_WORKERS rather than _STATE_SYNC_MAX_WORKERS."""
    from citypods import statesync

    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    sources = [f"src{i}" for i in range(8)]
    for sk in sources:
        save_records(state_dir, sk, {"u1": {"uid": "u1"}})

    seen_workers: list[int] = []
    real_pool = statesync.ThreadPoolExecutor

    def _spy_pool(max_workers=None, **kwargs):
        seen_workers.append(max_workers)
        return real_pool(max_workers=max_workers, **kwargs)

    monkeypatch.setattr(statesync, "ThreadPoolExecutor", _spy_pool)

    assert push_records_merged(bucket, state_dir, sources, protected_blocks=()) == 8
    assert seen_workers == [statesync._MERGE_PUSH_MAX_WORKERS]
    assert statesync._MERGE_PUSH_MAX_WORKERS < statesync._STATE_SYNC_MAX_WORKERS


def test_push_calendar_records_merged_skips_unchanged_sources(tmp_path):
    """Calendar merge-push skips remote roundtrips for sources untouched since the last sync."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    when = datetime(2020, 5, 1, tzinfo=UTC)

    for sk in ("src1", "src2"):
        save_calendar_records(
            state_dir,
            sk,
            {"u1": AgendaRecord(body="Council", title="Meeting", published=when, uid="u1")},
        )

    assert push_calendar_records_merged(bucket, state_dir, ["src1", "src2"]) == 2
    assert push_calendar_records_merged(bucket, state_dir, ["src1", "src2"]) == 0

    save_calendar_records(
        state_dir,
        "src1",
        {
            "u1": AgendaRecord(body="Council", title="Updated", published=when, uid="u1"),
        },
    )
    assert push_calendar_records_merged(bucket, state_dir, ["src1", "src2"]) == 1

    # Concurrent local update during upload leaves the newer revision dirty for the next push.
    class _MutatingDuringPutStorage(LocalStorage):
        def put_file(self, key, local_path, content_type="application/octet-stream"):
            res = super().put_file(key, local_path, content_type)
            if key.endswith("/src1/calendar.json"):
                save_calendar_records(
                    state_dir,
                    "src1",
                    {
                        "u1": AgendaRecord(
                            body="Council", title="Revision C", published=when, uid="u1"
                        )
                    },
                )
            return res

    mutating_bucket = _MutatingDuringPutStorage(root=tmp_path / "bucket", url_prefix="https://x")
    save_calendar_records(
        state_dir,
        "src1",
        {"u1": AgendaRecord(body="Council", title="Revision B", published=when, uid="u1")},
    )
    assert push_calendar_records_merged(mutating_bucket, state_dir, ["src1"]) == 1
    assert push_calendar_records_merged(bucket, state_dir, ["src1"]) == 1
    remote_records = load_calendar_records(tmp_path / "bucket" / "state", "src1")
    assert remote_records["u1"].title == "Revision C"


def test_push_calendar_records_merged_skips_upload_when_remote_matches(tmp_path):
    """Even when calendar.json is absent from the manifest, an identical merge skips upload."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    when = datetime(2020, 5, 1, tzinfo=UTC)
    row = {"u1": AgendaRecord(body="Council", title="Meeting", published=when, uid="u1")}

    save_calendar_records(state_dir, "src1", row)
    assert push_calendar_records_merged(bucket, state_dir, ["src1"]) == 1

    # Simulate a fresh runner whose manifest omitted calendar.json, while enrich re-saves it.
    (state_dir / statesync.MANIFEST_REL_PATH).unlink()
    (state_dir / statesync.DIRTY_JOURNAL_NAME).unlink(missing_ok=True)

    puts = []

    class _CountingPutStorage(LocalStorage):
        def put_file(self, key, local_path, content_type="application/octet-stream"):
            puts.append(key)
            return super().put_file(key, local_path, content_type)

    counting_bucket = _CountingPutStorage(root=tmp_path / "bucket", url_prefix="https://x")
    assert push_calendar_records_merged(counting_bucket, state_dir, ["src1"]) == 0
    assert puts == []
    # Cleaned in local manifest so the next push within the same run skips remote reads too.
    assert push_calendar_records_merged(counting_bucket, state_dir, ["src1"]) == 0


class _RecordRaceBucket(_CASLocal):
    """CAS-capable bucket that can run a sibling writer in the middle of the next record upload."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cas_guard = threading.Lock()
        self.during_upload = None
        self.record_uploads = 0
        self.lock_writes = 0

    def put_cas(self, key, *args, **kwargs):
        with self._cas_guard:
            if key.startswith("maintenance-leases/"):
                self.lock_writes += 1
            return super().put_cas(key, *args, **kwargs)

    def put_file(self, key, local_path, content_type):
        if key.endswith("episodes.json") or key.startswith("state/record-updates/"):
            self.record_uploads += 1
            hook, self.during_upload = self.during_upload, None
            if hook:
                hook()
        return super().put_file(key, local_path, content_type)


def _race_setup(tmp_path):
    bucket = _RecordRaceBucket(tmp_path / "bucket", "https://example.invalid")
    seed = tmp_path / "seed"
    save_records(seed, "src", {"u1": {"uid": "u1", "audio": {"key": "a.m4a"}}})
    push_state(bucket, seed)
    dirs = {}
    for name in ("titles", "asr"):
        dirs[name] = tmp_path / name
        pull_state(bucket, dirs[name])
    bucket.record_uploads = bucket.lock_writes = 0
    return bucket, dirs


def _edit(state_dir, **blocks):
    records = load_records(state_dir, "src")
    records["u1"].update(blocks)
    save_records(state_dir, "src", records)


def _push_lane(bucket, state_dir, lane):
    return push_records_merged(
        bucket,
        state_dir,
        ["src"],
        protected_blocks=protected_blocks_for_lane(lane),
        lane=lane,
    )


def test_concurrent_record_writer_waits_instead_of_being_overwritten(tmp_path):
    bucket, dirs = _race_setup(tmp_path)
    _edit(dirs["titles"], provider_chapter_titles={"v": 1})
    _edit(dirs["asr"], transcript={"key": "t.vtt"})
    sibling = threading.Thread(target=_push_lane, args=(bucket, dirs["asr"], "transcribe"))

    def run_sibling():
        sibling.start()
        sibling.join(timeout=1.0)  # unlocked, it would finish here and then be overwritten

    bucket.during_upload = run_sibling
    _push_lane(bucket, dirs["titles"], "chapter-titles")
    sibling.join(timeout=30)

    record = fetch_remote_records(bucket, "src")["u1"]
    assert record["transcript"] == {"key": "t.vtt"}
    assert record["provider_chapter_titles"] == {"v": 1}


def test_busy_record_lock_skips_or_raises_without_writing(tmp_path, monkeypatch):
    monkeypatch.setattr(statesync, "RECORD_WRITE_LOCK_WAIT_SECONDS", 0)
    bucket, dirs = _race_setup(tmp_path)
    _edit(dirs["asr"], transcript={"key": "t.vtt"})
    with record_write_lock(bucket, "src", log=print):
        assert _push_lane(bucket, dirs["asr"], "transcribe") == 0
        with pytest.raises(TransientStateSyncError):
            push_records_merged(
                bucket,
                dirs["asr"],
                ["src"],
                protected_blocks=frozenset(),
                raise_on_transient=True,
            )
    assert "transcript" not in fetch_remote_records(bucket, "src")["u1"]
    assert _push_lane(bucket, dirs["asr"], "transcribe") == 1


def test_record_changes_keep_what_was_written_since_the_pull(tmp_path):
    bucket, dirs = _race_setup(tmp_path)
    baseline = tmp_path / "baseline"
    snapshot_records(dirs["titles"], ["src"], baseline)
    _edit(dirs["titles"], audio={"key": "a.m4a", "attempts": 0})
    _edit(dirs["asr"], transcript={"key": "t.vtt"})
    _push_lane(bucket, dirs["asr"], "transcribe")

    assert push_record_changes(bucket, dirs["titles"], baseline, ["src"]) == 1

    record = fetch_remote_records(bucket, "src")["u1"]
    assert record["transcript"] == {"key": "t.vtt"}
    assert record["audio"] == {"key": "a.m4a", "attempts": 0}
    assert push_record_changes(bucket, dirs["titles"], baseline, ["src"]) == 0


def test_push_that_adds_nothing_takes_no_lock_and_uploads_nothing(tmp_path):
    bucket, dirs = _race_setup(tmp_path)
    _edit(dirs["asr"], transcript={"key": "t.vtt"})
    assert _push_lane(bucket, dirs["asr"], "transcribe") == 1
    uploads, lock_writes = bucket.record_uploads, bucket.lock_writes
    assert uploads == 1 and lock_writes == 2

    # A lane that does not own `transcript` and holds a different one: its merge keeps the
    # remote's, so the result equals what is stored although its own file is modified.
    _edit(dirs["titles"], transcript={"key": "stale.vtt"})
    assert _push_lane(bucket, dirs["titles"], "chapter-titles") == 1

    assert (bucket.record_uploads, bucket.lock_writes) == (uploads, lock_writes)
    assert fetch_remote_records(bucket, "src")["u1"]["transcript"] == {"key": "t.vtt"}
    assert load_records(dirs["titles"], "src")["u1"]["transcript"] == {"key": "t.vtt"}
    assert _push_lane(bucket, dirs["titles"], "chapter-titles") == 0  # no longer queued


def test_push_that_changes_something_still_locks_and_uploads(tmp_path):
    bucket, dirs = _race_setup(tmp_path)
    _edit(dirs["titles"], provider_chapter_titles={"v": 1})
    assert _push_lane(bucket, dirs["titles"], "chapter-titles") == 1
    assert bucket.record_uploads == 1 and bucket.lock_writes == 2  # acquire and release


def test_replay_keeps_what_a_sibling_wrote_into_the_same_block():
    # Both sides created `audio`; the maintenance edit must not drop the sibling's key.
    remote = {"audio": {"key": "new.m4a"}}
    _apply_changes(remote, {}, {"audio": {"attempts": 0}})
    assert remote == {"audio": {"key": "new.m4a", "attempts": 0}}


def test_replay_keeps_a_sibling_removal_instead_of_restoring_stale_fields():
    before = {"audio": {"key": "old.m4a", "attempts": 2}}
    remote: dict = {}  # a sibling cleared the block
    _apply_changes(remote, before, {"audio": {"key": "old.m4a", "attempts": 0}})
    assert remote == {}


def test_failed_upload_leaves_the_workspace_and_baseline_untouched(tmp_path):
    bucket, dirs = _race_setup(tmp_path)
    baseline = tmp_path / "baseline"
    snapshot_records(dirs["titles"], ["src"], baseline)
    _edit(dirs["titles"], audio={"key": "a.m4a", "attempts": 0})
    _edit(dirs["asr"], transcript={"key": "t1.vtt"})
    _push_lane(bucket, dirs["asr"], "transcribe")
    workspace_before = load_records(dirs["titles"], "src")
    baseline_before = load_records(baseline, "src")

    def refuse(*args, **kwargs):
        raise OSError("upload failed")

    bucket.put_file = refuse
    assert push_record_changes(bucket, dirs["titles"], baseline, ["src"]) == 0

    assert load_records(dirs["titles"], "src") == workspace_before
    assert load_records(baseline, "src") == baseline_before


def test_edit_made_during_a_maintenance_push_is_not_lost(tmp_path):
    bucket, dirs = _race_setup(tmp_path)
    baseline = tmp_path / "baseline"
    snapshot_records(dirs["titles"], ["src"], baseline)
    _edit(dirs["titles"], audio={"key": "a.m4a", "attempts": 0})

    def edit_mid_push():
        _edit(dirs["titles"], summary="written during the push")

    bucket.during_upload = edit_mid_push
    assert push_record_changes(bucket, dirs["titles"], baseline, ["src"]) == 1

    assert load_records(dirs["titles"], "src")["u1"]["summary"] == "written during the push"
    assert push_record_changes(bucket, dirs["titles"], baseline, ["src"]) == 1
    assert fetch_remote_records(bucket, "src")["u1"]["summary"] == "written during the push"


def _stale_manifest_setup(tmp_path, monkeypatch):
    """A bucket whose manifest still holds the seed digest of a record file that a lane has since
    rewritten through the merge push, which never refreshes the manifest."""
    # Whole-file saves are what leave it stale; update files never touch the base.
    monkeypatch.setenv("CITYPODS_RECORD_UPDATES", "0")
    bucket = _CASLocal(tmp_path / "bucket", "https://example.invalid")
    seed = tmp_path / "seed"
    save_records(seed, "src", {"u1": {"uid": "u1"}})
    push_state(bucket, seed)
    lane = tmp_path / "lane"
    pull_state(bucket, lane)
    records = load_records(lane, "src")
    records["u1"]["transcript"] = {"key": "t.vtt"}
    save_records(lane, "src", records)
    push_records_merged(
        bucket, lane, ["src"], protected_blocks=protected_blocks_for_lane("transcribe")
    )
    key = f"{STATE_PREFIX}/sources/src/episodes.json"
    manifest = json.loads(bucket.get_bytes(statesync.MANIFEST_KEY)[0])
    assert manifest["objects"]["sources/src/episodes.json"]["digest"] != statesync._digest(
        bucket._path(key)
    )
    return bucket


def test_a_pull_leaves_nothing_dirty_even_when_the_remote_manifest_is_stale(tmp_path, monkeypatch):
    bucket = _stale_manifest_setup(tmp_path, monkeypatch)
    later = tmp_path / "later"
    pull_state(bucket, later)
    assert statesync._select_dirty_source_keys(later, ["src"], "episodes.json") == []


def test_a_file_edited_after_the_pull_is_still_dirty(tmp_path, monkeypatch):
    bucket = _stale_manifest_setup(tmp_path, monkeypatch)
    later = tmp_path / "later"
    pull_state(bucket, later)
    records = load_records(later, "src")
    records["u1"]["summary"] = "edited after the pull"
    save_records(later, "src", records)
    assert statesync._select_dirty_source_keys(later, ["src"], "episodes.json") == ["src"]


def test_a_file_whose_download_failed_is_not_trusted_as_the_baseline(tmp_path, monkeypatch):
    _stale_manifest_setup(tmp_path, monkeypatch)
    later = tmp_path / "later"
    save_records(later, "src", {"u1": {"uid": "u1", "summary": "unpushed local work"}})

    class _Down(_CASLocal):
        def get_file(self, key, local_path):
            if key.endswith("sources/src/episodes.json"):
                raise StorageReadUnavailable(key, TimeoutError("timed out"))  # keeps the local copy
            return super().get_file(key, local_path)

    down = _Down(tmp_path / "bucket", "https://example.invalid")
    pull_state(down, later)
    assert statesync._select_dirty_source_keys(later, ["src"], "episodes.json") == ["src"]


def test_merged_push_does_not_restore_a_pruned_record(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state = tmp_path / "state"
    key = "state/sources/src/episodes.json"
    save_records(tmp_path / "remote", "src", {"kept": {"uid": "kept"}})
    bucket.put_file(key, tmp_path / "remote/sources/src/episodes.json", "application/json")
    statesync.record_pruned_uids(bucket, tmp_path / "prune", "src", ["pruned"])
    save_records(state, "src", {uid: {"uid": uid} for uid in ("kept", "pruned", "new")})

    assert push_records_merged(bucket, state, ["src"], protected_blocks=()) == 1

    assert set(fetch_remote_records(bucket, "src")) == {"kept", "new"}
    assert set(load_records(state, "src")) == {"kept", "new"}


def test_merged_push_skips_a_source_whose_pruned_list_is_unreadable(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    garbage = tmp_path / "garbage.json"
    garbage.write_text("not json")
    bucket.put_file("state/archive/pruned-uids/src.json", garbage, "application/json")
    save_records(tmp_path / "state", "src", {"new": {"uid": "new"}})

    assert push_records_merged(bucket, tmp_path / "state", ["src"], protected_blocks=()) == 0
    assert not bucket.exists("state/sources/src/episodes.json")


def test_pruned_uid_entries_expire(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    listed = tmp_path / "pruned.json"
    listed.write_text(json.dumps({"removed": {"old": "2000-01-01T00:00:00+00:00"}}))
    bucket.put_file("state/archive/pruned-uids/src.json", listed, "application/json")

    assert statesync.fetch_pruned_uids(bucket, "src") == {}


def test_merged_push_keeps_work_a_prune_moved_onto_the_kept_record(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    key = "state/sources/src/episodes.json"
    moved = {"uid": "kept", "llm_tag_candidates": ["a"], "absorbed_uids": ["pruned"]}
    save_records(tmp_path / "remote", "src", {"kept": moved})
    bucket.put_file(key, tmp_path / "remote/sources/src/episodes.json", "application/json")
    save_records(tmp_path / "state", "src", {"kept": {"uid": "kept"}})

    assert push_records_merged(bucket, tmp_path / "state", ["src"], protected_blocks=()) == 1

    bucket.get_file(key, tmp_path / "out/sources/src/episodes.json")
    assert load_records(tmp_path / "out", "src") == {"kept": moved}


def test_bulk_push_never_uploads_a_pruned_uid_list(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    stale = tmp_path / "state/archive/pruned-uids/src.json"
    stale.parent.mkdir(parents=True)
    stale.write_text(json.dumps({"removed": {}}))

    push_state(bucket, tmp_path / "state")
    push_state(bucket, tmp_path / "state", only_paths=["archive/pruned-uids/src.json"])

    assert not bucket.exists("state/archive/pruned-uids/src.json")


def test_warm_pull_restores_an_object_rewritten_without_a_manifest_update(tmp_path):
    """Merge pushes rewrite record files but not the manifest; a cached copy must not freeze."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    source = tmp_path / "source"
    save_records(source, "src", {"u1": {"uid": "u1"}})
    push_state(bucket, source)
    cache = tmp_path / "cache"
    pull_state(bucket, cache)

    save_records(source, "src", {"u1": {"uid": "u1", "title": "changed"}})
    bucket.put_file(
        f"{STATE_PREFIX}/sources/src/episodes.json",
        source / "sources" / "src" / "episodes.json",
        "application/json",
    )

    assert pull_state(bucket, cache) == 1
    assert load_records(cache, "src")["u1"]["title"] == "changed"
    assert pull_state(bucket, cache) == 0


def test_warm_pull_downloads_again_when_the_bucket_cannot_be_listed(tmp_path, monkeypatch):
    # With updates on, a failed listing fails the restore instead (test_record_updates.py).
    monkeypatch.setenv("CITYPODS_RECORD_UPDATES", "0")

    class UnlistableBucket(LocalStorage):
        def iter_objects(self, _prefix=""):
            raise PermissionError("listing denied")

    bucket = UnlistableBucket(root=tmp_path / "bucket", url_prefix="https://x")
    source = tmp_path / "source"
    save_records(source, "src", {"u1": {"uid": "u1"}})
    push_state(bucket, source)
    cache = tmp_path / "cache"
    pull_state(bucket, cache)

    assert pull_state(bucket, cache) == 1


@pytest.mark.parametrize(
    "scope",
    [{}, {"only_prefixes": ["sources/new/"]}, {"only_paths": ["sources/new/episodes.json"]}],
)
def test_pull_state_restores_a_record_file_the_manifest_does_not_list(tmp_path, scope):
    """A new city's records are written only by merge pushes, which never touch the manifest."""
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    writer = tmp_path / "writer"
    save_records(writer, "old", {"u1": {"uid": "u1"}})
    push_state(bucket, writer)  # publishes a manifest that lists only "old"
    _seed_remote(bucket, "new", {"u2": {"uid": "u2"}})

    restored = tmp_path / "restored"
    pull_state(bucket, restored, **scope)

    assert set(load_records(restored, "new")) == {"u2"}
    assert bool(load_records(restored, "old")) is (not scope)
