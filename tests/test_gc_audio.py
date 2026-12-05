"""Unit + integration coverage for the orphan-GC report (scripts/gc_audio.py, GH#421 follow-up)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from citypods.records import save_records
from citypods.storage.local import LocalStorage
from scripts import gc_audio
from tests.conftest import write_local_backend_site_config


def test_attribute_maps_audio_and_transcript_keys_to_city():
    mapping = {"abc123": "denton-county-tx"}
    assert gc_audio.attribute("granicus/abc123/uid1-spec.m4a", mapping) == "denton-county-tx"
    assert (
        gc_audio.attribute("granicus/abc123/uid1-spec-ch0123456789abcdef.mp3", mapping)
        == "denton-county-tx"
    )
    assert gc_audio.attribute("transcripts/abc123/uid1-spec.vtt", mapping) == "denton-county-tx"
    # A source_key with no configured city, and non-source-scoped keys.
    assert gc_audio.attribute("granicus/zzz999/uid1-spec.m4a", mapping) == "(unconfigured)"
    assert gc_audio.attribute("clips/uid1.m4a", mapping) == "(other)"
    assert gc_audio.attribute("state/sources/x.json", mapping) == "(other)"


def test_is_managed_artifact_allow_lists_audio_and_transcripts():
    # Audio: new source-key scheme and the legacy slug-keyed scheme are both ``.m4a``.
    assert gc_audio.is_managed_artifact("swagit/0134e94361a5/uid-spec.m4a")
    assert gc_audio.is_managed_artifact("swagit/0134e94361a5/uid-spec-ch0123456789abcdef.mp3")
    assert gc_audio.is_managed_artifact("dallas-tx-city-council/1df6c281284b3ac7.m4a")
    assert gc_audio.is_managed_artifact("dallas-tx-city-council/1df6c281284b3ac7-chabcdef.mp3")
    # Transcripts (incl. the ASR word JSON) all live under ``transcripts/``.
    assert gc_audio.is_managed_artifact("transcripts/abc123/uid-spec.vtt")
    assert gc_audio.is_managed_artifact("transcripts/abc123/uid-asr-r.words.json")


def test_is_managed_artifact_protects_infrastructure():
    # The ASR-weight mirror must never be a deletion candidate (would break transcription).
    assert not gc_audio.is_managed_artifact("models/faster-whisper-large-v3-turbo/model.bin")
    assert not gc_audio.is_managed_artifact("models/faster-whisper-large-v3-turbo/config.json")
    # Durable state snapshot, soundbite clips (own policy), and any other non-artifact infra.
    assert not gc_audio.is_managed_artifact("state/sources/x/episodes.json")
    assert not gc_audio.is_managed_artifact("state/archive/reference.mp3")
    assert not gc_audio.is_managed_artifact("models/test/sample.mp3")
    assert not gc_audio.is_managed_artifact("clips/uid1.m4a")
    assert not gc_audio.is_managed_artifact("clips/uid1.mp3")
    assert not gc_audio.is_managed_artifact("backups/2026-05-30.tar")
    assert not gc_audio.is_managed_artifact("backups/2026-05-30.mp3")


def test_summarize_groups_by_city_with_totals():
    orphans = [
        gc_audio.Orphan("granicus/a/u1-s.m4a", 100, "fort-worth-tx", None),
        gc_audio.Orphan("granicus/a/u2-s.m4a", 200, "fort-worth-tx", None),
        gc_audio.Orphan("transcripts/b/u3-s.vtt", 50, "denton-county-tx", None),
    ]
    summary = gc_audio.summarize(orphans)
    assert summary["total_files"] == 3
    assert summary["total_bytes"] == 350
    assert summary["by_city"]["fort-worth-tx"] == {"files": 2, "bytes": 300}
    assert summary["by_city"]["denton-county-tx"] == {"files": 1, "bytes": 50}


def test_transcript_uid_for_key_resolves_only_lane_artifacts_the_records_know():
    uids = {"abc123", "def456"}
    assert gc_audio.transcript_uid_for_key("abc123-asr-deadbeef.vtt", uids) == "abc123"
    assert gc_audio.transcript_uid_for_key("abc123-asr-deadbeef.words.json", uids) == "abc123"
    assert gc_audio.transcript_uid_for_key("def456-provider-align-spec.vtt", uids) == "def456"
    # A provider content hash is not a lane artifact, and an unknown prefix is not a uid.
    assert gc_audio.transcript_uid_for_key("abc123-provider-deadbeef.vtt", uids) is None
    assert gc_audio.transcript_uid_for_key("zzz999-asr-deadbeef.vtt", uids) is None
    # A uid that itself contains the infix still resolves: the records decide the split point.
    assert gc_audio.transcript_uid_for_key("abc-asr-asr-deadbeef.vtt", {"abc-asr"}) == "abc-asr"


def test_deleting_a_transcript_reopens_the_items_done_work_lease(tmp_path):
    """A ``done`` lease is only ever inferred from an existing artifact, so reaping that artifact
    must reopen the lease — otherwise the ledger keeps refusing work whose output is gone."""
    from citypods.ops import work_leases as wl
    from tests._cas_fake import MemCAS

    state = tmp_path / "state"
    save_records(state, "src", {"u1": {"uid": "u1"}, "u2": {"uid": "u2"}})
    storage = MemCAS()
    now = datetime.now(UTC)
    for uid in ("u1", "u2"):
        wl.claim(storage, "src", uid, owner="w", ttl_seconds=60, pipeline_version="v3", now=now)
        wl.release(storage, "src", uid, owner="w", state="done", now=now)

    summary = gc_audio.reopen_leases_for_deleted_transcripts(
        storage,
        state,
        [
            "transcripts/src/u1-asr-deadbeef.vtt",
            # provider content hash: not a leased lane artifact
            "transcripts/src/u2-provider-deadbeef.vtt",
            # audio keys are re-transcribable but carry no artifact-inferred lease verdict
            "granicus/src/u2-spec.m4a",
        ],
    )

    assert summary == {"checked": 1, "requeued": 1}
    assert wl.read_lease(storage, "src", "u1")[0].state == "queued"
    assert wl.read_lease(storage, "src", "u2")[0].state == "done"


def test_human_bytes():
    assert gc_audio.human_bytes(512) == "512 B"
    assert gc_audio.human_bytes(1536) == "1.5 KB"
    assert gc_audio.human_bytes(5 * 1024 * 1024) == "5.0 MB"


def test_render_issue_body_has_per_city_table_and_total():
    summary = gc_audio.summarize(
        [
            gc_audio.Orphan("granicus/a/u1-s.m4a", 1024 * 1024, "fort-worth-tx", None),
            gc_audio.Orphan("transcripts/b/u2-s.vtt", 0, "(unconfigured)", None),
        ]
    )
    body = gc_audio.render_issue_body(summary, applied=False)
    assert "| City | Files | Size |" in body
    assert "| fort-worth-tx | 1 | 1.0 MB |" in body
    assert "| **Total** | **2** |" in body
    assert "dry-run" in body
    assert "apply = true" in body


def test_negative_min_age_days_rejected():
    import pytest

    with pytest.raises(SystemExit):
        gc_audio.main(["--min-age-days", "-1"])


def test_local_iter_objects_returns_size(tmp_path):
    from datetime import UTC, datetime

    store = LocalStorage(root=tmp_path / "bucket", url_prefix="https://cdn")
    (tmp_path / "bucket" / "p").mkdir(parents=True)
    path = tmp_path / "bucket" / "p" / "a.m4a"
    path.write_bytes(b"hello")
    # CR2-TS-05: verify last_modified independently against the file's own stat instead of
    # asserting the row equals itself (rows[0][1] was both the actual and "expected" value).
    expected_mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    rows = list(store.iter_objects())
    assert rows == [("p/a.m4a", expected_mtime, 5)]


def test_gc_out_report_written_on_dry_run(tmp_path):
    out = tmp_path / "docs"
    audio = out / "audio" / "p"
    audio.mkdir(parents=True)
    (audio / "kept.m4a").write_bytes(b"1")
    (audio / "orphan.m4a").write_bytes(b"22")

    state = tmp_path / "state"
    save_records(state, "src", {"u1": {"audio": {"key": "p/kept.m4a", "url": "x"}}})
    write_local_backend_site_config(tmp_path, state)
    report = tmp_path / "gc-out"
    argv = [
        "--site-config",
        str(tmp_path / "site.yml"),
        "--output-dir",
        str(out),
        "--min-age-days",
        "0",
        "--out",
        str(report),
    ]
    assert gc_audio.main(argv) == 0
    # Dry-run: orphan survives, but the report lists it.
    assert (audio / "orphan.m4a").exists()
    assert (report / "has_orphans").read_text() == "true"
    summary = json.loads((report / "summary.json").read_text())
    assert summary["total_files"] == 1
    assert summary["total_bytes"] == 2
    tsv = (report / "orphans.tsv").read_text()
    assert "p/orphan.m4a" in tsv
    assert "p/kept.m4a" not in tsv  # referenced, not an orphan
    assert "| **Total** | **1** |" in (report / "issue-body.md").read_text()


def test_apply_reaps_orphan_audio_but_never_infrastructure(tmp_path):
    """An --apply sweep must delete an unreferenced ``.m4a`` yet leave the ASR model mirror and
    the durable state snapshot untouched, even with ``--min-age-days 0``."""
    out = tmp_path / "docs"
    root = out / "audio"
    (root / "p").mkdir(parents=True)
    (root / "p" / "kept.m4a").write_bytes(b"1")
    (root / "p" / "orphan.m4a").write_bytes(b"22")
    # Non-artifact infrastructure that a whole-bucket sweep would otherwise see.
    model = root / "models" / "faster-whisper-large-v3-turbo"
    model.mkdir(parents=True)
    (model / "model.bin").write_bytes(b"weights")
    (model / "config.json").write_bytes(b"{}")
    snapshot = root / "state" / "sources" / "x"
    snapshot.mkdir(parents=True)
    (snapshot / "episodes.json").write_bytes(b"{}")

    state = tmp_path / "state"
    save_records(state, "src", {"u1": {"audio": {"key": "p/kept.m4a", "url": "x"}}})
    write_local_backend_site_config(tmp_path, state)
    argv = [
        "--site-config",
        str(tmp_path / "site.yml"),
        "--output-dir",
        str(out),
        "--min-age-days",
        "0",
        "--apply",
    ]
    assert gc_audio.main(argv) == 0
    # The orphan audio is gone; the referenced audio and ALL infrastructure survive.
    assert not (root / "p" / "orphan.m4a").exists()
    assert (root / "p" / "kept.m4a").exists()
    assert (model / "model.bin").exists()
    assert (model / "config.json").exists()
    assert (snapshot / "episodes.json").exists()


def test_apply_reaps_orphan_mp3_and_keeps_referenced_embedded_mp3(tmp_path):
    out = tmp_path / "docs"
    root = out / "audio"
    (root / "p").mkdir(parents=True)
    (root / "clips").mkdir(parents=True)
    (root / "p" / "kept.m4a").write_bytes(b"1")
    (root / "p" / "kept-ch1111.mp3").write_bytes(b"mp3-kept")
    (root / "p" / "kept-ch0000.mp3").write_bytes(b"mp3-orphan")
    (root / "clips" / "c1.mp3").write_bytes(b"clip")

    state = tmp_path / "state"
    save_records(
        state,
        "src",
        {
            "u1": {
                "audio": {
                    "key": "p/kept.m4a",
                    "url": "x",
                    "embedded": {"key": "p/kept-ch1111.mp3", "url": "y"},
                }
            }
        },
    )
    write_local_backend_site_config(tmp_path, state)
    argv = [
        "--site-config",
        str(tmp_path / "site.yml"),
        "--output-dir",
        str(out),
        "--min-age-days",
        "0",
        "--apply",
    ]
    assert gc_audio.main(argv) == 0
    assert (root / "p" / "kept.m4a").exists()
    assert (root / "p" / "kept-ch1111.mp3").exists()
    assert not (root / "p" / "kept-ch0000.mp3").exists()
    assert (root / "clips" / "c1.mp3").exists()
