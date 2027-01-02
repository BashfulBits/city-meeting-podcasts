"""Tests for the pure feed-health checks and the audit_city orchestrator."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from citypods.audit import (
    AGENDA_SETTLED_CHECK,
    MEMBERSHIP_SOURCE_EMPTY_CHECK,
    WARN,
    ArchiveDiff,
    Finding,
    _SharedListing,
    aggregate_view_cap_findings,
    audio_failure_is_backlog,
    audit_all,
    audit_city,
    check_agenda_quality,
    check_dead_audio_aggregate,
    check_deferred_audio_aggregate,
    check_dormant_resumed,
    check_empty,
    check_meetings_url,
    check_membership_sources,
    check_provider_error_rates,
    check_rehost_backlog,
    check_roster_quality,
    check_settled_agenda,
    check_staleness,
    check_unexpected_bodies,
    check_view_cap,
    compute_archive_diff,
    count_audio_failure_codes,
    count_audio_failures,
    open_audio_breakdown,
    open_audio_examples,
    unique_audio_records,
)
from citypods.bodies import BodyInclusion
from citypods.membership import MembershipRecord, MembershipSourceResult
from citypods.models import Episode, FeedLifecycle
from citypods.providers.base import ProviderError
from citypods.records import AUDIO_HANDLING_REVISION, audio_retry_stalled
from citypods.security import MediaSourceTooLargeError

NOW = datetime(2026, 5, 30, tzinfo=UTC)


def _ep(days_ago, guid=None, kind="direct", url="https://x/a.mp4", hosted=None):
    d = NOW - timedelta(days=days_ago)
    e = Episode(
        guid=guid or f"g{days_ago}",
        title="City Council",
        published=d,
        video_url=url,
        media_kind=kind,
        body="City Council",
    )
    e.hosted_audio_url = hosted
    return e


def _diff(fetched=5, archived=5, materialized=5, dropped=0, backlog=0):
    return ArchiveDiff(
        fetched=fetched,
        archived=archived,
        materialized=materialized,
        dropped=dropped,
        backlog=backlog,
    )


# ---------------------------------------------------------------------------
# check_empty — three-way triage (issue #109)
# ---------------------------------------------------------------------------


def test_check_empty_no_diff_baseline():
    assert check_empty("s", [], 3).check == "drift"
    assert check_empty("s", [_ep(1), _ep(8)], 3).check == "empty"
    assert check_empty("s", [_ep(1), _ep(8), _ep(15)], 3) is None


def test_check_agenda_quality_requires_repeated_rejection():
    records = {
        f"u{i}": {
            "uid": f"u{i}",
            "title": f"Meeting {i}",
            "body": "City Council",
            "agenda_text": {
                "quality": {
                    "status": "rejected",
                    "reason": "ambiguous-native-and-ocr",
                    "assessment_attempts": 3,
                    "source_url": (
                        "https://user:password@example.test/agenda.pdf?"
                        "X-Amz-Signature=secret#page=1"
                    ),
                }
            },
        }
        for i in range(3)
    }
    finding = check_agenda_quality("council", records, body="City Council")
    assert finding is not None
    assert finding.check == "agenda-quality"
    assert "3 of 3" in finding.message
    assert "source=https://example.test/agenda.pdf" in finding.message
    assert "X-Amz-Signature" not in finding.message
    assert "password@" not in finding.message
    assert "body=City Council" in finding.message


def test_check_agenda_quality_suppresses_one_off_rejection():
    records = {
        "u1": {
            "uid": "u1",
            "body": "City Council",
            "agenda_text": {
                "quality": {
                    "status": "rejected",
                    "reason": "ambiguous-native-and-ocr",
                    "assessment_attempts": 1,
                }
            },
        }
    }
    assert check_agenda_quality("council", records, body="City Council") is None


def test_check_agenda_quality_alerts_for_one_episode_after_three_attempts():
    records = {
        "u1": {
            "uid": "u1",
            "body": "City Council",
            "agenda_text": {
                "quality": {
                    "status": "rejected",
                    "reason": "ocr-unavailable",
                    "assessment_attempts": 3,
                    "source_url": "https://example.test/agenda.pdf",
                }
            },
        }
    }
    finding = check_agenda_quality("council", records, body="City Council")
    assert finding is not None
    assert "1 of 1" in finding.message


def test_check_agenda_quality_preserves_active_artifact_but_alerts_on_last_rejection():
    records = {
        "u1": {
            "uid": "u1",
            "body": "City Council",
            "agenda_text": {
                "quality": {
                    "status": "accepted",
                    "eligibility": "agenda",
                    "assessment_attempts": 0,
                    "source_url": "https://example.test/good.pdf",
                    "last_assessment": {
                        "status": "rejected",
                        "reason": "ambiguous-native-and-ocr",
                        "assessment_attempts": 3,
                        "source_url": "https://example.test/shell.pdf?token=secret",
                    },
                }
            },
        }
    }
    finding = check_agenda_quality("council", records, body="City Council")
    assert finding is not None
    assert "source=https://example.test/shell.pdf" in finding.message
    assert "token=secret" not in finding.message


def test_check_agenda_quality_applies_body_inclusions():
    records = {
        "included": {
            "uid": "included",
            "guid": "included",
            "body": "Other Body",
            "agenda_text": {
                "quality": {
                    "status": "rejected",
                    "reason": "ambiguous-native-and-ocr",
                    "assessment_attempts": 3,
                }
            },
        },
        "excluded": {
            "uid": "excluded",
            "guid": "excluded",
            "body": "Other Body",
            "agenda_text": {
                "quality": {
                    "status": "rejected",
                    "reason": "ambiguous-native-and-ocr",
                    "assessment_attempts": 3,
                }
            },
        },
    }
    finding = check_agenda_quality(
        "council",
        records,
        inclusions=(BodyInclusion("included", "City Council"),),
    )
    assert finding is not None
    assert "uid=included" in finding.message
    assert "uid=excluded" not in finding.message


def test_check_agenda_quality_ignores_stale_assessment_history():
    records = {
        "u1": {
            "uid": "u1",
            "body": "City Council",
            "agenda_text": {
                "quality": {
                    "status": "rejected",
                    "reason": "ambiguous-native-and-ocr",
                    "assessment_attempts": 3,
                    "last_seen": (NOW - timedelta(days=91)).isoformat(),
                }
            },
        }
    }
    assert check_agenda_quality("council", records, body="City Council", now=NOW) is None


def test_check_empty_suppresses_drift_when_archive_has_materialized_episodes():
    # (b) Provider window empty but archive has hosted audio → expected, suppress.
    big_diff = _diff(fetched=0, archived=10, materialized=10, dropped=10)
    assert check_empty("s", [], 3, diff=big_diff) is None


def test_check_empty_suppresses_sparse_window_when_archive_meets_bar():
    # (a/b) Only 1 in window but 5 in archive → transient, suppress.
    assert check_empty("s", [_ep(1)], 3, diff=_diff(fetched=1, archived=5, materialized=5)) is None


def test_check_empty_files_genuine_regression():
    # (c) Both provider and archive are empty → real problem, file.
    f = check_empty("s", [], 3, diff=_diff(fetched=0, archived=0, materialized=0))
    assert f is not None and f.check == "drift"
    assert "fetched=0" in f.message and "inferred:" in f.message


def test_check_empty_message_includes_counts_and_cause():
    f = check_empty("s", [_ep(1)], 3, diff=_diff(fetched=1, archived=2, materialized=0, backlog=1))
    assert f is not None  # archive < min_meetings, so still files
    assert "fetched=1" in f.message
    assert "inferred:" in f.message


def test_check_membership_sources_flags_a_zero_row_source():
    outcomes = [
        MembershipSourceResult("citycouncil", "https://example.gov/council"),
        MembershipSourceResult(
            "legistar",
            "client=demo",
            rows=(MembershipRecord(body="City Council", full_name="Pat Lee"),),
        ),
    ]
    finding = check_membership_sources("demo-tx-council", outcomes)
    assert finding is not None
    assert finding.slug == "demo-tx-council"
    assert finding.check == MEMBERSHIP_SOURCE_EMPTY_CHECK
    assert finding.severity == WARN
    assert "citycouncil" in finding.message
    assert "https://example.gov/council" in finding.message
    assert "returned 0 rows" in finding.message
    assert "legistar" not in finding.message


def test_check_membership_sources_passes_nonempty_sources_and_reports_errors():
    ok = MembershipSourceResult(
        "citycouncil",
        "https://example.gov/council",
        rows=(MembershipRecord(body="City Council", full_name="Pat Lee"),),
    )
    assert check_membership_sources("demo-tx-council", [ok]) is None

    failed = MembershipSourceResult(
        "citycouncil",
        "https://example.gov/council",
        error="ProviderError: 503",
    )
    finding = check_membership_sources("demo-tx-council", [failed])
    assert finding is not None
    assert "error=ProviderError: 503" in finding.message


# ---------------------------------------------------------------------------
# check_staleness — archive_newest correction (issue #109)
# ---------------------------------------------------------------------------


def test_check_staleness_flags_overdue_feed_against_own_cadence():
    # Weekly cadence but newest is 60 days old -> stale.
    eps = [_ep(60), _ep(67), _ep(74), _ep(81), _ep(88)]
    f = check_staleness("s", eps, NOW)
    assert f is not None and f.check == "stale"


def test_check_staleness_ignores_healthy_and_low_sample_feeds():
    weekly = [_ep(2), _ep(9), _ep(16), _ep(23), _ep(30)]
    assert check_staleness("s", weekly, NOW) is None
    assert check_staleness("s", [_ep(400), _ep(800)], NOW) is None  # too few samples


def test_check_staleness_allows_five_intervals_for_biweekly_feed():
    # Five 14-day intervals gives a 70-day threshold; a 69-day-old feed is still within it.
    healthy = [_ep(69), _ep(83), _ep(97), _ep(111), _ep(125)]
    assert check_staleness("s", healthy, NOW) is None

    overdue = [_ep(71), _ep(85), _ep(99), _ep(113), _ep(127)]
    assert check_staleness("s", overdue, NOW) is not None


def test_check_staleness_uses_longer_absolute_floor_for_weekly_feed():
    # Five weekly intervals would be 35 days, so the 45-day floor controls the threshold.
    healthy = [_ep(44), _ep(51), _ep(58), _ep(65), _ep(72)]
    assert check_staleness("s", healthy, NOW) is None

    overdue = [_ep(46), _ep(53), _ep(60), _ep(67), _ep(74)]
    assert check_staleness("s", overdue, NOW) is not None


def test_check_staleness_floor_suppresses_bursty_false_positive():
    # Several same-day meetings -> near-zero median cadence; a normal 10-day gap since the
    # last one must NOT flag (the absolute floor dominates the tiny median).
    bursty = [_ep(10, "a"), _ep(10, "b"), _ep(11, "c"), _ep(11, "d"), _ep(12, "e")]
    assert check_staleness("s", bursty, NOW) is None


def test_check_staleness_suppressed_by_archive_newest():
    # Provider window shows old episodes (looks stale), but archive has a recent one.
    # archive_newest = 2 days ago → not actually stale.
    eps = [_ep(60), _ep(67), _ep(74), _ep(81), _ep(88)]
    recent = NOW - timedelta(days=2)
    assert check_staleness("s", eps, NOW, archive_newest=recent) is None


def test_check_staleness_still_fires_when_archive_newest_also_old():
    eps = [_ep(60), _ep(67), _ep(74), _ep(81), _ep(88)]
    still_old = NOW - timedelta(days=55)
    f = check_staleness("s", eps, NOW, archive_newest=still_old)
    assert f is not None and f.check == "stale"


# ---------------------------------------------------------------------------
# check_view_cap / check_rehost_backlog (unchanged behaviour)
# ---------------------------------------------------------------------------


def test_check_view_cap():
    assert check_view_cap("s", [100]).check == "view-cap"
    assert check_view_cap("s", [42, 100, 7]).check == "view-cap"
    assert check_view_cap("s", [42, 7]) is None


def test_aggregate_view_cap_findings_groups_by_provider():
    findings = [
        Finding("fort-worth-tx-city-council", "view-cap", WARN, "5 view(s) at the 100-item cap"),
        Finding("arlington-tx-council", "view-cap", WARN, "1 view(s) at the 100-item cap"),
        Finding("gainesville-tx", "empty", WARN, "only 1 episode"),
    ]

    aggregated = aggregate_view_cap_findings(
        findings,
        {
            "fort-worth-tx-city-council": ("granicus", "fort-worth-tx"),
            "arlington-tx-council": ("granicus", "arlington-tx"),
        },
    )

    assert [f.check for f in aggregated] == ["empty", "view-cap"]
    view_cap = aggregated[1]
    assert view_cap.slug == "granicus"
    assert view_cap.severity == WARN
    assert "`fort-worth-tx` / `fort-worth-tx-city-council`" in view_cap.message
    assert "`arlington-tx` / `arlington-tx-council`" in view_cap.message


def _run_history(n_active: int, n_idle: int = 0) -> list[dict]:
    """Build a synthetic run_history with n_active runs that encoded audio + n_idle that didn't."""
    active = [{"materialize_encoded": 2, "materialize_seconds": 60.0}] * n_active
    idle = [{"materialize_encoded": 0, "materialize_seconds": 0.0}] * n_idle
    return idle + active  # newest-last


