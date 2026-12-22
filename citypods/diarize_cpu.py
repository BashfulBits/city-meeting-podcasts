"""Backend-neutral CPU stages of speaker diarization (review/72 §12, review/73).

Diarization is two neural stages (segmentation windows; one embedding per window-speaker) plus
the stages in this module: choose which audio each embedding covers, cluster the embeddings,
cut the tree at a threshold, assemble turns, and (optionally) snap turn edges to word
boundaries.  Only the neural stages differ per backend (sherpa-onnx on CPU, JAX on TPU, CoreML
on a Mac); everything here is plain numpy with **no citypods or sherpa imports**, so a TPU host,
a Mac mini and CI can all run it, and a stored sidecar can be re-cut without a model or audio.

`select_items`, `assemble_turns` and the clustering cut are line-for-line ports of
sherpa-onnx 1.13.7's `OfflineSpeakerDiarizationPyannoteImpl` (the production engine), including
its float32 rounding and its frame/sample mappings; the port was verified against sherpa on 109
gold clips (review/72 §11.7).  Do not "simplify" the arithmetic without re-running that check.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import numpy as np

SAMPLE_RATE = 16_000
WINDOW_SAMPLES = 160_000  # pyannote-segmentation-3.0 window (10 s)
FRAME_SHIFT = 270  # samples per segmentation output frame
FRAME_RF = 991  # receptive-field size in samples
DEFAULT_WINDOW_SHIFT_RATIO = 0.3
DEFAULT_MIN_ON = 0.3
DEFAULT_MIN_OFF = 0.5
MIN_ACTIVE_FRAMES = 10  # sherpa skips a (window, speaker) with fewer active frames
_MAX_CLUSTER_ITEMS = 30_000  # N x N float32 distance matrix: ~3.6 GB at the cap

# powerset class -> up to three local speakers (class 0 = silence, 4..6 = speaker pairs)
POWERSET = np.array(
    [[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1], [1, 1, 0], [1, 0, 1], [0, 1, 1]], dtype=np.int8
)


def window_shift_samples(ratio: float = DEFAULT_WINDOW_SHIFT_RATIO) -> int:
    return int(WINDOW_SAMPLES * ratio)


def num_windows(n_samples: int, shift: int) -> int:
    """Number of segmentation windows sherpa runs (one zero-padded tail window if needed)."""
    if n_samples <= WINDOW_SAMPLES:
        return 1
    return (
        (n_samples - WINDOW_SAMPLES) // shift
        + 1
        + (1 if (n_samples - WINDOW_SAMPLES) % shift else 0)
    )


def activity_from_classes(classes: np.ndarray) -> np.ndarray:
    """[windows, frames] powerset class ids -> [windows, frames, 3] 0/1 local-speaker activity."""
    return POWERSET[classes]


# --------------------------------------------------------------------------------------------
# which audio does each embedding cover
# --------------------------------------------------------------------------------------------
def select_items(
    act: np.ndarray, shift: int, n_samples: int
) -> tuple[list[tuple[int, int]], list[list[tuple[int, int]]]]:
    """GetChunkSpeakerSampleIndexes: (window, local speaker) pairs and their sample spans.

    Frames where more than one speaker is active are dropped (no fallback); a speaker with fewer
    than 10 remaining frames is skipped; frame f maps to sample f / frames * window + window offset
    (float32 arithmetic, truncated), and a run still active at the end of the window ends at
    frame ``frames - 1``.
    """
    n_win, nfr, _ = act.shape
    f32 = np.float32
    ex = (act * (act.sum(2) < 2)[:, :, None]).transpose(0, 2, 1).astype(np.int8)  # [W,3,nfr]
    ok = ex.sum(2) >= MIN_ACTIVE_FRAMES
    pad = np.zeros((n_win, 3, 1), np.int8)
    dd = np.diff(np.concatenate([pad, ex, pad], axis=2), axis=2)  # [W,3,nfr+1]
    w1, s1, r0 = np.nonzero((dd == 1) & ok[:, :, None])
    w2, _s2, r1 = np.nonzero((dd == -1) & ok[:, :, None])
    off1 = (w1 * shift).astype(f32)
    start = (r0.astype(f32) / f32(nfr) * f32(WINDOW_SAMPLES) + off1).astype(np.int64)
    end_f = np.where(r1 < nfr, r1, nfr - 1).astype(f32)
    off2 = (w2 * shift).astype(f32)
    end = np.minimum((end_f / f32(nfr) * f32(WINDOW_SAMPLES) + off2).astype(np.int64), n_samples)
    keep = end - start > 0
    key = (w1 * 3 + s1)[keep]
    start, end = start[keep], end[keep]
    items: list[tuple[int, int]] = []
    spans: list[list[tuple[int, int]]] = []
    if len(key):
        cuts = np.flatnonzero(np.diff(key)) + 1
        for k, ss, ee in zip(
            np.split(key, cuts), np.split(start, cuts), np.split(end, cuts), strict=True
        ):
            items.append((int(k[0]) // 3, int(k[0]) % 3))
            spans.append(list(zip(ss.tolist(), ee.tolist(), strict=True)))
    return items, spans


# --------------------------------------------------------------------------------------------
# clustering: complete linkage on unit vectors (what sherpa's FastClustering does)
# --------------------------------------------------------------------------------------------
def unit_normalise(emb: np.ndarray) -> np.ndarray:
    x = np.asarray(emb, np.float32)
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-9)


def threshold_to_cut(threshold: float) -> float:
    """sherpa's threshold applies to squared euclidean distance / 2 of unit vectors."""
    return math.sqrt(2.0 * threshold)


