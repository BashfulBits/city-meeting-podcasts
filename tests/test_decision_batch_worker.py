"""Offline checks of the local GLiDE worker handoff."""

import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path

import pytest

from citypods.judging.decision_batch import canonical_json

WORKER = Path(__file__).resolve().parents[1] / "workers/decision-batch/run_batch.py"
spec = importlib.util.spec_from_file_location("decision_batch_worker", WORKER)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class RequestError(Exception):
    pass


def make_row(question, **extra):
    row = {
        "schema_version": 1,
        "episode_uid": "episode",
        "subject_id": "subject",
        "question_id": "question",
        "tier": "T1",
        "prompt_version": "v1",
        "evidence_digest": "digest",
        "state": "evidence",
        "question": question,
        **extra,
    }
    row["item_id"] = hashlib.sha256(canonical_json(row).encode()).hexdigest()
    return row


def write_input(path, rows):
    with gzip.open(path, "wt", encoding="utf-8") as stream:
        for row in rows:
            stream.write(canonical_json(row) + "\n")


def test_worker_runs_one_model_load_and_preserves_typed_answers(tmp_path):
    rows = [
        make_row({"type": "noul", "instructions": "yes?"}),
        make_row({"type": "score", "instructions": "grade", "criteria": ["low", "high"]}),
        make_row(
            {"type": "choice", "instructions": "choose", "criteria": {"A": "one", "B": "two"}},
            subject_ids={"A": "first", "B": "second"},
        ),
    ]
    source, output = tmp_path / "input.gz", tmp_path / "output.gz"
    write_input(source, rows)
    loads = []

    class Model:
        def decide_batch(self, requests):
            assert [next(iter(r["questions"])) for r in requests] == [r["item_id"] for r in rows]
            answers = [
                {"type": "noul", "noul": 0.7},
                {"type": "score", "score": 1},
                {"type": "choice", "choice": "B"},
            ]
            return [
                {"answers": {row["item_id"]: answer}, "usage": {"input_tokens": 12}}
                for row, answer in zip(rows, answers, strict=True)
            ]

    def load():
        loads.append(True)
        return Model(), RequestError

    worker.run_batch(source, output, load)
    with gzip.open(output, "rt", encoding="utf-8") as stream:
        result = [json.loads(line) for line in stream]
    assert len(loads) == 1
    assert [r["item_id"] for r in result] == [r["item_id"] for r in rows]
    assert [r["answer"]["type"] for r in result] == ["noul", "score", "choice"]
    assert all(r["input_tokens"] == 12 for r in result)


def test_too_large_is_bounded_result(tmp_path):
    row = make_row({"type": "noul", "instructions": "yes?"})
    source, output = tmp_path / "input.gz", tmp_path / "output.gz"
    write_input(source, [row])

    class Model:
        def decide_batch(self, requests):
            return [RequestError("prompt exceeds the maximum context length")]

    worker.run_batch(source, output, lambda: (Model(), RequestError))
    with gzip.open(output, "rt", encoding="utf-8") as stream:
        assert json.loads(stream.read()) == {
            "schema_version": 1,
            "item_id": row["item_id"],
            "status": "too_large",
        }


@pytest.mark.parametrize("mode", ["duplicate", "tamper", "too_many", "expanded", "compressed"])
def test_bad_input_never_loads_model(tmp_path, monkeypatch, mode):
    row = make_row({"type": "noul", "instructions": "yes?"})
    source, output = tmp_path / "input.gz", tmp_path / "output.gz"
    if mode == "tamper":
        row["state"] = "changed"
    write_input(source, [row, row] if mode in {"duplicate", "too_many"} else [row])
    if mode == "too_many":
        monkeypatch.setattr(worker, "MAX_ROWS", 1)
    if mode == "expanded":
        monkeypatch.setattr(worker, "MAX_EXPANDED_BYTES", 1)
    if mode == "compressed":
        monkeypatch.setattr(worker, "MAX_COMPRESSED_BYTES", 1)
    with pytest.raises(ValueError):
        worker.run_batch(source, output, lambda: pytest.fail("model loaded for invalid input"))
    assert not output.exists()


