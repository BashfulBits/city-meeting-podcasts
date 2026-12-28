"""Tests for scripts/audit_feeds.py reconcile logic (no real GitHub calls)."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
import unittest.mock as mock
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from citypods.audit import AGENDA_SETTLED_CHECK, ERROR, WARN, Finding

# Load audit_feeds from scripts/ without making it a package. Registering it in sys.modules
# before exec_module is required for the frozen dataclass in audit_feeds.py -- with `from
# __future__ import annotations`, dataclass field-type resolution looks up
# sys.modules[cls.__module__], which errors on an unregistered module.
_script = Path(__file__).parent.parent / "scripts" / "audit_feeds.py"
_spec = importlib.util.spec_from_file_location("audit_feeds", _script)
_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _mod
_spec.loader.exec_module(_mod)

reconcile = _mod.reconcile
_reconcile_grouped = _mod._reconcile_grouped
_issue_number_from_url = _mod._issue_number_from_url
_dispatch_remedy_workflow = _mod._dispatch_remedy_workflow
_resolve_affected_sources = _mod._resolve_affected_sources
_title = _mod._title
_body = _mod._body
_state_comment = _mod._state_comment
_issue_key = _mod._issue_key
_key_marker = _mod._key_marker
_grouped_title = _mod._grouped_title
_group_by_check = _mod._group_by_check
_merge_first_seen = _mod._merge_first_seen
_since_label = _mod._since_label
_render_grouped_body = _mod._render_grouped_body
_parse_state = _mod._parse_state
_parse_state_rows = _mod._parse_state_rows
_parse_prior_rows = _mod._parse_prior_rows
_FeedRow = _mod._FeedRow
_FeedContext = _mod._FeedContext
_StaleCatalog = _mod._StaleCatalog

_NOW = datetime(2026, 6, 30, tzinfo=UTC)


def _finding(slug="testcity", check="drift", sev=WARN, msg="something is wrong"):
    return Finding(slug, check, sev, msg)


def test_grouped_body_lists_the_document_urls_each_row_names():
    """#2779: guidance says "the documents below", so the per-uid links get their own section."""
    linked = (
        "1 roster(s) parsed nobody; uid=abc, date=2026-01-01, minutes="
        "https://citya.granicus.com/MinutesViewer.php?view_id=1&clip_id=2"
    )
    findings = [
        _finding(slug="cityA", check="roster-quality", msg=linked),
        _finding(
            slug="cityA",
            check="roster-quality",
            msg=linked.replace("clip_id=2", "clip_id=3").replace("uid=abc", "uid=def"),
        ),
    ]
    rows = _group_by_check(findings)["roster-quality"]
    assert rows["cityA"].documents == (
        "https://citya.granicus.com/MinutesViewer.php?view_id=1&clip_id=2",
        "https://citya.granicus.com/MinutesViewer.php?view_id=1&clip_id=3",
    )
    body = _render_grouped_body(
        "roster-quality",
        rows=rows,
        first_seen={"cityA": _NOW.isoformat()},
        city_of={},
        feed_context=None,
        severity=WARN,
        now=_NOW,
    )
    assert "### Documents" in body
    assert "- `cityA`: <https://citya.granicus.com/MinutesViewer.php?view_id=1&clip_id=2>" in body


def test_a_huge_document_section_is_capped_and_the_body_still_fits():
    """CodeRabbit on #2779: 60 feeds naming long document URLs each would exceed GitHub's
    body limit from the document section alone, which no state-shedding attempt can fix."""
    long_url = "https://citya.example/files/" + "a" * 260 + ".pdf"
    other = long_url.replace("citya", "cityb")
    rows = {
        f"city{i:02d}": _FeedRow(
            slug=f"city{i:02d}",
            count=1,
            severity=WARN,
            example="ex",
            documents=(long_url, other, long_url.replace("a.pdf", "b.pdf")),
        )
        for i in range(_mod._MAX_ROWS)
    }
    body = _render_grouped_body(
        "agenda-quality",
        rows=rows,
        first_seen={slug: _NOW.isoformat() for slug in rows},
        city_of={},
        feed_context=None,
        severity=WARN,
        now=_NOW,
    )
    assert len(body) <= _mod._MAX_BODY_CHARS
    assert "### Documents" in body
    assert "more feed(s) with document links omitted" in body
    # The body still fits and the state block still round-trips, so a later run keeps its
    # first-seen timestamps even after dropping row detail.


def test_a_small_document_section_keeps_every_link():
    """Bound only when needed: a complete body that fits keeps all its links."""
    rows = {
        "cityA": _FeedRow(
            slug="cityA",
            count=1,
            severity=WARN,
            example="ex",
            documents=("https://citya.example/agenda.pdf",),
        )
    }
    body = _render_grouped_body(
        "agenda-quality",
        rows=rows,
        first_seen={"cityA": _NOW.isoformat()},
        city_of={},
        feed_context=None,
        severity=WARN,
        now=_NOW,
    )
    assert "- `cityA`: <https://citya.example/agenda.pdf>" in body
    assert "document links omitted" not in body


def test_a_rendered_body_carries_its_document_links_into_the_state_block():
    """A later run carries the links forward, so the section does not vanish after a day."""
    rows = {
        "cityA": _FeedRow(
            slug="cityA",
            count=1,
            severity=WARN,
            example="ex",
            documents=("https://citya.example/agenda.pdf",),
        )
    }
    body = _render_grouped_body(
        "agenda-quality",
        rows=rows,
        first_seen={"cityA": _NOW.isoformat()},
        city_of={},
        feed_context=None,
        severity=WARN,
        now=_NOW,
    )
    recovered = _parse_state_rows(_parse_state(body))
    assert recovered["cityA"].documents == ("https://citya.example/agenda.pdf",)


def _grouped_issue(
    check: str,
    *,
    number: int = 1,
    first_seen: dict[str, str] | None = None,
    rows: dict[str, _FeedRow] | None = None,
    now: datetime = _NOW,
    labels: list[str] | None = None,
    city_of: dict[str, str] | None = None,
):
    """Build an "existing" issue dict for the consolidated model, round-tripped through the
    real renderer so tests exercise the actual body/title format rather than a hand-rolled one."""
    first_seen = dict(first_seen or {})
    if rows is None:
        rows = {
            slug: _FeedRow(slug=slug, count=1, severity=WARN, example="example")
            for slug in first_seen
        }
    city_of = city_of or {}
    severity = ERROR if any(r.severity == ERROR for r in rows.values()) else WARN
    body = _render_grouped_body(
        check,
        rows=rows,
        first_seen=first_seen,
        city_of=city_of,
        feed_context=None,
        severity=severity,
        now=now,
    )
    title = _grouped_title(
        check, n_feeds=len(rows), n_cities=len({city_of.get(s, s) for s in rows})
    )
    return {
        _issue_key("", check): {
            "number": number,
            "title": title,
            "body": body,
            "labels": [{"name": label} for label in (labels or [])],
        }
    }


def _per_slug_issue(
    finding: Finding,
    *,
    number: int = 1,
    body_override: str | None = None,
    labels: list[str] | None = None,
):
    f = finding
    title = _title(f.slug, f.check)
    body = (
        body_override
        if body_override is not None
        else _body(f.message, f.severity, f.check, f.slug)
    )
    return {
        _issue_key(f.slug, f.check): {
            "number": number,
            "title": title,
            "body": body,
            "labels": [{"name": label} for label in (labels or [])],
        }
    }


def _empty_stale_catalog():
    return _StaleCatalog(batches=[], legacy_open={}, legacy_parents=[], history={})


def _run_reconcile(findings, existing_issues, *, stale_catalog=None, **kwargs):
    """Run reconcile with _gh and _open_issues both mocked; return list of gh call arg tuples."""
    calls: list[tuple] = []
    next_issue = iter(range(1000, 2000))

    def _fake_gh(*args, **_kwargs):
        calls.append(args)
        if args[:2] == ("issue", "create"):
            return f"https://github.com/test/repo/issues/{next(next_issue)}\n"
        if args and args[0] == "api" and "--jq" in args:
            return "12345\n"
        return ""

    with mock.patch.object(_mod, "_open_issues", return_value=existing_issues):
        with mock.patch.object(
            _mod, "_open_stale_catalog", return_value=stale_catalog or _empty_stale_catalog()
        ):
            with mock.patch.object(_mod, "_gh", side_effect=_fake_gh):
                reconcile(findings, dry_run=False, github_repo="test/repo", **kwargs)
    return calls


# ---------------------------------------------------------------------------
# _issue_key / _key_marker
# ---------------------------------------------------------------------------


def test_issue_key_consolidated_check_is_check_name_only():
    assert _issue_key("cityA", "drift") == "drift"


def test_issue_key_per_slug_check_uses_double_colon():
    assert _issue_key("cityA", "meetings-url-dead") == "cityA::meetings-url-dead"


def test_key_marker_format():
    assert _key_marker("drift") == "<!-- citypods:feed-health:key=drift -->"


# ---------------------------------------------------------------------------
# _group_by_check
# ---------------------------------------------------------------------------


def test_group_by_check_groups_multiple_findings_per_slug_and_maxes_severity():
    findings = [
        _finding(slug="cityA", check="drift", sev=WARN, msg="first"),
        _finding(slug="cityA", check="drift", sev=ERROR, msg="second"),
        _finding(slug="cityB", check="drift", sev=WARN, msg="other"),
    ]
    grouped = _group_by_check(findings)
    assert set(grouped) == {"drift"}
    assert grouped["drift"]["cityA"].count == 2
    assert grouped["drift"]["cityA"].severity == ERROR
    assert grouped["drift"]["cityA"].example == "first"
    assert grouped["drift"]["cityB"].count == 1


def test_group_by_check_excludes_per_slug_checks():
    findings = [_finding(slug="cityA", check="meetings-url-dead")]
    assert _group_by_check(findings) == {}


def test_group_by_check_excludes_lifecycle_incident_checks():
    findings = [
        _finding(slug="cityA", check="stale"),
        _finding(slug="cityB", check="dormant-resumed"),
    ]
    assert _group_by_check(findings) == {}


def test_group_by_check_truncates_long_example():
    findings = [_finding(slug="cityA", check="drift", msg="x" * 500)]
    example = _group_by_check(findings)["drift"]["cityA"].example
    assert len(example) == _mod._MAX_EXAMPLE_CHARS
    assert example.endswith("…")


def test_group_by_check_keeps_the_resolution_text_of_a_long_example():
    """#2782: agenda/roster rows carry their own resolution steps; 180 chars cut them off."""
    findings = [_finding(slug="cityA", check="roster-quality", msg="x" * 900)]
    example = _group_by_check(findings)["roster-quality"]["cityA"].example
    assert len(example) == _mod._LONG_MAX_EXAMPLE_CHARS
    assert example.endswith("…")