def test_check_rehost_backlog_no_hls_never_flags():
    assert check_rehost_backlog("s", [_ep(1)]) is None


def test_check_rehost_backlog_some_hosted_suppresses():
    """Catching-up: at least one episode hosted → suppress regardless of history."""
    hls = [_ep(1, "g1", kind="hls"), _ep(8, "g2", kind="hls")]
    hls[0].hosted_audio_url = "https://cdn/a.m4a"
    assert check_rehost_backlog("s", hls, run_history=_run_history(5)) is None


def test_check_rehost_backlog_no_history_suppresses():
    """No run history → can't distinguish new city from stalled → suppress."""
    hls = [_ep(1, "g1", kind="hls")]
    assert check_rehost_backlog("s", hls) is None
    assert check_rehost_backlog("s", hls, run_history=[]) is None


def test_check_rehost_backlog_insufficient_active_runs_suppresses():
    """Fewer than STALL_THRESHOLD active runs → too early to call stalled → suppress."""
    hls = [_ep(1, "g1", kind="hls")]
    assert check_rehost_backlog("s", hls, run_history=_run_history(n_active=2)) is None


def test_check_rehost_backlog_stalled_warns():
    """Zero hosted AND pipeline is actively encoding (other feeds) → warn."""
    from citypods.audit import WARN

    hls = [_ep(1, "g1", kind="hls"), _ep(8, "g2", kind="hls")]
    f = check_rehost_backlog("s", hls, run_history=_run_history(n_active=3))
    assert f is not None
    assert f.check == "rehost-backlog"
    assert f.severity == WARN
    assert "stalled" in f.message.lower() or "stall" in f.message.lower()


def test_check_rehost_backlog_provider_errors_stay_error():
    """rehost_backlog is its own WARN finding over a stalled backlog."""
    hls = [_ep(1, "g1", kind="hls"), _ep(8, "g2", kind="hls")]
    backlog_finding = check_rehost_backlog("s", hls, run_history=_run_history(n_active=3))
    assert backlog_finding is not None
    assert backlog_finding.check == "rehost-backlog"
    assert backlog_finding.severity == WARN


# ---------------------------------------------------------------------------
# audio-failure tally + aggregate alert (issue #120)
# ---------------------------------------------------------------------------


def _rec(error=None):
    return {"audio": {"error": error}}


def test_count_audio_failures_splits_by_category():
    records = {
        "a": _rec("deferred"),
        "b": _rec("dead"),
        "c": _rec("dead"),
        "d": _rec(None),  # healthy
        "e": _rec("error"),  # generic failure, still being retried
    }
    assert count_audio_failures(records) == (2, 2)


def test_count_audio_failures_counts_transient_fetch_codes_as_deferred():
    """Issue #3037: truncated/rate_limited/timeout episodes are recoverable backoff, so feed
    health must count them with the deferred backlog instead of missing them."""
    records = {
        "a": _rec("truncated"),
        "b": _rec("rate_limited"),
        "c": _rec("timeout"),
        "d": _rec("deferred"),
        "e": _rec("dead"),
    }
    assert count_audio_failures(records) == (4, 1)


def test_every_retried_error_code_counts_and_terminal_or_withheld_ones_do_not():
    """An allow-list hid 500+ ``timeline-cache`` failures from every check."""
    withheld = {"audio": {"error": "timeline-cache"}, "media_availability": {"state": "missing"}}
    overridden = {
        "audio": {"error": "timeline-cache"},
        "media_availability": {"state": "missing", "operator_override": "available"},
    }
    records = {
        "a": _rec("timeline-cache"),
        "b": _rec("corrupt-segment"),
        "c": _rec("a-code-added-later"),
        "d": _rec(MediaSourceTooLargeError.code),
        "e": withheld,
        "f": overridden,
    }
    assert count_audio_failures(records) == (4, 0)
    for rec in records.values():
        rec["audio"]["attempts"] = 3
    assert count_audio_failure_codes(records) == {
        "timeline-cache": 2,
        "corrupt-segment": 1,
        "a-code-added-later": 1,
    }


def test_code_breakdown_leaves_out_settled_records():
    records = {
        "open": {"audio": {"error": "truncated", "attempts": 3}},
        "settled": {"audio": {"error": "timeline-cache", "attempts": 16}},
    }
    assert count_audio_failure_codes(records) == {"truncated": 1}


def test_deferred_audio_message_breaks_down_by_code():
    f = check_deferred_audio_aggregate(7, codes={"truncated": 2, "timeline-cache": 5})
    assert "By error code: timeline-cache (5), truncated (2)." in f.message


def test_a_recording_held_by_two_sources_is_counted_once():
    """#2781: the same Austin recordings in two stores doubled the catalog total."""
    copy = {"video_url": "https://example.test/videos/1/download?token=secret"}
    records_by_source = {
        "board": {"a": {**copy, "audio": {"error": "source-http-500", "attempts": 3}}},
        "all": {
            "a": {**copy, "audio": {"error": "source-http-500", "attempts": 4}},
            "b": {"video_url": "https://example.test/2", "audio": {"error": "dead"}},
        },
    }

    counted = unique_audio_records(records_by_source)

    assert [count_audio_failures(r) for r in counted.values()] == [(0, 0), (1, 1)]
    assert open_audio_examples(counted) == {
        "source-http-500": ["https://example.test/videos/1/download"]
    }


def test_a_stale_suppressed_snapshot_cannot_hide_a_live_failure():
    live = {"video_url": "https://example.test/1", "audio": {"error": "timeout", "attempts": 1}}
    snapshot = {
        "video_url": "https://example.test/1",
        "audio": {"error": "timeout", "attempts": 40},
        "integrity": {"aggregate_suppressed": True},
    }

    counted = unique_audio_records({"all": {"a": snapshot}, "board": {"a": live}})

    assert counted == {"all": {}, "board": {"a": live}}


def test_deferred_audio_message_says_when_retries_have_stalled():
    assert "not reaching them" not in check_deferred_audio_aggregate(5).message
    assert "3 have not been retried in over 45 days" in (
        check_deferred_audio_aggregate(5, stalled=3).message
    )


@pytest.mark.parametrize("deferred_total", [0, 1])
def test_one_stalled_failure_files_the_tracker_below_the_threshold(deferred_total):
    f = check_deferred_audio_aggregate(deferred_total, stalled=1)

    assert f is not None
    assert "1 have not been retried" in f.message
    assert not f.message.startswith("0 episode")


@pytest.mark.parametrize(
    ("age_days", "stalled"),
    [(10, False), (46, True)],
)
def test_audio_retry_stalled_needs_an_untouched_open_failure(age_days, stalled):
    now = datetime(2026, 12, 25, tzinfo=UTC)
    rec = {
        "audio": {"error": "memory", "last_attempt": (now - timedelta(days=age_days)).isoformat()}
    }

    assert audio_retry_stalled(rec, now) is stalled
    assert not audio_retry_stalled({**rec, "media_availability": {"state": "missing"}}, now)


def test_deferred_audio_message_names_recordings_as_documents():
    f = check_deferred_audio_aggregate(5, links={"error": ["https://example.test/1"]})
    assert "error source=https://example.test/1;" in f.message


def test_dead_audio_aggregate_fires_above_threshold():
    f = check_dead_audio_aggregate(deferred_total=4, dead_total=12, threshold=10)
    assert f is not None
    assert f.slug == "(all)" and f.check == "dead-audio" and f.severity == "error"
    assert "12 episode(s)" in f.message
    assert "4 episode(s) are failing audio" in f.message


