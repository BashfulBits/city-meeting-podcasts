"""Citypods ASR kernel for Kaggle GPU T4 x2 (review/73 §4.4).

Runs inside a private Kaggle script kernel. The dispatcher embeds the run manifest (and a run-scoped
ingest token) below as base64; there are no other secrets. Per item the kernel downloads public
hosted audio, decodes it with the production recipe (``citypods.asr.transcribe``, batched) on one of
the two GPUs, and sends the result to the ``kaggle-ingest`` Worker the moment it finishes. A local
spool plus a single ``/kaggle/working/spool.tar`` fallback means a Worker outage cannot lose a
finished transcript.

Nothing from ``citypods`` is imported until the repository has been cloned at the manifest's commit,
so this file needs only the standard library to start.
"""

from __future__ import annotations

import base64
import collections
import errno
import glob
import hashlib
import importlib
import json
import multiprocessing as mp
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, NamedTuple

MANIFEST_B64 = "__CITYPODS_MANIFEST_B64__"
REPO_URL = "https://github.com/BashfulBits/city-meeting-podcasts.git"
SPOOL_DIR = Path("/tmp/spool")
AUDIO_DIR = Path("/tmp/audio")
WORK_DIR = Path("/tmp/citypods-src")
MODEL_DIR = Path("/tmp/model")
OUTPUT_TAR = Path("/kaggle/working/spool.tar")
KINDS = ("words", "vtt", "receipt")
EXT = {"words": "words.json", "vtt": "vtt", "receipt": "receipt.json"}
USER_AGENT = "citypods-kaggle-asr/1.0"
RUN_UID = "_run"
# Seconds between PUT attempts: ~18 minutes of patience per object before it is left in the spool.
RETRY_DELAYS = (5, 15, 45, 120, 300, 600)
STOP_MARGIN_SECONDS = 1800.0
MAX_AUDIO_BYTES = 6 * 1024**3
GIB = 1024**3
# Only a manifest without a per-item beam falls back to this; it must match the recipe hash.
DEFAULT_BEAM_SIZE = 1
SAMPLE_RATE = 16_000
FLOAT32_BYTES = 4
# Decoded audio is held in RAM (tmpfs) between the CPU threads that make it and the GPU process that
# consumes it. ``manifest["asr"]["prefetch"]`` overrides any of these.
DEFAULT_PREFETCH = {
    "download_threads": 4,  # network-bound, so more than the GPU count
    "decode_threads": 3,  # CPU-bound; the 4 vCPUs also feed the two GPU processes
    # Ceiling on the audio-derived data held in RAM at once (queued + being prepared + on a GPU).
    # The kernel lowers it to 90% of free tmpfs and half of available RAM; it cannot go higher.
    "max_decoded_gib": 16.0,
    # A downloaded file larger than this leaves the heap, but for tmpfs (RAM), never the disk.
    "compressed_spool_mib": 256,
    # Run VAD and mel features in the prefetch threads too, so the GPU worker starts generating at
    # once (25-item canary: GPU seconds per audio-hour -14%, output byte-identical).
    "precompute": True,
}
# What one recording holds while it is being prepared: the decoded waveform (1x), the speech chunks
# VAD collects (about 1x, private memory) and the features (about 0.8x). Afterwards only the
# features stay (about 0.8x, and the waveform is deleted).
PREPARE_FACTOR = 2.8
SHM_ROOT = Path("/dev/shm")
SHM_DIR = SHM_ROOT / "citypods-audio"
SHM_MIN_FREE = 512 * 1024**2
MODEL_LOAD_TIMEOUT_S = 900.0
MAX_WORKER_STARTS = 3
SUMMARY_ITEMS_MAX_BYTES = 32 * 1024  # the ingest Worker refuses receipts over 64 KiB
CUDA_OOM = re.compile(
    r"out of memory|cuda error: out of memory|cublas_status_alloc_failed|failed to allocate",
    re.IGNORECASE,
)
DECODE_ERROR = re.compile(
    r"Invalid data found|moov atom|could not find codec|Error opening input|"
    r"InvalidDataError|av\.error|No such file or directory: .*\.m4a",
    re.IGNORECASE,
)


class Permanent(RuntimeError):
    """The Worker refused the upload in a way a retry cannot fix."""


# ── manifest ─────────────────────────────────────────────────────────────────────────────────


def load_manifest(encoded: str | None = None) -> dict:
    raw = MANIFEST_B64 if encoded is None else encoded
    return json.loads(base64.b64decode(raw))


def audio_url_allowed(url: str, origins: list[str]) -> bool:
    """The kernel fetches only URLs under the manifest's own audio origins (no redirects)."""
    return any(url.startswith(origin.rstrip("/") + "/") for origin in origins)


def stop_time(manifest: dict, started: float, now_epoch: float | None = None) -> float:
    """Epoch seconds after which no new item is started: the kernel-relative wall budget minus a
    margin, and never later than the manifest's absolute soft deadline."""
    from datetime import datetime

    relative = started + float(manifest["wall_budget_s"]) - STOP_MARGIN_SECONDS
    absolute = datetime.fromisoformat(manifest["stop_new_items_at"]).timestamp()
    return min(relative, absolute)


def item_timeout_seconds(duration_s: float) -> float:
    """Generous per-item ceiling: ~10x the expected per-GPU time (0.034 s per audio second, the
    aggregate 0.017 seed doubled for one card), never under 15 minutes."""
    return max(900.0, duration_s * 0.034 * 10)


def classify_failure(text: str) -> str:
    if CUDA_OOM.search(text):
        return "oom"
    if DECODE_ERROR.search(text):
        return "decode-error"
    return "unknown"


# ── ingest client ────────────────────────────────────────────────────────────────────────────


class Ingest:
    def __init__(self, base_url: str, token: str, *, sleep=time.sleep, opener=None) -> None:
        self.base = base_url.rstrip("/")
        self.token = token
        self._sleep = sleep
        self._open = opener or urllib.request.urlopen

    def health(self) -> bool:
        request = urllib.request.Request(
            f"{self.base}/v1/health",
            headers={"User-Agent": USER_AGENT},
        )
        try:
            with self._open(request, timeout=20) as resp:
                return resp.status == 200
        except (urllib.error.URLError, OSError):
            return False

    def put(self, run_id: str, uid: str, kind: str, data: bytes) -> str:
        """PUT one object, retrying transient failures. Returns ``created`` or ``duplicate``."""
        digest = hashlib.sha256(data).hexdigest()
        url = f"{self.base}/v1/runs/{run_id}/{urllib.parse.quote(uid, safe='')}/{kind}"
        last = "no attempt"
        for attempt in range(len(RETRY_DELAYS) + 1):
            request = urllib.request.Request(url, data=data, method="PUT")
            request.add_header("User-Agent", USER_AGENT)
            request.add_header("Authorization", f"Bearer {self.token}")
            request.add_header("X-Content-SHA256", digest)
            request.add_header("Content-Length", str(len(data)))
            try:
                with self._open(request, timeout=120) as resp:
                    body = json.loads(resp.read() or b"{}")
                    return "duplicate" if body.get("duplicate") else "created"
            except urllib.error.HTTPError as exc:
                last = f"HTTP {exc.code}"
                if exc.code not in (408, 425, 429) and exc.code < 500:
                    raise Permanent(f"{kind} {uid}: HTTP {exc.code}") from exc
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last = f"{type(exc).__name__}: {exc}"
            if attempt < len(RETRY_DELAYS):
                self._sleep(RETRY_DELAYS[attempt] * (0.75 + random.random() / 2))
        raise RuntimeError(f"{kind} {uid}: gave up after retries ({last})")


