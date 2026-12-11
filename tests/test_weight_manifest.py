import hashlib

import pytest

from citypods.judging.weight_manifest import fetch_small_objects, validate_manifest

REVISION = "0" * 40
BUCKET = "example-model-bucket"
RULES = {
    "revision": REVISION,
    "max_total": 1000,
    "required": ("config.json",),
    "is_weight": lambda path: path.endswith(".safetensors"),
}


def manifest(**changes):
    def entry(name, data):
        digest = hashlib.sha256(data).hexdigest()
        return {
            "name": f"{REVISION}/{name}",
            "generation": "123",
            "size": len(data),
            "sha256": digest,
            "slices": [digest],
        }

    return {
        "bucket": BUCKET,
        "revision": REVISION,
        "slice_bytes": 64,
        "objects": [entry("config.json", b"{}"), entry("model.safetensors", b"weights")],
        **changes,
    }


def test_valid_manifest_returns_paths_under_the_revision():
    assert set(validate_manifest(manifest(), **RULES)) == {"config.json", "model.safetensors"}


@pytest.mark.parametrize(
    ("changes", "match"),
    [({"bucket": "Bad_Bucket"}, "bucket"), ({"revision": "other"}, "revision")],
)
def test_manifest_rejects_bad_identity(changes, match):
    with pytest.raises(ValueError, match=match):
        validate_manifest(manifest(**changes), **RULES)


def test_manifest_rejects_duplicate_unsafe_and_missing_paths():
    for name in (f"{REVISION}/config.json", f"{REVISION}/../escape"):
        broken = manifest()
        broken["objects"][1]["name"] = name
        with pytest.raises(ValueError, match="unsafe or duplicate"):
            validate_manifest(broken, **RULES)
    with pytest.raises(ValueError, match="missing required"):
        validate_manifest(manifest(), **{**RULES, "required": ("absent.json",)})


def test_fetch_small_objects_verifies_hashes_and_skips_weights(tmp_path, monkeypatch):
    from citypods.judging import weight_manifest

    paths = validate_manifest(manifest(), **RULES)
    monkeypatch.setattr(weight_manifest, "gcs_range_fetcher", lambda *args: lambda a, b: b"{}")
    fetch_small_objects(paths, BUCKET, "token", tmp_path)
    assert (tmp_path / "config.json").read_bytes() == b"{}"
    assert not (tmp_path / "model.safetensors").exists()
    monkeypatch.setattr(weight_manifest, "gcs_range_fetcher", lambda *args: lambda a, b: b"[]")
    with pytest.raises(ValueError, match="hash"):
        fetch_small_objects(paths, BUCKET, "token", tmp_path)
