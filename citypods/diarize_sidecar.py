"""Diarization sidecar: everything needed to re-cut a diarization without audio or models.

The sidecar holds the neural stages' outputs (per-window speaker activity and one float16
embedding per window-speaker), the complete-linkage merge tree over those embeddings, and the
recipe that produced them.  A threshold change or a split of one suspect cluster is then a CPU
operation of well under a second (`recut`), documented in review/73; only the *turn* embeddings
(voiceprints) of turns whose span changed need audio and a model again.

It is private data: window embeddings are voiceprints of members of the public.  Store it in the
private durable tier (B2), never in a published file.  The engine output is keyed on
``(audio, diarization recipe)``; transcript words are attached afterwards (`attach_transcript`)
so a re-transcription never re-runs the neural stages.
"""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import dataclass
from typing import Any

import numpy as np

from citypods.diarize_cpu import (
    DEFAULT_MIN_OFF,
    DEFAULT_MIN_ON,
    DEFAULT_WINDOW_SHIFT_RATIO,
    SAMPLE_RATE,
    activity_from_classes,
    assemble_turns,
    cluster_summary,
    cut_tree,
    snap_turns_to_words,
    timed_word_rows,
    window_shift_samples,
)

SIDECAR_SCHEMA = 1
MAX_TURN_EMBED_SECONDS = 122.88  # citypods.diarize.DIARIZE_MAX_EMBEDDING_TURN_SECONDS

# The TitaNet-Small input front-end, calibrated to cosine >= 0.99996 against sherpa-onnx's own
# extractor (review/72 §11.6).  Any change here changes the voiceprint geometry: bump the version.
FRONT_END: dict[str, Any] = {
    "sample_rate": SAMPLE_RATE,
    "frame_ms": [25, 10],
    "n_fft": 512,
    "window": "hann-periodic-400",
    "n_mels": 80,
    "mel": "slaney",
    "fmin": 0,
    "fmax": 7600,
    "preemphasis": 0.97,
    "log": "ln(max(power, 1.1920929e-07))",
    "normalise": "per-feature, unbiased std, eps 1e-5, length-masked",
    "input_scale": 1.0,
}


def embedding_version(
    model: str = "nemo-titanet-small", front_end: dict[str, Any] | None = None
) -> str:
    """Name the voiceprint geometry (the 'diarization embedding version'): model + front end."""
    blob = json.dumps(front_end or FRONT_END, sort_keys=True, separators=(",", ":"))
    return f"{model}/fe-{hashlib.sha1(blob.encode()).hexdigest()[:8]}"


@dataclass
class DiarizeSidecar:
    recipe: dict[str, Any]
    n_samples: int
    classes: np.ndarray  # int8 [windows, frames]: powerset class per segmentation frame
    items: np.ndarray  # int32 [N, 2]: (window, local speaker) for each embedding
    emb: np.ndarray  # float16 [N, D]: raw (un-normalised) embeddings
    tree: np.ndarray  # float32 [N-1, 4]: complete-linkage merges (scipy format)

    # ---- serialisation -------------------------------------------------------------------
    def to_bytes(self) -> bytes:
        buf = io.BytesIO()
        meta = json.dumps(
            {"schema": SIDECAR_SCHEMA, "n_samples": int(self.n_samples), "recipe": self.recipe},
            sort_keys=True,
        )
        np.savez_compressed(
            buf,
            classes=self.classes.astype(np.int8),
            items=self.items.astype(np.int32),
            emb=self.emb.astype(np.float16),
            tree=self.tree.astype(np.float32),
            meta=np.frombuffer(meta.encode(), dtype=np.uint8),
        )
        return buf.getvalue()

    @classmethod
    def from_bytes(cls, data: bytes) -> DiarizeSidecar:
        with np.load(io.BytesIO(data), allow_pickle=False) as z:
            meta = json.loads(bytes(z["meta"]).decode())
            if meta.get("schema") != SIDECAR_SCHEMA:
                raise ValueError(f"unsupported diarization sidecar schema {meta.get('schema')!r}")
            return cls(
                recipe=meta["recipe"],
                n_samples=int(meta["n_samples"]),
                classes=z["classes"],
                items=z["items"],
                emb=z["emb"],
                tree=z["tree"],
            )

    # ---- views ---------------------------------------------------------------------------
    @property
    def threshold(self) -> float:
        return float(self.recipe["clustering"]["threshold"])

    @property
    def shift(self) -> int:
        return window_shift_samples(
            float(self.recipe.get("window_shift_ratio", DEFAULT_WINDOW_SHIFT_RATIO))
        )

    def item_list(self) -> list[tuple[int, int]]:
        return [(int(w), int(s)) for w, s in self.items]

    def labels(self, threshold: float | None = None) -> np.ndarray:
        return cut_tree(
            self.tree, len(self.items), self.threshold if threshold is None else threshold
        )


