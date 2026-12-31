"""The diarization *engine artifact*: output keyed on (audio, recipe) only (review/76).

A diarization is computed from the audio alone.  Transcript words only matter afterwards, when
they are joined onto the turns (`attach_for_publish`: snap edges to word boundaries, per-turn
word count and text hash).  Keying the compute on the transcript, as the published speakers
object is today, makes every re-transcription re-run the neural stages; keying it here means a
re-transcription only repeats a millisecond-scale join.

The engine artifact is **private**: its turns carry per-turn voiceprints, and the sidecar that sits
next to it holds window-level voiceprints (`citypods.diarize_sidecar`).  The *published* speakers
object keeps stripping them (`citypods.speakers.public_turn`).  Producers (the sherpa path, the
TPU worker, a Mac) all write this same shape, so consumers never care which engine ran.

Pure functions, no storage and no model: storage keys are returned for the caller to use.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from citypods.diarize_cpu import (
    DEFAULT_MIN_OFF,
    DEFAULT_MIN_ON,
    DEFAULT_WINDOW_SHIFT_RATIO,
    cluster_summary,
)
from citypods.diarize_sidecar import attach_transcript, embedding_version

ENGINE_ARTIFACT_SCHEMA = 1
_PACKED_EMBEDDING = "embedding_f32"


def engine_recipe(
    *,
    model: str,
    embedding_model: str,
    threshold: float,
    engine: str,
    embedding_ver: str | None = None,
    window_shift_ratio: float = DEFAULT_WINDOW_SHIFT_RATIO,
    min_duration_on: float = DEFAULT_MIN_ON,
    min_duration_off: float = DEFAULT_MIN_OFF,
) -> dict[str, Any]:
    """Everything that changes what the neural + clustering stages output for a given audio file."""
    return {
        "engine": engine,
        "model": model,
        "embedding_model": embedding_model,
        "embedding_version": embedding_ver or embedding_version(),
        "window_shift_ratio": window_shift_ratio,
        "min_duration_on": min_duration_on,
        "min_duration_off": min_duration_off,
        "clustering": {"method": "complete", "threshold": float(threshold)},
    }


def engine_spec_hash(audio: str, recipe: dict[str, Any], *, pipeline_version: str) -> str:
    """12-hex content address of one engine run.  Deliberately has no transcript argument.

    ``audio`` is the stable identity of the audio (the audio key or hosted URL); ``engine`` is part
    of the recipe, so a sherpa run and a TPU run of the same recipe can coexist and be compared.
    """
    blob = json.dumps(
        {"v": pipeline_version, "schema": ENGINE_ARTIFACT_SCHEMA, "audio": audio, "recipe": recipe},
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha1(blob.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class EngineKeys:
    artifact: str
    sidecar: str


def engine_keys(src_key: str, uid: str, spec: str) -> EngineKeys:
    base = f"diarization/{src_key}/{uid}-engine-{spec}"
    return EngineKeys(artifact=f"{base}.json", sidecar=f"{base}.sidecar.npz")


@dataclass
class EngineArtifact:
    turns: list[dict[str, Any]]
    clusters: list[dict[str, Any]]
    engine: str
    model: str
    embedding_version: str
    recipe: dict[str, Any]
    sidecar_key: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


def build_engine_artifact(
    turns: list[dict[str, Any]],
    *,
    recipe: dict[str, Any],
    sidecar_key: str | None = None,
    clusters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The private JSON object a producer writes at ``EngineKeys.artifact``."""
    return {
        "schema": ENGINE_ARTIFACT_SCHEMA,
        "engine": recipe["engine"],
        "model": recipe["model"],
        "embedding_version": recipe["embedding_version"],
        "recipe": recipe,
        "clusters": clusters if clusters is not None else cluster_summary(turns),
        "turns": turns,
        "sidecar": sidecar_key,
    }


