"""Run the gold-set A/B (compute type, batch size, ``max_new_tokens``) on a Kaggle GPU T4 x2.

    python scripts/kaggle_gold_ab.py stage            # build the dataset folder (audio only)
    python scripts/kaggle_gold_ab.py push             # upload it, push the kernel
    python scripts/kaggle_gold_ab.py wait             # poll until the kernel finishes
    python scripts/kaggle_gold_ab.py fetch            # download gold_results.json
    python scripts/kaggle_gold_ab.py score            # write results/t4_* and run score.py
    python scripts/kaggle_gold_ab.py smoke MODEL_DIR  # CPU dry run of the worker on 2 clips

Sends public meeting audio only: ``context.wav`` re-encoded losslessly as FLAC, plus each clip's
scored window offsets. The human transcripts (``gold.json``) and agendas never leave this machine.
Needs ``KAGGLE_API_TOKEN`` (run it under ``citypods-env``). The gold set lives outside the repo,
at ``$ASR_GOLD_ROOT`` (default ``~/.cache/citypods/asr-gold``).
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ROOT = Path(os.environ.get("ASR_GOLD_ROOT") or Path.home() / ".cache/citypods/asr-gold")
WORK = Path(os.environ.get("GOLD_AB_WORK") or "/tmp/kaggle-gold-ab")
SCRIPT = REPO / "workers" / "kaggle-asr" / "gold_ab.py"
DATASET_SLUG = "citypods-asr-gold-audio"
KERNEL_SLUG = "citypods-asr-gold"

# The matrix. Quality: the three compute types at the production batch size, then the batch-size
# and token-cap variants at the production compute type (int8). Speed: the full grid.
BASELINE = {"compute_type": "int8", "batch_size": 8, "max_new_tokens": None}
QUALITY = [
    BASELINE,
    {"compute_type": "float16", "batch_size": 8, "max_new_tokens": None},
    {"compute_type": "int8_float16", "batch_size": 8, "max_new_tokens": None},
    {"compute_type": "int8", "batch_size": 8, "max_new_tokens": 256},
    {"compute_type": "int8", "batch_size": 4, "max_new_tokens": None},
    {"compute_type": "int8", "batch_size": 16, "max_new_tokens": None},
]
SPEED = {
    "compute_types": ["int8", "float16", "int8_float16"],
    "batch_sizes": [4, 8, 16],
    "max_new_tokens": [None, 256],
}


# The beam / flash-attention / CTranslate2-version suite: the remaining decode candidates. Beam 5
# is production. Stage 1 reruns the baseline and greedy after upgrading CTranslate2 in place.
CT2_NEXT = "ctranslate2==4.9.4"


def beam_suite() -> dict:
    def job(phase, **kw):
        return {
            "phase": phase,
            "compute_type": "int8",
            "batch_size": 8,
            "max_new_tokens": None,
            **kw,
        }

    jobs = [job("speed", beam_size=b) for b in (5, 1, 2, 3)]
    jobs += [job("speed", beam_size=5, flash_attention=True)]
    jobs += [job("speed", beam_size=5, repeat=True)]
    jobs += [job("quality", beam_size=b) for b in (1, 3)]
    jobs += [job("speed", beam_size=b, stage=1) for b in (5, 1)]
    return {"jobs": jobs, "stage_pip": {"1": [CT2_NEXT]}}


def beam_speed_suite() -> dict:
    """Speed only, so nothing competes for the vCPUs: beam 5 and beam 1, each twice, on both GPUs
    in both positions, on CTranslate2 4.8.1 and then 4.9.4."""

    def job(beam, lane, stage):
        return {
            "phase": "speed",
            "compute_type": "int8",
            "batch_size": 8,
            "max_new_tokens": None,
            "beam_size": beam,
            "lane": lane,
            "stage": stage,
        }

    jobs = []
    for stage in (0, 1):
        for beam in (5, 1, 5, 1):  # GPU 0 starts on beam 5, GPU 1 on beam 1
            jobs.append(job(beam, 0, stage))
        for beam in (1, 5, 1, 5):
            jobs.append(job(beam, 1, stage))
    return {"jobs": jobs, "stage_pip": {"1": [CT2_NEXT]}}


def flash_suite() -> dict:
    """Does CTranslate2's flash attention run on a T4, and does it help? It only accepts fp16 or
    bf16, so it runs under int8_float16 and float16; the baseline is int8_float16 without it
    (the same computation as production's int8). Each config on both GPUs and in different slots.
    If the GPU is unsupported the error is recorded."""

    def job(ctype, flash, lane):
        return {
            "phase": "speed",
            "compute_type": ctype,
            "batch_size": 8,
            "max_new_tokens": None,
            "beam_size": 5,
            "flash_attention": flash,
            "lane": lane,
        }

    base, f16s, flash16 = ("int8_float16", False), ("int8_float16", True), ("float16", True)
    return {
        "jobs": [job(*c, 0) for c in (base, f16s, flash16)]
        + [job(*c, 1) for c in (flash16, base, f16s)]
    }


def _kernel_module():
    spec = importlib.util.spec_from_file_location("gold_ab_kernel", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def english_samples(only: set[str] | None = None) -> list[Path]:
    dirs = sorted(p.parent for p in (ROOT / "samples").glob("*/meta.json"))
    return [d for d in dirs if not only or d.name in only]


def stage(out: Path, only: set[str] | None = None) -> Path:
    """Audio and window offsets only, as FLAC (lossless: the decoded samples are identical)."""
    out.mkdir(parents=True, exist_ok=True)
    index = []
    for sample in english_samples(only):
        meta = json.loads((sample / "meta.json").read_text())
        target = out / f"{sample.name}.flac"
        if not target.exists():
            subprocess.run(  # noqa: S603 - fixed argv
                [
                    "ffmpeg",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(sample / "context.wav"),
                    "-c:a",
                    "flac",
                    str(target),
                ],
                check=True,
            )
        index.append({"sid": sample.name, "file": target.name, "rel_window": meta["rel_window"]})
    (out / "gold_index.json").write_text(json.dumps(index))
    owner = (os.environ.get("KAGGLE_KERNEL_ID") or "owner/x").split("/")[0]
    (out / "dataset-metadata.json").write_text(
        json.dumps(
            {
                "title": "citypods asr gold audio",
                "id": f"{owner}/{DATASET_SLUG}",
                "licenses": [{"name": "unknown"}],
            }
        )
    )
    size = sum(p.stat().st_size for p in out.glob("*.flac")) / 1e6
    print(f"staged {len(index)} clips, {size:.0f} MB, in {out}")
    return out


def spec(sha: str, suite: str = "grid") -> dict:
    sys.path.insert(0, str(REPO))
    from citypods.asr import HF_PREFERRED, HF_PREFERRED_REVISION

    base = {
        "sha": sha,
        "model": {"repo": HF_PREFERRED, "revision": HF_PREFERRED_REVISION},
        "quality": QUALITY,
        "speed": SPEED,
        "baseline": BASELINE,
    }
    extra = {"beam": beam_suite, "beamspeed": beam_speed_suite, "flash": flash_suite}.get(suite)
    return {**base, **extra()} if extra else base


def kaggle(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["kaggle", *args], capture_output=True, text=True, check=False)  # noqa: S603


def push(
    dataset_dir: Path,
    sha: str,
    timeout_hours: float = 4.0,
    suite: str = "grid",
    reuse_dataset: bool = False,
) -> str:
    owner = os.environ["KAGGLE_KERNEL_ID"].split("/")[0]
    dataset_ref = f"{owner}/{DATASET_SLUG}"
    exists = kaggle("datasets", "status", dataset_ref)
    if reuse_dataset and exists.returncode == 0 and "ready" in exists.stdout.lower():
        done = exists  # the audio is already there; do not upload it again
    elif exists.returncode == 0 and "ready" in exists.stdout.lower():
        done = kaggle(
            "datasets", "version", "-p", str(dataset_dir), "-m", "gold audio", "--dir-mode", "skip"
        )
    else:
        done = kaggle("datasets", "create", "-p", str(dataset_dir), "--dir-mode", "skip")
    print((done.stdout + done.stderr).strip()[-400:])
    if done.returncode != 0:
        raise SystemExit("dataset upload failed")
    for _ in range(60):  # wait until the dataset is usable
        status = kaggle("datasets", "status", dataset_ref)
        if "ready" in status.stdout.lower():
            break
        time.sleep(10)

    sys.path.insert(0, str(REPO))
    from citypods.compute import kaggle as kg

    source = SCRIPT.read_text()
    encoded = base64.b64encode(json.dumps(spec(sha, suite), sort_keys=True).encode()).decode()
    if "__GOLD_MANIFEST_B64__" not in source:
        raise SystemExit("placeholder missing from gold_ab.py")
    source = source.replace("__GOLD_MANIFEST_B64__", encoded, 1)
    kernel_ref = f"{owner}/{KERNEL_SLUG}"
    folder = WORK / "kernel"
    kg.write_kernel_dir(
        folder,
        kernel_id=kernel_ref,
        title=KERNEL_SLUG,
        script_source=source,
        code_file="gold_ab.py",
    )
    meta_path = folder / "kernel-metadata.json"
    meta = json.loads(meta_path.read_text())
    meta["dataset_sources"] = [dataset_ref]
    meta_path.write_text(json.dumps(meta, indent=2) + "\n")
    print(kg.KaggleCli().push(folder, timeout_seconds=int(timeout_hours * 3600)).strip()[-300:])
    (WORK / "kernel_ref.txt").write_text(kernel_ref)
    return kernel_ref


def wait(poll_s: int = 60) -> str:
    sys.path.insert(0, str(REPO))
    from citypods.compute import kaggle as kg

    ref = (WORK / "kernel_ref.txt").read_text().strip()
    cli = kg.KaggleCli()
    while True:
        state = cli.status(ref)
        print(time.strftime("%H:%M:%S"), state, flush=True)
        if state in ("complete", "error", "cancelled"):
            return state
        time.sleep(poll_s)


def fetch() -> Path:
    sys.path.insert(0, str(REPO))
    from citypods.compute import kaggle as kg

    ref = (WORK / "kernel_ref.txt").read_text().strip()
    out = WORK / "output"
    out.mkdir(parents=True, exist_ok=True)
    kg.KaggleCli().output(ref, out)
    print("fetched", [p.name for p in out.iterdir()])
    return out / "gold_results.json"


def score(results_path: Path) -> None:
    merged = json.loads(results_path.read_text())
    written = []
    for job_id, result in sorted(merged.items()):
        if not job_id.startswith("q_") or "samples" not in result:
            continue
        name = "t4_" + job_id[2:]
        folder = ROOT / "results" / name
        folder.mkdir(parents=True, exist_ok=True)
        for sid, row in result["samples"].items():
            (folder / f"{sid}.json").write_text(json.dumps(row))
        written.append(name)
    print("wrote", written)
    if written:
        baseline = "t4_" + "int8_b8_mnt448"
        subprocess.run(  # noqa: S603 - fixed argv
            [
                sys.executable,
                str(ROOT / "tools" / "score.py"),
                "--baseline",
                baseline,
                "--configs",
                ",".join(written),
            ],
            check=False,
            env={**os.environ, "PYTHONPATH": str(REPO)},
        )


def smoke(model_dir: str) -> None:
    """The worker end to end on the CPU with a small model: catches plumbing bugs for free."""
    kernel = _kernel_module()
    data = stage(WORK / "smoke-data", only={p.name for p in english_samples()[:2]})
    os.environ["ASR_MODEL_PATH"] = model_dir
    kernel.WORK_DIR = REPO
    smoke_spec = {
        "device": "cpu",
        "scratch": str(WORK),
        "dataset_dir": str(data),
        "only": None,
        "model": {"repo": "unused", "revision": "unused"},
        "quality": [BASELINE, {**BASELINE, "max_new_tokens": 256}],
        "speed": {"compute_types": ["int8"], "batch_sizes": [4], "max_new_tokens": [None]},
        "baseline": BASELINE,
    }
    jobs = kernel.build_jobs(smoke_spec)
    out = WORK / "smoke-out"
    kernel.worker(0, smoke_spec, jobs, str(out))
    print(
        {
            p.stem: ("error" in json.loads(p.read_text()) and json.loads(p.read_text())["error"])
            or "ok"
            for p in sorted(out.glob("*.json"))
        }
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stage")
    p = sub.add_parser("push")
    p.add_argument("--sha", default=None)
    p.add_argument("--suite", choices=("grid", "beam", "beamspeed", "flash"), default="grid")
    p.add_argument("--reuse-dataset", action="store_true")
    sub.add_parser("wait")
    sub.add_parser("fetch")
    sub.add_parser("score")
    s = sub.add_parser("smoke")
    s.add_argument("model_dir")
    args = ap.parse_args()
    if args.cmd == "stage":
        stage(WORK / "dataset")
    elif args.cmd == "push":
        sha = (
            args.sha
            or subprocess.run(  # noqa: S603
                ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True, cwd=REPO
            ).stdout.strip()
        )
        push(WORK / "dataset", sha, suite=args.suite, reuse_dataset=args.reuse_dataset)
    elif args.cmd == "wait":
        return 0 if wait() == "complete" else 1
    elif args.cmd == "fetch":
        fetch()
    elif args.cmd == "score":
        score(WORK / "output" / "gold_results.json")
    elif args.cmd == "smoke":
        smoke(args.model_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
