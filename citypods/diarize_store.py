"""Read/write engine artifacts and sidecars in the private store (review/76 §2, §6).

A thin layer over any ``StorageBackend``: the production target is the private B2 bucket
(`citypods.storage.private_b2_from_env`), tests use `LocalStorage`.  The sidecar is written first
and the artifact second, so an artifact's existence is the completion marker for the pair: a
consumer that sees the artifact can rely on its sidecar.  Writes are content-addressed (audio +
recipe), so a duplicate producer writes identical bytes and a resumed run just skips what exists.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from citypods.diarize_engine import (
    EngineArtifact,
    EngineKeys,
    pack_embeddings,
    parse_engine_artifact,
)
from citypods.diarize_sidecar import DiarizeSidecar


class EngineStore:
    def __init__(self, storage: Any) -> None:
        self.storage = storage

    def exists(self, keys: EngineKeys) -> bool:
        return bool(self.storage.exists(keys.artifact))

    def put(
        self, keys: EngineKeys, artifact: dict[str, Any], sidecar: DiarizeSidecar | bytes | None
    ) -> None:
        """Upload the sidecar (if any) and then the artifact, which marks the pair complete."""
        with tempfile.TemporaryDirectory() as directory:
            if sidecar is not None:
                data = sidecar if isinstance(sidecar, bytes) else sidecar.to_bytes()
                path = Path(directory) / "sidecar.npz"
                path.write_bytes(data)
                self.storage.put_file(keys.sidecar, path, "application/octet-stream")
                artifact = {**artifact, "sidecar": keys.sidecar}
            path = Path(directory) / "engine.json"
            path.write_text(json.dumps(pack_embeddings(artifact), separators=(",", ":")))
            self.storage.put_file(keys.artifact, path, "application/json")

    def get(self, keys: EngineKeys) -> EngineArtifact | None:
        """The parsed artifact, or None when absent. Raises ValueError for a corrupt artifact."""
        data = self._read(keys.artifact)
        return None if data is None else parse_engine_artifact(data)

    def get_sidecar(self, keys: EngineKeys) -> DiarizeSidecar | None:
        data = self._read(keys.sidecar)
        return None if data is None else DiarizeSidecar.from_bytes(data)

    def _read(self, key: str) -> bytes | None:
        if not self.storage.exists(key):
            return None
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "object"
            return path.read_bytes() if self.storage.get_file(key, path) else None