def pack_embeddings(artifact: dict[str, Any]) -> dict[str, Any]:
    """The artifact with each turn's voiceprint as base64 float32, a quarter of the JSON numbers.

    A voiceprint float32 cannot hold exactly stays a list, so packing never changes a value. The
    schema number stays: it is part of the spec hash, and a new one would recompute everything.
    """
    import numpy as np

    turns = []
    for turn in artifact["turns"]:
        values = turn.get("embedding")
        if isinstance(values, list) and values:
            exact = np.asarray(values, dtype=np.float64)
            packed = exact.astype("<f4")
            if np.array_equal(packed.astype(np.float64), exact):
                turn = {k: v for k, v in turn.items() if k != "embedding"}
                turn[_PACKED_EMBEDDING] = base64.b64encode(packed.tobytes()).decode()
        turns.append(turn)
    return {**artifact, "turns": turns}


def _unpack_embedding(turn: dict[str, Any]) -> dict[str, Any]:
    if _PACKED_EMBEDDING not in turn:
        return turn
    import numpy as np

    turn = dict(turn)
    data = base64.b64decode(turn.pop(_PACKED_EMBEDDING), validate=True)
    turn["embedding"] = np.frombuffer(data, dtype="<f4").astype(np.float64).tolist()
    return turn


def parse_engine_artifact(data: bytes | str | dict[str, Any]) -> EngineArtifact:
    """Validate and load an engine artifact; raises ValueError on anything unusable."""
    obj = data if isinstance(data, dict) else json.loads(data)
    if not isinstance(obj, dict) or obj.get("schema") != ENGINE_ARTIFACT_SCHEMA:
        raise ValueError(
            f"unsupported engine artifact schema {getattr(obj, 'get', dict)('schema')!r}"
        )
    turns = obj.get("turns")
    if not isinstance(turns, list):
        raise ValueError("engine artifact has no turns list")
    for i, t in enumerate(turns):
        ok = isinstance(t, dict) and all(
            isinstance(t.get(k), int | float) and not isinstance(t.get(k), bool)
            for k in ("start", "end")
        )
        if not ok or t["end"] < t["start"] or "cluster" not in t:
            raise ValueError(f"engine artifact turn {i} is malformed")
    turns = [_unpack_embedding(t) for t in turns]
    recipe = obj.get("recipe")
    if not isinstance(recipe, dict) or "engine" not in recipe:
        raise ValueError("engine artifact has no recipe")
    return EngineArtifact(
        turns=turns,
        clusters=list(obj.get("clusters") or cluster_summary(turns)),
        engine=str(obj.get("engine") or recipe["engine"]),
        model=str(obj.get("model") or recipe.get("model") or ""),
        embedding_version=str(
            obj.get("embedding_version") or recipe.get("embedding_version") or ""
        ),
        recipe=recipe,
        sidecar_key=obj.get("sidecar"),
    )


def engine_block(
    keys: EngineKeys,
    *,
    spec: str,
    engine: str,
    pipeline_version: str,
    embedding_ver: str,
    at: str,
    has_sidecar: bool = True,
) -> dict[str, Any]:
    """The record's ``diarization`` block: what the discovery manifest and the stage read.

    Committed by a pull worker through its own ``diarize-engine`` lane once the private artifact is
    uploaded (review/76 §6.2): the record, not the artifact's mere existence, decides that the work
    is done, and the stage adopts from ``key`` without a storage lookup. It is a block of its own
    (not part of ``speakers``) so a diarize-stage run with a stale snapshot cannot overwrite it.
    """
    return {
        "key": keys.artifact,
        "sidecar": keys.sidecar if has_sidecar else None,
        "spec": spec,
        "engine": engine,
        "pipeline_version": pipeline_version,
        "embedding_version": embedding_ver,
        "at": at,
    }


def engine_done(rec: dict[str, Any], pipeline_version: str) -> bool:
    """Whether a source record already carries an engine block at ``pipeline_version``."""
    block = rec.get("diarization")
    return (
        isinstance(block, dict)
        and bool(block.get("key"))
        and str(block.get("pipeline_version") or "") == str(pipeline_version)
    )


def attach_for_publish(
    artifact: EngineArtifact, words: dict[str, Any], *, snap: bool = True, max_shift: float = 1.0
) -> list[dict[str, Any]]:
    """Join the transcript onto engine turns: the only transcript-dependent step (review/76 §4).

    Returns new turns (the artifact is untouched): edges snapped to word boundaries (at most
    ``max_shift`` seconds), plus ``transcript_word_count`` / ``transcript_text_hash`` per turn.
    """
    return attach_transcript(artifact.turns, words, snap=snap, max_shift=max_shift)
