"""Tests for the backend-neutral diarization CPU stages, the sidecar and the re-cut operation.

Everything here is synthetic numpy: no model, no audio, no sherpa.  The sherpa-faithful
arithmetic (frame/sample mapping, round-half-up speaker count, merge rule) is pinned with small
hand-checkable cases; the 109-clip agreement with sherpa itself is recorded in review/72 §11.7.
"""

from __future__ import annotations

import hashlib
import json
import math

import numpy as np
import pytest

from citypods import diarize_cpu as cpu
from citypods.diarize import attach_transcript_words
from citypods.diarize_sidecar import (
    DiarizeSidecar,
    attach_transcript,
    carry_embeddings,
    embedding_version,
    recut,
)

NFR = 589  # segmentation frames per window
SHIFT = cpu.window_shift_samples()  # 48_000


def _classes(active_a: tuple[int, int], active_b: tuple[int, int], n_win: int = 4) -> np.ndarray:
    """Per-window powerset classes (local speaker 0 = A, 1 = B) on the global frame grid."""
    cls = np.zeros((n_win, NFR), np.int8)
    for i in range(n_win):
        start = int(np.float32(i) * SHIFT / cpu.FRAME_SHIFT + np.float32(0.5))
        for f in range(NFR):
            g = start + f
            if active_a[0] <= g < active_a[1]:
                cls[i, f] = 1  # local speaker 0
            elif active_b[0] <= g < active_b[1]:
                cls[i, f] = 2  # local speaker 1
    return cls


def _unit(v) -> np.ndarray:
    v = np.asarray(v, np.float32)
    return v / np.linalg.norm(v)


def _spread_centres(n: int, dim: int = 12) -> list[np.ndarray]:
    """Unit centres 360/n degrees apart in a plane (n <= 3: >= 1.7 apart, above the 1.449 cut)."""
    out = []
    for k in range(n):
        v = np.zeros(dim, np.float32)
        v[0], v[1] = math.cos(2 * math.pi * k / n), math.sin(2 * math.pi * k / n)
        out.append(v)
    return out


def _clustered(rng: np.random.Generator, centres: list[np.ndarray], per: int, noise: float = 0.05):
    x = np.concatenate([c + noise * rng.standard_normal((per, len(c))) for c in centres])
    truth = np.repeat(np.arange(len(centres)), per)
    return x.astype(np.float32), truth


def _same_partition(a: np.ndarray, b: np.ndarray) -> bool:
    pairs = set(zip(a.tolist(), b.tolist(), strict=True))
    return len(pairs) == len(set(a.tolist())) == len(set(b.tolist()))


# ---------------------------------------------------------------------------------------------
# clustering
# ---------------------------------------------------------------------------------------------
def test_threshold_to_cut_matches_sherpa_scale() -> None:
    assert cpu.threshold_to_cut(1.05) == pytest.approx(math.sqrt(2.1))
    assert 1.440 <= cpu.threshold_to_cut(1.05) <= 1.450  # exact-match range found against sherpa


def test_complete_linkage_numpy_matches_scipy() -> None:
    scipy_h = pytest.importorskip("scipy.cluster.hierarchy")
    rng = np.random.default_rng(0)
    centres = [_unit(rng.standard_normal(16)) for _ in range(4)]
    x, _ = _clustered(rng, centres, per=25, noise=0.25)
    ours = cpu._complete_linkage_numpy(cpu.unit_normalise(x))
    ref = scipy_h.linkage(cpu.unit_normalise(x).astype(np.float64), "complete")
    np.testing.assert_allclose(np.sort(ours[:, 2]), np.sort(ref[:, 2]), rtol=1e-4, atol=1e-5)
    for thr in (0.05, 0.2, 0.6, 1.05, 1.8):
        theirs = scipy_h.fcluster(ref, cpu.threshold_to_cut(thr), "distance")
        assert _same_partition(cpu.cut_tree(ours, len(x), thr), theirs), thr
        assert _same_partition(cpu.cut_tree(ref.astype(np.float32), len(x), thr), theirs), thr