# ── spool: nothing finished is ever only in memory ───────────────────────────────────────────


def spool_write(uid: str, kind: str, data: bytes, root: Path | None = None) -> Path:
    root = root or SPOOL_DIR
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{uid}.{EXT[kind]}"
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)
    return path


def spool_send(ingest: Ingest, run_id: str, uid: str, root: Path | None = None) -> bool:
    """Send one item's files in order (words, vtt, receipt: the receipt last, so it implies the
    rest). Files are removed only after the whole item is accepted."""
    root = root or SPOOL_DIR
    paths = {k: root / f"{uid}.{EXT[k]}" for k in KINDS}
    try:
        for kind in KINDS:
            if paths[kind].exists():
                ingest.put(run_id, uid, kind, paths[kind].read_bytes())
    except (Permanent, RuntimeError) as exc:
        print(f"[kaggle-kernel] unsent {uid}: {exc}", flush=True)
        return False
    for path in paths.values():
        path.unlink(missing_ok=True)
    return True


def spool_pack(root: Path | None = None, out: Path | None = None) -> list[str]:
    """Pack whatever is still unsent into ONE file (the output file-count cap is irrelevant) and
    return the uids inside. Skips ``.part`` files."""
    root, out = root or SPOOL_DIR, out or OUTPUT_TAR
    files = sorted(p for p in root.glob("*") if p.is_file() and not p.name.endswith(".part"))
    if not files:
        return []
    out.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out, "w") as tar:
        for path in files:
            tar.add(path, arcname=path.name)
    suffixes = tuple(f".{ext}" for ext in EXT.values())
    return sorted({p.name[: -len(s)] for p in files for s in suffixes if p.name.endswith(s)})


# ── receipts ─────────────────────────────────────────────────────────────────────────────────


def build_receipt(manifest, item, versions, *, status, gpu, wall_s, words=b"", vtt=b"", reason=""):
    receipt = {
        "run_id": manifest["run_id"],
        "uid": item["uid"],
        "status": status,
        "audio_s": item.get("duration_s", 0),
        "wall_s": round(wall_s, 1),
        "gpu": gpu,
        "versions": {**versions, "citypods_sha": manifest["sha"]},
        "model_rev": manifest["model"]["revision"],
        "compute_type": item.get("compute_type", ""),
    }
    if status == "ok":
        receipt.update(
            sha256_words=hashlib.sha256(words).hexdigest(),
            sha256_vtt=hashlib.sha256(vtt).hexdigest(),
            bytes_words=len(words),
            bytes_vtt=len(vtt),
        )
    else:
        receipt["reason"] = reason
    return receipt


# ── bootstrap ────────────────────────────────────────────────────────────────────────────────


def sh(*args: str, cwd: Path | None = None, env: dict | None = None) -> None:
    subprocess.run(list(args), check=True, cwd=cwd, env=env)  # noqa: S603 - fixed argv


def assert_two_gpus() -> int:
    out = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, check=True).stdout
    count = sum(1 for line in out.splitlines() if line.startswith("GPU "))
    if count < 2:
        # Kaggle silently substitutes a retired accelerator; refuse to burn quota on one GPU.
        raise SystemExit(f"expected 2 GPUs, found {count}:\n{out}")
    return count


def nvidia_lib_dirs() -> list[str]:
    """Locate pip-installed ``nvidia/*/lib`` directories across site- and dist-packages."""
    import site

    roots = list(site.getsitepackages()) + glob.glob(
        str(Path(sys.prefix) / "lib" / "python3*" / "*-packages")
    )
    found: set[str] = set()
    for root in roots:
        found.update(glob.glob(str(Path(root) / "nvidia" / "*" / "lib")))
    return sorted(found)


def bootstrap(manifest: dict) -> None:
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    WORK_DIR.mkdir(parents=True)
    sh("git", "init", "-q", cwd=WORK_DIR)
    sh("git", "fetch", "--depth", "1", REPO_URL, manifest["sha"], cwd=WORK_DIR)
    sh("git", "checkout", "-q", "FETCH_HEAD", cwd=WORK_DIR)
    pins = (WORK_DIR / "constraints" / "asr.txt").read_bytes()
    if hashlib.sha256(pins).hexdigest() != manifest["constraints_sha256"]:
        raise SystemExit("constraints/asr.txt differs from the dispatched version")
    # Kaggle's image ships CUDA 13 while ctranslate2 in constraints/asr.txt links against CUDA 12.
    # Both packages are already pinned in constraints/asr.txt.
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
        manifest["model"]["repo"], revision=manifest["model"]["revision"], local_dir=MODEL_DIR
    )
    os.environ["ASR_MODEL_PATH"] = str(MODEL_DIR)
    libs = nvidia_lib_dirs()
    existing = os.environ.get("LD_LIBRARY_PATH", "")
    os.environ["LD_LIBRARY_PATH"] = ":".join(p for p in [*libs, existing] if p)
    print(f"[kaggle-kernel] bootstrap nvidia_libs={len(libs)}", flush=True)


def installed_versions() -> dict:
    from importlib.metadata import version

    return {"faster_whisper": version("faster-whisper"), "ctranslate2": version("ctranslate2")}


# ── CPU prefetch: download and decode ahead of the GPUs ──────────────────────────────────────
#
# A GPU should never wait for the network or for ffmpeg. Download threads and decode threads (more
# of each than there are GPUs) work through the manifest, and whichever item is decoded first goes
# to the next free GPU, regardless of claim order. Decoded audio is float32 at 16 kHz (about
# 230 MB per hour), so the total that exists at once is bounded by a ``MemoryBudget``. It lives in
# RAM (tmpfs) and the GPU process maps it without copying; nothing but the small finished
# transcripts is written to disk on purpose.


def download_audio(url: str, out: BinaryIO, origins: list[str]) -> None:
    if not audio_url_allowed(url, origins):
        raise RuntimeError(f"audio URL outside the manifest's origins: {url}")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    total = 0
    with opener.open(request, timeout=120) as resp:
        while chunk := resp.read(1 << 20):
            total += len(chunk)
            if total > MAX_AUDIO_BYTES:
                raise RuntimeError("audio larger than the safety cap")
            out.write(chunk)


class BudgetExceeded(RuntimeError):
    """A decode grew past the decoded-audio budget while other items hold the rest of it."""


def fetch_audio(item: dict, origins: list[str], spool_bytes: int, spool_dir: Path):
    """Download *item*'s audio into a seekable file. Up to ``spool_bytes`` stays in memory; past
    that it rolls over into *spool_dir* (tmpfs, so not the disk). If tmpfs is full, which decoded
    audio can cause since the budget does not count compressed files, retry on the disk rather
    than fail the item."""
    for directory in (spool_dir, None):
        blob = tempfile.SpooledTemporaryFile(  # noqa: SIM115 - returned open
            max_size=spool_bytes, dir=directory
        )
        try:
            download_audio(item["audio_url"], blob, origins)
            blob.seek(0)
            return blob
        except OSError as exc:
            blob.close()
            if exc.errno != errno.ENOSPC or directory is None:
                raise
            print(
                f"[kaggle-kernel] {item['uid']} download spills to disk: tmpfs is full", flush=True
            )
        except BaseException:
            blob.close()
            raise
    raise AssertionError("unreachable")