def test_dead_audio_aggregate_silent_below_threshold():
    assert check_dead_audio_aggregate(deferred_total=99, dead_total=9, threshold=10) is None


def test_deferred_audio_aggregate_tracks_prevalence():
    f = check_deferred_audio_aggregate(
        7, examples=[("dallas-tx-city-council", 5), ("denton-tx-council", 2)]
    )
    assert f is not None
    assert f.slug == "(all)" and f.check == "deferred-audio" and f.severity == "warn"
    assert "7 episode(s)" in f.message and "failed audio" in f.message
    # examples sorted by count desc, most-affected first
    assert "dallas-tx-city-council (5)" in f.message
    assert f.message.index("dallas-tx-city-council") < f.message.index("denton-tx-council")


def test_deferred_audio_aggregate_silent_when_none():
    assert check_deferred_audio_aggregate(0) is None


def test_deferred_audio_aggregate_ignores_ordinary_transient_backoff():
    """#2781: a couple of retrying episodes is normal operation, not an issue to keep open."""
    from citypods.audit import DEFERRED_AUDIO_ALERT_THRESHOLD

    assert check_deferred_audio_aggregate(3) is None
    assert check_deferred_audio_aggregate(DEFERRED_AUDIO_ALERT_THRESHOLD - 1) is None
    assert check_deferred_audio_aggregate(DEFERRED_AUDIO_ALERT_THRESHOLD) is not None


def test_deferred_audio_aggregate_fires_for_a_stuck_episode_below_the_count_threshold():
    f = check_deferred_audio_aggregate(1, stuck=1)
    assert f is not None
    assert "without recovering" in f.message


def test_count_stuck_deferred_counts_only_retry_exhausted_deferrals():
    from citypods.audit import count_stuck_deferred
    from citypods.providers.base import MEDIA_DEAD, MEDIA_DEFERRED

    records = {
        "stuck": {"audio": {"error": MEDIA_DEFERRED, "attempts": 8}},
        "retrying": {"audio": {"error": MEDIA_DEFERRED, "attempts": 2}},
        "dead": {"audio": {"error": MEDIA_DEAD, "attempts": 40}},
        "ok": {},
    }
    assert count_stuck_deferred(records) == 1


def test_count_stuck_deferred_counts_stuck_transient_fetches():
    """Issue #3037: a truncated episode that keeps failing is stuck, not ordinary backoff."""
    from citypods.audit import count_stuck_deferred

    records = {
        "stuck-truncated": {"audio": {"error": "truncated", "attempts": 9}},
        "retrying-timeout": {"audio": {"error": "timeout", "attempts": 2}},
        "stuck-rate-limited": {"audio": {"error": "rate_limited", "attempts": 12}},
    }
    assert count_stuck_deferred(records) == 2


def _agenda_quality_record(reason, attempts, *, terminal=False, uid="u"):
    from citypods.agenda_text import AGENDA_TEXT_QUALITY_VERSION

    return {
        "uid": uid,
        "body": "City Council",
        "published": (NOW - timedelta(days=3)).isoformat(),
        "agenda_text": {
            "quality": {
                "status": "rejected",
                "reason": reason,
                "assessment_attempts": attempts,
                "pipeline_version": AGENDA_TEXT_QUALITY_VERSION,
                "terminal": terminal,
                "last_seen": (NOW - timedelta(days=1)).isoformat(),
            }
        },
    }


def test_agenda_quality_excludes_terminal_rejections():
    """#2779: a settled rejection is a decision, not a retry, so the issue must be able to close."""
    records = {
        f"u{i}": _agenda_quality_record("ambiguous-native-and-ocr", 3, terminal=True, uid=f"u{i}")
        for i in range(5)
    }
    assert check_agenda_quality("council", records, body="City Council", now=NOW) is None


def test_agenda_quality_reports_open_rejections_and_notes_the_terminal_ones():
    records = {
        "open": _agenda_quality_record("placeholder-or-low-quality-html", 4, uid="open"),
        "settled": _agenda_quality_record(
            "ambiguous-native-and-ocr", 5, terminal=True, uid="settled"
        ),
    }
    finding = check_agenda_quality("council", records, body="City Council", now=NOW)
    assert finding is not None
    assert "inspect OCR/native-text quality" in finding.message
    assert "Excluded: 1 document(s)" in finding.message


def test_settled_agenda_names_what_the_quality_check_excludes():
    """#2779: a settled rejection leaves the issue but stays in the audit's own report."""
    records = {
        "settled": _agenda_quality_record("ambiguous-native-and-ocr", 4, terminal=True),
        "open": _agenda_quality_record("placeholder-or-low-quality-html", 4, uid="open"),
    }
    finding = check_settled_agenda("council", records, body="City Council")
    assert finding is not None
    assert finding.check == AGENDA_SETTLED_CHECK
    assert finding.severity == WARN
    assert "1 settled agenda rejection(s)" in finding.message
    assert "ambiguous-native-and-ocr=1" in finding.message
    assert "no issue is filed" in finding.message
    # A rejection that can still change with a new fetch is open work, not a decision.
    assert "placeholder" not in finding.message


def test_settled_agenda_is_silent_without_a_settled_rejection():
    records = {"open": _agenda_quality_record("placeholder-or-low-quality-html", 4)}
    assert check_settled_agenda("council", records, body="City Council") is None


# ---------------------------------------------------------------------------
# compute_archive_diff
# ---------------------------------------------------------------------------


def test_compute_archive_diff():
    e1 = _ep(1, "g1")
    e1.uid = "u1"
    e2 = _ep(8, "g2", kind="hls")
    e2.uid = "u2"
    records = {
        "u1": {"audio": {"url": "https://cdn/u1.m4a", "key": "k1", "spec_hash": "s"}},
        "u3": {"audio": {"url": "https://cdn/u3.m4a", "key": "k3", "spec_hash": "s"}},
    }
    diff = compute_archive_diff([e1, e2], records)
    assert diff.fetched == 2  # e1 and e2
    assert diff.archived == 2  # u1 and u3
    assert diff.materialized == 2  # both have hosted audio
    assert diff.dropped == 1  # u3 not in fetched
    assert diff.backlog == 1  # e2 is HLS with no hosted_audio_url


# ---------------------------------------------------------------------------
# audit_city integration — all three triage scenarios
# ---------------------------------------------------------------------------


class _FakeProvider:
    def __init__(self, episodes):
        self._eps = episodes

    def fetch_episodes(self, source):
        return list(self._eps)

    def resolve_media_url(self, episode, source):
        return episode.video_url + "?refreshed=1"


def _city():
    from citypods.models import City

    return City(
        slug="x-tx",
        provider="granicus",
        source={"feed_url": "u"},
        podcast_title="X",
        podcast_author="City of X",
        podcast_email="",
        podcast_description="d",
    )


def test_check_unexpected_bodies_distinguishes_one_off_recurrence_and_new_labels():
    city = _city()
    city.source = {
        "feed_url": "u",
        "body": "City Council",
        "body_includes": [
            {"provider_guid": "https://example/old-work-session", "body": "Work Session"}
        ],
    }
    current_one_off = _ep(1, "https://example/new-work-session")
    current_one_off.body = "Work Session"
    current_one_off.title = "Work Session"
    new_committee = _ep(2, "https://example/new-committee")
    new_committee.body = "New Committee"
    new_committee.title = "New Committee"
    historical = _ep(3, "https://example/old-planning")
    historical.body = "Planning and Zoning Commission"
    records = {
        "old-work": {
            "provider_guid": "https://example/old-work-session",
            "body": "Work Session",
        },
        "old-planning": {
            "provider_guid": "https://example/old-planning",
            "body": "Planning and Zoning Commission",
        },
    }

    finding = check_unexpected_bodies(
        city.slug,
        [current_one_off, new_committee, historical],
        records,
        related_cities=[city],
    )

    assert finding is not None
    assert finding.check == "unexpected-body"
    assert "same label as a configured one-off inclusion" in finding.message
    assert "https://example/old-work-session" in finding.message
    assert "new label not present in the append-only archive" in finding.message
    assert "Planning and Zoning Commission" not in finding.message


def test_audit_city_skips_other_checks_when_feed_is_empty():
    findings = audit_city(_city(), provider=_FakeProvider([]), now=NOW, view_counts=[100])
    assert [f.check for f in findings] == ["drift"]  # view-cap not added on empty feed


def test_audit_city_aggregates_multiple_findings():
    eps = [_ep(60), _ep(67), _ep(74), _ep(81), _ep(88)]  # healthy count but stale
    findings = audit_city(_city(), provider=_FakeProvider(eps), now=NOW, view_counts=[100])
    checks = {f.check for f in findings}
    assert "stale" in checks and "view-cap" in checks


def test_audit_city_counts_seed_episodes_against_empty_threshold():
    city = _city()
    city.extra = {
        "seed_episodes": [
            {
                "title": "Seed 1",
                "published": (NOW - timedelta(days=8)).isoformat(),
                "video_url": "https://x/seed1",
                "body": "City Council",
            },
            {
                "title": "Seed 2",
                "published": (NOW - timedelta(days=15)).isoformat(),
                "video_url": "https://x/seed2",
                "body": "City Council",
            },
        ]
    }

    findings = audit_city(city, provider=_FakeProvider([_ep(1)]), now=NOW, min_meetings=3)

    assert not any(f.check == "empty" for f in findings)


def test_audit_city_triage_a_pending_backlog_suppresses_empty():
    # (a) Provider returns 0 but archive shows materialized episodes → suppress drift.
    records = {"u1": {"audio": {"url": "https://cdn/u1.m4a", "key": "k", "spec_hash": "s"}}}
    findings = audit_city(_city(), provider=_FakeProvider([]), now=NOW, records=records)
    assert not any(f.check == "drift" for f in findings)


def test_audit_city_triage_b_dropped_but_archived_suppresses_sparse_empty():
    # (b) Only 1 episode in the provider window but 5 in the archive → suppress empty.
    records = {
        f"u{i}": {"audio": {"url": f"https://cdn/u{i}.m4a", "key": f"k{i}", "spec_hash": "s"}}
        for i in range(5)
    }
    city = _city()
    city = city.__class__(
        **{**city.__dict__, "max_episodes": 50},
    )
    findings = audit_city(
        city, provider=_FakeProvider([_ep(1)]), now=NOW, records=records, min_meetings=3
    )
    assert not any(f.check in ("drift", "empty") for f in findings)