def test_cut_tree_recovers_separated_clusters_and_nests() -> None:
    rng = np.random.default_rng(1)
    x, truth = _clustered(rng, _spread_centres(3), per=10, noise=0.02)
    tree = cpu._complete_linkage_numpy(cpu.unit_normalise(x))
    assert _same_partition(cpu.cut_tree(tree, len(x), 1.05), truth)
    # a lower threshold only ever splits clusters (labels nest)
    coarse, fine = cpu.cut_tree(tree, len(x), 1.05), cpu.cut_tree(tree, len(x), 1e-4)
    assert len(set(fine.tolist())) >= len(set(coarse.tolist()))
    for f in set(fine.tolist()):
        assert len({coarse[i] for i in np.flatnonzero(fine == f)}) == 1


def test_complete_linkage_degenerate_sizes() -> None:
    assert cpu.complete_linkage(np.ones((1, 4), np.float32)).shape == (0, 4)
    assert cpu.cut_tree(np.zeros((0, 4), np.float32), 1, 1.05).tolist() == [0]


# ---------------------------------------------------------------------------------------------
# item selection and turn assembly
# ---------------------------------------------------------------------------------------------
def test_select_items_excludes_overlap_and_short_speakers() -> None:
    cls = np.zeros((2, NFR), np.int8)
    cls[0, 100:200] = 1  # speaker 0 alone for 100 frames
    cls[0, 300:340] = 4  # speakers 0 and 1 together: overlapped frames are dropped
    cls[1, 50:55] = 2  # speaker 1: only 5 frames -> skipped (< 10)
    items, spans = cpu.select_items(cpu.activity_from_classes(cls), SHIFT, 400_000)
    assert items == [(0, 0)]
    f32 = np.float32
    assert spans[0] == [
        (int(f32(100) / NFR * cpu.WINDOW_SAMPLES), int(f32(200) / NFR * cpu.WINDOW_SAMPLES))
    ]


def test_select_items_run_active_at_window_end_closes_one_frame_early() -> None:
    cls = np.zeros((2, NFR), np.int8)
    cls[1, 500:] = 3  # local speaker 2 until the last frame of window 1
    items, spans = cpu.select_items(cpu.activity_from_classes(cls), SHIFT, 400_000)
    assert items == [(1, 2)]
    f32 = np.float32
    start = int(f32(500) / NFR * cpu.WINDOW_SAMPLES + f32(SHIFT))
    end = int(f32(NFR - 1) / NFR * cpu.WINDOW_SAMPLES + f32(SHIFT))
    assert spans[0] == [(start, end)]


def _two_speaker_case():
    n_samples = cpu.WINDOW_SAMPLES + 3 * SHIFT
    cls = _classes((0, 300), (300, 600))
    act = cpu.activity_from_classes(cls)
    items, _ = cpu.select_items(act, SHIFT, n_samples)
    return n_samples, cls, act, items


def test_assemble_two_speakers_gives_two_ordered_turns() -> None:
    n_samples, _cls, act, items = _two_speaker_case()
    # local 0 -> cluster 0 (A), local 1 -> cluster 1 (B) in every window
    labels = np.array([0 if s == 0 else 1 for _w, s in items])
    turns = cpu.assemble_turns(act, items, labels, n_samples, shift=SHIFT)
    assert [t["cluster"] for t in turns] == ["0", "1"]
    scale, off = cpu.FRAME_SHIFT / cpu.SAMPLE_RATE, 0.5 * cpu.FRAME_RF / cpu.SAMPLE_RATE
    assert turns[0]["start"] == pytest.approx(0 * scale + off)
    assert turns[0]["end"] == pytest.approx(299 * scale + off, abs=2 * scale)
    assert turns[1]["start"] == pytest.approx(300 * scale + off, abs=2 * scale)
    assert not any(t["overlap"] for t in turns)
    assert cpu.cluster_summary(turns) == [
        {"cluster": "0", "turn_count": 1},
        {"cluster": "1", "turn_count": 1},
    ]