# ---------------------------------------------------------------------------
# _merge_first_seen
# ---------------------------------------------------------------------------


def test_merge_first_seen_unscoped_stamps_new_slug_now():
    keep, first_seen = _merge_first_seen({}, set(), {"cityA"}, audited_slugs=None, now=_NOW)
    assert keep == {"cityA"}
    assert first_seen == {"cityA": _NOW.isoformat()}


def test_merge_first_seen_unscoped_preserves_prior_timestamp():
    prior = {"cityA": "2026-06-01T00:00:00+00:00"}
    keep, first_seen = _merge_first_seen(prior, {"cityA"}, {"cityA"}, audited_slugs=None, now=_NOW)
    assert keep == {"cityA"}
    assert first_seen == prior


def test_merge_first_seen_unscoped_drops_cleared_slug():
    prior = {"cityA": "2026-06-01T00:00:00+00:00"}
    keep, first_seen = _merge_first_seen(prior, {"cityA"}, set(), audited_slugs=None, now=_NOW)
    assert keep == set()
    assert first_seen == {}


def test_merge_first_seen_scoped_preserves_untouched_slug():
    # A --city run scoped to cityB must not appear to "clear" cityA, which it never looked at.
    prior = {"cityA": "2026-06-01T00:00:00+00:00"}
    keep, first_seen = _merge_first_seen(prior, {"cityA"}, set(), audited_slugs={"cityB"}, now=_NOW)
    assert keep == {"cityA"}
    assert first_seen == prior


def test_merge_first_seen_scoped_adds_newly_affected_in_scope_slug():
    keep, first_seen = _merge_first_seen({}, set(), {"cityB"}, audited_slugs={"cityB"}, now=_NOW)
    assert keep == {"cityB"}
    assert first_seen == {"cityB": _NOW.isoformat()}


def test_merge_first_seen_scoped_clears_in_scope_resolved_slug():
    prior = {"cityB": "2026-06-01T00:00:00+00:00"}
    keep, first_seen = _merge_first_seen(prior, {"cityB"}, set(), audited_slugs={"cityB"}, now=_NOW)
    assert keep == set()
    assert first_seen == {}


# ---------------------------------------------------------------------------
# _since_label
# ---------------------------------------------------------------------------


def test_since_label_today():
    assert _since_label(_NOW.isoformat(), now=_NOW) == "2026-06-30 (today)"


def test_since_label_days_ago():
    earlier = datetime(2026, 6, 15, tzinfo=UTC)
    assert _since_label(earlier.isoformat(), now=_NOW) == "2026-06-15 (15d)"


def test_since_label_unknown_on_bad_iso():
    assert _since_label("not-a-date", now=_NOW) == "unknown"


# ---------------------------------------------------------------------------
# _render_grouped_body / _parse_state / _parse_prior_rows
# ---------------------------------------------------------------------------


def test_render_grouped_body_contains_marker_key_and_severity():
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="ex")}
    first_seen = {"cityA": _NOW.isoformat()}
    body = _render_grouped_body(
        "drift",
        rows=rows,
        first_seen=first_seen,
        city_of={},
        feed_context=None,
        severity=WARN,
        now=_NOW,
    )
    assert _mod.MARKER in body
    assert _key_marker("drift") in body
    assert "**Severity:** warn" in body
    assert "`cityA`" in body


def test_unexpected_body_guidance_documents_manual_remedy_for_current_tables():
    guidance = _mod._guidance_for("unexpected-body")
    assert "comment `/remedy` on this issue" in guidance
    assert "current evidence" in guidance
    assert "tables below" in guidance
    assert "zero unmatched rows" in guidance


def test_render_grouped_body_timeline_repair_checks_link_to_workflow_dispatch():
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=ERROR, example="ex")}
    first_seen = {"cityA": _NOW.isoformat()}
    body = _render_grouped_body(
        "timeline-duration-mismatch",
        rows=rows,
        first_seen=first_seen,
        city_of={},
        feed_context=None,
        severity=ERROR,
        now=_NOW,
    )
    assert "actions/workflows/audit.yml" in body
    assert "timeline_repair=true" in body
    assert "timeline_repair_cohort" in body
    assert "auto-closes after a later feed-health audit" in body


def test_repairable_timeline_guidance_links_to_workflow_dispatch():
    for check in (
        "timeline-duration-mismatch",
        "timeline-short-coverage",
        "rendered-duration-mismatch",
        "timeline-source-duration-mismatch",
        "timeline-source-underrun",
        "timeline-source-overrun",
    ):
        guidance = _mod._guidance_for(check)
        assert "actions/workflows/audit.yml" in guidance
        assert "timeline_repair=true" in guidance


def test_render_grouped_body_stale_includes_audit_links():
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="ex")}
    first_seen = {"cityA": _NOW.isoformat()}
    body = _render_grouped_body(
        "stale",
        rows=rows,
        first_seen=first_seen,
        city_of={"cityA": "austin-tx"},
        feed_context={
            "cityA": _FeedContext(
                city="austin-tx",
                feed_config_url="https://github.com/BashfulBits/city-meeting-podcasts/blob/main/config/feeds/cityA.yml",
                city_config_url="https://github.com/BashfulBits/city-meeting-podcasts/blob/main/config/cities/austin-tx.yml",
                meetings_url="https://example.gov/meetings",
                source_url="https://provider.example/feed",
            )
        },
        severity=WARN,
        now=_NOW,
    )
    assert "### Audit links" in body
    assert "feed config" in body
    assert "city meetings page" in body
    assert "provider source" in body


def test_render_grouped_body_truncates_past_max_rows(monkeypatch):
    monkeypatch.setattr(_mod, "_MAX_ROWS", 2)
    rows = {
        f"city{i}": _FeedRow(slug=f"city{i}", count=1, severity=WARN, example="ex")
        for i in range(3)
    }
    first_seen = {f"city{i}": _NOW.isoformat() for i in range(3)}
    body = _render_grouped_body(
        "drift",
        rows=rows,
        first_seen=first_seen,
        city_of={},
        feed_context=None,
        severity=WARN,
        now=_NOW,
    )
    assert "...and 1 more" in body


def test_render_grouped_body_parse_state_round_trip():
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="ex")}
    first_seen = {"cityA": "2026-06-01T00:00:00+00:00"}
    body = _render_grouped_body(
        "drift",
        rows=rows,
        first_seen=first_seen,
        city_of={},
        feed_context=None,
        severity=WARN,
        now=_NOW,
    )
    state = _parse_state(body)
    assert state["check"] == "drift"
    assert state["first_seen"] == first_seen


def test_render_grouped_body_state_rows_survive_display_cap(monkeypatch):
    # The visible table truncates at _MAX_ROWS, but the hidden state block must still carry full
    # row detail for every affected feed, so a carried-forward feed beyond the display cap
    # doesn't fall back to fabricated severity/count/example.
    monkeypatch.setattr(_mod, "_MAX_ROWS", 1)
    rows = {
        "cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="ex-a"),
        "cityB": _FeedRow(slug="cityB", count=5, severity=ERROR, example="ex-b"),
    }
    first_seen = {"cityA": _NOW.isoformat(), "cityB": _NOW.isoformat()}
    body = _render_grouped_body(
        "drift",
        rows=rows,
        first_seen=first_seen,
        city_of={},
        feed_context=None,
        severity=ERROR,
        now=_NOW,
    )
    assert "`cityB`" not in body  # beyond the display cap
    recovered = _parse_state_rows(_parse_state(body))
    assert recovered["cityB"] == _FeedRow(slug="cityB", count=5, severity=ERROR, example="ex-b")


def test_parse_state_returns_empty_on_missing_block():
    assert _parse_state("no state block here") == {}


def test_parse_state_returns_empty_when_first_seen_is_not_a_dict():
    # A hand-edited or corrupted state block (e.g. first_seen as a string) must not silently
    # propagate into _merge_first_seen, which assumes first_seen is a dict.
    body = 'x\n<!-- citypods:feed-health:state\n{"check": "drift", "first_seen": "garbage"}\n-->'
    assert _parse_state(body) == {}


def test_parse_state_drops_non_string_first_seen_entries():
    # A hand-edited state block with e.g. a numeric timestamp for one slug must not propagate
    # that malformed entry -- only the invalid entry is dropped, not the whole state.
    body = (
        "x\n<!-- citypods:feed-health:state\n"
        '{"check": "drift", "first_seen": {"cityA": "2026-06-01T00:00:00+00:00", "cityB": 123}}'
        "\n-->"
    )
    state = _parse_state(body)
    assert state["first_seen"] == {"cityA": "2026-06-01T00:00:00+00:00"}


def test_parse_state_keeps_first_seen_when_rows_is_malformed():
    # A malformed `rows` value must not also discard an otherwise-valid first_seen -- only
    # _parse_state_rows() (which reads `rows` alone) should be affected.
    body = (
        "x\n<!-- citypods:feed-health:state\n"
        '{"check": "drift", "first_seen": {"cityA": "2026-06-01T00:00:00+00:00"}, '
        '"rows": "not-a-dict"}'
        "\n-->"
    )
    state = _parse_state(body)
    assert state["first_seen"] == {"cityA": "2026-06-01T00:00:00+00:00"}
    assert _parse_state_rows(state) == {}


def test_render_state_block_escapes_html_comment_terminator_in_example():
    # A feed-derived example (e.g. a scraped provider error message) containing a literal "-->"
    # must not be able to prematurely terminate the hidden HTML comment and corrupt the state
    # block -- the round trip through render -> parse must still recover the original text.
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="broke here --> oops")}
    first_seen = {"cityA": _NOW.isoformat()}
    body = _render_grouped_body(
        "drift",
        rows=rows,
        first_seen=first_seen,
        city_of={},
        feed_context=None,
        severity=WARN,
        now=_NOW,
    )
    # The raw payload embedded in the HTML comment must not contain an unescaped "-->".
    match = _mod._STATE_RE.search(body)
    assert "-->" not in match.group(1)
    state = _parse_state(body)
    assert state["first_seen"] == first_seen  # comment wasn't truncated early
    recovered = _parse_state_rows(state)
    assert recovered["cityA"].example == "broke here --> oops"


def test_replace_generated_preserves_unparseable_prior_body():
    prior = "<!-- citypods:generated:start -->\nHuman note after a deleted end marker"
    generated = "<!-- citypods:generated:start -->\nnew evidence\n<!-- citypods:generated:end -->"

    body = _mod._replace_generated(prior, generated)

    assert body.startswith(generated)
    assert prior in body


