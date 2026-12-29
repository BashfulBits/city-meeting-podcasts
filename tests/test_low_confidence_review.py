"""Weekly low-confidence audio review and threshold calibration (GH#3215)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from citypods import asr_repair
from citypods import low_confidence_review as lcr

POLICY = asr_repair.DEFAULT_LOW_CONFIDENCE_POLICY


def minute(start: float, p: float, text: str = "word") -> list[dict]:
    """Six segments of eight words at probability *p*, 9.5 s apart from *start*: one unit from
    ``start`` to ``start + 55`` with a pause over the cut length before the next minute."""
    out = []
    for i in range(6):
        s0 = start + i * 9.5
        words = [{"w": text, "s": s0 + j, "e": s0 + j + 0.5, "p": p} for j in range(8)]
        words[-1]["e"] = s0 + 7.5
        out.append({"start": s0, "end": s0 + 7.5, "text": " ".join([text] * 8), "words": words})
    return out


def transcript(*probs: float) -> list[dict]:
    segs: list[dict] = []
    for i, p in enumerate(probs):
        segs += minute(i * 60.0, p)
    return segs


class Catalog:
    """A ledger, records and sidecars for select_segments."""

    def __init__(self):
        self.ledger = {"entries": {}}
        self.records: dict[str, dict] = {}
        self.sidecars: dict[str, list] = {}
        self.reads = 0

    def add(self, uid: str, probs: tuple[float, ...], sk: str = "src"):
        key = f"transcripts/{uid}-asr-x.vtt"
        words_key = f"transcripts/{uid}-asr-x.words.json"
        segs = transcript(*probs)
        lc = asr_repair.find_low_confidence(segs).as_dict()
        self.ledger["entries"][f"{sk}/{uid}"] = {"key": key, "v": "1", "outcome": "clean", "lc": lc}
        self.records.setdefault(sk, {})[uid] = {
            "title": f"Council {uid}",
            "published": "2026-05-20T00:00:00+00:00",
            "transcript": {"key": key, "words_key": words_key},
            "audio": {"url": f"https://cdn/audio/{uid}.m4a"},
        }
        self.sidecars[words_key] = segs

    def read(self, words_key: str):
        self.reads += 1
        return self.sidecars.get(words_key)

    def select(self, **kwargs):
        return lcr.select_segments(
            self.ledger,
            lambda sk: self.records.get(sk, {}),
            self.read,
            POLICY,
            week=kwargs.pop("week", "2026-W51"),
            **kwargs,
        )


# ── Selection ─────────────────────────────────────────────────────────────────


def test_selection_mixes_flagged_stretches_and_near_misses():
    cat = Catalog()
    cat.add("a", (0.96, 0.4, 0.96))
    cat.add("b", (0.96, 0.75, 0.97))  # one near-miss
    segs = cat.select()
    kinds = {(s.uid, s.kind): s for s in segs}
    flagged = kinds[("a", "flagged")]
    assert (flagged.start, flagged.end, flagged.mean_p) == (60.0, 115.0, 0.4)
    near = kinds[("b", "near")]
    assert (near.start, near.end, near.mean_p) == (60.0, 115.0, 0.75)
    assert flagged.audio_url == "https://cdn/audio/a.m4a"


def test_selection_is_bounded_per_issue_and_per_transcript():
    cat = Catalog()
    for i in range(10):
        # Three separate flagged minutes and two near-misses per transcript.
        cat.add(f"t{i}", (0.3, 0.96, 0.3, 0.96, 0.3, 0.8, 0.96, 0.8))
    segs = cat.select()
    assert len(segs) == lcr.SEGMENT_LIMIT
    assert sum(s.kind == "flagged" for s in segs) == lcr.FLAGGED_SHARE
    per = {}
    for s in segs:
        per[(s.uid, s.kind)] = per.get((s.uid, s.kind), 0) + 1
    by_uid = {}
    for (uid, _), n in per.items():
        by_uid[uid] = by_uid.get(uid, 0) + n
    assert max(by_uid.values()) <= lcr.MAX_SEGMENTS_PER_TRANSCRIPT


def test_sidecar_reads_are_bounded():
    cat = Catalog()
    for i in range(30):
        cat.add(f"t{i}", (0.96, 0.97))  # nothing to show anywhere
    assert cat.select(max_reads=5) == []
    assert cat.reads == 5


def test_labelled_windows_and_replaced_transcripts_are_skipped():
    cat = Catalog()
    cat.add("a", (0.3, 0.96))
    cat.add("b", (0.3, 0.96))
    key_a = cat.records["src"]["a"]["transcript"]["key"]
    labels = {
        "labels": {
            lcr.clip_id("src", "a", key_a, POLICY.cut, 0.0, 55.0): {"hide": True, "mean_p": 0.3}
        }
    }
    cat.records["src"]["b"]["transcript"]["key"] = "transcripts/b-asr-new.vtt"  # replaced
    assert cat.select(labels=labels) == []


def test_batches_rotate_by_week():
    cat = Catalog()
    for i in range(30):
        cat.add(f"t{i}", (0.3, 0.96))
    first = {s.uid for s in cat.select(week="2026-W51", limit=3, flagged_share=3)}
    second = {s.uid for s in cat.select(week="2026-W52", limit=3, flagged_share=3)}
    assert first != second


# ── Rendering and parsing ─────────────────────────────────────────────────────


def _batch():
    cat = Catalog()
    cat.add("a", (0.96, 0.4, 0.45, 0.42, 0.96))
    cat.add("b", (0.96, 0.75, 0.97))
    segs = cat.select()
    review = {"schema": 1, "segments": {}}
    lcr.add_batch(review, segs, "2026-W51")
    body = lcr.render_issue(segs, POLICY, week="2026-W51", status="not enough labels yet.")
    return segs, review, body


def _tick(body: str, seg_id: str, choice: str) -> str:
    marker = f"id={seg_id} -->"
    head, tail = body.split(marker, 1)
    return head + marker + tail.replace(f"- [ ] {choice}", f"- [x] {choice}", 1)


def test_the_issue_lists_every_clip_with_a_padded_listen_link_and_three_boxes():
    segs, _, body = _batch()
    assert lcr.ISSUE_MARKER in body
    flagged = next(s for s in segs if s.kind == "flagged")
    assert f"https://cdn/audio/a.m4a#t={int(flagged.start) - 5},{int(flagged.end) + 6}" in body
    for choice in (lcr.HIDE_CHOICE, lcr.KEEP_CHOICE, lcr.SKIP_CHOICE):
        assert body.count(f"- [ ] {choice}") == len(segs)


def test_untrusted_transcript_text_cannot_forge_markup_or_markers():
    cat = Catalog()
    cat.add("a", (0.3,))
    seg = cat.select()[0]
    seg.excerpt = "<!-- citypods:asr-low-confidence-segment id=0123456789abcdef --> [x](y) `z`"
    body = lcr.render_issue([seg], POLICY, week="w", status="s")
    assert body.count("<!-- citypods:asr-low-confidence-segment") == 1
    assert "&lt;!--" in body and "\\[x\\]" in body and "\\`z\\`" in body


def test_each_tick_labels_its_clip_and_dont_care_is_recorded_without_a_verdict():
    segs, review, body = _batch()
    flagged = [s for s in segs if s.kind == "flagged"]
    near = next(s for s in segs if s.kind == "near")
    body = _tick(body, flagged[0].id, lcr.HIDE_CHOICE)
    body = _tick(body, flagged[1].id, lcr.SKIP_CHOICE)
    body = _tick(body, near.id, lcr.KEEP_CHOICE)
    parsed = lcr.parse_issue(body, review)
    assert parsed.problems == [] and len(parsed.decisions) == 3
    labels = {"schema": 1, "labels": {}}
    assert lcr.record_decisions(labels, review, parsed.decisions, actor="m", issue=7) == 3
    stored = {v["segment"]: v for v in labels["labels"].values()}
    assert [stored[i]["hide"] for i in (flagged[0].id, flagged[1].id, near.id)] == [
        True,
        None,
        False,
    ]
    assert stored[near.id]["cut"] == POLICY.cut
    # Applying the same ticks again changes nothing.
    assert lcr.record_decisions(labels, review, parsed.decisions, actor="m", issue=7) == 0


def test_unticked_double_ticked_and_unknown_clips_are_skipped_with_a_reason():
    segs, review, body = _batch()
    near = next(s for s in segs if s.kind == "near")
    both = _tick(_tick(body, near.id, lcr.HIDE_CHOICE), near.id, lcr.KEEP_CHOICE)
    unknown = both + "\n<!-- citypods:asr-low-confidence-segment id=ffffffffffffffff -->\n"
    parsed = lcr.parse_issue(unknown, review)
    assert parsed.decisions == []
    assert len(parsed.problems) == 2
    assert any("more than one box" in p for p in parsed.problems)
    assert any("no longer open" in p for p in parsed.problems)
    assert lcr.parse_issue(body, review).unanswered == len(segs)


def test_ticks_on_an_issue_from_the_fixed_minute_review_are_reported_once_and_ignored():
    old = {"segments": {f"{i:016x}": {"windows": []} for i in range(3)}}
    body = "".join(
        f"<!-- citypods:asr-low-confidence-segment id={i} -->\n- [x] should keep\n"
        for i in old["segments"]
    )
    parsed = lcr.parse_issue(body, old)
    assert parsed.decisions == []
    assert parsed.problems == ["3 clip(s) are no longer open for review; skipped"]


def test_the_label_scores_come_from_durable_state_not_the_issue_body():
    segs, review, body = _batch()
    near = next(s for s in segs if s.kind == "near")
    forged = _tick(body, near.id, lcr.KEEP_CHOICE).replace("0.75", "0.10")
    labels = {"schema": 1, "labels": {}}
    lcr.record_decisions(
        labels, review, lcr.parse_issue(forged, review).decisions, actor="m", issue=1
    )
    assert [v["mean_p"] for v in labels["labels"].values()] == [0.75]


def test_old_batches_are_forgotten_after_a_few_weeks():
    review = {"schema": 1, "segments": {}}
    cat = Catalog()
    cat.add("a", (0.3,))
    for week in range(lcr.KEEP_BATCHES + 2):
        seg = cat.select(week=f"2026-W{week:02d}")[0]
        seg.id = f"{week:016x}"
        lcr.add_batch(review, [seg], f"2026-W{week:02d}")
    assert len(review["segments"]) == lcr.KEEP_BATCHES


# ── Threshold suggestion ──────────────────────────────────────────────────────


def labels_from(points: list[tuple[float, bool]]) -> dict:
    return {
        "labels": {
            str(i): {"mean_p": p, "hide": h, "cut": POLICY.cut, "words": 8}
            for i, (p, h) in enumerate(points)
        }
    }


def test_no_suggestion_without_enough_labels_of_both_kinds():
    few = labels_from([(0.5, True)] * 10 + [(0.8, False)] * 10)
    s = lcr.suggest_threshold(few, 0.7)
    assert s.action == "insufficient" and "at least 40" in s.status()
    lopsided = labels_from([(0.5, True)] * 45 + [(0.8, False)] * 5)
    assert lcr.suggest_threshold(lopsided, 0.7).action == "insufficient"


def test_labels_that_agree_with_the_current_threshold_hold_it():
    points = [(0.40 + 0.01 * (i % 25), True) for i in range(30)]
    points += [(0.72 + 0.01 * (i % 20), False) for i in range(30)]
    s = lcr.suggest_threshold(labels_from(points), 0.7)
    assert s.action == "hold" and s.current_errors == 0


def test_a_consistent_shift_proposes_a_change():
    # Reviewers keep real speech scoring 0.62-0.69: the line belongs near 0.60.
    points = [(0.35 + 0.01 * (i % 20), True) for i in range(30)]  # 0.35-0.54
    points += [(0.62 + 0.01 * (i % 8), False) for i in range(24)]  # 0.62-0.69, now flagged
    points += [(0.75 + 0.01 * (i % 10), False) for i in range(10)]
    s = lcr.suggest_threshold(labels_from(points), 0.7)
    assert s.action == "change"
    assert 0.55 <= s.best <= 0.62 and s.best_errors == 0 and s.current_errors == 24
    assert not (s.interval[0] <= 0.7 <= s.interval[1])
    assert "A PR proposes" in s.status()


def test_noisy_labels_do_not_move_the_threshold():
    # Labels disagree with each other on both sides: no confident direction.
    points = []
    for i in range(60):
        p = 0.55 + 0.005 * i
        points.append((p, i % 2 == 0))
    s = lcr.suggest_threshold(labels_from(points), 0.7)
    assert s.action in ("hold", "insufficient")


def test_set_threshold_edits_only_the_threshold_line():
    # Whatever value the committed file holds (a merged threshold PR changes it).
    text = Path("config/asr_low_confidence.yml").read_text()
    new = lcr.set_threshold(text, 0.61)
    assert "max_mean_p: 0.61" in new
    other = [ln for ln in text.splitlines() if not ln.startswith("max_mean_p:")]
    assert [ln for ln in new.splitlines() if not ln.startswith("max_mean_p:")] == other
    with pytest.raises(ValueError):
        lcr.set_threshold("pause_s: 3\n", 0.6)


def test_policy_versions_are_exact_and_the_default_keeps_its_old_version():
    assert POLICY.version == asr_repair.LOW_CONFIDENCE_VERSION
    near = asr_repair.LowConfidencePolicy(max_mean_p=0.6999999)
    other = asr_repair.LowConfidencePolicy(max_mean_p=0.7000001)
    assert len({near.version, other.version, POLICY.version}) == 3


def test_the_committed_policy_file_is_valid():
    # Only the threshold is calibrated; a merged threshold PR must keep this test green.
    policy = asr_repair.load_low_confidence_policy()
    assert (policy.cut, policy.min_words) == (POLICY.cut, POLICY.min_words)
    assert 0.3 <= policy.max_mean_p <= 0.95  # inside the calibration grid


@pytest.mark.parametrize("content", ["[]\n", "false\n", "0\n"])
def test_a_policy_file_that_is_not_a_mapping_is_rejected(tmp_path, content):
    bad = tmp_path / "p.yml"
    bad.write_text(content)
    with pytest.raises(ValueError, match="mapping"):
        asr_repair.load_low_confidence_policy(bad)
    bad.write_text("")
    assert asr_repair.load_low_confidence_policy(bad) == POLICY


def test_a_malformed_policy_file_fails_loudly(tmp_path):
    bad = tmp_path / "p.yml"
    bad.write_text("max_mean_p: 0.7\nthreshhold: 0.5\n")
    with pytest.raises(ValueError, match="unknown keys"):
        asr_repair.load_low_confidence_policy(bad)
    bad.write_text("max_mean_p: 1.5\n")
    with pytest.raises(ValueError):
        asr_repair.load_low_confidence_policy(bad)
    assert asr_repair.load_low_confidence_policy(tmp_path / "missing.yml") == POLICY


# ── Script: ingest and the apply command ──────────────────────────────────────


def _script():
    spec = importlib.util.spec_from_file_location(
        "lc_script", Path("scripts/asr_low_confidence_review.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ingest_records_labels_in_the_state_dir(tmp_path):
    script = _script()
    segs, review, body = _batch()
    lcr.save_review(tmp_path, review)
    near = next(s for s in segs if s.kind == "near")
    changed, problems, decided = script.ingest(
        tmp_path, _tick(body, near.id, lcr.KEEP_CHOICE), actor="m", issue=3
    )
    assert (changed, problems, decided) == (1, [], 1)
    stored = lcr.load_labels(tmp_path)["labels"]
    assert [v["hide"] for v in stored.values()] == [False]


def test_apply_rejects_an_actor_without_write_permission(tmp_path):
    script = _script()
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"issue": {"body": lcr.ISSUE_MARKER, "number": 1}}))
    perm = tmp_path / "perm.json"
    perm.write_text(json.dumps({"permission": "read"}))
    out = tmp_path / "out.json"
    code = script.main(
        ["apply", "--event", str(event), "--permission", str(perm), "--out", str(out)]
    )
    assert code == 1 and json.loads(out.read_text())["comment"].startswith("❌")


def test_apply_rejects_an_issue_that_is_not_a_review(tmp_path):
    script = _script()
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"issue": {"body": "hello", "number": 1}}))
    perm = tmp_path / "perm.json"
    perm.write_text(json.dumps({"permission": "write"}))
    out = tmp_path / "out.json"
    code = script.main(
        ["apply", "--event", str(event), "--permission", str(perm), "--out", str(out)]
    )
    assert code == 1 and "not a low-confidence" in json.loads(out.read_text())["comment"]


def test_propose_opens_a_pr_only_for_a_confident_change(tmp_path, monkeypatch):
    script = _script()
    opened = []
    monkeypatch.setattr(script, "open_threshold_pr", lambda s, url: opened.append(s) or "PR")
    lcr.save_labels(tmp_path, labels_from([(0.5, True)] * 10))
    s, pr = script.propose(tmp_path, open_pr=True)
    assert (s.action, pr, opened) == ("insufficient", "", [])
    points = [(0.35 + 0.01 * (i % 20), True) for i in range(30)]
    points += [(0.62 + 0.01 * (i % 8), False) for i in range(24)]
    points += [(0.75 + 0.01 * (i % 10), False) for i in range(10)]
    lcr.save_labels(tmp_path, {"schema": 1, **labels_from(points)})
    s, pr = script.propose(tmp_path, open_pr=True)
    assert (s.action, pr, len(opened)) == ("change", "PR", 1)


def test_a_batch_never_repeats_a_segment_when_flagged_fill_in_for_near_misses():
    cat = Catalog()
    cat.add("a", (0.96, 0.4, 0.96, 0.4))  # two separate flagged minutes, no near-miss anywhere
    segs = cat.select()
    ids = [s.id for s in segs]
    assert len(ids) == len(set(ids)) == 2
    assert {s.start for s in segs} == {60.0, 180.0}


def test_weekly_then_apply_round_trip_through_bucket_state(tmp_path, monkeypatch):
    from citypods.models import City
    from citypods.ops import asr_audit
    from citypods.statesync import pull_state, push_state
    from tests.test_asr_audit import audit, hum_segments, seed

    city = City(
        slug="t-tx",
        provider="swagit",
        source={"feed_url": "x"},
        podcast_title="T",
        podcast_author="City of T",
        podcast_email="",
        podcast_description="d",
    )
    storage, sk, state_dir, *_ = seed(tmp_path, city, hum_segments())
    audit(storage, state_dir, city, write=True)
    push_state(storage, state_dir, only_paths=[asr_audit.LEDGER_NAME])

    script = _script()
    monkeypatch.setattr(script, "_storage", lambda args: storage)
    monkeypatch.setattr(script, "_week", lambda now=None: "2026-W51")
    previous = tmp_path / "prev.json"
    previous.write_text("[]")
    out_dir = tmp_path / "out"
    args = ["weekly", "--previous", str(previous), "--out-dir", str(out_dir)]
    assert script.main(args) == 0
    body = (out_dir / "issue.md").read_text()
    assert (
        lcr.ISSUE_MARKER in body
        and "Low-confidence audio review 2026-W51" in (out_dir / "title.txt").read_text()
    )

    fresh = tmp_path / "fresh"
    pull_state(storage, fresh)
    review = lcr.load_review(fresh)
    seg_id, seg = next(iter(review["segments"].items()))
    assert seg["kind"] == "flagged" and seg["start"] >= 60.0

    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "issue": {"body": _tick(body, seg_id, lcr.HIDE_CHOICE), "number": 9},
                "comment": {"user": {"login": "maintainer"}},
            }
        )
    )
    perm = tmp_path / "perm.json"
    perm.write_text(json.dumps({"permission": "admin"}))
    out = tmp_path / "out.json"
    args = ["apply", "--event", str(event), "--permission", str(perm), "--out", str(out)]
    assert script.main(args) == 0
    result = json.loads(out.read_text())
    assert result["accepted"] and "labelled clips" in result["comment"]
    after = tmp_path / "after"
    pull_state(storage, after)
    stored = lcr.load_labels(after)["labels"]
    assert stored and all(v["hide"] and v["actor"] == "maintainer" for v in stored.values())

    # Next week the labelled windows are not offered again.
    monkeypatch.setattr(script, "_week", lambda now=None: "2026-W52")
    previous.write_text(json.dumps([{"number": 9, "body": body, "url": "https://x/9"}]))
    assert (
        script.main(["weekly", "--previous", str(previous), "--out-dir", str(tmp_path / "o2")]) == 0
    )
    second = tmp_path / "o2" / "issue.md"
    assert not second.exists() or seg_id not in second.read_text()


def test_the_weekly_batch_uses_the_committed_threshold_even_after_opening_a_pr(monkeypatch):
    script = _script()
    seen = []
    monkeypatch.setattr(script.lcr, "select_segments", lambda *a, **k: seen.append(a[3]) or [])

    def fake_pr(s, url):
        # Opening the PR rewrites the config file in the checkout.
        monkeypatch.setattr(
            script.asr_repair,
            "load_low_confidence_policy",
            lambda path=None: asr_repair.LowConfidencePolicy(max_mean_p=0.5),
        )
        return "PR"

    monkeypatch.setattr(script, "open_threshold_pr", fake_pr)
    monkeypatch.setattr(
        script.lcr,
        "suggest_threshold",
        lambda labels, current, **k: lcr.Suggestion(
            "change", current, best=0.5, best_errors=0, interval=(0.45, 0.55)
        ),
    )

    class Store:
        pass

    monkeypatch.setattr(script, "_storage", lambda args: Store())
    monkeypatch.setattr("citypods.statesync.pull_state", lambda *a, **k: 0)
    monkeypatch.setattr("citypods.statesync.push_state", lambda *a, **k: 0)
    monkeypatch.setattr("citypods.ops.asr_audit.load_ledger", lambda d: {"entries": {}})
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        assert script.main(["weekly", "--out-dir", str(out), "--open-pr"]) == 0
    assert seen == [POLICY]


def test_labels_of_another_cut_are_not_fitted_and_dont_care_is_only_counted():
    base = {"mean_p": 0.5, "hide": True, "words": 20}
    old_minutes = {str(i): {**base, "start": 0, "end": 60} for i in range(50)}
    s = lcr.suggest_threshold({"labels": old_minutes}, 0.7, policy=POLICY)
    assert s.labels == 0 and s.action == "insufficient"
    sparse = {str(i): {**base, "cut": POLICY.cut, "words": 3} for i in range(50)}
    assert lcr.suggest_threshold({"labels": sparse}, 0.7, policy=POLICY).labels == 0
    skipped = {str(i): {**base, "cut": POLICY.cut, "hide": None} for i in range(5)}
    s = lcr.suggest_threshold({"labels": skipped}, 0.7, policy=POLICY)
    assert (s.labels, s.skipped) == (0, 5) and "5 don't care" in s.status()


def test_a_new_threshold_keeps_the_clips_and_a_new_cut_does_not():
    cat = Catalog()
    cat.add("a", (0.96, 0.6, 0.96))

    def pick(policy):
        return lcr.select_segments(
            cat.ledger,
            lambda sk: cat.records.get(sk, {}),
            cat.read,
            policy,
            week="2026-W52",
            limit=1,
            flagged_share=1,
        )[0]

    first = pick(POLICY)
    assert pick(asr_repair.LowConfidencePolicy(max_mean_p=0.8)).id == first.id
    for recut in (
        asr_repair.LowConfidencePolicy(min_unit_s=20),
        asr_repair.LowConfidencePolicy(min_words=12),
    ):
        assert pick(recut).id != first.id
        assert lcr.clip_id("s", "u", "k", recut.cut, 0, 9) != lcr.clip_id(
            "s", "u", "k", POLICY.cut, 0, 9
        )


def test_the_weekly_run_and_apply_share_one_concurrency_group():
    import yaml

    weekly = yaml.safe_load(Path(".github/workflows/asr-low-confidence-review.yml").read_text())
    commands = yaml.safe_load(Path(".github/workflows/commands.yml").read_text())
    job = commands["jobs"]["asr-low-confidence-apply"]
    assert weekly["concurrency"]["group"] == job["concurrency"]["group"]
    assert weekly["concurrency"]["cancel-in-progress"] is False
    assert job["concurrency"]["cancel-in-progress"] is False


def test_apply_is_accepted_with_a_trailing_line_break():
    import yaml

    commands = yaml.safe_load(Path(".github/workflows/commands.yml").read_text())
    condition = commands["jobs"]["asr-low-confidence-apply"]["if"]
    assert "github.event.comment.body == '/apply'" in condition
    listed = condition.split("contains(fromJSON('", 1)[1].split("'), github.event.comment.body)")[0]
    assert json.loads(listed) == ["/apply\n", "/apply\r\n"]
