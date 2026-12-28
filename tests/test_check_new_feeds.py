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


def test_a_new_selector_that_matches_nothing_blocks(monkeypatch, tmp_path):
    """The real audit, offline: recent meetings exist, but no feed's body claims them."""
    from datetime import UTC, datetime

    from citypods import providers
    from citypods.models import Episode

    class Listing:
        def fetch_episodes(self, source):
            return [
                Episode(
                    guid="1",
                    title="City Council",
                    published=datetime.now(UTC),
                    video_url="https://example.com/1.mp4",
                    body="City Council",
                )
            ]

    monkeypatch.setattr(providers, "get_provider", lambda name: Listing())
    site = load_site_config("config/site_config.yml")
    cities = load_city_configs("config", site.get("defaults", {}))
    slug = "san-antonio-tx-board-of-adjustment"
    feed = next(c for c in cities if c.slug == slug)
    findings = subject.audit_all([feed], site_config=site, output_dir=tmp_path / "docs")
    blocking, _ = subject.split_findings(findings, [feed], {slug})
    assert "drift" in {f.check for f in blocking}


def _recording(day, guid=None):
    from datetime import UTC, datetime

    from citypods.models import Episode

    return Episode(
        guid=guid or str(day),
        title="City Council",
        published=datetime(2020, 1, day, tzinfo=UTC),
        video_url=f"https://example.com/{day}.mp4",
        body="City Council",
    )


class _Resolver:
    def resolve_media_url(self, episode, source):
        return episode.video_url


def _council():
    feed = next(c for c in _cities() if c.slug == "san-antonio-tx-city-council")
    return feed


def _probe(answers, episodes, monkeypatch):
    monkeypatch.setattr(subject, "filter_by_body", lambda eps, body, inclusions: eps)
    return subject.probe_feed_media(_council(), _Resolver(), episodes, answers, {})


def test_sample_keeps_the_oldest_and_newest():
    episodes = [_recording(d) for d in range(28, 0, -1)]
    days = [e.published.day for e in subject.spread_sample(episodes)]
    assert days[0] == 1 and days[-1] == 28 and len(days) == 5


def test_two_missing_recordings_block(monkeypatch):
    """San Antonio's migrated 2013-2017 files 404ed only in the older part of the listing."""
    found = _probe(
        lambda url: "gone" if url.endswith(("/1.mp4", "/2.mp4")) else "ok",
        [_recording(d) for d in (1, 2, 3, 4, 5)],
        monkeypatch,
    )
    assert [(f.check, f.severity) for f in found] == [("unfetchable-media", "error")]
    assert "2 of 5" in found[0].message


def test_one_missing_recording_only_warns(monkeypatch):
    found = _probe(
        lambda url: "gone" if url.endswith("/1.mp4") else "ok",
        [_recording(d) for d in (1, 2, 3)],
        monkeypatch,
    )
    assert [f.severity for f in found] == ["warn"]


def test_a_refused_probe_never_blocks(monkeypatch):
    found = _probe(lambda url: "unknown", [_recording(d) for d in (1, 2)], monkeypatch)
    assert [f.severity for f in found] == ["warn"]
    assert "could not be checked" in found[0].message


def test_a_spent_probe_budget_is_reported_not_passed(monkeypatch):
    monkeypatch.setattr(subject, "_MAX_PROBES", 1)
    found = _probe(lambda url: "ok", [_recording(d) for d in (1, 2)], monkeypatch)
    assert "1 of 2 sampled recordings could not be checked" in found[0].message


def test_one_guid_at_two_publishers_is_probed_twice(monkeypatch):
    monkeypatch.setattr(subject, "filter_by_body", lambda eps, body, inclusions: eps)
    cities = {c.slug: c for c in _cities()}
    seen: dict = {}
    probed: list[str] = []
    for slug in ("san-antonio-tx-city-council", "pflugerville-tx"):
        subject.probe_feed_media(
            cities[slug],
            _Resolver(),
            [_recording(1, guid="123")],
            lambda url: probed.append(url) or "ok",
            seen,
        )
    assert len(probed) == 2