def decode_to_file(source: BinaryIO, dest: Path, on_chunk=None) -> int:
    """Decode *source* to 16 kHz mono float32 samples written to *dest*; return the sample count.

    The same PyAV pipeline and s16 -> float32 conversion as ``faster_whisper.decode_audio`` (so the
    samples are bit-identical, which a test asserts), but streamed in ~31 s chunks. ``decode_audio``
    holds the whole recording as int16, then float32, then a division temporary: about 2.5x the
    final array at once, which several decode threads on a 4-hour meeting would multiply.

    ``on_chunk(bytes_so_far)`` is called after every chunk so a caller can enforce a size bound
    while the file grows (a wrong or missing duration cannot be trusted); returning False aborts
    with :class:`BudgetExceeded`.
    """
    import gc

    import av
    import numpy as np
    from faster_whisper import audio as fw_audio

    resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    samples = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with (
            av.open(source, mode="r", metadata_errors="ignore") as container,
            open(dest, "wb") as out,
        ):
            frames = fw_audio._ignore_invalid_frames(container.decode(audio=0))
            frames = fw_audio._group_frames(frames, 500000)
            frames = fw_audio._resample_frames(frames, resampler)
            for frame in frames:
                pcm = frame.to_ndarray().reshape(-1)
                (pcm.astype(np.float32) / 32768.0).tofile(out)
                samples += int(pcm.size)
                if on_chunk is not None and not on_chunk(samples * FLOAT32_BYTES):
                    raise BudgetExceeded(f"decoded audio passed {samples * FLOAT32_BYTES} bytes")
        if samples == 0:
            raise RuntimeError("Invalid data found: no decodable audio")
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    del resampler
    gc.collect()  # faster-whisper#390: resampler memory is not freed otherwise
    return samples


def precompute_features(audio_path: Path, feature_kwargs: dict) -> tuple[Path, int, dict]:
    """VAD and mel features for one decoded recording, written next to it; the waveform is deleted.

    Runs in a prefetch thread. Returns ``(features_path, nbytes, meta)``; the GPU worker maps the
    features and replays them into ``transcribe`` (see ``citypods.asr.PrecomputedInputs``).
    """
    import numpy as np

    from citypods.asr import prepare_batched_inputs

    out_path = audio_path.with_suffix(".feat")
    audio = np.memmap(audio_path, dtype=np.float32, mode="r")
    try:
        with open(out_path, "wb") as out:
            meta = prepare_batched_inputs(audio, out, feature_kwargs=feature_kwargs)
    except BaseException:
        out_path.unlink(missing_ok=True)
        raise
    finally:
        del audio
        audio_path.unlink(missing_ok=True)
    return out_path, out_path.stat().st_size, meta


def failure_text(exc: BaseException) -> str:
    """An exception reduced to text. Queued instead of the exception itself, whose traceback would
    keep a failed recording's arrays alive in the scheduler until the next failure."""
    return f"{type(exc).__name__}: {exc}"[:500]


def prefetch_settings(manifest: dict) -> dict:
    override = (manifest.get("asr") or {}).get("prefetch") or {}
    return {**DEFAULT_PREFETCH, **override}