def test_audit_city_triage_c_genuine_regression_files_ticket():
    # (c) No episodes in provider AND no archive → genuine regression.
    findings = audit_city(_city(), provider=_FakeProvider([]), now=NOW, records={})
    drift = [f for f in findings if f.check == "drift"]
    assert len(drift) == 1
    assert "inferred:" in drift[0].message


def test_audit_city_reports_new_excluded_label_before_archive_merge():
    city = _city()
    city.source = {"feed_url": "u", "body": "City Council"}
    episode = _ep(1, "new-committee")
    episode.body = "New Committee"
    episode.title = "New Committee"

    findings = audit_city(
        city,
        provider=_FakeProvider([episode]),
        now=NOW,
        records={},
        related_cities=[city],
    )

    unexpected = [finding for finding in findings if finding.check == "unexpected-body"]
    assert len(unexpected) == 1
    assert "New Committee" in unexpected[0].message


def test_compute_archive_diff_scoped_to_body():
    # A shared-view source: records hold two bodies, but the diff scopes to "Planning".
    e1 = _ep(1, "g1")
    e1.uid = "u1"
    e1.body = "Planning and Zoning Commission"
    records = {
        "u1": {"body": "Planning and Zoning Commission", "audio": {"url": "https://cdn/u1.m4a"}},
        "u2": {"body": "City Council", "audio": {"url": "https://cdn/u2.m4a"}},
    }
    diff = compute_archive_diff([e1], records, body="Planning")
    assert diff.archived == 1  # only the Planning record
    assert diff.materialized == 1  # the City Council record is excluded


def test_audit_city_shared_view_broken_body_not_suppressed():
    # Shared Swagit view: City Council is materialized, but the Planning feed's body filter
    # stopped matching so it has 0 episodes. The materialized council episodes live in the same
    # shared store — but must NOT suppress the Planning regression (per-body scoping).
    council = _ep(1, "g1", hosted="https://cdn/u1.m4a")
    council.uid = "u1"
    council.body = "City Council"
    records = {
        "u1": {"body": "City Council", "audio": {"url": "https://cdn/u1.m4a"}},
        "u2": {"body": "City Council", "audio": {"url": "https://cdn/u2.m4a"}},
    }
    city = _city()
    city = city.__class__(**{**city.__dict__, "source": {"feed_url": "u", "body": "Planning"}})
    findings = audit_city(city, provider=_FakeProvider([council]), now=NOW, records=records)
    # Planning resolves to 0 episodes; the diff is scoped to Planning (empty), so don't suppress.
    drift = [f for f in findings if f.check == "drift"]
    assert len(drift) == 1
    assert "inferred:" in drift[0].message


def test_audit_city_staleness_suppressed_by_archive_newest():
    # Provider window looks stale, but archive has a recent episode → suppress.
    eps = [_ep(60), _ep(67), _ep(74), _ep(81), _ep(88)]
    recent = (NOW - timedelta(days=2)).isoformat()
    records = {"recent": {"published": recent, "audio": {}}}
    findings = audit_city(_city(), provider=_FakeProvider(eps), now=NOW, records=records)
    assert not any(f.check == "stale" for f in findings)


def test_audit_city_inactive_lifecycle_suppresses_empty_and_stale():
    city = _city()
    city.extra = {"audit": {"lifecycle": {"status": "inactive"}}}
    eps = [_ep(60), _ep(67), _ep(74), _ep(81), _ep(88)]

    findings = audit_city(city, provider=_FakeProvider(eps), now=NOW, min_meetings=10)

    checks = {f.check for f in findings}
    assert "empty" not in checks
    assert "stale" not in checks


def test_audit_city_superseded_lifecycle_still_allows_other_checks():
    city = _city()
    city.extra = {"audit": {"lifecycle": {"status": "superseded"}}}
    eps = [_ep(60), _ep(67), _ep(74), _ep(81), _ep(88)]

    findings = audit_city(city, provider=_FakeProvider(eps), now=NOW, view_counts=[100])

    checks = {f.check for f in findings}
    assert "stale" not in checks
    assert "view-cap" in checks


def test_audit_city_review37_lifecycle_suppresses_stale():
    eps = [_ep(60), _ep(67), _ep(74), _ep(81), _ep(88)]
    cases = (
        FeedLifecycle(status="paused", recheck_after=date(2026, 8, 1), reason="recess"),
        FeedLifecycle(status="dormant", reason="irregular"),
        FeedLifecycle(status="retired", reason="dissolved"),
    )
    for lifecycle in cases:
        city = _city()
        city.lifecycle = lifecycle
        findings = audit_city(city, provider=_FakeProvider(eps), now=NOW)
        assert not any(f.check == "stale" for f in findings)


def test_audit_all_retired_feed_never_resolves_provider(monkeypatch, tmp_path):
    city = _city()
    city.lifecycle = FeedLifecycle(status="retired", reason="body dissolved")

    def fail_provider_lookup(_name):
        raise AssertionError("retired feed must not resolve or fetch its provider")

    monkeypatch.setattr("citypods.providers.get_provider", fail_provider_lookup)

    assert audit_all([city], site_config={}, output_dir=tmp_path, now=NOW) == []


def test_audit_city_expired_pause_resumes_stale_check():
    city = _city()
    city.lifecycle = FeedLifecycle(
        status="paused", recheck_after=NOW.date() - timedelta(days=1), reason="recheck"
    )
    eps = [_ep(60), _ep(67), _ep(74), _ep(81), _ep(88)]

    findings = audit_city(city, provider=_FakeProvider(eps), now=NOW)

    assert any(f.check == "stale" for f in findings)


def test_dormant_resumed_only_flags_recent_publication():
    assert check_dormant_resumed("x", [_ep(5)], NOW).check == "dormant-resumed"
    assert check_dormant_resumed("x", [_ep(45)], NOW) is None


def test_audit_city_dormant_resumed_is_separate_from_stale():
    city = _city()
    city.lifecycle = FeedLifecycle(status="dormant", reason="irregular")

    findings = audit_city(city, provider=_FakeProvider([_ep(5)]), now=NOW)

    checks = {finding.check for finding in findings}
    assert "dormant-resumed" in checks
    assert "stale" not in checks


# ---------------------------------------------------------------------------
# check_meetings_url
# ---------------------------------------------------------------------------


def test_check_meetings_url_clean():
    probe = lambda url: (200, url)  # noqa: E731
    assert check_meetings_url("x-tx", "https://x.gov/government/meetings/watch", probe) is None


def test_check_meetings_url_dead():
    probe = lambda url: (404, url)  # noqa: E731
    f = check_meetings_url("x-tx", "https://x.gov/government/meetings/watch", probe)
    assert f is not None and f.check == "meetings-url-dead" and f.severity == "error"
    assert "404" in f.message


def test_check_meetings_url_forbidden_is_inconclusive():
    probe = lambda url: (403, url)  # noqa: E731
    assert check_meetings_url("x-tx", "https://x.gov/government/meetings/watch", probe) is None


def test_check_meetings_url_server_error_is_inconclusive():
    probe = lambda url: (503, url)  # noqa: E731
    assert check_meetings_url("x-tx", "https://x.gov/government/meetings/watch", probe) is None


def test_check_meetings_url_redirected_to_homepage():
    # Deep link with ≥3 path segments bounces to root → meetings-url-changed warning.
    probe = lambda url: (200, "https://x.gov/")  # noqa: E731
    f = check_meetings_url("x-tx", "https://x.gov/government/meetings/watch", probe)
    assert f is not None and f.check == "meetings-url-changed" and f.severity == "warn"
    assert "reorganised" in f.message


def test_check_meetings_url_shallow_redirect_not_flagged():
    # A 2-segment configured URL redirecting somewhere is not "dramatically different".
    probe = lambda url: (200, "https://x.gov/other")  # noqa: E731
    assert check_meetings_url("x-tx", "https://x.gov/meetings", probe) is None


def test_check_meetings_url_probe_exception():
    def probe(url):
        raise ConnectionError("timeout")

    assert check_meetings_url("x-tx", "https://x.gov/government/meetings/watch", probe) is None


# ---------------------------------------------------------------------------
# check_provider_error_rates
# ---------------------------------------------------------------------------


def _perr(*counts: tuple[str, int]) -> dict:
    return {"provider_errors": dict(counts)}


def test_check_provider_error_rates_empty_history():
    assert check_provider_error_rates([]) == []


def test_check_provider_error_rates_no_errors_no_finding():
    history = [_perr(("granicus", 0)), _perr(("granicus", 0))]
    assert check_provider_error_rates(history) == []


def test_check_provider_error_rates_below_threshold_no_finding():
    # Only 1 run with errors — below the default threshold of 2.
    history = [_perr(("granicus", 3)), {"materialized": 5}]
    assert check_provider_error_rates(history) == []


def test_check_provider_error_rates_threshold_reached():
    history = [_perr(("granicus", 1)), _perr(("granicus", 2)), _perr(("granicus", 0))]
    findings = check_provider_error_rates(history)
    assert len(findings) == 1
    f = findings[0]
    assert f.check == "provider-errors:granicus"
    assert f.severity == WARN
    assert "granicus" in f.message
    assert "2" in f.message  # 2 of 3 runs


def test_check_provider_error_rates_only_flags_breaching_providers():
    history = [
        _perr(("granicus", 2), ("swagit", 0)),
        _perr(("granicus", 1), ("swagit", 1)),
    ]
    findings = check_provider_error_rates(history)
    assert len(findings) == 1
    assert findings[0].check == "provider-errors:granicus"


def test_check_provider_error_rates_missing_key_tolerated():
    # Runs without a provider_errors key should not crash or count as errors.
    history = [{"materialized": 5}, {"provider_errors": {"civicplus": 1}}]
    assert check_provider_error_rates(history) == []


def test_check_provider_error_rates_custom_threshold():
    history = [_perr(("granicus", 1)), _perr(("granicus", 1)), _perr(("granicus", 1))]
    assert check_provider_error_rates(history, threshold=4) == []
    assert len(check_provider_error_rates(history, threshold=2)) == 1


def test_check_provider_error_rates_slug_is_all():
    history = [_perr(("granicus", 1)), _perr(("granicus", 1))]
    f = check_provider_error_rates(history)[0]
    assert f.slug == "(all)"