def test_parse_prior_rows_recovers_slug_count_and_example():
    rows = {"cityA": _FeedRow(slug="cityA", count=3, severity=WARN, example="some example")}
    first_seen = {"cityA": _NOW.isoformat()}
    body = _render_grouped_body(
        "drift",
        rows=rows,
        first_seen=first_seen,
        city_of={"cityA": "CityA"},
        feed_context=None,
        severity=WARN,
        now=_NOW,
    )
    recovered = _parse_prior_rows(body)
    assert recovered["cityA"].count == 3
    assert recovered["cityA"].example == "some example"


def test_parse_prior_rows_recovers_error_severity():
    # A carried-forward row must not silently downgrade an ERROR-severity feed to WARN just
    # because it wasn't re-evaluated this run -- that would let a real error mismatch the
    # issue's overall severity label.
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=ERROR, example="boom")}
    first_seen = {"cityA": _NOW.isoformat()}
    body = _render_grouped_body(
        "drift",
        rows=rows,
        first_seen=first_seen,
        city_of={},
        feed_context=None,
        severity=ERROR,
        now=_NOW,
    )
    recovered = _parse_prior_rows(body)
    assert recovered["cityA"].severity == ERROR


# ---------------------------------------------------------------------------
# _grouped_title
# ---------------------------------------------------------------------------


def test_grouped_title_singular_feed_no_city_clause():
    assert _grouped_title("drift", n_feeds=1, n_cities=1) == "[feed-health] drift: 1 feed"


def test_grouped_title_omits_city_clause_when_equal_counts():
    assert _grouped_title("drift", n_feeds=3, n_cities=3) == "[feed-health] drift: 3 feeds"


def test_grouped_title_includes_city_clause_when_fewer_cities():
    assert (
        _grouped_title("drift", n_feeds=3, n_cities=2)
        == "[feed-health] drift: 3 feeds across 2 cities"
    )


def test_grouped_title_singular_city_clause():
    assert (
        _grouped_title("drift", n_feeds=3, n_cities=1)
        == "[feed-health] drift: 3 feeds across 1 city"
    )


# ---------------------------------------------------------------------------
# _state_comment
# ---------------------------------------------------------------------------


def test_state_comment_contains_message_and_severity():
    comment = _state_comment("drift", "newly affected: cityB", severity=WARN)
    assert "warn" in comment
    assert "newly affected: cityB" in comment
    assert "Audit update" in comment


# ---------------------------------------------------------------------------
# reconcile — dry_run (no GitHub calls, uses empty existing dict)
# ---------------------------------------------------------------------------


def test_reconcile_dry_run_create_printed(capsys):
    f = _finding(slug="cityA", check="drift", msg="zero episodes")
    with mock.patch.object(_mod, "_open_issues", return_value={}):
        with mock.patch.object(_mod, "_open_stale_catalog", return_value=_empty_stale_catalog()):
            reconcile([f], dry_run=True, now=_NOW)
    out = capsys.readouterr().out
    assert "CREATE" in out
    assert "drift" in out
    assert "1 feed" in out


def test_reconcile_dry_run_no_issues_prints_summary(capsys):
    with mock.patch.object(_mod, "_open_issues", return_value={}):
        with mock.patch.object(_mod, "_open_stale_catalog", return_value=_empty_stale_catalog()):
            reconcile([], dry_run=True, now=_NOW)
    out = capsys.readouterr().out
    assert "0 created, 0 updated, 0 closed." in out


# ---------------------------------------------------------------------------
# reconcile — lifecycle incidents as bounded batch issues
# ---------------------------------------------------------------------------


_OLD_EXAMPLE = "newest episode is 90d old; typical cadence ~14d"


def _incident(slug="cityA", check="stale", **over):
    return {
        "check": check,
        "slug": slug,
        "first_seen": "2026-06-30T12:00:00+00:00",
        "last_observed": "2026-06-30T12:00:00+00:00",
        "severity": WARN,
        "count": 1,
        "example": _OLD_EXAMPLE,
        "provider_responded": True,
        "prior": [],
        **over,
    }


def _batch(*incidents, number=90, notes="", context=None):
    rows = list(incidents) or [_incident()]
    return {
        "number": number,
        "title": _mod._batch_title("2026-06-30", rows),
        "body": _mod._render_batch_body(rows, context) + notes,
        "labels": [
            {"name": name}
            for name in (
                "signal:feed-health",
                "type:operations",
                "severity:warn",
                "needs:human-verification",
            )
        ],
        "state": "OPEN",
        "incidents": rows,
    }


def _catalog(*batches, legacy_open=None, legacy_parents=None, history=None):
    return _StaleCatalog(list(batches), legacy_open or {}, legacy_parents or [], history or {})


def _legacy_child(slug="cityA", number=91, parent=90, check="stale"):
    body = (
        f"<!-- citypods:stale-incident:v1 check={check} slug={slug} "
        f"incident=20260630-1 parent={parent} -->\n"
        "<!-- citypods:stale-state\n"
        + json.dumps({"first_seen": "2026-06-30T12:00:00+00:00", "example": _OLD_EXAMPLE})
        + "\n-->"
    )
    return {"number": number, "title": f"stale feed: {slug}", "body": body, "incident_id": "x"}


def _bodies(calls, verb):
    return [
        call[call.index("--body") + 1]
        for call in calls
        if call[:2] == ("issue", verb) and "--body" in call
    ]


def _finding_for(slug="cityA", msg=_OLD_EXAMPLE, check="stale"):
    return _finding(slug=slug, check=check, msg=msg)


def test_stale_batch_documents_commands_and_approval_flow():
    body = _batch()["body"]

    assert '/stale pause <feed|all> --until YYYY-MM-DD --reason "..." [--evidence URL]' in body
    assert '/stale dormant <feed|all> --reason "..." [--evidence URL]' in body
    assert '/stale retire <feed|all> --reason "..." [--evidence URL]' in body
    assert '/stale activate <feed|all> --reason "..."' in body
    assert "repository write, maintain, or admin permission" in body
    assert "one validated lifecycle YAML review PR for every feed it names" in body
    assert "Merging that PR is the human approval" in body


def test_a_full_batch_fits_in_a_github_issue():
    slugs = [f"{'long-feed-name-' * 6}{index}" for index in range(_mod.stale_batch.CAPACITY)]
    url = "https://github.com/test/repo/blob/main/config/feeds/" + slugs[0] + ".yml"
    context = _FeedContext(
        city="x", feed_config_url=url, city_config_url=url, meetings_url=url, source_url=url
    )
    rows = [
        _incident(slug, example="x" * _mod._MAX_EXAMPLE_CHARS, prior=[1234, 2345]) for slug in slugs
    ]

    body = _mod._render_batch_body(rows, dict.fromkeys(slugs, context))

    assert len(body) < 65536


def test_many_stale_feeds_share_one_issue():
    findings = [_finding_for(f"feed-{index}") for index in range(17)]
    context = _FeedContext(
        city="feed-0",
        feed_config_url="https://github.com/test/repo/blob/main/config/feeds/feed-0.yml",
        meetings_url="https://city.example/meetings",
        source_url="https://provider.example/archive",
    )

    calls = _run_reconcile(findings, {}, now=_NOW, feed_context={"feed-0": context})

    (body,) = _bodies(calls, "create")
    assert body.count("- [ ] `feed-") == 17
    assert "[feed YAML](https://github.com/test/repo/blob/main/config/feeds/feed-0.yml)" in body
    assert "[provider source](https://provider.example/archive)" in body
    assert not any(call and call[0] == "api" for call in calls), "no sub-issues are attached"
    rows = _mod.stale_batch.parse_incidents(body)
    assert [row["slug"] for row in rows] == sorted(f"feed-{index}" for index in range(17))


def test_parse_incidents_drops_malformed_rows_and_keeps_valid():
    valid = _incident("cityA")
    resolved = {**_incident("cityB"), "resolved": "2026-07-01"}
    rows = [
        valid,
        resolved,
        {"check": "stale", "slug": "missing-fields"},
        {**valid, "slug": 123},
        {**valid, "slug": "bad slug"},
        {**valid, "first_seen": 123},
        {**valid, "example": None},
        {**valid, "severity": None},
        {**valid, "resolved": 123},
        {**valid, "check": "other"},
    ]
    body = f"{_mod.stale_batch.MARKER}\n{_mod.stale_batch.state_block(rows)}\n"

    assert _mod.stale_batch.parse_incidents(body) == [valid, resolved]


def test_stale_batch_unchanged_is_idempotent():
    calls = _run_reconcile([_finding_for()], {}, stale_catalog=_catalog(_batch()), now=_NOW)

    assert not calls


def test_stale_batch_update_preserves_maintainer_notes():
    batch = _batch(notes="Human note: verified calendar manually.\n")
    finding = _finding_for(msg="newest episode is 120d old; typical cadence ~14d")

    calls = _run_reconcile([finding], {}, stale_catalog=_catalog(batch), now=_NOW)

    (body,) = _bodies(calls, "edit")
    assert "120d old" in body
    assert "Human note: verified calendar manually." in body


def test_recovered_feed_is_ticked_and_the_last_one_closes_the_issue():
    two = _batch(_incident(), _incident("cityB"))

    calls = _run_reconcile([_finding_for("cityB")], {}, stale_catalog=_catalog(two), now=_NOW)

    (body,) = _bodies(calls, "edit")
    assert "- [x] `cityA`: resolved" in body
    assert "- [ ] `cityB`" in body
    assert not any(call[:2] == ("issue", "close") for call in calls)

    calls = _run_reconcile([], {}, stale_catalog=_catalog(_batch()), now=_NOW)

    assert [call[2] for call in calls if call[:2] == ("issue", "close")] == ["90"]


def test_stale_feed_stays_open_when_provider_audit_is_inconclusive():
    context = _FeedContext(city="cityA", lifecycle_status="active", checks_staleness=True)

    calls = _run_reconcile(
        [_finding(slug="cityA", check="unreachable", sev=ERROR, msg="provider timed out")],
        {},
        stale_catalog=_catalog(_batch()),
        now=_NOW,
        feed_context={"cityA": context},
    )

    assert not any(call[:2] == ("issue", "close") for call in calls)
    (body,) = _bodies(calls, "edit")
    assert "Provider did not respond" in body
    assert "- [ ] `cityA`" in body and _OLD_EXAMPLE in body


