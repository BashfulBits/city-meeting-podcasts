"""The private B2 bucket helper: env-configured, never hands out a public URL (review/73)."""

from __future__ import annotations

import pytest

from citypods.diarize_engine import build_engine_artifact, engine_keys, engine_recipe
from citypods.diarize_store import EngineStore
from citypods.storage import LocalStorage, private_b2_from_env

_ENV = ("B2_PRIVATE_BUCKET", "B2_PRIVATE_KEY_ID", "B2_PRIVATE_APP_KEY", "B2_PRIVATE_ENDPOINT")


def _clear(monkeypatch) -> None:
    for name in (*_ENV, "B2_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)


def test_not_configured_means_none(monkeypatch) -> None:
    _clear(monkeypatch)
    assert private_b2_from_env() is None
    monkeypatch.setenv("B2_ENDPOINT", "https://s3.us-west-002.backblazeb2.com")
    monkeypatch.setenv("B2_PRIVATE_BUCKET", "b")  # key id and secret still missing
    assert private_b2_from_env() is None


def test_configured_bucket_never_exposes_a_public_url(monkeypatch) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv("B2_ENDPOINT", "s3.us-west-002.backblazeb2.com")
    monkeypatch.setenv("B2_PRIVATE_BUCKET", "citypods-private-test")
    monkeypatch.setenv("B2_PRIVATE_KEY_ID", "id")
    monkeypatch.setenv("B2_PRIVATE_APP_KEY", "secret")
    storage = private_b2_from_env()
    assert storage is not None and storage.bucket == "citypods-private-test"
    assert storage.name == "b2-private"
    with pytest.raises(RuntimeError, match="no public URL"):
        storage.public_url("diarization/x.json")


def test_private_put_returns_a_private_reference_not_a_url(monkeypatch, tmp_path) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv("B2_ENDPOINT", "https://s3.us-west-002.backblazeb2.com")
    monkeypatch.setenv("B2_PRIVATE_BUCKET", "citypods-private-test")
    monkeypatch.setenv("B2_PRIVATE_KEY_ID", "id")
    monkeypatch.setenv("B2_PRIVATE_APP_KEY", "secret")
    storage = private_b2_from_env()
    uploads = []
    # exercise the real S3CompatibleStorage.put_file; only the network call is replaced
    monkeypatch.setattr(
        storage._client,
        "upload_file",
        lambda path, bucket, key, ExtraArgs: uploads.append(
            (bucket, key, ExtraArgs["ContentType"])
        ),
    )
    path = tmp_path / "f"
    path.write_text("x")
    ref = storage.put_file("diarization/a.json", path, "application/json")
    assert ref == "private://citypods-private-test/diarization/a.json"
    assert uploads == [("citypods-private-test", "diarization/a.json", "application/json")]


def test_engine_store_writes_the_sidecar_before_the_artifact(tmp_path) -> None:
    """The artifact is the completion marker, so a reader that sees it can rely on its sidecar."""
    order: list[str] = []

    class Recording(LocalStorage):
        def put_file(self, key, local_path, content_type):
            order.append(key)
            return super().put_file(key, local_path, content_type)

    store = EngineStore(Recording(root=tmp_path / "p", url_prefix="private://x"))
    recipe = engine_recipe(
        model="m", embedding_model="e", threshold=1.05, engine="tpu-jax", embedding_ver="v"
    )
    keys = engine_keys("src", "uid", "abc")
    art = build_engine_artifact([{"start": 0.0, "end": 1.0, "cluster": "0"}], recipe=recipe)
    store.put(keys, art, b"sidecar-bytes")
    assert order == [keys.sidecar, keys.artifact]
    assert store.exists(keys) and store.get(keys).sidecar_key == keys.sidecar
    assert store.get(engine_keys("src", "other", "zzz")) is None