def test_audit_all_unexpected_evidence_only_deduplicates_sources(monkeypatch, tmp_path):
    city1 = _city()
    city1.slug = "c1"
    city1.source = {"feed_url": "https://example.com/source", "body": "Council"}

    city2 = _city()
    city2.slug = "c2"
    city2.source = {"feed_url": "https://example.com/source", "body": "Zoning"}

    fetch_counts: list[str] = []

    class MockProvider:
        def fetch_episodes(self, source, **kwargs):
            fetch_counts.append(source.get("feed_url"))
            return []

    monkeypatch.setattr("citypods.providers.get_provider", lambda _name: MockProvider())

    audit_all(
        [city1, city2],
        site_config={},
        output_dir=tmp_path,
        unexpected_evidence_only=True,
        now=NOW,
    )
    assert len(fetch_counts) == 1


def test_audit_all_unexpected_evidence_only_deduplicates_unreachable_sources(monkeypatch, tmp_path):
    city1 = _city()
    city1.slug = "c1"
    city1.source = {"feed_url": "https://example.com/source", "body": "Council"}

    city2 = _city()
    city2.slug = "c2"
    city2.source = {"feed_url": "https://example.com/source", "body": "Zoning"}

    fetch_counts: list[str] = []

    class FailingProvider:
        def fetch_episodes(self, source, **kwargs):
            fetch_counts.append(source.get("feed_url"))
            raise ProviderError("Connection failed")

    monkeypatch.setattr("citypods.providers.get_provider", lambda _name: FailingProvider())

    audit_all(
        [city1, city2],
        site_config={},
        output_dir=tmp_path,
        unexpected_evidence_only=True,
        now=NOW,
    )
    assert len(fetch_counts) == 1


def test_audit_all_unexpected_evidence_only_skips_view_counts(monkeypatch, tmp_path):
    city = _city()
    city.source = {"feed_url": "https://example.com/source", "body": "Council"}

    view_count_calls: list[dict] = []

    class MockProviderWithViews:
        def fetch_episodes(self, source, **kwargs):
            return []

        def fetch_view_counts(self, source):
            view_count_calls.append(source)
            return {}

    monkeypatch.setattr("citypods.providers.get_provider", lambda _name: MockProviderWithViews())

    audit_all(
        [city],
        site_config={},
        output_dir=tmp_path,
        unexpected_evidence_only=True,
        now=NOW,
    )
    assert len(view_count_calls) == 0


def test_audit_all_flags_empty_configured_membership_source(monkeypatch, tmp_path):
    city = _city()
    city.membership_sources = [
        {"provider": "citycouncil", "source": {"page_url": "https://example.gov/council"}}
    ]

    class FeedProvider:
        def fetch_episodes(self, source, **kwargs):
            return []

    class MembershipProvider:
        capabilities = frozenset({"membership"})

        def fetch_membership(self, source):
            return []

    monkeypatch.setattr("citypods.providers.get_provider", lambda _name: FeedProvider())
    monkeypatch.setattr("citypods.membership.get_provider", lambda _name: MembershipProvider())

    findings = audit_all([city], site_config={}, output_dir=tmp_path, now=NOW)
    membership = [f for f in findings if f.check == MEMBERSHIP_SOURCE_EMPTY_CHECK]
    assert len(membership) == 1
    assert membership[0].slug == "x-tx"
    assert "citycouncil" in membership[0].message
    assert "https://example.gov/council" in membership[0].message


def test_audit_all_fetches_distinct_sibling_membership_sources(monkeypatch, tmp_path):
    council = _city()
    council.slug = "town-council"
    council.city_entity = "town-tx"
    council.membership_sources = [
        {"provider": "citycouncil", "source": {"page_url": "https://example.gov/council"}}
    ]
    library = _city()
    library.slug = "town-library"
    library.city_entity = "town-tx"
    library.source = {"feed_url": "v"}
    library.membership_sources = [
        {"provider": "citycouncil", "source": {"page_url": "https://example.gov/library"}}
    ]
    seen: list[str] = []

    class FeedProvider:
        def fetch_episodes(self, source, **kwargs):
            return []

    class MembershipProvider:
        capabilities = frozenset({"membership"})

        def fetch_membership(self, source):
            url = source["page_url"]
            seen.append(url)
            if url.endswith("/library"):
                return []
            return [MembershipRecord(body="City Council", full_name="Pat Lee")]

    monkeypatch.setattr("citypods.providers.get_provider", lambda _name: FeedProvider())
    monkeypatch.setattr("citypods.membership.get_provider", lambda _name: MembershipProvider())

    findings = audit_all([council, library], site_config={}, output_dir=tmp_path, now=NOW)
    membership = [f for f in findings if f.check == MEMBERSHIP_SOURCE_EMPTY_CHECK]
    assert len(membership) == 1
    assert membership[0].slug == "town-council"
    assert "https://example.gov/library" in membership[0].message
    assert sorted(seen) == [
        "https://example.gov/council",
        "https://example.gov/library",
    ]


def test_audit_all_skips_retired_city_membership_sources(monkeypatch, tmp_path):
    city = _city()
    city.lifecycle = FeedLifecycle(status="retired")
    city.membership_sources = [
        {"provider": "citycouncil", "source": {"page_url": "https://example.gov/council"}}
    ]
    calls: list[str] = []

    class FeedProvider:
        def fetch_episodes(self, source, **kwargs):
            return []

    class MembershipProvider:
        capabilities = frozenset({"membership"})

        def fetch_membership(self, source):
            calls.append("membership")
            return []

    monkeypatch.setattr("citypods.providers.get_provider", lambda _name: FeedProvider())
    monkeypatch.setattr("citypods.membership.get_provider", lambda _name: MembershipProvider())

    findings = audit_all([city], site_config={}, output_dir=tmp_path, now=NOW)
    assert [f for f in findings if f.check == MEMBERSHIP_SOURCE_EMPTY_CHECK] == []
    assert calls == []


_COUNCIL = ["Jane Doe", "Bob Chair", "Alice Smith"]
_WRONG = ["Wanda Wrong", "Otto Other", "Thea Third"]


def _roster_record(status, *, body="City Council", uid_date=None, members=()):
    # Recent by default: the aggregate empty test is bounded to `_ROSTER_AUDIT_RECENT_DAYS`, so a
    # fixed historical date would silently place a fixture outside the window under test.
    return {
        "published": uid_date or datetime.now(UTC).date().isoformat(),
        "body": body,
        "minutes_roster": {
            "status": status,
            "members": [{"name": name} for name in members],
        },
        "minutes_text": {"url": "https://city.example/minutes.pdf?Signature=secret"},
    }


def test_roster_quality_reports_a_disjoint_roster_on_sight():
    """A disjoint roster -- names sharing nobody with this body's own earlier meetings -- is a
    parse that succeeded on the wrong text. It is worse than no roster, because it narrows the
    allowed speaker set and suppresses correct attribution, so one is enough to report.

    Derived from records rather than persisted by the stage: `minutes_roster` belongs to the audio
    lane, so a diagnostic written by the speaker-identity lane never survives its push.
    """
    records = {
        "u1": _roster_record("parsed", uid_date="2026-01-01", members=_COUNCIL),
        "u2": _roster_record(
            "parsed", uid_date="2026-02-01", members=[*_COUNCIL[:2], "New Member"]
        ),
        "u3": _roster_record("parsed", uid_date="2026-03-01", members=_WRONG),
    }
    finding = check_roster_quality("council", records, body="City Council")
    assert finding is not None
    assert finding.check == "roster-quality"
    assert "share nobody" in finding.message
    assert "Resolution:" in finding.message
    # The minutes URL is diagnostic, but must not carry signed material into a public issue.
    assert "secret" not in finding.message


def test_roster_quality_ignores_a_single_unparsed_document():
    """One unparsed minutes document is normal variation across civic document formats; only a
    feed-wide pattern indicates a parser gap worth a maintainer's time."""
    records = {"u1": _roster_record("empty"), "u2": _roster_record("parsed")}
    assert check_roster_quality("council", records, body="City Council") is None


def test_roster_quality_reports_a_feed_wide_parse_failure():
    records = {f"u{i}": _roster_record("empty") for i in range(4)}
    records["ok"] = _roster_record("parsed")
    finding = check_roster_quality("council", records, body="City Council")
    assert finding is not None
    assert "4 of 5 published minutes yielded no usable roster" in finding.message


def test_roster_quality_does_not_flag_a_bodys_first_roster():
    """Onboarding has nothing to be disjoint from; flagging it would fire the signal loudest
    exactly when new cities are added."""
    records = {"u1": _roster_record("parsed", members=["Jane Doe"])}
    assert check_roster_quality("council", records, body="City Council") is None


def test_roster_quality_reads_the_versioned_status_prefix():
    """Statuses carry the parser version that produced them, so a bump can re-extract cached
    minutes; the outcome is the part before it."""
    from citypods.stages import MINUTES_ROSTER_PARSER_VERSION

    current = MINUTES_ROSTER_PARSER_VERSION
    records = {f"u{i}": _roster_record(f"empty@{current}") for i in range(4)}
    records["ok"] = _roster_record(f"parsed@{current}", members=["Jane Doe"])
    finding = check_roster_quality("council", records, body="City Council")
    assert finding is not None and "4 of 5" in finding.message


def test_roster_quality_ignores_old_parser_versions_and_unverified_rosters():
    """Old-version rows are parser debt archived for re-parse, not live roster defects (#2782)."""
    from citypods.stages import MINUTES_ROSTER_PARSER_VERSION

    old = str(int(MINUTES_ROSTER_PARSER_VERSION) - 1)
    records = {
        "baseline": _roster_record(f"parsed@{old}", uid_date="2026-01-01", members=_COUNCIL),
        "wrong": _roster_record(f"parsed@{old}", uid_date="2026-02-01", members=_WRONG),
        "unverified": _roster_record(
            f"unverified@{MINUTES_ROSTER_PARSER_VERSION}",
            uid_date="2026-03-01",
            members=_WRONG,
        ),
        "ok": _roster_record(
            f"parsed@{MINUTES_ROSTER_PARSER_VERSION}",
            uid_date="2026-04-01",
            members=_COUNCIL,
        ),
    }
    assert check_roster_quality("council", records, body="City Council") is None
    empty = {f"e{i}": _roster_record(f"empty@{old}") for i in range(4)}
    empty["ok"] = _roster_record(f"parsed@{MINUTES_ROSTER_PARSER_VERSION}", members=["Jane Doe"])
    assert check_roster_quality("council", empty, body="City Council") is None


def test_roster_quality_is_silent_when_minutes_were_never_fetched():
    """Absent minutes are not a roster defect -- they are the normal weeks-long publication lag,
    and flagging them would fire on every recent meeting in the catalog."""
    assert check_roster_quality("council", {"u1": {"published": "2026-05-01"}}) is None