def complete_linkage(emb: np.ndarray) -> np.ndarray:
    """Complete-linkage merge tree of the unit-normalised embeddings, scipy `linkage` format.

    Returns float32 ``[N-1, 4]`` rows ``(left, right, distance, size)`` sorted by distance with
    cluster ids relabelled ``N, N+1, ...`` in that order, so the result is interchangeable with
    ``scipy.cluster.hierarchy.linkage(x, "complete")``.  Uses scipy when it is importable (faster,
    condensed memory); otherwise a numpy nearest-neighbour-chain implementation.
    """
    x = unit_normalise(emb)
    n = len(x)
    if n < 2:
        return np.zeros((0, 4), np.float32)
    if n > _MAX_CLUSTER_ITEMS:
        raise ValueError(f"{n} embeddings exceeds the clustering cap of {_MAX_CLUSTER_ITEMS}")
    try:
        from scipy.cluster.hierarchy import linkage

        return np.asarray(linkage(x.astype(np.float64), method="complete"), np.float32)
    except ImportError:
        return _complete_linkage_numpy(x)


def _complete_linkage_numpy(x: np.ndarray) -> np.ndarray:
    n = len(x)
    gram = np.clip(x @ x.T, -1.0, 1.0)
    d = np.sqrt(np.maximum(2.0 - 2.0 * gram, 0.0)).astype(np.float32)
    np.fill_diagonal(d, np.inf)
    active = np.ones(n, bool)
    ident = np.arange(n)  # current cluster id living in each slot
    size = np.ones(n, np.int64)
    merges: list[tuple[int, int, float, int]] = []
    chain: list[int] = []
    nxt = n
    while len(merges) < n - 1:
        if not chain:
            chain.append(int(np.flatnonzero(active)[0]))
        while True:
            a = chain[-1]
            row = d[a].copy()
            row[~active] = np.inf
            row[a] = np.inf
            b = int(np.argmin(row))
            if len(chain) > 1 and row[chain[-2]] <= row[b]:
                b = chain[-2]
            if len(chain) > 1 and b == chain[-2]:
                break
            chain.append(b)
        chain.pop()
        chain.pop()
        merges.append((int(ident[a]), int(ident[b]), float(d[a, b]), int(size[a] + size[b])))
        new_row = np.maximum(d[a], d[b])  # complete linkage (Lance-Williams)
        d[b, :] = new_row
        d[:, b] = new_row
        d[b, b] = np.inf
        d[a, :] = np.inf
        d[:, a] = np.inf
        active[a] = False
        ident[b] = nxt
        size[b] += size[a]
        nxt += 1
    order = sorted(range(len(merges)), key=lambda i: (merges[i][2], i))  # stable by distance
    new_id = {n + old: n + pos for pos, old in enumerate(order)}
    z = np.zeros((len(merges), 4), np.float32)
    for pos, old in enumerate(order):
        left, right, dist, sz = merges[old]
        z[pos] = (new_id.get(left, left), new_id.get(right, right), dist, sz)
    return z