def test_assemble_merges_same_speaker_gaps_inclusive_and_drops_short_turns() -> None:
    n_samples = cpu.WINDOW_SAMPLES + 3 * SHIFT
    scale = cpu.FRAME_SHIFT / cpu.SAMPLE_RATE
    gap_ok = int(0.5 / scale)  # 29 frames = 0.489 s: merged
    gap_no = int(0.5 / scale) + 2  # 31 frames = 0.523 s: kept apart
    for gap, expected in ((gap_ok, 1), (gap_no, 2)):
        cls = np.zeros((4, NFR), np.int8)
        for i in range(4):
            st = int(np.float32(i) * SHIFT / cpu.FRAME_SHIFT + np.float32(0.5))
            for f in range(NFR):
                g = st + f
                if 20 <= g < 140 or 140 + gap <= g < 260:
                    cls[i, f] = 1
        act = cpu.activity_from_classes(cls)
        items, _ = cpu.select_items(act, SHIFT, n_samples)
        turns = cpu.assemble_turns(
            act, items, np.zeros(len(items), np.int64), n_samples, shift=SHIFT
        )
        assert len(turns) == expected, (gap, turns)
    # a 0.2 s burst is shorter than min_duration_on (0.3 s) and is dropped
    cls = np.zeros((4, NFR), np.int8)
    cls[:, 100:112] = 1
    act = cpu.activity_from_classes(cls)
    items, _ = cpu.select_items(act, SHIFT, n_samples)
    assert (
        cpu.assemble_turns(act, items, np.zeros(len(items), np.int64), n_samples, shift=SHIFT) == []
    )


def test_speaker_count_rounds_half_up_like_cpp() -> None:
    """With two overlapping windows a frame is covered by (1 active, 1 inactive) = mean 0.5.

    C++ `(x + 0.5)` truncation gives 1; numpy `rint` would give 0 and silently drop the speech.
    """
    n_samples = cpu.WINDOW_SAMPLES + SHIFT  # exactly two windows
    cls = np.zeros((2, NFR), np.int8)
    cls[0, 400:] = 1  # window 0 sees speech in its tail ...
    # ... window 1 (offset 178 frames) covers the same global frames 400..588 as its frames 222..410
    # but marks them silent, so those frames have count/weight = 1/2
    act = cpu.activity_from_classes(cls)
    items = [(0, 0)]
    turns = cpu.assemble_turns(act, items, np.zeros(1, np.int64), n_samples, shift=SHIFT)
    assert turns, "frames with a 0.5 speaker average must count as speech"


def test_single_window_audio_uses_local_speakers_without_clustering() -> None:
    cls = np.zeros((1, NFR), np.int8)
    cls[0, 100:300] = 2
    turns = cpu.assemble_turns(
        cpu.activity_from_classes(cls), [], np.zeros(0, np.int64), 100_000, shift=SHIFT
    )
    assert [t["cluster"] for t in turns] == ["1"]  # local speaker 1


