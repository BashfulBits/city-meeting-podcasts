"""review/62 §14.20: the grounding monitor report for the shadow Title Case rule."""

from __future__ import annotations

import json

from citypods import chapter_title_grounding as g


def _shadow(accepts: bool, short: str = "Funding Rules Waiver", **extra) -> dict:
    return {
        "provider_title": "Item 4",
        "short": short,
        "standard": "External Funding Rules Waiver",
        "terms": ["Rules"] if accepts else ["FY2026"],
        "title_case_accepts": accepts,
        "still_ungrounded": [] if accepts else ["FY2026"],
        "source_excerpt": "Waiver of External Funding Application Policies",
        **extra,
    }


def _record(uid: str, failures: dict, titles: dict | None = None, fallbacks=()) -> dict:
    return {
        "uid": uid,
        "title": "City Council Regular Meeting",
        "published": "2026-12-01T18:00:00+00:00",
        "provider_chapter_titles": {
            "titles": titles or {},
            "failures": failures,
            "provider_fallbacks": list(fallbacks),
            "status": "completed",
        },
    }


def _rows(n_accept_fallback: int, n_accept_titled: int, n_reject: int, titled: int):
    records = []
    for i in range(n_accept_fallback):
        attempt = {"model": "m-a", "reasons": ["ungrounded"], "grounding": _shadow(True)}
        records.append(("src", _record(f"f{i}", {"c": [attempt]}, fallbacks=["c"])))
    for i in range(n_accept_titled):
        attempt = {"model": "m-a", "reasons": ["ungrounded"], "grounding": _shadow(True)}
        titles = {"c": {"short": "Funding waiver", "model": "m-b"}}
        records.append(("src", _record(f"t{i}", {"c": [attempt]}, titles)))
    for i in range(n_reject):
        attempt = {"model": "m-a", "reasons": ["ungrounded"], "grounding": _shadow(False)}
        records.append(("src", _record(f"r{i}", {"c": [attempt]}, fallbacks=["c"])))
    extra = {f"x{i}": {"short": "Title", "model": "m-a"} for i in range(titled)}
    records.append(("src", _record("bulk", {}, extra)))
    return g.collect(records)


def test_keep_measuring_until_enough_rejections():
    rows, titled = _rows(3, 3, 3, 100)
    assert g.summarize(rows, titled)["verdict"] == g.KEEP_MEASURING


def test_recommend_only_when_the_rule_rescues_fallback_chapters():
    rows, titled = _rows(6, 10, 10, 200)
    summary = g.summarize(rows, titled)
    assert summary["verdict"] == g.RECOMMEND
    assert summary["rescued_chapters"] == 6 and summary["accepts_then_titled"] == 10
    rows, titled = _rows(1, 20, 10, 200)
    assert g.summarize(rows, titled)["verdict"] == g.NOT_YET


def test_no_titled_chapters_leaves_the_share_undefined_not_zero():
    rows, titled = _rows(6, 0, 14, 0)
    summary = g.summarize(rows, titled)
    assert titled == 0 and summary["rescued_share"] is None
    assert summary["verdict"] == g.RECOMMEND
    assert "(n/a of 0 LLM-titled chapters)" in g.render(summary, rows)


def test_report_shows_outcomes_and_keeps_model_text_inert():
    hostile = "@maintainer **bold** [x](https://e.example) `tick`"
    attempt = {"model": "m-a", "reasons": ["ungrounded"], "grounding": _shadow(True, hostile)}
    records = [("src", _record("u1", {"c": [attempt]}, fallbacks=["c"]))]
    rows, titled = g.collect(records)
    assert rows[0].outcome == "fallback" and rows[0].served == "Item 4"
    body = g.render(g.summarize(rows, titled), rows)
    assert "`@maintainer **bold** [x](https://e.example) 'tick'`" in body
    assert "**fallback** `Item 4`" in body
    for line in body.splitlines():
        if "@maintainer" in line:
            # Only ever inside a code span.
            before = line.split("@maintainer")[0]
            assert before.count("`") % 2 == 1


def test_build_reads_the_archive(tmp_path):
    attempt = {"model": "m-a", "reasons": ["ungrounded"], "grounding": _shadow(False)}
    path = tmp_path / "sources" / "granicus-x" / "episodes.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"episodes": {"u1": _record("u1", {"c": [attempt]})}}))
    summary, body = g.build(tmp_path)
    assert summary["rejections"] == 1 and summary["title_case_accepts"] == 0
    assert "would still reject" in body and "`granicus-x`" in body
