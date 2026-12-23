"""Rotating dead-enclosure probes (GH#3457)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from citypods import enclosure_rotation as rotation
from citypods.storage.local import LocalStorage

NOW = datetime(2026, 12, 23, tzinfo=UTC)


def _served(hosted: int = 0, publisher: int = 0) -> dict[str, rotation.Enclosure]:
    served = {
        f"https://audio.example/{i}.m4a": rotation.Enclosure(True, {"src": f"h{i}"})
        for i in range(hosted)
    }
    served.update(
        {
            f"https://publisher.example/{i}.mp4": rotation.Enclosure(False, {"src": f"p{i}"})
            for i in range(publisher)
        }
    )
    return served


def _run(served, state, head, *, budget=200, now=NOW, sources=("src",)):
    return rotation.run_rotation(
        served,
        state,
        head,
        audited_sources=sources,
        budget=budget,
        now=now,
        sleep=lambda _: None,
    )


def test_every_link_is_visited_and_the_budget_holds():
    served = _served(hosted=950, publisher=70)
    seen: list[str] = []
    state: dict = {}

    def head(url):
        seen.append(url)
        return 200

    for day in range(10):
        state, probes = _run(served, state, head, budget=110, now=NOW + timedelta(days=day))
        assert probes <= 110
    assert set(seen) == set(served)
    # Publisher links come round weekly, far more often than the hosted ones.
    assert seen.count("https://publisher.example/0.mp4") >= 1


def test_a_dead_link_is_reported_on_its_second_run_and_cleared_on_recovery():
    served = _served(publisher=1)
    (url,) = served
    state, _ = _run(served, {}, lambda _: 404)
    assert rotation.confirmed_failures(state) == {}
    state, _ = _run(served, state, lambda _: 404, now=NOW + timedelta(days=1))
    rows = rotation.confirmed_failures(state)["src"]
    assert rows[0][0] == url
    assert "HTTP 404 x1" in rotation.describe_failures(rows)
    state, _ = _run(served, state, lambda _: 200, now=NOW + timedelta(days=2))
    assert state["failing"] == {}


def test_throttling_neither_reports_nor_clears_a_link():
    served = _served(publisher=1)
    state, _ = _run(served, {}, lambda _: 403)
    assert state["failing"] == {}
    state, _ = _run(served, {}, lambda _: 404)
    state, _ = _run(served, state, lambda _: 403, now=NOW + timedelta(days=1))
    assert [entry["status"] for entry in state["failing"].values()] == [404]


def test_entries_are_dropped_only_when_their_source_was_read():
    entry = {"owners": {"src": "u"}, "status": 404}
    entry |= dict.fromkeys(("first_seen", "last_seen", "last_probe"), NOW.isoformat())
    state = {"failing": {"https://gone.example/a.m4a": entry}}
    kept, _ = _run({}, state, lambda _: 200, sources=("other",))
    assert kept["failing"]
    dropped, _ = _run({}, state, lambda _: 200)
    assert dropped["failing"] == {}


def test_query_strings_are_redacted():
    entry = {"uid": "u", "status": 0}
    message = rotation.describe_failures([("https://x.example/a.mp4?Signature=secret", entry)])
    assert "secret" not in message and "network error x1" in message


def test_state_round_trips_and_is_empty_before_the_first_run(tmp_path):
    storage = LocalStorage(tmp_path, "https://example.test")
    assert rotation.load_state(storage) == {}
    rotation.save_state(storage, {"cursors": {"hosted": "ab"}})
    assert rotation.load_state(storage) == {"cursors": {"hosted": "ab"}}
    assert rotation.load_state(None) is None


def test_audit_marks_dead_enclosure_unevaluated_without_readable_state():
    from citypods.audit import _check_dead_enclosures

    found = _check_dead_enclosures({}, {}, None, budget=1, newest=False, persist=True, now=NOW)
    assert found is None


def test_a_shared_link_is_probed_once_and_reported_for_each_source():
    url = "https://audio.example/shared.m4a"
    served = {url: rotation.Enclosure(True, {"a": "u1", "b": "u2"})}
    calls: list[str] = []

    def head(link):
        calls.append(link)
        return 404

    state, _ = _run(served, {}, head, sources=("a", "b"))
    state, _ = _run(served, state, head, now=NOW + timedelta(days=1), sources=("a", "b"))
    assert calls == [url, url]
    assert set(rotation.confirmed_failures(state)) == {"a", "b"}


def test_a_budget_of_one_still_rechecks_a_known_failure():
    served = _served(publisher=3)
    state, _ = _run(served, {}, lambda _: 404, budget=1)
    (url,) = state["failing"]
    state, _ = _run(served, state, lambda _: 404, budget=1, now=NOW + timedelta(days=1))
    assert url in [u for u, _ in rotation.confirmed_failures(state)["src"]]


def test_unconfirmed_failures_do_not_read_as_a_clean_audit(tmp_path, monkeypatch):
    from citypods import audit

    served = _served(publisher=1)
    storage = LocalStorage(tmp_path, "https://example.test")
    monkeypatch.setattr(audit, "_net_head", lambda: lambda _: 404)
    monkeypatch.setattr(rotation, "served_enclosures", lambda _, **__: served)
    monkeypatch.setattr(rotation.time, "sleep", lambda _: None)
    found = audit._check_dead_enclosures(
        {}, {}, storage, budget=10, newest=False, persist=True, now=NOW
    )
    assert found is None
