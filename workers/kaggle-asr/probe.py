"""Kaggle canary probe (review/73 §8): no transcription, a few minutes of GPU.

Pushed by ``kaggle-canary.yml`` before any real run. It prints what the dispatcher must know about
Kaggle's image and then exits; the workflow reads the log with ``kaggle kernels logs``. Standard
library plus whatever Kaggle's image already has (it installs nothing).
"""

import glob
import json
import os
import platform
import subprocess
import sys
import urllib.request

INGEST_HEALTH = "__INGEST_HEALTH_URL__"


def run(*args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=120).stdout.strip()
    except Exception as exc:  # noqa: BLE001 - a probe reports, never raises
        return f"unavailable: {exc}"


def main() -> None:
    gpus = [line for line in run("nvidia-smi", "-L").splitlines() if line.startswith("GPU ")]
    report = {
        "gpu_count": len(gpus),
        "gpus": gpus,
        "driver": run("nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"),
        "cpu_count": os.cpu_count(),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "ram_kb": run("grep", "MemTotal", "/proc/meminfo"),
        "nvidia_libs": sorted(glob.glob("/usr/local/cuda*/lib64/libcudnn.so*"))[:5],
        "ffmpeg": run("ffmpeg", "-version").splitlines()[:1],
    }
    try:
        req = urllib.request.Request(
            INGEST_HEALTH, headers={"User-Agent": "citypods-kaggle-asr/1.0"}
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            report["ingest_health"] = resp.status
    except Exception as exc:  # noqa: BLE001
        report["ingest_health"] = f"unreachable: {exc}"
    try:
        import ctranslate2

        report["ctranslate2"] = ctranslate2.__version__
        report["ct2_cuda_devices"] = ctranslate2.get_cuda_device_count()
        supported = ctranslate2.get_supported_compute_types("cuda")
        report["ct2_int8_float16"] = "int8_float16" in supported
        report["ct2_int8"] = "int8" in supported
    except Exception as exc:  # noqa: BLE001
        report["ctranslate2"] = f"not usable: {exc}"
    print("CANARY_PROBE " + json.dumps(report, sort_keys=True), flush=True)


main()
