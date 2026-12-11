"""Tests for build status formatting in citypods/cli.py."""

from __future__ import annotations

from types import SimpleNamespace

from citypods import cli
from citypods.run import CityResult


def test_run_build_handles_held_status(monkeypatch, capsys, tmp_path) -> None:
    monkeypatch.setattr(cli, "install_signal_handlers", lambda: None)
    monkeypatch.setattr(
        cli,
        "build",
        lambda **_kw: [
            CityResult("a-city", "built", episode_count=3),
            CityResult("b-city", "held", detail="held by selection"),
            CityResult("c-city", "skipped"),
        ],
    )
    args = SimpleNamespace(
        site_config="config/site_config.yml",
        config_dir="config",
        output_dir=str(tmp_path),
        base_url="https://x",
        city=None,
        chapters_cap=None,
        no_refresh=True,
        skip_search=True,
        search_context_output=None,
    )
    rc = cli._run_build(args, phase="render", dry_run=False)
    assert rc == 0
    out = capsys.readouterr().out
    assert "b-city — held by selection" in out
    assert "1 built, 1 skipped, 1 held, 0 errors" in out
