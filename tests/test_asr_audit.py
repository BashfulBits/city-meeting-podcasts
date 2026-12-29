"""The stored-transcript audit: scan, repair append-only, record the outcome (review/67 §5.13)."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from citypods import asr_repair, cli
from citypods.models import City, Episode
from citypods.ops import asr_audit
from citypods.records import episode_to_record, load_records, record_to_episode, save_records
from citypods.records import source_key as city_source_key
from citypods.stages import (
    _adopt_asr_keys,
    _asr_object_key,
    _asr_recipe_hash,
    _asr_words_object_key,
)
from citypods.statesync import fetch_remote_records, push_state
from citypods.storage.local import LocalStorage
from tests._cas_fake import MemCAS


def seg(start, end, text, p=0.98):
    words = text.split()
    step = (end - start) / max(1, len(words))
    return {
        "start": start,
        "end": end,
        "text": text,
        "words": [
            {"w": w, "s": round(start + i * step, 3), "e": round(start + (i + 1) * step, 3), "p": p}
            for i, w in enumerate(words)
        ],
    }


def looped_segments():
    segs = [seg(i * 5.0, i * 5.0 + 4.0, f"Ordinary sentence {i} here.") for i in range(6)]
    segs.append(seg(30.0, 38.0, "NEW SPEAKER 1. " * 12))
    segs += [
        seg(40.0 + i * 5.0, 44.0 + i * 5.0, f"Afterwards item {i} continues.") for i in range(4)
    ]
    return segs


def clean_segments():
    return [seg(i * 5.0, i * 5.0 + 4.0, f"Ordinary sentence {i} here.") for i in range(8)]


def fixed_redecode(city, audio_source):
    def redecode(start, end):
        words = "Commissioner Hall how do you vote Aye".split()
        return [
            SimpleNamespace(
                start=31.0,
                end=37.0,
                text=" ".join(words),
                words=[
                    SimpleNamespace(word=w, start=31.0 + i, end=31.8 + i, probability=0.97)
                    for i, w in enumerate(words)
                ],
            )
        ]

    return redecode


@pytest.fixture
def city():
    return City(
        slug="t-tx",
        provider="swagit",
        source={"feed_url": "x"},
        podcast_title="T",
        podcast_author="City of T",
        podcast_email="",
        podcast_description="d",
    )


def seed(
    tmp_path: Path,
    city: City,
    segs: list[dict],
    uid: str = "u1",
    published: datetime | None = None,
    basis: str = "served",
):
    sk = city_source_key(city)
    ep = Episode(
        guid="g1",
        uid=uid,
        title="Meeting",
        published=published or datetime(2026, 5, 20, tzinfo=UTC),
        video_url="https://src/vid.mp4",
        media_kind="direct",
        duration=3600,
        hosted_audio_url="https://cdn/audio/a.m4a",
    )
    recipe = _asr_recipe_hash(city, ep, None)
    asr_key = _asr_object_key(sk, uid, recipe)
    words_key = _asr_words_object_key(sk, uid, recipe)
    storage = LocalStorage(root=tmp_path / "docs" / "audio", url_prefix="https://cdn/audio")
    vtt, words = asr_repair.build_artifacts(segs, basis=basis)
    (tmp_path / "seed.vtt").write_bytes(vtt)
    (tmp_path / "seed.words.json").write_bytes(words)
    storage.put_file(asr_key, tmp_path / "seed.vtt", "text/vtt")
    storage.put_file(words_key, tmp_path / "seed.words.json", "application/json")
    _adopt_asr_keys(ep, storage, asr_key, words_key, recipe)
    state_dir = tmp_path / "state"
    records = load_records(state_dir, sk)
    records[uid] = episode_to_record(ep)
    save_records(state_dir, sk, records)
    push_state(storage, state_dir)
    return storage, sk, state_dir, asr_key, words_key


def audit(storage, state_dir, city, **kwargs):
    return asr_audit.run_audit(
        storage,
        state_dir,
        [city],
        redecode_factory=fixed_redecode,
        log=lambda msg: None,
        **kwargs,
    )


def test_dry_run_reports_the_repair_and_changes_nothing(tmp_path, city):
    storage, sk, state_dir, asr_key, _ = seed(tmp_path, city, looped_segments())
    summary = audit(storage, state_dir, city, write=False)
    assert (summary.scanned, summary.would_repair, summary.repaired) == (1, 1, 0)
    assert summary.episodes[0]["loops"][0]["phrase"] == "new speaker 1"
    assert fetch_remote_records(storage, sk)["u1"]["transcript"]["key"] == asr_key
    assert not (state_dir / asr_audit.LEDGER_NAME).exists()


def test_write_repairs_append_only_and_points_the_record_at_the_new_objects(tmp_path, city):
    storage, sk, state_dir, asr_key, words_key = seed(tmp_path, city, looped_segments())
    summary = audit(storage, state_dir, city, write=True)
    assert summary.repaired == 1 and summary.errors == 0

    transcript = fetch_remote_records(storage, sk)["u1"]["transcript"]
    new_key, new_words = transcript["key"], transcript["words_key"]
    assert new_key != asr_key and "-fix" in new_key
    assert new_key.rsplit("/", 1)[-1].startswith("u1-asr-")
    assert (
        transcript["spec_hash"]
        == record_to_episode(load_records(state_dir, sk)["u1"]).transcript_spec_hash
    )
    assert storage.exists(asr_key) and storage.exists(words_key)  # originals are never touched

    dest = tmp_path / "fixed.words.json"
    assert storage.get_file(new_words, dest)
    doc = json.loads(dest.read_text())
    assert "NEW SPEAKER" not in dest.read_text()
    assert doc["repairs"]["spans"][0]["action"] == "redecoded"
    vtt = tmp_path / "fixed.vtt"
    assert storage.get_file(new_key, vtt) and "Commissioner Hall" in vtt.read_text()


def test_audited_transcripts_are_skipped_until_forced_or_the_version_changes(
    tmp_path, city, monkeypatch
):
    storage, sk, state_dir, *_ = seed(tmp_path, city, looped_segments())
    audit(storage, state_dir, city, write=True)
    again = audit(storage, state_dir, city, write=True)
    assert (again.scanned, again.skipped_audited) == (0, 1)
    assert audit(storage, state_dir, city, write=True, force=True).scanned == 1
    monkeypatch.setattr(asr_repair, "REPAIR_VERSION", "2")
    assert audit(storage, state_dir, city, write=True).scanned == 1


def test_a_clean_transcript_is_recorded_without_any_write(tmp_path, city):
    storage, sk, state_dir, asr_key, _ = seed(tmp_path, city, clean_segments())
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.clean, summary.repaired) == (1, 0)
    assert fetch_remote_records(storage, sk)["u1"]["transcript"]["key"] == asr_key
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert entry["outcome"] == "clean" and entry["key"] == asr_key


def test_a_transcript_a_worker_replaced_meanwhile_is_left_alone(tmp_path, city, monkeypatch):
    storage, sk, state_dir, asr_key, _ = seed(tmp_path, city, looped_segments())
    monkeypatch.setattr(asr_audit, "_remote_transcript_key", lambda *a: "transcripts/other.vtt")
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.superseded, summary.repaired, summary.would_repair) == (1, 0, 0)
    assert fetch_remote_records(storage, sk)["u1"]["transcript"]["key"] == asr_key
    assert not any("-fix" in key for key, _ in storage.list_objects("transcripts/"))
    assert f"{sk}/u1" not in asr_audit.load_ledger(state_dir)["entries"]


def test_a_loop_the_sequential_decoder_finds_no_speech_in_is_dropped(tmp_path, city):
    storage, sk, state_dir, asr_key, _ = seed(tmp_path, city, looped_segments())
    summary = asr_audit.run_audit(
        storage,
        state_dir,
        [city],
        write=True,
        redecode_factory=lambda c, p: lambda a, b: [],
        log=lambda msg: None,
    )
    assert (summary.repaired, summary.unrepaired) == (1, 0)
    transcript = fetch_remote_records(storage, sk)["u1"]["transcript"]
    dest = tmp_path / "dropped.vtt"
    assert storage.get_file(transcript["key"], dest)
    assert "NEW SPEAKER" not in dest.read_text()
    assert "Ordinary sentence 5 here." in dest.read_text()  # the neighbours are untouched


def test_a_redecode_that_cannot_fix_it_leaves_the_transcript_and_says_so(tmp_path, city):
    storage, sk, state_dir, asr_key, _ = seed(tmp_path, city, looped_segments())

    def still_looping(c, source):
        def redecode(start, end):
            looped = "NEW SPEAKER 1 " * 12
            words = [
                SimpleNamespace(word=w, start=31 + i * 0.2, end=31.1 + i * 0.2, probability=0.9)
                for i, w in enumerate(looped.split())
            ]
            return [SimpleNamespace(start=31, end=39, text=looped, words=words)]

        return redecode

    summary = asr_audit.run_audit(
        storage,
        state_dir,
        [city],
        write=True,
        redecode_factory=still_looping,
        log=lambda msg: None,
    )
    assert (summary.unrepaired, summary.repaired) == (1, 0)
    assert fetch_remote_records(storage, sk)["u1"]["transcript"]["key"] == asr_key
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert entry["outcome"] == "unrepaired"
    assert entry["detail"]["loops"][0]["phrase"] == "new speaker 1"


def test_the_audit_decodes_from_the_hosted_url_not_a_download(tmp_path, city):
    storage, sk, state_dir, *_ = seed(tmp_path, city, looped_segments())
    seen = []

    def factory(c, source):
        seen.append(source)
        return fixed_redecode(c, source)

    asr_audit.run_audit(
        storage, state_dir, [city], write=True, redecode_factory=factory, log=lambda m: None
    )
    assert seen == ["https://cdn/audio/a.m4a"]


def test_audio_that_is_not_https_is_an_error_not_a_decode(tmp_path, city):
    storage, sk, state_dir, *_ = seed(tmp_path, city, looped_segments())
    records = load_records(state_dir, sk)
    records["u1"]["audio"]["url"] = "file:///etc/passwd"
    save_records(state_dir, sk, records)
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.errors, summary.repaired) == (1, 0)


def test_a_run_stops_starting_episodes_at_its_time_budget(tmp_path, city):
    storage, sk, state_dir, *_ = seed(tmp_path, city, clean_segments(), uid="u1")
    seed(tmp_path, city, clean_segments(), uid="u2", published=datetime(2026, 1, 1, tzinfo=UTC))
    ticks = iter([0.0, 1.0, 100.0, 200.0, 300.0])
    summary = asr_audit.run_audit(
        storage,
        state_dir,
        [city],
        write=True,
        time_budget_seconds=50.0,
        clock=lambda: next(ticks),
        redecode_factory=fixed_redecode,
        log=lambda m: None,
    )
    assert (summary.scanned, summary.out_of_time) == (1, True)
    assert audit(storage, state_dir, city, write=True).scanned == 1  # the other is picked up next


def test_an_unreadable_sidecar_is_terminal_needs_review_not_a_retried_error(tmp_path, city):
    storage, sk, state_dir, _, words_key = seed(tmp_path, city, clean_segments())
    (tmp_path / "bad.json").write_text("{not json")
    storage.put_file(words_key, tmp_path / "bad.json", "application/json")
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.needs_review, summary.errors) == (1, 0)
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert entry["outcome"] == "needs-review"
    assert entry["detail"]["reason"] == "word sidecar unreadable"
    assert audit(storage, state_dir, city, write=True).scanned == 0  # not retried every run


def test_a_missing_sidecar_is_a_retryable_error(tmp_path, city):
    storage, sk, state_dir, _, words_key = seed(tmp_path, city, clean_segments())
    (storage.root / words_key).unlink()
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.errors, summary.needs_review, summary.audited) == (1, 0, 0)
    assert audit(storage, state_dir, city, write=True).scanned == 1  # errors are retried


def test_max_episodes_bounds_the_run(tmp_path, city):
    storage, sk, state_dir, *_ = seed(tmp_path, city, clean_segments(), uid="u1")
    records = load_records(state_dir, sk)
    records["u2"] = {**records["u1"], "uid": "u2"}
    records["u2"]["transcript"] = {
        **records["u1"]["transcript"],
        "key": records["u1"]["transcript"]["key"].replace("u1-asr", "u2-asr"),
    }
    save_records(state_dir, sk, records)
    summary = audit(storage, state_dir, city, write=False, max_episodes=1)
    assert summary.scanned == 1


def _cli_args(tmp_path: Path, *, write: bool, report: Path | None = None):
    return argparse.Namespace(
        source_key=None,
        episode_uid=None,
        max_episodes=10,
        force=False,
        time_budget_minutes=0,
        write=write,
        report=str(report) if report else None,
        site_config="x",
        config_dir="x",
        output_dir=str(tmp_path / "docs"),
        base_url="",
    )


def _cli_env(monkeypatch, city, storage, state_dir):
    monkeypatch.setattr(cli, "load_site_config", lambda path: {})
    monkeypatch.setattr(cli, "load_city_configs", lambda config_dir, defaults: [city])
    monkeypatch.setattr("citypods.storage.make_storage", lambda *a, **k: storage)
    monkeypatch.setattr("citypods.state.resolve_state_dir", lambda *a, **k: state_dir)
    monkeypatch.setattr(asr_audit, "default_redecode_factory", lambda cache: fixed_redecode)


def test_cli_dry_run_uses_a_temporary_state_dir_and_writes_a_report(
    tmp_path, city, monkeypatch, capsys
):
    storage, sk, state_dir, *_ = seed(tmp_path, city, looped_segments())
    real_state = tmp_path / "real-state"
    _cli_env(monkeypatch, city, storage, real_state)
    report = tmp_path / "report.json"
    assert cli._compute_asr_audit(_cli_args(tmp_path, write=False, report=report)) == 0
    assert '"would_repair": 1' in capsys.readouterr().out
    assert json.loads(report.read_text())["episodes"][0]["outcome"] == "would-repair"
    assert not real_state.exists()  # nothing was pulled into the real state dir


def test_cli_write_repairs_and_publishes_the_ledger_for_the_next_run(
    tmp_path, city, monkeypatch, capsys
):
    from citypods.statesync import pull_state

    storage, sk, state_dir, *_ = seed(tmp_path, city, looped_segments())
    working = tmp_path / "working-state"
    _cli_env(monkeypatch, city, storage, working)
    assert cli._compute_asr_audit(_cli_args(tmp_path, write=True)) == 0
    assert '"repaired": 1' in capsys.readouterr().out
    # A later run starts from an empty directory and must see what this one recorded.
    fresh = tmp_path / "fresh-state"
    pull_state(storage, fresh)
    assert f"{sk}/u1" in asr_audit.load_ledger(fresh)["entries"]
    again = audit(storage, fresh, city, write=False)
    assert (again.scanned, again.skipped_audited) == (0, 1)


def test_a_skipped_window_is_reported_as_unrepaired_never_confirmed(tmp_path, city, monkeypatch):
    storage, sk, state_dir, *_ = seed(tmp_path, city, looped_segments())
    monkeypatch.setattr(asr_repair, "MAX_WINDOW_S", 10.0)
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.unrepaired, summary.confirmed) == (1, 0)
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert entry["outcome"] == "unrepaired"


def test_a_sidecar_that_is_not_in_served_time_is_not_re_decoded(tmp_path, city):
    storage, sk, state_dir, *_ = seed(tmp_path, city, looped_segments(), basis="source:s0")
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.needs_review, summary.repaired) == (1, 0)
    assert "not served" in summary.episodes[0]["reason"]


class CasLocalStorage(LocalStorage):
    """A LocalStorage that also has the R2-style CAS surface the work-lease ledger needs."""

    cas_capable = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cas = MemCAS()

    def get_bytes(self, key):
        return self.cas.get_bytes(key)

    def put_cas(self, key, data, content_type, **kwargs):
        return self.cas.put_cas(key, data, content_type, **kwargs)


def seed_cas(tmp_path: Path, city: City, segs: list[dict]):
    storage, sk, state_dir, asr_key, words_key = seed(tmp_path, city, segs)
    cas = CasLocalStorage(root=tmp_path / "docs" / "audio", url_prefix="https://cdn/audio")
    return cas, sk, state_dir, asr_key, words_key


def lease_state(storage, sk, uid="u1"):
    from citypods.ops import work_leases

    lease, _ = work_leases.read_lease(storage, sk, uid)
    return lease.state if lease else None


def test_the_audit_holds_the_episode_lease_while_it_repairs_and_settles_it_after(tmp_path, city):
    storage, sk, state_dir, *_ = seed_cas(tmp_path, city, looped_segments())
    seen = {}

    def factory(c, audio_path):
        seen["during"] = lease_state(storage, sk)
        return fixed_redecode(c, audio_path)

    summary = asr_audit.run_audit(
        storage,
        state_dir,
        [city],
        write=True,
        redecode_factory=factory,
        log=lambda msg: None,
    )
    assert summary.repaired == 1
    assert seen["during"] == "leased"
    assert lease_state(storage, sk) == "done"


def test_a_worker_that_holds_the_lease_makes_the_audit_stand_down(tmp_path, city):
    from citypods.ops import work_leases

    storage, sk, state_dir, asr_key, _ = seed_cas(tmp_path, city, looped_segments())
    assert work_leases.claim(storage, sk, "u1", owner="worker-1", ttl_seconds=3600)
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.superseded, summary.repaired) == (1, 0)
    assert "worker holds" in summary.episodes[0]["reason"]
    assert lease_state(storage, sk) == "leased"  # the worker's lease is untouched
    assert f"{sk}/u1" not in asr_audit.load_ledger(state_dir)["entries"]  # retried next run


def test_an_unreadable_lease_ledger_fails_closed(tmp_path, city, monkeypatch):
    from citypods.ops import work_leases

    storage, sk, state_dir, *_ = seed_cas(tmp_path, city, looped_segments())

    def broken(*args, **kwargs):
        raise RuntimeError("R2 unavailable")

    monkeypatch.setattr(work_leases, "read_lease", broken)
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.superseded, summary.repaired) == (1, 0)


def test_fragment_only_repairs_need_no_audio_and_no_model(tmp_path, city):
    segs = clean_segments()
    segs.append(seg(400.0, 403.0, "Doe jouw tijd.", p=0.4))
    segs.append(seg(700.0, 705.0, "Back to normal speech here."))
    storage, sk, state_dir, *_ = seed(tmp_path, city, segs)

    def forbidden(*args, **kwargs):
        raise AssertionError("no audio or model is needed to drop a fragment")

    summary = asr_audit.run_audit(
        storage,
        state_dir,
        [city],
        write=True,
        redecode_factory=forbidden,
        log=lambda msg: None,
    )
    assert summary.repaired == 1
    transcript = fetch_remote_records(storage, sk)["u1"]["transcript"]
    dest = tmp_path / "f.vtt"
    assert storage.get_file(transcript["key"], dest)
    assert "Doe jouw tijd" not in dest.read_text()


def test_errors_are_retried_last_and_do_not_count_as_audited(tmp_path, city):
    storage, sk, state_dir, _, words_key = seed(tmp_path, city, clean_segments(), uid="u1")
    seed(tmp_path, city, clean_segments(), uid="u2", published=datetime(2026, 1, 1, tzinfo=UTC))
    (storage.root / words_key).unlink()  # u1 (the newest) cannot be read
    first = audit(storage, state_dir, city, write=True)
    assert (first.errors, first.clean, first.audited) == (1, 1, 1)

    # An older transcript no one has looked at yet arrives in the queue.
    seed(tmp_path, city, clean_segments(), uid="u3", published=datetime(2025, 1, 1, tzinfo=UTC))
    second = audit(storage, state_dir, city, write=True, max_episodes=1)
    assert (second.scanned, second.clean, second.errors) == (1, 1, 0)  # u3 went ahead of u1
    assert f"{sk}/u3" in asr_audit.load_ledger(state_dir)["entries"]
    third = audit(storage, state_dir, city, write=True, max_episodes=1)
    assert (third.scanned, third.errors) == (1, 1)  # u1 is still retried once nothing else waits


def test_cli_exits_nonzero_after_writing_everything_when_an_episode_errors(
    tmp_path, city, monkeypatch, capsys
):
    storage, sk, state_dir, _, words_key = seed(tmp_path, city, clean_segments())
    (storage.root / words_key).unlink()
    _cli_env(monkeypatch, city, storage, tmp_path / "working-state")
    report = tmp_path / "r.json"
    assert cli._compute_asr_audit(_cli_args(tmp_path, write=True, report=report)) == 1
    out = capsys.readouterr().out
    assert "audited" in out and "remaining" in out
    assert json.loads(report.read_text())["errors"] == 1


def test_a_bounded_run_takes_the_newest_transcripts_across_all_sources(tmp_path, city):
    other = City(
        slug="z-tx",
        provider="swagit",
        source={"feed_url": "y"},
        podcast_title="Z",
        podcast_author="City of Z",
        podcast_email="",
        podcast_description="d",
    )
    storage, sk_a, state_dir, *_ = seed(
        tmp_path, city, clean_segments(), uid="old", published=datetime(2020, 1, 1, tzinfo=UTC)
    )
    _, sk_b, _, *_ = seed(
        tmp_path, other, clean_segments(), uid="new", published=datetime(2026, 6, 1, tzinfo=UTC)
    )
    push_state(storage, state_dir)
    summary = asr_audit.run_audit(
        storage,
        state_dir,
        [city, other],
        write=True,
        max_episodes=1,
        redecode_factory=fixed_redecode,
        log=lambda msg: None,
    )
    assert summary.scanned == 1
    ledger = asr_audit.load_ledger(state_dir)["entries"]
    assert list(ledger) == [f"{sk_b}/new"]


def test_a_repair_records_the_original_keys_and_counts_toward_coverage(tmp_path, city):
    storage, sk, state_dir, asr_key, words_key = seed(tmp_path, city, looped_segments())
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.eligible, summary.audited, summary.recorded) == (1, 1, 1)
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert entry["previous_key"] == asr_key and "-fix" in entry["key"]
    transcript = fetch_remote_records(storage, sk)["u1"]["transcript"]
    dest = tmp_path / "fixed.words.json"
    assert storage.get_file(transcript["words_key"], dest)
    assert json.loads(dest.read_text())["repairs"]["original"] == {
        "key": asr_key,
        "words_key": words_key,
    }


def test_later_runs_only_look_at_new_replaced_or_unaudited_transcripts(tmp_path, city, monkeypatch):
    storage, sk, state_dir, asr_key, _ = seed(tmp_path, city, clean_segments(), uid="u1")
    first = audit(storage, state_dir, city, write=True)
    assert (first.scanned, first.eligible, first.audited) == (1, 1, 1)

    steady = audit(storage, state_dir, city, write=True)  # nothing new: nothing to read
    assert (steady.scanned, steady.skipped_audited, steady.eligible, steady.audited) == (0, 1, 1, 1)

    # A new episode arrives: only it is audited.
    seed(tmp_path, city, clean_segments(), uid="u2", published=datetime(2026, 7, 1, tzinfo=UTC))
    records = load_records(state_dir, sk)
    assert set(records) == {"u1", "u2"}
    after_new = audit(storage, state_dir, city, write=True)
    assert (after_new.scanned, after_new.skipped_audited, after_new.audited) == (1, 1, 2)

    # A refresh replaces u1's transcript: the old mark no longer applies to the new key.
    records["u1"]["transcript"]["key"] = records["u1"]["transcript"]["key"].replace(
        "-asr-", "-asr-x"
    )
    save_records(state_dir, sk, records)
    replaced = audit(storage, state_dir, city, write=False)
    assert (replaced.scanned, replaced.skipped_audited) == (1, 1)

    # A version bump re-audits everything.
    monkeypatch.setattr(asr_repair, "REPAIR_VERSION", "2")
    bumped = audit(storage, state_dir, city, write=False)
    assert (bumped.scanned, bumped.skipped_audited, bumped.audited) == (2, 0, 0)


def test_stale_ledger_entries_are_pruned_on_a_full_run(tmp_path, city):
    storage, sk, state_dir, *_ = seed(tmp_path, city, clean_segments(), uid="u1")
    seed(tmp_path, city, clean_segments(), uid="u2", published=datetime(2026, 7, 1, tzinfo=UTC))
    audit(storage, state_dir, city, write=True)
    ledger = asr_audit.load_ledger(state_dir)
    ledger["entries"][f"{sk}/gone"] = {"key": "k", "v": "1", "outcome": "clean"}
    asr_audit.save_ledger(state_dir, ledger)
    records = load_records(state_dir, sk)
    del records["u2"]
    save_records(state_dir, sk, records)

    summary = audit(storage, state_dir, city, write=True)
    assert summary.pruned == 2
    assert list(asr_audit.load_ledger(state_dir)["entries"]) == [f"{sk}/u1"]

    scoped = audit(storage, state_dir, city, write=True, episode_uid="u1", force=True)
    assert scoped.pruned == 0  # a scoped run has not seen every key, so it prunes nothing


def test_a_repaired_transcript_is_still_current_for_the_work_queue(tmp_path, city):
    """Currency is the record's pipeline version and spec hash, not key equality, so a ``-fix`` key
    must not queue a re-transcription (or a refresh) of the episode it just repaired."""
    from citypods.ops import workqueue
    from citypods.stages import ASR_PIPELINE_VERSION

    storage, sk, state_dir, asr_key, _ = seed(tmp_path, city, looped_segments())
    before = [
        i
        for i in workqueue.build_manifest([(sk, city, load_records(state_dir, sk))], policy=None)
        if i.work_class == "transcript-asr"
    ]
    assert before and before[0].state == "done"
    audit(storage, state_dir, city, write=True)
    records = load_records(state_dir, sk)
    assert "-fix" in records["u1"]["transcript"]["key"]
    assert records["u1"]["transcript"]["pipeline_version"] == ASR_PIPELINE_VERSION
    after = [
        i
        for i in workqueue.build_manifest([(sk, city, records)], policy=None)
        if i.work_class == "transcript-asr"
    ]
    assert [(i.state, i.refresh) for i in after] == [("done", False)]


def test_progress_is_published_during_the_run_and_marks_survive_a_crash(tmp_path, city):
    storage, sk, state_dir, *_ = seed(tmp_path, city, clean_segments(), uid="u1")
    seed(tmp_path, city, clean_segments(), uid="u2", published=datetime(2026, 7, 1, tzinfo=UTC))
    calls = []
    asr_audit.run_audit(
        storage,
        state_dir,
        [city],
        write=True,
        redecode_factory=fixed_redecode,
        log=lambda msg: None,
        progress=lambda: calls.append(len(asr_audit.load_ledger(state_dir)["entries"])),
        progress_every=1,
    )
    assert calls == [1, 2]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda doc: doc.update(segments=None),
        lambda doc: doc["segments"].__setitem__(0, "not a segment"),
        lambda doc: doc["segments"][0].update(start="soon"),
        lambda doc: doc["segments"][0]["words"][0].pop("s"),
        lambda doc: doc["segments"][0]["words"].append("loose"),
    ],
)
def test_a_structurally_invalid_sidecar_is_terminal_needs_review(tmp_path, city, mutate):
    storage, sk, state_dir, _, words_key = seed(tmp_path, city, clean_segments())
    dest = tmp_path / "sidecar.json"
    assert storage.get_file(words_key, dest)
    doc = json.loads(dest.read_text())
    mutate(doc)
    dest.write_text(json.dumps(doc))
    storage.put_file(words_key, dest, "application/json")
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.needs_review, summary.errors, summary.repaired) == (1, 0, 0)
    assert (
        "malformed" in summary.episodes[0]["reason"]
        or "unreadable" in (summary.episodes[0]["reason"])
    )


def test_a_lease_that_lapsed_during_the_repair_stops_the_record_write(tmp_path, city, monkeypatch):
    storage, sk, state_dir, asr_key, _ = seed_cas(tmp_path, city, looped_segments())
    monkeypatch.setattr(asr_audit, "LEASE_TTL_SECONDS", -10.0)  # expires as soon as it is taken
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.superseded, summary.repaired) == (1, 0)
    assert fetch_remote_records(storage, sk)["u1"]["transcript"]["key"] == asr_key
    assert f"{sk}/u1" not in asr_audit.load_ledger(state_dir)["entries"]


def test_a_scoped_ledger_push_never_invents_a_catalog_manifest(tmp_path, city, monkeypatch, capsys):
    from citypods.statesync import MANIFEST_REL_PATH, STATE_PREFIX

    storage, sk, state_dir, *_ = seed(tmp_path, city, clean_segments())
    manifest = storage.root / f"{STATE_PREFIX}/{MANIFEST_REL_PATH}"
    manifest.unlink(missing_ok=True)  # the remote catalog manifest is absent
    _cli_env(monkeypatch, city, storage, tmp_path / "working-state")
    assert cli._compute_asr_audit(_cli_args(tmp_path, write=True)) == 0
    assert not manifest.exists()  # a ledger-only manifest would hide the rest of the state
    assert "retaining B2-list fallback" in capsys.readouterr().out


# ── Low-confidence (unintelligible audio) flag, GH#3215 ───────────────────────


def hum_segments():
    """A clean opening, then three minutes of low-confidence invented text."""
    segs = clean_segments()
    segs += [
        seg(60.0 + i * 10.0, 69.0 + i * 10.0, "and the city of the of and the city", p=0.3)
        for i in range(18)
    ]
    return segs


def test_a_low_confidence_stretch_is_flagged_without_changing_the_transcript(tmp_path, city):
    storage, sk, state_dir, asr_key, _ = seed(tmp_path, city, hum_segments())
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.clean, summary.low_confidence, summary.repaired) == (1, 1, 0)
    assert fetch_remote_records(storage, sk)["u1"]["transcript"]["key"] == asr_key
    reported = summary.episodes[0]
    assert reported["outcome"] == "clean"
    assert reported["low_confidence"]["spans"] == [
        {"start": 60, "end": 239, "words": 18 * 9, "mean_p": 0.3}
    ]
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert entry["outcome"] == "clean"
    assert entry["lc"]["v"] == asr_repair.LOW_CONFIDENCE_VERSION
    assert 170 <= entry["lc"]["flagged_seconds"] <= 180


def test_a_clean_unflagged_transcript_is_not_listed(tmp_path, city):
    storage, sk, state_dir, *_ = seed(tmp_path, city, clean_segments())
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.low_confidence, summary.episodes) == (0, [])
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert entry["lc"]["scored_words"] > 0 and "spans" not in entry["lc"]


def test_entries_audited_before_the_flag_are_rescored_without_a_re_decode(
    tmp_path, city, monkeypatch
):
    storage, sk, state_dir, asr_key, _ = seed(tmp_path, city, hum_segments())
    ledger = {
        "schema": asr_audit.LEDGER_SCHEMA,
        "entries": {
            f"{sk}/u1": {
                "key": asr_key,
                "v": asr_repair.REPAIR_VERSION,
                "at": "2026-12-01T00:00:00+00:00",
                "outcome": "confirmed",
            }
        },
    }
    asr_audit.save_ledger(state_dir, ledger)

    def forbidden(*args, **kwargs):
        raise AssertionError("rescoring must not plan or run a repair")

    monkeypatch.setattr(asr_repair, "plan_repair", forbidden)
    dry = audit(storage, state_dir, city, write=False)
    assert (dry.rescored, dry.low_confidence, dry.skipped_audited) == (1, 1, 0)
    assert "lc" not in asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]

    summary = audit(storage, state_dir, city, write=True)
    assert (summary.rescored, summary.low_confidence, summary.recorded) == (1, 1, 1)
    assert summary.audited == 1
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    # The repair fields are untouched; the entry only gains the flag.
    assert entry["outcome"] == "confirmed" and entry["at"] == "2026-12-01T00:00:00+00:00"
    assert entry["lc"]["spans"][0]["start"] == 60

    again = audit(storage, state_dir, city, write=True)
    assert (again.scanned, again.skipped_audited) == (0, 1)
    monkeypatch.setattr(asr_repair, "LOW_CONFIDENCE_VERSION", "99")
    assert audit(storage, state_dir, city, write=True).rescored == 1


def test_a_rescore_of_an_unreadable_sidecar_records_it_as_unscored(tmp_path, city):
    storage, sk, state_dir, asr_key, words_key = seed(tmp_path, city, clean_segments())
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    storage.put_file(words_key, bad, "application/json")
    asr_audit.save_ledger(
        state_dir,
        {
            "schema": asr_audit.LEDGER_SCHEMA,
            "entries": {
                f"{sk}/u1": {"key": asr_key, "v": asr_repair.REPAIR_VERSION, "outcome": "clean"}
            },
        },
    )
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.rescored, summary.needs_review, summary.errors) == (1, 0, 0)
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert entry["outcome"] == "clean"
    assert entry["lc"] == {
        "v": asr_repair.LOW_CONFIDENCE_VERSION,
        "scored_words": 0,
        "reason": "word sidecar unreadable",
    }
    assert audit(storage, state_dir, city, write=True).skipped_audited == 1


def test_a_full_audit_of_an_unreadable_sidecar_is_not_read_again_for_the_flag(tmp_path, city):
    storage, sk, state_dir, asr_key, words_key = seed(tmp_path, city, clean_segments())
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    storage.put_file(words_key, bad, "application/json")
    assert audit(storage, state_dir, city, write=True).needs_review == 1
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert entry["lc"]["scored_words"] == 0
    assert audit(storage, state_dir, city, write=True).skipped_audited == 1


def test_a_repair_is_scored_on_its_repaired_text(tmp_path, city):
    segs = looped_segments()
    for s in segs[6]["words"]:
        s["p"] = 0.1  # the looped phrase itself is low-confidence
    segs += [seg(80.0 + i * 10.0, 89.0 + i * 10.0, "fine words " * 5) for i in range(4)]
    storage, sk, state_dir, *_ = seed(tmp_path, city, segs)
    summary = audit(storage, state_dir, city, write=True)
    assert summary.repaired == 1 and summary.low_confidence == 0
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert entry["lc"]["scored_words"] > 0 and "spans" not in entry["lc"]
    assert audit(storage, state_dir, city, write=True).skipped_audited == 1


def test_a_failed_rescore_keeps_the_repair_entry_and_retries_only_the_score(
    tmp_path, city, monkeypatch
):
    storage, sk, state_dir, asr_key, words_key = seed(tmp_path, city, clean_segments())
    original = {
        "key": asr_key,
        "v": asr_repair.REPAIR_VERSION,
        "outcome": "unrepaired",
        "detail": {"reason": "still-looping"},
    }
    asr_audit.save_ledger(
        state_dir, {"schema": asr_audit.LEDGER_SCHEMA, "entries": {f"{sk}/u1": dict(original)}}
    )
    real_read = asr_audit._read_bytes
    monkeypatch.setattr(asr_audit, "_read_bytes", lambda storage, key: None)
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.errors, summary.recorded) == (1, 0)
    kept = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert kept == {**original, "lc_error": "word sidecar missing"}

    monkeypatch.setattr(asr_audit, "_read_bytes", real_read)

    def forbidden(*args, **kwargs):
        raise AssertionError("the retry must be a rescore, not a full audit")

    monkeypatch.setattr(asr_repair, "plan_repair", forbidden)
    retry = audit(storage, state_dir, city, write=True)
    assert (retry.rescored, retry.errors) == (1, 0)
    entry = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]
    assert entry["outcome"] == "unrepaired" and entry["lc"]["scored_words"] > 0
    assert "lc_error" not in entry


def test_a_failing_rescore_goes_behind_transcripts_not_yet_audited(tmp_path, city, monkeypatch):
    storage, sk, state_dir, asr_key, _ = seed(
        tmp_path, city, clean_segments(), uid="new", published=datetime(2026, 6, 1, tzinfo=UTC)
    )
    seed(tmp_path, city, clean_segments(), uid="old", published=datetime(2026, 1, 1, tzinfo=UTC))
    entry = {"key": asr_key, "v": asr_repair.REPAIR_VERSION, "outcome": "clean"}
    entry["lc_error"] = "word sidecar missing"
    asr_audit.save_ledger(
        state_dir, {"schema": asr_audit.LEDGER_SCHEMA, "entries": {f"{sk}/new": entry}}
    )
    summary = audit(storage, state_dir, city, write=True, max_episodes=1)
    # The older, never-audited transcript runs first, although "new" is newer.
    assert (summary.clean, summary.rescored) == (1, 0)
    assert asr_audit.load_ledger(state_dir)["entries"][f"{sk}/old"]["outcome"] == "clean"


def test_a_sidecar_not_in_served_time_is_left_unscored(tmp_path, city):
    storage, sk, state_dir, *_ = seed(tmp_path, city, hum_segments(), basis="source:s0")
    summary = audit(storage, state_dir, city, write=True)
    assert (summary.needs_review, summary.low_confidence) == (1, 0)
    lc = asr_audit.load_ledger(state_dir)["entries"][f"{sk}/u1"]["lc"]
    assert lc["scored_words"] == 0 and "not served" in lc["reason"] and "spans" not in lc