# ---------------------------------------------------------------------------------------------
# sidecar and re-cut
# ---------------------------------------------------------------------------------------------
def _sidecar(threshold: float = 1.05) -> tuple[DiarizeSidecar, list[dict]]:
    """Two speakers; A's embeddings form two sub-groups (windows 0 and 1) that merge at 1.05."""
    n_samples, cls, act, items = _two_speaker_case()
    rng = np.random.default_rng(3)
    base = np.zeros(24, np.float32)
    base[0] = 1.0
    other = -base  # distance 2.0 from A: always separate
    a_shift = np.zeros(24, np.float32)  # distance 0.9 from `base`: one cluster at 1.05 (cut 1.449)
    a_shift[0], a_shift[1] = 0.5951, 0.8037  # 2 - 2cos = 0.81
    emb = []
    for w, s in items:
        centre = (
            other if s == 1 else (base if w == 0 else a_shift)
        )  # A is only heard in windows 0, 1
        emb.append(centre + 0.01 * rng.standard_normal(24))
    emb = np.asarray(emb, np.float32)
    tree = cpu.complete_linkage(emb)
    labels = cpu.cut_tree(tree, len(items), threshold)
    sidecar = DiarizeSidecar(
        recipe={
            "engine": "test",
            "window_shift_ratio": cpu.DEFAULT_WINDOW_SHIFT_RATIO,
            "min_duration_on": cpu.DEFAULT_MIN_ON,
            "min_duration_off": cpu.DEFAULT_MIN_OFF,
            "clustering": {"method": "complete", "threshold": threshold},
        },
        n_samples=n_samples,
        classes=cls,
        items=np.asarray(items, np.int32),
        emb=emb.astype(np.float16),
        tree=tree,
    )
    published = cpu.assemble_turns(act, items, labels, n_samples, shift=SHIFT)
    return sidecar, published


def test_sidecar_round_trip_keeps_dtypes_and_recipe() -> None:
    sidecar, _ = _sidecar()
    back = DiarizeSidecar.from_bytes(sidecar.to_bytes())
    assert back.emb.dtype == np.float16 and back.tree.dtype == np.float32
    assert back.classes.dtype == np.int8 and back.items.dtype == np.int32
    np.testing.assert_array_equal(back.emb, sidecar.emb)
    np.testing.assert_array_equal(back.tree, sidecar.tree)
    assert back.recipe == sidecar.recipe and back.n_samples == sidecar.n_samples


def test_sidecar_rejects_unknown_schema() -> None:
    sidecar, _ = _sidecar()
    import io

    with np.load(io.BytesIO(sidecar.to_bytes())) as z:
        arrays = {k: z[k] for k in z.files}
    arrays["meta"] = np.frombuffer(b'{"schema": 99, "n_samples": 1, "recipe": {}}', np.uint8)
    buf = io.BytesIO()
    np.savez_compressed(buf, **arrays)
    with pytest.raises(ValueError, match="schema"):
        DiarizeSidecar.from_bytes(buf.getvalue())


def test_recut_at_stored_threshold_reproduces_published_turns() -> None:
    sidecar, published = _sidecar()
    again = recut(DiarizeSidecar.from_bytes(sidecar.to_bytes()))
    assert [(t["cluster"], t["start"], t["end"]) for t in again.turns] == [
        (t["cluster"], t["start"], t["end"]) for t in published
    ]


def test_recut_lower_threshold_splits_a_cluster_without_touching_the_other() -> None:
    sidecar, published = _sidecar()
    assert len({t["cluster"] for t in published}) == 2
    assert len(set(sidecar.labels().tolist())) == 2
    split = recut(sidecar, threshold=0.05)
    assert len(set(split.labels.tolist())) == 3  # A's two sub-groups separate, B stays one
    b_before = [(t["start"], t["end"]) for t in published if t["cluster"] == "1"]
    b_after = [(t["start"], t["end"]) for t in split.turns if t["start"] >= b_before[0][0] - 1e-9]
    assert b_before[0] in b_after


def test_recut_only_clusters_leaves_other_clusters_labels_alone() -> None:
    sidecar, published = _sidecar()
    a_cluster = published[0]["cluster"]
    local = recut(sidecar, threshold=0.05, only_clusters={a_cluster})
    labels0 = sidecar.labels()
    pick = labels0 == int(a_cluster)
    assert (local.labels[~pick] == labels0[~pick]).all()
    assert len(set(local.labels[pick].tolist())) == 2
    assert min(local.labels[pick]) > labels0.max()  # fresh ids above the existing range


