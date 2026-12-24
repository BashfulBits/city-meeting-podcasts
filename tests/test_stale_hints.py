"""Stale-feed hints (GH#2982): a renamed provider body must be linked to the stale feed."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from citypods.audit import (
    _unexpected_body_finding,
    check_staleness,
    collect_unexpected_bodies,
    drop_decided_rows,
)
from citypods.audit_remedy import _compact_evidence, gather_unexpected_body_evidence
from citypods.models import City, Episode, FeedLifecycle
from citypods.remedy_dispositions import DispositionIndex, RecordedDisposition
from citypods.stale_hints import collect_stale_hints, stale_feed_notes, staleness_metrics

NOW = datetime(2026, 12, 13, tzinfo=UTC)
OLD = "Legislative and Intergovernmental Affairs Committee"
NEW = "Legislative and Intergovernmental Affairs"


def _city(slug, body, *, lifecycle=None, **source):
    return City(
        slug=slug,
        provider="granicus",
        source={"feed_url": "u", "body": body, **source},
        podcast_title=f"Fort Worth: {body}",
        podcast_author="a",
        podcast_email="",
        podcast_description="d",
        lifecycle=lifecycle or FeedLifecycle(),
    )


def _ep(guid, days_ago, body):
    return Episode(
        guid=guid,
        title=f"{body} - x",
        published=NOW - timedelta(days=days_ago),
        video_url="https://x/v.mp4",
        media_kind="direct",
        body=body,
    )


def _fixture():
    liac = _city("liac", OLD)
    council = _city("council", "City Council")
    old = [_ep(f"o{i}", 131 + 24 * i, OLD) for i in range(6)]
    renamed = [_ep("n1", 12, NEW), _ep("n2", 3, NEW)]
    other = [_ep(f"c{i}", 7 * i, "City Council") for i in range(6)]
    return [liac, council], old + renamed + other


def test_staleness_metrics_matches_check_staleness():
    eps = [_ep(f"o{i}", 131 + 24 * i, OLD) for i in range(6)]
    m = staleness_metrics(eps, NOW)
    assert m and m["stale"] and round(m["age_days"]) == 131
    assert check_staleness("liac", eps, NOW) is not None
    assert staleness_metrics(eps[:2], NOW) is None


def test_a_past_long_gap_delays_the_stale_verdict_up_to_180_days():
    def feed(age, long_gap):
        days_ago = [age + d for d in (0, 4, 8, 8 + long_gap, 12 + long_gap)]
        return [_ep(f"g{i}", d, OLD) for i, d in enumerate(days_ago)]

    assert staleness_metrics(feed(60, 4), NOW)["threshold_days"] == 45
    assert staleness_metrics(feed(60, 100), NOW)["threshold_days"] == 125
    assert not staleness_metrics(feed(60, 100), NOW)["stale"]
    assert staleness_metrics(feed(181, 323), NOW)["threshold_days"] == 180
    assert staleness_metrics(feed(181, 323), NOW)["stale"]


def test_a_gap_older_than_three_years_is_ignored():
    days_ago = [60 + 4 * i for i in range(300)]
    days_ago.append(days_ago[-1] + 100)
    eps = [_ep(f"g{i}", d, OLD) for i, d in enumerate(days_ago)]
    assert staleness_metrics(eps, NOW)["threshold_days"] == 45


def test_renamed_body_is_linked_to_stale_feed_even_when_label_is_archived():
    cities, episodes = _fixture()
    # The renamed label is already in the archive, so plain unexpected-body suppresses it.
    records = {
        "u1": {"body": NEW},
        "u2": {"body": OLD, "published": episodes[0].published.isoformat()},
    }
    assert collect_unexpected_bodies(episodes, records, related_cities=cities) == {}
    rows = collect_stale_hints(episodes, records, related_cities=cities, now=NOW)
    assert list(rows) and rows[next(iter(rows))]["body"] == NEW
    hint = rows[next(iter(rows))]["stale_hint"]["feeds"][0]
    assert hint["slug"] == "liac" and hint["status"] == "stale"
    notes = stale_feed_notes(rows)
    assert "renamed body" in notes["liac"] and NEW in notes["liac"]
    finding = _unexpected_body_finding("liac", rows)
    assert finding and "possible renamed body of stale feed `liac`" in finding.message


def test_approaching_stale_feed_is_hinted_but_healthy_or_unrelated_is_not():
    cities, _ = _fixture()
    # 80d since newest, 24d cadence: threshold is 120d, so not stale but past 60% of it.
    old = [_ep(f"o{i}", 80 + 24 * i, OLD) for i in range(6)]
    renamed = [_ep("n1", 2, NEW)]
    rows = collect_stale_hints(old + renamed, {}, related_cities=cities, now=NOW)
    (row,) = rows.values()
    assert row["stale_hint"]["feeds"][0]["status"] == "approaching-stale"
    # A healthy feed (new episode 5d ago) yields no hint.
    healthy = [_ep(f"o{i}", 5 + 24 * i, OLD) for i in range(6)]
    assert collect_stale_hints(healthy + renamed, {}, related_cities=cities, now=NOW) == {}
    # An unrelated unmatched label is not attributed to the stale feed.
    stale = [_ep(f"o{i}", 131 + 24 * i, OLD) for i in range(6)]
    unrelated = [_ep("z1", 2, "Parks Board")]
    assert collect_stale_hints(stale + unrelated, {}, related_cities=cities, now=NOW) == {}


def test_dormant_feed_is_not_hinted():
    liac = _city("liac", OLD, lifecycle=FeedLifecycle(status="dormant", reason="r"))
    stale = [_ep(f"o{i}", 131 + 24 * i, OLD) for i in range(6)]
    assert collect_stale_hints(stale + [_ep("n", 2, NEW)], {}, related_cities=[liac], now=NOW) == {}


def test_hint_reaches_remedy_evidence_and_compact_prompt_payload(tmp_path):
    cities, episodes = _fixture()
    rows = collect_unexpected_bodies(episodes, {}, related_cities=cities)
    for key, row in collect_stale_hints(episodes, {}, related_cities=cities, now=NOW).items():
        rows.setdefault(key, row)["stale_hint"] = row["stale_hint"]
    evidence = gather_unexpected_body_evidence("src", "fort-worth-tx", rows, cities, {}, tmp_path)
    (finding,) = evidence["unexpected_findings"]
    assert finding["stale_hint"]["feeds"][0]["slug"] == "liac"
    compact = _compact_evidence(evidence)
    assert compact["unexpected_findings"][0]["stale_hint"] == finding["stale_hint"]
    # No hint -> key absent, so existing evidence hashes are unchanged.
    plain = {
        **evidence,
        "unexpected_findings": [{k: v for k, v in finding.items() if k != "stale_hint"}],
    }
    assert "stale_hint" not in _compact_evidence(plain)["unexpected_findings"][0]


def test_rows_are_not_duplicated_and_excluded_targets_are_skipped():
    a = _city("a", OLD)
    panel = "Intergovernmental Legislative Affairs Panel"
    b = _city("b", panel)
    stale = [_ep(f"o{i}", 131 + 24 * i, OLD) for i in range(6)]
    stale_b = [_ep(f"p{i}", 131 + 24 * i, panel) for i in range(6)]
    renamed = [_ep("n1", 2, NEW)]
    rows = collect_stale_hints(stale + stale_b + renamed, {}, related_cities=[a, b], now=NOW)
    (row,) = rows.values()
    assert [e.guid for e in row["episodes"]] == ["n1"]
    assert {f["slug"] for f in row["stale_hint"]["feeds"]} == {"a", "b"}
    rows = collect_stale_hints(
        stale + stale_b + renamed,
        {},
        related_cities=[a, b],
        now=NOW,
        exclude_target=lambda c: c.slug == "a",
    )
    assert {f["slug"] for f in next(iter(rows.values()))["stale_hint"]["feeds"]} == {"b"}


def test_decided_labels_are_dropped_until_a_newer_recording_appears():
    def dropped(published: datetime) -> dict:
        episode = Episode(
            guid="g", title="t", published=published, video_url="", body="fortworthfinal"
        )
        rows = {"x": {"body": "fortworthfinal", "one_offs": [], "episodes": [episode]}}
        decision = RecordedDisposition(
            "src",
            "fortworthfinal fortworthfinal",
            "not_pursued",
            date(2026, 10, 7),
            "r",
            "a",
        )
        index = DispositionIndex({("src", "fortworthfinal"): (decision,)})
        return drop_decided_rows(rows, index, "src")

    assert dropped(datetime(2008, 9, 29, tzinfo=UTC)) == {}
    assert dropped(datetime(2026, 10, 7, 23, tzinfo=UTC)) == {}
    assert dropped(datetime(2026, 10, 8, tzinfo=UTC))


def test_single_word_label_archived_doubled_is_not_new():
    cities, _ = _fixture()
    episode = Episode(guid="g", title="t", published=NOW, video_url="", body="fortworthfinal")
    records = {"u": {"body": "fortworthfinal fortworthfinal"}}
    assert collect_unexpected_bodies([episode], records, related_cities=cities) == {}
