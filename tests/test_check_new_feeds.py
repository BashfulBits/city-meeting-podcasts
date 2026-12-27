"""Tests for the pull-request check on newly added feeds (scripts/check_new_feeds.py)."""

from __future__ import annotations

from citypods.audit import Finding
from citypods.config import load_city_configs, load_site_config
from scripts import check_new_feeds as subject


def _cities():
    site = load_site_config("config/site_config.yml")
    return load_city_configs("config", site.get("defaults", {}))


def test_added_slugs_reads_only_feed_and_city_configs():
    feeds, entities = subject.added_slugs(
        [
            "config/feeds/x-tx-council.yml",
            "config/feeds/_template.yml",
            "config/cities/x-tx.yml",
            "config/site_config.yml",
            "docs/x.yml",
        ]
    )
    assert feeds == {"x-tx-council"}
    assert entities == {"x-tx"}


def test_scope_takes_every_feed_of_an_affected_city():
    cities = _cities()
    scope = subject.cities_in_scope(cities, {"san-antonio-tx-city-council"}, set())
    assert {c.city_entity for c in scope} == {"san-antonio-tx"}
    assert len(scope) > 1


def test_stale_and_drift_block_only_new_feeds():
    scope = subject.cities_in_scope(_cities(), set(), {"san-antonio-tx"})
    old, new = scope[0].slug, scope[1].slug
    findings = [
        Finding(old, "stale", "warn", "old"),
        Finding(new, "stale", "warn", "new"),
        Finding(new, "drift", "error", "new"),
        Finding(new, "view-cap", "warn", "not gated"),
        Finding(new, "unreachable", "error", "down"),
    ]
    blocking, inconclusive = subject.split_findings(findings, scope, {new})
    assert [(f.slug, f.check) for f in blocking] == [(new, "stale"), (new, "drift")]
    assert [f.check for f in inconclusive] == ["unreachable"]


def test_unexpected_body_blocks_only_a_source_that_is_entirely_new():
    scope = subject.cities_in_scope(_cities(), set(), {"san-antonio-tx"})
    everything = {c.slug for c in scope}
    finding = [Finding(scope[0].slug, "unexpected-body", "warn", "x")]
    assert subject.split_findings(finding, scope, everything)[0] == finding
    one_new = {scope[0].slug}
    assert subject.split_findings(finding, scope, one_new)[0] == []


def test_no_added_feeds_is_a_pass_without_fetching(monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise AssertionError("must not fetch")

    monkeypatch.setattr(subject, "audit_all", fail)
    assert subject.main([]) == 0
    assert "No new feeds" in capsys.readouterr().out