def test_carry_embeddings_keeps_unchanged_spans_and_flags_the_rest() -> None:
    old = [
        {"start": 0.0, "end": 5.0, "cluster": "0", "embedding": [1.0]},
        {"start": 5.0, "end": 9.0, "cluster": "1", "embedding": [2.0], "embedding_truncated": True},
    ]
    new = [
        {
            "start": 0.0,
            "end": 5.0,
            "cluster": "7",
        },  # same span, new cluster id: keeps its voiceprint
        {"start": 5.0, "end": 7.0, "cluster": "8"},  # span changed
        {"start": 7.0, "end": 9.0, "cluster": "9"},
    ]
    assert carry_embeddings(new, old) == 2
    assert new[0]["embedding"] == [1.0] and "needs_embedding" not in new[0]
    assert new[1]["needs_embedding"] and "embedding" not in new[1]


def test_embedding_version_changes_with_front_end_and_model() -> None:
    base = embedding_version()
    assert base.startswith("nemo-titanet-small/fe-")
    assert embedding_version(front_end={"fmax": 8000}) != base
    assert embedding_version("wespeaker-resnet34") != base


# ---------------------------------------------------------------------------------------------
# snapping to words
# ---------------------------------------------------------------------------------------------
def _words(*spans: tuple[float, float]) -> list[tuple[float, float]]:
    return list(spans)


def test_snap_edge_inside_word_includes_it_when_mostly_inside() -> None:
    words = _words((9.0, 9.8), (10.0, 10.5), (10.6, 11.0))
    turns = [{"start": 0.0, "end": 10.4, "cluster": "0"}]  # cuts the 10.0-10.5 word at 80%
    out = cpu.snap_turns_to_words(turns, words)
    assert out[0]["end"] == pytest.approx(10.5)
    assert out[0]["raw_end"] == pytest.approx(10.4)


def test_snap_edge_inside_word_excludes_it_when_mostly_outside() -> None:
    words = _words((9.0, 9.8), (10.0, 10.5), (10.6, 11.0))
    out = cpu.snap_turns_to_words([{"start": 0.0, "end": 10.1, "cluster": "0"}], words)
    assert out[0]["end"] == pytest.approx(10.0)


def test_snap_never_moves_an_edge_more_than_max_shift() -> None:
    words = _words((9.0, 12.5))  # one very long "word" around the edge
    out = cpu.snap_turns_to_words(
        [{"start": 0.0, "end": 10.0, "cluster": "0"}], words, max_shift=1.0
    )
    assert 9.0 <= out[0]["end"] <= 11.0
    assert abs(out[0]["end"] - 10.0) <= 1.0 + 1e-9


def test_snap_abutting_turns_of_different_clusters_meet_at_the_gap_midpoint() -> None:
    words = _words((1.0, 1.4), (1.5, 2.0), (2.4, 2.8), (2.9, 3.3))
    turns = [
        {"start": 1.0, "end": 2.1, "cluster": "0"},
        {"start": 2.2, "end": 3.3, "cluster": "1"},
    ]
    out = cpu.snap_turns_to_words(turns, words)
    assert out[0]["end"] == pytest.approx(2.2)  # midpoint of the 2.0 -> 2.4 gap
    assert out[1]["start"] == pytest.approx(2.2)


def test_snap_midpoint_rule_ignores_a_boundary_that_is_not_in_the_gap() -> None:
    # boundary 2.6 cuts the word (2.4-3.0); the gap before it is 1.8 s of silence. The boundary
    # must snap to the word edge (2.4), not be dragged to the middle of that silence.
    words = _words((0.1, 0.6), (2.4, 3.0), (3.2, 3.6))
    turns = [{"start": 0.0, "end": 2.6, "cluster": "0"}, {"start": 2.6, "end": 5.0, "cluster": "1"}]
    out = cpu.snap_turns_to_words(turns, words)
    assert out[0]["end"] == pytest.approx(2.4) and out[1]["start"] == pytest.approx(2.4)


