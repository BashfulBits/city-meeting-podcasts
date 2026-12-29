"""Detection and repair of batched-decode failures in a finished transcript (review/67 §5.13)."""

from __future__ import annotations

import json
from types import SimpleNamespace

from citypods import asr, asr_repair


def seg(start, end, text, p=0.98):
    words = text.split()
    step = (end - start) / max(1, len(words))
    return {
        "start": start,
        "end": end,
        "text": text,
        "words": [
            {"w": w, "s": round(start + i * step, 3), "e": round(start + (i + 1) * step, 3), "p": p}
            for i, w in enumerate(words)
        ],
    }


def transcript_with_loop():
    """A roll call whose answers were replaced by one looped phrase, between normal speech."""
    segs = [
        seg(i * 5.0, i * 5.0 + 4.0, f"Sentence number {i} is ordinary speech.") for i in range(6)
    ]
    segs.append(seg(30.0, 36.0, "NEW SPEAKER 1. " * 6))
    segs.append(seg(36.0, 40.0, "NEW SPEAKER 1. " * 5))
    segs += [
        seg(40.0 + i * 5.0, 44.0 + i * 5.0, f"After the vote item {i} continues.") for i in range(6)
    ]
    return segs


def good_redecode(start, end):
    """What the sequential decoder returns for the window: absolute times, inside the loop."""
    words = "Commissioner Hall how do you vote Aye Commissioner Miller how do you vote Aye".split()
    return [
        SimpleNamespace(
            start=31.0,
            end=39.0,
            text=" ".join(words),
            words=[
                SimpleNamespace(word=w, start=31.0 + i * 0.5, end=31.4 + i * 0.5, probability=0.97)
                for i, w in enumerate(words)
            ],
        )
    ]


def test_loop_is_found_across_cues_with_its_phrase_and_repeat_count():
    segs = transcript_with_loop()
    [loop] = asr_repair.find_loops(segs)
    assert loop.phrase == "new speaker 1"
    assert loop.repeats == 11
    assert (loop.first, loop.last) == (6, 7)
    assert loop.start == 30.0 and loop.end <= 40.0


def test_ordinary_speech_and_short_repeats_are_not_loops():
    segs = [seg(0, 5, "no no no that is wrong"), seg(5, 10, "yes yes yes we agree")]
    assert asr_repair.find_loops(segs) == []
    assert asr_repair.find_loops([seg(0, 9, "thank you very much " * 3)]) == []


def test_repetition_that_real_speakers_produce_is_not_flagged():
    """From a dry run over 60 recent transcripts: these were real speech, and re-decoding them made
    the text worse (lost punctuation, case numbers fused)."""
    cases = [
        "Thank you. " * 7,  # public comment thanks
        "two six zero zero zero zero seven five",  # a case number read aloud
        "No, no, no, no, no, no, no, no, no.",  # nine
        "Aye. " * 9,  # a chorus
        "come on man " * 3 + "ok " * 4,
    ]
    for text in cases:
        assert asr_repair.find_loops([seg(0, 20, text)]) == [], text


def test_a_phrase_of_only_filler_characters_is_not_a_loop():
    assert asr_repair.find_loops([seg(0, 5, "a a a a a a")]) == []
    assert asr_repair.find_loops([seg(0, 5, "- - - - - -")]) == []
    assert asr_repair.find_loops([seg(0, 20, "ha " * 12)]) == []  # a short phrase needs more
    assert asr_repair.find_loops([seg(0, 20, "you " * 14)]) != []
    assert asr_repair.find_loops([seg(0, 20, "Eustis. " * 10)]) != []


def test_fragment_needs_low_confidence_few_words_and_a_long_silence_beside_it():
    quiet = [
        seg(0.0, 3.0, "Doe jouw tijd.", p=0.47),
        seg(300.0, 305.0, "Back to normal speech here."),
    ]
    assert asr_repair.find_fragments(quiet) == [0]
    confident = [seg(0.0, 3.0, "Aye.", p=0.95), seg(300.0, 305.0, "Back to normal speech here.")]
    assert asr_repair.find_fragments(confident) == []
    no_gap = [seg(0.0, 3.0, "Aye perfect.", p=0.3), seg(3.5, 8.0, "Moving on with the agenda.")]
    assert asr_repair.find_fragments(no_gap) == []
    many_words = [seg(0.0, 9.0, "one two three four five six", p=0.3), seg(400.0, 405.0, "ok then")]
    assert asr_repair.find_fragments(many_words) == []


