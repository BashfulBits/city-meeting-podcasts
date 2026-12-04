"""Run a pinned Karpo checkpoint through the fenced decision batch transport."""

import hashlib
import json
import os
import re
from pathlib import Path

from cloud_batch import run_cloud
from karpo_batch import KarpoAdapter

from citypods.judging.decision_batch_cloud import GCSObjectStore, metadata_access_token
from citypods.judging.karpo_stream import load_karpo
from citypods.judging.karpo_stream import validate_manifest as validate_stream_manifest
from scripts.download_glide_weights import (
    MODEL_PREFIXES,
    REVISION,
    download,
    validate_destination,
    validate_manifest,
)

KARPO_REVISIONS = set(MODEL_PREFIXES) - {REVISION}


def _streaming_main(pin):
    keys = {
        "model",
        "checkpoint",
        "image_digest",
        "lock_sha256",
        "recipe",
        "gpu",
        "manifest_bucket",
        "manifest_key",
        "manifest_generation",
        "manifest_sha256",
    }
    revisions = {
        "karpo-9b-fp8": "0fb729874694e9a4928882eefb2cb1aa49b93735",
        "karpo-12b-fp8": "664640316919ce368750b3e16cc263e927ac6e2b",
    }
    if not isinstance(pin, dict) or set(pin) != keys:
        raise ValueError("invalid Karpo deployment pin")
    if (
        pin["model"] not in revisions
        or pin["checkpoint"] != revisions[pin["model"]]
        or pin["recipe"] != "karpo-tag-v1"
        or pin["gpu"] != "L4"
        or not isinstance(pin["image_digest"], str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", pin["image_digest"])
        or pin["image_digest"] != os.environ["CITYPODS_IMAGE_DIGEST"]
        or not isinstance(pin["lock_sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", pin["lock_sha256"])
        or pin["lock_sha256"]
        != hashlib.sha256(Path("/app/constraints/decision-gpu.txt").read_bytes()).hexdigest()
        or not isinstance(pin["manifest_key"], str)
        or not pin["manifest_key"]
        or type(pin["manifest_generation"]) is not int
        or pin["manifest_generation"] <= 0
        or not isinstance(pin["manifest_sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", pin["manifest_sha256"])
    ):
        raise ValueError("unapproved Karpo deployment pin")
    manifest_store = GCSObjectStore(pin["manifest_bucket"], metadata_access_token)
    obj = manifest_store.get(pin["manifest_key"], pin["manifest_generation"])
    if (
        obj is None
        or obj[1] != pin["manifest_generation"]
        or hashlib.sha256(obj[0]).hexdigest() != pin["manifest_sha256"]
    ):
        raise ValueError("Karpo weight manifest generation or digest mismatch")
    model_manifest = json.loads(obj[0])
    validate_stream_manifest(model_manifest)
    if model_manifest["revision"] != pin["checkpoint"]:
        raise ValueError("Karpo checkpoint mismatch")

    def load_model(settings):
        import torch
        from karpo_decision.encoding import LengthError
        from karpo_decision.protocol import RequestError

        if (
            not torch.cuda.is_available()
            or "L4" not in torch.cuda.get_device_name()
            or torch.cuda.get_device_capability() < (8, 9)
            or not hasattr(torch, "float8_e4m3fn")
        ):
            raise RuntimeError("expected an L4 CUDA runtime with FP8 support")
        karpo = settings.get("karpo", {})
        if (
            karpo.get("model") != pin["model"]
            or karpo.get("recipe") != pin["recipe"]
            or karpo.get("weights_sha256") != pin["manifest_sha256"]
        ):
            raise ValueError("Karpo batch and deployment pins differ")
        stream_stats = {}
        model = load_karpo(
            model_manifest,
            metadata_access_token(),
            fp8=True,
            workers=8,
            device="cuda",
            max_length=4096,
            token_budget=8192,
            stats=stream_stats,
        )
        print(json.dumps({"karpo_stream": stream_stats}), flush=True)
        return KarpoAdapter(model, RequestError, LengthError), RequestError

    import cloud_batch

    from citypods.judging.cgroup_memory import CgroupMemory

    os.environ.setdefault("TRITON_CACHE_DIR", cloud_batch.DEFAULT_CACHE_DIR)
    print(json.dumps({"fla_configs": cloud_batch.enable_fla_configs("L4")}), flush=True)
    store = GCSObjectStore(os.environ["CITYPODS_BATCH_BUCKET"], metadata_access_token)
    cloud_batch._cgroup_memory = CgroupMemory()
    cloud_batch._cgroup_memory.start()
    try:
        run_cloud(
            store,
            os.environ["DECISION_BATCH_MANIFEST_ID"],
            os.environ["DECISION_BATCH_ATTEMPT_ID"],
            os.environ["CLOUD_RUN_EXECUTION"],
            pin["image_digest"],
            load_model,
            model_revision=pin["checkpoint"],
        )
    finally:
        print(json.dumps({"cgroup_memory_final": cloud_batch._cgroup_memory.stop()}), flush=True)
        cloud_batch._cgroup_memory = None


def main() -> None:
    deployment_pin = os.environ.get("CITYPODS_KARPO_DEPLOYMENT_PIN")
    if deployment_pin is not None:
        _streaming_main(json.loads(deployment_pin))
        return
    manifest_path = Path("/app/model-manifest.json")
    model_manifest = json.loads(manifest_path.read_text())
    validate_manifest(model_manifest)
    revision = model_manifest["revision"]
    if revision not in KARPO_REVISIONS:
        raise ValueError("expected an approved Karpo checkpoint")
    model_dir = Path(os.environ["CITYPODS_MODEL_DIR"])
    validate_destination(model_dir)

    def load_model(settings):
        import torch
        from fla.ops.gated_delta_rule import chunk_gated_delta_rule
        from karpo_decision.decider import Decider
        from karpo_decision.encoding import LengthError
        from karpo_decision.protocol import RequestError

        if not (
            torch.cuda.is_available()
            and torch.cuda.is_bf16_supported()
            and torch.version.cuda == "13.0"
            and "L4" in torch.cuda.get_device_name()
            and callable(chunk_gated_delta_rule)
        ):
            raise RuntimeError("expected an L4 BF16 CUDA 13.0 runtime with flash-linear-attention")
        print("decision batch model download started", flush=True)
        timings = download(model_manifest, model_dir, metadata_access_token())
        print(json.dumps({"model_download": timings}), flush=True)
        model = Decider.from_pretrained(
            str(model_dir),
            device="cuda",
            max_length=settings["max_len"],
            token_budget=settings["token_budget"],
        )
        return KarpoAdapter(model, RequestError, LengthError), RequestError

    store = GCSObjectStore(os.environ["CITYPODS_BATCH_BUCKET"], metadata_access_token)
    run_cloud(
        store,
        os.environ["DECISION_BATCH_MANIFEST_ID"],
        os.environ["DECISION_BATCH_ATTEMPT_ID"],
        os.environ["CLOUD_RUN_EXECUTION"],
        os.environ["CITYPODS_IMAGE_DIGEST"],
        load_model,
        model_revision=revision,
    )


if __name__ == "__main__":
    main()