def cut_tree(tree: np.ndarray, n: int, threshold: float) -> np.ndarray:
    """Cluster labels ``0..k-1`` for every leaf: merges with distance <= sqrt(2*threshold)."""
    cut = threshold_to_cut(threshold)
    parent = list(range(n))
    rep = list(range(len(tree)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def leaf(cid: int) -> int:
        return int(cid) if cid < n else rep[int(cid) - n]

    for k in range(len(tree)):
        left, right = int(tree[k, 0]), int(tree[k, 1])
        rep[k] = leaf(left)
        if float(tree[k, 2]) <= cut + 1e-7:
            parent[find(leaf(left))] = find(leaf(right))
    roots: dict[int, int] = {}
    labels = np.zeros(n, np.int64)
    for i in range(n):
        labels[i] = roots.setdefault(find(i), len(roots))
    return labels


# --------------------------------------------------------------------------------------------
# turn assembly
# --------------------------------------------------------------------------------------------
def assemble_turns(
    act: np.ndarray,
    items: Sequence[tuple[int, int]],
    labels: np.ndarray,
    n_samples: int,
    *,
    shift: int,
    min_on: float = DEFAULT_MIN_ON,
    min_off: float = DEFAULT_MIN_OFF,
) -> list[dict[str, Any]]:
    """ComputeSpeakersPerFrame, ReLabel, ComputeSpeakerCount, FinalizeLabels, ComputeResult,
    MergeSegments of sherpa-onnx 1.13.7.  Returns turns sorted by start with overlap marked."""
    n_win, nfr, _ = act.shape
    f32 = np.float32
    sc = 0.5 * FRAME_RF / SAMPLE_RATE
    scale = FRAME_SHIFT / SAMPLE_RATE

    def to_turns(final: np.ndarray) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        nf = final.shape[0]
        for c in range(final.shape[1]):
            col = (final[:, c] > 0).astype(np.int8)
            d = np.diff(np.concatenate([[0], col, [0]]))
            st, en = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
            en = np.where(en >= nf, nf - 1, en)  # a run still active at the end closes at nf-1
            segs = [
                [a * scale + sc, b * scale + sc]
                for a, b in zip(st.tolist(), en.tolist(), strict=True)
            ]
            changed = True  # MergeSegments: end < next.start and end + min_off >= next.start
            while changed:
                changed = False
                for i in range(len(segs) - 1):
                    if segs[i][1] < segs[i + 1][0] and segs[i][1] + min_off >= segs[i + 1][0]:
                        segs[i] = [segs[i][0], segs[i + 1][1]]
                        del segs[i + 1]
                        changed = True
                        break
            out += [
                {
                    "start": float(a),
                    "end": float(min(b, n_samples / SAMPLE_RATE)),
                    "cluster": str(c),
                    "overlap": False,
                }
                for a, b in segs
                if b - a > min_on
            ]
        return out

    if n_win == 1:  # HandleOneChunkSpecialCase: local speakers are the labels, no clustering
        final = act[0].astype(np.int32)
        if (n_samples - WINDOW_SAMPLES) % shift > 0 and n_samples > WINDOW_SAMPLES:
            final = final[: min(n_samples // FRAME_SHIFT, final.shape[0])]
        return mark_overlap(to_turns(final)) if final.any() else []

    starts = [int(f32(i) * shift / FRAME_SHIFT + f32(0.5)) for i in range(n_win)]
    n_total = (WINDOW_SAMPLES + (n_win - 1) * shift) // FRAME_SHIFT + 1
    count = np.zeros(n_total, f32)
    weight = np.zeros(n_total, f32)
    for i, st in enumerate(starts):
        count[st : st + nfr] += act[i].sum(1).astype(f32)
        weight[st : st + nfr] += 1
    spf = ((count / (weight + f32(1e-12))) + f32(0.5)).astype(np.int32)  # speakers per frame
    if spf.max() == 0 or len(labels) == 0:
        return []
    n_cl = int(labels.max()) + 1
    l2c = {it: int(c) for it, c in zip(items, labels, strict=True)}
    scount = np.zeros((n_total, n_cl), np.int32)
    cur_w, acc = -1, {}

    def flush() -> None:
        for c, v in acc.items():
            scount[starts[cur_w] : starts[cur_w] + nfr, c] += v

    for (i, s), c in l2c.items():  # two local speakers on one cluster in a window count once
        if i != cur_w:
            if cur_w >= 0:
                flush()
            cur_w, acc = i, {}
        v = act[i, :, s].astype(np.int32)
        acc[c] = np.maximum(acc[c], v) if c in acc else v
    if cur_w >= 0:
        flush()
    if (n_samples - WINDOW_SAMPLES) % shift > 0:
        last = min(n_samples // FRAME_SHIFT, scount.shape[0] - 1)
        scount = scount[: last + 1]
    k = np.minimum(spf[: scount.shape[0]], n_cl)  # FinalizeLabels: top-k clusters per frame
    final = np.zeros_like(scount)
    if k.max() > 0:
        order = np.argsort(-scount, axis=1, kind="stable")[:, : int(k.max())]
        sel = np.arange(order.shape[1])[None, :] < k[:, None]
        rows = np.broadcast_to(np.arange(scount.shape[0])[:, None], order.shape)
        final[rows[sel], order[sel]] = 1
    return mark_overlap(to_turns(final))


def mark_overlap(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort by start and flag every turn that intersects another (same rule as citypods.diarize)."""
    turns.sort(key=lambda t: t["start"])
    active: list[dict[str, Any]] = []
    for t in turns:
        active = [o for o in active if o["end"] > t["start"]]
        for o in active:
            t["overlap"] = o["overlap"] = True
        active.append(t)
    return turns


def cluster_summary(turns: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The artifact's `clusters` list: ``{cluster, turn_count}`` in first-seen order."""
    out: dict[str, dict[str, Any]] = {}
    for t in turns:
        out.setdefault(str(t["cluster"]), {"cluster": str(t["cluster"]), "turn_count": 0})[
            "turn_count"
        ] += 1
    return list(out.values())


# --------------------------------------------------------------------------------------------
# snapping turn edges to word boundaries
# --------------------------------------------------------------------------------------------
def timed_word_rows(words: Mapping[str, Any]) -> list[tuple[float, float, str]]:
    """(start, end, text) of every usable word in a compact-citypods or WhisperX word sidecar.

    Same acceptance rules as ``citypods.diarize._timed_words`` (finite numbers, end > start,
    non-blank text, text stripped) so the per-turn text hashes match the existing ones.
    """
    rows = list(words.get("word_segments") or words.get("words") or [])
    if not rows:
        for seg in words.get("segments") or []:
            if isinstance(seg, Mapping) and isinstance(seg.get("words"), list):
                rows.extend(seg["words"])
    out: list[tuple[float, float, str]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        s, e = row.get("start", row.get("s")), row.get("end", row.get("e"))
        text = row.get("word", row.get("w", row.get("text", "")))
        if (
            isinstance(s, bool)
            or isinstance(e, bool)
            or not isinstance(text, str)
            or not text.strip()
        ):
            continue
        if not isinstance(s, int | float) or not isinstance(e, int | float):
            continue
        try:
            sv, ev = float(s), float(e)
        except OverflowError:
            continue
        if math.isfinite(sv) and math.isfinite(ev) and ev > sv:
            out.append((sv, ev, text.strip()))
    out.sort(key=lambda r: (r[0], r[1]))
    return out


def timed_words(words: Mapping[str, Any]) -> list[tuple[float, float]]:
    return [(s, e) for s, e, _ in timed_word_rows(words)]


def snap_turns_to_words(
    turns: Sequence[Mapping[str, Any]],
    words: Mapping[str, Any] | Sequence[tuple[float, float]],
    *,
    max_shift: float = 1.0,
) -> list[dict[str, Any]]:
    """Move turn edges so they do not cut words, never by more than ``max_shift`` seconds.

    1. An edge that falls *inside* a word moves to that word's boundary: it includes the word when
       at least half of it lies inside the turn, otherwise excludes it.
    2. Where two turns of different clusters meet in the gap between two consecutive words (the
       last word of the first turn and the first word of the second) and the detected boundary
       lies inside that gap, the boundary moves to the midpoint of the gap.  Overlapping turns are
       left overlapping, and a boundary that is not inside such a gap is never dragged across one.

    Returns copies, sorted by start; a turn that moved keeps its original ``raw_start`` /
    ``raw_end``.  Diarization artifacts keep the unsnapped turns in the sidecar; snapping is
    applied when transcript words are attached and re-applied after every re-cut.
    """
    spans = list(words) if not isinstance(words, Mapping) else timed_words(words)
    spans.sort()
    ws = np.array([s for s, _ in spans], dtype=np.float64)
    we = np.array([e for _, e in spans], dtype=np.float64)
    out = sorted((dict(t) for t in turns), key=lambda t: (t["start"], t["end"]))
    for t in out:
        t["_raw"] = (float(t["start"]), float(t["end"]))

    def containing(edge: float) -> int | None:
        if not len(ws):
            return None
        i = int(np.searchsorted(ws, edge, side="left")) - 1  # last word starting before the edge
        if i >= 0 and ws[i] < edge < we[i]:
            return i
        return None

    def clamp(value: float, raw: float) -> float:
        return min(max(value, raw - max_shift), raw + max_shift)

    for t in out:  # rule 1: edges inside words
        raw_s, raw_e = t["_raw"]
        i = containing(raw_s)
        if i is not None:
            inside = (we[i] - raw_s) / max(we[i] - ws[i], 1e-9)
            t["start"] = clamp(ws[i] if inside >= 0.5 else we[i], raw_s)
        j = containing(raw_e)
        if j is not None:
            inside = (raw_e - ws[j]) / max(we[j] - ws[j], 1e-9)
            t["end"] = clamp(we[j] if inside >= 0.5 else ws[j], raw_e)

    mids = (ws + we) / 2.0
    for a, b in zip(out, out[1:], strict=False):  # rule 2: abutting turns of different clusters
        if a["cluster"] == b["cluster"] or not len(ws) or a["_raw"][1] > b["_raw"][0]:
            continue
        a_idx = np.flatnonzero((mids >= a["start"]) & (mids <= a["end"]))
        b_idx = np.flatnonzero((mids >= b["start"]) & (mids <= b["end"]))
        if not len(a_idx) or not len(b_idx) or b_idx[0] != a_idx[-1] + 1:
            continue
        gap_lo, gap_hi = we[a_idx[-1]], ws[b_idx[0]]
        # only when the detected boundary really lies in the gap between the two words; a boundary
        # that cut a word was already handled by rule 1 and must not be dragged across silence
        if not (gap_lo - 1e-9 <= a["_raw"][1] and b["_raw"][0] <= gap_hi + 1e-9):
            continue
        mid = (gap_lo + gap_hi) / 2.0
        a["end"], b["start"] = clamp(mid, a["_raw"][1]), clamp(mid, b["_raw"][0])
    for t in out:
        raw_s, raw_e = t.pop("_raw")
        if t["end"] - t["start"] < 0.05:  # never collapse a turn
            t["start"], t["end"] = raw_s, raw_e
        if abs(t["start"] - raw_s) > 1e-9 or abs(t["end"] - raw_e) > 1e-9:
            t["raw_start"], t["raw_end"] = raw_s, raw_e
            t["start"], t["end"] = round(float(t["start"]), 3), round(float(t["end"]), 3)
    return out
