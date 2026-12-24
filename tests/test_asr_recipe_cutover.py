"""The ASR recipe cutover (GH#3334): beam 1 and pipeline version 6 must agree everywhere.

The hash covers `beam_size`, and every lane (CPU, Kaggle, Modal, the TPU worker) must produce the
same hash for the same episode, so these defaults cannot drift apart.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import sys
from pathlib import Path

import yaml

from citypods.asr import asr_spec_hash
from citypods.compute.kaggle import KaggleRunItem
from citypods.models import City
from citypods.ops.workqueue import build_manifest
from citypods.transcript_versions import ASR_PIPELINE_VERSION
from tests.test_workqueue import _city, _rec, _tx_items

REPO = Path(__file__).resolve().parent.parent


def _kernel():
    spec = importlib.util.spec_from_file_location(
        "kaggle_kernel_cutover", REPO / "workers" / "kaggle-asr" / "run.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_beam_one_is_the_default_in_every_place_that_sets_one():
    site = yaml.safe_load((REPO / "config" / "site_config.yml").read_text())
    fields = {f.name: f.default for f in dataclasses.fields(City)}
    assert site["defaults"]["asr_beam_size"] == 1
    assert fields["asr_beam_size"] == 1
    assert KaggleRunItem.__dataclass_fields__["beam_size"].default == 1
    assert _kernel().DEFAULT_BEAM_SIZE == 1


def test_the_pipeline_version_is_6():
    assert ASR_PIPELINE_VERSION == "6"


def test_the_recipe_hash_changes_with_the_version_and_with_the_beam():
    def spec(version, beam):
        return asr_spec_hash(
            "media",
            "large-v3-turbo",
            None,
            version,
            language="en",
            compute_type="int8",
            beam_size=beam,
        )

    assert len({spec("5", 5), spec("6", 5), spec("6", 1)}) == 3


def test_v5_transcripts_are_marked_for_refresh_and_v6_ones_are_not():
    def done(uid, version):
        rec = _rec(1, hosted=True)
        rec["transcript"] = {
            "key": f"transcripts/s/{uid}-asr-abc.vtt",
            "pipeline_version": version,
            "words_key": "w",
        }
        return rec

    recs = {"v5": done("v5", "5"), "v6": done("v6", "6"), "none": _rec(1, hosted=True)}
    items = {it.episode_uid: it for it in _tx_items(build_manifest([("s", _city("d"), recs)]))}
    assert {uid: (it.state, it.refresh) for uid, it in items.items()} == {
        "v5": ("done", True),
        "v6": ("done", False),
        "none": ("queued", False),
    }


def test_the_modal_worker_redeploys_when_the_recipe_version_changes():
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "modal-deploy.yml").read_text())
    paths = workflow[True]["push"]["paths"]  # YAML reads the key `on` as True
    assert "citypods/transcript_versions.py" in paths and "config/site_config.yml" in paths
