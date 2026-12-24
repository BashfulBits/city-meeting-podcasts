"""Gold-set A/B on Kaggle GPU T4 x2: compute type, batch size and ``max_new_tokens``.

Not part of the production pipeline. ``scripts/kaggle_gold_ab.py`` pushes this file as a private
script kernel with the gold audio attached as a private dataset, then pulls ``gold_results.json``.
Nothing here is secret: it carries no tokens, only public meeting audio clips (never the human
transcripts, which stay on the maintainer's machine).

Two phases run on both GPUs at once, like production:

* **quality**: every gold clip (a ~245 s context window, scored on a ~30 s window inside it) is
  decoded with the production batched call under each config. Words in the scored window are
  returned for ``score.py`` to compare with the human gold.
* **speed**: two ~1 h recordings (gold clips joined end to end, so a batch can fill the way it does
  on a real meeting) are decoded under each config of the full grid. VAD and mel features are
  prepared once per recording and replayed, so the timings are GPU-side decode time and nothing
  else varies between configs.

The standard library only until the repository has been cloned and installed.
"""

from __future__ import annotations

import base64
import glob
import hashlib
import json
import multiprocessing as mp
import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

MANIFEST_B64 = "__GOLD_MANIFEST_B64__"
REPO_URL = "https://github.com/BashfulBits/city-meeting-podcasts.git"
WORK_DIR = Path("/tmp/citypods-src")
MODEL_DIR = Path("/tmp/model")
OUT_DIR = Path("/kaggle/working/gold")
SAMPLE_RATE = 16_000
SPEED_RECORDING_SECONDS = 3500.0  # join clips until a recording is about an hour
DEFAULT_MAX_TOKENS = 448  # faster-whisper's default decode length, for naming only


# ── pure helpers (tested without a GPU) ──────────────────────────────────────────────────────


def config_name(cfg: dict) -> str:
    """``int8_b8_mnt448``: compute type, batch size and the token cap (448 when unset)."""
    cap = cfg.get("max_new_tokens") or DEFAULT_MAX_TOKENS
    name = f"{cfg['compute_type']}_b{cfg['batch_size']}_mnt{cap}"
    if cfg.get("beam_size", 5) != 5:
        name += f"_beam{cfg['beam_size']}"
    if cfg.get("flash_attention"):
        name += "_flash"
    if cfg.get("stage"):
        name += f"_stage{cfg['stage']}"
    return name


def build_jobs(spec: dict) -> list[dict]:
    """Every (phase, config) as a job; the speed grid is the full product of its axes, plus one
    repeat of the baseline to show how much two identical runs differ. A spec with an explicit
    ``jobs`` list (each ``{"phase", "compute_type", "batch_size", ...}``) uses it as given."""
    if "jobs" in spec:
        prefix = {"quality": "q", "speed": "s"}
        jobs = []
        for n, j in enumerate(spec["jobs"]):
            name = f"{prefix[j['phase']]}_{config_name(j)}" + ("_repeat" if j.get("repeat") else "")
            if "lane" in j:  # the same config runs several times in a pinned A/B: keep ids unique
                name += f"_g{j['lane']}n{n}"
            jobs.append({"id": name, **j})
        return jobs
    jobs: list[dict] = []
    for cfg in spec["quality"]:
        jobs.append({"id": f"q_{config_name(cfg)}", "phase": "quality", **cfg})
    grid = spec["speed"]
    for ctype in grid["compute_types"]:
        for batch in grid["batch_sizes"]:
            for cap in grid["max_new_tokens"]:
                cfg = {"compute_type": ctype, "batch_size": batch, "max_new_tokens": cap}
                jobs.append({"id": f"s_{config_name(cfg)}", "phase": "speed", **cfg})
    base = dict(spec["baseline"])
    jobs.append({"id": f"s_{config_name(base)}_repeat", "phase": "speed", "repeat": True, **base})
    return jobs


def job_cost(job: dict) -> float:
    """Relative cost for balancing: a quality job decodes ~8 audio-hours, a speed job ~2."""
    return 8.0 if job["phase"] == "quality" else 2.0