def test_plan_gives_up_when_there_are_too_many_suspects():
    segs = []
    for i in range(asr_repair.MAX_SPANS + 1):
        base = i * 200.0
        segs.append(seg(base, base + 3.0, f"Hmm {i}.", p=0.2))
    plan = asr_repair.plan_repair(segs)
    assert plan.too_many


def test_repair_replaces_only_the_looped_segments_and_keeps_the_padding():
    segs = transcript_with_loop()
    plan = asr_repair.plan_repair(segs)
    result = asr_repair.apply_repair(segs, plan, good_redecode)
    texts = [s["text"] for s in result.segments]
    assert not any("NEW SPEAKER" in t for t in texts)
    assert "Sentence number 0 is ordinary speech." in texts
    assert "After the vote item 5 continues." in texts
    assert any(t.startswith("Commissioner Hall how do you vote") for t in texts)
    [note] = result.notes
    assert note["action"] == "redecoded" and note["phrase"] == "new speaker 1"
    assert result.changed
    starts = [s["start"] for s in result.segments]
    assert starts == sorted(starts)


def test_a_redecode_that_matches_the_original_changes_nothing():
    segs = [seg(0, 4, "Intro."), seg(4, 14, "boom " * 10), seg(14, 18, "Outro.")]
    plan = asr_repair.plan_repair(segs)
    assert plan.loops

    def same(start, end):
        return [
            SimpleNamespace(
                start=4.0,
                end=14.0,
                text="boom " * 10,
                words=[
                    SimpleNamespace(word="boom", start=4 + i, end=5 + i, probability=0.9)
                    for i in range(10)
                ],
            )
        ]

    result = asr_repair.apply_repair(segs, plan, same)
    assert [n["action"] for n in result.notes] == ["confirmed"]
    assert not result.changed
    assert result.segments == segs


def test_a_strong_loop_with_no_speech_in_the_redecode_is_dropped():
    """Text invented over music or crowd noise: the sequential decoder finds nothing there."""
    segs = transcript_with_loop()
    plan = asr_repair.plan_repair(segs)
    result = asr_repair.apply_repair(segs, plan, lambda a, b: [])
    [note] = result.notes
    assert note["action"] == "dropped" and note["words_after"] == 0
    assert result.changed
    assert not any("NEW SPEAKER" in s["text"] for s in result.segments)
    assert len(result.segments) == len(segs) - 2  # only the looped segments went


def test_a_redecode_that_loops_again_is_left_alone():
    segs = transcript_with_loop()
    plan = asr_repair.plan_repair(segs)

    def loops(start, end):
        looped = " ".join(["Mayor Redekop aye"] * 12)
        words = [
            SimpleNamespace(word=w, start=31 + i * 0.2, end=31.1 + i * 0.2, probability=0.9)
            for i, w in enumerate(looped.split())
        ]
        return [SimpleNamespace(start=31, end=39, text=looped, words=words)]

    result = asr_repair.apply_repair(segs, plan, loops)
    assert [n["reason"] for n in result.notes] == ["still-looping"]
    assert result.segments == segs


def test_fragments_are_dropped_without_a_redecode():
    segs = [
        seg(0.0, 3.0, "Music.", p=0.14),
        seg(207.0, 212.0, "Council will please come to order."),
    ]
    plan = asr_repair.plan_repair(segs)

    def forbidden(start, end):
        raise AssertionError("fragments must not trigger a re-decode")

    result = asr_repair.apply_repair(segs, plan, forbidden)
    assert [s["text"] for s in result.segments] == ["Council will please come to order."]
    assert result.notes[0]["action"] == "dropped"