def test_lifecycle_disposition_resolves_a_feed_despite_failed_poll():
    context = _FeedContext(city="cityA", lifecycle_status="dormant", checks_staleness=False)

    calls = _run_reconcile(
        [_finding(slug="cityA", check="unreachable", sev=ERROR, msg="provider timed out")],
        {},
        stale_catalog=_catalog(_batch()),
        now=_NOW,
        feed_context={"cityA": context},
    )

    assert [call[2] for call in calls if call[:2] == ("issue", "close")] == ["90"]


def test_dormant_resumed_stays_open_when_recheck_is_inconclusive():
    context = _FeedContext(city="cityA", lifecycle_status="dormant", checks_staleness=False)

    calls = _run_reconcile(
        [_finding(slug="cityA", check="unreachable", sev=ERROR, msg="provider timed out")],
        {},
        stale_catalog=_catalog(_batch(_incident(check="dormant-resumed"))),
        now=_NOW,
        feed_context={"cityA": context},
    )

    assert not any(call[:2] == ("issue", "close") for call in calls)


def test_full_batch_rolls_over_to_a_new_issue():
    full = _batch(*(_incident(f"old-{index}") for index in range(_mod.stale_batch.CAPACITY)))

    calls = _run_reconcile(
        [_finding_for()],
        {},
        stale_catalog=_catalog(full),
        audited_slugs={"cityA"},
        now=_NOW,
    )

    (body,) = _bodies(calls, "create")
    assert "- [ ] `cityA`" in body
    assert not _bodies(calls, "edit")


def test_scoped_run_does_not_resolve_an_out_of_scope_feed():
    calls = _run_reconcile(
        [],
        {},
        stale_catalog=_catalog(_batch(_incident("other-city"))),
        audited_slugs={"cityA"},
        now=_NOW,
    )

    assert not calls


def test_scoped_run_keeps_out_of_scope_legacy_issues_and_their_parent_open():
    catalog = _catalog(
        legacy_open={
            ("stale", "cityA"): _legacy_child("cityA", number=91, parent=90),
            ("stale", "cityB"): _legacy_child("cityB", number=92, parent=90),
        },
        legacy_parents=[{"number": 90, "title": "stale review cohort"}],
    )

    calls = _run_reconcile(
        [_finding_for("cityA")],
        {},
        stale_catalog=catalog,
        audited_slugs={"cityA"},
        now=_NOW,
    )

    (body,) = _bodies(calls, "create")
    assert "- [ ] `cityA`" in body
    assert "cityB" not in body
    assert [call[2] for call in calls if call[:2] == ("issue", "close")] == ["91"]


def test_scoped_run_closes_parent_when_all_open_children_are_in_scope():
    catalog = _catalog(
        legacy_open={("stale", "cityA"): _legacy_child("cityA", number=91, parent=90)},
        legacy_parents=[{"number": 90, "title": "stale review cohort"}],
    )

    calls = _run_reconcile(
        [_finding_for("cityA")],
        {},
        stale_catalog=catalog,
        audited_slugs={"cityA"},
        now=_NOW,
    )

    assert [call[2] for call in calls if call[:2] == ("issue", "close")] == ["91", "90"]


def test_recurrence_names_the_issue_that_reported_it_before():
    calls = _run_reconcile(
        [_finding_for(msg="stale again")],
        {},
        stale_catalog=_catalog(history={("stale", "cityA"): [91]}),
        now=_NOW,
    )

    (body,) = _bodies(calls, "create")
    assert "reported before in #91" in body


def test_per_feed_issues_are_folded_into_the_batch_and_closed():
    catalog = _catalog(
        legacy_open={
            ("stale", "cityA"): _legacy_child(),
            ("stale", "cityB"): _legacy_child("cityB", number=92),
        },
        legacy_parents=[{"number": 90, "title": "stale review cohort"}],
    )

    calls = _run_reconcile(
        [_finding_for("cityA"), _finding_for("cityB")], {}, stale_catalog=catalog, now=_NOW
    )

    (body,) = _bodies(calls, "create")
    assert "(stale, since 2026-06-30)" in body
    assert "- [ ] `cityA`" in body and "- [ ] `cityB`" in body
    assert [call[2] for call in calls if call[:2] == ("issue", "close")] == ["91", "92", "90"]
    create = next(i for i, call in enumerate(calls) if call[:2] == ("issue", "create"))
    assert all(i > create for i, call in enumerate(calls) if call[:2] == ("issue", "close"))


def test_open_stale_catalog_reads_batches_legacy_issues_and_history():
    open_batch = _batch(_incident(), _incident("cityB", resolved="2026-07-01"), number=95)
    closed_batch = {**_batch(_incident("cityC"), number=80), "state": "CLOSED"}
    parent = {"number": 90, "state": "OPEN", "body": "<!-- citypods:stale-cohort:v1 -->"}
    child = {**_legacy_child("cityD"), "state": "OPEN"}
    done = {**_legacy_child("cityE", number=70), "state": "CLOSED"}
    issues = [open_batch, closed_batch, parent, child, done]

    with mock.patch.object(_mod, "_gh", return_value=json.dumps(issues)):
        catalog = _mod._open_stale_catalog()

    assert [batch["number"] for batch in catalog.batches] == [95]
    assert [row["slug"] for row in catalog.batches[0]["incidents"]] == ["cityA", "cityB"]
    assert list(catalog.legacy_open) == [("stale", "cityD")]
    assert [issue["number"] for issue in catalog.legacy_parents] == [90]
    assert catalog.history == {
        ("stale", "cityB"): [95],
        ("stale", "cityC"): [80],
        ("stale", "cityE"): [70],
    }


def test_open_legacy_stale_issue_defers_batches():
    finding = _finding(slug="cityA", check="stale", msg="newest episode is 90d old")
    legacy = _grouped_issue(
        "stale",
        first_seen={"cityA": _NOW.isoformat()},
        rows={"cityA": _FeedRow("cityA", 1, WARN, finding.message)},
    )

    calls = _run_reconcile([finding], {"stale": legacy}, now=_NOW)

    assert not calls


# ---------------------------------------------------------------------------
# reconcile — consolidated (one-issue-per-check) model
# ---------------------------------------------------------------------------


def test_reconcile_grouped_creates_new_issue_with_count_in_title():
    f = _finding(slug="cityA", check="drift", msg="zero episodes")
    calls = _run_reconcile([f], existing_issues={}, now=_NOW)
    create_calls = [a for a in calls if len(a) >= 2 and a[1] == "create"]
    assert create_calls
    assert "[feed-health] drift: 1 feed" in create_calls[0]


def test_reconcile_agenda_quality_adds_human_verification_label():
    f = _finding(slug="cityA", check="agenda-quality", msg="repeated ambiguity")
    calls = _run_reconcile([f], existing_issues={}, now=_NOW)
    create_calls = [a for a in calls if len(a) >= 2 and a[1] == "create"]
    assert create_calls
    assert {
        "signal:feed-health",
        "type:operations",
        "severity:warn",
        "needs:human-verification",
    } <= set(create_calls[0])


def test_reconcile_settled_agenda_finding_files_nothing():
    """#2779: settled agenda rejections stay in the run's findings but never file an issue."""
    f = _finding(slug="cityA", check=AGENDA_SETTLED_CHECK, msg="1 settled agenda rejection(s)")
    calls = _run_reconcile([f], existing_issues={}, now=_NOW)
    assert not [a for a in calls if len(a) >= 2 and a[1] == "create"]


def test_reconcile_grouped_empty_findings_do_not_open_issue():
    f = _finding(slug="cityA", check="empty", msg="only 1 episode")
    calls = _run_reconcile([f], existing_issues={}, now=_NOW)
    create_calls = [a for a in calls if len(a) >= 2 and a[1] == "create"]
    assert not create_calls


def test_reconcile_grouped_existing_empty_issue_closes():
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="only 1 episode")}
    first_seen = {"cityA": _NOW.isoformat()}
    existing = _grouped_issue("empty", number=22, first_seen=first_seen, rows=rows, now=_NOW)
    calls = _run_reconcile([], existing, now=_NOW)
    close_calls = [a for a in calls if len(a) >= 2 and a[1] == "close"]
    assert close_calls
    assert "22" in close_calls[0]


def test_reconcile_grouped_no_action_when_unchanged():
    f = _finding(slug="cityA", check="drift", msg="zero episodes")
    rows = _group_by_check([f])["drift"]
    first_seen = {"cityA": _NOW.isoformat()}
    existing = _grouped_issue(
        "drift",
        number=10,
        first_seen=first_seen,
        rows=rows,
        now=_NOW,
        labels=["signal:feed-health", "type:operations", "severity:warn"],
    )
    calls = _run_reconcile([f], existing, now=_NOW)
    edit_calls = [a for a in calls if len(a) >= 2 and a[1] == "edit"]
    comment_calls = [a for a in calls if len(a) >= 2 and a[1] == "comment"]
    assert not edit_calls, "body, title and labels all unchanged -> no edit"
    assert not comment_calls


def test_reconcile_grouped_syncs_stale_label_without_comment():
    f = _finding(slug="cityA", check="drift", msg="zero episodes")
    rows = _group_by_check([f])["drift"]
    first_seen = {"cityA": _NOW.isoformat()}
    existing = _grouped_issue(
        "drift", number=40, first_seen=first_seen, rows=rows, now=_NOW, labels=[]
    )
    calls = _run_reconcile([f], existing, now=_NOW)
    label_edit_calls = [a for a in calls if len(a) >= 2 and a[1] == "edit" and "--add-label" in a]
    comment_calls = [a for a in calls if len(a) >= 2 and a[1] == "comment"]
    assert label_edit_calls, "missing labels should be added even when body is unchanged"
    assert "--body" not in label_edit_calls[0], "label sync should not also re-edit the body"
    assert not comment_calls


def test_reconcile_grouped_no_comment_on_pure_day_count_change():
    # A "since Nd ago" display refreshing daily must not itself trigger a chatty comment --
    # only a real change in the affected-feed set should. Labels are pre-matched here so the
    # edit_calls assertion below isolates the body-change path (a label-sync edit would also
    # make edit_calls truthy, confounding the check this test exists for).
    f = _finding(slug="cityA", check="drift", msg="zero episodes")
    rows = _group_by_check([f])["drift"]
    old_now = datetime(2026, 6, 1, tzinfo=UTC)
    first_seen = {"cityA": old_now.isoformat()}
    existing = _grouped_issue(
        "drift",
        number=10,
        first_seen=first_seen,
        rows=rows,
        now=old_now,
        labels=["signal:feed-health", "type:operations", "severity:warn"],
    )
    later = datetime(2026, 6, 20, tzinfo=UTC)
    calls = _run_reconcile([f], existing, now=later)
    body_edit_calls = [a for a in calls if len(a) >= 2 and a[1] == "edit" and "--body" in a]
    comment_calls = [a for a in calls if len(a) >= 2 and a[1] == "comment"]
    assert body_edit_calls, "since-label day count changed -> body edit expected"
    assert not comment_calls, "affected-feed set unchanged -> no comment"


