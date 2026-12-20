"""Precomputed batched inputs: the CPU half of the batched pipeline done ahead of the GPU.

These run in a fresh interpreter because ``tests/test_asr.py`` leaves a stub ``faster_whisper`` in
``sys.modules``. The end-to-end comparison against the unsplit path needs a real Whisper model, so
it only runs when ``CITYPODS_PARITY_MODEL`` (a model directory) and ``CITYPODS_PARITY_AUDIO`` (a
speech recording) are set; it passed on the production turbo model for recordings with language
set and detected (see changelog.d/kaggle-asr-precompute.md).
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _clean_python(code: str, *args: str) -> str:
    prelude = (
        "import importlib.util, sys\n"
        "needed = ('faster_whisper', 'numpy', 'onnxruntime')\n"
        "if not all(importlib.util.find_spec(m) for m in needed):\n"
        "    sys.exit(77)\n"
        f"sys.path.insert(0, {REPO!r})\n"
    )
    done = subprocess.run(  # noqa: S603 - fixed argv, test-only
        [sys.executable, "-c", prelude + code, *args], capture_output=True, text=True, check=False
    )
    if done.returncode == 77:
        pytest.skip("faster-whisper / numpy / onnxruntime not installed")
    assert done.returncode == 0, done.stderr
    return done.stdout


_SPEECH_REGIONS = """
import numpy as np
from unittest import mock
import faster_whisper.vad as vad

SR = 16000
# 60 s of noise, with VAD forced to report speech regions (each under the 30 s VAD cap) so the
# chunks collect_chunks builds are known: 29 s, then 27 s + 1 s merged.
audio = (np.random.default_rng(1).standard_normal(60 * SR) * 0.05).astype(np.float32)
regions = [
    {"start": 1 * SR, "end": 30 * SR},
    {"start": 31 * SR, "end": 58 * SR},
    {"start": 59 * SR, "end": 60 * SR},
]
"""


def test_prepared_rows_equal_what_the_pipeline_would_compute_for_each_chunk(tmp_path):
    out = _clean_python(
        _SPEECH_REGIONS
        + """
import sys, tempfile
from citypods import asr
from faster_whisper.feature_extractor import FeatureExtractor

kw = {"feature_size": 80}
with mock.patch.object(vad, "get_speech_timestamps", lambda *_a, **_k: [dict(r) for r in regions]):
    with tempfile.NamedTemporaryFile() as f:
        meta = asr.prepare_batched_inputs(audio, f, feature_kwargs=kw)
        f.flush()
        pre = asr.PrecomputedInputs.open(meta, f.name)
        fe = FeatureExtractor(**kw)
        chunks, _ = vad.collect_chunks(audio, regions, max_duration=30)
        ok = len(chunks) == meta["n_audio_chunks"] == meta["n_rows"]
        for i, chunk in enumerate(chunks):
            want = fe(chunk)
            got = pre.features[i, :, : meta["frame_counts"][i]]
            pad = pre.features[i, :, meta["frame_counts"][i] :]
            ok &= np.array_equal(want, got) and not pad.any()
        replay = asr._ReplayExtractor(fe, pre)
        again = [replay(c)[..., :-1] for c in chunks]
        ok &= all(np.array_equal(fe(c)[..., :-1], a) for c, a in zip(chunks, again))
        print(ok, meta["n_rows"], meta["n_mels"], meta["n_samples"] == 60 * SR)
""",
    )
    assert out.split() == ["True", "2", "80", "True"]


def test_a_recording_with_no_speech_prepares_zero_rows_and_replays_cleanly():
    out = _clean_python(
        _SPEECH_REGIONS
        + """
import tempfile
from citypods import asr

with mock.patch.object(vad, "get_speech_timestamps", lambda *_a, **_k: []):
    with tempfile.NamedTemporaryFile() as f:
        meta = asr.prepare_batched_inputs(audio, f, feature_kwargs={})
        f.flush()
        pre = asr.PrecomputedInputs.open(meta, f.name)
        print(meta["n_rows"], meta["n_audio_chunks"], pre.features.shape, f.tell())
""",
    )
    assert out.split(None, 2)[:2] == ["0", "1"]
    assert out.rstrip().endswith("0")


def test_feature_kwargs_follow_the_model_preprocessor_config(tmp_path):
    (tmp_path / "preprocessor_config.json").write_text(
        '{"feature_size": 128, "n_fft": 400, "unrelated": 1}'
    )
    out = _clean_python(
        """
import sys
from citypods import asr
print(asr.feature_kwargs_from_model_dir(sys.argv[1]), asr.feature_kwargs_from_model_dir("/nope"))
""",
        str(tmp_path),
    )
    assert out.strip() == "{'feature_size': 128, 'n_fft': 400} {}"


def test_precomputed_inputs_are_for_the_batched_path_only():
    out = _clean_python(
        """
import numpy as np
from citypods import asr

pre = asr.PrecomputedInputs({"n_samples": 1, "n_rows": 0, "n_mels": 80}, np.zeros((0, 80, 3001)))
try:
    asr.transcribe(pre, object(), "en", "int8", 5, None, 2, batch_size=0)
except ValueError as exc:
    print("refused", exc)
""",
    )
    assert out.startswith("refused")


@pytest.mark.skipif(
    not (os.environ.get("CITYPODS_PARITY_MODEL") and os.environ.get("CITYPODS_PARITY_AUDIO")),
    reason="needs a real Whisper model directory and a speech recording",
)
@pytest.mark.parametrize("language", ["en", None])
def test_precomputed_transcript_is_identical_to_the_unsplit_pipeline(language):
    out = _clean_python(
        """
import os, sys, tempfile
from faster_whisper import WhisperModel
from faster_whisper.audio import decode_audio
from citypods import asr

model_dir = os.environ["CITYPODS_PARITY_MODEL"]
audio_path = os.environ["CITYPODS_PARITY_AUDIO"]
language = sys.argv[1] or None
model = WhisperModel(model_dir, device="cpu", compute_type="int8", cpu_threads=4)
audio = decode_audio(audio_path)
want = asr.transcribe(audio, model, language, "int8", 5, None, 4, batch_size=4)
with tempfile.NamedTemporaryFile() as f:
    kwargs = asr.feature_kwargs_from_model_dir(model_dir)
    meta = asr.prepare_batched_inputs(audio, f, feature_kwargs=kwargs)
    f.flush()
    pre = asr.PrecomputedInputs.open(meta, f.name)
    got = asr.transcribe(pre, model, language, "int8", 5, None, 4, batch_size=4)
print(want.words == got.words, want.vtt == got.vtt)
""",
        language or "",
    )
    assert out.split() == ["True", "True"]