def test_a_very_long_window_is_skipped_not_decoded():
    segs = [seg(i * 5.0, i * 5.0 + 4.0, f"Plain speech {i}.") for i in range(3)]
    segs.append(seg(15.0, 15.0 + asr_repair.MAX_WINDOW_S + 100, "again " * 6))
    plan = asr_repair.RepairPlan(
        loops=[asr_repair.Loop(3, 3, 15.0, 15.0 + asr_repair.MAX_WINDOW_S + 100, "again", 6)]
    )

    def forbidden(start, end):
        raise AssertionError("an over-long window must not be decoded")

    result = asr_repair.apply_repair(segs, plan, forbidden)
    assert [n["reason"] for n in result.notes] == ["window-too-long"]


def test_nearby_loops_share_one_decode_but_not_the_speech_between_them():
    segs = [seg(0.0, 4.0, "Opening remarks.")]
    segs.append(seg(10.0, 16.0, "alpha beta " * 10))
    segs.append(seg(20.0, 28.0, "A perfectly ordinary sentence between the two."))
    segs.append(seg(32.0, 38.0, "gamma delta " * 10))
    segs.append(seg(45.0, 49.0, "Closing remarks."))
    plan = asr_repair.plan_repair(segs)
    assert len(plan.loops) == 2
    calls = []

    def redecode(start, end):
        calls.append((start, end))
        return [
            SimpleNamespace(
                start=11.0, end=15.0, text="Alpha says yes.",
                words=[SimpleNamespace(word=w, start=11.0 + i, end=11.9 + i, probability=0.9)
                       for i, w in enumerate("Alpha says yes.".split())],
            ),
            SimpleNamespace(
                start=33.0, end=37.0, text="Gamma says no.",
                words=[SimpleNamespace(word=w, start=33.0 + i, end=33.9 + i, probability=0.9)
                       for i, w in enumerate("Gamma says no.".split())],
            ),
        ]  # fmt: skip

    result = asr_repair.apply_repair(segs, plan, redecode)
    assert len(calls) == 1  # one decode serves both loops
    texts = [s["text"] for s in result.segments]
    assert "A perfectly ordinary sentence between the two." in texts  # not replaced
    assert "Alpha says yes." in texts and "Gamma says no." in texts
    assert not any("alpha beta" in t for t in texts)


def test_replacement_is_trimmed_to_the_looped_interval():
    """A decoded segment that straddles the edge must not repeat words the original keeps."""
    segs = [seg(0.0, 9.0, "Before the vote."), seg(10.0, 16.0, "stop " * 10)]
    segs.append(seg(16.0, 20.0, "After the vote."))
    plan = asr_repair.plan_repair(segs)

    def straddling(start, end):
        timed = [("the", 8.0), ("vote", 9.0), ("Aye", 11.0), ("Aye", 12.5), ("Aye", 14.0),
                 ("After", 16.5), ("the", 17.5)]  # fmt: skip
        return [
            SimpleNamespace(
                start=8.0,
                end=18.4,
                text=" ".join(w for w, _ in timed),
                words=[
                    SimpleNamespace(word=w, start=t0, end=t0 + 0.8, probability=0.9)
                    for w, t0 in timed
                ],
            )
        ]

    result = asr_repair.apply_repair(segs, plan, straddling)
    middle = [s for s in result.segments if 10.0 <= s["start"] < 16.0]
    assert [w["w"] for s in middle for w in s["words"]] == ["Aye", "Aye", "Aye"]
    assert middle[0]["text"] == "Aye Aye Aye"


def test_the_decode_window_includes_padding_where_the_transcript_has_no_text():
    segs = [seg(100.0, 104.0, "boom " * 10)]
    window = asr_repair._windows(segs, asr_repair.find_loops(segs))[0]
    assert window.start == 80.0 and window.end >= 124.0
    early_segs = [seg(0.0, 9.0, "x x x x x x x x x x")]
    early = asr_repair._windows(early_segs, [asr_repair.Loop(0, 0, 3.0, 8.0, "x", 8)])[0]
    assert early.start == 0.0


