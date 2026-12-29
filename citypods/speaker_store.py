"""The private store for diarization evidence and speaker voiceprints (review/76 §6).

Everything here is biometric or review data, so it lives only in the private bucket
(`citypods.storage.private_b2_from_env`), never under ``state/`` in the public one.  Callers use
:class:`SpeakerStore` and never build keys or file formats themselves:

- **One object per meeting** (``speakers/meetings/<uid>.npz``): the diarization turns with their
  per-turn voiceprints.  Working on a meeting reads only that meeting.
- **Voice profiles** (``speakers/registry.json.gz``): people, their approved reference
  voiceprints and membership history.  Read through :meth:`SpeakerStore.speaker` and
  :meth:`SpeakerStore.voiceprints` so the layout can change without touching callers.
- **Review ledger** (``speakers/evaluation.json.gz``): candidates, human verdicts, projections.

The window-level voiceprints and clustering tree used to re-cluster a meeting with different
settings are a separate, larger object, the sidecar (`citypods.diarize_store.EngineStore`), in the
same private bucket.

Voiceprints are packed as float32 when that reproduces every value exactly (the extractor emits
float32), and as float64 otherwise, so packing never changes a fingerprint.
"""

from __future__ import annotations

import gzip
import io
import json
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

from citypods.speakers import empty_registry

MEETING_SCHEMA = 1
REGISTRY_KEY = "speakers/registry.json.gz"
EVALUATION_KEY = "speakers/evaluation.json.gz"

# Where this data used to live, inside the public bucket's state snapshot. `statesync` refuses to
# move these, and `scripts/migrate_speaker_store.py` reads them once.
LEGACY_REGISTRY = "r7_speaker_registry.json"
LEGACY_EVALUATION = "r7_speaker_evaluation.json"
LEGACY_TURN_EVIDENCE = "r7_speaker_turn_evidence.json"
LEGACY_NAMES = (LEGACY_TURN_EVIDENCE, LEGACY_EVALUATION, LEGACY_REGISTRY)


class SpeakerStoreUnavailable(RuntimeError):
    """The private bucket is not configured, or has not been migrated into yet."""


def meeting_key(uid: str) -> str:
    return f"speakers/meetings/{quote(str(uid), safe='')}.npz"


def pack_meeting(evidence: Mapping[str, Any]) -> bytes:
    """Serialize ``{"spec_hash": ..., "turns": [...]}`` with the voiceprints as one binary array."""
    import numpy as np  # deferred: state sync imports this module without needing numpy

    turns = []
    values = []
    for turn in evidence.get("turns") or []:
        row = dict(turn)
        embedding = row.pop("embedding", None)
        if embedding is not None:
            vector = np.asarray(embedding, dtype=np.float64)
            values.append(vector)
            row["_embedding_len"] = int(vector.size)
        turns.append(row)
    flat = np.concatenate(values) if values else np.zeros(0, dtype=np.float64)
    narrow = flat.astype(np.float32)
    if np.array_equal(narrow.astype(np.float64), flat):
        flat = narrow
    meta = {**evidence, "turns": turns, "schema": MEETING_SCHEMA}
    buf = io.BytesIO()
    np.savez_compressed(
        buf,
        meta=np.frombuffer(json.dumps(meta, separators=(",", ":")).encode(), dtype=np.uint8),
        embeddings=flat,
    )
    return buf.getvalue()


def unpack_meeting(data: bytes) -> dict[str, Any]:
    import numpy as np

    with np.load(io.BytesIO(data), allow_pickle=False) as archive:
        meta = json.loads(bytes(archive["meta"]).decode())
        flat = archive["embeddings"].astype(np.float64)
    if meta.pop("schema", None) != MEETING_SCHEMA:
        raise ValueError("unsupported speaker meeting schema")
    offset = 0
    for turn in meta["turns"]:
        size = turn.pop("_embedding_len", None)
        if size is not None:
            turn["embedding"] = flat[offset : offset + size].tolist()
            offset += size
    if offset != flat.size:
        raise ValueError("speaker meeting voiceprints do not match its turns")
    return meta