def test_reconcile_grouped_updates_and_comments_on_newly_affected_feed():
    f_a = _finding(slug="cityA", check="drift", msg="zero episodes")
    rows_a = _group_by_check([f_a])["drift"]
    first_seen = {"cityA": _NOW.isoformat()}
    existing = _grouped_issue("drift", number=10, first_seen=first_seen, rows=rows_a, now=_NOW)
    f_b = _finding(slug="cityB", check="drift", msg="zero episodes")
    calls = _run_reconcile([f_a, f_b], existing, now=_NOW)
    edit_calls = [a for a in calls if len(a) >= 2 and a[1] == "edit"]
    comment_calls = [a for a in calls if len(a) >= 2 and a[1] == "comment"]
    assert edit_calls
    assert comment_calls
    assert any("cityB" in " ".join(c) for c in comment_calls)


def test_reconcile_grouped_closes_when_no_feeds_remain():
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="x")}
    first_seen = {"cityA": _NOW.isoformat()}
    existing = _grouped_issue("drift", number=20, first_seen=first_seen, rows=rows, now=_NOW)
    calls = _run_reconcile([], existing, now=_NOW)
    close_calls = [a for a in calls if len(a) >= 2 and a[1] == "close"]
    assert close_calls
    assert "20" in close_calls[0]


def test_reconcile_grouped_does_not_close_when_the_run_had_no_record_store():
    """#2779 closed with "✅ Resolved — no feed currently fails this check" from a `--city`
    run whose canonical state pull restored nothing, so it never read the agenda records
    whose rows the issue still listed. Closing needs the record store the check reads."""
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="x")}
    first_seen = {"cityA": _NOW.isoformat()}
    existing = _grouped_issue("drift", number=40, first_seen=first_seen, rows=rows, now=_NOW)
    calls = _run_reconcile([], existing, now=_NOW, audited_slugs={"cityA"}, close_allowed=False)
    assert not calls, "a run that read no records must not claim the check is resolved"


def test_stale_feed_is_not_resolved_when_the_run_had_no_record_store():
    """Lifecycle checks read records too, so an empty pull cannot report a recovery (#2779)."""
    batch = _batch()
    with mock.patch.object(_mod, "_gh") as gh:
        _mod._reconcile_stale_incidents(
            [],
            dry_run=False,
            audited_slugs=None,
            feed_context=None,
            catalog=_catalog(batch),
            now=_NOW,
            close_allowed=False,
        )
    assert not gh.called
    assert "resolved" not in batch["incidents"][0]


def test_sources_with_record_store_lists_only_sources_that_were_written(tmp_path):
    (tmp_path / "sources" / "austin").mkdir(parents=True)
    (tmp_path / "sources" / "austin" / "episodes.json").write_text('{"episodes": {}}')
    (tmp_path / "sources" / "never-fetched").mkdir(parents=True)
    assert _mod._sources_with_record_store(tmp_path) == {"austin"}


def test_reconcile_grouped_does_not_close_when_only_some_feeds_clear():
    rows = {
        "cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="x"),
        "cityB": _FeedRow(slug="cityB", count=1, severity=WARN, example="y"),
    }
    first_seen = {"cityA": _NOW.isoformat(), "cityB": _NOW.isoformat()}
    existing = _grouped_issue("drift", number=21, first_seen=first_seen, rows=rows, now=_NOW)
    f_a = _finding(slug="cityA", check="drift", msg="zero episodes")
    calls = _run_reconcile([f_a], existing, now=_NOW)
    close_calls = [a for a in calls if len(a) >= 2 and a[1] == "close"]
    comment_calls = [a for a in calls if len(a) >= 2 and a[1] == "comment"]
    assert not close_calls
    assert any("cleared" in " ".join(c) and "cityB" in " ".join(c) for c in comment_calls)


def test_reconcile_grouped_unreachable_feed_is_not_cleared_or_closed():
    """A failed fetch skips every other check, so it cannot resolve them (#3302-#3304)."""
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=ERROR, example="x")}
    first_seen = {"cityA": _NOW.isoformat()}
    existing = _grouped_issue("drift", number=40, first_seen=first_seen, rows=rows, now=_NOW)
    outage = _finding(slug="cityA", check="unreachable", sev=ERROR, msg="connect failed")
    calls = _run_reconcile([outage], existing, now=_NOW, city_of={})
    assert not [a for a in calls if a[1] == "close"]
    assert not [a for a in calls if a[1] == "comment" and a[2] == "40"]  # no "cleared"


def test_reconcile_grouped_stored_data_check_clears_during_an_outage():
    """Stored-data checks still run when a fetch fails, so their rows can resolve."""
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=ERROR, example="x")}
    existing = _grouped_issue(
        "timeline-gap", number=43, first_seen={"cityA": _NOW.isoformat()}, rows=rows, now=_NOW
    )
    outage = _finding(slug="cityA", check="unreachable", sev=ERROR, msg="connect failed")
    calls = _run_reconcile([replace(outage, stored_checked=True)], existing, now=_NOW, city_of={})
    assert [a for a in calls if a[1] == "close" and a[2] == "43"]
    # Without a restored record store nothing was re-checked.
    calls = _run_reconcile([outage], existing, now=_NOW, city_of={})
    assert not [a for a in calls if a[1] == "close"]


def test_reconcile_grouped_unreachable_does_not_hold_other_feeds_open():
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="x")}
    existing = _grouped_issue(
        "drift", number=41, first_seen={"cityA": _NOW.isoformat()}, rows=rows, now=_NOW
    )
    outage = _finding(slug="cityB", check="unreachable", sev=ERROR, msg="connect failed")
    calls = _run_reconcile([outage], existing, now=_NOW, city_of={})
    assert [a for a in calls if a[1] == "close" and a[2] == "41"]


def test_reconcile_grouped_provider_keyed_rows_survive_any_failed_fetch():
    rows = {"granicus": _FeedRow(slug="granicus", count=1, severity=WARN, example="x")}
    existing = _grouped_issue(
        "view-cap", number=42, first_seen={"granicus": _NOW.isoformat()}, rows=rows, now=_NOW
    )
    outage = _finding(slug="cityA", check="unreachable", sev=ERROR, msg="connect failed")
    calls = _run_reconcile([outage], existing, now=_NOW, city_of={})
    assert not [a for a in calls if a[1] == "close"]


def test_reconcile_grouped_scoped_run_preserves_out_of_scope_feed():
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="x")}
    first_seen = {"cityA": _NOW.isoformat()}
    existing = _grouped_issue(
        "drift",
        number=30,
        first_seen=first_seen,
        rows=rows,
        now=_NOW,
        labels=["signal:feed-health", "type:operations", "severity:warn"],
    )
    # This --city run is scoped to cityB; it never re-evaluated cityA, so cityA's row must be
    # carried forward untouched (not silently cleared just because it's absent this run).
    calls = _run_reconcile([], existing, now=_NOW, audited_slugs={"cityB"}, city_of={})
    assert not calls, "an issue entirely out of a scoped run's audited slugs must not be touched"


def test_reconcile_grouped_scoped_run_preserves_error_severity_of_out_of_scope_feed():
    # If the carry-forward path downgraded cityA's recovered severity to WARN, the issue's
    # overall severity would flip from error to warn and mismatch the existing severity:error
    # label -> spurious label-edit call, even though nothing about cityA actually changed.
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=ERROR, example="boom")}
    first_seen = {"cityA": _NOW.isoformat()}
    existing = _grouped_issue(
        "drift",
        number=32,
        first_seen=first_seen,
        rows=rows,
        now=_NOW,
        labels=["signal:feed-health", "type:operations", "severity:error"],
    )
    calls = _run_reconcile([], existing, now=_NOW, audited_slugs={"cityB"}, city_of={})
    assert not calls, "out-of-scope ERROR severity must survive the carry-forward unchanged"


def test_reconcile_grouped_scoped_run_preserves_severity_beyond_display_cap(monkeypatch):
    # Same as above, but for a feed that falls past _MAX_ROWS in the *visible* table -- the
    # carry-forward path must read the hidden state block's full row map, not just what
    # _parse_prior_rows can recover from the (truncated) rendered table.
    monkeypatch.setattr(_mod, "_MAX_ROWS", 1)
    # cityA's example matches what this run's finding will produce, so cityA's row doesn't also
    # look "changed" this run -- isolating the test to cityB's out-of-scope carry-forward.
    rows = {
        "cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="zero episodes"),
        "cityB": _FeedRow(slug="cityB", count=1, severity=ERROR, example="boom"),
    }
    first_seen = {"cityA": _NOW.isoformat(), "cityB": _NOW.isoformat()}
    existing = _grouped_issue(
        "drift",
        number=33,
        first_seen=first_seen,
        rows=rows,
        now=_NOW,
        labels=["signal:feed-health", "type:operations", "severity:error"],
    )
    # cityB (ERROR, past the display cap) is out of scope; cityA (WARN, shown) is re-affirmed.
    f_a = _finding(slug="cityA", check="drift", msg="zero episodes")
    calls = _run_reconcile([f_a], existing, now=_NOW, audited_slugs={"cityA"})
    assert not calls, "cityB's ERROR severity/detail must survive the carry-forward unchanged"


def test_reconcile_grouped_scoped_run_clears_in_scope_feed():
    rows = {
        "cityA": _FeedRow(slug="cityA", count=1, severity=WARN, example="x"),
        "cityB": _FeedRow(slug="cityB", count=1, severity=WARN, example="y"),
    }
    first_seen = {"cityA": _NOW.isoformat(), "cityB": _NOW.isoformat()}
    existing = _grouped_issue(
        "drift",
        number=31,
        first_seen=first_seen,
        rows=rows,
        now=_NOW,
        labels=["signal:feed-health", "type:operations", "severity:warn"],
    )
    f_b = _finding(slug="cityB", check="drift", msg="zero episodes")
    calls = _run_reconcile([f_b], existing, now=_NOW, audited_slugs={"cityA", "cityB"})
    close_calls = [a for a in calls if len(a) >= 2 and a[1] == "close"]
    comment_calls = [a for a in calls if len(a) >= 2 and a[1] == "comment"]
    assert not close_calls
    assert any("cleared" in " ".join(c) and "cityA" in " ".join(c) for c in comment_calls)


# ---------------------------------------------------------------------------
# reconcile — per-slug (one-issue-per-(slug, check)) model, meetings-url-* only
# ---------------------------------------------------------------------------