def test_snap_leaves_same_cluster_overlap_and_wordless_turns_alone() -> None:
    words = _words((1.0, 1.4), (1.5, 2.0))
    same = [{"start": 1.0, "end": 1.7, "cluster": "0"}, {"start": 2.5, "end": 3.0, "cluster": "0"}]
    out = cpu.snap_turns_to_words(same, words)
    assert out[1]["start"] == 2.5 and out[1]["end"] == 3.0  # no words there: untouched
    overlap = [
        {"start": 1.0, "end": 2.0, "cluster": "0"},
        {"start": 1.5, "end": 3.0, "cluster": "1"},
    ]
    out = cpu.snap_turns_to_words(overlap, words)
    assert out[0]["end"] == pytest.approx(2.0) and out[1]["start"] == pytest.approx(1.5)


def test_snap_without_words_returns_copies() -> None:
    turns = [{"start": 0.0, "end": 1.0, "cluster": "0"}]
    out = cpu.snap_turns_to_words(turns, [])
    assert out == turns and out[0] is not turns[0]


# ---------------------------------------------------------------------------------------------
# joining the transcript
# ---------------------------------------------------------------------------------------------
def test_attach_transcript_hashes_match_production_attach() -> None:
    words = {
        "words": [
            {"word": " hello", "start": 0.0, "end": 0.4},
            {"word": "world ", "start": 0.5, "end": 0.9},
            {"word": "again", "start": 2.0, "end": 2.4},
            {"word": "", "start": 3.0, "end": 3.1},  # blank text is ignored
        ]
    }
    turns = [
        {"start": 0.0, "end": 1.0, "cluster": "0"},
        {"start": 1.8, "end": 2.6, "cluster": "1"},
    ]
    prod = [dict(t) for t in turns]
    attach_transcript_words(prod, words)
    ours = attach_transcript(turns, words, snap=False)
    for a, b in zip(prod, ours, strict=True):
        assert a["transcript_word_count"] == b["transcript_word_count"]
        assert a["transcript_text_hash"] == b["transcript_text_hash"]
    assert ours[0]["transcript_text_hash"] == hashlib.sha256(b"hello world").hexdigest()


def test_attach_transcript_snaps_then_hashes_and_does_not_mutate_input() -> None:
    words = {"words": [{"w": "a", "s": 0.0, "e": 1.0}, {"w": "b", "s": 1.05, "e": 2.0}]}
    turns = [{"start": 0.0, "end": 1.6, "cluster": "0"}]  # edge cuts the word "b" (58% inside)
    out = attach_transcript(turns, words, snap=True)
    assert out[0]["end"] == pytest.approx(2.0) and out[0]["transcript_word_count"] == 2
    assert turns[0]["end"] == 1.6 and "transcript_word_count" not in turns[0]


# ---------------------------------------------------------------------------------------------
# engine artifact: keyed on audio + recipe, never on the transcript
# ---------------------------------------------------------------------------------------------
def _recipe(threshold: float = 1.05, engine: str = "tpu-jax") -> dict:
    from citypods.diarize_engine import engine_recipe

    return engine_recipe(
        model="sherpa-onnx/pyannote-segmentation-3.0",
        embedding_model="nemo-titanet-small",
        threshold=threshold,
        engine=engine,
    )


def test_engine_spec_hash_depends_on_audio_and_recipe_only() -> None:
    from citypods.diarize_engine import engine_spec_hash

    base = engine_spec_hash("audio/a.m4a", _recipe(), pipeline_version="4")
    assert engine_spec_hash("audio/a.m4a", _recipe(), pipeline_version="4") == base
    assert len(base) == 12
    assert engine_spec_hash("audio/b.m4a", _recipe(), pipeline_version="4") != base
    assert engine_spec_hash("audio/a.m4a", _recipe(threshold=0.9), pipeline_version="4") != base
    assert (
        engine_spec_hash("audio/a.m4a", _recipe(engine="sherpa-onnx"), pipeline_version="4") != base
    )
    assert engine_spec_hash("audio/a.m4a", _recipe(), pipeline_version="5") != base