def assign_jobs(jobs: list[dict], gpus: int, seed: int = 7) -> list[list[dict]]:
    """Split jobs over the GPUs with roughly equal total cost. Order within a GPU is shuffled
    (seeded) so a config's place in the run cannot explain a speed difference; the baseline repeat
    goes last on a different GPU from its twin, so drift over the run shows up between them."""
    lanes: list[list[dict]] = [[] for _ in range(gpus)]
    load = [0.0] * gpus
    # A job with a "lane" is pinned there and keeps its listed order (a controlled A/B: each
    # config on both GPUs and in both positions, so neither the GPU nor the slot explains a gap).
    pinned = [j for j in jobs if "lane" in j]
    jobs = [j for j in jobs if "lane" not in j]
    repeats = [j for j in jobs if j.get("repeat")]
    for job in sorted((j for j in jobs if not j.get("repeat")), key=job_cost, reverse=True):
        lane = min(range(gpus), key=lambda g: load[g])
        lanes[lane].append(job)
        load[lane] += job_cost(job)
    rng = random.Random(seed)
    for lane in lanes:
        rng.shuffle(lane)
    for job in repeats:
        twin_id = job["id"].removesuffix("_repeat")
        twin_lane = next((g for g in range(gpus) if any(j["id"] == twin_id for j in lanes[g])), 0)
        lanes[(twin_lane + 1) % gpus].append(job)
    for job in pinned:
        lanes[int(job["lane"]) % gpus].append(job)
    return lanes


def window_text(words: list[dict], rel_window: list[float]) -> str:
    """The decoded words whose midpoint lies inside the scored window, as ``score.py`` expects."""
    start, end = rel_window
    return " ".join(w["w"].strip() for w in words if start <= (w["s"] + w["e"]) / 2 < end)


def plan_recordings(clip_seconds: list[float], target: float = SPEED_RECORDING_SECONDS, n: int = 2):
    """Consecutive clip indexes for each of *n* speed recordings of about *target* seconds."""
    recordings: list[list[int]] = []
    current: list[int] = []
    total = 0.0
    for i, seconds in enumerate(clip_seconds):
        current.append(i)
        total += seconds
        if total >= target:
            recordings.append(current)
            current, total = [], 0.0
            if len(recordings) == n:
                break
    if current and len(recordings) < n:
        recordings.append(current)
    return recordings


# ── bootstrap (kept in step with run.py's) ───────────────────────────────────────────────────


def sh(*args: str, cwd: Path | None = None) -> None:
    subprocess.run(list(args), check=True, cwd=cwd)  # noqa: S603 - fixed argv


def assert_two_gpus() -> int:
    out = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, check=True).stdout
    count = sum(1 for line in out.splitlines() if line.startswith("GPU "))
    if count < 2:
        raise SystemExit(f"expected 2 GPUs, found {count}:\n{out}")
    return count


def nvidia_lib_dirs() -> list[str]:
    import site

    roots = list(site.getsitepackages()) + glob.glob(
        str(Path(sys.prefix) / "lib" / "python3*" / "*-packages")
    )
    found: set[str] = set()
    for root in roots:
        found.update(glob.glob(str(Path(root) / "nvidia" / "*" / "lib")))
    return sorted(found)


def bootstrap(spec: dict) -> None:
    import shutil

    shutil.rmtree(WORK_DIR, ignore_errors=True)
    WORK_DIR.mkdir(parents=True)
    sh("git", "init", "-q", cwd=WORK_DIR)
    sh("git", "fetch", "--depth", "1", REPO_URL, spec["sha"], cwd=WORK_DIR)
    sh("git", "checkout", "-q", "FETCH_HEAD", cwd=WORK_DIR)
    sh(
        sys.executable,
        "-m",
        "pip",
        "install",
        "-q",
        "-c",
        "constraints/asr.txt",
        ".[storage,asr-transcribe]",
        "nvidia-cublas-cu12",
        "nvidia-cudnn-cu12",
        cwd=WORK_DIR,
    )
    sys.path.insert(0, str(WORK_DIR))
    from huggingface_hub import snapshot_download

    snapshot_download(
        spec["model"]["repo"], revision=spec["model"]["revision"], local_dir=MODEL_DIR
    )
    os.environ["ASR_MODEL_PATH"] = str(MODEL_DIR)
    libs = nvidia_lib_dirs()
    existing = os.environ.get("LD_LIBRARY_PATH", "")
    os.environ["LD_LIBRARY_PATH"] = ":".join(p for p in [*libs, existing] if p)
    print(f"[gold-ab] bootstrap nvidia_libs={len(libs)}", flush=True)