def read_mem_available() -> int | None:
    """``MemAvailable`` from /proc/meminfo in bytes, or None where it cannot be read."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def grow_shm(want_free_bytes: int, shm_root: Path = SHM_ROOT) -> dict:
    """Try to make *shm_root* big enough that decoded audio never has to touch the disk.

    A container's /dev/shm is often small (Docker's default is 64 MiB). Remounting needs
    privileges the container may not have, so this reports what happened instead of assuming:
    the profile records ``before``, ``after`` and the outcome."""
    info: dict = {}
    try:
        before = shutil.disk_usage(shm_root)
    except OSError as exc:
        return {"outcome": f"unavailable: {exc}"}
    info["total_before"], info["free_before"] = before.total, before.free
    if info["free_before"] >= want_free_bytes:
        info["outcome"] = "already large enough"
        return info
    size = info["total_before"] - info["free_before"] + want_free_bytes + (1 << 30)
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv
            ["mount", "-o", f"remount,size={size}", str(shm_root)],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        info["outcome"] = (
            "remounted" if done.returncode == 0 else f"refused: {done.stderr.strip()[:120]}"
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # No `mount` binary, no permission, or it hung: carry on with the tmpfs we have.
        info["outcome"] = f"refused: {type(exc).__name__}: {exc}"[:160]
    try:
        after = shutil.disk_usage(shm_root)
        info["total_after"], info["free_after"] = after.total, after.free
    except OSError:
        pass
    return info


def pick_decoded_dir(
    budget_bytes: int,
    *,
    shm_root: Path = SHM_ROOT,
    shm_dir: Path = SHM_DIR,
    disk_dir: Path | None = None,
    mem_available: int | None = None,
) -> tuple[Path, str, int]:
    """Where decoded audio lives and how much of it may exist: tmpfs when it has room (clamped to
    90% of its free space and, when known, half of available RAM, since tmpfs is RAM), else the
    disk directory with a warning (the page cache still serves most reads, but it is the thing
    this design avoids)."""
    try:
        free = shutil.disk_usage(shm_root).free
    except OSError:
        free = 0
    if free >= SHM_MIN_FREE:
        limit = min(budget_bytes, int(free * 0.9))
        if mem_available:
            limit = min(limit, int(mem_available * 0.5))
        return shm_dir, "shm", limit
    print(
        f"[kaggle-kernel] WARNING {shm_root} has {free >> 20} MiB free; decoded audio goes to disk",
        flush=True,
    )
    return disk_dir or AUDIO_DIR, "disk", budget_bytes


def probe_duration_s(blob: BinaryIO) -> float | None:
    """Container duration in seconds without decoding, or None. Used when the manifest has no
    ``duration_s`` (dispatch only knows it for some episodes) so the memory estimate is right
    instead of a 256 MiB guess that long recordings outgrow."""
    try:
        import av

        with av.open(blob, mode="r", metadata_errors="ignore") as container:
            if container.duration:
                return float(container.duration) / av.time_base
            stream = container.streams.audio[0]
            if stream.duration and stream.time_base:
                return float(stream.duration * stream.time_base)
    except Exception:  # noqa: BLE001 - a probe failure just means "unknown"
        return None
    return None


def estimate_decoded_bytes(item: dict) -> int:
    seconds = float(item.get("duration_s") or 0)
    return int(seconds * SAMPLE_RATE * FLOAT32_BYTES) if seconds > 0 else GIB // 4


class MemoryBudget:
    """Bounds the decoded audio that exists at once.

    ``acquire`` blocks until the bytes fit, so a decode thread waits instead of the process running
    out of RAM. An item larger than the whole budget is admitted alone (nothing else held) rather
    than deadlocking. ``resize`` swaps an estimate for the real size once the decode is done.
    """

    def __init__(self, limit_bytes: int) -> None:
        self.limit = int(limit_bytes)
        self.used = 0
        self.peak = 0
        self.wait_s = 0.0
        self._cv = threading.Condition()

    def acquire(self, nbytes: int, cancel: threading.Event) -> bool:
        started = time.monotonic()
        with self._cv:
            while not cancel.is_set():
                if self.used == 0 or self.used + nbytes <= self.limit:
                    self.used += nbytes
                    self.peak = max(self.peak, self.used)
                    self.wait_s += time.monotonic() - started
                    return True
                self._cv.wait(timeout=0.5)
            self.wait_s += time.monotonic() - started
            return False

    def grow(self, held: int, new: int) -> bool:
        """Raise a reservation from *held* to *new* bytes as a decode proves larger than estimated.
        Refused when that would pass the limit while other items hold memory; the sole holder may
        exceed it (it runs alone, as in ``acquire``)."""
        with self._cv:
            if self.used != held and self.used - held + new > self.limit:
                return False
            self.used += new - held
            self.peak = max(self.peak, self.used)
            return True

    def resize(self, old: int, new: int) -> None:
        with self._cv:
            self.used += new - old
            self.peak = max(self.peak, self.used)

    def release(self, nbytes: int) -> None:
        with self._cv:
            self.used = max(0, self.used - nbytes)
            self._cv.notify_all()

    def wake(self) -> None:
        with self._cv:
            self._cv.notify_all()


class Prepared(NamedTuple):
    """One item that is downloaded, decoded and waiting for (or running on) a GPU."""

    item: dict
    path: Path
    samples: int
    reserved: int
    download_s: float
    decode_s: float
    ready_at: float  # time.monotonic() when it became available to a GPU
    prepare_s: float = 0.0  # VAD + features, when precomputed
    meta: dict | None = None  # the precomputed inputs' metadata; ``path`` then holds the features


class Prefetcher:
    """Download threads feed decode threads feed the scheduler's inbox, all off the GPU path.

    ``fetch(item)`` returns a seekable binary file; ``decode(file, dest)`` returns the sample count.
    Both are injected so the policy (threads, budget, ordering, failure routing) is testable
    without a network or a codec. Results arrive on *inbox* as ``("prepared", Prepared)`` or
    ``("prep-failed", item, text, stage)``, in completion order, not claim order.
    """

    def __init__(
        self,
        items: list[dict],
        *,
        fetch,
        decode,
        dest_dir: Path,
        budget: MemoryBudget,
        inbox: queue.Queue,
        download_threads: int,
        decode_threads: int,
        overflow_dir: Path | None = None,
        prepare=None,
        probe=None,
    ) -> None:
        self._overflow = overflow_dir
        self._probe = probe  # probe(blob) -> seconds | None, for items without a duration
        self.spills = 0
        # prepare(audio_path) -> (features_path, nbytes, meta): CPU work done ahead of the GPU.
        self._prepare = prepare
        self._factor = PREPARE_FACTOR if prepare else 1.0
        self._todo = collections.deque(items)
        self._fetch = fetch
        self._decode = decode
        self._dir = dest_dir
        self.budget = budget
        self._inbox = inbox
        self._n_download = max(1, int(download_threads))
        self._n_decode = max(1, int(decode_threads))
        self._downloaded: queue.Queue = queue.Queue(maxsize=self._n_decode)
        self._lock = threading.Lock()
        self._downloaders_left = self._n_download
        self._cancel = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        for n in range(self._n_download):
            self._spawn(self._download_loop, f"download-{n}")
        for n in range(self._n_decode):
            self._spawn(self._decode_loop, f"decode-{n}")

    def _spawn(self, target, name: str) -> None:
        thread = threading.Thread(target=target, name=name, daemon=True)
        thread.start()
        self._threads.append(thread)

    def cancel(self) -> None:
        self._cancel.set()
        self.budget.wake()

    def join(self, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        while True:  # downloads nobody will decode: release their memory / temp files
            try:
                job = self._downloaded.get_nowait()
            except queue.Empty:
                return
            if job is not None:
                job[1].close()

    def _offer(self, job) -> bool:
        while not self._cancel.is_set():
            try:
                self._downloaded.put(job, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def _download_loop(self) -> None:
        try:
            while not self._cancel.is_set():
                with self._lock:
                    if not self._todo:
                        return
                    item = self._todo.popleft()
                started = time.monotonic()
                try:
                    blob = self._fetch(item)
                except Exception as exc:  # noqa: BLE001 - reported as that item's failure
                    self._inbox.put(("prep-failed", item, failure_text(exc), "download"))
                    continue
                if not self._offer((item, blob, time.monotonic() - started)):
                    blob.close()
                    return
        finally:
            with self._lock:
                self._downloaders_left -= 1
                last = self._downloaders_left == 0
            if last:
                for _ in range(self._n_decode):
                    self._offer(None)

    def _spill(self, blob, item: dict) -> int:
        """Decode again to the overflow directory: the recording is larger than its estimate and
        the RAM-backed store cannot take it. Rare, and a re-decode costs seconds."""
        if self._overflow is None:
            raise RuntimeError("decoded audio exceeds the storage budget and no spill directory")
        self.spills += 1
        print(f"[kaggle-kernel] {item['uid']} spills to disk: larger than its estimate", flush=True)
        (self._dir / f"{item['uid']}.f32").unlink(missing_ok=True)
        blob.seek(0)
        return self._decode(blob, self._overflow / f"{item['uid']}.f32", None)

    def _decode_loop(self) -> None:
        while True:
            try:
                job = self._downloaded.get(timeout=0.5)
            except queue.Empty:
                if self._cancel.is_set():
                    return
                continue
            if job is None:
                return
            item, blob, download_s = job
            if self._probe is not None and not float(item.get("duration_s") or 0):
                try:
                    seconds = self._probe(blob)
                except Exception:  # noqa: BLE001 - a probe must never take a decode thread down
                    seconds = None
                blob.seek(0)
                if seconds:
                    item = {**item, "duration_s": seconds * 1.02}  # a little slack
            reserved = int(estimate_decoded_bytes(item) * self._factor)
            if not self.budget.acquire(reserved, self._cancel):
                blob.close()
                return
            dest = self._dir / f"{item['uid']}.f32"
            held = [reserved]

            def grow(total: int, held=held) -> bool:
                target = int(total * self._factor)
                if target <= held[0]:
                    return True
                if self.budget.grow(held[0], target):
                    held[0] = target
                    return True
                return False

            started = time.monotonic()
            spilled = False
            try:
                try:
                    samples = self._decode(blob, dest, grow)
                except BudgetExceeded:
                    samples = self._spill(blob, item)
                    dest = self._overflow / f"{item['uid']}.f32"
                    spilled = True
                except OSError as exc:
                    if exc.errno != errno.ENOSPC:
                        raise
                    dest.unlink(missing_ok=True)
                    samples = self._spill(blob, item)
                    dest = self._overflow / f"{item['uid']}.f32"
                    spilled = True
            except Exception as exc:  # noqa: BLE001 - reported as that item's failure
                self.budget.release(held[0])
                self._inbox.put(("prep-failed", item, failure_text(exc), "decode"))
                continue
            finally:
                blob.close()
            if spilled and self._prepare is not None:
                # The spill finished under a reservation sized for the failed attempt. Preparing
                # collects a recording-sized copy of its speech, so give the memory back and wait
                # for room for the full footprint (an item bigger than the budget runs alone).
                need = int(samples * FLOAT32_BYTES * self._factor)
                self.budget.release(held[0])
                held[0] = 0
                if not self.budget.acquire(need, self._cancel):
                    dest.unlink(missing_ok=True)
                    return
                held[0] = need
            decoded_at = time.monotonic()
            path, meta, prepare_s = dest, None, 0.0
            actual = samples * FLOAT32_BYTES
            if self._prepare is not None:
                try:
                    path, actual, meta = self._prepare(dest)
                except Exception as exc:  # noqa: BLE001 - reported as that item's failure
                    dest.unlink(missing_ok=True)
                    self.budget.release(held[0])
                    self._inbox.put(("prep-failed", item, failure_text(exc), "prepare"))
                    continue
                prepare_s = time.monotonic() - decoded_at
            self.budget.resize(held[0], actual)
            if self._cancel.is_set():
                path.unlink(missing_ok=True)
                self.budget.release(actual)
                return
            now = time.monotonic()
            self._inbox.put(
                (
                    "prepared",
                    Prepared(
                        item,
                        path,
                        samples,
                        actual,
                        download_s,
                        decoded_at - started,
                        now,
                        prepare_s,
                        meta,
                    ),
                )
            )


# ── resource sampling: is the GPU busy, and is there spare CPU? ──────────────────────────────


def parse_smi_line(line: str) -> tuple[int, float, float] | None:
    """One ``nvidia-smi --query-gpu=index,utilization.gpu,memory.used`` CSV row, else None."""
    parts = [p.strip() for p in line.split(",")]
    if len(parts) != 3:
        return None
    try:
        return int(parts[0]), float(parts[1]), float(parts[2])
    except ValueError:
        return None


def parse_cpu_times(text: str) -> tuple[float, float, float] | None:
    """``(busy, total, iowait)`` jiffies from the aggregate ``cpu`` line of /proc/stat. iowait
    counts as idle for ``busy`` but is returned too: time a CPU waited on a disk."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            fields = [float(x) for x in line.split()[1:]]
            if len(fields) < 5:
                return None
            idle = fields[3] + fields[4]
            total = sum(fields[:8])
            return total - idle, total, fields[4]
    return None


