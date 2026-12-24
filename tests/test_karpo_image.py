import hashlib
import json

import pytest
import yaml

from scripts import karpo_image

DIGEST = "sha256:" + "b" * 64


def _job(pin):
    env = [{"name": "CITYPODS_KARPO_DEPLOYMENT_PIN", "value": json.dumps(pin)}]
    return {"spec": {"template": {"spec": {"template": {"spec": {"containers": [{"env": env}]}}}}}}


def test_update_moves_the_job_and_its_pin_together():
    old = {"model": "karpo-9b-fp8", "image_digest": "sha256:" + "a" * 64, "lock_sha256": "c" * 64}
    image, env, label = karpo_image.update_args(_job(old), f"registry/image@{DIGEST}")
    assert image == f"--image=registry/image@{DIGEST}"
    digest_part, ceiling_part, pin_part = env.removeprefix("--update-env-vars=^~^").split("~")
    assert ceiling_part == "CITYPODS_MAX_QUESTIONS=5000"
    assert digest_part == f"CITYPODS_IMAGE_DIGEST={DIGEST}"
    pin = json.loads(pin_part.split("=", 1)[1])
    lock = (karpo_image.ROOT / karpo_image.LOCK).read_bytes()
    assert pin == {
        "model": "karpo-9b-fp8",
        "image_digest": DIGEST,
        "lock_sha256": hashlib.sha256(lock).hexdigest(),
    }
    assert label == f"--update-labels=citypods-inputs={karpo_image.inputs_hash()}"


def test_update_refuses_a_mutable_tag():
    with pytest.raises(ValueError, match="immutable"):
        karpo_image.update_args(_job({}), "registry/image:latest")


def test_inputs_hash_changes_with_the_lock(tmp_path):
    for name in karpo_image.INPUTS:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("one")
    before = karpo_image.inputs_hash(tmp_path)
    (tmp_path / karpo_image.LOCK).write_text("two")
    assert karpo_image.inputs_hash(tmp_path) != before
    assert len(before) <= 63


def test_workflow_push_paths_match_the_image_inputs():
    path = karpo_image.ROOT / ".github/workflows/decision-batch.yml"
    triggers = yaml.safe_load(path.read_text())[True]  # YAML 1.1 reads "on" as True
    assert sorted(triggers["push"]["paths"]) == sorted(karpo_image.INPUTS)


def test_launch_and_collection_share_the_worker_ceiling():
    """Collection once kept a 1,000-row cap, so a larger finished run could never be read."""
    from scripts.decision_batch_pilot import KARPO_MAX_QUESTIONS, LIMITS

    source = (karpo_image.ROOT / karpo_image.RUNNER).read_text()
    assert f"\nMAX_ROWS = {KARPO_MAX_QUESTIONS}\n" in source
    assert LIMITS["max_rows"] == KARPO_MAX_QUESTIONS