@pytest.mark.parametrize("reply", [[], [RequestError("unknown")], [{"answers": {}}]])
def test_failed_result_does_not_publish_or_replace_existing_output(tmp_path, reply):
    source, output = tmp_path / "input.gz", tmp_path / "output.gz"
    write_input(source, [make_row({"type": "noul", "instructions": "yes?"})])
    output.write_bytes(b"previous")

    class Model:
        def decide_batch(self, requests):
            return reply

    with pytest.raises(ValueError):
        worker.run_batch(source, output, lambda: (Model(), RequestError))
    assert output.read_bytes() == b"previous"


def test_exported_frozen_batch_with_fake_runtime(tmp_path):
    from scripts.eval_decision_batch import main

    source = Path(os.environ.get("CITYPODS_TEST_DECISION_BATCH", tmp_path / "input.gz"))
    if "CITYPODS_TEST_DECISION_BATCH" not in os.environ:
        assert main(["--output", str(source)]) == 0
    with gzip.open(source, "rt", encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream]
    kinds = {row["question"]["type"] for row in rows}
    assert kinds == {"noul", "score", "choice"}
    assert any("subject_ids" in row for row in rows)
    assert any("subject_ids" not in row for row in rows)

    class Model:
        def decide_batch(self, requests):
            replies = []
            for request in requests:
                item_id, question = next(iter(request["questions"].items()))
                kind = question["type"]
                value = (
                    0.5
                    if kind == "noul"
                    else 0
                    if kind == "score"
                    else next(iter(question["criteria"]))
                )
                replies.append({"answers": {item_id: {"type": kind, kind: value}}})
            return replies

    output = tmp_path / "output.gz"
    worker.run_batch(source, output, lambda: (Model(), RequestError))
    with gzip.open(output, "rt", encoding="utf-8") as stream:
        results = [json.loads(line) for line in stream]
    assert [row["item_id"] for row in results] == [row["item_id"] for row in rows]
    assert all(result["status"] == "ok" for result in results)