# ── per-GPU worker ───────────────────────────────────────────────────────────────────────────


class MemoryPeak:
    """Polls ``nvidia-smi`` for one GPU's used memory while a job runs."""

    def __init__(self, gpu: int, device: str) -> None:
        self.gpu, self.device, self.peak = gpu, device, 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._poll, daemon=True)

    def __enter__(self) -> MemoryPeak:
        if self.device == "cuda":
            self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()

    def _poll(self) -> None:
        while not self._stop.wait(0.5):
            try:
                out = subprocess.run(  # noqa: S603 - fixed argv
                    [
                        "nvidia-smi",
                        "-i",
                        str(self.gpu),
                        "--query-gpu=memory.used",
                        "--format=csv,noheader,nounits",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=5,
                ).stdout
                self.peak = max(self.peak, float(out.strip().splitlines()[0]))
            except (OSError, subprocess.SubprocessError, ValueError, IndexError):
                return


def load_clips(spec: dict):
    """The gold index and decoded 16 kHz audio for each clip (cached per worker process)."""
    from faster_whisper.audio import decode_audio

    root = Path(spec["dataset_dir"])
    index = json.loads((root / "gold_index.json").read_text())
    if spec.get("only"):
        index = [row for row in index if row["sid"] in set(spec["only"])]
    return [
        (row, decode_audio(str(root / row["file"]), sampling_rate=SAMPLE_RATE)) for row in index
    ]


def worker(gpu: int, spec: dict, jobs: list[dict], out_dir: str) -> None:
    device = spec.get("device", "cuda")
    if device == "cuda":
        os.environ["CUDA_VISIBLE_DEVICES"] = str(gpu)
    sys.path.insert(0, str(WORK_DIR))
    import numpy as np

    from citypods import asr

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    models: dict[str, object] = {}

    def model_for(ctype: str, flash: bool = False):
        key = (ctype, flash)
        if key not in models:
            if flash:  # not reachable through load_model; faster-whisper passes it on to CT2
                from faster_whisper import WhisperModel

                models[key] = WhisperModel(
                    os.environ["ASR_MODEL_PATH"],
                    device=device,
                    compute_type=ctype,
                    cpu_threads=2,
                    flash_attention=True,  # faster-whisper forwards extra kwargs to CTranslate2
                )
            else:
                models[key] = asr.load_model(spec["model"]["repo"], ctype, 2, device=device)
        return models[key]

    clips = load_clips(spec)
    print(f"[gold-ab] gpu{gpu}: {len(clips)} clips, {len(jobs)} jobs", flush=True)
    feature_kwargs = asr.feature_kwargs_from_model_dir(os.environ.get("ASR_MODEL_PATH", ""))
    recordings: list[tuple[int, np.ndarray, object]] = []  # (seconds, audio, PrecomputedInputs)

    def speed_inputs():
        if recordings:
            return recordings
        import tempfile

        for n, indexes in enumerate(plan_recordings([len(a) / SAMPLE_RATE for _r, a in clips])):
            audio = np.concatenate([clips[i][1] for i in indexes])
            handle = tempfile.NamedTemporaryFile(dir=spec.get("scratch", "/dev/shm"), delete=False)  # noqa: SIM115
            with handle:
                meta = asr.prepare_batched_inputs(audio, handle, feature_kwargs=feature_kwargs)
            recordings.append((len(audio) / SAMPLE_RATE, audio, (meta, handle.name)))
            print(
                f"[gold-ab] gpu{gpu}: speed recording {n}: {len(audio) / SAMPLE_RATE:.0f}s, "
                f"{meta['n_rows']} chunks",
                flush=True,
            )
        return recordings

    def decode(audio, job, timings=None):
        started = time.perf_counter()
        art = asr.transcribe(
            audio,
            model_for(job["compute_type"], bool(job.get("flash_attention"))),
            "en",
            job["compute_type"],
            int(job.get("beam_size", 5)),
            None,
            2,
            batch_size=job["batch_size"],
            max_new_tokens=job.get("max_new_tokens"),
            timings=timings,
        )
        return art, time.perf_counter() - started

    for job in jobs:
        began = time.time()
        result: dict = {"job": job, "gpu": gpu}
        try:
            with MemoryPeak(gpu, device) as mem:
                if job["phase"] == "quality":
                    rows = {}
                    for row, audio in clips:
                        art, seconds = decode(audio, job)
                        words = [
                            w for s in json.loads(art.words)["segments"] for w in s.get("words", [])
                        ]
                        rows[row["sid"]] = {
                            "text": window_text(words, row["rel_window"]),
                            "seconds": round(seconds, 2),
                            "audio_seconds": round(len(audio) / SAMPLE_RATE, 1),
                            "words": len(words),
                            "words_sha1": hashlib.sha1(art.words).hexdigest(),
                            "hotwords": None,
                            "initial_prompt": None,
                        }
                    result["samples"] = rows
                else:
                    runs = []
                    for seconds, audio, (meta, path) in speed_inputs():
                        decode(audio[: 60 * SAMPLE_RATE], job)  # warm the kernels for this shape
                        tm: dict = {}
                        pre = asr.PrecomputedInputs.open(meta, path)
                        art, took = decode(pre, job, tm)
                        words = [
                            w for s in json.loads(art.words)["segments"] for w in s.get("words", [])
                        ]
                        runs.append(
                            {
                                "audio_seconds": round(seconds, 1),
                                "seconds": round(took, 2),
                                "realtime_x": round(seconds / took, 1),
                                "generate_s": round(tm.get("generate_s", 0.0), 2),
                                "setup_s": round(tm.get("setup_s", 0.0), 2),
                                "words": len(words),
                                "words_sha1": hashlib.sha1(art.words).hexdigest(),
                            }
                        )
                    result["runs"] = runs
            result["gpu_mem_peak_mib"] = mem.peak
        except Exception as exc:  # noqa: BLE001 - an OOM must not end the whole experiment
            result["error"] = f"{type(exc).__name__}: {exc}"[:400]
        result["wall_s"] = round(time.time() - began, 1)
        (out / f"{job['id']}.json").write_text(json.dumps(result))
        status = result.get("error") or "ok"
        print(f"[gold-ab] gpu{gpu} {job['id']} {result['wall_s']}s {status}", flush=True)


def main() -> int:
    spec = json.loads(base64.b64decode(MANIFEST_B64))
    gpus = assert_two_gpus()
    bootstrap(spec)
    candidates = glob.glob("/kaggle/input/**/gold_index.json", recursive=True)
    if not candidates:
        raise SystemExit("gold_index.json not found under /kaggle/input")
    spec["dataset_dir"] = str(Path(candidates[0]).parent)
    jobs = build_jobs(spec)
    ctx = mp.get_context("spawn")
    for stage in sorted({int(job.get("stage", 0)) for job in jobs}):
        pip = (spec.get("stage_pip") or {}).get(str(stage))
        staged = [job for job in jobs if int(job.get("stage", 0)) == stage]
        if pip:  # a later stage runs against a different library version, in fresh processes
            try:
                sh(sys.executable, "-m", "pip", "install", "-q", *pip)
                print(f"[gold-ab] stage {stage}: pip install {pip}", flush=True)
            except subprocess.CalledProcessError as exc:
                # Keep what earlier stages measured; record why this one did not run.
                for job in staged:
                    OUT_DIR.mkdir(parents=True, exist_ok=True)
                    (OUT_DIR / f"{job['id']}.json").write_text(
                        json.dumps({"job": job, "error": f"pip install {pip} failed: {exc}"[:300]})
                    )
                continue
        lanes = assign_jobs(staged, gpus)
        print(f"[gold-ab] stage {stage}: {len(staged)} jobs: {[len(x) for x in lanes]}", flush=True)
        procs = [
            ctx.Process(target=worker, args=(g, spec, lanes[g], str(OUT_DIR))) for g in range(gpus)
        ]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join()
    merged = {}
    for path in sorted(OUT_DIR.glob("*.json")):
        merged[path.stem] = json.loads(path.read_text())
    Path("/kaggle/working/gold_results.json").write_text(json.dumps(merged))
    print(f"GOLD_AB_DONE jobs={len(merged)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
