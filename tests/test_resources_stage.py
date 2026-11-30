"""review/64 PR 4: shadow ResourcesStage, records block, default-off wiring. Offline."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from citypods import records
from citypods.models import Episode
from citypods.resource_verify import FetchResponse
from citypods.stages import ResourcesStage, StageContext, resources_stages, stage_output_pointer

VTT = (
    "WEBVTT\n\n00:00:01.000 --> 00:00:05.000\nunder Tax Code Section 11.18 the exemption\n\n"
    "00:00:06.000 --> 00:00:09.000\nand Government Code Section 551.071 closed session\n"
)


class Storage:
    def __init__(self):
        self.objects: dict[str, bytes] = {"transcripts/t.vtt": VTT.encode()}
        self.puts: list[str] = []

    def exists(self, key):
        return key in self.objects

    def get_file(self, key, local_path):
        Path(local_path).write_bytes(self.objects[key])
        return True

    def put_file(self, key, local_path, content_type):
        self.puts.append(key)
        self.objects[key] = Path(local_path).read_bytes()
        return f"https://b2.example/{key}"


def ep(**kw):
    values = dict(
        guid="g", uid="u1", title="Council", published=datetime(2026, 11, 1, tzinfo=UTC),
        video_url="https://v.example/m.mp4", transcript_key="transcripts/t.vtt",
        transcript_format="vtt",
    )  # fmt: skip
    values.update(kw)
    return Episode(**values)


def city():
    from tests.test_stages import _city

    c = _city()
    c.extra["meeting_family"] = "council"
    return c


def ctx(storage, fetch=None, **cfg):
    config = {"enabled": True, "rollout_meeting_families": ["council"], **cfg}
    return StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False,
        resource_links_config=config, resource_fetcher=fetch,
    )  # fmt: skip


def ok_fetch(url):
    return FetchResponse(200, "text/html", b"<p>Sec. 11.18 Exemptions</p>")


def run(stage_ctx, episode):
    import citypods.security as sec

    # offline DNS: every host resolves to a public address
    orig = sec._default_resolver
    sec._default_resolver = lambda host: ["93.184.216.34"]
    try:
        return ResourcesStage().process(None, city(), [episode], stage_ctx)
    finally:
        sec._default_resolver = orig


def test_disabled_by_default_does_nothing():
    st = Storage()
    e = ep()
    stats = ResourcesStage().process(
        None, city(), [e], StageContext(storage=st, ffmpeg=None, max_kbps=96, dry_run=False)
    )
    assert (stats.ran, stats.reused) == (0, 0) and not e.resource_links_verified
    assert st.puts == [] and e.resources_recipe_hash is None


def test_shadow_run_writes_ledger_and_rows_and_denylists_551():
    st, e = Storage(), ep()
    stats = run(ctx(st, ok_fetch), e)
    assert stats.ran == 1
    assert [r["label"] for r in e.resource_links_verified] == ["Texas Tax Code § 11.18"]
    assert e.resource_links_verified[0]["url"].startswith("https://statutes.capitol.texas.gov/")
    ledger = json.loads(st.objects[e.resources_sidecar_key])
    assert {r["reject_reason"] for r in ledger["rows"]} == {None, "unresolved"}
    assert e.links == {} or "resources" not in e.links  # never mixed into ep.links


def test_idempotent_by_recipe_hash():
    st, e = Storage(), ep()
    run(ctx(st, ok_fetch), e)
    stats = run(ctx(st, ok_fetch), e)
    assert stats.reused == 1 and len(st.puts) == 1


def test_soft_404_not_admitted_but_ledgered():
    st, e = Storage(), ep()
    run(ctx(st, lambda u: FetchResponse(200, "text/html", b"not found")), e)
    assert e.resource_links_verified == []
    assert any(
        r.get("reject_reason") == "soft_404_missing_identifier"
        for r in json.loads(st.objects[e.resources_sidecar_key])["rows"]
    )


def test_network_error_deferred_and_retried():
    from citypods.resource_verify import FetchError

    def boom(url):
        raise FetchError("timeout")

    st, e = Storage(), ep()
    stats = run(ctx(st, boom), e)
    assert e.resources_recipe_hash is None and st.puts == [] and stats.ran == 0


def test_stop_defers_before_network():
    st, e = Storage(), ep()
    c = ctx(st, ok_fetch)
    c.stop = lambda: True
    stats = run(c, e)
    assert e.resources_recipe_hash is None and st.puts == []
    assert stats.ran == 0


def test_family_outside_rollout_held():
    st, e = Storage(), ep()
    stats = run(ctx(st, ok_fetch, rollout_meeting_families=["planning_and_zoning"]), e)
    assert stats.ran == 0 and st.puts == []


def test_record_roundtrip_and_empty_is_byte_identical():
    plain = records.episode_to_record(ep())
    assert "resources" not in plain
    e = ep(
        resource_links_verified=[{"label": "L", "url": "https://x.example/", "status": "ok"}],
        resources_recipe_hash="abc", resources_sidecar_key="resources/abc.json",
    )  # fmt: skip
    rec = records.episode_to_record(e)
    assert rec["resources"]["sidecar_key"] == "resources/abc.json"
    back = records.record_to_episode(json.loads(json.dumps(rec)))
    assert back.resource_links_verified == e.resource_links_verified
    assert back.resources_recipe_hash == "abc"


def test_sidecar_is_in_gc_live_set(tmp_path):
    e = ep(
        resources_recipe_hash="abc",
        resources_sidecar_key="resources/abc.json",
        resource_links_verified=[{"label": "L", "url": "https://x.example/", "status": "ok"}],
    )
    src = tmp_path / "sources" / "s"
    src.mkdir(parents=True)
    (src / "episodes.json").write_text(
        json.dumps({"episodes": {"u1": records.episode_to_record(e)}})
    )
    assert "resources/abc.json" in records.referenced_audio_keys(tmp_path)


def test_stage_registration_and_lane_ownership():
    from citypods.stages import LANE_STAGES

    assert [s.name for s in resources_stages()] == ["resources"]
    assert "resources" in LANE_STAGES["moments"]
    assert "resources" in records.ARTIFACT_BLOCKS
    assert stage_output_pointer("resources", ep(resources_recipe_hash="h")) == "h"


def test_run_does_not_register_stage_when_flag_off():
    import inspect

    from citypods import run

    src = inspect.getsource(run)
    assert "if resource_links_enabled(site_config)" in src


def test_render_path_imports_without_pydantic():
    """The render-only CI env has no pydantic: run/cli/resource_verify must import without it."""
    import subprocess
    import sys

    code = (
        "import sys, importlib.abc\n"
        "class B(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, name, path, target=None):\n"
        "        if name.split('.')[0] == 'pydantic':\n"
        "            raise ModuleNotFoundError(name)\n"
        "sys.meta_path.insert(0, B())\n"
        "import citypods.cli, citypods.site, citypods.feeds, citypods.resource_verify\n"
    )
    root = Path(__file__).resolve().parent.parent
    done = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_dirty_check_tracks_transcript_and_deferral():
    """review/64 CodeRabbit: existing meetings must be selected, retried and re-run on change."""
    from citypods.stages import _mark_stage_complete, stage_input_fingerprint, stage_is_dirty

    stage, c = ResourcesStage(), city()
    e = ep()
    assert stage_is_dirty(stage, e, c)  # no marker, no recipe ⇒ selected
    e.resources_recipe_hash = "h1"
    _mark_stage_complete(
        stage, [e], c, __import__("citypods.stages").stages.StageStats("resources")
    )
    assert not stage_is_dirty(stage, e, c)  # processed ⇒ clean
    e.transcript_key = "transcripts/other.vtt"  # input changed ⇒ dirty again
    assert stage_is_dirty(stage, e, c)
    assert stage_input_fingerprint(stage, ep(), c) != stage_input_fingerprint(
        stage, ep(transcript_key="x"), c
    )
    # a blocked (no transcript) episode marked complete-empty is revisited once a transcript lands
    blocked = ep(transcript_key=None)
    _mark_stage_complete(
        stage, [blocked], c, __import__("citypods.stages").stages.StageStats("resources")
    )
    assert not stage_is_dirty(stage, blocked, c)
    blocked.transcript_key = "transcripts/t.vtt"
    assert stage_is_dirty(stage, blocked, c)