def test_reconcile_per_slug_creates_new_issue_with_human_verification_label():
    f = _finding(
        slug="cityA",
        check="meetings-url-dead",
        msg="meetings_url returned HTTP 404: https://x.gov",
    )
    calls = _run_reconcile([f], existing_issues={}, now=_NOW)
    create_calls = [a for a in calls if len(a) >= 2 and a[1] == "create"]
    assert create_calls
    assert "needs:human-verification" in create_calls[0]


def test_reconcile_per_slug_no_action_when_unchanged():
    f = _finding(
        slug="cityA",
        check="meetings-url-dead",
        msg="meetings_url returned HTTP 404: https://x.gov",
    )
    existing = _per_slug_issue(
        f,
        number=50,
        labels=[
            "signal:feed-health",
            "type:operations",
            "severity:warn",
            "needs:human-verification",
        ],
    )
    calls = _run_reconcile([f], existing, now=_NOW)
    edit_calls = [a for a in calls if len(a) >= 2 and a[1] == "edit"]
    comment_calls = [a for a in calls if len(a) >= 2 and a[1] == "comment"]
    assert not edit_calls
    assert not comment_calls


def test_reconcile_per_slug_update_edits_body_and_posts_comment():
    f_old = _finding(
        slug="cityA",
        check="meetings-url-dead",
        msg="meetings_url returned HTTP 404: https://x.gov/old",
    )
    f_new = _finding(
        slug="cityA",
        check="meetings-url-dead",
        msg="meetings_url returned HTTP 404: https://x.gov/new",
    )
    existing = _per_slug_issue(f_old, number=51, labels=["needs:human-verification"])
    calls = _run_reconcile([f_new], existing, now=_NOW)
    edit_calls = [a for a in calls if len(a) >= 2 and a[1] == "edit"]
    comment_calls = [a for a in calls if len(a) >= 2 and a[1] == "comment"]
    assert edit_calls, "state changed -> body should be updated"
    assert comment_calls, "state changed -> comment should be posted"
    assert "51" in comment_calls[0]


def test_reconcile_per_slug_does_not_autoclose_with_needs_human_verification():
    existing = {
        _issue_key("cityA", "meetings-url-dead"): {
            "number": 77,
            "title": _title("cityA", "meetings-url-dead"),
            "body": "x",
            "labels": [{"name": "needs:human-verification"}],
        }
    }
    calls = _run_reconcile([], existing, now=_NOW)
    close_calls = [a for a in calls if len(a) >= 2 and a[1] == "close"]
    assert not close_calls, "meetings-url issues awaiting human verification must not auto-close"


def test_reconcile_per_slug_closes_after_human_verification_label_removed():
    existing = {
        _issue_key("cityA", "meetings-url-dead"): {
            "number": 77,
            "title": _title("cityA", "meetings-url-dead"),
            "body": "x",
            "labels": [],
        }
    }
    calls = _run_reconcile([], existing, now=_NOW)
    close_calls = [a for a in calls if len(a) >= 2 and a[1] == "close"]
    assert close_calls, "verified resolved meetings-url issues should close"


def test_reconcile_per_slug_closes_obsolete_inconclusive_issue():
    existing = {
        _issue_key("cityA", "meetings-url-dead"): {
            "number": 77,
            "title": _title("cityA", "meetings-url-dead"),
            "body": "meetings_url returned HTTP 403: https://x.gov/meetings",
            "labels": [{"name": "needs:human-verification"}],
        }
    }
    calls = _run_reconcile([], existing, now=_NOW)
    close_calls = [a for a in calls if len(a) >= 2 and a[1] == "close"]
    assert close_calls, "legacy 403 meetings-url issues should close under the current policy"


def test_reconcile_per_slug_scoped_run_does_not_touch_other_city_issue():
    existing = {
        _issue_key("othercity", "meetings-url-dead"): {
            "number": 5,
            "title": _title("othercity", "meetings-url-dead"),
            "body": "x",
            "labels": [],
        }
    }
    calls = _run_reconcile([], existing, now=_NOW, audited_slugs={"thiscity"})
    close_calls = [a for a in calls if len(a) >= 2 and a[1] == "close"]
    assert not close_calls, "issue for a city outside the audited scope must not be closed"


# ---------------------------------------------------------------------------
# main() plumbing
# ---------------------------------------------------------------------------


def _fake_city(slug, city_entity=None):
    """A stand-in `City` with the fields `main()`/`source_key()` read."""
    return types.SimpleNamespace(
        slug=slug,
        city_entity=city_entity,
        source_id=None,
        provider="granicus",
        source={"feed_url": f"https://{slug}.granicus.com/ViewPublisherRSS.php?view_id=1"},
    )


def test_main_pulls_canonical_state_before_auditing(monkeypatch):
    """``main()`` must pull the bucket's canonical state before running checks (not rely solely
    on whatever ``actions/cache/restore`` happened to land on) — otherwise the timeline-integrity
    check can compare an EDL and a served-duration captured at two different points in the
    pipeline's history and file a false-positive finding (see audit.yml's removed cache step)."""
    calls: list[str] = []

    monkeypatch.setattr(_mod, "load_site_config", lambda *_a, **_k: {"defaults": {}})
    monkeypatch.setattr(_mod, "load_city_configs", lambda *_a, **_k: [])
    monkeypatch.setattr(
        _mod, "pull_canonical_state", lambda *_a, **_k: calls.append("pull_canonical_state")
    )
    monkeypatch.setattr(_mod, "audit_all", lambda *_a, **_k: (calls.append("audit_all"), [])[1])
    monkeypatch.setattr(_mod, "_ensure_labels", lambda: None)
    monkeypatch.setattr(_mod, "reconcile", lambda *_a, **_k: 0)

    _mod.main(["--dry-run"])

    assert calls.index("pull_canonical_state") < calls.index("audit_all")


def test_main_builds_city_of_from_city_entity(monkeypatch, tmp_path):
    cities = [_fake_city("feedA", city_entity="cityA"), _fake_city("feedB")]
    captured: dict = {}

    monkeypatch.setattr(_mod, "load_site_config", lambda *_a, **_k: {"defaults": {}})
    monkeypatch.setattr(_mod, "load_city_configs", lambda *_a, **_k: cities)
    monkeypatch.setattr(_mod, "pull_canonical_state", lambda *_a, **_k: tmp_path)
    monkeypatch.setattr(_mod, "audit_all", lambda *_a, **_k: [])
    monkeypatch.setattr(_mod, "_ensure_labels", lambda: None)

    def _fake_reconcile(_findings, **kwargs):
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(_mod, "reconcile", _fake_reconcile)

    _mod.main(["--dry-run"])

    assert captured["city_of"] == {"feedA": "cityA", "feedB": "feedB"}


def test_main_allows_closing_only_when_the_record_store_was_restored(monkeypatch, tmp_path):
    """#2779: the run that closed `agenda-quality` restored no canonical state, so it read no
    records at all and still reported "no feed currently fails this check"."""
    cities = [_fake_city("feedA", city_entity="cityA")]
    captured: dict = {}

    monkeypatch.setattr(_mod, "load_site_config", lambda *_a, **_k: {"defaults": {}})
    monkeypatch.setattr(_mod, "load_city_configs", lambda *_a, **_k: cities)
    monkeypatch.setattr(_mod, "pull_canonical_state", lambda *_a, **_k: tmp_path)
    monkeypatch.setattr(_mod, "audit_all", lambda *_a, **_k: [])
    monkeypatch.setattr(_mod, "_ensure_labels", lambda: None)

    def _fake_reconcile(_findings, **kwargs):
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(_mod, "reconcile", _fake_reconcile)

    _mod.main(["--dry-run"])
    assert captured["close_allowed"] is False  # an empty state dir is not "all clear"

    store = tmp_path / "sources" / _mod.source_key(cities[0])
    store.mkdir(parents=True)
    (store / "episodes.json").write_text('{"episodes": {}}')

    _mod.main(["--dry-run"])
    assert captured["close_allowed"] is True


def test_pull_canonical_state_degrades_gracefully_when_bucket_unavailable(monkeypatch, tmp_path):
    """If B2 secrets are absent/invalid or the bucket is unreachable, the audit must keep running
    against whatever state is already on disk rather than crashing — the old actions/cache step
    degraded silently on a cache miss, and the bucket pull must preserve that, not regress to a
    hard failure that takes down unrelated checks (e.g. GH issue reconciliation) too."""
    from citypods import state as state_mod

    monkeypatch.setattr(state_mod, "resolve_state_dir", lambda *_a, **_k: tmp_path)

    def _boom(*_a, **_k):
        raise ValueError("Invalid endpoint: ")

    monkeypatch.setattr(state_mod, "make_storage", _boom)

    result = state_mod.pull_canonical_state({}, "docs")

    assert result == tmp_path


# ---------------------------------------------------------------------------
# Automated remedy dispatch: creation/new-row hooks + _dispatch_remedy_workflow
# ---------------------------------------------------------------------------


def test_reconcile_grouped_create_fires_on_issue_created_with_the_new_number():
    fired: list[tuple[str, int]] = []
    calls = _run_reconcile(
        [_finding(slug="testcity", check="unexpected-body")],
        {},
        now=_NOW,
        on_issue_created=lambda check, number: fired.append((check, number)),
    )
    assert ("issue", "create") in [c[:2] for c in calls]
    assert len(fired) == 1
    check, number = fired[0]
    assert check == "unexpected-body"
    assert isinstance(number, int)


def test_reconcile_grouped_update_does_not_fire_on_issue_created():
    """A detail-only change on an existing table row is not a new remediation trigger."""
    existing = _grouped_issue(
        "unexpected-body", number=1231, first_seen={"testcity": _NOW.isoformat()}
    )
    fired: list[tuple[str, int]] = []
    calls = _run_reconcile(
        [_finding(slug="testcity", check="unexpected-body", msg="a different message now")],
        existing,
        now=_NOW,
        on_issue_created=lambda check, number: fired.append((check, number)),
    )
    assert ("issue", "edit") in [c[:2] for c in calls]
    assert ("issue", "create") not in [c[:2] for c in calls]
    assert fired == []


def test_reconcile_grouped_update_fires_on_new_unexpected_body_row():
    existing = _grouped_issue(
        "unexpected-body",
        number=1231,
        first_seen={"cityA": _NOW.isoformat()},
    )
    fired: list[tuple[str, int]] = []
    calls = _run_reconcile(
        [
            _finding(slug="cityA", check="unexpected-body"),
            _finding(slug="cityB", check="unexpected-body"),
        ],
        existing,
        now=_NOW,
        on_new_rows=lambda check, number: fired.append((check, number)),
    )
    assert ("issue", "edit") in [c[:2] for c in calls]
    assert fired == [("unexpected-body", 1231)]