def parse_proc_stat(text: str) -> tuple[float, float] | None:
    """``(busy, total)`` jiffies from the aggregate ``cpu`` line of /proc/stat (iowait is idle)."""
    times = parse_cpu_times(text)
    return None if times is None else (times[0], times[1])


_WHOLE_DISK = re.compile(r"^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")


def parse_diskstats(text: str) -> tuple[int, int] | None:
    """``(sectors_read, sectors_written)`` summed over whole disks in /proc/diskstats (512-byte
    sectors); partitions are skipped so nothing is counted twice."""
    read = written = 0
    seen = False
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 10 and _WHOLE_DISK.match(parts[2]):
            read += int(parts[5])
            written += int(parts[9])
            seen = True
    return (read, written) if seen else None


class ResourceSampler:
    """Samples per-GPU utilization and memory (``nvidia-smi``) and whole-machine CPU busy share
    (``/proc/stat``) about once a second. ``utilization.gpu`` is the share of the sample period in
    which any kernel ran: a measure of the GPU being used, not of how well. Where a source is
    missing (a laptop, a test) that part is skipped."""

    def __init__(self, period_s: float = 1.0, *, smi_cmd: list[str] | None = None) -> None:
        self.period = period_s
        self._smi_cmd = smi_cmd or [
            "nvidia-smi",
            "--query-gpu=index,utilization.gpu,memory.used",
            "--format=csv,noheader,nounits",
            f"-lms={int(period_s * 1000)}",
        ]
        self.gpu: list[tuple[float, int, float, float]] = []  # (time, gpu, util %, MiB)
        self.cpu: list[tuple[float, float]] = []  # (time, busy fraction)
        self.iowait: list[float] = []  # fraction of CPU time spent waiting on a disk
        self.disk: list[tuple[float, int, int]] = []  # (time, sectors read, sectors written)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._proc: subprocess.Popen | None = None

    def start(self) -> None:
        self._threads = [
            threading.Thread(target=self._read_gpu, daemon=True),
            threading.Thread(target=self._read_cpu, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._proc is not None:
            self._proc.terminate()
        for thread in self._threads:
            thread.join(timeout=3)

    def _read_gpu(self) -> None:
        try:
            self._proc = subprocess.Popen(  # noqa: S603 - fixed argv
                self._smi_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
            )
        except OSError:
            return
        for line in self._proc.stdout:
            row = parse_smi_line(line)
            if row is not None:
                self.gpu.append((time.time(), *row))
            if self._stop.is_set():
                return

    def _read_cpu(self) -> None:
        previous = None
        while not self._stop.wait(self.period):
            try:
                now = parse_cpu_times(Path("/proc/stat").read_text())
            except OSError:
                return
            if now is None:
                return
            if previous is not None and now[1] > previous[1]:
                span = now[1] - previous[1]
                self.cpu.append((time.time(), (now[0] - previous[0]) / span))
                self.iowait.append((now[2] - previous[2]) / span)
            previous = now
            try:
                disk = parse_diskstats(Path("/proc/diskstats").read_text())
            except OSError:
                disk = None
            if disk is not None:
                self.disk.append((time.time(), *disk))

    def summary(self, busy: dict[int, list[tuple[float, float]]], cpus: int | None = None) -> dict:
        """Means over the whole run and over the time each GPU's worker held an item (``busy``)."""

        def inside(t: float, spans: list[tuple[float, float]]) -> bool:
            return any(a <= t <= b for a, b in spans)

        def mean(values: list[float]) -> float | None:
            return round(sum(values) / len(values), 1) if values else None

        gpus = []
        for index in sorted({g for _t, g, _u, _m in self.gpu}):
            rows = [r for r in self.gpu if r[1] == index]
            spans = busy.get(index, [])
            gpus.append(
                {
                    "gpu": index,
                    "util_pct": mean([u for _t, _g, u, _m in rows]),
                    "util_pct_while_busy": mean([u for t, _g, u, _m in rows if inside(t, spans)]),
                    "mem_peak_mib": max((m for _t, _g, _u, m in rows), default=None),
                    "samples": len(rows),
                }
            )
        every_span = [span for spans in busy.values() for span in spans]
        disk: dict = {}
        if len(self.disk) >= 2:
            mib = 512 / (1 << 20)
            first, last = self.disk[0], self.disk[-1]
            rates = [
                (b[2] - a[2]) * mib / (b[0] - a[0])
                for a, b in zip(self.disk, self.disk[1:], strict=False)
                if b[0] > a[0]
            ]
            disk = {
                "read_mib": round((last[1] - first[1]) * mib, 1),
                "written_mib": round((last[2] - first[2]) * mib, 1),
                "write_peak_mib_s": round(max(rates, default=0.0), 1),
            }
        return {
            "gpus": gpus,
            "cpu_busy_pct": mean([100 * b for _t, b in self.cpu]),
            "cpu_busy_pct_while_gpu_busy": mean(
                [100 * b for t, b in self.cpu if inside(t, every_span)]
            ),
            "cpu_iowait_pct": mean([100 * w for w in self.iowait]),
            "disk": disk,
            "vcpus": cpus or os.cpu_count(),
        }


class TimedCt2:
    """Wraps a ``ctranslate2.models.Whisper`` and totals the seconds spent in its heavy calls, so
    the profile can say how much of ``generate_s`` is the GPU (encode, generate), the alignment
    (a GPU decoder pass plus the DTW on the CPU) and everything else. Timing only; results pass
    through untouched."""

    TIMED = ("encode", "generate", "align", "detect_language")

    def __init__(self, real, totals: dict[str, float]) -> None:
        self._real = real
        self.totals = totals

    def __getattr__(self, name):
        attr = getattr(self._real, name)
        if name not in self.TIMED or not callable(attr):
            return attr

        def timed(*args, **kwargs):
            began = time.perf_counter()
            try:
                return attr(*args, **kwargs)
            finally:
                self.totals[name] = self.totals.get(name, 0.0) + time.perf_counter() - began

        return timed


# ── GPU worker (one process per GPU) ─────────────────────────────────────────────────────────


def gpu_worker(
    gpu: int, manifest: dict, work: mp.Queue, events: mp.Queue, generation: int = 1
) -> None:
    os.environ["CUDA_VISIBLE_DEVICES"] = str(gpu)
    sys.path.insert(0, str(WORK_DIR))
    import numpy as np

    from citypods.asr import PrecomputedInputs, load_model, transcribe
    from citypods.diarize import has_valid_timed_words, is_valid_empty_word_sidecar

    versions = installed_versions()
    models: dict[str, object] = {}
    batch = int(manifest["asr"]["batch_size"])

    ct2_totals: dict[str, float] = {}

    def model_for(ctype: str):
        if ctype not in models:
            bundle = load_model(manifest["model"]["repo"], ctype, 2, device="cuda")
            bundle.transcriber.model = TimedCt2(bundle.transcriber.model, ct2_totals)
            models[ctype] = bundle
        return models[ctype]

    # Load before the first item arrives, so weights load while the CPU threads fetch audio.
    loading = time.monotonic()
    for ctype in sorted({i.get("compute_type") or "int8" for i in manifest["items"]}):
        try:
            model_for(ctype)
        except Exception as exc:  # noqa: BLE001 - surfaces per item, with a receipt
            print(f"[kaggle-kernel] gpu{gpu} preload {ctype} failed: {exc}"[:400], flush=True)
    load_s = time.monotonic() - loading
    events.put(("ready", gpu, "", time.time(), {"model_load_s": load_s, "gen": generation}))
    while True:
        item = work.get()
        if item is None:
            return
        uid = item["uid"]
        started = time.monotonic()
        timings: dict[str, float] = {}
        ct2_totals.clear()
        status = "failed"
        audio = None
        try:
            if item.get("precomputed"):
                audio = PrecomputedInputs.open(item["precomputed"], item["decoded_path"])
            else:
                audio = np.memmap(item["decoded_path"], dtype=np.float32, mode="c")
            ctype = item.get("compute_type") or "int8"
            artifacts = transcribe(
                audio,
                model_for(ctype),
                item.get("language") or None,
                ctype,
                int(item.get("beam_size") or DEFAULT_BEAM_SIZE),
                None,
                2,
                batch_size=batch,
                timings=timings,
            )
            audio = None  # unmap before the scheduler frees this item's decoded-audio budget
            spooled = time.monotonic()
            if not has_valid_timed_words(artifacts.words):
                reason = (
                    "no-speech" if is_valid_empty_word_sidecar(artifacts.words) else "invalid-words"
                )
                receipt = build_receipt(
                    manifest,
                    item,
                    versions,
                    status="failed",
                    gpu=gpu,
                    wall_s=time.monotonic() - started,
                    reason=reason,
                )
                spool_write(uid, "receipt", json.dumps(receipt).encode())
            else:
                spool_write(uid, "words", artifacts.words)
                spool_write(uid, "vtt", artifacts.vtt)
                receipt = build_receipt(
                    manifest,
                    item,
                    versions,
                    status="ok",
                    gpu=gpu,
                    wall_s=time.monotonic() - started,
                    words=artifacts.words,
                    vtt=artifacts.vtt,
                )
                spool_write(uid, "receipt", json.dumps(receipt).encode())
                status = "ok"
            timings["spool_s"] = time.monotonic() - spooled
        except Exception as exc:  # noqa: BLE001 - classify, report, continue with the next item
            text = f"{type(exc).__name__}: {exc}"
            receipt = build_receipt(
                manifest,
                item,
                versions,
                status="failed",
                gpu=gpu,
                wall_s=time.monotonic() - started,
                reason=classify_failure(text),
            )
            spool_write(uid, "receipt", json.dumps(receipt).encode())
            print(f"[kaggle-kernel] gpu{gpu} {uid} failed: {text[:300]}", flush=True)
        finally:
            audio = None  # also on failure: a held mapping keeps tmpfs pages after the unlink
        timings["worker_s"] = time.monotonic() - started
        for name in ("encode", "generate", "align", "detect_language"):
            timings[f"ct2_{name}_s"] = ct2_totals.get(name, 0.0)
        events.put(
            ("done", gpu, uid, time.time(), {**timings, "status": status, "gen": generation})
        )


# ── orchestration ────────────────────────────────────────────────────────────────────────────


def sender_loop(ingest: Ingest, run_id: str, ready: queue.Queue, unsent: set[str]) -> None:
    outage = False
    while True:
        uid = ready.get()
        if uid is None:
            return
        if outage:
            if not ingest.health():
                unsent.add(uid)
                continue
            outage = False
        if not spool_send(ingest, run_id, uid):
            unsent.add(uid)
            outage = True


def _handle_done(
    in_flight: dict[int, tuple[str, float, float]],
    free: set[int],
    ready: queue.Queue,
    gpu: int,
    uid: str,
) -> bool:
    """Release ``gpu`` only when ``uid`` still owns that slot (ignore stale timed-out workers)."""
    current = in_flight.get(gpu)
    if current is None or current[0] != uid:
        return False
    in_flight.pop(gpu)
    free.add(gpu)
    ready.put(uid)
    return True


class IdleClock:
    """Splits each free GPU's idle time into *starved* (undispatched work still existed, so the CPU
    side was behind) and *tail* (nothing left to give it). Call ``tick`` with the state that held
    since the previous call, before changing that state."""

    def __init__(self, gpus: int, now: float) -> None:
        self.last = now
        self.starved = [0.0] * gpus
        self.tail = [0.0] * gpus

    def tick(self, now: float, free: set[int], undispatched: int) -> None:
        dt = max(0.0, now - self.last)
        self.last = now
        for gpu in free:
            (self.starved if undispatched > 0 else self.tail)[gpu] += dt


def order_items(manifest: dict) -> list[dict]:
    """Claim order for the CPU threads. Longest first keeps the end of the run short; a manifest can
    ask for ``order: "as-given"`` (a shuffled canary batch)."""
    items = list(manifest["items"])
    if (manifest.get("asr") or {}).get("order") == "as-given":
        return items
    return sorted(items, key=lambda i: -float(i.get("duration_s", 0)))


def build_profile(
    *,
    gpu_stats: list[dict],
    clock: IdleClock,
    item_stats: list[dict],
    budget: MemoryBudget,
    store: str,
    cfg: dict,
    max_ready: int,
    wall_s: float,
    resources: dict | None = None,
    memory_plan: dict | None = None,
    spills: int = 0,
) -> dict:
    """Where the time went, as elapsed phase times (not device-active time). ``occupancy`` is the
    share of a GPU's available time its worker held an item. ``generate_share`` is the share spent
    consuming the segment iterator, which still includes some CPU work; ``setup`` is the
    ``transcribe()`` call before the first segment (VAD, features and, with no language set,
    language detection) and ``post`` is cue/VTT/JSON building. The gap between occupancy and
    generate_share is what to look at, not a GPU-active figure."""
    gpus = []
    for gpu, stat in enumerate(gpu_stats):
        occupied = stat["occupied_s"]
        starved = clock.starved[gpu]
        span = occupied + starved
        gpus.append(
            {
                "gpu": gpu,
                "model_load_s": round(stat["load_s"], 1),
                "items": stat["items"],
                "occupied_s": round(occupied, 1),
                "generate_s": round(stat["generate_s"], 1),
                "starved_s": round(starved, 1),
                "tail_idle_s": round(clock.tail[gpu], 1),
                "occupancy": round(occupied / span, 3) if span else None,
                "generate_share": round(stat["generate_s"] / span, 3) if span else None,
            }
        )

    def total(key: str) -> float:
        return round(sum(float(i.get(key) or 0) for i in item_stats), 1)

    return {
        "wall_s": round(wall_s, 1),
        "gpus": gpus,
        "stages_s": {
            key[:-2]: total(key)
            for key in (
                "download_s",
                "decode_s",
                "prepare_s",
                "setup_s",
                "generate_s",
                "ct2_encode_s",
                "ct2_generate_s",
                "ct2_align_s",
                "ct2_detect_language_s",
                "post_s",
                "spool_s",
            )
        },
        "decoded_store": store,
        "decoded_limit_gib": round(budget.limit / GIB, 2),
        "peak_decoded_gib": round(budget.peak / GIB, 2),
        "budget_wait_s": round(budget.wait_s, 1),
        "max_ready_depth": max_ready,
        "threads": {"download": cfg["download_threads"], "decode": cfg["decode_threads"]},
        "precompute": bool(cfg["precompute"]),
        "resources": resources,
        "memory_plan": memory_plan,
        "spills": spills,
        "items": item_stats,
    }


def summary_profile(profile: dict) -> dict:
    """The profile as it goes in the ``_run`` receipt: per-item rows only while it stays small."""
    slim = {k: v for k, v in profile.items() if k != "items"}
    if len(json.dumps(profile)) <= SUMMARY_ITEMS_MAX_BYTES:
        return profile
    return slim


def forward_events(events: mp.Queue, inbox: queue.Queue, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            inbox.put(("gpu", *events.get(timeout=0.5)))
        except queue.Empty:
            continue


def _failed_receipt(manifest: dict, item: dict, since: float, reason: str, gpu: int = -1) -> dict:
    receipt = build_receipt(
        manifest,
        item,
        {},
        status="failed",
        gpu=gpu,
        wall_s=time.time() - since,
        reason=reason,
    )
    receipt["versions"] = {"citypods_sha": manifest["sha"], **installed_versions_safe()}
    return receipt


def main() -> int:
    started = time.time()
    manifest = load_manifest()
    run_id = manifest["run_id"]
    ingest = Ingest(manifest["ingest"]["url"], manifest["ingest"]["token"])
    if not ingest.health():
        raise SystemExit("ingest Worker is not reachable; refusing to spend quota")
    gpus = assert_two_gpus()
    bootstrap(manifest)
    importlib.invalidate_caches()
    stop_at = stop_time(manifest, started)

    cfg = prefetch_settings(manifest)
    wanted = int(float(cfg["max_decoded_gib"]) * GIB)
    mem_available = read_mem_available()
    # Aim for a tmpfs big enough for the budget (it is RAM, so cap it by available RAM too).
    shm_plan = grow_shm(int(min(wanted, (mem_available or wanted) * 0.5) / 0.9))
    store_dir, store_kind, limit = pick_decoded_dir(wanted, mem_available=mem_available)
    memory_plan = {
        "mem_available_gib": round((mem_available or 0) / GIB, 1),
        "shm": {k: (round(v / GIB, 1) if isinstance(v, int) else v) for k, v in shm_plan.items()},
    }
    print("[kaggle-kernel] memory plan " + json.dumps(memory_plan), flush=True)
    shutil.rmtree(store_dir, ignore_errors=True)
    store_dir.mkdir(parents=True, exist_ok=True)

    ctx = mp.get_context("spawn")
    events: mp.Queue = ctx.Queue()
    ready: queue.Queue = queue.Queue()  # uids whose files the sender thread should upload
    inbox: queue.Queue = queue.Queue()  # everything the scheduler reacts to
    unsent: set[str] = set()
    sender = threading.Thread(target=sender_loop, args=(ingest, run_id, ready, unsent), daemon=True)
    sender.start()
    halt = threading.Event()
    threading.Thread(target=forward_events, args=(events, inbox, halt), daemon=True).start()

    items = order_items(manifest)
    by_uid = {i["uid"]: i for i in items}
    total = len(items)
    queues = [ctx.Queue() for _ in range(gpus)]

    def spawn(gpu: int):
        proc = ctx.Process(
            target=gpu_worker, args=(gpu, manifest, queues[gpu], events, starts[gpu])
        )
        proc.start()
        return proc

    starts = [1] * gpus  # worker generation per GPU; events from a replaced worker are ignored
    procs = [spawn(g) for g in range(gpus)]
    spawned_at = [time.time()] * gpus

    origins = manifest["audio_origins"]
    spool_bytes = int(float(cfg["compressed_spool_mib"]) * 1024**2)

    def fetch(item: dict):
        return fetch_audio(item, origins, spool_bytes, store_dir)

    budget = MemoryBudget(limit)
    prepare = None
    if cfg["precompute"]:
        from citypods.asr import feature_kwargs_from_model_dir

        feature_kwargs = feature_kwargs_from_model_dir(MODEL_DIR)
        prepare = lambda audio_path: precompute_features(audio_path, feature_kwargs)  # noqa: E731
    prefetch = Prefetcher(
        items,
        fetch=fetch,
        decode=decode_to_file,
        dest_dir=store_dir,
        overflow_dir=AUDIO_DIR,
        budget=budget,
        inbox=inbox,
        download_threads=int(cfg["download_threads"]),
        decode_threads=int(cfg["decode_threads"]),
        prepare=prepare,
        probe=probe_duration_s,
    )
    prefetch.start()

    prepared: collections.deque[Prepared] = collections.deque()
    held: dict[str, Prepared] = {}
    in_flight: dict[int, tuple[str, float, float]] = {}  # gpu -> (uid, started, timeout)
    free: set[int] = set()  # idle GPUs whose model is loaded
    gpu_stats = [
        {"load_s": 0.0, "items": 0, "occupied_s": 0.0, "generate_s": 0.0} for _ in range(gpus)
    ]
    item_stats: list[dict] = []
    busy_since: dict[int, float] = {}
    busy_spans: dict[int, list[tuple[float, float]]] = {g: [] for g in range(gpus)}
    sampler = ResourceSampler()
    sampler.start()
    clock = IdleClock(gpus, time.monotonic())
    undispatched = total  # not yet on a GPU and not failed: the work the GPUs could be starved of
    finished = 0
    stopped = False
    dead: set[int] = set()
    max_ready = 0
    last_watch = time.time()

    def drop(p: Prepared) -> None:
        p.path.unlink(missing_ok=True)
        budget.release(p.reserved)

    def finish_failed(item: dict, since: float, reason: str, gpu: int = -1) -> None:
        receipt = _failed_receipt(manifest, item, since, reason, gpu)
        spool_write(item["uid"], "receipt", json.dumps(receipt).encode())
        ready.put(item["uid"])

    # Each GPU runs one item at a time; the next one is whichever finished decoding first.
    while True:
        if stopped:
            if not in_flight:
                break
        elif finished >= total:
            break
        clock.tick(time.monotonic(), free, undispatched)
        if not stopped and (time.time() >= stop_at or len(dead) == gpus):
            stopped = True
            undispatched = 0
            prefetch.cancel()
            while prepared:
                drop(prepared.popleft())
        for gpu in sorted(free):
            if prepared and not stopped:
                p = prepared.popleft()
                # The manifest's duration is missing for some episodes (and only an estimate for
                # the rest); the decoded length is exact. It sets the watchdog, the receipt's
                # audio_s and the profile.
                audio_s = p.samples / SAMPLE_RATE
                item = {**p.item, "duration_s": audio_s}
                by_uid[item["uid"]] = item  # timeout receipts report the real length too
                queues[gpu].put(
                    {
                        **item,
                        "decoded_path": str(p.path),
                        "decoded_samples": p.samples,
                        "precomputed": p.meta,
                    }
                )
                held[item["uid"]] = p
                busy_since[gpu] = time.time()
                in_flight[gpu] = (
                    item["uid"],
                    time.time(),
                    item_timeout_seconds(item.get("duration_s", 0)),
                )
                item_stats.append(
                    {
                        "uid": item["uid"],
                        "audio_s": round(audio_s, 1),
                        "gpu": gpu,
                        "download_s": round(p.download_s, 1),
                        "decode_s": round(p.decode_s, 1),
                        "prepare_s": round(p.prepare_s, 1),
                        "queued_s": round(time.monotonic() - p.ready_at, 1),
                    }
                )
                undispatched -= 1
                free.discard(gpu)
        try:
            msg = inbox.get(timeout=1.0)
        except queue.Empty:
            msg = None
        if msg is not None:
            clock.tick(time.monotonic(), free, undispatched)
            kind = msg[0]
            if kind == "prepared":
                if stopped:
                    drop(msg[1])
                else:
                    prepared.append(msg[1])
                    max_ready = max(max_ready, len(prepared))
            elif kind == "prep-failed":
                _, item, text, stage = msg
                print(f"[kaggle-kernel] {item['uid']} {stage} failed: {text[:300]}", flush=True)
                finish_failed(item, time.time(), classify_failure(text))
                undispatched -= 1
                finished += 1
            elif kind == "gpu":
                _, ev_kind, gpu, uid, _t, extra = msg
                if extra.get("gen") != starts[gpu]:
                    continue  # from a worker that has since been replaced
                if ev_kind == "ready":
                    gpu_stats[gpu]["load_s"] = float(extra.get("model_load_s", 0.0))
                    free.add(gpu)
                elif ev_kind == "done" and _handle_done(in_flight, free, ready, gpu, uid):
                    finished += 1
                    if gpu in busy_since:
                        busy_spans[gpu].append((busy_since.pop(gpu), time.time()))
                    drop(held.pop(uid))
                    stat = gpu_stats[gpu]
                    stat["items"] += 1
                    stat["occupied_s"] += float(extra.get("worker_s", 0.0))
                    stat["generate_s"] += float(extra.get("generate_s", 0.0))
                    row = next(r for r in reversed(item_stats) if r["uid"] == uid)
                    row["status"] = extra.get("status", "")
                    for key in (
                        "setup_s",
                        "generate_s",
                        "post_s",
                        "spool_s",
                        "worker_s",
                        "ct2_encode_s",
                        "ct2_generate_s",
                        "ct2_align_s",
                        "ct2_detect_language_s",
                    ):
                        row[key] = round(float(extra.get(key, 0.0)), 1)
        if time.time() - last_watch < 5:
            continue
        last_watch = time.time()
        for gpu, (uid, since, limit_s) in list(in_flight.items()):
            if time.time() - since <= limit_s:
                continue
            print(f"[kaggle-kernel] gpu{gpu} {uid} exceeded {limit_s:.0f}s; restarting", flush=True)
            procs[gpu].kill()
            procs[gpu].join(timeout=10)
            for ext in EXT.values():
                (SPOOL_DIR / f"{uid}.{ext}").unlink(missing_ok=True)
                (SPOOL_DIR / f"{uid}.{ext}.part").unlink(missing_ok=True)
            finish_failed(by_uid[uid], since, "timeout", gpu)
            if uid in held:
                drop(held.pop(uid))
            del in_flight[gpu]
            if gpu in busy_since:
                busy_spans[gpu].append((busy_since.pop(gpu), time.time()))
            finished += 1
            queues[gpu] = ctx.Queue()
            starts[gpu] += 1
            procs[gpu] = spawn(gpu)
            spawned_at[gpu] = time.time()
        for gpu in range(gpus):
            # A worker that never reports its model loaded (crash, hung load) would idle a GPU.
            if gpu in free or gpu in in_flight or gpu in dead:
                continue
            if time.time() - spawned_at[gpu] <= MODEL_LOAD_TIMEOUT_S:
                continue
            procs[gpu].kill()
            procs[gpu].join(timeout=10)
            if starts[gpu] >= MAX_WORKER_STARTS:
                print(f"[kaggle-kernel] gpu{gpu} never became ready; giving up on it", flush=True)
                dead.add(gpu)
                continue
            print(f"[kaggle-kernel] gpu{gpu} not ready after load timeout; restarting", flush=True)
            queues[gpu] = ctx.Queue()
            starts[gpu] += 1
            procs[gpu] = spawn(gpu)
            spawned_at[gpu] = time.time()

    prefetch.cancel()
    prefetch.join()
    halt.set()
    for q in queues:
        q.put(None)
    for proc in procs:
        proc.join(timeout=120)
    ready.put(None)
    shutil.rmtree(store_dir, ignore_errors=True)
    shutil.rmtree(AUDIO_DIR, ignore_errors=True)
    hard_deadline = min(
        started + float(manifest["wall_budget_s"]),
        datetime.fromisoformat(manifest["deadline_at"]).timestamp(),
    )
    drain_deadline = hard_deadline - 300.0
    sender.join(timeout=max(0.0, drain_deadline - time.time()))

    # One more attempt at anything still unsent (if time remains), then the single-file fallback.
    if not sender.is_alive():
        for uid in sorted(unsent):
            if time.time() >= drain_deadline:
                break
            if spool_send(ingest, run_id, uid):
                unsent.discard(uid)
    left = spool_pack()
    sampler.stop()
    profile = build_profile(
        resources=sampler.summary(busy_spans),
        memory_plan=memory_plan,
        spills=prefetch.spills,
        gpu_stats=gpu_stats,
        clock=clock,
        item_stats=item_stats,
        budget=budget,
        store=store_kind,
        cfg=cfg,
        max_ready=max_ready,
        wall_s=time.time() - started,
    )
    print("KAGGLE_PROFILE " + json.dumps(profile), flush=True)
    summary = {
        "run_id": run_id,
        "uid": RUN_UID,
        "wall_s": round(time.time() - started, 1),
        "items_done": finished,
        "unsent": left,
        "profile": summary_profile(profile),
    }
    try:
        ingest.put(run_id, RUN_UID, "receipt", json.dumps(summary).encode())
    except (Permanent, RuntimeError) as exc:
        print(f"[kaggle-kernel] summary not delivered: {exc}", flush=True)
        (OUTPUT_TAR.parent / "summary.json").write_text(json.dumps(summary))
    print(json.dumps({k: v for k, v in summary.items() if k != "profile"}), flush=True)
    return 0


def installed_versions_safe() -> dict:
    try:
        return installed_versions()
    except Exception:  # noqa: BLE001
        return {}


if __name__ == "__main__":
    raise SystemExit(main())