def test_roster_quality_counts_only_the_body_it_was_asked_about():
    """One source's record store holds every body, so an unscoped count would report another
    body's parser gap against this feed."""
    from citypods.stages import MINUTES_ROSTER_PARSER_VERSION

    current = MINUTES_ROSTER_PARSER_VERSION
    records = {
        f"c{i}": _roster_record(f"empty@{current}", body="City Council", uid_date="2026-09-01")
        for i in range(4)
    }
    records["ok"] = _roster_record(
        f"parsed@{current}", body="City Council", uid_date="2026-09-02", members=["Jane Doe"]
    )
    records.update(
        {
            f"e{i}": _roster_record(
                f"empty@{current}", body="Board of Ethics", uid_date="2026-09-01"
            )
            for i in range(9)
        }
    )
    finding = check_roster_quality(
        "council", records, body="Board of Ethics", now=datetime(2026, 9, 6, tzinfo=UTC)
    )
    assert finding is not None and "9 of 9" in finding.message


def test_roster_quality_bounds_the_empty_ratio_by_recency():
    """An append-only archive would otherwise dilute the ratio permanently: hundreds of historical
    rosters swamp a genuine regression in the last few meetings, and records left by a parser gap
    that has since been fixed keep the finding alive until every uid is re-run."""
    from citypods.stages import MINUTES_ROSTER_PARSER_VERSION

    current = MINUTES_ROSTER_PARSER_VERSION
    now = datetime(2026, 9, 6, tzinfo=UTC)
    archive = {
        f"o{i}": _roster_record(f"empty@{current}", uid_date="2020-01-01") for i in range(50)
    }
    assert check_roster_quality("council", archive, body="City Council", now=now) is None

    recent = {f"r{i}": _roster_record(f"empty@{current}", uid_date="2026-09-01") for i in range(4)}
    recent["ok"] = _roster_record(f"parsed@{current}", uid_date="2026-09-02", members=["Jane Doe"])
    finding = check_roster_quality("council", {**archive, **recent}, body="City Council", now=now)
    assert finding is not None and "4 of 5" in finding.message


def test_body_coverage_includes_archived_history_and_preserves_inputs():
    from copy import deepcopy

    import pytest

    from citypods.audit import collect_body_coverage

    city = _city()
    city.source = {"feed_url": "https://example.com/source", "body": "Council"}
    records = {"old": {"body": "Unrecognized", "title": "Old", "provider_guid": "old"}}
    before = deepcopy(records)
    observations, replay = collect_body_coverage([], records, related_cities=[city])
    assert observations[0]["uid"] == "old"
    assert replay.rows[0].status == "unknown"
    assert records == before
    with pytest.raises(ValueError, match="dispositions"):
        collect_body_coverage([], records, related_cities=[city], dispositions={})


def test_body_coverage_only_fetches_once_and_skips_state_diagnostics(monkeypatch, tmp_path):
    city = _city()
    sibling = _city()
    sibling.slug = "other"
    fetched = []

    class Provider:
        def fetch_episodes(self, source):
            fetched.append(source)
            raise ProviderError("offline")

    def forbidden(*args, **kwargs):
        raise AssertionError("report mode performed a diagnostic/state action")

    monkeypatch.setattr("citypods.providers.get_provider", lambda name: Provider())
    monkeypatch.setattr("citypods.records.save_records", forbidden)
    monkeypatch.setattr("citypods.audit.reconcile_cross_source_audio", forbidden)
    evidence = []
    assert (
        audit_all(
            [city, sibling],
            site_config={},
            output_dir=tmp_path,
            body_coverage_only=True,
            body_coverage_evidence=evidence,
            persist_timeline_integrity=True,
        )
        == []
    )
    assert len(fetched) == len(evidence) == 1
    assert evidence[0]["completeness"] == "unknown"
    assert evidence[0]["diagnostics"] == ["provider-unavailable:offline"]


def test_body_coverage_fetch_order_does_not_change_material_hash():
    from citypods.audit import collect_body_coverage
    from citypods.remedy_policy import material_evidence_hash

    city = _city()
    episodes = [_ep(1), _ep(2)]
    forward, _ = collect_body_coverage(episodes, {}, related_cities=[city])
    reverse, _ = collect_body_coverage(list(reversed(episodes)), {}, related_cities=[city])
    assert material_evidence_hash(forward) == material_evidence_hash(reverse)


def test_body_coverage_retired_source_keeps_history_without_provider(monkeypatch, tmp_path):
    city = _city()
    city.lifecycle = FeedLifecycle(status="retired", reason="body dissolved")

    def forbidden(*args, **kwargs):
        raise AssertionError("retired source must not be polled")

    monkeypatch.setattr("citypods.providers.get_provider", forbidden)
    monkeypatch.setattr(
        "citypods.records.load_records",
        lambda *args: {
            "old": {"body": "Council", "provider_guid": "guid", "title": "Old"},
        },
    )
    evidence = []
    audit_all(
        [city],
        site_config={},
        output_dir=tmp_path,
        body_coverage_only=True,
        body_coverage_evidence=evidence,
    )
    assert evidence[0]["observations"][0]["uid"] == "old"
    assert evidence[0]["diagnostics"] == ["retired-source-not-fetched"]


def test_provider_errors_redacted_in_coverage_and_normal_findings():
    city = _city()

    class Provider:
        def fetch_episodes(self, source):
            raise ProviderError("failed https://example.com/video?signature=private-value")

    evidence = []
    findings = audit_city(city, provider=Provider(), now=NOW, body_coverage_evidence=evidence)
    assert findings[0].message == "failed https://example.com/video"
    assert evidence[0]["diagnostics"] == ["provider-unavailable:failed https://example.com/video"]
    assert "private-value" not in str(evidence)


def test_check_agenda_quality_ignores_agendas_the_publisher_never_published():
    unpublished = {
        "reason": "placeholder-or-low-quality-html",
        "document_hash": "96075776f783fdd68189d7dfa02a8515d5697b6d76b632209342235e2f41e4a1",
    }
    records = {
        f"u{i}": {
            "uid": f"u{i}",
            "body": "City Council",
            "agenda_text": {
                "quality": {"status": "rejected", "assessment_attempts": 10, **unpublished}
            },
        }
        for i in range(5)
    }
    assert check_agenda_quality("council", records, body="City Council") is None
    records["real"] = {
        "uid": "real",
        "body": "City Council",
        "agenda_text": {
            "quality": {
                "status": "rejected",
                "reason": "ambiguous-native-and-ocr",
                "assessment_attempts": 10,
            }
        },
    }
    finding = check_agenda_quality("council", records, body="City Council")
    assert finding is not None
    assert "1 of 1" in finding.message


# --- #2782: false "disjoint" rosters ----------------------------------------------------------


def test_roster_quality_matches_one_member_across_name_forms():
    """ "Robert N. Cluck", "R. Cluck" and a presider cue's bare "Cluck" are one person."""
    records = {
        "u1": _roster_record("parsed", uid_date="2026-01-01", members=["Robert N. Cluck", "Ann"]),
        "u2": _roster_record("parsed", uid_date="2026-02-01", members=["R. Cluck"]),
        "u3": _roster_record("parsed", uid_date="2026-03-01", members=["Cluck"]),
    }
    assert check_roster_quality("council", records, body="City Council") is None


_LIBRARY = ["Liz Reader", "Max Stacks", "Dee Binder"]


def test_roster_quality_compares_each_body_of_a_combined_feed_with_itself():
    """A combined feed's first Library Board roster is not disjoint from its Council's."""
    records = {
        "u1": _roster_record("parsed", uid_date="2026-01-01", members=_COUNCIL),
        "u2": _roster_record(
            "parsed", body="Library Board", uid_date="2026-02-01", members=_LIBRARY
        ),
        "u3": _roster_record(
            "parsed",
            body="Library Board on 2026-03-01 1:00 PM",
            uid_date="2026-03-01",
            members=_LIBRARY,
        ),
        "u4": _roster_record("parsed", body="Library Board", uid_date="2026-04-01", members=_WRONG),
    }
    finding = check_roster_quality("city", records)
    assert finding is not None
    assert finding.message.startswith("1 roster(s)")
    assert "uid=u4" in finding.message


def test_roster_quality_treats_a_per_body_feeds_session_labels_as_one_body():
    """ "Evening Meeting" and "Afternoon Council" are both sessions of the feed's own body."""
    records = {
        "u1": _roster_record(
            "parsed", body="Afternoon Council", uid_date="2026-01-01", members=_COUNCIL
        ),
        "u2": _roster_record(
            "parsed", body="Evening Council", uid_date="2026-02-01", members=_WRONG
        ),
    }
    assert check_roster_quality("council", records, body="Council") is not None


def test_roster_quality_does_not_compare_across_an_archive_gap():
    """Minutes nine years apart share nobody because the body turned over, not because either
    parse read the wrong text."""
    records = {
        "u1": _roster_record("parsed", uid_date="2017-02-07", members=["Old Member"]),
        "u2": _roster_record("parsed", uid_date="2026-05-05", members=["New Member"]),
    }
    assert check_roster_quality("council", records, body="City Council") is None


def test_roster_quality_skips_joint_meetings():
    """A joint meeting's roster lists the other body's members; it is not this body's baseline
    nor evidence against it."""
    records = {
        "u1": _roster_record("parsed", uid_date="2026-01-01", members=["Jane Doe"]),
        "u2": _roster_record(
            "parsed",
            body="City Council (JOINT MEETING WITH THE PUBLIC UTILITIES BOARD)",
            uid_date="2026-02-01",
            members=["Board Member"],
        ),
        "u3": _roster_record("parsed", uid_date="2026-03-01", members=["Jane Doe"]),
    }
    assert check_roster_quality("council", records, body="City Council") is None


def test_surname_key_skips_generational_suffixes():
    from citypods.membership import surname_key

    assert surname_key("Alice Adams Jr.") == "adams"
    assert surname_key("Bob Baker III") == "baker"
    assert surname_key("Robert Baker") == "baker"


def test_roster_quality_does_not_judge_a_presider_only_roster():
    """A presider cue yields one surname per meeting; neither it nor a junk entry is a roster, so
    two of them sharing nobody (Arlington 2008-2016) is not a wrong-text parse (#2782)."""
    records = {
        "u1": _roster_record("parsed", uid_date="2026-01-01", members=_COUNCIL),
        "u2": _roster_record("parsed", uid_date="2026-02-01", members=["Wanda Wrong"]),
        "u3": _roster_record("parsed", uid_date="2026-03-01", members=["Community Services"]),
    }
    assert check_roster_quality("council", records, body="City Council") is None