def test_reconcile_grouped_new_row_hook_reports_other_checks_for_caller_filtering():
    existing = _grouped_issue(
        "drift",
        number=1231,
        first_seen={"cityA": _NOW.isoformat()},
    )
    fired: list[tuple[str, int]] = []
    _run_reconcile(
        [
            _finding(slug="cityA", check="drift"),
            _finding(slug="cityB", check="drift"),
        ],
        existing,
        now=_NOW,
        on_new_rows=lambda check, number: fired.append((check, number)),
    )
    assert fired == [("drift", 1231)]


def test_reconcile_grouped_only_fires_for_the_check_that_was_created():
    """Two different consolidated checks create in the same run; only the matching one fires."""
    fired: list[tuple[str, int]] = []
    _run_reconcile(
        [
            _finding(slug="testcity", check="unexpected-body"),
            _finding(slug="othercity", check="empty-feed"),
        ],
        {},
        now=_NOW,
        on_issue_created=lambda check, number: fired.append((check, number)),
    )
    assert {check for check, _ in fired} == {"unexpected-body", "empty-feed"}
    assert len(fired) == 2  # each check's own creation fires independently


def test_reconcile_grouped_dry_run_never_fires_on_issue_created_or_calls_gh():
    """Dry-run must stay a pure preview: no gh call, and therefore nothing to report a number
    for -- calling the real function directly since `_run_reconcile` hardcodes dry_run=False."""
    fired: list[tuple[str, int]] = []
    gh_calls: list[tuple] = []
    with mock.patch.object(_mod, "_gh", side_effect=lambda *a, **k: gh_calls.append(a)):
        _reconcile_grouped(
            [_finding(slug="testcity", check="unexpected-body")],
            dry_run=True,
            audited_slugs=None,
            city_of={},
            feed_context=None,
            existing={},
            now=_NOW,
            on_issue_created=lambda check, number: fired.append((check, number)),
            on_new_rows=lambda check, number: fired.append((check, number)),
        )
    assert gh_calls == []
    assert fired == []


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/BashfulBits/city-meeting-podcasts/issues/1238\n", 1238),
        ("https://github.com/BashfulBits/city-meeting-podcasts/issues/1", 1),
        ("", None),
        ("not a url", None),
        ("https://github.com/x/y/issues/abc", None),
    ],
)
def test_issue_number_from_url(url, expected):
    assert _issue_number_from_url(url) == expected


def test_dispatch_remedy_workflow_invokes_gh_workflow_run():
    calls: list[tuple] = []
    with mock.patch.object(_mod, "_gh", side_effect=lambda *a, **k: calls.append(a) or ""):
        _dispatch_remedy_workflow(1238, github_repo="test/repo")
    assert calls == [
        (
            "workflow",
            "run",
            "remedy-unexpected-bodies.yml",
            "--repo",
            "test/repo",
            "-f",
            "issue=1238",
            "-f",
            "apply=true",
        )
    ]


def test_dispatch_remedy_workflow_is_best_effort_on_gh_failure(capsys):
    """A dispatch failure must not propagate -- the issue is already correctly filed regardless
    of whether the follow-up automation could be kicked off."""

    def _boom(*_a, **_k):
        raise RuntimeError("gh workflow run failed: not found")

    with mock.patch.object(_mod, "_gh", side_effect=_boom):
        _dispatch_remedy_workflow(1238, github_repo="test/repo")  # must not raise
    assert "failed to dispatch" in capsys.readouterr().err