def test_engine_spec_hash_signature_has_no_transcript_input() -> None:
    import inspect

    from citypods.diarize_engine import engine_spec_hash

    assert set(inspect.signature(engine_spec_hash).parameters) == {
        "audio",
        "recipe",
        "pipeline_version",
    }


def test_engine_keys_and_round_trip() -> None:
    from citypods.diarize_engine import build_engine_artifact, engine_keys, parse_engine_artifact

    keys = engine_keys("src1", "ep9", "abc123def456")
    assert keys.artifact == "diarization/src1/ep9-engine-abc123def456.json"
    assert keys.sidecar == "diarization/src1/ep9-engine-abc123def456.sidecar.npz"
    turns = [
        {"start": 0.0, "end": 2.0, "cluster": "0", "overlap": False, "embedding": [0.1, 0.2]},
        {"start": 2.0, "end": 4.0, "cluster": "1", "overlap": False},
    ]
    obj = build_engine_artifact(turns, recipe=_recipe(), sidecar_key=keys.sidecar)
    back = parse_engine_artifact(json.dumps(obj))
    assert back.turns == turns and back.sidecar_key == keys.sidecar
    assert back.clusters == [{"cluster": "0", "turn_count": 1}, {"cluster": "1", "turn_count": 1}]
    assert back.embedding_version == _recipe()["embedding_version"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda o: o.update(schema=99),
        lambda o: o.update(turns="nope"),
        lambda o: o["turns"].append({"start": 3.0, "end": 1.0, "cluster": "0"}),
        lambda o: o["turns"].append({"start": "a", "end": 1.0, "cluster": "0"}),
        lambda o: o.pop("recipe"),
    ],
)
def test_parse_engine_artifact_rejects_malformed(mutate) -> None:
    from citypods.diarize_engine import build_engine_artifact, parse_engine_artifact

    obj = build_engine_artifact([{"start": 0.0, "end": 1.0, "cluster": "0"}], recipe=_recipe())
    mutate(obj)
    with pytest.raises(ValueError):
        parse_engine_artifact(obj)


def test_retranscription_changes_only_the_join_not_the_engine_turns() -> None:
    from citypods.diarize_engine import (
        attach_for_publish,
        build_engine_artifact,
        parse_engine_artifact,
    )

    turns = [
        {"start": 0.0, "end": 2.6, "cluster": "0", "overlap": False},
        {"start": 2.6, "end": 5.0, "cluster": "1", "overlap": False},
    ]
    art = parse_engine_artifact(build_engine_artifact(turns, recipe=_recipe()))
    first = {
        "words": [
            {"w": "hello", "s": 0.1, "e": 0.6},
            {"w": "there", "s": 2.4, "e": 3.0},
            {"w": "yes", "s": 3.2, "e": 3.6},
        ]
    }
    second = {
        "words": [
            {"w": "hello", "s": 0.1, "e": 0.6},
            {"w": "thanks", "s": 2.5, "e": 2.9},
            {"w": "okay", "s": 3.2, "e": 3.6},
        ]
    }
    a, b = attach_for_publish(art, first), attach_for_publish(art, second)
    assert art.turns == turns  # engine output untouched by either transcript
    assert a[0]["transcript_text_hash"] == b[0]["transcript_text_hash"]  # same words in turn 0
    assert a[1]["transcript_text_hash"] != b[1]["transcript_text_hash"]  # evidence follows the text
    assert a[1]["start"] == pytest.approx(2.4) and b[1]["start"] == pytest.approx(
        2.5
    )  # edge snapped


