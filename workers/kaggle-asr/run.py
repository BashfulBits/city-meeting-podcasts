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
import glob
import hashlib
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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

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


def spool_write(uid: str, kind: str, data: bytes, root: Path = SPOOL_DIR) -> Path:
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


def spool_pack(root: Path = SPOOL_DIR, out: Path = OUTPUT_TAR) -> list[str]:
    """Pack whatever is still unsent into ONE file (the output file-count cap is irrelevant) and
    return the uids inside. Skips ``.part`` files."""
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


# ── GPU worker (one process per GPU) ─────────────────────────────────────────────────────────


def download_audio(url: str, dest: Path, origins: list[str]) -> None:
    if not audio_url_allowed(url, origins):
        raise RuntimeError(f"audio URL outside the manifest's origins: {url}")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    total = 0
    with opener.open(request, timeout=120) as resp, open(dest, "wb") as out:
        while chunk := resp.read(1 << 20):
            total += len(chunk)
            if total > MAX_AUDIO_BYTES:
                raise RuntimeError("audio larger than the safety cap")
            out.write(chunk)


def gpu_worker(gpu: int, manifest: dict, work: mp.Queue, events: mp.Queue) -> None:
    os.environ["CUDA_VISIBLE_DEVICES"] = str(gpu)
    sys.path.insert(0, str(WORK_DIR))
    from citypods.asr import load_model, transcribe
    from citypods.diarize import has_valid_timed_words

    versions = installed_versions()
    models: dict[str, object] = {}
    batch = int(manifest["asr"]["batch_size"])
    origins = manifest["audio_origins"]
    while True:
        item = work.get()
        if item is None:
            return
        uid = item["uid"]
        started = time.monotonic()
        events.put(("start", gpu, uid, time.time()))
        audio = AUDIO_DIR / f"{uid}.audio"
        try:
            AUDIO_DIR.mkdir(parents=True, exist_ok=True)
            download_audio(item["audio_url"], audio, origins)
            ctype = item.get("compute_type") or "int8"
            if ctype not in models:
                models[ctype] = load_model(manifest["model"]["repo"], ctype, 2, device="cuda")
            artifacts = transcribe(
                audio,
                models[ctype],
                item.get("language") or None,
                ctype,
                int(item.get("beam_size") or 5),
                None,
                2,
                batch_size=batch,
            )
            if not has_valid_timed_words(artifacts.words):
                receipt = build_receipt(
                    manifest,
                    item,
                    versions,
                    status="failed",
                    gpu=gpu,
                    wall_s=time.monotonic() - started,
                    reason="invalid-words",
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
            audio.unlink(missing_ok=True)
        events.put(("done", gpu, uid, time.time()))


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


def main() -> int:
    started = time.time()
    manifest = load_manifest()
    run_id = manifest["run_id"]
    ingest = Ingest(manifest["ingest"]["url"], manifest["ingest"]["token"])
    if not ingest.health():
        raise SystemExit("ingest Worker is not reachable; refusing to spend quota")
    gpus = assert_two_gpus()
    bootstrap(manifest)
    stop_at = stop_time(manifest, started)

    ctx = mp.get_context("spawn")
    events: mp.Queue = ctx.Queue()
    ready: queue.Queue = queue.Queue()
    unsent: set[str] = set()
    sender = threading.Thread(target=sender_loop, args=(ingest, run_id, ready, unsent), daemon=True)
    sender.start()

    items = sorted(manifest["items"], key=lambda i: -float(i.get("duration_s", 0)))
    queues = [ctx.Queue() for _ in range(gpus)]
    procs = [
        ctx.Process(target=gpu_worker, args=(g, manifest, queues[g], events)) for g in range(gpus)
    ]
    for proc in procs:
        proc.start()

    pending = list(items)
    in_flight: dict[int, tuple[str, float, float]] = {}  # gpu -> (uid, started, timeout)
    by_uid = {i["uid"]: i for i in items}
    done = 0
    free = set(range(gpus))
    # Each GPU gets exactly one item at a time, so a slow item never blocks the other card.
    while pending or in_flight:
        if time.time() >= stop_at:
            pending.clear()
        for gpu in sorted(free):
            if pending and time.time() < stop_at:
                nxt = pending.pop(0)
                queues[gpu].put(nxt)
                in_flight[gpu] = (
                    nxt["uid"],
                    time.time(),
                    item_timeout_seconds(nxt.get("duration_s", 0)),
                )
                free.discard(gpu)
        try:
            kind, gpu, uid, _t = events.get(timeout=5)
        except queue.Empty:
            for gpu, (uid, since, limit) in list(in_flight.items()):
                if time.time() - since > limit:
                    print(
                        f"[kaggle-kernel] gpu{gpu} {uid} exceeded {limit:.0f}s; restarting",
                        flush=True,
                    )
                    procs[gpu].kill()
                    procs[gpu].join(timeout=10)
                    (AUDIO_DIR / f"{uid}.audio").unlink(missing_ok=True)
                    for ext in EXT.values():
                        (SPOOL_DIR / f"{uid}.{ext}").unlink(missing_ok=True)
                        (SPOOL_DIR / f"{uid}.{ext}.part").unlink(missing_ok=True)
                    receipt = build_receipt(
                        manifest,
                        by_uid[uid],
                        {},
                        status="failed",
                        gpu=gpu,
                        wall_s=time.time() - since,
                        reason="timeout",
                    )
                    receipt["versions"] = {
                        "citypods_sha": manifest["sha"],
                        **installed_versions_safe(),
                    }
                    spool_write(uid, "receipt", json.dumps(receipt).encode())
                    ready.put(uid)
                    del in_flight[gpu]
                    queues[gpu] = ctx.Queue()
                    procs[gpu] = ctx.Process(
                        target=gpu_worker, args=(gpu, manifest, queues[gpu], events)
                    )
                    procs[gpu].start()
                    free.add(gpu)
            continue
        if kind == "done" and _handle_done(in_flight, free, ready, gpu, uid):
            done += 1

    for q in queues:
        q.put(None)
    for proc in procs:
        proc.join(timeout=120)
    ready.put(None)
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
    summary = {
        "run_id": run_id,
        "uid": RUN_UID,
        "wall_s": round(time.time() - started, 1),
        "items_done": done,
        "unsent": left,
    }
    try:
        ingest.put(run_id, RUN_UID, "receipt", json.dumps(summary).encode())
    except (Permanent, RuntimeError) as exc:
        print(f"[kaggle-kernel] summary not delivered: {exc}", flush=True)
        (OUTPUT_TAR.parent / "summary.json").write_text(json.dumps(summary))
    print(json.dumps(summary), flush=True)
    return 0


def installed_versions_safe() -> dict:
    try:
        return installed_versions()
    except Exception:  # noqa: BLE001
        return {}


if __name__ == "__main__":
    raise SystemExit(main())