def test_dispatch_remedy_workflow_warns_without_github_repo(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    calls: list[tuple] = []
    with mock.patch.object(_mod, "_gh", side_effect=lambda *a, **k: calls.append(a) or ""):
        _dispatch_remedy_workflow(1238, github_repo=None)
    assert calls == []
    assert "GITHUB_REPOSITORY unset" in capsys.readouterr().err


def test_resolve_affected_sources_success():
    body = (
        "Some issue text\n"
        "<!-- citypods:feed-health:state\n"
        '{"first_seen": {"dallas-city-council": "2026-09-01"}, '
        '"rows": {"denton-city-council": {}}}\n'
        "-->\n"
    )
    payload = _mod.json.dumps({"body": body})
    with mock.patch.object(_mod, "_gh", return_value=payload):
        slugs = _resolve_affected_sources(1238, github_repo="test/repo")
    assert slugs == {"dallas-city-council", "denton-city-council"}


def test_resolve_affected_sources_failure_returns_none(capsys):
    def _boom(*_a, **_k):
        raise RuntimeError("gh issue view failed: not found")

    with mock.patch.object(_mod, "_gh", side_effect=_boom):
        slugs = _resolve_affected_sources(1238, github_repo="test/repo")
    assert slugs is None
    assert "failed to fetch issue #1238 state" in capsys.readouterr().err


def test_resolve_affected_sources_missing_or_invalid_state():
    with mock.patch.object(_mod, "_gh", return_value=_mod.json.dumps({"body": "No state marker"})):
        slugs = _resolve_affected_sources(1238, github_repo="test/repo")
    assert slugs is None

    with mock.patch.object(_mod, "_gh", return_value=_mod.json.dumps({"body": ""})):
        slugs = _resolve_affected_sources(1238, github_repo="test/repo")
    assert slugs is None


def test_main_issue_without_evidence_scopes_cities(monkeypatch):
    from citypods.models import City

    city1 = City(
        slug="dallas-city-council",
        provider="granicus",
        source={"feed_url": "u1"},
        podcast_title="D1",
        podcast_author="Dallas",
        podcast_email="",
        podcast_description="",
    )
    city2 = City(
        slug="other-city",
        provider="granicus",
        source={"feed_url": "u2"},
        podcast_title="O1",
        podcast_author="Other",
        podcast_email="",
        podcast_description="",
    )

    monkeypatch.setattr(_mod, "load_site_config", lambda *_: {})
    monkeypatch.setattr(_mod, "load_city_configs", lambda *_: [city1, city2])
    monkeypatch.setattr(_mod, "pull_canonical_state", lambda *_: "docs")
    monkeypatch.setattr(_mod, "_resolve_affected_sources", lambda *_, **__: {"dallas-city-council"})

    audited_cities: list[City] = []
    monkeypatch.setattr(
        _mod,
        "audit_all",
        lambda cities, **kwargs: audited_cities.extend(cities) or [],
    )
    reconciled: dict = {}
    monkeypatch.setattr(_mod, "reconcile", lambda *args, **kwargs: reconciled.update(kwargs))

    res = _mod.main(["--issue", "1238", "--dry-run"])
    # Only the audited feeds' rows may be updated or closed.
    assert reconciled["audited_slugs"] == {"dallas-city-council"}
    assert res == 0
    assert len(audited_cities) == 1
    assert audited_cities[0].slug == "dallas-city-council"


def test_main_issue_without_evidence_unresolvable_errors(monkeypatch):
    monkeypatch.setattr(_mod, "load_site_config", lambda *_: {})
    monkeypatch.setattr(_mod, "load_city_configs", lambda *_: [])
    monkeypatch.setattr(_mod, "_resolve_affected_sources", lambda *_, **__: None)

    with pytest.raises(SystemExit):
        _mod.main(["--issue", "1238"])


def test_body_coverage_cli_never_syncs_state_or_reconciles(monkeypatch, tmp_path, capsys):
    import json

    def forbidden(*args, **kwargs):
        raise AssertionError("coverage report must not sync state or write GitHub")

    monkeypatch.setattr(_mod, "pull_canonical_state", forbidden)
    monkeypatch.setattr(_mod, "reconcile", forbidden)
    monkeypatch.setattr(_mod, "load_site_config", lambda path: {"state_dir": str(tmp_path)})
    monkeypatch.setattr(_mod, "load_city_configs", lambda *args: [])

    def audit(cities, **kwargs):
        assert kwargs["body_coverage_only"] is True
        kwargs["body_coverage_evidence"].append(
            {
                "source_key": "source",
                "city": "city",
                "completeness": "unknown",
                "observations": [],
                "rows": [],
                "diagnostics": [],
                "totals": {"rows": 0},
            }
        )
        return []

    monkeypatch.setattr(_mod, "audit_all", audit)
    path = tmp_path / "coverage.json"
    assert _mod.main(["--body-coverage-report", str(path)]) == 0
    report = json.loads(path.read_text())
    assert report["sources"][0]["completeness"] == "unknown"
    assert report["schema_version"] == 1
    diagnostic = report["sources"][0]["diagnostics"][0]
    assert str(tmp_path) in diagnostic
    assert "canonical state was not synchronized" in diagnostic
    assert "may omit retained history" in diagnostic
    assert "completeness remains unknown" in diagnostic
    assert diagnostic in capsys.readouterr().out
    assert len(report["material_hash"]) == 64
    with pytest.raises(SystemExit):
        _mod.main(["--body-coverage-report", str(path), "--persist-timeline-integrity"])


def test_local_decision_comparison_never_loads_config_or_runs_audit(monkeypatch, tmp_path):
    import json

    from tests.test_remedy_ledger import comparison_fixture

    def forbidden(*args, **kwargs):
        raise AssertionError("local comparison must not call production services")

    for name in (
        "load_site_config",
        "load_city_configs",
        "audit_all",
        "pull_canonical_state",
        "make_storage",
        "reconcile",
    ):
        monkeypatch.setattr(_mod, name, forbidden)
    payload, case, _, evidence = comparison_fixture()
    input_path, output_path = tmp_path / "input.json", tmp_path / "report.json"
    bundle = dict(
        schema_version=1,
        coverage=[case],
        events=[payload],
        evidence=evidence,
        config_hash="b" * 64,
        policy_hash="c" * 64,
    )
    original = json.dumps(bundle)
    input_path.write_text(original)
    args = [
        "--decision-comparison-input",
        str(input_path),
        "--decision-comparison-report",
        str(output_path),
    ]
    assert _mod.main(args) == 0
    report = json.loads(output_path.read_text())
    assert report["rows"][0]["outcome"] == "unchanged"
    assert not report["rows"][0]["review_required"]
    assert input_path.read_text() == original
    with pytest.raises(SystemExit):
        _mod.main(args + ["--dry-run"])
    with pytest.raises(SystemExit):
        _mod.main(["--decision-comparison-input", str(input_path)])
    with pytest.raises(SystemExit):
        _mod.main(
            [
                "--decision-comparison-input",
                str(input_path),
                "--decision-comparison-report",
                str(input_path),
            ]
        )
    previous_report = output_path.read_text()

    def failed_replace(source, destination):
        assert destination == output_path
        assert source.parent == output_path.parent
        assert json.loads(source.read_text())["rows"][0]["outcome"] == "unchanged"
        assert output_path.read_text() == previous_report
        raise OSError("simulated publication failure")

    with monkeypatch.context() as context:
        context.setattr(_mod.os, "replace", failed_replace)
        with pytest.raises(OSError, match="simulated publication failure"):
            _mod.main(args)
    assert output_path.read_text() == previous_report
    assert set(tmp_path.iterdir()) == {input_path, output_path}
    input_path.write_text('{"schema_version":1,"schema_version":1}')
    with pytest.raises(ValueError, match="duplicate"):
        _mod.main(args)


def _evidence_run(monkeypatch, tmp_path, findings):
    monkeypatch.setattr(_mod, "pull_canonical_state", lambda *a, **k: tmp_path)
    monkeypatch.setattr(_mod, "load_site_config", lambda path: {"state_dir": str(tmp_path)})
    monkeypatch.setattr(_mod, "load_city_configs", lambda *args: [])
    monkeypatch.setattr(_mod, "audit_all", lambda cities, **kwargs: findings)
    return _mod.main(["--dry-run", "--unexpected-body-evidence", str(tmp_path / "evidence.json")])


def test_unexpected_body_evidence_fails_closed_on_unreachable_source(monkeypatch, tmp_path, capsys):
    """Zero bundles from an unreachable provider is not proof of no unexpected bodies (#2280)."""
    finding = _mod.Finding("down-feed", "unreachable", _mod.ERROR, "403 from provider")
    assert _evidence_run(monkeypatch, tmp_path, [finding]) == 3
    assert "INCOMPLETE" in capsys.readouterr().err
    assert (tmp_path / "evidence.json").exists()


def test_unexpected_body_evidence_succeeds_when_all_sources_reachable(monkeypatch, tmp_path):
    assert _evidence_run(monkeypatch, tmp_path, []) == 0


def test_render_grouped_body_stays_under_github_body_limit_with_many_long_rows():
    """A check failing on hundreds of feeds must not exceed GitHub's issue body limit (#2280)."""
    n = 1500
    rows = {
        f"city{i:04d}": _FeedRow(slug=f"city{i:04d}", count=2, severity=WARN, example="x" * 500)
        for i in range(n)
    }
    first_seen = {slug: _NOW.isoformat() for slug in rows}
    body = _render_grouped_body(
        "agenda-quality",
        rows=rows,
        first_seen=first_seen,
        city_of={},
        feed_context=None,
        severity=WARN,
        now=_NOW,
    )
    assert len(body) <= 65536
    state = _mod._parse_state(body)
    assert state["first_seen"]  # the displayed feeds keep their first-seen stamps


def test_confirmation_gate_holds_first_bad_run_then_passes():
    from datetime import timedelta

    from citypods.audit_confirm import apply_confirmation

    now = datetime(2026, 12, 13, tzinfo=UTC)
    f = Finding("a", "media-too-large", ERROR, "x")
    other = Finding("a", "stale", ERROR, "y")
    passed, pending, held = apply_confirmation([f, other], {}, now=now)
    assert passed == [other] and held == [f]
    # Same-day rerun does not count as a second run.
    passed, pending2, held = apply_confirmation([f], pending, now=now + timedelta(hours=1))
    assert held == [f] and pending2 == pending
    # A day later it opens.
    passed, _, held = apply_confirmation([f], pending, now=now + timedelta(days=1))
    assert passed == [f] and not held


def test_confirmation_gate_forgets_cleared_and_respects_open_issue():
    from citypods.audit_confirm import apply_confirmation

    now = datetime(2026, 12, 13, tzinfo=UTC)
    f = Finding("a", "drift", WARN, "x")
    _, pending, _ = apply_confirmation([f], {}, now=now)
    _, cleared, _ = apply_confirmation([], pending, now=now)
    assert cleared == {}
    passed, _, held = apply_confirmation([f], {}, now=now, checks_with_open_issue={"drift"})
    assert passed == [f] and not held


def test_confirmation_gate_preserves_unobserved_entries_and_fixes_bad_stamps():
    from citypods.audit_confirm import apply_confirmation

    now = datetime(2026, 12, 13, tzinfo=UTC)
    prior = {
        "dead-enclosure|a": "2026-12-01T00:00:00+00:00",
        "drift|b": "2026-12-01T00:00:00+00:00",
        "drift|c": "garbage",
    }
    f = Finding("c", "drift", WARN, "x")
    # enclosures not run this time; only feed "c" audited.
    passed, new, held = apply_confirmation(
        [f], prior, now=now, audited_slugs={"c"}, skipped_checks={"dead-enclosure"}
    )
    assert new["dead-enclosure|a"] == prior["dead-enclosure|a"]
    assert new["drift|b"] == prior["drift|b"]
    assert new["drift|c"] == now.isoformat() and held == [f]


def test_confirmation_keeps_pending_clock_for_unreachable_feeds():
    pending = {
        "drift|cityA": "2026-07-01T00:00:00+00:00",
        "view-cap|granicus": "2026-07-01T00:00:00+00:00",
        "drift|cityB": "2026-07-01T00:00:00+00:00",
    }
    outage = _finding(slug="cityA", check="unreachable", sev=ERROR, msg="connect failed")
    _, new_pending, _ = _mod.apply_confirmation(
        [outage], pending, now=_NOW, unevaluated_slugs={"cityA"}
    )
    assert set(new_pending) == {"drift|cityA", "view-cap|granicus"}


def test_audit_workflow_scopes_repairs_and_never_cancels_a_running_audit():
    import yaml

    path = Path(__file__).resolve().parents[1] / ".github/workflows/audit.yml"
    text = path.read_text()
    workflow = yaml.safe_load(text)
    assert "issue" in workflow[True]["workflow_dispatch"]["inputs"]
    assert workflow["concurrency"]["cancel-in-progress"] is False
    assert 'args+=(--issue "$ISSUE_INPUT")' in text


def test_reconcile_grouped_scoped_run_keeps_and_adds_provider_keyed_rows():
    rows = {"granicus": _FeedRow(slug="granicus", count=1, severity=WARN, example="all feeds")}
    existing = _grouped_issue(
        "view-cap",
        number=43,
        first_seen={"granicus": _NOW.isoformat()},
        rows=rows,
        now=_NOW,
        labels=["signal:feed-health", "type:operations", "severity:warn"],
    )
    partial = _finding(slug="granicus", check="view-cap", msg="only cityA")
    calls = _run_reconcile([partial], existing, now=_NOW, audited_slugs={"cityA"}, city_of={})
    assert not calls, "a partial view must not rewrite or close the provider row"

    added = _finding(slug="swagit", check="view-cap", msg="cityA")
    calls = _run_reconcile([added], existing, now=_NOW, audited_slugs={"cityA"}, city_of={})
    body = next(a for a in calls if a[1] == "edit" and "--body" in a)
    body = body[body.index("--body") + 1]
    assert "granicus" in body and "all feeds" in body and "swagit" in body


def test_reconcile_grouped_leaves_a_check_this_run_did_not_evaluate():
    rows = {"cityA": _FeedRow(slug="cityA", count=1, severity=ERROR, example="x")}
    existing = _grouped_issue(
        "dead-enclosure", number=45, first_seen={"cityA": _NOW.isoformat()}, rows=rows, now=_NOW
    )
    calls = _run_reconcile([], existing, now=_NOW, city_of={}, skipped_checks={"dead-enclosure"})
    assert not calls


@pytest.mark.parametrize("check", ["deferred-audio", "dead-audio"])
def test_reconcile_grouped_scoped_run_leaves_catalog_totals(check):
    rows = {"(all)": _FeedRow(slug="(all)", count=1, severity=WARN, example="658 episodes")}
    existing = _grouped_issue(
        check, number=44, first_seen={"(all)": _NOW.isoformat()}, rows=rows, now=_NOW
    )
    partial = _finding(slug="(all)", check=check, msg="23 episodes")
    calls = _run_reconcile([partial], existing, now=_NOW, audited_slugs={"cityA"}, city_of={})
    assert not [a for a in calls if "23 episodes" in " ".join(a) or a[1] == "close"]
    calls = _run_reconcile([partial], {}, now=_NOW, audited_slugs={"cityA"}, city_of={})
    assert not [a for a in calls if a[1] == "create"], "a partial total must not be filed"


class _Bucket:
    def __init__(self, *, broken=False):
        self.objects: dict[str, bytes] = {}
        self.broken = broken

    def list_objects(self, prefix):
        if self.broken:
            raise OSError("bucket unavailable")
        return [(key, len(data)) for key, data in self.objects.items() if key.startswith(prefix)]

    def get_file(self, key, dest):
        dest.write_bytes(self.objects[key])
        return True

    def put_file(self, key, source, content_type):
        self.objects[key] = source.read_bytes()


def test_confirmation_state_round_trips_through_storage():
    from citypods.audit_confirm import load_pending, save_pending

    bucket = _Bucket()
    assert load_pending(bucket) == {}
    save_pending(bucket, {"drift|a": "2026-12-13T00:00:00+00:00"})
    assert load_pending(bucket) == {"drift|a": "2026-12-13T00:00:00+00:00"}


def test_confirmation_state_unreadable_is_none_and_corrupt_is_empty():
    from citypods.audit_confirm import STATE_KEY, load_pending

    assert load_pending(_Bucket(broken=True)) is None
    bucket = _Bucket()
    bucket.objects[STATE_KEY] = b"not json"
    assert load_pending(bucket) == {}


def test_confirmation_state_failed_save_does_not_raise():
    from citypods.audit_confirm import save_pending

    class _ReadOnly(_Bucket):
        def put_file(self, key, source, content_type):
            raise OSError("upload refused")

    save_pending(_ReadOnly(), {"drift|a": "2026-12-13T00:00:00+00:00"})


def test_grouped_body_keeps_a_findings_detail_through_a_scoped_run():
    detail = "| Error code | Source |\n|---|---|\n| `truncated` | `testcity` |"
    finding = Finding("(all)", "deferred-audio", WARN, "1 episode(s)", detail=detail)
    rows = _group_by_check([finding])["deferred-audio"]
    body = _render_grouped_body(
        "deferred-audio",
        rows=rows,
        first_seen={"(all)": "2026-12-01T00:00:00+00:00"},
        city_of={},
        feed_context=None,
        severity=WARN,
        now=datetime(2026, 12, 2, tzinfo=UTC),
    )

    assert f"### Detail\n\n{detail}" in body
    assert _mod._parse_state_rows(_mod._parse_state(body))["(all)"].detail == detail