def test_roster_quality_needs_a_real_baseline():
    """Junk as the only earlier roster ("I)", a two-name fragment) is not a membership to be
    disjoint from: the next correct roster must not be condemned by it (Arlington P&Z, #2782)."""
    records = {
        "u1": _roster_record("parsed", uid_date="2026-01-01", members=["Finley", "I)"]),
        "u2": _roster_record("parsed", uid_date="2026-02-01", members=_COUNCIL),
    }
    assert check_roster_quality("council", records, body="City Council") is None


def test_roster_quality_clears_a_turnover_once_the_next_roster_confirms_it():
    """The first roster after an election shares nobody; the second shares names with it, so the
    body turned over and nothing was mis-parsed. Without this the first stays reported forever."""
    new = ["Nia Newcomer", "Omar Outgoing", "Pat Pro"]
    records = {
        "u1": _roster_record("parsed", uid_date="2026-01-01", members=_COUNCIL),
        "u2": _roster_record("parsed", uid_date="2026-02-01", members=new),
        "u3": _roster_record("parsed", uid_date="2026-03-01", members=[*new[:2], "Quinn Quorum"]),
    }
    assert check_roster_quality("council", records, body="City Council") is None


def test_roster_quality_keeps_an_uncorroborated_outlier_out_of_the_baseline():
    """A wrong-text roster stays reported, and it must not become what the next correct roster is
    judged against (Fort Worth 2009 -> 2011)."""
    records = {
        "u1": _roster_record("parsed", uid_date="2026-01-01", members=_COUNCIL),
        "u2": _roster_record("parsed", uid_date="2026-02-01", members=_WRONG),
        "u3": _roster_record("parsed", uid_date="2026-03-01", members=_COUNCIL),
    }
    finding = check_roster_quality("council", records, body="City Council")
    assert finding is not None
    assert finding.message.startswith("1 roster(s)")
    assert "uid=u2" in finding.message
    assert "uid=u3" not in finding.message


def test_roster_quality_counts_an_absentee_only_roster_as_empty_not_disjoint():
    """ "Commissioners Absent: Melissa Carr" with the present line missed names nobody who attended:
    no usable roster, not a wrong one."""
    absent = _roster_record("parsed", members=["Melissa Carr"])
    absent["minutes_roster"]["members"][0]["status"] = "absent"
    records = {
        "u1": _roster_record("parsed", uid_date="2026-01-01", members=_COUNCIL),
        "absent": absent,
        **{f"e{i}": _roster_record("empty") for i in range(3)},
    }
    finding = check_roster_quality("council", records, body="City Council")
    assert finding is not None
    assert finding.message.startswith("0 roster(s)")
    assert "4 of" in finding.message


def test_check_agenda_quality_skips_archival_meetings_but_keeps_recent_ones():
    now = datetime(2026, 12, 13, tzinfo=UTC)

    def rec(published):
        return {
            "body": "City Council",
            "published": published,
            "agenda_text": {
                "quality": {
                    "status": "rejected",
                    "reason": "placeholder-or-low-quality-html",
                    "assessment_attempts": 4,
                }
            },
        }

    old_only = {"a": rec("2012-04-09T00:00:00+00:00"), "b": rec("2009-05-26T00:00:00+00:00")}
    assert check_agenda_quality("c", old_only, body="City Council", now=now) is None
    mixed = {**old_only, "c": rec("2026-11-12T00:00:00+00:00")}
    finding = check_agenda_quality("c", mixed, body="City Council", now=now)
    assert finding is not None and "1 of 3" in finding.message
    assert "2 rejected agenda(s) for meetings older than 730d" in finding.message


def test_stored_checks_still_run_when_the_provider_is_unreachable():
    class Down:
        def fetch_episodes(self, source):
            raise ProviderError("connect failed")

    city = _city()
    records = {
        uid: _agenda_quality_record("low-quality-html", 3, uid=uid) for uid in ("u1", "u2", "u3")
    }
    for record in records.values():
        record.update(body="City Council", title="Council", provider_guid=record["uid"])
        # The agenda check measures recency against the real clock.
        recent = datetime.now(UTC).isoformat()
        record["published"] = record["agenda_text"]["quality"]["last_seen"] = recent

    checks = [f.check for f in audit_city(city, provider=Down(), now=NOW, records=records)]

    assert checks == ["unreachable", "agenda-quality"]


def test_settled_audio_is_reported_apart_from_the_open_backlog():
    """#2781: an episode that keeps failing is named, not held against the tracker."""
    from citypods.audit import AUDIO_SETTLED_CHECK, check_settled_audio, count_settled_deferred

    records = {
        "settled": {"audio": {"error": "rate_limited", "attempts": 16}},
        "settled-swagit": {"audio": {"error": "error", "attempts": 8}},
        "retrying-swagit": {"audio": {"error": "error", "attempts": 7}},
        "stuck": {"audio": {"error": "truncated", "attempts": 15}},
        "dead": {"audio": {"error": "dead", "attempts": 30}},
    }
    assert count_settled_deferred(records) == 2

    finding = check_settled_audio([("fort-worth", 2), ("austin", 0)])
    assert finding.check == AUDIO_SETTLED_CHECK
    assert "2 episode(s)" in finding.message and "fort-worth (2)" in finding.message
    assert check_settled_audio([]) is None


@pytest.mark.parametrize(
    ("code", "attempts", "waits_a_month"),
    [("error", 8, True), ("rate_limited", 8, False), ("rate_limited", 16, True)],
)
def test_settled_audio_retries_monthly(code, attempts, waits_a_month):
    from citypods.records import _in_backoff

    ep = _ep(1, "g1")
    ep.materialize_error = code
    ep.materialize_attempts = attempts
    ep.materialize_last_attempt = (NOW - timedelta(days=8)).isoformat()
    assert _in_backoff(ep, NOW) is waits_a_month


def test_feeds_sharing_a_listing_fetch_it_once_and_get_their_own_copies():
    calls = []

    class _Provider:
        def fetch_episodes(self, source):
            calls.append(source)
            if len(calls) == 1:
                raise ProviderError("blip")
            return [{"title": "a"}]

    cache: dict = {}
    provider = _SharedListing(_Provider(), "swagit", cache)
    first = {"list_url": "u", "body_exact": ["A"]}
    second = {"list_url": "u", "body_any": ["B"]}
    with pytest.raises(ProviderError):
        provider.fetch_episodes(first)
    one = provider.fetch_episodes(first)
    one[0]["title"] = "changed"
    assert provider.fetch_episodes(second) == [{"title": "a"}]
    assert len(calls) == 2


def test_audit_all_parses_a_shared_record_store_once(monkeypatch, tmp_path):
    feeds = []
    for slug, body in (("c1", "Council"), ("c2", "Zoning")):
        city = _city()
        city.slug = slug
        city.source = {"feed_url": "https://example.com/source", "body": body}
        feeds.append(city)

    class _Provider:
        def fetch_episodes(self, source):
            return []

    loads: list[str] = []

    def _load(state_dir, key):
        loads.append(key)
        return {}

    monkeypatch.setattr("citypods.providers.get_provider", lambda _name: _Provider())
    monkeypatch.setattr("citypods.records.load_records", _load)

    audit_all(feeds, site_config={}, output_dir=tmp_path, now=NOW)
    assert len(loads) == 1


def test_old_publisher_failures_stop_counting_as_backlog():
    """Decided 2026-12-27 (#2781): nothing here can fix an old file the publisher will not serve."""
    from citypods.audit import count_settled_deferred
    from citypods.records import audio_failure_settled

    now = datetime(2026, 12, 27, tzinfo=UTC)

    def record(code, attempts, published):
        return {"published": published, "audio": {"error": code, "attempts": attempts}}

    settled = {
        "old-500": record("source-http-500", 3, "2009-05-01T00:00:00+00:00"),
        "old-403": record("rate_limited", 7, "2020-08-20T00:00:00+00:00"),
    }
    backlog = {
        "brief-throttle": record("rate_limited", 2, "2009-05-01T00:00:00+00:00"),
        "recent-500": record("source-http-500", 7, "2026-05-01T00:00:00+00:00"),
        "old-but-ours": record("ffmpeg-error", 3, "2009-05-01T00:00:00+00:00"),
        "undated": {"audio": {"error": "source-http-500", "attempts": 3}},
    }
    assert all(audio_failure_settled(rec, now) for rec in settled.values())
    assert not any(audio_failure_settled(rec, now) for rec in backlog.values())
    assert count_settled_deferred({**settled, **backlog}, now) == 2
    assert count_audio_failure_codes({**settled, **backlog}, now) == {
        "source-http-500": 2,
        "ffmpeg-error": 1,
    }


def test_deferred_audio_warnings_lead_the_message():
    """The tracker's table cell is cut short, so the bug signal cannot sit after the breakdown."""
    message = check_deferred_audio_aggregate(
        7, stuck=1, stalled=2, codes={"timeline-cache": 7}
    ).message

    assert message.index("not been retried") < message.index("By error code")
    assert message.index("8+ attempts") < message.index("By error code")


def test_audio_breakdown_says_when_each_group_settles():
    now = datetime(2026, 12, 28, tzinfo=UTC)

    def failing(code, attempts, published):
        return {
            "published": published,
            "audio": {
                "error": code,
                "attempts": attempts,
                "last_attempt": "2026-12-27T00:00:00+00:00",
                "error_revision": AUDIO_HANDLING_REVISION,
            },
        }

    records = {
        "throttled": failing("rate_limited", 3, "2026-11-01T00:00:00+00:00"),
        "new-file": failing("timeline-cache", 4, "2026-11-01T00:00:00+00:00"),
        "settled": failing("source-http-500", 3, "2009-01-01T00:00:00+00:00"),
    }

    table = open_audio_breakdown({"k": records}, {"k": "city-council"}, now)

    assert "| `rate_limited` | `city-council` | 1 | 3 | 16 | 2026-12-31 |" in table
    assert "| `timeline-cache` | `city-council` | 1 | 4 | 8 | 2027-01-04 |" in table
    assert "source-http-500" not in table