def test_the_decode_window_covers_whole_replacement_segments_before_padding():
    """A loop can start mid-segment; the segment is replaced whole, so its audio must be decoded."""
    segs = [seg(50.0, 90.0, "Aye. " + "no " * 8)]
    loop = asr_repair.Loop(0, 0, 80.0, 89.0, "no", 8)
    window = asr_repair._windows(segs, [loop])[0]
    assert window.start == 50.0 - asr_repair.WINDOW_PAD_S
    assert window.end == 90.0 + asr_repair.WINDOW_PAD_S


def test_artifacts_regenerate_a_decoders_own_output_byte_for_byte():
    """The repair rebuilds both files from the sidecar, so an untouched transcript must come
    back identical or every repaired transcript would carry unrelated diffs."""
    decoded = [
        SimpleNamespace(
            start=1.0,
            end=3.5,
            text=" Hello there.",
            words=[
                SimpleNamespace(word=" Hello", start=1.0, end=1.4, probability=0.9876),
                SimpleNamespace(word=" there.", start=1.5, end=3.5, probability=0.5),
            ],
        )
    ]
    vtt, words = asr._to_vtt(decoded), asr._to_words_json(decoded)
    doc = json.loads(words)
    assert asr_repair.build_artifacts(doc["segments"], basis=doc["basis"]) == (vtt, words)


def test_artifacts_record_what_was_repaired():
    segs = transcript_with_loop()
    result = asr_repair.apply_repair(segs, asr_repair.plan_repair(segs), good_redecode)
    vtt, words = asr_repair.build_artifacts(result.segments, notes=result.notes)
    doc = json.loads(words)
    assert doc["repairs"]["version"] == asr_repair.REPAIR_VERSION
    assert doc["repairs"]["spans"][0]["action"] == "redecoded"
    assert b"NEW SPEAKER" not in vtt


def test_repaired_keys_are_new_content_addressed_and_keep_the_asr_prefix():
    vtt, words = b"WEBVTT\n", b"{}"
    a, b = asr_repair.repaired_keys(
        "transcripts/s/uid-asr-abc123.vtt", "transcripts/s/uid-asr-abc123.words.json", vtt, words
    )
    assert a.startswith("transcripts/s/uid-asr-abc123-fix") and a.endswith(".vtt")
    assert b.startswith("transcripts/s/uid-asr-abc123-fix") and b.endswith(".words.json")
    again, _ = asr_repair.repaired_keys(a, b, vtt, words)
    assert again == a  # re-auditing replaces the suffix instead of stacking another
    other, _ = asr_repair.repaired_keys(
        "transcripts/s/uid-asr-abc123.vtt", "transcripts/s/uid-asr-abc123.words.json", vtt, b"{ }"
    )
    assert other != a


# ── Low-confidence (unintelligible audio) flag, GH#3215 ───────────────────────


def speech(start, minutes, p):
    """*minutes* of 10 s segments with eight words each, every word at probability *p*."""
    return [
        seg(start + i * 10.0, start + i * 10.0 + 9.0, "one two three four five six seven eight", p)
        for i in range(int(minutes * 6))
    ]


POLICY = asr_repair.DEFAULT_LOW_CONFIDENCE_POLICY


def said(start, count, p, step=1.0):
    """One segment of *count* words at probability *p*, one every *step* seconds."""
    words = [
        {"w": "x", "s": start + i * step, "e": start + i * step + 0.5, "p": p} for i in range(count)
    ]
    return {"start": start, "end": words[-1]["e"], "text": "x " * count, "words": words}


def units(segs, policy=POLICY):
    return asr_repair.confidence_units(segs, policy)


def test_units_are_cut_where_confidence_changes_inside_one_minute():
    segs = [said(0.0, 28, 0.95), said(28.0, 28, 0.3), said(56.0, 28, 0.95)]
    got = units(segs)
    assert [round(u.mean_p, 1) >= 0.8 for u in got] == [True, False, True]
    assert abs(got[1].start - 28) <= 2 and abs(got[1].end - 56) <= 2
    report = asr_repair.find_low_confidence(segs)
    assert [(s.start, s.end) for s in report.spans] == [(got[1].start, got[1].end)]


