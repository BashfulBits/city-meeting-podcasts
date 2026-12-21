"""Kaggle T4 x2 batch backend: control-plane primitives (review/73 §4.3).

Kaggle is a *dispatch-style* executor, not a pull worker: GitHub claims the leases, pushes a kernel
and later harvests; the kernel only transcribes and PUTs results through the ``kaggle-ingest``
Worker into R2 staging. This module holds the pieces that do not depend on selection or harvest:

* the run-scoped ingest token (same HMAC format as ``workers/kaggle-ingest``),
* the run/manifest models and the CAS-backed run ledger (``state/kaggle_runs.json``),
* a thin wrapper over the ``kaggle`` CLI (quota, push, status, output) with an injectable runner,
* weekly-quota arithmetic, and the kernel-directory writer.

Nothing here changes the ASR recipe, artifact schema or pipeline version.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

TOKEN_VERSION = "v1"
RUN_LEDGER_KEY = "state/kaggle_runs.json"
RUN_LEDGER_SCHEMA = 1
STAGING_PREFIX = "kaggle-runs/"
# The kernel's session-quota accelerator: the Kaggle CLI names GPU T4 x2 "NvidiaTeslaT4". A retired
# name is silently substituted by the server, so the kernel also asserts two CUDA devices.
ACCELERATOR = "NvidiaTeslaT4"
# The run summary rides on this reserved uid (only a ``receipt`` kind is accepted for it).
RUN_UID = "_run"
KIND_EXTENSIONS = {"words": "words.json", "vtt": "vtt", "receipt": "receipt.json"}

# The ingest Worker accepts only uids of this shape (and only ones in the manifest).
INGEST_UID = re.compile(r"^[A-Za-z0-9._:@=+-]{1,200}$")

RUN_STATUSES = ("planned", "pushed", "running", "complete", "error", "harvested")
ACTIVE_STATUSES = frozenset({"planned", "pushed", "running"})


# ── ingest token ─────────────────────────────────────────────────────────────────────────────


def mint_token(secret: str, run_id: str, expires_epoch_seconds: int) -> str:
    """``v1.<expires>.<hmac-sha256 hex>`` over ``v1\\n<run_id>\\n<expires>``.

    Byte-for-byte the format ``workers/kaggle-ingest`` verifies; both sides assert the same literal
    vector in their tests.
    """
    message = f"{TOKEN_VERSION}\n{run_id}\n{int(expires_epoch_seconds)}".encode()
    digest = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return f"{TOKEN_VERSION}.{int(expires_epoch_seconds)}.{digest}"


# ── staging keys ─────────────────────────────────────────────────────────────────────────────


def manifest_key(run_id: str) -> str:
    return f"{STAGING_PREFIX}{run_id}/manifest.json"


def staging_key(run_id: str, uid: str, kind: str) -> str:
    """The R2 key the ingest Worker derives for ``(run, uid, kind)``."""
    if kind not in KIND_EXTENSIONS:
        raise ValueError(f"unknown staging kind: {kind!r}")
    return f"{STAGING_PREFIX}{run_id}/{uid}.{KIND_EXTENSIONS[kind]}"


# ── run + manifest models ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class KaggleRunItem:
    source_key: str
    uid: str
    audio_url: str
    duration_s: float
    recipe: str
    key_vtt: str
    key_words: str
    # The city's decode settings. They are inputs to ``recipe``, so the kernel must decode with
    # exactly these (None/"" keep the library default, as the pull workers pass them).
    language: str = ""
    compute_type: str = "int8"
    beam_size: int = (
        1  # the recipe's beam (config defaults.asr_beam_size); dispatch sets it per item
    )


@dataclass
class KaggleRun:
    run_id: str
    sha: str
    owner: str  # the lease owner string, ``kaggle:<run_id>``
    created_at: str
    deadline_at: str
    stop_new_items_at: str
    wall_budget_s: float
    token_expires_at: int = 0
    status: str = "planned"
    kernel_ref: str = ""
    quota_seconds_used: float | None = None
    # uid -> how the harvester settled it (adopted | failed:<reason> | abandoned | rejected:<why>).
    outcomes: dict[str, str] = field(default_factory=dict)
    items: list[KaggleRunItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> KaggleRun:
        items = [KaggleRunItem(**item) for item in raw.get("items", [])]
        known = {k: v for k, v in raw.items() if k != "items" and k in cls.__dataclass_fields__}
        status = known.get("status")
        if status not in RUN_STATUSES:
            known["status"] = "error"
        return cls(items=items, **known)

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUSES


def build_manifest(
    run: KaggleRun,
    *,
    model_repo: str,
    model_revision: str,
    constraints_sha256: str,
    audio_origins: Sequence[str],
    asr: dict[str, Any],
) -> dict[str, Any]:
    """The run manifest. The copy written to R2 (for the Worker) carries no secret; the kernel's
    embedded copy adds the ingest URL and token via :func:`embed_manifest`."""
    return {
        "schema": 1,
        "run_id": run.run_id,
        "sha": run.sha,
        "deadline_at": run.deadline_at,
        "stop_new_items_at": run.stop_new_items_at,
        "model": {"repo": model_repo, "revision": model_revision},
        "constraints_sha256": constraints_sha256,
        # The kernel fetches only URLs under these origins (our own hosted-audio bucket).
        "audio_origins": sorted(set(audio_origins)),
        "wall_budget_s": run.wall_budget_s,
        "asr": dict(asr),
        "items": [
            {
                "source_key": item.source_key,
                "uid": item.uid,
                "audio_url": item.audio_url,
                "duration_s": item.duration_s,
                "recipe": item.recipe,
                "language": item.language,
                "compute_type": item.compute_type,
                "beam_size": item.beam_size,
            }
            for item in run.items
        ],
    }


# ── run ledger (CAS) ─────────────────────────────────────────────────────────────────────────


def _load_runs(storage) -> tuple[dict[str, KaggleRun], str | None]:
    got = storage.get_bytes(RUN_LEDGER_KEY)
    if got is None:
        return {}, None
    data, etag = got
    try:
        parsed = json.loads(data)
        runs = {
            run_id: KaggleRun.from_dict(raw)
            for run_id, raw in (parsed.get("runs") or {}).items()
            if isinstance(raw, dict)
        }
    except (AttributeError, TypeError, ValueError):
        # A corrupt ledger is treated as empty but keeps its ETag so the next write replaces it.
        return {}, etag
    return runs, etag


def load_runs(storage) -> dict[str, KaggleRun]:
    return _load_runs(storage)[0]


def mutate_runs(
    storage,
    mutate: Callable[[dict[str, KaggleRun]], None],
    *,
    max_attempts: int = 8,
    base_sleep: float = 0.05,
    max_sleep: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> dict[str, KaggleRun]:
    """Atomic read-modify-write of the run ledger (same CAS retry shape as ``mutate_budget``)."""
    from citypods.storage import CASConflict

    rng = rng or random
    last: CASConflict | None = None
    for attempt in range(max_attempts):
        runs, etag = _load_runs(storage)
        mutate(runs)
        body = (
            json.dumps(
                {
                    "schema": RUN_LEDGER_SCHEMA,
                    "runs": {run_id: run.to_dict() for run_id, run in sorted(runs.items())},
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode()
        try:
            if etag is None:
                storage.put_cas(RUN_LEDGER_KEY, body, "application/json", if_none_match="*")
            else:
                storage.put_cas(RUN_LEDGER_KEY, body, "application/json", if_match=etag)
            return runs
        except CASConflict as exc:
            last = exc
            sleep(min(base_sleep * 2**attempt, max_sleep) * (0.5 + rng.random()))
    assert last is not None
    raise last


# ── kaggle CLI wrapper ───────────────────────────────────────────────────────────────────────


class KaggleCliError(RuntimeError):
    """The ``kaggle`` CLI failed or printed something we cannot interpret."""


@dataclass(frozen=True)
class QuotaSnapshot:
    """The GPU row of ``kaggle quota`` (the CLI prints hours with two decimals)."""

    used_seconds: float
    remaining_seconds: float
    total_seconds: float
    refresh_at: str = ""


Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]

_HOURS = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*h\s*$", re.IGNORECASE)
_STATUS_VALUE = re.compile(r'has status "([^"]+)"')
_STATUS_WORDS = (
    ("cancel", "cancelled"),
    ("error", "error"),
    ("fail", "error"),
    ("complete", "complete"),
    ("running", "running"),
    ("queued", "queued"),
    ("new_script", "queued"),
)


def _hours_to_seconds(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value) * 3600.0
    match = _HOURS.match(str(value))
    return float(match.group(1)) * 3600.0 if match else None


def parse_quota(text: str) -> QuotaSnapshot | None:
    """Parse ``kaggle quota --format json`` (a list of ``{resource, used, remaining, total,
    refreshAt}``). Returns the GPU row, or ``None`` when absent or unreadable."""
    try:
        rows = json.loads(text)
    except ValueError:
        return None
    if isinstance(rows, dict):
        rows = [rows]
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or str(row.get("resource", "")).upper() != "GPU":
            continue
        used = _hours_to_seconds(row.get("used"))
        remaining = _hours_to_seconds(row.get("remaining"))
        total = _hours_to_seconds(row.get("total"))
        if used is None or remaining is None or total is None:
            return None
        return QuotaSnapshot(used, remaining, total, str(row.get("refreshAt") or ""))
    return None


def parse_status(text: str) -> str:
    """Normalise ``kaggle kernels status`` output to queued/running/complete/error/cancelled."""
    # Read only the quoted value of `<ref> has status "<value>"`: the kernel reference and the
    # failure message can contain words like "complete" or "error" of their own.
    match = _STATUS_VALUE.search(text)
    lowered = (match.group(1) if match else text).lower()
    for word, status in _STATUS_WORDS:
        if word in lowered:
            return status
    return "unknown"


def spendable_seconds(
    *, ledger_spendable_seconds: float, quota: QuotaSnapshot | None, reserve_seconds: float
) -> float:
    """Quota seconds a new run may plan: the tighter of our ledger and Kaggle's own remaining
    quota minus a reserve. Without a quota reading the ledger alone applies."""
    spendable = max(0.0, ledger_spendable_seconds)
    if quota is not None:
        spendable = min(spendable, max(0.0, quota.remaining_seconds - reserve_seconds))
    return spendable


def _default_runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - argv list, no shell, fixed executable
        list(args), capture_output=True, text=True, timeout=300, check=False, env=os.environ.copy()
    )


class KaggleCli:
    """The four ``kaggle`` commands the control plane needs. Auth comes from ``KAGGLE_API_TOKEN``
    in the environment; tests inject ``runner``."""

    def __init__(self, runner: Runner | None = None, executable: str = "kaggle") -> None:
        self._run = runner or _default_runner
        self._exe = executable

    def _call(self, *args: str) -> str:
        try:
            done = self._run([self._exe, *args])
        except subprocess.TimeoutExpired as exc:
            raise KaggleCliError(f"kaggle {args[0]} timed out after {exc.timeout:.0f}s") from exc
        if done.returncode != 0:
            tail = (done.stderr or done.stdout or "").strip()[-400:]
            raise KaggleCliError(f"kaggle {args[0]} failed (exit {done.returncode}): {tail}")
        return done.stdout or ""

    def quota(self) -> QuotaSnapshot | None:
        try:
            return parse_quota(self._call("quota", "--format", "json"))
        except KaggleCliError:
            return None  # callers fall back to the ledger alone

    def push(self, folder: Path, *, timeout_seconds: int, accelerator: str = ACCELERATOR) -> str:
        return self._call(
            "kernels",
            "push",
            "-p",
            str(folder),
            "-t",
            str(int(timeout_seconds)),
            "--accelerator",
            accelerator,
        )

    def status(self, kernel_ref: str) -> str:
        return parse_status(self._call("kernels", "status", kernel_ref))

    def output(self, kernel_ref: str, folder: Path) -> str:
        return self._call("kernels", "output", kernel_ref, "-p", str(folder))


# ── kernel directory ─────────────────────────────────────────────────────────────────────────

MANIFEST_PLACEHOLDER = "__CITYPODS_MANIFEST_B64__"


def embed_manifest(script_template: str, manifest: dict[str, Any], *, ingest_url: str, token: str):
    """Return the kernel script with the manifest (plus ingest URL and token) embedded as base64,
    so no secret ever sits in a plain-text file that could be logged."""
    if MANIFEST_PLACEHOLDER not in script_template:
        raise ValueError("kernel script template has no manifest placeholder")
    payload = dict(manifest, ingest={"url": ingest_url.rstrip("/"), "token": token})
    encoded = base64.b64encode(json.dumps(payload, sort_keys=True).encode()).decode()
    return script_template.replace(MANIFEST_PLACEHOLDER, encoded)


def write_kernel_dir(
    folder: Path, *, kernel_id: str, title: str, script_source: str, code_file: str = "run.py"
) -> Path:
    """Write ``kernel-metadata.json`` + the script for a private, GPU, internet-enabled script
    kernel. ``kernel_id`` is ``<owner>/<slug>``; the title must slugify to the same slug."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / code_file).write_text(script_source)
    metadata = {
        "id": kernel_id,
        "title": title,
        "code_file": code_file,
        "language": "python",
        "kernel_type": "script",
        "is_private": "true",
        "enable_gpu": "true",
        "enable_tpu": "false",
        "enable_internet": "true",
        "machine_shape": ACCELERATOR,
        "dataset_sources": [],
        "competition_sources": [],
        "kernel_sources": [],
        "model_sources": [],
    }
    path = folder / "kernel-metadata.json"
    path.write_text(json.dumps(metadata, indent=2) + "\n")
    return path


def now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).astimezone(UTC).isoformat()
