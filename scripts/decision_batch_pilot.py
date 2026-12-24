"""Admit, reconcile and inspect the fenced Karpo Cloud Run decision batches (review/59)."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import math
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin
from uuid import uuid4
from zoneinfo import ZoneInfo

from citypods.judging.decision_batch_cloud import CloudRunLauncher, GCSObjectStore
from citypods.judging.decision_batch_transport import (
    KARPO_MAX_LAUNCHES_PER_DAY,
    KarpoSubmissionRejected,
    collect,
    fence_unreserved_karpo,
    finalize_karpo,
    karpo_launches_on,
    migrate_admission_v2,
    monthly_cap_microdollars,
    observe_karpo_execution,
    put_chunk,
)

# Per-launch input bytes. Packets are ~160 KB; the planner's one-hour task timeout and the image's
# 5,000-question ceiling (workers/decision-batch/run_batch.py) are what normally bind.
KARPO_LAUNCH_MAX_BYTES = 32 * 1024 * 1024
# Must equal the worker's MAX_ROWS: launch planning and result collection both use it.
KARPO_MAX_QUESTIONS = 5000
LIMITS = {
    "max_rows": KARPO_MAX_QUESTIONS,
    "max_bytes": 32 * 1024 * 1024,
    "max_estimated_tokens": 8_000_000,
}
KARPO_SMOKE_IDS = (
    "subj-0b32787cf7b78ac0a5b43a3a",
    "subj-0c765cbedee962c4c3f3605c",
    "subj-1253630d0db42275ee305eff",
    "subj-131512f93586886bf5b3b696",
)


def _karpo_canary_packets(model: str, stage: str) -> list[dict]:
    """Build deterministic, gold-free canary payloads from the frozen tag holdout."""
    from citypods.gpu_launch.planner import estimate_padded_tokens
    from citypods.judging.backends import Item, KarpoBackend, Packet
    from citypods.judging.decision_batch import canonical_json, native_request
    from citypods.judging.open_weight_eval import build_requests, load_manifest
    from citypods.judging.tag_task import SUPPORTED
    from citypods.judging.tasks import Subject, make_evidence

    if model not in ("karpo-9b-fp8", "karpo-12b-fp8") or stage not in ("smoke", "envelope"):
        raise ValueError("invalid Karpo canary model or stage")
    manifest = load_manifest()
    requests = build_requests(manifest, "holdout")
    tags = {row["id"]: row for row in manifest["tags"] if row["split"] == "holdout"}
    identities = KARPO_SMOKE_IDS if stage == "smoke" else sorted(tags)
    items = []

    def payloads(selected):
        result = []
        width = 1 if stage == "envelope" else 32
        for start in range(0, len(selected), width):
            packet = Packet("judge:anchor", "anchor", model, tuple(selected[start : start + width]))
            job = KarpoBackend().build(packet)
            result.append(
                {
                    "model": model,
                    "systemone": job.inputs["systemone"],
                    "stream": False,
                    "karpo": job.inputs["karpo"],
                    "max_tokens": job.inputs["max_tokens"],
                }
            )
        return result

    for identity in identities:
        row = tags[identity]
        request = requests[f"tags/{identity}"]
        if request["questions"]["supported"]["instructions"] != SUPPORTED.instruction:
            raise ValueError("frozen tag rubric differs from the anchor")
        subject = Subject("tag", identity, row["uid"], None, None, {})
        item = Item(SUPPORTED, "T1", make_evidence("T1", request["state"]), (subject,))
        candidate = [*items, item]
        packets = payloads(candidate)
        rendered = [
            canonical_json(native_request(value))
            for packet in packets
            for value in packet["karpo"]["rows_by_qid"].values()
        ]
        if (
            len(candidate) > 128
            or sum(len(canonical_json(p).encode("utf-8")) for p in packets) > 2_621_440
            or estimate_padded_tokens(map(len, rendered)) > 163_840
        ):
            break
        items = candidate
    result = payloads(items)
    if stage == "smoke" and (len(items) != 4 or len(result) != 1):
        raise ValueError("smoke fixtures did not fit")
    # The smoke drill deliberately exercises two two-question packets.
    if stage == "smoke":
        result = payloads(items[:2]) + payloads(items[2:])
    elif len(result) != 128:
        raise ValueError("128-job envelope fixtures did not fit")
    return result


def _active_windows(now: datetime) -> set[str]:
    # Cover both month boundaries even when the selected launch mode provisions later.
    times = (now, now + timedelta(hours=24))
    return {
        "canary",
        *(
            stamp.astimezone(zone).strftime("%Y-%m")
            for stamp in times
            for zone in (UTC, ZoneInfo("America/Los_Angeles"))
        ),
    }


def _karpo_active_windows(now: datetime, mode: str) -> set[str]:
    """Reserve every UTC and billing-zone month a delayed execution could touch."""
    if now.tzinfo is None or now.utcoffset() is None or mode not in ("canary", "live"):
        raise ValueError("Karpo windows require an aware time and a valid mode")
    instant = now.astimezone(UTC)
    months = {
        stamp.astimezone(zone).strftime("%Y-%m")
        for stamp in (instant, instant + timedelta(hours=24))
        for zone in (UTC, ZoneInfo("America/Los_Angeles"))
    }
    return months | ({"karpo-canary"} if mode == "canary" else set())


def _karpo_ancillary_projection() -> int:
    raw = os.environ.get("DECISION_BATCH_ANCILLARY_MICRODOLLARS", "")
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError("verified Karpo ancillary projection is missing or invalid")
    value = int(raw)
    if value > 8_000_000:
        raise ValueError("Karpo ancillary projection exceeds the monthly cap")
    return value


def _karpo_bridge_post(action: str, body: dict, *, session=None) -> dict:
    """Call only a fixed bridge operation using its distinct protected bearer."""
    import requests

    from citypods.security import validate_source_url

    if action not in ("seed-canary", "claim", "status", "settle", "inspect"):
        raise ValueError("invalid decision batch bridge operation")
    base = os.environ.get("LLM_DISPATCH_V2_URL", "")
    token = os.environ.get("DECISION_BATCH_BRIDGE_TOKEN", "")
    if not token or any(char.isspace() for char in token):
        raise ValueError("decision batch bridge token is missing or invalid")
    validate_source_url(base)
    url = urljoin(base.rstrip("/") + "/", f"v2/decision-batches:{action}")
    response = (session or requests).post(
        url,
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
        allow_redirects=False,
    )
    if not 200 <= response.status_code < 300:
        detail = " ".join(response.text.split())[:240]
        raise RuntimeError(f"decision batch bridge returned HTTP {response.status_code}: {detail}")
    result = response.json()
    if not isinstance(result, dict):
        raise ValueError("invalid decision batch bridge response")
    return result


def _karpo_export_claim(model: str, mode: str) -> dict:
    """Export a fenced claim in bounded pages and reject changing membership."""
    packets = []
    claim = None
    offset = 0
    total = None
    while True:
        response = _karpo_bridge_post(
            "claim", {"schema_version": 1, "model": model, "mode": mode, "offset": offset}
        )
        if response.get("status") != "claimed":
            if offset:
                raise ValueError("Karpo claim changed during export")
            return response
        page = response.get("claim")
        page_total = response.get("total")
        if (
            not isinstance(page, dict)
            or type(page_total) is not int
            or not 1 <= page_total <= 256
            or response.get("offset") != offset
            or not isinstance(page.get("packets"), list)
            or len(page["packets"]) != min(16, page_total - offset)
        ):
            raise ValueError("invalid Karpo claim page")
        header = {key: value for key, value in page.items() if key != "packets"}
        if claim is not None and (header != claim or page_total != total):
            raise ValueError("Karpo claim changed during export")
        claim, total = header, page_total
        packets.extend(page["packets"])
        offset += len(page["packets"])
        if offset == total:
            return {"status": "claimed", "claim": {**claim, "packets": packets}}


def _karpo_seed_canary(model: str, stage: str, variant: str | None = None) -> None:
    """Seed pinned canary jobs in bounded, repeatable pages.

    Job ids derive from model, stage and packet index, so a finished canary can never run again
    on a rebuilt image. A ``variant`` adds a short run label to the ids (the fixtures and their
    digests do not change), which seeds a fresh set beside the earlier rows."""
    if variant is not None and not re.fullmatch(r"[a-z0-9]{1,16}", variant):
        raise ValueError("invalid Karpo canary variant")
    from citypods.judging.decision_batch import canonical_json

    packets = _karpo_canary_packets(model, stage)
    digests = [hashlib.sha256(canonical_json(packet).encode()).hexdigest() for packet in packets]
    for offset in range(0, len(packets), 16):
        result = _karpo_bridge_post(
            "seed-canary",
            {
                "schema_version": 1,
                "model": model,
                "stage": stage,
                "offset": offset,
                "digests": digests,
                "packets": packets[offset : offset + 16],
                **({"variant": variant} if variant else {}),
            },
        )
        if result.get("rejected") or len(result.get("accepted", [])) != len(
            packets[offset : offset + 16]
        ):
            raise ValueError("Karpo canary seed was rejected")


def _karpo_finish_pages(operation: dict, packets: list[dict]) -> dict:
    """Stage immutable output pages and atomically settle once all are complete."""
    ordered = sorted(packets, key=lambda packet: packet["job_id"])
    for offset in range(0, len(ordered), 16):
        result = _karpo_bridge_post(
            "settle",
            {
                **operation,
                "action": "finish_page",
                "offset": offset,
                "packets": ordered[offset : offset + 16],
            },
        )
        if result.get("status") not in ("applied", "replay") or not result.get("completed"):
            raise ValueError("Karpo result page was not completed")
    return _karpo_bridge_post("settle", {**operation, "action": "finish_pages"})


def _karpo_launcher(model: str) -> CloudRunLauncher:
    from citypods.gpu_launch.profiles import GPU_CLASSES

    names = {
        "karpo-9b-fp8": "citypods-karpo-9b-fp8-l4",
        "karpo-12b-fp8": "citypods-karpo-12b-fp8-l4",
    }
    if model not in names:
        raise ValueError("invalid Karpo model")
    configured_job = os.environ.get("CITYPODS_BATCH_JOB", "")
    match = re.fullmatch(
        r"projects/([a-z0-9-]+)/locations/([a-z0-9-]+)/jobs/[a-z0-9-]+", configured_job
    )
    if not match:
        raise ValueError("configured Cloud Run project is missing or invalid")
    region = GPU_CLASSES["L4_KARPO"].region
    return CloudRunLauncher(
        f"projects/{match.group(1)}/locations/{region}/jobs/{names[model]}",
        _access_token,
    )


def _karpo_deployment(model: str) -> tuple[CloudRunLauncher, dict]:
    """Verify the Job against independently protected model and runtime identity pins."""
    from citypods.gpu_launch.profiles import GPU_CLASSES
    from citypods.judging.karpo_stream import validate_manifest

    if model not in ("karpo-9b-fp8", "karpo-12b-fp8"):
        raise ValueError("invalid Karpo model")
    # The pin is read from the Job itself, which only the deployer may change. The image
    # workflow rewrites it on every rebuild, so there is no second copy to fall out of date.
    launcher = _karpo_launcher(model)
    pin = launcher.deployment_pin()
    required = {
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
    if (
        not isinstance(pin, dict)
        or set(pin) != required
        or pin.get("model") != model
        or pin.get("checkpoint") != revisions[model]
        or pin.get("recipe") != "karpo-tag-v1"
        or pin.get("gpu") != "L4"
        or not isinstance(pin.get("image_digest"), str)
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", pin["image_digest"])
        or not isinstance(pin.get("lock_sha256"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", pin["lock_sha256"])
        or not isinstance(pin.get("manifest_sha256"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", pin["manifest_sha256"])
        or type(pin.get("manifest_generation")) is not int
        or pin["manifest_generation"] <= 0
        or not isinstance(pin.get("manifest_bucket"), str)
        or not pin["manifest_bucket"]
        or not isinstance(pin.get("manifest_key"), str)
        or not pin["manifest_key"]
    ):
        raise ValueError("trusted Karpo deployment pin is incomplete or invalid")
    lock = Path(__file__).resolve().parents[1] / "constraints" / "decision-gpu.txt"
    if hashlib.sha256(lock.read_bytes()).hexdigest() != pin["lock_sha256"]:
        # Not a launch blocker: the running image is still the pinned one. The image job in
        # decision-batch.yml rebuilds it.
        print(f"::warning::{model} image was built from an older dependency lock", file=sys.stderr)
    store = GCSObjectStore(pin["manifest_bucket"], _access_token)
    obj = store.get(pin["manifest_key"], pin["manifest_generation"])
    if (
        obj is None
        or obj[1] != pin["manifest_generation"]
        or hashlib.sha256(obj[0]).hexdigest() != pin["manifest_sha256"]
    ):
        raise ValueError("trusted Karpo weight manifest differs from the deployment pin")
    manifest = json.loads(obj[0])
    validate_manifest(manifest)
    if manifest.get("revision") != pin["checkpoint"]:
        raise ValueError("trusted Karpo weight manifest has a different checkpoint")
    service_account = os.environ.get("DECISION_BATCH_KARPO_RUNTIME_SA", "")
    if not re.fullmatch(r"[a-z0-9-]+@[a-z0-9-]+\.iam\.gserviceaccount\.com", service_account):
        raise ValueError("trusted Karpo runtime service account is missing or invalid")
    launcher.verify_job(
        pin.get("image_digest", ""),
        GPU_CLASSES["L4_KARPO"],
        deployment_pin=pin,
        service_account=service_account,
    )
    return launcher, pin


def _plan_karpo_claim(
    claim: dict, weights_sha256: str, *, max_questions: int = KARPO_MAX_QUESTIONS
) -> dict:
    """Validate packet identities and retain the largest bounded FIFO prefix."""
    from citypods.compute.llm import _dispatch_request_digest
    from citypods.compute.llm_policy import LLMRequestPolicy
    from citypods.gpu_launch.planner import estimate_padded_tokens
    from citypods.judging.backends import KARPO_QUESTIONS
    from citypods.judging.decision_batch import canonical_json, native_request

    model = claim.get("model")
    route = {
        "karpo-9b-fp8": "cloud_run_karpo_9b_fp8",
        "karpo-12b-fp8": "cloud_run_karpo_12b_fp8",
    }.get(model)
    packets = claim.get("packets")
    if (
        route is None
        or claim.get("mode") not in ("canary", "live")
        or not isinstance(claim.get("claim_id"), str)
        or not isinstance(claim.get("utc_day"), str)
        or not isinstance(weights_sha256, str)
        or not re.fullmatch(r"[a-f0-9]{64}", weights_sha256)
        or not isinstance(packets, list)
        or not 1 <= len(packets) <= 256
    ):
        raise ValueError("invalid Karpo claim")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", claim["claim_id"]):
        raise ValueError("invalid Karpo claim identity")
    try:
        if datetime.strptime(claim["utc_day"], "%Y-%m-%d").strftime("%Y-%m-%d") != claim["utc_day"]:
            raise ValueError
    except ValueError:
        raise ValueError("invalid Karpo claim day") from None
    identities = [packet.get("job_id") if isinstance(packet, dict) else None for packet in packets]
    if any(
        not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
        for value in identities
    ) or len(set(identities)) != len(identities):
        raise ValueError("invalid or duplicate Karpo packet identity")
    rows, bindings, rejected, deferred = {}, [], [], []
    used_bytes = used_questions = 0
    retained = []
    policy = LLMRequestPolicy(allowed_route_ids=(route,))
    for index, packet in enumerate(packets):
        job_id = packet["job_id"]
        payload = packet.get("payload")
        if (
            set(packet) != {"job_id", "request_digest", "payload"}
            or not isinstance(payload, dict)
            or payload.get("model") != model
            or _dispatch_request_digest(payload, policy) != packet["request_digest"]
        ):
            raise ValueError("Karpo packet metadata or request digest mismatch")
        try:
            raw = canonical_json(payload).encode("utf-8")
            karpo = payload.get("karpo")
            typed = payload.get("systemone")
            if (
                len(raw) > 256 * 1024
                or not isinstance(karpo, dict)
                or set(karpo) != {"schema_version", "rows_by_qid"}
                or type(karpo.get("schema_version")) is not int
                or karpo["schema_version"] != 1
                or not isinstance(karpo.get("rows_by_qid"), dict)
                or not isinstance(typed, dict)
                or typed.get("state") != {}
                or not isinstance(typed.get("questions"), dict)
            ):
                raise ValueError("invalid packet")
            questions = karpo["rows_by_qid"]
            if not 1 <= len(questions) <= 32 or set(questions) != set(typed["questions"]):
                raise ValueError("question coverage mismatch")
            additions, question_bindings = {}, {}
            for qid, row in questions.items():
                if not isinstance(qid, str) or not qid or len(qid) > 512:
                    raise ValueError("invalid question identity")
                native = native_request(row)
                question = row["question"]
                expected = {
                    "type": question["type"],
                    "instructions": f"{question['instructions']}\n\n{native['state']}",
                    "criteria": question["criteria"] if question["type"] == "score" else {},
                }
                if (
                    KARPO_QUESTIONS.get((row.get("task"), row.get("question_id")))
                    != question.get("type")
                    or row.get("tier") != "T1"
                    or typed["questions"][qid] != expected
                ):
                    raise ValueError("unsupported question")
                item_id = row["item_id"]
                existing = rows.get(item_id) or additions.get(item_id)
                if existing is not None and canonical_json(existing) != canonical_json(row):
                    raise ValueError("conflicting item identity")
                additions[item_id] = row
                question_bindings[qid] = {
                    "item_id": item_id,
                    "evidence_digest": row["evidence_digest"],
                }
            combined = {**rows, **additions}
            estimate = estimate_padded_tokens(
                len(canonical_json(native_request(row))) for row in combined.values()
            )
            if (
                used_questions + len(questions) > max_questions
                or used_bytes + len(raw) > KARPO_LAUNCH_MAX_BYTES
                or estimate > 8_000_000
            ):
                deferred = [remaining.get("job_id") for remaining in packets[index:]]
                break
            rows.update(additions)
            used_questions += len(questions)
            used_bytes += len(raw)
            retained.append(job_id)
            bindings.append(
                {
                    "job_id": job_id,
                    "request_digest": packet["request_digest"],
                    "questions": question_bindings,
                }
            )
        except (KeyError, TypeError, ValueError):
            rejected.append({"job_id": job_id, "reason": "invalid_or_oversize_packet"})
    return {
        "settings": {
            "schema_version": 1,
            "claim_id": claim["claim_id"],
            "utc_day": claim["utc_day"],
            "model": model,
            "mode": claim["mode"],
            "recipe": "karpo-tag-v1",
            "weights_sha256": weights_sha256,
            "bindings": sorted(bindings, key=lambda binding: binding["job_id"]),
        },
        "rows": [rows[key] for key in sorted(rows)],
        "retain": retained,
        "rejected": rejected,
        "deferred": deferred,
    }


def _fit_karpo_claim(
    claim: dict,
    weights_sha256: str,
    *,
    reservation_limit: int | None = None,
    max_questions: int = KARPO_MAX_QUESTIONS,
):
    """Find the largest validated FIFO prefix that fits one qualified L4 launch."""
    from citypods.gpu_launch.planner import NoFeasibleGpu, estimate_padded_tokens, plan_launch
    from citypods.gpu_launch.profiles import load_profiles
    from citypods.judging.decision_batch import canonical_json, native_request

    profile = load_profiles()[claim["model"]]
    original = claim["packets"]

    def candidate(planned):
        if not planned["retain"]:
            return None
        tokens = estimate_padded_tokens(
            len(canonical_json(native_request(row))) for row in planned["rows"]
        )
        try:
            launch = plan_launch(
                profile,
                tokens,
                karpo=True,
                karpo_mode=claim["mode"],
                allow_estimated=claim["mode"] == "canary",
            )
            if (
                reservation_limit is None
                or launch.chosen.reservation_microdollars <= reservation_limit
            ):
                return launch
        except NoFeasibleGpu:
            pass
        return None

    planned = _plan_karpo_claim(claim, weights_sha256, max_questions=max_questions)
    launch = candidate(planned)
    if launch or not planned["retain"]:
        return planned, launch
    # Token volume and reservation are monotonic over a FIFO prefix. Binary search avoids
    # repeatedly revalidating hundreds of packets one at a time when budget is tight.
    last = planned["retain"][-1]
    high = next(i for i, packet in enumerate(original) if packet["job_id"] == last)
    low, best = 1, None
    while low <= high:
        count = (low + high) // 2
        prefix = _plan_karpo_claim(
            {**claim, "packets": original[:count]}, weights_sha256, max_questions=max_questions
        )
        if not prefix["retain"]:
            low = count + 1
            continue
        launch = candidate(prefix)
        if launch:
            best = (prefix, launch)
            low = count + 1
        else:
            high = count - 1
    return best if best else (planned, None)


def _karpo_budget_headroom(store, mode: str, now: datetime, ancillary: int) -> tuple[int, dict]:
    """Conservatively size against a snapshot; the reservation CAS rechecks it atomically."""
    obj = store.get("dispatch/admission.json")
    if obj is None:
        raise ValueError("schema 2 admission ledger is required")
    state = json.loads(obj[0])
    if not isinstance(state, dict) or state.get("schema_version") != 2:
        raise ValueError("schema 2 admission ledger is required")
    spent = state.get("spent")
    attempts = state.get("reservations_by_attempt")
    slots = state.get("outstanding_by_model")
    if not all(isinstance(value, dict) for value in (spent, attempts, slots)):
        raise ValueError("invalid Karpo admission ledger")
    if any(attempt_id not in attempts for attempt_id in slots.values()):
        raise ValueError("unresolved Karpo allocation is unknown")
    windows = _karpo_active_windows(now, mode)
    remaining = []
    allowances = {}
    for window in windows:
        used = spent.get(window, 0)
        if type(used) is not int or used < 0:
            raise ValueError("invalid Karpo spent amount")
        projections = [ancillary]
        for attempt_id, attempt in attempts.items():
            if not isinstance(attempt, dict):
                raise ValueError("invalid Karpo attempt")
            allocations = attempt.get("allocations", {})
            carry = attempt.get("carry_allocations", {})
            if not isinstance(allocations, dict) or not isinstance(carry, dict):
                raise ValueError("invalid Karpo allocations")
            applies = window in allocations or window in carry
            if window != "karpo-canary" and attempt_id in slots.values() and not applies:
                amounts = {v for key, v in allocations.items() if key != "karpo-canary"}
                if len(amounts) != 1 or any(type(v) is not int or v <= 0 for v in amounts):
                    raise ValueError("unresolved Karpo allocation is unknown")
                used += amounts.pop()
                applies = True
            if applies or (window == "karpo-canary" and attempt.get("mode") == "canary"):
                value = attempt.get("ancillary_microdollars")
                if type(value) is not int or value < 0:
                    raise ValueError("Karpo ancillary projection is unknown")
                projections.append(value)
        allowance = (
            4_000_000 - max(projections)
            if window == "karpo-canary"
            else monthly_cap_microdollars(window) - max(2_000_000, *projections)
        )
        allowances[window] = max(0, allowance)
        remaining.append(max(0, allowance - used))
    return min(remaining), allowances


def _check_karpo_grade(result: dict, levels: int) -> None:
    """Validate one successful ``score`` result: a distribution over the levels and its mean."""
    answer = result.get("answer")
    keys = {str(index) for index in range(levels)}
    probabilities = answer.get("probabilities") if isinstance(answer, dict) else None
    level = answer.get("expected_level") if isinstance(answer, dict) else None
    if (
        set(result) - {"input_tokens"} != {"schema_version", "item_id", "status", "answer"}
        or not isinstance(answer, dict)
        or answer.get("type") != "score"
        or not isinstance(probabilities, dict)
        or set(probabilities) != keys
        or any(
            isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1
            for value in [*probabilities.values()]
        )
        or isinstance(level, bool)
        or not isinstance(level, (int, float))
        or not 0 <= level <= levels - 1
    ):
        raise ValueError("invalid Karpo grade")


def _karpo_collect_packets(
    store, receipt_id: str, manifest_id: str, attempt_id: str, execution: str
):
    """Verify the immutable receipt and map v1 item results back to original packet qids."""
    from citypods.judging.decision_batch import native_request
    from citypods.judging.decision_batch_transport import _load_chunks

    def parse(data):
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate JSON key")
                result[key] = value
            return result

        return json.loads(
            data,
            object_pairs_hook=unique,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite JSON")),
        )

    if (
        not re.fullmatch(r"[a-f0-9]{64}", receipt_id)
        or not re.fullmatch(r"[a-f0-9]{64}", manifest_id)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", attempt_id)
        or not isinstance(execution, str)
        or "/executions/" not in execution
    ):
        raise ValueError("invalid Karpo receipt identity")
    receipt_obj = store.get(f"receipts/{receipt_id}.json")
    manifest_obj = store.get(f"manifests/{manifest_id}.json")
    if (
        receipt_obj is None
        or hashlib.sha256(receipt_obj[0]).hexdigest() != receipt_id
        or manifest_obj is None
        or hashlib.sha256(manifest_obj[0]).hexdigest() != manifest_id
    ):
        raise ValueError("missing or corrupt receipt or manifest")
    receipt, manifest = parse(receipt_obj[0]), parse(manifest_obj[0])
    if (
        not isinstance(receipt, dict)
        or set(receipt)
        != {
            "schema_version",
            "manifest_id",
            "attempt_id",
            "completion_generation",
            "completion_sha256",
            "output",
        }
        or type(receipt.get("schema_version")) is not int
        or receipt.get("schema_version") != 1
        or receipt.get("manifest_id") != manifest_id
        or receipt.get("attempt_id") != attempt_id
    ):
        raise ValueError("Karpo receipt identity mismatch")
    prefix = f"attempts/{manifest_id}/{attempt_id}"
    completion = store.get(f"{prefix}/completion.json", receipt["completion_generation"])
    if (
        completion is None
        or completion[1] != receipt["completion_generation"]
        or hashlib.sha256(completion[0]).hexdigest() != receipt["completion_sha256"]
    ):
        raise ValueError("Karpo completion mismatch")
    completion_data = parse(completion[0])
    output = receipt.get("output")
    if (
        not isinstance(output, dict)
        or set(output) != {"key", "generation", "sha256", "count"}
        or type(output.get("generation")) is not int
        or output["generation"] <= 0
        or type(output.get("count")) is not int
        or not 1 <= output["count"] <= KARPO_MAX_QUESTIONS
        or not isinstance(output.get("sha256"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", output["sha256"])
        or not isinstance(completion_data, dict)
        or type(completion_data.get("schema_version")) is not int
        or completion_data.get("schema_version") != 1
        or completion_data.get("manifest_id") != manifest_id
        or completion_data.get("attempt_id") != attempt_id
        or output.get("key") != f"{prefix}/result.jsonl.gz"
        or completion_data.get("execution_id") != execution.rsplit("/", 1)[-1]
        or completion_data.get("key") != output["key"]
        or completion_data.get("generation") != output.get("generation")
        or completion_data.get("sha256") != output.get("sha256")
        or completion_data.get("count") != output.get("count")
    ):
        raise ValueError("Karpo receipt execution or output mismatch")
    claim = store.get(f"{prefix}/claim.json")
    if claim is None or parse(claim[0]) != {
        "schema_version": 1,
        "manifest_id": manifest_id,
        "attempt_id": attempt_id,
        "execution_id": execution.rsplit("/", 1)[-1],
    }:
        raise ValueError("Karpo execution claim mismatch")
    blob = store.get(output["key"], output["generation"])
    if (
        blob is None
        or blob[1] != output["generation"]
        or hashlib.sha256(blob[0]).hexdigest() != output["sha256"]
    ):
        raise ValueError("Karpo output generation or digest mismatch")
    with gzip.GzipFile(fileobj=io.BytesIO(blob[0])) as stream:
        expanded = stream.read(64 * 1024 * 1024 + 1)
    if len(expanded) > 64 * 1024 * 1024:
        raise ValueError("Karpo output exceeds limit")
    results = [parse(line) for line in expanded.splitlines()]
    rows = _load_chunks(store, manifest["chunks"])
    for row in rows:
        native_request(row)
    expected = {row["item_id"] for row in rows}
    rows_by_id = {row["item_id"]: row for row in rows}
    if manifest.get("item_ids") != [row["item_id"] for row in rows]:
        raise ValueError("Karpo manifest item IDs mismatch")
    by_id = {}
    for result in results:
        if (
            not isinstance(result, dict)
            or type(result.get("schema_version")) is not int
            or result.get("schema_version") != 1
            or result.get("item_id") not in expected
            or result["item_id"] in by_id
        ):
            raise ValueError("unknown or duplicate Karpo result")
        if (
            result.get("status") == "ok"
            and rows_by_id[result["item_id"]]["question"]["type"] == "score"
        ):
            _check_karpo_grade(result, len(rows_by_id[result["item_id"]]["question"]["criteria"]))
        elif result.get("status") == "ok":
            answer = result.get("answer")
            p = answer.get("noul") if isinstance(answer, dict) else None
            if (
                not isinstance(answer, dict)
                or not {"type", "noul"} <= set(answer) <= {"type", "noul", "confidence"}
                or not {"schema_version", "item_id", "status", "answer"} <= set(result)
                or set(result) - {"schema_version", "item_id", "status", "answer", "input_tokens"}
                or answer.get("type") != "noul"
                or isinstance(p, bool)
                or not isinstance(p, (int, float))
                or not math.isfinite(p)
                or not 0 <= p <= 1
            ):
                raise ValueError("invalid Karpo probability")
            confidence = answer.get("confidence")
            if "confidence" in answer and (
                isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
                or not math.isfinite(confidence)
                or not 0 <= confidence <= 1
            ):
                raise ValueError("invalid Karpo confidence")
            if "input_tokens" in result and (
                type(result["input_tokens"]) is not int or result["input_tokens"] < 0
            ):
                raise ValueError("invalid Karpo token count")
        elif result.get("status") not in ("invalid_input", "too_large", "retryable_error") or set(
            result
        ) != {"schema_version", "item_id", "status"}:
            raise ValueError("invalid Karpo result status")
        by_id[result["item_id"]] = result
    if set(by_id) != expected or len(results) != output.get("count"):
        raise ValueError("incomplete Karpo result coverage")
    settings = manifest.get("settings", {}).get("karpo", {})
    bindings = settings.get("bindings")
    if not isinstance(bindings, list) or not bindings:
        raise ValueError("missing Karpo packet bindings")
    packets, referenced, job_ids = [], set(), set()
    for binding in bindings:
        job_id, digest, questions = (
            binding["job_id"],
            binding["request_digest"],
            binding["questions"],
        )
        if (
            not isinstance(job_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or job_id in job_ids
            or not isinstance(questions, dict)
            or not questions
        ):
            raise ValueError("invalid Karpo packet binding")
        job_ids.add(job_id)
        answers, failures = {}, []
        for qid, entry in questions.items():
            item_id = entry["item_id"]
            if (
                not isinstance(qid, str)
                or not qid
                or len(qid) > 512
                or item_id not in by_id
                or entry.get("evidence_digest") != rows_by_id[item_id].get("evidence_digest")
            ):
                raise ValueError("unknown Karpo item binding")
            referenced.add(item_id)
            result = by_id[item_id]
            if result["status"] != "ok":
                failures.append(result["status"])
            else:
                answer = result["answer"]
                if answer["type"] == "score":
                    # The expected level, as the other judges report a grade, not the mode.
                    answers[qid] = {
                        "score": answer["expected_level"],
                        "probabilities": answer["probabilities"],
                    }
                else:
                    answers[qid] = {"noul": answer["noul"]}
        packet = {"job_id": job_id, "request_digest": digest}
        if failures:
            packet["error"] = f"decision_item_{sorted(failures)[0]}"
        else:
            packet["output"] = {"answers": answers}
        packets.append(packet)
    if referenced != expected:
        raise ValueError("Karpo binding coverage mismatch")
    return packets


def _karpo_release_bound(store, model: str, claim: dict) -> str:
    """Fence an unreserved bound attempt, then return its complete claim to the queue."""
    if claim.get("phase") != "bound" or claim.get("execution") is not None:
        raise ValueError("Karpo claim is not an unsubmitted bound claim")
    fence_unreserved_karpo(
        store, model=model, claim_id=claim.get("claim_id"), attempt_id=claim.get("attempt_id")
    )
    result = _karpo_bridge_post(
        "settle",
        {
            "schema_version": 1,
            "model": model,
            "claim_id": claim["claim_id"],
            "action": "release_unlaunched",
            "packets": {"retain": [], "rejected": []},
        },
    )
    if result.get("status") not in ("applied", "replay"):
        raise ValueError("Karpo unreserved release was not applied")
    return result["status"]


def _daily_limit_reached(store, model: str) -> bool:
    """Whether the ledger already records today's last allowed launch for ``model``.

    The reservation refuses another one, but only after the Worker has claimed (and would have to
    release) every queued job, rewriting their rows. Checking first keeps an extra tick a
    read-only no-op."""
    obj = store.get("dispatch/admission.json")
    if obj is None:
        return False
    state = json.loads(obj[0])
    if state.get("schema_version") != 2:
        return False
    day = datetime.now(UTC).date().isoformat()
    return karpo_launches_on(state, model, day) >= KARPO_MAX_LAUNCHES_PER_DAY


def _karpo_admit(store, model: str, mode: str) -> str:
    """Validate, fence, reserve and submit one claim, never retrying an ambiguous submit."""
    if _daily_limit_reached(store, model):
        return "daily_limit"
    from citypods.gpu_launch.launch import plan_and_launch
    from citypods.gpu_launch.planner import estimate_padded_tokens
    from citypods.gpu_launch.profiles import load_profiles
    from citypods.judging.decision_batch import canonical_json, native_request

    launcher, pin = _karpo_deployment(model)
    ancillary = _karpo_ancillary_projection()
    if mode == "canary" and ancillary > 3_240_000:
        raise ValueError("Karpo canary ancillary projection exceeds its authorized allocation")
    response = _karpo_export_claim(model, mode)
    if response.get("status") != "claimed":
        return response.get("status", "unknown")
    claim = response["claim"]
    status = _karpo_bridge_post("status", {"schema_version": 1, "model": model})
    header = status.get("claim") or {}
    if header.get("claim_id") != claim.get("claim_id") or claim.get("mode") != mode:
        raise ValueError("Karpo claim changed while exporting")
    if claim.get("utc_day") != datetime.now(UTC).date().isoformat():
        if header.get("phase") == "bound":
            _karpo_release_bound(store, model, header)
        elif header.get("phase") == "claimed":
            released = _karpo_bridge_post(
                "settle",
                {
                    "schema_version": 1,
                    "model": model,
                    "claim_id": claim["claim_id"],
                    "action": "release_unlaunched",
                    "packets": {"retain": [], "rejected": []},
                },
            )
            if released.get("status") not in ("applied", "replay"):
                raise ValueError("stale Karpo claim release was not applied")
        else:
            raise ValueError("stale Karpo claim is already submitted")
        return "day_changed"
    headroom, allowances = _karpo_budget_headroom(store, mode, datetime.now(UTC), ancillary)
    # An image built before the ceiling was raised (a failed rebuild) still stops at 1,000.
    max_questions = launcher.max_questions()
    batch, plan = _fit_karpo_claim(
        claim, pin["manifest_sha256"], reservation_limit=headroom, max_questions=max_questions
    )
    if header.get("phase") == "claimed":
        retain = batch["retain"] if plan else []
        if len(retain) != len(claim["packets"]) or batch["rejected"]:
            released = _karpo_bridge_post(
                "settle",
                {
                    "schema_version": 1,
                    "model": model,
                    "claim_id": claim["claim_id"],
                    "action": "release_unlaunched",
                    "packets": {"retain": retain, "rejected": batch["rejected"]},
                },
            )
            if released.get("status") not in ("applied", "replay"):
                raise ValueError("Karpo claim split was not applied")
        if not retain:
            _, unrestricted = _fit_karpo_claim(
                claim, pin["manifest_sha256"], max_questions=max_questions
            )
            return "budget_hold" if unrestricted else "no_feasible_work"
        attempt_id = uuid4().hex
    elif header.get("phase") == "bound":
        if not plan or len(batch["retain"]) != len(claim["packets"]) or batch["rejected"]:
            _karpo_release_bound(store, model, header)
            return "no_feasible_work"
        attempt_id = header["attempt_id"]
    else:
        raise ValueError("Karpo claim is not available for admission")

    limits = {
        "max_rows": KARPO_MAX_QUESTIONS,
        "max_bytes": KARPO_LAUNCH_MAX_BYTES,
        "max_estimated_tokens": 8_000_000,
    }
    chunk = put_chunk(store, batch["rows"], **limits)
    profile = load_profiles()[model]
    if profile.revision != pin["checkpoint"]:
        raise ValueError("Karpo profile checkpoint differs from the deployment")
    operation = {
        "schema_version": 1,
        "model": model,
        "claim_id": claim["claim_id"],
        "attempt_id": attempt_id,
    }

    def bind(manifest_id):
        if header.get("phase") == "bound" and header.get("manifest_id") != manifest_id:
            raise ValueError("resumed Karpo claim differs from its bound manifest")
        operation["manifest_id"] = manifest_id
        result = _karpo_bridge_post("settle", {**operation, "action": "bind_attempt"})
        if result.get("status") not in ("applied", "replay"):
            raise ValueError("Karpo attempt binding was not applied")

    karpo = {
        "model": model,
        "claim_id": claim["claim_id"],
        "utc_day": claim["utc_day"],
        "purpose": mode,
        "job": launcher.job,
        "image_digest": pin["image_digest"],
        "ancillary_microdollars": ancillary,
    }
    try:
        _, _, execution = plan_and_launch(
            store,
            {"L4_KARPO": launcher},
            chunks=[chunk],
            profile=profile,
            image_digest=pin["image_digest"],
            attempt_id=attempt_id,
            padded_tokens=estimate_padded_tokens(
                len(canonical_json(native_request(row))) for row in batch["rows"]
            ),
            windows=allowances,
            mode="delayed",
            karpo=True,
            karpo_mode=mode,
            allow_estimated=mode == "canary",
            karpo_settings=batch["settings"],
            karpo_reservation=karpo,
            karpo_pin=pin,
            karpo_service_account=os.environ["DECISION_BATCH_KARPO_RUNTIME_SA"],
            before_reserve=bind,
        )
    except KarpoSubmissionRejected:
        return _karpo_reconcile(store, model)
    except ValueError as error:
        if "manifest_id" in operation:
            _karpo_release_bound(store, model, {**operation, "phase": "bound", "execution": None})
        if claim["utc_day"] != datetime.now(UTC).date().isoformat():
            return "day_changed"
        if str(error) in (
            "allowance exhausted",
            "ancillary projection reduces execution allowance",
            "canary ancillary projection reduces execution allowance",
        ):
            return "budget_hold"
        raise
    observed = _karpo_bridge_post(
        "settle", {**operation, "action": "observe_execution", "execution": execution}
    )
    if observed.get("status") not in ("applied", "replay"):
        raise ValueError("Karpo execution observation was not applied")
    return "submitted"


KARPO_DELAYED_GPU_MICRODOLLARS_PER_S = 186.7
KARPO_DELAYED_CPU_MICRODOLLARS_PER_S = 12.6
KARPO_DELAYED_MEM_GIB_MICRODOLLARS_PER_S = 1.4


def _karpo_monitoring_cost_microdollars(
    launcher: CloudRunLauncher, execution: str
) -> tuple[int, dict[str, float]] | None:
    """Estimate gross delayed-job cost from Cloud Monitoring usage at the billed SKU rates.

    The rates match the us-east4 SKUs on the 2026-12-03..05 billing export (review/59 K4), so the
    estimate is used as is, without a buffer: the recurring $8 gross cap is the headroom.
    """
    getter = getattr(launcher, "karpo_execution_usage", None)
    usage = getter(execution) if callable(getter) else None
    if not usage:
        return None
    raw = (
        usage["billable_instance_seconds"] * KARPO_DELAYED_GPU_MICRODOLLARS_PER_S
        + usage["cpu_allocation_seconds"] * KARPO_DELAYED_CPU_MICRODOLLARS_PER_S
        + usage["memory_allocation_gib_seconds"] * KARPO_DELAYED_MEM_GIB_MICRODOLLARS_PER_S
    )
    if raw <= 0:
        return None
    return math.ceil(raw), usage


def _karpo_reconcile(store, model: str) -> str:
    """Reconcile one fenced slot without resubmitting an ambiguous attempt."""
    status = _karpo_bridge_post("status", {"schema_version": 1, "model": model})
    obj = store.get("dispatch/admission.json")
    if obj is None:
        return "idle" if status.get("status") == "idle" else "unreserved"
    state = json.loads(obj[0])
    if state.get("schema_version") != 2:
        if state.get("schema_version") == 1 and status.get("status") == "idle":
            return "idle"
        raise ValueError("Karpo reconciliation requires a migrated admission ledger")
    slot = state.get("outstanding_by_model", {}).get(model)
    claim = status.get("claim")
    if not claim:
        if slot:
            raise ValueError("Karpo ledger has an outstanding attempt without a claim")
        return "idle"
    if claim.get("phase") == "released" and not slot:
        return "idle"
    if not slot:
        if claim.get("phase") in ("claimed", "bound"):
            return "unreserved"
        finished = state.get("reservations_by_attempt", {}).get(claim.get("attempt_id"))
        if (
            isinstance(finished, dict)
            and finished.get("claim_id") == claim.get("claim_id")
            and finished.get("state") == claim.get("phase")
            and claim.get("phase") in ("finished", "failed")
        ):
            return "idle"
        raise ValueError("Karpo claim is missing its admission slot")
    attempt = state.get("reservations_by_attempt", {}).get(slot)
    if (
        not isinstance(attempt, dict)
        or attempt.get("model") != model
        or attempt.get("claim_id") != claim.get("claim_id")
        or attempt.get("manifest_id") != claim.get("manifest_id")
        or slot != claim.get("attempt_id")
    ):
        raise ValueError("Karpo claim and admission ledger differ")
    rejection = attempt.get("rejection")
    if rejection is not None:
        if (
            not isinstance(rejection, dict)
            or set(rejection) != {"http_status"}
            or type(rejection["http_status"]) is not int
            or rejection["http_status"] not in (400, 401, 403, 404, 409, 422)
            or attempt.get("execution") is not None
            or claim.get("execution") is not None
        ):
            raise ValueError("invalid Karpo submission rejection")
        operation = {
            "schema_version": 1,
            "model": model,
            "claim_id": claim["claim_id"],
            "attempt_id": slot,
            "manifest_id": attempt["manifest_id"],
            "action": "finish_failure",
            "rejection": rejection,
        }
        settled = _karpo_bridge_post("settle", operation)
        if settled.get("status") not in ("applied", "replay"):
            raise ValueError("Karpo rejection settlement was not applied")
        finalize_karpo(
            store,
            model=model,
            claim_id=claim["claim_id"],
            attempt_id=slot,
            manifest_id=attempt["manifest_id"],
            execution=None,
            receipt_id=None,
            settlement_status=settled["status"],
        )
        return "rejected"
    launcher = _karpo_launcher(model)
    execution = attempt.get("execution")
    if not execution:
        matches = launcher.matching_karpo_executions(attempt["manifest_id"], slot)
        if len(matches) != 1:
            return "ambiguous_submission"
        execution = matches[0]
        observe_karpo_execution(
            store,
            model=model,
            claim_id=claim["claim_id"],
            attempt_id=slot,
            manifest_id=attempt["manifest_id"],
            execution=execution,
        )
    if claim.get("execution") not in (None, execution):
        raise ValueError("Karpo execution identities differ")
    operation = {
        "schema_version": 1,
        "model": model,
        "claim_id": claim["claim_id"],
        "attempt_id": slot,
        "manifest_id": attempt["manifest_id"],
        "execution": execution,
    }
    if claim.get("phase") == "bound":
        observed = _karpo_bridge_post("settle", {**operation, "action": "observe_execution"})
        if observed.get("status") not in ("applied", "replay"):
            raise ValueError("Karpo execution fence was not applied")
    phase = claim.get("phase")
    terminal = (
        "succeeded"
        if phase == "finished"
        else "failed"
        if phase == "failed"
        else (launcher.karpo_execution_state(execution, attempt["manifest_id"], slot))
    )
    if terminal in ("pending", "running", "unknown"):
        return terminal
    if terminal == "succeeded":
        receipt = collect(store, attempt["manifest_id"], slot)
        packets = _karpo_collect_packets(store, receipt, attempt["manifest_id"], slot, execution)
        settled = _karpo_finish_pages({**operation, "receipt_id": receipt}, packets)
    elif terminal in ("failed", "cancelled"):
        receipt = None
        settled = _karpo_bridge_post("settle", {**operation, "action": "finish_failure"})
    else:
        return "unknown"
    if settled.get("status") not in ("applied", "replay"):
        raise ValueError("Karpo terminal settlement was not applied")
    reconciled = _karpo_monitoring_cost_microdollars(launcher, execution) if receipt else None
    actual_microdollars, usage_metrics = reconciled if reconciled else (None, None)
    finalize_karpo(
        store,
        model=model,
        claim_id=claim["claim_id"],
        attempt_id=slot,
        manifest_id=attempt["manifest_id"],
        execution=execution,
        receipt_id=receipt,
        settlement_status=settled["status"],
        actual_microdollars=actual_microdollars,
        usage_metrics=usage_metrics,
    )
    return terminal


def _attempt(store: GCSObjectStore, manifest: str, attempt: str) -> dict:
    state = store.get("dispatch/admission.json")
    active = json.loads(state[0]).get("outstanding") if state else None
    if not active or active["manifest_id"] != manifest or active["attempt_id"] != attempt:
        raise ValueError("expected the outstanding manifest and attempt")
    return active


def _access_token() -> str:
    process = subprocess.run(
        ["gcloud", "auth", "print-access-token", "--quiet"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    token = process.stdout.strip()
    if process.returncode or not token or any(char.isspace() for char in token):
        raise RuntimeError("could not obtain Google Cloud access token")
    return token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("karpo-tick")
    commands.add_parser("karpo-inspect")
    canary = commands.add_parser("karpo-canary")
    canary.add_argument("--model", choices=("karpo-9b-fp8", "karpo-12b-fp8"), required=True)
    canary.add_argument("--stage", choices=("smoke", "envelope"), required=True)
    canary.add_argument("--variant", help="run label (a-z0-9, up to 16) for a repeat canary")
    args = parser.parse_args(argv)

    if args.command == "karpo-inspect":
        # Read-only Worker diagnosis (review/59 runbook); needs no cloud credentials.
        for model in ("karpo-9b-fp8", "karpo-12b-fp8"):
            result = _karpo_bridge_post("inspect", {"schema_version": 1, "model": model})
            print(json.dumps({"karpo_inspect": result}, sort_keys=True))
        return 0
    token = _access_token()
    store = GCSObjectStore(os.environ["CITYPODS_BATCH_BUCKET"], lambda: token)
    if args.command in ("karpo-tick", "karpo-canary"):
        admission_enabled = (
            args.command == "karpo-canary"
            and os.environ.get("DECISION_BATCH_KARPO_CANARY_ENABLED") == "true"
        ) or (
            args.command == "karpo-tick"
            and os.environ.get("DECISION_BATCH_KARPO_LIVE_ENABLED") == "true"
        )
        if admission_enabled:
            migrate_admission_v2(store)
        models = ("karpo-9b-fp8", "karpo-12b-fp8")
        states = {}
        for model in models:
            try:
                states[model] = _karpo_reconcile(store, model)
            except Exception as error:
                states[model] = f"reconcile_error:{type(error).__name__}"
        if args.command == "karpo-canary":
            if os.environ.get("DECISION_BATCH_KARPO_CANARY_ENABLED") != "true":
                raise ValueError("Karpo canary is disabled")
            if states[args.model] in ("idle", "unreserved"):
                _karpo_seed_canary(args.model, args.stage, args.variant)
                states[args.model] = _karpo_admit(store, args.model, "canary")
                if states[args.model] == "day_changed":
                    states[args.model] = _karpo_admit(store, args.model, "canary")
        elif os.environ.get("DECISION_BATCH_KARPO_LIVE_ENABLED") == "true":
            for model in models:
                if states[model] not in ("idle", "unreserved"):
                    continue
                try:
                    states[model] = _karpo_admit(store, model, "live")
                    if states[model] == "day_changed":
                        states[model] = _karpo_admit(store, model, "live")
                except Exception as error:
                    states[model] = f"admission_error:{type(error).__name__}:{str(error)[:300]}"
        print(json.dumps({"decision_batches": states}, sort_keys=True))
    elif args.command == "status":
        state = store.get("dispatch/admission.json")
        print(state[0].decode() if state else "{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