def test_recluster_cli_end_to_end(tmp_path, capsys) -> None:
    """The documented operator command: re-cut from files, carry voiceprints, flag the rest."""
    import importlib.util
    from pathlib import Path

    from citypods.diarize_engine import build_engine_artifact, parse_engine_artifact

    spec = importlib.util.spec_from_file_location(
        "recluster_diarization",
        Path(__file__).resolve().parents[1] / "scripts" / "recluster_diarization.py",
    )
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)

    sidecar, published = _sidecar()
    for t in published:
        t["embedding"] = [float(len(t["cluster"])), 0.5]
    (tmp_path / "e.json").write_text(
        json.dumps(build_engine_artifact(published, recipe=_recipe(), sidecar_key="k"))
    )
    (tmp_path / "s.npz").write_bytes(sidecar.to_bytes())

    out = tmp_path / "out.json"
    rc = cli.main(
        [
            str(tmp_path / "e.json"),
            str(tmp_path / "s.npz"),
            "--threshold",
            "0.05",
            "--operator",
            "test",
            "-o",
            str(out),
        ]
    )
    assert rc == 0
    new = parse_engine_artifact(out.read_bytes())
    assert len(new.clusters) >= 2
    assert new.recipe["recut"]["parent_threshold"] == pytest.approx(1.05)
    assert new.recipe["recut"]["operator"] == "test"
    assert new.recipe["clustering"]["threshold"] == pytest.approx(0.05)
    assert "needing a new voiceprint" in capsys.readouterr().out
    assert {"embedding", "needs_embedding"} & set().union(*(t.keys() for t in new.turns))
    # the inputs are never modified
    assert json.loads((tmp_path / "e.json").read_text())["turns"] == published


def test_recluster_cli_same_threshold_changes_nothing(tmp_path) -> None:
    import importlib.util
    from pathlib import Path

    from citypods.diarize_engine import build_engine_artifact, parse_engine_artifact

    spec = importlib.util.spec_from_file_location(
        "recluster_diarization2",
        Path(__file__).resolve().parents[1] / "scripts" / "recluster_diarization.py",
    )
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    sidecar, published = _sidecar()
    for t in published:
        t["embedding"] = [1.0]
    (tmp_path / "e.json").write_text(json.dumps(build_engine_artifact(published, recipe=_recipe())))
    (tmp_path / "s.npz").write_bytes(sidecar.to_bytes())
    out = tmp_path / "o.json"
    cli.main(
        [str(tmp_path / "e.json"), str(tmp_path / "s.npz"), "--threshold", "1.05", "-o", str(out)]
    )
    new = parse_engine_artifact(out.read_bytes())
    assert [(t["start"], t["end"], t["cluster"]) for t in new.turns] == [
        (t["start"], t["end"], t["cluster"]) for t in published
    ]
    assert all("needs_embedding" not in t for t in new.turns)


def test_packed_embeddings_are_exact_and_old_artifacts_still_read():
    from citypods.diarize_engine import (
        build_engine_artifact,
        pack_embeddings,
        parse_engine_artifact,
    )

    recipe = {"engine": "e", "model": "m", "embedding_version": "v"}
    exact = np.random.default_rng(0).normal(size=192).astype(np.float32).tolist()
    turns = [
        {"start": 0.0, "end": 1.0, "cluster": 0, "embedding": exact},
        {"start": 1.0, "end": 2.0, "cluster": 0, "embedding": [0.1, 0.2]},  # not float32
        {"start": 2.0, "end": 3.0, "cluster": 0},
    ]
    old = build_engine_artifact(turns, recipe=recipe)
    new = json.loads(json.dumps(pack_embeddings(old)))
    assert "embedding" not in new["turns"][0] and "embedding" in new["turns"][1]
    assert len(json.dumps(new)) < len(json.dumps(old)) / 2
    assert parse_engine_artifact(new).turns == parse_engine_artifact(old).turns == turns
