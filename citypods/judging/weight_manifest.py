"""Trusted object manifests for pinned model checkpoints.

A manifest names every object of one revision with its GCS generation, size and hashes. It must be
authenticated independently; remote bytes are only accepted after hash validation.
"""

import hashlib
import re
from pathlib import Path

from citypods.weight_streaming import gcs_range_fetcher

MAX_CONFIG_BYTES = 32 * 1024**2
MAX_OBJECTS = 1000


def validate_manifest(manifest, *, revision, max_total, required, is_weight, prefix=None):
    """Validate a trusted object manifest; ``prefix`` is the object-name prefix of ``revision``."""
    prefix = revision if prefix is None else prefix
    if not isinstance(manifest, dict):
        raise ValueError("invalid model manifest")
    bucket = manifest.get("bucket")
    if (
        not isinstance(bucket, str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
        or ".." in bucket
        or re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", bucket)
    ):
        raise ValueError("invalid model bucket")
    if manifest.get("revision") != revision:
        raise ValueError("unexpected model revision")
    chunk = manifest.get("slice_bytes")
    if type(chunk) is not int or not 8 <= chunk <= 64 * 1024**2:
        raise ValueError("invalid slice size")
    objects = manifest.get("objects")
    if not isinstance(objects, list) or not 0 < len(objects) <= MAX_OBJECTS:
        raise ValueError("invalid object list")
    paths = {}
    total = 0
    for obj in objects:
        if not isinstance(obj, dict):
            raise ValueError("invalid object")
        name = obj.get("name")
        if not isinstance(name, str) or not name.startswith(prefix + "/"):
            raise ValueError("invalid object prefix")
        path = name[len(prefix) + 1 :]
        if (
            any(p in ("", ".", "..") for p in path.split("/"))
            or "\\" in path
            or "\x00" in path
            or path in paths
        ):
            raise ValueError("unsafe or duplicate object path")
        generation, size, digest, slices = (
            obj.get(k) for k in ("generation", "size", "sha256", "slices")
        )
        if (
            not isinstance(generation, str)
            or not re.fullmatch(r"[1-9][0-9]*", generation)
            or type(size) is not int
            or not 0 < size <= max_total
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not isinstance(slices, list)
            or len(slices) != (size + chunk - 1) // chunk
            or any(not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{64}", h) for h in slices)
        ):
            raise ValueError("invalid object identity or hashes")
        if not path.endswith(".safetensors") and size > MAX_CONFIG_BYTES:
            raise ValueError("non-weight object exceeds limit")
        paths[path] = obj
        total += size
    if total > max_total or any(
        "/".join(path.split("/")[:i]) in paths
        for path in paths
        for i in range(1, path.count("/") + 1)
    ):
        raise ValueError("object size or path conflict")
    if any(name not in paths for name in required) or not any(is_weight(p) for p in paths):
        raise ValueError("missing required model files")
    return paths


def fetch_small_objects(paths, bucket, token, directory):
    """Download and SHA-256-verify every non-safetensors object into ``directory``."""
    for path, obj in paths.items():
        if path.endswith(".safetensors"):
            continue
        fetch = gcs_range_fetcher(bucket, obj["name"], obj["generation"], obj["size"], token)
        data = fetch(0, obj["size"])
        if hashlib.sha256(data).hexdigest() != obj["sha256"]:
            raise ValueError("config hash mismatch")
        destination = Path(directory) / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