@dataclass
class RecutResult:
    turns: list[dict[str, Any]]
    labels: np.ndarray
    threshold: float
    clusters: list[dict[str, Any]]


def recut(
    sidecar: DiarizeSidecar,
    threshold: float | None = None,
    *,
    only_clusters: set[str] | None = None,
) -> RecutResult:
    """Re-cluster from the stored tree and re-assemble turns: no audio, no model.

    ``threshold`` defaults to the one the sidecar was written with (a no-op re-cut reproduces the
    published turns).  With ``only_clusters`` (cluster ids as they appear in the published turns),
    only the embeddings of those clusters take the new cut; every other embedding keeps its
    original label, and the re-cut ones get fresh ids above the existing range.  Lowering the
    threshold splits a cluster into nested sub-clusters; raising it merges only within the listed
    clusters' own subtrees.
    """
    n = len(sidecar.items)
    thr = sidecar.threshold if threshold is None else float(threshold)
    labels = sidecar.labels()
    if abs(thr - sidecar.threshold) > 1e-12 or only_clusters is not None:
        new = sidecar.labels(thr)
        if only_clusters is None:
            labels = new
        else:
            pick = np.isin(labels, [int(c) for c in only_clusters])
            merged = labels.copy()
            fresh = {}
            base = int(labels.max()) + 1 if n else 0
            for i in np.flatnonzero(pick):
                merged[i] = base + fresh.setdefault(int(new[i]), len(fresh))
            labels = merged
    act = activity_from_classes(sidecar.classes)
    turns = assemble_turns(
        act,
        sidecar.item_list(),
        labels,
        sidecar.n_samples,
        shift=sidecar.shift,
        min_on=float(sidecar.recipe.get("min_duration_on", DEFAULT_MIN_ON)),
        min_off=float(sidecar.recipe.get("min_duration_off", DEFAULT_MIN_OFF)),
    )
    return RecutResult(turns, labels, thr, cluster_summary(turns))


def carry_embeddings(
    new_turns: list[dict[str, Any]], old_turns: list[dict[str, Any]], *, tol: float = 1e-3
) -> int:
    """Copy each old turn's voiceprint onto the new turn with the same span; flag the rest.

    A turn's voiceprint depends only on its audio span, so a turn whose (start, end) did not
    change keeps it even if its cluster id did.  Returns the number of turns that still need an
    embedding (``needs_embedding: true``) -- the only step of a re-cut that needs audio.
    """
    by_span = {
        (round(float(t["start"]) / tol), round(float(t["end"]) / tol)): t
        for t in old_turns
        if t.get("embedding") is not None
    }
    missing = 0
    for t in new_turns:
        old = by_span.get((round(float(t["start"]) / tol), round(float(t["end"]) / tol)))
        if old is not None:
            t["embedding"] = old["embedding"]
            if old.get("embedding_truncated"):
                t["embedding_truncated"] = True
            t.pop("needs_embedding", None)
        else:
            t.pop("embedding", None)
            t["needs_embedding"] = True
            missing += 1
    return missing


def attach_transcript(
    turns: list[dict[str, Any]], words: dict[str, Any], *, snap: bool = True, max_shift: float = 1.0
) -> list[dict[str, Any]]:
    """Join transcript words onto engine turns (cheap CPU step, re-run on every re-transcription).

    Optionally snaps turn edges to word boundaries first (`snap_turns_to_words`), then records the
    per-turn word count and text hash that reviewed references pin.  The engine turns and sidecar
    are never modified: they depend on audio only.
    """
    rows = timed_word_rows(words)
    out = (
        snap_turns_to_words(turns, [(s, e) for s, e, _ in rows], max_shift=max_shift)
        if snap
        else [dict(t) for t in turns]
    )
    for t in out:
        sel = [txt for s, e, txt in rows if e > t["start"] and s < t["end"]]
        if sel:
            t["transcript_word_count"] = len(sel)
            t["transcript_text_hash"] = hashlib.sha256(" ".join(sel).encode()).hexdigest()
    return out