def test_a_pause_cuts_and_a_long_stretch_is_bounded():
    got = units([said(0.0, 20, 0.95), said(60.0, 20, 0.95)])
    assert [(u.start, u.end) for u in got] == [(0.0, 19.5), (60.0, 79.5)]
    long = units([said(0.0, 300, 0.95)])
    assert all(u.end - u.start <= POLICY.max_unit_s for u in long)
    assert sum(u.words for u in long) == 300


def test_scattered_words_between_short_silences_join_into_a_judgeable_unit():
    segs = [said(t, 3, 0.3) for t in (0.0, 10.0, 20.0, 30.0)]
    assert [(u.words, u.start, u.end) for u in units(segs)] == [(12, 0.0, 32.5)]
    assert len(asr_repair.find_low_confidence(segs).spans) == 1
    far = [said(t, 3, 0.3) for t in (0.0, 100.0)]
    assert [u.words for u in units(far)] == [3, 3]
    assert asr_repair.find_low_confidence(far).spans == []


def test_real_speech_is_not_flagged():
    report = asr_repair.find_low_confidence(speech(0.0, 5, 0.96))
    assert report.spans == [] and report.flagged_words == 0
    assert report.scored_words == 5 * 6 * 8


def test_a_hum_stretch_is_flagged_and_adjoining_units_merge():
    segs = speech(0.0, 2, 0.96) + speech(120.0, 3, 0.4) + speech(300.0, 2, 0.95)
    report = asr_repair.find_low_confidence(segs)
    assert len(report.spans) == 1
    span = report.spans[0]
    assert abs(span.start - 120) <= 5 and abs(span.end - 300) <= 5
    assert abs(span.words - 3 * 6 * 8) <= 8 and span.mean_p < 0.45
    assert report.flagged_words == span.words


def test_flagged_units_separated_by_good_speech_or_silence_stay_separate_spans():
    segs = [said(0.0, 30, 0.3), said(30.0, 30, 0.97), said(60.0, 30, 0.3), said(200.0, 30, 0.3)]
    assert len(asr_repair.find_low_confidence(segs).spans) == 3


def test_the_threshold_is_strict_and_sparse_units_are_not_judged():
    assert asr_repair.find_low_confidence(speech(0.0, 1, 0.7)).spans == []
    few = [seg(0.0, 5.0, "uh huh you", 0.1)]  # fewer than LOW_CONFIDENCE_MIN_WORDS
    report = asr_repair.find_low_confidence(few)
    assert report.spans == [] and report.scored_words == 3


def test_a_few_garbled_words_in_real_speech_do_not_cut_or_flag_it():
    segs = speech(0.0, 1, 0.97)
    segs[0]["words"][0]["p"] = 0.05
    segs[1]["words"][0]["p"] = 0.1
    assert len(units(segs)) == 1
    assert asr_repair.find_low_confidence(segs).spans == []


def test_words_without_a_probability_are_ignored():
    segs = speech(0.0, 1, 0.3)
    for s in segs:
        for w in s["words"]:
            del w["p"]
    report = asr_repair.find_low_confidence(segs)
    assert (report.scored_words, report.spans) == (0, [])
    assert report.as_dict() == {
        "v": asr_repair.LOW_CONFIDENCE_VERSION,
        "scored_words": 0,
        "flagged_words": 0,
        "flagged_seconds": 0,
    }


def test_units_do_not_depend_on_how_the_decoder_cut_segments():
    one = [said(0.0, 40, 0.3)]
    many = [said(float(i), 1, 0.3) for i in range(40)]
    assert units(one) == units(many)


def test_the_report_caps_listed_spans_but_counts_them_all(monkeypatch):
    monkeypatch.setattr(asr_repair, "LOW_CONFIDENCE_MAX_SPANS", 2)
    segs = [said(k * 100.0, 20, 0.3) for k in range(4)]
    data = asr_repair.find_low_confidence(segs).as_dict()
    assert len(data["spans"]) == 2 and data["spans_omitted"] == 2
    assert data["flagged_seconds"] == 78
    assert data["spans"][0] == {"start": 0, "end": 20, "words": 20, "mean_p": 0.3}