class SpeakerStore:
    """Read and write the private speaker data.

    ``backend`` is a storage backend, or a zero-argument callable returning one so that a run which
    never touches speakers needs no private bucket.  A missing object reads as empty; a failed read
    raises (the backend's ``StorageReadUnavailable``), so an outage is never written back as empty.
    """

    def __init__(self, backend: Any | Callable[[], Any]) -> None:
        self._factory = backend if callable(backend) else lambda: backend
        self._backend: Any = None

    @property
    def backend(self) -> Any:
        if self._backend is None:
            self._backend = self._factory()
        return self._backend

    # --- raw objects ---
    def _read(self, key: str) -> bytes | None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "object"
            return path.read_bytes() if self.backend.get_file(key, path) else None

    def _write(self, key: str, data: bytes) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "object"
            path.write_bytes(data)
            self.backend.put_file(key, path, "application/octet-stream")

    def _read_document(self, key: str) -> dict[str, Any] | None:
        data = self._read(key)
        if data is None:
            return None
        value = json.loads(gzip.decompress(data))
        if not isinstance(value, dict):
            raise ValueError(f"speaker document {key!r} must be a JSON object")
        return value

    def _write_document(self, key: str, value: Mapping[str, Any]) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "object"
            # Streamed: the ledger is large enough that one JSON string has lost a runner before.
            with gzip.open(path, "wt", encoding="utf-8") as handle:
                json.dump(dict(value), handle, separators=(",", ":"), sort_keys=True)
            self.backend.put_file(key, path, "application/gzip")

    # --- meetings ---
    def meeting(self, uid: str) -> dict[str, Any] | None:
        """``{"spec_hash": ..., "turns": [...]}`` for one meeting, or None."""
        data = self._read(meeting_key(uid))
        return None if data is None else unpack_meeting(data)

    def has_meeting(self, uid: str) -> bool:
        return bool(self.backend.exists(meeting_key(uid)))

    def save_meeting(
        self, uid: str, *, spec_hash: str | None, turns: Sequence[Mapping[str, Any]]
    ) -> None:
        evidence = {"spec_hash": spec_hash, "turns": [dict(turn) for turn in turns]}
        self._write(meeting_key(uid), pack_meeting(evidence))

    # --- voice profiles ---
    def has_registry(self) -> bool:
        return bool(self.backend.exists(REGISTRY_KEY))

    def registry(self) -> dict[str, Any]:
        value = self._read_document(REGISTRY_KEY) or empty_registry()
        value.setdefault("version", 1)
        value.setdefault("people", {})
        value.setdefault("history", [])
        return value

    def save_registry(self, registry: Mapping[str, Any]) -> None:
        self._write_document(REGISTRY_KEY, registry)

    def speaker(self, speaker_id: str) -> dict[str, Any] | None:
        return (self.registry().get("people") or {}).get(speaker_id)

    def voiceprints(
        self, speaker_id: str, *, embedding_recipe: str | None = None
    ) -> list[dict[str, Any]]:
        """One person's approved reference voiceprints, optionally for one embedding recipe."""
        person = self.speaker(speaker_id) or {}
        return [
            row
            for row in person.get("references", [])
            if embedding_recipe is None or row.get("embedding_recipe") == embedding_recipe
        ]

    # --- review ledger ---
    def has_evaluation(self) -> bool:
        return bool(self.backend.exists(EVALUATION_KEY))

    def evaluation(self) -> dict[str, Any]:
        value = self._read_document(EVALUATION_KEY)
        return {"reviews": []} if value is None else value

    def save_evaluation(self, evaluation: Mapping[str, Any]) -> None:
        self._write_document(EVALUATION_KEY, evaluation)


def open_speaker_store(storage: Any, state_dir: Path) -> SpeakerStore:
    """The store for a run whose public storage is ``storage``.

    The private bucket when configured; a sibling directory of ``state_dir`` for local-storage
    development; otherwise unavailable on first use. It never falls back to the public bucket.
    """

    def backend() -> Any:
        from citypods.statesync import STATE_PREFIX
        from citypods.storage import LocalStorage, private_b2_from_env

        private = private_b2_from_env()
        if private is None:
            if not isinstance(storage, LocalStorage):
                raise SpeakerStoreUnavailable(
                    "speaker data needs the private bucket: set B2_PRIVATE_BUCKET, "
                    "B2_PRIVATE_KEY_ID and B2_PRIVATE_APP_KEY"
                )
            root = Path(state_dir).with_name(f"{Path(state_dir).name}-private")
            return LocalStorage(root=root, url_prefix="private://local")
        # Writing before the one-time copy would start an empty ledger beside the real one.
        if not private.exists(REGISTRY_KEY) and any(
            storage.exists(f"{STATE_PREFIX}/{name}") for name in LEGACY_NAMES
        ):
            raise SpeakerStoreUnavailable(
                "speaker data has not been copied to the private bucket yet: run "
                "scripts/migrate_speaker_store.py --apply"
            )
        return private

    return SpeakerStore(backend)