def test_audio_examples_keep_the_query_that_names_a_player_page():
    record = {
        "video_url": "https://x.granicus.com/DownloadFile.php?clip_id=7",
        "links": {
            "canonical_video": "https://u:pw@x.granicus.com/MediaPlayer.php?view_id=1&clip_id=7&token=s3"
        },
        "audio": {"error": "truncated", "attempts": 3},
    }

    assert open_audio_examples({"k": {"a": record}}) == {
        "truncated": ["https://x.granicus.com/MediaPlayer.php?view_id=1&clip_id=7"]
    }


def test_roster_mismatch_reports_attendees_missing_from_current_listed_members():
    from citypods.audit import check_roster_mismatch
    from citypods.models import MembershipRecord

    listed = [
        MembershipRecord(body="City Council", full_name="Ann Lee"),
        MembershipRecord(body="City Council", full_name="Dee Park", end_date=date(2025, 1, 1)),
        MembershipRecord(body="Library Board", full_name="Eve Stone"),
    ]
    records = {
        f"uid{month}": {
            "published": f"2026-{month:02d}-01T18:00:00+00:00",
            "body": "City Council",
            "minutes_roster": {
                "members": [{"name": name, "status": "present"} for name in ("Ann Lee", "Dee Park")]
            },
        }
        for month in (6, 7, 8, 9)
    }
    now = datetime(2026, 9, 15, tzinfo=UTC)

    finding = check_roster_mismatch(
        "demo-tx-city-council", records, listed, body="City Council", now=now
    )

    assert finding is not None
    assert finding.check == "roster-mismatch"
    assert "not on the configured roster: Dee Park," in finding.message
    current = [*listed, MembershipRecord(body="City Council", full_name="Dee Park")]
    assert (
        check_roster_mismatch(
            "demo-tx-city-council", records, current, body="City Council", now=now
        )
        is None
    )


def test_roster_mismatch_excuses_members_the_source_shows_as_departed():
    from citypods.audit import check_roster_mismatch
    from citypods.membership import MembershipClaim
    from citypods.models import MembershipRecord

    records = {
        f"uid{month}": {
            "published": f"2026-{month:02d}-10T18:00:00+00:00",
            "body": "City Council",
            "minutes_roster": {
                "members": [{"name": name, "status": "present"} for name in ("Ann Lee", "Dee Park")]
            },
        }
        for month in (8, 9, 10, 11)
    }
    now = datetime(2026, 12, 1, tzinfo=UTC)

    def check(listed, history=()):
        return check_roster_mismatch(
            "demo-tx-city-council",
            records,
            listed,
            body="City Council",
            history=history,
            now=now,
        )

    ann = MembershipRecord(body="City Council", full_name="Ann Lee")
    # A term source: Dee's term ended after the last roll call that names them.
    ended = MembershipRecord(body="City Council", full_name="Dee Park", end_date=date(2026, 11, 20))
    assert check([ann, ended]) is None

    # A page source has no terms: the stored snapshots show when it stopped listing Dee.
    def claim(name, day):
        return MembershipClaim(
            city="demo-tx",
            body="City Council",
            full_name=name,
            observed_on=day,
            source_kind="provider_snapshot",
            source="citycouncil",
        )

    history = [
        claim("Ann Lee", date(2026, 11, 25)),
        claim("Dee Park", date(2026, 11, 20)),
    ]
    assert check([ann], history) is None
    # A page that dropped Dee long before they last attended is still stale.
    history[1] = claim("Dee Park", date(2026, 9, 1))
    assert check([ann], history) is not None

    # Leaving the council does not excuse a library board list that omits them.
    board = {
        f"board{month}": {**records[f"uid{month}"], "body": "Library Board"}
        for month in (8, 9, 10, 11)
    }
    records.update(board)
    listed = [ann, ended, MembershipRecord(body="Library Board", full_name="Ann Lee")]
    assert (
        check_roster_mismatch(
            "demo-tx-city-council",
            records,
            listed,
            body=("City Council", "Library Board"),
            now=now,
        )
        is not None
    )


def test_roster_mismatch_minutes_only_alias_does_not_clear_departed():
    """Minutes-only body aliases (e.g. Pflugerville worksessions) have no roster source, so
    attending one must not erase a term-ended member's departure from the parent body."""
    from citypods.audit import check_roster_mismatch
    from citypods.membership import MembershipClaim
    from citypods.models import MembershipRecord

    records = {
        f"uid{month}": {
            "published": f"2026-{month:02d}-05T18:00:00+00:00",
            "body": "Planning and Zoning Commission",
            "minutes_roster": {
                "members": [
                    {"name": "Ann Lee", "status": "present"},
                    {"name": "Dee Park", "status": "present"},
                ]
            },
        }
        for month in (8, 9, 10, 11)
    }
    records["ws1"] = {
        "published": "2026-01-05T18:00:00+00:00",
        "body": "Planning & Zoning Worksession",
        "minutes_roster": {
            "members": [
                {"name": "Ann Lee", "status": "present"},
                {"name": "Dee Park", "status": "present"},
            ]
        },
    }
    listed = [
        MembershipRecord(body="Planning and Zoning Commission", full_name="Ann Lee"),
        MembershipRecord(
            body="Planning and Zoning Commission",
            full_name="Dee Park",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
        ),
    ]
    history = [
        MembershipClaim(
            city="demo-tx",
            body="Planning and Zoning Commission",
            full_name="Dee Park",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            source_kind="provider",
            source="legistar",
        ),
        MembershipClaim(
            city="demo-tx",
            body="Planning & Zoning Worksession",
            full_name="Dee Park",
            observed_on=date(2026, 1, 5),
            source_kind="minutes",
            source="minutes",
            status="present",
        ),
    ]
    assert (
        check_roster_mismatch(
            "demo-tx-planning-and-zoning-commission",
            records,
            listed,
            body=("Planning and Zoning Commission", "Planning & Zoning Worksession"),
            history=history,
            now=datetime(2027, 1, 1, tzinfo=UTC),
        )
        is None
    )


def test_roster_mismatch_ignores_minutes_older_than_the_newest_listed_term():
    from citypods.audit import check_roster_mismatch
    from citypods.models import MembershipRecord

    records = {
        f"uid{month}": {
            "published": f"2026-{month:02d}-10T18:00:00+00:00",
            "body": "City Council",
            "minutes_roster": {
                "members": [{"name": name, "status": "present"} for name in ("Ann Lee", "Dee Park")]
            },
        }
        for month in (6, 7, 8, 9)
    }

    def check(start):
        listed = [
            MembershipRecord(body="City Council", full_name="Ann Lee", start_date=start),
            # An ended term says nothing about how fresh the current list is.
            MembershipRecord(
                body="City Council",
                full_name="Bea Old",
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 2),
            ),
        ]
        return check_roster_mismatch(
            "demo-tx-city-council",
            records,
            listed,
            body="City Council",
            now=datetime(2026, 10, 1, tzinfo=UTC),
        )

    # A term that began after Dee last attended may be their replacement.
    assert check(date(2026, 9, 1)) is None
    assert check(date(2026, 6, 1)) is not None


def test_roster_mismatch_skips_undated_records_and_other_bodies_on_unfiltered_feeds():
    from citypods.audit import check_roster_mismatch
    from citypods.models import MembershipRecord

    listed = [MembershipRecord(body="City Council", full_name="Ann Lee")]
    roster = {"members": [{"name": name, "status": "present"} for name in ("Ann Lee", "Dee Park")]}
    records = {
        f"uid{month}": {
            "published": f"2026-{month:02d}-01T18:00:00+00:00",
            "body": "Library Board",
            "minutes_roster": roster,
        }
        for month in (6, 7, 8, 9)
    }
    records["undated"] = {"body": "City Council", "minutes_roster": roster}

    assert (
        check_roster_mismatch(
            "demo-tx-city-council",
            records,
            listed,
            body=None,
            now=datetime(2026, 9, 15, tzinfo=UTC),
        )
        is None
    )


def test_embedded_chapter_sync_reads_tags_concurrently_in_episode_order(monkeypatch):
    import threading
    from types import SimpleNamespace

    from citypods.audit import check_embedded_chapters_sync

    barrier = threading.Barrier(3, timeout=5)

    def _audit(ep, storage=None):
        barrier.wait()  # only passes if all three reads are in flight at once
        return [f"stale {ep.uid}"]

    monkeypatch.setattr("citypods.embedded_chapters.audit_episode_sync", _audit)
    episodes = [SimpleNamespace(uid=uid, guid=uid, embedded_audio={"url": "u"}) for uid in "abc"]
    findings = check_embedded_chapters_sync("city", episodes, storage=object())
    assert [f.message for f in findings] == ["a: stale a", "b: stale b", "c: stale c"]


def test_a_failure_counts_as_backlog_only_from_its_third_try():
    now = datetime(2026, 12, 28, tzinfo=UTC)

    def record(attempts):
        return {
            "video_url": f"https://example.test/{attempts}",
            "audio": {"error": "timeline-cache", "attempts": attempts},
        }

    records = {str(n): record(n) for n in (1, 2, 3, 4)}

    assert [audio_failure_is_backlog(r, now) for r in records.values()] == [
        False,
        False,
        True,
        True,
    ]
    assert count_audio_failure_codes(records, now) == {"timeline-cache": 2}
    assert open_audio_examples({"k": records}, now) == {
        "timeline-cache": ["https://example.test/4", "https://example.test/3"]
    }


@pytest.mark.parametrize(
    ("overrides", "count", "filed"),
    [
        ({}, 10, True),
        ({}, 9, False),
        ({"attempts": 2}, 10, False),
        ({"url": "https://media.example/a.m4a"}, 10, False),
        ({"error": "timeout"}, 10, False),
        ({"error": "source-http-403"}, 10, True),
        # A suppressed aggregate copy: ``integrity`` is set beside ``audio`` below.
        ({"suppressed": True}, 10, False),
    ],
)
def test_publisher_refused_names_a_feed_whose_recordings_stay_blocked(overrides, count, filed):
    from citypods.audit import check_publisher_refused, is_stored_data_check

    records = {
        f"u{index}": {
            "published": "2010-01-01T00:00:00+00:00",
            "links": {"canonical_video": f"https://x.swagit.com/videos/{index}"},
            "audio": {"error": "rate_limited", "attempts": 3, **overrides},
            "integrity": {"aggregate_suppressed": overrides.get("suppressed", False)},
        }
        for index in range(count)
    }

    finding = check_publisher_refused("x-tx", records)

    assert (finding is not None) is filed
    if filed:
        assert (finding.check, finding.slug) == ("publisher-refused", "x-tx")
        assert "source=https://x.swagit.com/videos/0;" in finding.message
    assert is_stored_data_check("publisher-refused")