def test_failed_atomic_replace_preserves_previous_output(tmp_path, monkeypatch):
    row = make_row({"type": "noul", "instructions": "yes?"})
    source, output = tmp_path / "input.gz", tmp_path / "output.gz"
    write_input(source, [row])
    output.write_bytes(b"previous")

    class Model:
        def decide_batch(self, requests):
            return [{"answers": {row["item_id"]: {"type": "noul", "noul": 0.5}}}]

    def fail_replace(*args):
        raise OSError("replace failed")

    monkeypatch.setattr(worker.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        worker.run_batch(source, output, lambda: (Model(), RequestError))
    assert output.read_bytes() == b"previous"
    assert set(tmp_path.iterdir()) == {source, output}


def _cloud_module(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "run_batch", worker)
    path = WORKER.with_name("cloud_batch.py")
    cloud_spec = importlib.util.spec_from_file_location("cloud_batch", path)
    cloud = importlib.util.module_from_spec(cloud_spec)
    cloud_spec.loader.exec_module(cloud)
    return cloud


def _cloud_fixture(cloud):
    from citypods.judging.decision_batch_transport import (
        PreconditionFailed,
        put_chunk,
        seal_manifest,
    )

    class Store:
        def __init__(self):
            self.objects = {}
            self.next_generation = 1

        def get(self, key, generation=None):
            obj = self.objects.get(key)
            if obj is None or (generation is not None and obj[1] != generation):
                return None
            return obj

        def put(self, key, data, if_generation_match):
            old = self.objects.get(key)
            if (old[1] if old else 0) != if_generation_match:
                raise PreconditionFailed()
            generation = self.next_generation
            self.next_generation += 1
            self.objects[key] = (data, generation)
            return generation

    store = Store()
    row = make_row({"type": "noul", "instructions": "yes?"})
    chunk = put_chunk(store, [row], max_rows=1000, max_bytes=100000, max_estimated_tokens=100000)
    image = "sha256:" + "1" * 64
    manifest_id = seal_manifest(
        store,
        [chunk],
        model_revision=cloud.MODEL_REVISION,
        image_digest=image,
        settings={"token_budget": 16384, "max_len": 4096, "launch_mode": "regular"},
        max_rows=1000,
        max_bytes=100000,
        max_estimated_tokens=100000,
    )
    store.put(
        "dispatch/admission.json",
        canonical_json(
            {"outstanding": {"manifest_id": manifest_id, "attempt_id": "attempt"}}
        ).encode(),
        0,
    )

    class Model:
        def decide_batch(self, requests):
            return [
                {
                    "answers": {row["item_id"]: {"type": "noul", "noul": 0.5}},
                    "usage": {"input_tokens": 10},
                }
            ]

    return store, manifest_id, image, row, lambda settings: (Model(), RequestError)


def test_cloud_schema_two_admission_requires_matching_active_model_slot(monkeypatch):
    cloud = _cloud_module(monkeypatch)
    store, _, _, _, _ = _cloud_fixture(cloud)
    state = store.get("dispatch/admission.json")
    ledger = {
        "schema_version": 2,
        "outstanding_by_model": {"karpo-9b-fp8": "attempt"},
        "reservations_by_attempt": {
            "attempt": {
                "model": "karpo-9b-fp8",
                "manifest_id": "manifest",
                "claim_id": "claim",
                "mode": "canary",
                "utc_launch_day": "2026-12-03",
            },
        },
    }
    store.put("dispatch/admission.json", canonical_json(ledger).encode(), state[1])
    cloud._admitted(store, "manifest", "attempt")
    karpo = {
        "model": "karpo-9b-fp8",
        "claim_id": "claim",
        "mode": "canary",
        "utc_day": "2026-12-03",
    }
    cloud._admitted(store, "manifest", "attempt", karpo)
    with pytest.raises(ValueError, match="outstanding reservation"):
        cloud._admitted(store, "manifest", "attempt", {**karpo, "claim_id": "old"})
    with pytest.raises(ValueError, match="outstanding reservation"):
        cloud._admitted(store, "other", "attempt")
    ledger["outstanding_by_model"].clear()
    state = store.get("dispatch/admission.json")
    store.put("dispatch/admission.json", canonical_json(ledger).encode(), state[1])
    with pytest.raises(ValueError, match="outstanding reservation"):
        cloud._admitted(store, "manifest", "attempt")


def test_karpo_settings_bind_every_row_to_its_evidence(monkeypatch):
    cloud = _cloud_module(monkeypatch)
    row = make_row({"type": "noul", "instructions": "yes?"}, task="tag", question_id="supported")
    settings = {
        "schema_version": 1,
        "claim_id": "claim",
        "utc_day": "2026-12-03",
        "model": "karpo-9b-fp8",
        "mode": "canary",
        "recipe": "karpo-tag-v1",
        "weights_sha256": "a" * 64,
        "bindings": [
            {
                "job_id": "job",
                "request_digest": "b" * 64,
                "questions": {"qid": {"item_id": row["item_id"], "evidence_digest": "digest"}},
            }
        ],
    }
    cloud._validate_karpo_settings(settings, [row])
    settings["bindings"][0]["questions"]["qid"]["evidence_digest"] = "wrong"
    with pytest.raises(ValueError, match="evidence mismatch"):
        cloud._validate_karpo_settings(settings, [row])


def test_karpo_settings_allow_256_jobs_and_reject_more(monkeypatch):
    cloud = _cloud_module(monkeypatch)
    row = make_row({"type": "noul", "instructions": "yes?"}, task="tag", question_id="supported")
    settings = {
        "schema_version": 1,
        "claim_id": "claim",
        "utc_day": "2026-12-03",
        "model": "karpo-9b-fp8",
        "mode": "canary",
        "recipe": "karpo-tag-v1",
        "weights_sha256": "a" * 64,
        "bindings": [
            {
                "job_id": f"job-{i:03d}",
                "request_digest": "b" * 64,
                "questions": {"qid": {"item_id": row["item_id"], "evidence_digest": "digest"}},
            }
            for i in range(256)
        ],
    }
    cloud._validate_karpo_settings(settings, [row])
    settings["bindings"].append({**settings["bindings"][-1], "job_id": "job-256"})
    with pytest.raises(ValueError, match="bindings"):
        cloud._validate_karpo_settings(settings, [row])


def test_karpo_settings_allow_multiple_questions_per_job_up_to_1000(monkeypatch):
    cloud = _cloud_module(monkeypatch)
    row = make_row({"type": "noul", "instructions": "yes?"}, task="tag", question_id="supported")
    questions = {
        f"qid-{i}": {"item_id": row["item_id"], "evidence_digest": "digest"} for i in range(4)
    }
    settings = {
        "schema_version": 1,
        "claim_id": "claim",
        "utc_day": "2026-12-03",
        "model": "karpo-9b-fp8",
        "mode": "canary",
        "recipe": "karpo-tag-v1",
        "weights_sha256": "a" * 64,
        "bindings": [
            {"job_id": f"job-{i:03d}", "request_digest": "b" * 64, "questions": questions}
            for i in range(250)
        ],
    }
    cloud._validate_karpo_settings(settings, [row])
    settings["bindings"].append(
        {"job_id": "job-250", "request_digest": "b" * 64, "questions": questions}
    )
    with pytest.raises(ValueError, match="coverage"):
        cloud._validate_karpo_settings(settings, [row])


def test_karpo_streaming_rejects_changed_weight_manifest(monkeypatch):
    import sys

    cloud = _cloud_module(monkeypatch)
    monkeypatch.setitem(sys.modules, "cloud_batch", cloud)
    adapter_spec = importlib.util.spec_from_file_location(
        "karpo_batch", WORKER.with_name("karpo_batch.py")
    )
    adapter = importlib.util.module_from_spec(adapter_spec)
    adapter_spec.loader.exec_module(adapter)
    monkeypatch.setitem(sys.modules, "karpo_batch", adapter)
    spec = importlib.util.spec_from_file_location(
        "karpo_cloud", WORKER.with_name("karpo_cloud_batch.py")
    )
    karpo_cloud = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(karpo_cloud)

    class Store:
        def __init__(self, bucket, token):
            pass

        def get(self, key, generation):
            return b"changed", generation

    monkeypatch.setattr(karpo_cloud, "GCSObjectStore", Store)
    monkeypatch.setattr(karpo_cloud.Path, "read_bytes", lambda self: b"locked")
    image = "sha256:" + "a" * 64
    monkeypatch.setenv("CITYPODS_IMAGE_DIGEST", image)
    pin = {
        "model": "karpo-9b-fp8",
        "checkpoint": "0fb729874694e9a4928882eefb2cb1aa49b93735",
        "image_digest": image,
        "lock_sha256": hashlib.sha256(b"locked").hexdigest(),
        "recipe": "karpo-tag-v1",
        "gpu": "L4",
        "manifest_bucket": "model-bucket",
        "manifest_key": "manifest.json",
        "manifest_generation": 1,
        "manifest_sha256": "b" * 64,
    }
    with pytest.raises(ValueError, match="generation or digest mismatch"):
        karpo_cloud._streaming_main(pin)


def test_cloud_publishes_generation_pinned_result_and_replays_without_model(tmp_path, monkeypatch):
    cloud = _cloud_module(monkeypatch)
    store, manifest_id, image, row, load = _cloud_fixture(cloud)
    result = cloud.run_cloud(store, manifest_id, "attempt", "execution", image, load)
    assert result["count"] == 1
    assert result["telemetry"]["input_tokens"] == [10]
    data, generation = store.get(result["key"], result["generation"])
    assert generation == result["generation"]
    assert json.loads(gzip.decompress(data))["item_id"] == row["item_id"]
    assert (
        cloud.run_cloud(
            store,
            manifest_id,
            "attempt",
            "execution",
            image,
            lambda settings: pytest.fail("replay loaded model"),
        )
        == result
    )
    with pytest.raises(ValueError, match="identity mismatch"):
        cloud.run_cloud(store, manifest_id, "attempt", "other-execution", image, load)


def test_cloud_rejects_bad_generation_and_duplicate_claim_before_model(monkeypatch):
    cloud = _cloud_module(monkeypatch)
    store, manifest_id, image, _, load = _cloud_fixture(cloud)
    key = next(key for key in store.objects if key.startswith("pending/"))
    data, generation = store.objects[key]
    store.objects[key] = (data, generation + 100)
    with pytest.raises(ValueError, match="generation or digest mismatch"):
        cloud.run_cloud(store, manifest_id, "attempt", "execution", image, load)
    store.objects[key] = (data, generation)
    store.put(f"attempts/{manifest_id}/attempt/claim.json", b"another worker", 0)
    with pytest.raises(ValueError, match="already claimed"):
        cloud.run_cloud(store, manifest_id, "attempt", "execution", image, load)
    assert not any(key.endswith("completion.json") for key in store.objects)


def test_cloud_failed_inference_and_stale_attempt_never_publish(monkeypatch):
    cloud = _cloud_module(monkeypatch)
    store, manifest_id, image, _, _ = _cloud_fixture(cloud)

    class Model:
        def decide_batch(self, requests):
            state = store.objects["dispatch/admission.json"]
            store.put("dispatch/admission.json", b'{"outstanding":null}', state[1])
            return []

    with pytest.raises(ValueError):
        cloud.run_cloud(
            store,
            manifest_id,
            "attempt",
            "execution",
            image,
            lambda settings: (Model(), RequestError),
        )
    assert not any(key.endswith("result.jsonl.gz") for key in store.objects)


def test_cloud_stale_after_inference_does_not_publish(monkeypatch):
    cloud = _cloud_module(monkeypatch)
    store, manifest_id, image, row, _ = _cloud_fixture(cloud)

    class Model:
        def decide_batch(self, requests):
            state = store.objects["dispatch/admission.json"]
            store.put("dispatch/admission.json", b'{"outstanding":null}', state[1])
            return [{"answers": {row["item_id"]: {"type": "noul", "noul": 0.5}}}]

    with pytest.raises(ValueError, match="outstanding reservation"):
        cloud.run_cloud(
            store,
            manifest_id,
            "attempt",
            "execution",
            image,
            lambda settings: (Model(), RequestError),
        )
    assert not any(key.endswith("result.jsonl.gz") for key in store.objects)


def test_cloud_worker_hands_off_to_collector(monkeypatch):
    from citypods.judging.decision_batch_transport import collect

    cloud = _cloud_module(monkeypatch)
    store, manifest_id, image, _, load = _cloud_fixture(cloud)
    cloud.run_cloud(store, manifest_id, "attempt", "execution", image, load)
    receipt = collect(store, manifest_id, "attempt")
    assert store.get(f"receipts/{receipt}.json") is not None
    assert collect(store, manifest_id, "attempt") == receipt


def test_glide_rejects_bad_model_manifest_before_cloud_claim(tmp_path, monkeypatch):
    cloud = _cloud_module(monkeypatch)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text("{}")
    for key in (
        "DECISION_BATCH_MANIFEST_ID",
        "DECISION_BATCH_ATTEMPT_ID",
        "CLOUD_RUN_EXECUTION",
        "CITYPODS_IMAGE_DIGEST",
    ):
        monkeypatch.setenv(key, "unused")
    monkeypatch.setenv("CITYPODS_MODEL_BUCKET", "example-model-bucket")
    monkeypatch.setenv("CITYPODS_MODEL_DIR", str(tmp_path / "model"))
    monkeypatch.setenv("CITYPODS_MODEL_MANIFEST", str(manifest_path))
    monkeypatch.setattr(cloud, "run_cloud", lambda *args: pytest.fail("claimed batch"))
    with pytest.raises(ValueError, match="unexpected bucket"):
        cloud.main()


def test_stream_gpu_type_guard(monkeypatch):
    cloud = _cloud_module(monkeypatch)
    assert cloud._matches_gpu("L4", "NVIDIA L4")
    assert cloud._matches_gpu("RTX_PRO_6000", "NVIDIA RTX PRO 6000 Blackwell Server Edition")
    assert not cloud._matches_gpu("L4", "NVIDIA RTX PRO 6000 Blackwell Server Edition")
    assert not cloud._matches_gpu("RTX_PRO_6000", "NVIDIA RTX PRO 6000 fake")
    with pytest.raises(ValueError, match="unsupported"):
        cloud._matches_gpu("other", "NVIDIA L4")


def test_stream_manifest_revision_matches_batch_revision(monkeypatch):
    from citypods.judging.glide_stream import REVISION, validate_manifest

    cloud = _cloud_module(monkeypatch)
    assert cloud.MODEL_REVISION == REVISION
    with pytest.raises(ValueError, match="revision"):
        validate_manifest({"bucket": "test-bucket", "revision": "other"})


def _sealed_with(cloud, store, row, image, **extra):
    from citypods.judging.decision_batch_transport import put_chunk, seal_manifest

    chunk = put_chunk(store, [row], max_rows=1000, max_bytes=100000, max_estimated_tokens=100000)
    manifest_id = seal_manifest(
        store,
        [chunk],
        model_revision=cloud.MODEL_REVISION,
        image_digest=image,
        settings={"token_budget": 16384, "max_len": 4096, "launch_mode": "regular"},
        max_rows=1000,
        max_bytes=100000,
        max_estimated_tokens=100000,
        **extra,
    )
    store.objects["dispatch/admission.json"] = (
        canonical_json(
            {"outstanding": {"manifest_id": manifest_id, "attempt_id": "attempt"}}
        ).encode(),
        99,
    )
    return manifest_id


def _published_pin(store, tmp_path, image, gpu="L4"):
    from citypods.gpu_launch import kernel_cache

    source = tmp_path / "src"
    (source / "k").mkdir(parents=True)
    (source / "k" / "a.json").write_text("{}")
    key = kernel_cache.cache_key(
        gpu_arch="sm_89" if gpu == "L4" else "sm_120",
        image_digest=image,
        model_revision="ab54df5acba0eebf7df45560ffdaacd64e32df3b",
        adapter="glide-9b",
        token_budget=16384,
    )
    return kernel_cache.publish(store, key, kernel_cache.build_archive(source), gpu=gpu, entries=1)


def test_cloud_restores_the_pinned_kernel_cache_before_loading(tmp_path, monkeypatch):
    cloud = _cloud_module(monkeypatch)
    store, _, image, row, load = _cloud_fixture(cloud)
    pin = _published_pin(store, tmp_path, image)
    manifest_id = _sealed_with(cloud, store, row, image, gpu="L4", kernel_cache=pin)
    cache_dir = tmp_path / "triton"
    monkeypatch.setenv("TRITON_CACHE_DIR", str(cache_dir))
    seen = []

    def checked_load(settings):
        seen.append((cache_dir / "k" / "a.json").exists())
        return load(settings)

    result = cloud.run_cloud(store, manifest_id, "attempt", "execution", image, checked_load)
    assert seen == [True]
    assert result["telemetry"]["kernel_cache"]["restored"] is True
    assert result["telemetry"]["kernel_cache"]["sha256"] == pin["sha256"]


def test_cloud_rejects_gpu_and_budget_mismatches_before_model(tmp_path, monkeypatch):
    cloud = _cloud_module(monkeypatch)
    store, _, image, row, _ = _cloud_fixture(cloud)
    manifest_id = _sealed_with(cloud, store, row, image, gpu="RTX_PRO_6000")
    with pytest.raises(ValueError, match="unapproved runtime"):  # job declares the default L4
        cloud.run_cloud(
            store,
            manifest_id,
            "attempt",
            "execution",
            image,
            lambda settings: pytest.fail("model loaded"),
        )
    monkeypatch.setenv("CITYPODS_DECISION_GPU", "H100")
    with pytest.raises(ValueError, match="unsupported configured GPU"):
        cloud._declared_gpu()


def test_fla_configs_are_enabled_per_architecture_and_can_be_disabled(monkeypatch):
    cloud = _cloud_module(monkeypatch)
    for name in ("FLA_CONFIG_DIR", "FLA_CACHE_MODE", "CITYPODS_FLA_CACHE_MODE"):
        monkeypatch.delenv(name, raising=False)
    info = cloud.enable_fla_configs("L4")
    assert info["enabled"] and info["arch"] == "sm_89" and info["files"] == 6
    assert os.environ["FLA_CACHE_MODE"] == "fuzzy"
    assert os.environ["FLA_CONFIG_DIR"].endswith("config/fla/sm_89")
    monkeypatch.delenv("FLA_CONFIG_DIR")
    monkeypatch.delenv("FLA_CACHE_MODE")
    assert cloud.enable_fla_configs("RTX_PRO_6000")["arch"] == "sm_120"
    monkeypatch.delenv("FLA_CONFIG_DIR")
    monkeypatch.delenv("FLA_CACHE_MODE")
    monkeypatch.setenv("CITYPODS_FLA_CACHE_MODE", "disabled")
    assert cloud.enable_fla_configs("L4") == {"enabled": False, "arch": "sm_89"}
    monkeypatch.setenv("CITYPODS_FLA_CACHE_MODE", "full")
    with pytest.raises(ValueError, match="must be one of"):
        cloud.enable_fla_configs("L4")


def test_committed_fla_configs_parse_and_cover_the_expected_kernels():
    root = Path(__file__).resolve().parents[1] / "config" / "fla"
    expected = {
        "chunk_fwd_kernel_o",
        "chunk_gated_delta_rule_fwd_kernel_h_blockdim64",
        "chunk_gated_delta_rule_fwd_kkt_solve_kernel",
        "chunk_local_cumsum_scalar_kernel",
        "l2norm_fwd_kernel",
        "recompute_w_u_fwd_kernel",
    }
    for arch in ("sm_89", "sm_120"):
        files = {p.stem: json.loads(p.read_text()) for p in (root / arch).glob("*.json")}
        assert set(files) == expected
        for document in files.values():
            for name in ("num_warps", "num_stages", "num_ctas", "kwargs"):
                assert name in document["default_config"]
            assert document["autotune_entries"]
