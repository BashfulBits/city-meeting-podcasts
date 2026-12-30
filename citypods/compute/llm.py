"""LiteLLM routing plus Instructor/Pydantic structured outputs for reserved LLM verbs.

Direct calls use Instructor for provider-mode selection, parsing, Pydantic validation, and one
bounded corrective retry.  The R10 Worker remains an asynchronous transport: it durably stores the
Pydantic-generated response format, and reconciliation validates the completed reply locally.
The v2 queue also supports one queue-owned corrective retry without changing a task's response
contract.

Every policy-bearing call that can't complete synchronously -- nothing eligible right now, a real
429 from the provider, or a genuinely in-flight dispatch to the R10 Worker -- returns the same
``JobHandle`` shape and is completed the same way: hold it (or don't -- see ``llm_deferred.py``)
and call ``reconcile()``/``run_inference()`` again later. The caller never needs to know which
transport or reason produced it.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast
from urllib.parse import urlencode, urljoin, urlsplit

import requests

from citypods.compute.base import Backend, InferenceJob, JobHandle, JobResult, Task
from citypods.compute.llm_budget import (
    block_route_until,
    exhaust_provider_daily_pool,
    load_llm_budget_cas,
    release_route_reservation,
    settle_route_reservation,
)
from citypods.compute.llm_deferred import (
    deferred_packet,
    look_up_deferred,
    needs_moments_replan,
    structural_recovery_context,
    terminal_failure_retry_allowed,
    terminal_recovery_generation,
    write_deferred,
)
from citypods.compute.llm_failure_class import (
    _is_upstream_400,
    _is_upstream_404,
    classify_provider_failure,
)
from citypods.compute.llm_lanes import PRODUCER_PURPOSES
from citypods.compute.llm_packing import (
    outcome_row,
    packet_facts,
    splittable,
    write_rows,
)
from citypods.compute.llm_policy import (
    DEFAULT_OUTPUT_TOKEN_MARGIN,
    ROUTE_CANDIDATES,
    ROUTE_REGISTRY,
    DeferredLLMRequest,
    LLMRequestPolicy,
    LLMRoute,
    PricingPolicy,
    QuotaPolicy,
    canonical_model,
    estimate_tokens,
    explicit_batch_route,
    restored_typed_inputs,
    route_output_tokens,
    route_reasoning_controls,
    route_request_params,
    typed_job_inputs,
)
from citypods.compute.llm_scheduler import (
    SelectionResult,
    _next_local_midnight,
    select_and_reserve,
    select_route,
)
from citypods.compute.llm_submission_telemetry import (
    job_descriptor,
    record_enqueue_outcomes,
    record_producer_observations,
)
from citypods.compute.llm_submission_telemetry import (
    record as record_submission_telemetry,
)
from citypods.compute.oversize_report import record_oversize
from citypods.compute.sse import (
    assemble_chat_stream,
    assemble_chat_stream_chunks,
    structured_reply_problem,
)
from citypods.compute.structured import ResponseModel, parse_structured_json, response_model
from citypods.compute.structured_shaping import messages_with_schema, shape_for_route
from citypods.compute.token_count import counts_by_model, typed_counts_by_model
from citypods.storage.s3 import b2_from_env

LLM_TASKS: frozenset[Task] = frozenset(
    {
        "summarize",
        "tag",
        "soundbite-select",
        "classify-civic-platforms",
        "agenda-item-extract",
        "agenda-chapter-locate",
        "moment-extraction",
        "judge",
        "chapter-title",
    }
)
TASK_VERSIONS: dict[Task, str] = {
    "summarize": "1",
    "tag": "1",
    "soundbite-select": "1",
    "classify-civic-platforms": "6",
    "agenda-item-extract": "1",
    "agenda-chapter-locate": "1",
    "moment-extraction": "1",
    "judge": "1",
    "chapter-title": "1",
}

TASK_PROMPTS: dict[Task, str] = {
    "summarize": "Summarize the supplied meeting material accurately and concisely.",
    "tag": "Extract a small list of factual topic tags from the supplied meeting material.",
    "soundbite-select": (
        "Select the strongest bounded soundbite candidates from the supplied material."
    ),
    "classify-civic-platforms": (
        "Classify civic meeting platforms only from the supplied retrieved evidence. "
        "Never invent a URL or a platform not supported by that evidence, and reject evidence for "
        "a different municipality."
    ),
    "agenda-item-extract": (
        "Extract source-grounded agenda action items with exact line evidence and concise titles."
    ),
    "agenda-chapter-locate": (
        "Locate agenda items in a complete timed transcript using only supplied unit IDs."
    ),
    "moment-extraction": (
        "Extract grounded chapter summaries, pull quotes, and discussion directions from the "
        "supplied "
        "meeting material. Never invent transcript quotes or official outcomes."
    ),
    # review/53: judge packets always carry their own messages (sibling) or systemone questions
    # (JEV); this default is never sent.
    "judge": "Judge only the supplied evidence. Never rewrite, repair, or create a candidate.",
    # review/62: title jobs always carry their own messages; this default is never sent.
    "chapter-title": "Title provider chapters only from the supplied agenda text.",
}

SUPPORTED_MODELS = frozenset(ROUTE_CANDIDATES)

# Fallback backoff when a 429 carries no parseable Retry-After hint.
_DEFAULT_BLOCK_SECONDS = 60.0
# Brief cooldown for transient upstream provider capacity errors before sibling retries.
UPSTREAM_CAPACITY_COOLDOWN_SECONDS = 15.0
_SAFE_DIAGNOSTICS_ENV = "LLM_SAFE_DIAGNOSTICS"

# Longest single sleep the pacing loop takes between capacity re-checks. This bounds responsiveness
# to continuous RPM/TPM schedules (and daily resets); the loop keeps sleeping until a route frees or
# the deadline passes.
_PACING_POLL_CAP_SECONDS = 10.0
# Tiny floor so an "eligible now, but the reserve just lost a race" retry can't hot-spin the CPU.
_PACING_MIN_SLEEP_SECONDS = 0.2


@dataclass
class PacingStat:
    """Per-lane-run pacing accounting; printed as one line at the end of the run."""

    waited_seconds: float = 0.0
    deferrals: int = 0


# How long a batch producer lane may pace IN TOTAL before leaving work deferred for the sweep.
# ``policy.deadline_at`` alone is the lane's whole multi-hour window, so a producer whose routes are
# momentarily full could sleep for hours on a paid runner doing nothing -- the 2026-11-24..28 runner
# losses were exactly that shape (five producer lanes stuck at 52-54 min against a 14-17 min pass,
# then killed with no result). Producers enqueue and exit (review/58); the next sweep collects the
# deferred handle. Scoped to ``PRODUCER_PURPOSES``; a live lane keeps pacing to its own deadline.
_PACING_WAIT_BUDGET_SECONDS = 600.0

# Run-wide pacing accounting, keyed by lane purpose. Module-wide rather than per backend because a
# combined enrich run builds a separate backend per lane (tag, moments, judge, chapter), so a
# summary read from any one of them would omit the lanes that actually paced.
_PACING_STATS: dict[str, PacingStat] = {}
_PACING_LOCK = threading.Lock()


def reset_pacing_stats() -> None:
    """Clear the run's pacing accounting (a fresh ``build()``, and tests)."""
    with _PACING_LOCK:
        _PACING_STATS.clear()


def _pacing_budget_remaining(purpose: str) -> float:
    """Seconds of this purpose's run-wide pacing budget still unspent; ``inf`` if unbounded."""
    if purpose not in PRODUCER_PURPOSES:
        return math.inf
    with _PACING_LOCK:
        spent = _PACING_STATS.get(purpose, PacingStat()).waited_seconds
    return max(0.0, _PACING_WAIT_BUDGET_SECONDS - spent)


def _record_pacing(purpose: str, *, seconds: float = 0.0, deferred: bool = False) -> None:
    with _PACING_LOCK:
        stat = _PACING_STATS.setdefault(purpose, PacingStat())
        stat.waited_seconds += seconds
        stat.deferrals += int(deferred)


def pacing_summary() -> str:
    """One line of per-purpose pacing time and deferrals for this run.

    The verification hook for the 2026-11-28 producer budget: a healthy lane run reports its waits
    and zero deferrals, or a deferral at the budget that finishes in minutes instead of the 52-54
    minute silence the runner used to die in.
    """
    with _PACING_LOCK:
        rows = sorted(
            (purpose, stat.waited_seconds, stat.deferrals)
            for purpose, stat in _PACING_STATS.items()
            if stat.waited_seconds or stat.deferrals
        )
    if not rows:
        return "[llm] pacing summary: no producer pacing waits"
    parts = [
        f"{purpose} waited={waited:.0f}s deferred={deferred}" for purpose, waited, deferred in rows
    ]
    return "[llm] pacing summary: " + " | ".join(parts)


# The ingress Worker caps both enqueue and poll payloads at this many jobs.
_WORKER_BATCH_LIMIT = 1000
# Small recovery sets are cheaper and easier to diagnose one at a time. Larger sets stay batched
# so a partial/uncertain response cannot turn into one Worker invocation per unresolved item.
BATCH_RETRY_ISOLATION_THRESHOLD = 5

# Completed-result resolution is pure B2 I/O wait (one result GET plus write_deferred's own
# round trips per job), so a small pool cuts the deferred sweep's runtime without adding
# meaningful client CPU or risking provider-side rate limits -- no LLM call happens here.
_POLL_RESULT_MAX_WORKERS = 8
# New v2 requests have the same B2-bound shape: each payload is a distinct object, and each
# accepted handle writes a distinct deferred record. Keep their upload/persist fan-out bounded for
# the same reason as completed-result resolution above. The Worker still receives one ingress
# request per transport batch.
_BATCH_B2_IO_MAX_WORKERS = 8

# The coordinator can reject a syntactically valid job because today's admission allocation is
# spent. Those outcomes are ordinary deferred work: a later run must retry them, not record a
# permanent submission error. Keep idempotency/model/purpose errors outside this set -- those need
# an operator or code/config correction rather than a blind retry.
_DEFERRED_INGRESS_REASONS = frozenset(
    {
        "daily_cap_exceeded",
        "purpose_write_budget_exceeded",
        "purpose_queue_full",
        "ingress_write_budget_reserved",
        # The coordinator's daily DO row budget has reached its enqueue threshold.
        "daily_row_budget",
        # MAX_QUEUED_JOBS jobs are already waiting; new work waits in the producer.
        "queue_full",
    }
)

# Rejections that close ingress for everyone for the rest of this process: once seen, a producer
# stops building and submitting more work instead of paying for each job's rejection.
_INGRESS_CLOSED_REASONS = frozenset({"daily_cap_exceeded", "daily_row_budget", "queue_full"})

# Rejections that close only the purpose that hit them. Both are that lane's own admission
# arithmetic (its daily write units, or the global budget after every other lane's reservation),
# so closing the whole process would also stop a second lane running in the same build -- while
# leaving it open means paying to stage a batch the Worker has already said it will refuse, which
# is what the deferred sweep did every six hours for its whole backlog (~85 s of B2 writes per
# 1,000-job chunk) once its lane's day was spent.
#
# `purpose_queue_full` belongs here too: the lane's own pending-job cap is reached, so every later
# request this process builds for it is refused the same way. Each refusal makes the Worker count
# the lane's queued rows (up to the cap), so a producer that keeps asking pays the Durable Object
# a full count per request -- 2026-12-02: chapter-titles sent thousands of one-job requests at a
# full 1,402-job queue and read ~6M rows, most of the free tier's 5M/day.
_INGRESS_PURPOSE_CLOSED_REASONS = frozenset(
    {"purpose_write_budget_exceeded", "ingress_write_budget_reserved", "purpose_queue_full"}
)

# Rejections resubmitting the same record can never clear: the Worker's lane registry and this
# job's own immutable policy capsule (its purpose, model pool and route pins) were both fixed when
# it was written, so a `llm_lanes` change since then leaves the record permanently unadmissible.
# Left pending, a handful of them sit at the head of the deferred registry and turn every sweep
# red forever (2026-10-21: 800 moment handles predating a model change, `model_not_in_lane` on
# every run). A typed rejection lets the sweep retire the record so the producer re-plans it.
_TERMINAL_INGRESS_REASONS = frozenset(
    {
        "purpose_not_registered",
        "model_not_in_lane",
        "route_id_not_in_model_pool",
        "backup_after_attempts_below_lane_minimum",
    }
)

# --- Cloudflare AI Gateway (direct transport only) ---------------------------------------------
# The gateway is an observability shim, not a routing decision: it proxies to the same upstream
# and returns the same body, so enabling it must never change an LLM reply. It is therefore on by
# default and disabled with `LLM_AI_GATEWAY=0` (kill switch for a gateway outage).
#
# It applies to the *direct* transport only. The `llm-dispatch` Worker already fronts its own
# provider calls with the gateway on its side, and the payload we send it is a provider-neutral
# job description rather than a LiteLLM call -- injecting an `api_base`/`cf-aig-authorization`
# there would either double-proxy the request or hand the Worker an endpoint it does not own.
_AI_GATEWAY_ENV = "LLM_AI_GATEWAY"
_AI_GATEWAY_DISABLED_VALUES = frozenset({"0", "false", "off", "no"})
_DEFAULT_AI_GATEWAY_ID = "citypods-dispatch"
# LiteLLM appends this to `api_base` itself for OpenAI-compatible routes, so their gateway path
# contributes only the part *before* it (Mistral's `/v1`, nothing for a plain OpenAI shape).
# Gemini uses its native adapter and takes `/v1beta` (see `_ai_gateway_path_prefix`).
_AI_GATEWAY_CHAT_SUFFIX = "/chat/completions"


def _ai_gateway_enabled() -> bool:
    return os.environ.get(_AI_GATEWAY_ENV, "").strip().lower() not in _AI_GATEWAY_DISABLED_VALUES


def _ai_gateway_base() -> str:
    """The gateway root, or ``""`` when this runner has no gateway configured.

    ``AI_GATEWAY_BASE_URL`` overrides outright (a self-hosted proxy, or a test double); otherwise
    the standard Cloudflare URL is derived from the account and gateway id.
    """
    explicit = os.environ.get("AI_GATEWAY_BASE_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    if not account_id:
        return ""
    gateway_id = os.environ.get("AI_GATEWAY_ID", "").strip() or _DEFAULT_AI_GATEWAY_ID
    return f"https://gateway.ai.cloudflare.com/v1/{account_id}/{gateway_id}"


def _ai_gateway_path_prefix(route: LLMRoute) -> str:
    """The provider path segment the gateway needs but LiteLLM will not supply.

    For OpenAI-compatible routes, LiteLLM appends ``/chat/completions`` on its own, so only the
    prefix before that suffix belongs in ``api_base`` (e.g. Mistral's ``/v1``).
    Gemini is different: LiteLLM routes ``gemini/...`` models through its native Google AI Studio
    adapter (``VertexLLM``), which appends ``/models/{model}:{endpoint}`` rather than
    ``/chat/completions``. For Gemini under Cloudflare AI Gateway, the path prefix before
    ``/models/...`` is the API version (``/v1beta``), NOT the OpenAI compatibility path
    ``/v1beta/openai``.
    """
    if route.provider == "gemini":
        return "/v1beta"
    chat_path = (route.ai_gateway_chat_path or "").strip()
    if chat_path.endswith(_AI_GATEWAY_CHAT_SUFFIX):
        return chat_path[: -len(_AI_GATEWAY_CHAT_SUFFIX)]
    return chat_path


def _pacing_wait_seconds(
    retry_at: datetime | None, deadline_at: datetime | None, now: datetime
) -> float | None:
    """How long to sleep before re-checking dispatch capacity, or ``None`` to give up pacing.

    ``None`` when nothing will free up (``retry_at is None``) or when the soonest a route frees up
    is at/after the run's ``deadline_at`` (a daily-quota reset hours away, vs a ~15-minute job
    budget) -- in that case the caller returns the deferred handle for the sweep or a future run.
    A single wait is capped at ``_PACING_POLL_CAP_SECONDS`` so the loop re-reads the freshest
    ledger and re-checks the deadline regularly rather than blindly sleeping a whole minute."""
    if retry_at is None:
        return None
    if deadline_at is not None and retry_at >= deadline_at:
        return None
    wait = (retry_at - now).total_seconds()
    if wait <= 0:
        return 0.0
    return min(wait, _PACING_POLL_CAP_SECONDS)


# Cloudflare's wording when the Worker's Durable Object free-tier day is used up.
DAILY_QUOTA_ERROR = "Exceeded allowed rows read or written"


class LLMBackendError(RuntimeError):
    """A safe, provider-agnostic adapter error (provider response bodies are not exposed)."""


class LLMRetryBlockedError(LLMBackendError):
    """This recipe's terminal-failure marker refuses another submission; nothing was sent."""


class LLMDispatchRejectedError(LLMBackendError):
    """The ingress Worker refused one job for a reason that record itself cannot change.

    Distinct from a transient admission limit (``_DEFERRED_INGRESS_REASONS``, which stays pending
    for a later run): here the Worker's current lane registry and the job's own immutable policy
    capsule cannot both be satisfied, so only a fresh plan -- a new recipe, under the lane as it
    is configured now -- can run the work. ``reason`` is the Worker's own rejection reason.
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class LLMStructuredOutputError(LLMBackendError):
    """A malformed model reply, with optional allowlisted diagnostic metadata."""

    def __init__(self, message: str, *, diagnostic: dict[str, Any] | None = None):
        super().__init__(message)
        self.diagnostic = diagnostic or {}


class LLMDispatchTerminalError(LLMBackendError):
    """The dispatch Worker recorded a terminal failure for this one request."""

    def __init__(
        self,
        message: str,
        *,
        terminal_reason: str | None = None,
        terminal_catalog_digest: str | None = None,
        diagnostic: dict[str, Any] | None = None,
        payload_key: str | None = None,
    ) -> None:
        super().__init__(message)
        self.diagnostic = diagnostic or {}
        # The failed row's payload key, for consumption-based retirement (P6). Never persisted.
        self.payload_key = payload_key if isinstance(payload_key, str) and payload_key else None
        # Set by the sweep once a durable failure marker exists, which is what permits retiring.
        self.marker_persisted = False
        # Unknown future reasons retain generic failure semantics. A structural disposition
        # requires both recognized metadata and a nonempty catalog identity.
        self.terminal_reason = (
            terminal_reason
            if isinstance(terminal_reason, str)
            and terminal_reason
            in {
                "route_retired",
                "unadmissible",
                "tag_quota_recovery_exhausted",
                "split_required",
                "content_policy_violation",
            }
            else None
        )
        # Safe Worker failure class only; provider response bodies are never persisted.
        self.failure_class = (
            terminal_reason.removeprefix("provider_")
            if isinstance(terminal_reason, str)
            and terminal_reason.startswith("provider_")
            and re.fullmatch(r"[a-z0-9_]{1,60}", terminal_reason.removeprefix("provider_"))
            else None
        )
        self.terminal_catalog_digest = (
            terminal_catalog_digest
            if isinstance(terminal_catalog_digest, str) and terminal_catalog_digest.strip()
            else None
        )

    @property
    def structural(self) -> bool:
        return (
            self.terminal_reason in {"route_retired", "unadmissible"}
            and self.terminal_catalog_digest is not None
        )


class LLMDispatchMissingError(LLMDispatchTerminalError):
    """The coordinator explicitly confirmed a submitted job id no longer exists.

    This is lost lifecycle bookkeeping, not a failed provider attempt. Reconciliation may drop
    only the matching client handle; it must not spend a retry or remove a newer submission.
    """


class LLMUpstreamPassthroughError(LLMDispatchTerminalError):
    """A stored "completed" result is actually a provider/gateway error object, not a completion.

    Airforce returns HTTP 200 with a body like ``{"error": {"message": "the provider refused
    this request (HTTP 524)", "code": "524"}}`` when its own upstream times out or is at
    capacity -- no ``choices`` at all, confirmed live 2026-09 in 413 of 6,561 stored v2 results
    during an Airforce outage. ``workers/llm-dispatch-v2/src/gateway.js``'s
    ``upstreamEmptyCompletion()`` now catches this at the Worker before it is ever persisted as
    "completed" (review/45 Initiative 20 follow-up), but this is the Python-side safety net for
    anything that still reaches here -- an older stored result, a transport that predates that
    fix, or a future provider with the same shape.

    Deliberately a subclass of ``LLMDispatchTerminalError``, not ``LLMStructuredOutputError``:
    the isinstance checks in ``scripts/llm_deferred_sweep.py``'s ``recover_terminal`` route
    ``LLMStructuredOutputError`` into a corrective schema retry ("Return only one JSON object
    that exactly matches the requested response schema"), which is nonsensical here -- the model
    never produced output for this exception to be correcting. Applying it anyway used to burn
    one of the bounded ``MAX_TERMINAL_FAILURE_RETRIES`` attempts on a retry that could not
    possibly succeed, before an eventually correct discard. Subclassing the terminal-error branch
    instead routes straight to ``discard_terminal_failure`` as an ordinary retryable failure --
    no schema-correction call, no wasted retry budget -- while every existing
    ``isinstance(result, (LLMStructuredOutputError, LLMDispatchTerminalError))`` gate still
    matches it unchanged.
    """


class _LLMBatchItemError(LLMBackendError):
    """An error attached to one batch item, optionally eligible for one isolated retry."""

    def __init__(self, message: str, *, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class _FailedAttempt:
    """One failed structured-output attempt, in Instructor's own ``failed_attempts`` shape --
    used to describe a native-schema retry exhaustion (see
    ``_NativeStructuredRetryExhausted``) through the same diagnostic function Instructor's own
    ``InstructorRetryException`` already uses, without special-casing which path raised it."""

    exception: BaseException


class _NativeStructuredRetryExhausted(RuntimeError):
    """A native-schema reply failed local Pydantic validation on both the original attempt
    and the one corrective retry -- the direct-call twin of Instructor's
    ``InstructorRetryException`` (see ``_run_native_structured_direct``). Carries the same
    ``failed_attempts``/``n_attempts`` shape so ``_safe_structured_failure_diagnostic`` needs no
    branch for which path failed."""

    def __init__(self, failed_attempts: list[_FailedAttempt]):
        super().__init__("Native structured response failed schema validation after 1 retry")
        self.failed_attempts = tuple(failed_attempts)
        self.n_attempts = len(self.failed_attempts)


def _value_shape(value: Any) -> str:
    """A rejected value with every letter and digit masked: ``[u12]`` becomes ``[a99]``."""
    return "".join("9" if ch.isdigit() else "a" if ch.isalpha() else ch for ch in str(value)[:24])


def _dispatched_failure_diagnostic(
    output: Mapping[str, Any], content: str, model: ResponseModel, stage: str, exc: BaseException
) -> dict[str, Any]:
    """Non-sensitive metadata for a dispatched reply that failed local validation.

    ``stage`` is ``json`` (unparsable, often truncated) or ``schema`` (parsed, wrong shape). Only
    counts, finish reason, error types and schema-owned field names are kept -- never model text.
    """
    choices = output.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else {}
    finish = first.get("finish_reason") if isinstance(first, Mapping) else None
    usage = output.get("usage")
    completion = usage.get("completion_tokens") if isinstance(usage, Mapping) else None
    diagnostic: dict[str, Any] = {
        "stage": stage,
        "finish_reason": finish if isinstance(finish, str) else None,
        "completion_tokens": completion if isinstance(completion, int) else None,
        "content_chars": len(content),
        "error_type": type(exc).__name__,
    }
    if stage == "json":
        diagnostic["ends_closed"] = content.rstrip().endswith(("}", "]", "```"))
    from pydantic import ValidationError

    if isinstance(exc, ValidationError):
        fields: set[str] = set()

        def collect(node: Any) -> None:
            if isinstance(node, dict):
                fields.update(node.get("properties", {}))
                for child in node.values():
                    collect(child)
            elif isinstance(node, list):
                for child in node:
                    collect(child)

        collect(model.model_json_schema())
        diagnostic["validation_errors"] = [
            {
                "loc": [
                    part if isinstance(part, int) or part in fields else "<field>"
                    for part in error["loc"]
                ],
                "type": error["type"],
                **(
                    {"shape": _value_shape(error.get("input"))}
                    if error["type"] == "string_pattern_mismatch"
                    else {}
                ),
            }
            for error in exc.errors(include_context=False, include_url=False)[:5]
        ]
    return diagnostic


def _answered_items(structured_output: str | None, result: Any, items: Any) -> int | None:
    """How many of a packet's ``items`` a completed reply answered (review/78 §9.4).

    Only a judge request that numbers its items ``q1`` to ``qN`` has a count, because only there
    can an id that was never asked be told apart. Every other result, a packet of unknown size and
    any reply that cannot be re-read give ``None``.
    """
    from citypods.judging.backends import JUDGE_REQUEST_CONTRACT

    if structured_output != JUDGE_REQUEST_CONTRACT or not isinstance(result, JobResult):
        return None
    if not isinstance(items, int):
        return None
    try:
        content = result.output["choices"][0]["message"]["content"]
        parsed = parse_structured_json(content, context="outcome record")
        answers = getattr(response_model(structured_output).model_validate(parsed), "answers", None)
        asked = {f"q{number}" for number in range(1, items + 1)}
        return None if answers is None else len(asked & {answer.id for answer in answers})
    except Exception:  # noqa: BLE001 -- a count in a record is never worth failing a poll
        return None


def _safe_structured_failure_diagnostic(
    exc: BaseException, job: InferenceJob, model: ResponseModel, resolved_model: str
) -> dict[str, Any]:
    """Return non-sensitive metadata for an opt-in structured-output failure log.

    Never include messages, headers, credentials, response bodies, or provider exception text:
    any of those can contain meeting material. The schema summary is intentionally boolean/count
    only, enough to distinguish a provider-schema rejection from an ordinary malformed reply.
    Shared by both structured-output paths (Instructor's ``InstructorRetryException`` for non-
    native-profile routes, ``_NativeStructuredRetryExhausted`` for the direct native-schema path) --
    both expose the same ``failed_attempts``/``n_attempts`` shape.
    """
    schema = model.model_json_schema()
    raw = json.dumps(schema, sort_keys=True)
    attempts = getattr(exc, "failed_attempts", ()) or ()
    last = attempts[-1].exception if attempts else exc
    fields: set[str] = set()

    def collect_fields(node):
        if isinstance(node, dict):
            fields.update(node.get("properties", {}))
            for child in node.values():
                collect_fields(child)
        elif isinstance(node, list):
            for child in node:
                collect_fields(child)

    collect_fields(schema)
    validation_errors = []
    # Unknown extra keys are model text too: retain only schema-owned field names and indices.
    from pydantic import ValidationError

    if isinstance(last, ValidationError):
        for error in last.errors(include_input=False, include_context=False, include_url=False)[:8]:
            validation_errors.append(
                {
                    "loc": [
                        part if isinstance(part, int) or part in fields else "<field>"
                        for part in error["loc"]
                    ],
                    "type": error["type"],
                }
            )
    return {
        "event": "llm_structured_output_failure",
        "model": resolved_model,
        "task": job.task,
        "attempts": int(getattr(exc, "n_attempts", 0) or 0),
        "provider_exception_type": type(last).__name__,
        "validation_errors": validation_errors,
        "provider_status": getattr(last, "status_code", None),
        "input_characters": sum(len(str(message.get("content", ""))) for message in _messages(job)),
        "schema_characters": len(raw),
        "schema_has_defs": '"$defs"' in raw,
        "schema_has_refs": '"$ref"' in raw,
        "schema_has_any_of": '"anyOf"' in raw,
        "schema_has_defaults": '"default"' in raw,
    }


@dataclass(frozen=True)
class LLMBackendConfig:
    """Runtime routing configuration; secrets are read from the environment, never persisted."""

    model: str = "gemini/gemini-3-flash-preview"
    mode: Literal["direct", "dispatch"] = "direct"
    dispatch_v2_url: str | None = None
    dispatch_v2_auth_token: str | None = None
    # Consumption-based retirement (review/44 tier 3): after a completed v2 result is durably
    # persisted, delete its B2 payload/result objects client-side and retire the coordinator row
    # outright. Off -> the plain ack path (the Worker's scheduled cleanup deletes them later).
    dispatch_v2_client_retire: bool = True
    daily_ingest_cap: int | None = None
    # HTTP timeout for calls to the dispatch Worker (submit/poll/ack), which return quickly.
    timeout_seconds: float = 30.0
    # Default LiteLLM ``timeout`` for calls this process makes to a provider itself (``direct``
    # routes). Without it LiteLLM falls back to ``litellm.request_timeout`` (6000 s), which let a
    # stalled provider hang a run for ~40 minutes. 720 s matches the v2 Worker's
    # ``MAX_RESPONSE_SECONDS`` ceiling; ``timeout_seconds`` is far too short for long structured
    # generations. A job-level ``inputs["timeout"]`` still wins.
    direct_timeout_seconds: float = 720.0
    # Extra routes a policy-bearing call may spill onto once ``model``'s own per-minute/daily quota
    # window fills -- e.g. tagging pins ``gemini-3.1-flash-lite`` as the recipe/calibration route
    # but lets the scheduler also draw on ``gemini-3.5-flash-lite``'s independent free-tier pool for
    # throughput. Empty (default) keeps the historical single-route behavior. ``model`` stays the
    # stable route string for recipe hashing/calibration; each candidate still records the model
    # that actually answered.
    additional_models: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> LLMBackendConfig:
        """Build configuration from environment variables without reading provider keys.

        ``LLM_MODE`` is read as a plain string and passed through unvalidated here — an invalid
        value (anything but ``"direct"``/``"dispatch"``) surfaces as a clear ``ValueError`` from
        ``LiteLLMBackend.__init__``'s existing runtime check, which is the right place to reject
        it. The ``Literal`` annotation on ``mode`` documents the two valid values; it does not
        (and must not) silently coerce an invalid environment value into one of them.
        """
        daily_cap_str = os.environ.get("CITYPODS_LLM_DAILY_INGEST_CAP") or os.environ.get(
            "LLM_DAILY_INGEST_CAP"
        )
        daily_cap = int(daily_cap_str) if daily_cap_str else None
        return cls(
            model=os.environ.get("LLM_MODEL") or cls.model,
            mode=cast("Literal['direct', 'dispatch']", os.environ.get("LLM_MODE") or cls.mode),
            dispatch_v2_url=os.environ.get("CITYPODS_LLM_DISPATCH_V2_URL")
            or os.environ.get("LLM_DISPATCH_V2_URL"),
            dispatch_v2_auth_token=os.environ.get("CITYPODS_LLM_DISPATCH_V2_AUTH_TOKEN")
            or os.environ.get("LLM_DISPATCH_V2_AUTH_TOKEN"),
            daily_ingest_cap=daily_cap,
            timeout_seconds=float(os.environ.get("LLM_TIMEOUT_SECONDS", cls.timeout_seconds)),
            direct_timeout_seconds=_positive_seconds(
                "LLM_DIRECT_TIMEOUT_SECONDS", cls.direct_timeout_seconds
            ),
            dispatch_v2_client_retire=os.environ.get("CITYPODS_LLM_DISPATCH_V2_CLIENT_RETIRE", "1")
            .strip()
            .lower()
            not in {"0", "false", "no", "off"},
        )


def _response_mapping(response: Any) -> dict[str, Any]:
    """Convert LiteLLM/OpenAI response objects to a JSON-safe mapping."""
    if isinstance(response, Mapping):
        return dict(response)
    for method in ("model_dump", "to_dict", "dict"):
        converter = getattr(response, method, None)
        if callable(converter):
            value = converter()
            if isinstance(value, Mapping):
                return dict(value)
    raise LLMBackendError("LLM provider returned an unsupported response shape")


def _usage_tokens(output: Mapping[str, Any]) -> int | None:
    """Actual token usage from a response, or ``None`` when it can't be trusted.

    Missing/malformed usage data must settle as "unknown," never as zero -- ``settle()`` treats
    ``actual_tokens=None`` as "keep the reservation's estimate charged." A response with
    ``usage={}`` estimating to 0 would instead erase the whole reservation despite having no real
    usage figure, and a malformed negative total would corrupt an unrelated window's count.
    """
    usage = output.get("usage")
    if not isinstance(usage, Mapping):
        return None
    total = usage.get("total_tokens")
    try:
        if total is None:
            if "prompt_tokens" not in usage and "completion_tokens" not in usage:
                return None
            total = int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
        value = int(total)
        return value if value >= 0 else None
    except (TypeError, ValueError):
        return None


def _sum_usage_fields(first: Any, second: Any) -> dict[str, Any] | None:
    """Sum two response ``usage`` mappings field-by-field (``total_tokens``/``prompt_tokens``/
    ``completion_tokens``) -- for combining a failed first structured-output attempt's real
    provider usage with a successful retry's, so settlement prices the true combined cost
    instead of only the final attempt's (see ``_run_native_structured_direct``). Returns
    ``second`` unchanged if either side isn't a usable mapping, and bails out (returns ``second``
    unmerged) on the first field that doesn't parse as a number rather than guess -- an
    under-priced retry is a smaller, already-accepted imprecision (``_usage_tokens`` above treats
    missing usage as "keep the estimate"); a wrongly-combined total would be a new one."""
    if not isinstance(second, Mapping):
        return None
    if not isinstance(first, Mapping):
        return dict(second)
    merged: dict[str, Any] = dict(second)
    for key in ("total_tokens", "prompt_tokens", "completion_tokens"):
        a, b = first.get(key), second.get(key)
        if a is None and b is None:
            continue
        try:
            merged[key] = int(a or 0) + int(b or 0)
        except (TypeError, ValueError):
            return dict(second)
    return merged


def _priced_actual(
    output: Mapping[str, Any],
    *,
    input_per_token: float,
    output_per_token: float,
) -> tuple[int | None, float | None]:
    """Actual ``(tokens, cost)`` for a completed response, pricing prompt and completion tokens
    at their own rates rather than charging the combined rate to every token (which over- or
    under-charges whenever input and output prices differ, as they do for every paid route here).
    Falls back to the combined-rate approximation only when the response doesn't break the split
    out (some total but no prompt/completion pair)."""
    actual_tokens = _usage_tokens(output)
    if actual_tokens is None:
        return None, None
    usage = output.get("usage")
    prompt = usage.get("prompt_tokens") if isinstance(usage, Mapping) else None
    completion = usage.get("completion_tokens") if isinstance(usage, Mapping) else None
    try:
        if prompt is not None and completion is not None:
            prompt_n, completion_n = int(prompt), int(completion)
            if prompt_n >= 0 and completion_n >= 0:
                cost = prompt_n * input_per_token + completion_n * output_per_token
                return actual_tokens, cost
    except (TypeError, ValueError):
        pass
    return actual_tokens, actual_tokens * (input_per_token + output_per_token)


def _format_rejected(rejected: tuple[tuple[str, str], ...]) -> str:
    """Render a ``SelectionResult.rejected`` list as a short, log-friendly summary."""
    return ", ".join(f"{model}: {reason}" for model, reason in rejected) or "no allowed route"


def _emit_v2_dispatch_event(operation: str, *, batch_size: int, **counts: int | str) -> None:
    """Emit bounded, payload-free v2 dispatch telemetry for workflow/Worker logs."""
    event: dict[str, int | str] = {
        "event": "llm_dispatch_v2_batch",
        "operation": operation,
        "batch_size": batch_size,
        "request_count": 1,
        **counts,
    }
    print(json.dumps(event, sort_keys=True), flush=True)
    record_submission_telemetry(
        "llm_dispatch_v2_batch", **{key: value for key, value in event.items() if key != "event"}
    )


def _is_rate_limited(exc: BaseException) -> bool:
    """Duck-typed 429 detection: LiteLLM wraps provider errors in OpenAI-shaped exception classes
    that expose ``status_code``, but the exact class varies by provider/version, so this checks
    the attribute rather than importing a specific type."""
    return getattr(exc, "status_code", None) == 429


def _retry_after_seconds(source: Any) -> float | None:
    """Best-effort ``Retry-After`` extraction from a raised exception (checked via its wrapped
    ``response`` attribute) or a real ``requests.Response`` (checked directly). Returns ``None``
    on anything unparseable -- or non-finite, or non-positive, since ``nan``/``inf`` would raise
    inside the caller's ``timedelta(seconds=...)`` and a negative value would immediately unblock
    the route -- so the caller falls back to a fixed default rather than guessing."""
    headers = getattr(source, "headers", None)
    if headers is None:
        response = getattr(source, "response", None)
        headers = getattr(response, "headers", None)
    if not headers:
        return None
    value = headers.get("retry-after") if hasattr(headers, "get") else None
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def _extract_failure_details(source: Any) -> tuple[int, Any, Mapping[str, str]]:
    """Extract (status_code, body, headers) from a response or exception."""
    status = getattr(source, "status_code", None)
    response = getattr(source, "response", None)
    if status is None and response is not None:
        status = getattr(response, "status_code", None)
    if status is None:
        status = 429

    headers = getattr(source, "headers", None)
    if headers is None and response is not None:
        headers = getattr(response, "headers", None)
    norm_headers: dict[str, str] = {}
    if headers and hasattr(headers, "items"):
        norm_headers = {str(k): str(v) for k, v in headers.items()}

    body: Any = None
    if response is not None and hasattr(response, "json") and callable(response.json):
        try:
            body = response.json()
        except Exception:
            body = getattr(response, "text", None) or getattr(response, "content", None)
    if body is None and hasattr(source, "json") and callable(source.json):
        try:
            body = source.json()
        except Exception:
            pass
    if body is None:
        body = getattr(source, "body", None)
    if body is None:
        msg = getattr(source, "message", None) or str(source)
        if msg:
            body = {"error": {"message": msg}}
    return int(status), body, norm_headers


def _is_rate_limited_or_capacity(source: Any) -> bool:
    """Detect HTTP 429 or a provider-side capacity error misreported as HTTP 400/404."""
    status = getattr(source, "status_code", None)
    response = getattr(source, "response", None)
    if status is None and response is not None:
        status = getattr(response, "status_code", None)
    if status == 429:
        return True
    if status == 400:
        _, body, _ = _extract_failure_details(source)
        return _is_upstream_400(body)
    if status == 404:
        _, body, _ = _extract_failure_details(source)
        return _is_upstream_404(body)
    return False


@dataclass
class _ProviderAttemptBudget:
    limit: int
    used: int = 0

    def consume(self) -> None:
        if self.used >= self.limit:
            raise LLMBackendError("immediate provider-attempt limit reached")
        self.used += 1


def _messages(job: InferenceJob) -> list[dict[str, Any]]:
    """Return caller-supplied messages or construct the task's default structured prompt."""
    systemone = job.inputs.get("systemone")
    if systemone is not None:
        # A JEV job (api_shape systemone, review/53) sends {state, questions}, not messages. This
        # stand-in exists for admission and token estimation only and is never sent: the dispatch
        # payload carries ``systemone`` itself, and only the Worker can reach such a route.
        if not isinstance(systemone, dict) or not isinstance(systemone.get("questions"), dict):
            raise ValueError("LLM inputs.systemone must be a mapping with a questions mapping")
        return [{"role": "user", "content": json.dumps(systemone, sort_keys=True)}]
    supplied = job.inputs.get("messages")
    if supplied is not None:
        if not isinstance(supplied, list) or not supplied:
            raise ValueError("LLM inputs.messages must be a non-empty list")
        return [dict(message) for message in supplied]
    content = job.inputs.get("content", job.inputs.get("text", ""))
    if not isinstance(content, str) or not content.strip():
        raise ValueError("LLM jobs require inputs.messages or non-empty inputs.content/text")
    return [
        {"role": "system", "content": TASK_PROMPTS[job.task]},
        {"role": "user", "content": content},
    ]


def _lane_reasoning_level(job: InferenceJob, route: Any) -> str | None:
    """The reasoning level the job's lane sets for this route's model, if any."""
    explicit = job.inputs.get("reasoning_level")
    if explicit is not None:
        if explicit == "provider-default":
            return None
        if explicit not in {"off", "minimal", "low", "medium", "high", "max"}:
            raise ValueError("unsupported explicit reasoning_level")
        if not route_reasoning_controls(route, explicit):
            raise ValueError("route does not support explicit reasoning_level")
        return explicit
    policy = job.inputs.get("llm_policy") if isinstance(job.inputs, Mapping) else None
    purpose = getattr(policy, "purpose", "") or ""
    if not purpose:
        return None
    from citypods.compute.llm_lanes import load_lanes

    lane = load_lanes().get(purpose)
    if lane is None:
        return None
    return lane.reasoning_levels.get(canonical_model(getattr(route, "model", "") or ""))


def _direct_result_provenance(result: JobResult, job: InferenceJob, route: Any) -> JobResult:
    if route is None:
        return result
    controls = route_request_params(route)
    level = _lane_reasoning_level(job, route)
    effort_controls = route_reasoning_controls(route, level)
    controls.update(effort_controls)
    return replace(
        result,
        route_id=route.route_id or None,
        upstream_model=route.upstream_model or None,
        reasoning_level=level if effort_controls else None,
        request_params_hash=hashlib.sha256(
            json.dumps(controls, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    )


def _job_timeout(job: InferenceJob) -> float | None:
    """The job's own ``inputs["timeout"]``, kept on a deferred capsule so a rebuild restores it."""
    value = job.inputs.get("timeout") if isinstance(job.inputs, Mapping) else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _job_max_tokens_mode(job: InferenceJob) -> str | None:
    """The job's ``inputs["max_tokens_mode"]``, kept on a deferred capsule like the timeout."""
    value = job.inputs.get("max_tokens_mode") if isinstance(job.inputs, Mapping) else None
    return value if value == "route_max" else None


def _positive_seconds(name: str, default: float) -> float:
    """A finite, positive number of seconds from ``name`` (``default`` when unset or blank)."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite number of seconds greater than 0, got {raw!r}")
    return value


def _dispatch_policy_json_payload(
    policy: LLMRequestPolicy | None, allowed_models: Sequence[str]
) -> dict[str, Any]:
    """Build the coordinator policy, keeping physical pins out of provider request bodies."""
    payload: dict[str, Any] = {
        "allowed_models": list(allowed_models),
        "allow_paid": getattr(policy, "allow_paid", False) if policy else False,
        "purpose": getattr(policy, "purpose", "") if policy else "",
    }
    if policy and policy.allowed_route_ids is not None:
        payload["allowed_route_ids"] = list(policy.allowed_route_ids)
    backup_models = getattr(policy, "backup_models", ()) if policy else ()
    backup_after_attempts = getattr(policy, "backup_after_attempts", None) if policy else None
    if backup_models and backup_after_attempts:
        payload["backup_models"] = list(backup_models)
        payload["backup_after_attempts"] = backup_after_attempts
    return payload


def _dispatch_request_digest(payload: Mapping[str, Any], policy: LLMRequestPolicy | None) -> str:
    """Bind a physical route pin into request identity without sending it upstream."""
    identity: Any = payload
    if policy and policy.allowed_route_ids is not None:
        identity = {
            "provider_payload": payload,
            "allowed_route_ids": list(policy.allowed_route_ids),
        }
    canonical = json.dumps(identity, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _messages_with_schema(
    messages: list[dict[str, Any]], model: ResponseModel
) -> list[dict[str, Any]]:
    """Add the response contract to the prompt (methods that put the schema there).

    JSON-object mode guarantees valid JSON syntax, not conformance to a schema, and ``prompt_only``
    sends no format at all, so for both the schema rides in the prompt. The text is produced by
    ``structured_shaping`` -- the same shape the v2 Worker produces for a queued job.
    """
    return messages_with_schema(messages, model.model_json_schema())


def with_min_items(schema: Mapping[str, Any], minimums: Mapping[str, int] | None) -> dict[str, Any]:
    """``schema`` with a minimum length on each named list property.

    A job's ``inputs["schema_min_items"]`` says how many entries it expects in each list. This only
    tells the decoder what to write; replies are validated by the contract, so a short reply keeps
    the answers it has.
    """
    if not minimums:
        return dict(schema)
    properties = dict(schema["properties"])
    for name, least in minimums.items():
        if name in properties:
            properties[name] = {**properties[name], "minItems": least}
    return {**schema, "properties": properties}


def _job_schema(job: InferenceJob, model: ResponseModel) -> dict[str, Any]:
    """The schema sent for ``job``: the contract's, with the job's minimum list lengths."""
    return with_min_items(model.model_json_schema(), job.inputs.get("schema_min_items"))


class LiteLLMBackend(Backend):
    """Run an :class:`InferenceJob` through LiteLLM or the R10 async Worker."""

    name = "litellm"

    def __init__(
        self,
        config: LLMBackendConfig | None = None,
        *,
        completion: Callable[..., Any] | None = None,
        http_session: requests.Session | None = None,
        storage=None,
    ) -> None:
        self.config = config or LLMBackendConfig.from_env()
        if canonical_model(self.config.model) not in SUPPORTED_MODELS:
            raise ValueError(f"unsupported LLM model route: {self.config.model!r}")
        unsupported_extra = [
            m for m in self.config.additional_models if canonical_model(m) not in SUPPORTED_MODELS
        ]
        if unsupported_extra:
            raise ValueError(f"unsupported additional LLM model route(s): {unsupported_extra!r}")
        if self.config.mode not in {"direct", "dispatch"}:
            raise ValueError("LLM mode must be 'direct' or 'dispatch'")
        if self.config.mode == "dispatch" and not self.config.dispatch_v2_url:
            raise ValueError("dispatch mode requires LLM_DISPATCH_V2_URL")
        if self.config.dispatch_v2_url:
            parts = urlsplit(self.config.dispatch_v2_url)
            if parts.scheme.lower() != "https" or not parts.netloc:
                raise ValueError("LLM_DISPATCH_V2_URL must be an HTTPS URL")
        self._completion = completion
        self._session = http_session or requests.Session()
        self.storage = storage
        self._daily_ingest_admitted: int = 0
        self._daily_ingest_exhausted: bool = False
        # The UTC day _daily_ingest_exhausted was set on, so it can be cleared once the
        # coordinator's own admission window has rolled over -- without this, a long-running
        # process (or one started shortly before UTC midnight) that hits the cap once would
        # short-circuit every job for the rest of its run, even long after the server-side cap
        # reset and had headroom again.
        self._daily_ingest_exhausted_day: str | None = None
        # Purposes whose own ingress budget the Worker has already refused today. Scoped per
        # purpose rather than process-wide: one `build` runs several lanes' stages through this
        # same backend, and one lane's spent budget must not drop another lane's work.
        self._ingest_closed_purposes: set[str] = set()

    def _reset_daily_ingest_state_if_new_day(self) -> None:
        today = datetime.now(UTC).date().isoformat()
        stale_day = (
            self._daily_ingest_exhausted_day is not None
            and self._daily_ingest_exhausted_day != today
        )
        if stale_day:
            self._daily_ingest_exhausted = False
            self._daily_ingest_admitted = 0
            self._ingest_closed_purposes.clear()
        self._daily_ingest_exhausted_day = today

    def _mark_daily_ingest_exhausted(self) -> None:
        self._daily_ingest_exhausted = True
        self._daily_ingest_exhausted_day = datetime.now(UTC).date().isoformat()

    def _mark_purpose_ingest_exhausted(self, purpose: str) -> None:
        """Stop building submissions for one lane whose ingress budget is spent today."""
        self._ingest_closed_purposes.add(purpose)
        self._daily_ingest_exhausted_day = datetime.now(UTC).date().isoformat()

    def _ingest_closed_reason(self, job: InferenceJob) -> str | None:
        """Why this process must not build another submission for ``job``, if it must not.

        Checked before payload staging so a closed ingress costs nothing: the job still yields a
        deferred handle (the item is retryable tomorrow), but no B2 write and no request happen.
        """
        if self._daily_ingest_exhausted:
            return "client_daily_ingest_cap"
        if (
            self.config.daily_ingest_cap is not None
            and self._daily_ingest_admitted >= self.config.daily_ingest_cap
        ):
            return "client_daily_ingest_cap"
        policy = job.inputs.get("llm_policy") if isinstance(job.inputs, Mapping) else None
        purpose = getattr(policy, "purpose", None)
        if isinstance(purpose, str) and purpose and purpose in self._ingest_closed_purposes:
            return f"client_{purpose}_ingest_closed"
        return None

    def _available_transports(self) -> frozenset[str]:
        """Which transports route selection may use from *this instance*.

        Only ``direct``: a provider key already in the environment. Dispatch-mode work never goes
        through route selection -- ``_run_policy_job`` hands it to the v2 Worker -- so dispatch
        mode reaches no provider from the runner unless a policy explicitly requires direct.
        """
        if self.config.mode == "dispatch":
            return frozenset()
        return frozenset({"direct"})

    def _storage_client(self):
        """The client v2's ``payloads/``/``results/`` staging writes/reads through.

        This data is B2-resident by design (workers/llm-dispatch-v2's own SigV4 client and
        wrangler.jsonc's "B2-only payload storage" -- the coordinator never gets R2 credentials),
        and is written with an unconditional ``put_cas`` (job_id is a fresh UUID per call, so
        there is no CAS race to protect -- see enqueue_batch's comment). Production's
        ``self.storage`` is usually a ``RoutingStorage`` whose ``COORDINATION_PREFIXES``
        deliberately excludes ``payloads/``/``results/`` (they aren't R2 coordination state), so
        it routes those keys to its B2 primary and then -- correctly, per its own invariant --
        refuses the put_cas/get_bytes call outright, because B2 is deliberately marked
        non-cas_capable there (review/17 §5: B2 doesn't enforce real If-Match/If-None-Match, so
        the router won't let a caller assume atomicity from it). That gate protects callers who
        need real compare-and-swap; it must not block this unconditional write/read. Go straight
        to the routed primary so v2 submissions actually reach B2 instead of raising
        NotImplementedError on every attempt. A non-routing storage (e.g. a test double, or a
        plain B2/R2 backend from a non-``routing`` deployment) is used exactly as given.
        """
        if self.storage is not None:
            if getattr(self.storage, "name", None) == "routing":
                primary = getattr(self.storage, "primary", None)
                if primary is not None:
                    return primary
            return self.storage
        return b2_from_env()

    def _completion_fn(self) -> Callable[..., Any]:
        """Resolve LiteLLM lazily so users of ASR-only paths need not install the extra."""
        if self._completion is not None:
            return self._completion
        try:
            return importlib.import_module("litellm").completion
        except (ImportError, AttributeError) as exc:
            raise LLMBackendError(
                "install the 'llm' extra to use the direct LiteLLM backend"
            ) from exc

    @staticmethod
    def _structured_output(job: InferenceJob) -> str | None:
        value = job.inputs.get("structured_output")
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ValueError("LLM inputs.structured_output must be a non-empty string")
        return value

    def _response_model(self, job: InferenceJob) -> tuple[str, ResponseModel] | None:
        name = self._structured_output(job)
        return (name, response_model(name)) if name else None

    @staticmethod
    def _route_for_resolved_model(resolved_model: str, route=None):
        """Resolve route capabilities without interpreting provider/model naming conventions."""
        if route is not None:
            return route
        logical_model = canonical_model(resolved_model)
        candidates = ROUTE_CANDIDATES.get(logical_model)
        if candidates:
            return candidates[0]
        return next(
            (
                candidate
                for candidate in ROUTE_REGISTRY.values()
                if candidate.direct_model == resolved_model
            ),
            None,
        )

    def _response_format_for_route(
        self, model: ResponseModel, *, resolved_model: str, route=None
    ) -> dict[str, Any] | None:
        """The route method's ``response_format``; ``None`` for ``prompt_only`` (send none)."""
        route = self._route_for_resolved_model(resolved_model, route)
        _messages_unused, response_format = shape_for_route(
            [], name=model.__name__, schema=model.model_json_schema(), route=route
        )
        return response_format

    def _resolve_api_base_and_headers(
        self, route: LLMRoute | None, *, direct: bool
    ) -> tuple[str | None, dict[str, str]]:
        """Resolve the provider endpoint and gateway headers for one call.

        Returns the route's own upstream unchanged unless this is a direct call *and* the gateway
        is both enabled and configured. Any missing piece (no account id, no slug) degrades to
        calling the provider directly rather than to a broken URL: losing gateway analytics is a
        strictly better failure than losing the request.
        """
        if route is None or route.dispatch_mode == "cloud_run_batch":
            return None, {}
        api_base = route.api_base or None
        if direct and route.provider == "gemini":
            api_base = "https://generativelanguage.googleapis.com/v1beta"
        if not direct or not _ai_gateway_enabled():
            return api_base, {}
        gateway_base = _ai_gateway_base()
        gateway_slug = route.ai_gateway_slug or route.provider
        if not gateway_base or not gateway_slug:
            return api_base, {}
        extra_headers: dict[str, str] = {}
        auth_token = os.environ.get("AI_GATEWAY_AUTH_TOKEN", "").strip()
        if auth_token:
            extra_headers["cf-aig-authorization"] = f"Bearer {auth_token}"
        if route.ai_gateway_max_attempts is not None:
            extra_headers["cf-aig-max-attempts"] = str(route.ai_gateway_max_attempts)
        return f"{gateway_base}/{gateway_slug}{_ai_gateway_path_prefix(route)}", extra_headers

    def _provider_options(
        self,
        job: InferenceJob,
        resolved_model: str,
        *,
        route=None,
        direct: bool = False,
        messages: list[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Build the LiteLLM ``completion()`` kwargs for one route.

        ``direct`` marks a call this process makes to the provider itself. It defaults to False so
        the dispatch payload -- which shares this builder but is consumed by the Worker rather
        than by LiteLLM -- never picks up gateway routing or the direct-call timeout default.
        """
        options: dict[str, Any] = {"model": resolved_model}
        if route is not None:
            api_base, extra_headers = self._resolve_api_base_and_headers(route, direct=direct)
            if api_base:
                options["api_base"] = api_base
            if extra_headers:
                options["extra_headers"] = extra_headers
            if route.api_key_env:
                api_key = os.environ.get(route.api_key_env)
                if api_key:
                    options["api_key"] = api_key
            request_params = route_request_params(route)
            # The lane's reasoning level for this model, expressed the way this route does it --
            # the same rule the v2 Worker applies at send time (index.js laneReasoningLevel).
            request_params.update(
                route_reasoning_controls(route, _lane_reasoning_level(job, route))
            )
            if request_params:
                # Sent verbatim in the request body, exactly as the v2 Worker sends them.
                options["extra_body"] = request_params
        for field in (
            "temperature",
            "max_tokens",
            "tools",
            "tool_choice",
            "timeout",
            "num_retries",
        ):
            if field in job.inputs:
                options[field] = job.inputs[field]
        if direct:
            options.setdefault("timeout", self.config.direct_timeout_seconds)
        if (
            direct
            and route is not None
            and job.inputs.get("max_tokens_mode") == "route_max"
            and isinstance(options.get("max_tokens"), int)
        ):
            # Direct calls send the route's own output limit; the job's max_tokens stays the
            # scheduling reservation (queued jobs get the same rule in the Worker). ``messages``
            # are the ones actually sent when a caller shapes them (schema in the prompt,
            # corrective retries), so the input room is measured on what the route receives.
            options["max_tokens"] = route_output_tokens(
                route,
                options["max_tokens"],
                self._route_input_tokens(route, messages or _messages(job)),
            )
        return options

    def _payload(
        self,
        job: InferenceJob,
        model: ResponseModel | None = None,
        *,
        resolved_model: str,
        policy: LLMRequestPolicy | None = None,
        estimated_tokens: int | None = None,
        input_tokens_estimate: int | None = None,
        output_token_budget: int | None = None,
        route=None,
        direct: bool = False,
        schema_only: bool = False,
    ) -> dict[str, Any]:
        """Build the provider-neutral OpenAI-shaped request sent by the dispatch transport.

        The unstructured direct path reuses this builder to shape its own LiteLLM call, and passes
        ``direct=True`` so that call (and only that call) is routed via the AI Gateway.

        ``schema_only`` (the v2 queue) stores the response schema instead of a pre-shaped request:
        a pooled job may be served by any route in its pool, and only the Worker knows which, so
        the Worker shapes it for that route's method (review/48 R10). The legacy v1 transport
        still receives a request shaped for ``resolved_model``'s route.
        """
        if model is not None and schema_only:
            payload: dict[str, Any] = {
                "model": resolved_model,
                "messages": _messages(job),
                "stream": False,
            }
            # The job's own max_tokens is folded in below by _provider_options, as for every
            # payload; this is the schema the Worker shapes per route, not a job definition.
            if job.inputs.get("max_tokens_mode") == "route_max":
                # The Worker sends the chosen route's output limit; max_tokens stays the
                # scheduling reservation (gateway.js outputTokensForRoute).
                payload["max_tokens_mode"] = "route_max"
            payload["structured_output"] = {
                "name": model.__name__,
                "schema": _job_schema(job, model),
            }
        elif model is not None:
            selected_route = self._route_for_resolved_model(resolved_model, route)
            messages, response_format = shape_for_route(
                _messages(job),
                name=model.__name__,
                schema=_job_schema(job, model),
                route=selected_route,
            )
            payload = {"model": resolved_model, "messages": messages, "stream": False}
            if response_format is not None:
                payload["response_format"] = response_format
        elif job.inputs.get("systemone") is not None:
            if direct:
                raise LLMBackendError("a systemone (JEV) job can only be dispatched to the Worker")
            _messages(job)  # validates the shape
            payload = {
                "model": resolved_model,
                "systemone": job.inputs["systemone"],
                "stream": False,
            }
        else:
            payload = {"model": resolved_model, "messages": _messages(job), "stream": False}
        karpo_models = {"karpo-9b-fp8", "karpo-12b-fp8"}
        karpo = job.inputs.get("karpo")
        if resolved_model in karpo_models or karpo is not None:
            from citypods.judging.decision_batch import native_request

            karpo_policy = policy or job.inputs.get("llm_policy")
            if (
                resolved_model not in karpo_models
                or direct
                or not schema_only
                or not isinstance(karpo_policy, LLMRequestPolicy)
                or not karpo_policy.queue_only
                or karpo_policy.purpose != "judge:anchor"
                or karpo_policy.allowed_models != (resolved_model,)
                or karpo_policy.allowed_route_ids
                != (
                    {
                        "karpo-9b-fp8": "cloud_run_karpo_9b_fp8",
                        "karpo-12b-fp8": "cloud_run_karpo_12b_fp8",
                    }[resolved_model],
                )
                or karpo_policy.backup_models
                or not isinstance(karpo, dict)
                or set(karpo) != {"schema_version", "rows_by_qid"}
                or type(karpo["schema_version"]) is not int
                or karpo["schema_version"] != 1
                or not isinstance(karpo["rows_by_qid"], dict)
            ):
                raise LLMBackendError("Karpo requires an explicit v2 anchor request")
            questions = payload.get("systemone", {}).get("questions", {})
            rows = karpo["rows_by_qid"]
            if not isinstance(questions, dict) or not rows or set(questions) != set(rows):
                raise LLMBackendError("Karpo question IDs do not match rows")
            from citypods.judging.backends import KARPO_QUESTIONS

            for qid, row in rows.items():
                try:
                    native = native_request(row)
                    question = row["question"]
                    kind = question.get("type")
                    expected = {
                        "type": kind,
                        "instructions": f"{question['instructions']}\n\n{native['state']}",
                        "criteria": question["criteria"] if kind == "score" else {},
                    }
                    if (
                        KARPO_QUESTIONS.get((row.get("task"), row.get("question_id"))) != kind
                        or row.get("tier") != "T1"
                        or questions[qid] != expected
                    ):
                        raise ValueError("question and row differ")
                except (KeyError, TypeError, ValueError) as exc:
                    raise LLMBackendError("invalid Karpo question or row") from exc
            payload["karpo"] = karpo
        if policy is not None:
            payload["allow_paid"] = policy.allow_paid
            payload["allow_batch"] = policy.allow_batch
            payload["submit_next"] = policy.submit_next
            payload["timeout_class"] = policy.timeout_class
            if policy.queue_only and policy.allowed_models:
                # Durable requests are routed by the Worker.  Retain every permitted logical
                # model there so independent quota pools can be used when the first is full.
                payload["allowed_models"] = list(policy.allowed_models)
            if policy.queue_only and policy.allowed_route_ids is not None:
                # A physical route constraint narrows the logical model pool. The Worker applies
                # it against its current catalog and never falls back outside this exact set.
                payload["allowed_route_ids"] = list(policy.allowed_route_ids)
            if input_tokens_estimate is not None:
                payload["input_tokens_estimate"] = input_tokens_estimate
            if output_token_budget is not None:
                payload["output_token_budget"] = output_token_budget
            if policy.deadline_at is not None:
                payload["deadline_at"] = policy.deadline_at.isoformat()
        if estimated_tokens is not None:
            payload["estimated_tokens"] = estimated_tokens
        payload.update(self._provider_options(job, resolved_model, route=route, direct=direct))
        return payload

    @staticmethod
    def _output_token_budget(job: InferenceJob) -> int:
        value = job.inputs.get("max_tokens", DEFAULT_OUTPUT_TOKEN_MARGIN)
        return max(1, int(value)) if isinstance(value, int) else DEFAULT_OUTPUT_TOKEN_MARGIN

    @staticmethod
    def _admission_messages(
        messages: list[dict[str, Any]],
        structured: tuple[str, ResponseModel] | None,
        policy: LLMRequestPolicy,
    ) -> list[dict[str, Any]]:
        """Return the conservative request form used before physical-route selection."""
        if structured and any(
            any(
                getattr(candidate_route, "structured_output_include_schema_in_prompt", False)
                for candidate_route in ROUTE_CANDIDATES.get(canonical_model(candidate), ())
            )
            for candidate in (policy.allowed_models or ())
        ):
            return _messages_with_schema(messages, structured[1])
        return messages

    @staticmethod
    def _route_input_tokens(route: LLMRoute, messages: list[dict[str, Any]]) -> int:
        """Input size in ``route``'s own tokens when its tokenizer counts, else chars/4."""
        from citypods.compute.token_count import count_input_tokens

        counted = count_input_tokens(route.model, messages, include_offset=True)
        return counted if counted is not None else estimate_tokens(messages)

    @classmethod
    def _assert_route_context(
        cls, route: LLMRoute | None, messages: list[dict[str, Any]], output_tokens: int
    ) -> None:
        """Fail locally before a direct provider call that cannot fit its physical route."""
        if route is None:
            return
        input_tokens = cls._route_input_tokens(route, messages)
        if input_tokens > route.input_context_limit:
            record_oversize(
                lane="direct-call",
                reason="over_route_context",
                input_tokens=input_tokens,
                limit=route.input_context_limit,
                route_id=route.route_id,
            )
            raise LLMBackendError(
                "LLM input exceeds route context limit "
                f"({input_tokens}>{route.input_context_limit})"
            )
        if output_tokens > route.output_context_limit:
            raise LLMBackendError(
                f"LLM output budget exceeds route context limit "
                f"({output_tokens}>{route.output_context_limit})"
            )

    def _run_structured_direct(
        self,
        job: InferenceJob,
        model: ResponseModel,
        *,
        resolved_model: str,
        route=None,
        completion: Callable[..., Any] | None = None,
    ) -> JobResult:
        """Run a structured direct call shaped by the route's method (review/48 R10).

        Every method goes through the one local parse/validate/retry path; the route's compiled
        method decides only the request shape, exactly as the v2 Worker does for queued jobs.
        """
        completion_fn = completion if completion is not None else self._completion_fn()
        route = self._route_for_resolved_model(resolved_model, route)
        return self._run_native_structured_direct(
            job, model, resolved_model=resolved_model, route=route, completion=completion_fn
        )

    def _run_native_structured_direct(
        self,
        job: InferenceJob,
        model: ResponseModel,
        *,
        resolved_model: str,
        completion: Callable[..., Any],
        response_format: Mapping[str, Any] | None = None,
        route=None,
    ) -> JobResult:
        """Use a provider-native structured response with local validation and one retry.

        Gemini's REST API natively supports schema-constrained JSON output
        (``responseJsonSchema``) -- confirmed against the live API by
        ``citypods/llm_compat_probe.py``. Routing that through ``instructor.from_litellm()``
        doesn't reach it: Instructor's own (provider, mode) compatibility table (pinned
        instructor==1.15.4, confirmed its latest release) has no entry for
        ``(Provider.GEMINI, Mode.JSON_SCHEMA)`` -- only MD_JSON/TOOLS -- so it rejects the call
        before any request reaches Gemini. That's independent of LiteLLM's provider
        auto-detection: two live runs on two different LiteLLM versions both failed with the
        identical error. Rather than switch away from native schema mode (Gemini genuinely
        supports it) or add runtime fallback/re-probing logic, this calls LiteLLM directly with
        the same OpenAI-shaped ``response_format`` LiteLLM already translates into Gemini's native
        mechanism selected by the compiled profile, also used by the R10 dispatch payload.
        DeepSeek uses its documented JSON-object mode here because the installed Instructor registry
        treats custom DeepSeek routes as OpenAI and rejects them before a request. Both paths parse
        and validate against ``model``, then retry once with validation feedback.
        Both attempts' usage is billed: a first attempt that fails validation still reached
        Gemini and spent real tokens/quota, so on a retry-then-succeed outcome the returned
        ``output["usage"]`` is the *sum* of both responses' usage, not just the second's --
        otherwise ``_run_policy_job()``'s settle step would price only the final attempt and
        silently release the first attempt's already-spent reservation back to the ledger.
        """
        from pydantic import ValidationError

        route = self._route_for_resolved_model(resolved_model, route)
        messages, routed_format = shape_for_route(
            list(_messages(job)), name=model.__name__, schema=model.model_json_schema(), route=route
        )
        options = self._provider_options(
            job, resolved_model, route=route, direct=True, messages=messages
        )
        response_format = response_format or routed_format
        if response_format is not None:
            options["response_format"] = response_format
        streaming = bool(getattr(route, "stream_response", False))
        if streaming:
            options["stream"] = True
            options["stream_options"] = {"include_usage": True}
        failed_attempts: list[_FailedAttempt] = []
        first_attempt_usage: Any = None
        for attempt in range(2):  # original attempt + exactly one corrective retry
            raw = completion(messages=messages, **options)
            if streaming and not hasattr(raw, "choices"):
                raw = assemble_chat_stream_chunks(raw)
                content = raw["choices"][0]["message"]["content"]
            else:
                content = raw.choices[0].message.content
            try:
                parsed = parse_structured_json(content, context="native structured response")
                model.model_validate(parsed)
            except (ValueError, ValidationError) as exc:
                failed_attempts.append(_FailedAttempt(exception=exc))
                if attempt == 0:
                    # A failed first attempt still reached the provider and consumed real
                    # tokens; keep its usage so a later successful retry's settlement can bill
                    # both, not just the retry.
                    try:
                        first_attempt_usage = _response_mapping(raw).get("usage")
                    except LLMBackendError:
                        first_attempt_usage = None
                    # Feed the invalid reply back as corrective feedback, mirroring Instructor's
                    # own retry contract -- never re-derive the schema, just point at what failed.
                    messages = [
                        *messages,
                        {"role": "assistant", "content": content},
                        {
                            "role": "user",
                            "content": (
                                "Your last reply was not valid JSON matching the required schema "
                                f"({exc}). Reply again with corrected JSON only."
                            ),
                        },
                    ]
                    # The retry carries the invalid reply too: re-measure the output room.
                    retry_options = self._provider_options(
                        job, resolved_model, route=route, direct=True, messages=messages
                    )
                    if "max_tokens" in retry_options:
                        options["max_tokens"] = retry_options["max_tokens"]
                    continue
                if os.environ.get(_SAFE_DIAGNOSTICS_ENV) == "1":
                    print(
                        "llm-safe-diagnostic: "
                        + json.dumps(
                            _safe_structured_failure_diagnostic(
                                _NativeStructuredRetryExhausted(failed_attempts),
                                job,
                                model,
                                resolved_model,
                            ),
                            sort_keys=True,
                        ),
                        file=sys.stderr,
                    )
                # Do not expose model text or validation feedback in workflow logs.  The caller
                # safely defers and will obtain fresh evidence on its next scheduled run.
                raise LLMStructuredOutputError(
                    "structured LLM response failed Pydantic validation",
                    diagnostic=_safe_structured_failure_diagnostic(
                        _NativeStructuredRetryExhausted(failed_attempts), job, model, resolved_model
                    ),
                ) from None
            output = _response_mapping(raw)
            if first_attempt_usage is not None:
                merged = _sum_usage_fields(first_attempt_usage, output.get("usage"))
                if merged is not None:
                    output = {**output, "usage": merged}
            return JobResult(
                task=job.task,
                recipe_hash=job.recipe_hash,
                output=output,
                model=resolved_model,
            )
        raise AssertionError("unreachable: loop always returns or raises")

    @staticmethod
    def _raise_if_upstream_passthrough(output: Mapping[str, Any]) -> None:
        """Raise if `output` is a provider/gateway error object, not a real completion.

        Applies regardless of whether the job asked for structured output: an error passthrough
        for an ORDINARY (non-structured) job never went through `_structured_content` at all --
        `_validate_reconciled` returns immediately when `structured_output` is unset, so
        `_completed_dispatch_result` built and returned a `JobResult` straight from the raw
        `{"error": {...}}` body as if it were a genuine successful completion (CodeRabbit,
        2026-09-13: this call site was the one `ff936d4` missed).
        """
        if output.get("error"):
            # A top-level `error` object is the provider/gateway's own signal that no completion
            # was produced -- a real reply never carries one instead of/alongside `choices`. See
            # LLMUpstreamPassthroughError's docstring for why this must not be classified as a
            # malformed model reply.
            raise LLMUpstreamPassthroughError(
                "LLM dispatch result is a provider/gateway error passthrough, not a completion"
            )

    @staticmethod
    def _structured_content(output: Mapping[str, Any]) -> str:
        choices = output.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
            message = choices[0].get("message")
            if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                return message["content"]
        LiteLLMBackend._raise_if_upstream_passthrough(output)
        raise LLMStructuredOutputError("structured LLM response did not contain message content")

    def _validate_reconciled(
        self, output: Mapping[str, Any], structured_output: str | None
    ) -> None:
        if not structured_output:
            return
        model = response_model(structured_output)
        content = self._structured_content(output)
        stage = "json"
        try:
            parsed = parse_structured_json(content, context="dispatched structured response")
            stage = "schema"
            model.model_validate(parsed)
        except (ValueError, TypeError) as exc:
            # The message stays fixed (markers and tests key on it); the diagnostic says which
            # stage failed -- unparsable/truncated JSON versus a schema mismatch -- without text.
            raise LLMStructuredOutputError(
                "structured dispatched response failed Pydantic validation",
                diagnostic=_dispatched_failure_diagnostic(output, content, model, stage, exc),
            ) from None

    def _completed_dispatch_result(
        self,
        *,
        task: Task,
        recipe_hash: str,
        output: Any,
        structured_output: str | None,
        model: str | None = None,
        route_id: str | None = None,
    ) -> JobResult:
        """Validate and normalize a terminal Worker response from either POST or poll."""
        if not isinstance(output, Mapping):
            raise LLMBackendError("LLM dispatch returned a non-object response")
        # Checked unconditionally, before _validate_reconciled: that method returns immediately
        # for a job with no structured_output, so an upstream error passthrough for an ORDINARY
        # (non-structured) job would otherwise fall straight through to the JobResult below and
        # be persisted/acknowledged as a genuine successful completion.
        self._raise_if_upstream_passthrough(output)
        self._validate_reconciled(output, structured_output)
        return JobResult(
            task=task,
            recipe_hash=recipe_hash,
            output=output,
            model=model,
            route_id=route_id,
        )

    def _deferred_handle(
        self,
        job: InferenceJob,
        structured: tuple[str, ResponseModel] | None,
        messages: list[dict[str, Any]],
        policy: LLMRequestPolicy,
    ) -> JobHandle:
        """A portable "not done yet" handle -- either nothing is eligible right now, or a real
        429 just forced a backoff. Identical shape either way; ``reconcile()`` re-runs the same
        gates fresh regardless of which produced it."""
        return JobHandle(
            task=job.task,
            recipe_hash=job.recipe_hash,
            backend=self.name,
            ref=f"deferred:{job.recipe_hash}",
            structured_output=(structured[0] if structured else None),
            deferred_request=DeferredLLMRequest(
                messages=tuple(messages),
                policy=policy,
                output_token_budget=self._output_token_budget(job),
                timeout=_job_timeout(job),
                max_tokens_mode=_job_max_tokens_mode(job),
                typed_inputs=typed_job_inputs(job.inputs),
            ),
        )

    def run_inference(self, job: InferenceJob) -> JobResult | JobHandle:
        """Run directly through LiteLLM or enqueue through the asynchronous dispatch Worker."""
        from citypods.compute.llm_work import validate_work_binding

        validate_work_binding(job)
        if job.task not in LLM_TASKS:
            raise ValueError(f"LiteLLM backend does not handle task {job.task!r}")
        if job.inputs.get("reasoning_level") is not None:
            raise ValueError("explicit reasoning_level requires run_immediate")
        if job.inputs.get("max_provider_attempts") is not None:
            raise ValueError("max_provider_attempts requires run_immediate")
        policy = job.inputs.get("llm_policy")
        structured = self._response_model(job)
        if policy is None:
            return self._run_without_policy(job, structured)
        if not isinstance(policy, LLMRequestPolicy):
            raise ValueError("LLM inputs.llm_policy must be an LLMRequestPolicy")
        if policy.allowed_route_ids is not None and not policy.queue_only:
            raise ValueError("physical route allowlist requires run_immediate")
        if self.storage is None or (
            not policy.queue_only and not getattr(self.storage, "cas_capable", False)
        ):
            raise LLMBackendError("LLM scheduler requires a CAS-capable storage backend")
        if not job.recipe_hash:
            raise LLMBackendError("policy-bearing LLM jobs require a non-empty recipe_hash")

        # Someone -- a prior call for this exact recipe_hash, or the deferred-request sweep --
        # may already have an answer (or a still-pending record) waiting. Calling `run_inference`
        # again with the same job is a complete, valid way to check: no need to hold or reconcile
        # a handle explicitly.
        existing = look_up_deferred(self.storage, job.recipe_hash)
        if existing is not None:
            return existing
        marker: dict[str, Any] = {}
        recovery_context = self._structural_recovery_context(job)
        if not terminal_failure_retry_allowed(
            self.storage,
            job.recipe_hash,
            recovery_context=recovery_context,
            marker_snapshot=marker,
            splittable=splittable(job.inputs),
        ):
            _report_unadmissible_block(job, marker, recovery_context)
            raise LLMRetryBlockedError(
                "LLM terminal retry limit or structural recovery gate blocks this recipe; "
                "change the input/recipe, clear its failure marker after investigating, "
                "or wait for an eligible route generation"
            )

        messages = _messages(job)
        result = self._run_policy_job_paced(job, policy, structured, messages)
        # Cache the outcome either way: a completed result means a *later* call with the same
        # recipe_hash never has to pay for a real provider call again; a deferred handle means
        # the sweep (or a later call) can pick up exactly where this one left off.
        write_deferred(self.storage, job.recipe_hash, result, packet=packet_facts(job.inputs))
        return result

    def _structural_recovery_context(self, job: InferenceJob) -> dict[str, Any]:
        policy = job.inputs.get("llm_policy") if isinstance(job.inputs, Mapping) else None
        policy = policy or LLMRequestPolicy(allowed_models=(self.config.model,))
        messages = _messages(job)
        structured = self._response_model(job)
        response_model = structured[1] if structured else None
        allowed = policy.allowed_models or (self.config.model,)
        payload = self._payload(
            job, response_model, resolved_model=canonical_model(allowed[0]), schema_only=True
        )
        input_estimate = estimate_tokens(payload.get("messages", messages))
        if payload.get("structured_output"):
            input_estimate += structured_output_tokens(payload["structured_output"])
        # Tokenizer-first recovery: count with each model's own tokenizer where one is
        # configured (mirroring the enqueue path), falling back to the chars/4 estimate
        # times the route ratio only where a model cannot be counted. Never raises:
        # counting is advisory and the estimate path remains the fallback.
        job_models = [
            canonical_model(name)
            for name in (*allowed, *(getattr(policy, "backup_models", ()) or ()))
        ]
        try:
            if isinstance(payload.get("systemone"), Mapping):
                counted = typed_counts_by_model(
                    job_models, payload["systemone"], include_offset=True
                )
            else:
                counted = counts_by_model(
                    job_models,
                    payload.get("messages", messages),
                    payload.get("structured_output"),
                    payload.get("tools"),
                    include_offset=True,
                )
        except Exception:  # noqa: BLE001 -- counting must never block recovery context
            counted = {}
        return structural_recovery_context(
            policy,
            input_estimate=input_estimate,
            output_budget=self._output_token_budget(job),
            input_identity=hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
            counted_inputs=counted or None,
        )

    def run_immediate(self, job: InferenceJob) -> JobResult:
        """Direct, same-process inference with quota accounting and no durable result registry.

        Interactive workflows own retries and reporting. Neither old cached answers nor pending
        handles may escape into the shared sweep. The paced implementation still reserves and
        settles every actual provider attempt, including its local structured-output retry.
        """
        limit = job.inputs.get("max_provider_attempts")
        budget = None
        if limit is not None:
            if type(limit) is not int or limit <= 0:
                raise ValueError("max_provider_attempts must be a positive integer")
            budget = _ProviderAttemptBudget(limit)
            job = replace(job, inputs={**job.inputs, "_provider_attempt_budget": budget})
        policy = job.inputs.get("llm_policy")
        if not isinstance(policy, LLMRequestPolicy) or not policy.require_direct:
            raise ValueError("immediate inference requires a direct request policy")
        if policy.queue_only or policy.allow_dispatch_overflow or policy.deadline_at is None:
            raise ValueError("immediate inference requires a deadline and forbids dispatch")
        if job.task not in LLM_TASKS or not job.recipe_hash:
            raise ValueError("immediate inference requires a supported task and recipe hash")
        if self.storage is None or not getattr(self.storage, "cas_capable", False):
            raise LLMBackendError("LLM scheduler requires a CAS-capable storage backend")
        if policy.deadline_at <= self._now():
            raise TimeoutError("Immediate inference deadline reached")
        structured = self._response_model(job)
        try:
            result = self._run_policy_job_paced(job, policy, structured, _messages(job))
            if isinstance(result, JobHandle):
                raise TimeoutError("No direct route capacity before the request deadline")
            self._validate_reconciled(result.output, self._structured_output(job))
        except Exception as exc:
            if budget is not None:
                exc.provider_attempts = budget.used
            raise
        return replace(result, provider_attempts=budget.used) if budget is not None else result

    def _enqueue_durable_policy_job(
        self,
        job: InferenceJob,
        policy: LLMRequestPolicy,
        structured: tuple[str, ResponseModel] | None,
        messages: list[dict[str, Any]],
    ) -> JobResult | JobHandle:
        """Submit durable backlog work without reserving runner-side provider capacity."""
        if not self.config.dispatch_v2_url:
            raise LLMBackendError("durable queue policy requires LLM_DISPATCH_V2_URL")
        return self.enqueue_batch([job])[0]

    def _run_policy_job(
        self,
        job: InferenceJob,
        policy: LLMRequestPolicy,
        structured: tuple[str, ResponseModel] | None,
        messages: list[dict[str, Any]],
    ) -> JobResult | JobHandle:
        """The full select-reserve-attempt-settle flow for a policy-bearing job. Shared by
        `run_inference` (first attempt) and `_reconcile_deferred` (retrying a deferred handle) --
        a retry re-evaluates every gate fresh, exactly like a first attempt, rather than polling
        something already submitted."""
        # Dispatch mode never calls a provider from the runner: without an explicit
        # ``require_direct`` override, its work goes to the v2 Worker like queue-only work.
        if policy.queue_only or (self.config.mode == "dispatch" and not policy.require_direct):
            return self._enqueue_durable_policy_job(job, policy, structured, messages)
        available_transports = self._available_transports()
        if policy.require_direct:
            # ``require_direct`` is an explicit capability override for GH Actions callers.  It
            # remains valid even when the backend's normal mode is dispatch; absent this opt-in,
            # dispatch mode never silently calls a provider key from the runner.
            available_transports = frozenset({"direct"})
        # Instructor's `max_retries=1` (see `_run_structured_direct`) can send up to two real
        # provider requests for one logical dispatch. Reserve the worst case up front so RPM/RPD/
        # TPM can never be breached even when both attempts happen; settling afterwards to the
        # single terminal response's actual usage only ever releases back what wasn't needed.
        budget = job.inputs.get("_provider_attempt_budget")
        max_provider_attempts = 2 if structured else 1
        if isinstance(budget, _ProviderAttemptBudget):
            if budget.used >= budget.limit:
                raise LLMBackendError("immediate provider-attempt limit reached")
            max_provider_attempts = min(max_provider_attempts, budget.limit - budget.used)
        admission_messages = self._admission_messages(messages, structured, policy)
        input_tokens = estimate_tokens(admission_messages)
        output_tokens = self._output_token_budget(job)
        per_attempt_tokens = input_tokens + output_tokens
        max_capacity_retries = min(
            len(policy.allowed_models) if policy.allowed_models else len(ROUTE_REGISTRY), 10
        )
        for _capacity_attempt in range(max_capacity_retries + 1):
            if isinstance(budget, _ProviderAttemptBudget):
                if budget.used >= budget.limit:
                    raise LLMBackendError("immediate provider-attempt limit reached")
                max_provider_attempts = min(2 if structured else 1, budget.limit - budget.used)
            selection = select_and_reserve(
                self.storage,
                job.recipe_hash,
                policy,
                routes=ROUTE_REGISTRY,
                available_transports=available_transports,
                estimated_tokens=per_attempt_tokens * max_provider_attempts,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                requests=max_provider_attempts,
            )
            if selection.model is None or selection.route is None:
                return self._deferred_handle(job, structured, messages, policy)
            result_or_handle, retry_sibling = self._attempt_policy_route(
                job,
                policy,
                structured,
                messages,
                selection,
                per_attempt_tokens=per_attempt_tokens,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                max_provider_attempts=max_provider_attempts,
            )
            if retry_sibling:
                continue
            assert result_or_handle is not None
            return result_or_handle

        return self._deferred_handle(job, structured, messages, policy)

    def _attempt_policy_route(
        self,
        job: InferenceJob,
        policy: LLMRequestPolicy,
        structured: tuple[str, ResponseModel] | None,
        messages: list[dict[str, Any]],
        selection: SelectionResult,
        *,
        per_attempt_tokens: int,
        input_tokens: int,
        output_tokens: int,
        max_provider_attempts: int,
    ) -> tuple[JobResult | JobHandle | None, bool]:
        resolved_model = selection.model
        route = selection.route
        owner = selection.owner
        assert resolved_model is not None and route is not None and owner is not None
        attempted = False
        attempted_requests = 0
        budget = job.inputs.get("_provider_attempt_budget")

        def _cleanup() -> None:
            if attempted:
                # The call reached the provider (or the Worker's queue) regardless of outcome, so
                # its rate-limit slot is genuinely spent -- settle (keep it charged), never
                # release. See review/33 §10.2.
                settle_route_reservation(
                    self.storage,
                    owner,
                    resolved_model,
                    route=route,
                    actual_requests=max(attempted_requests, 1),
                )
            else:
                release_route_reservation(self.storage, owner, resolved_model, route=route)

        def _rate_limited(source: Any) -> tuple[JobHandle | None, bool]:
            retry_after = _retry_after_seconds(source)
            status, body, headers = _extract_failure_details(source)
            classification = classify_provider_failure(
                status=status,
                body=body,
                headers=headers,
                route=route,
                retry_after_seconds=int(retry_after) if retry_after is not None else None,
            )
            now = self._now()
            if classification.failure_class == "own_rpd":
                tz = route.quota.reset_timezone or "UTC"
                until = _next_local_midnight(tz, now)
                if retry_after is not None:
                    until = max(until, now + timedelta(seconds=retry_after))
                retry_sibling = False
            elif classification.failure_class == "own_tpd":
                cooldown = retry_after if retry_after is not None else _DEFAULT_BLOCK_SECONDS
                until = now + timedelta(seconds=cooldown)
                retry_sibling = True
            elif classification.failure_class == "upstream_capacity":
                cooldown = (
                    retry_after if retry_after is not None else UPSTREAM_CAPACITY_COOLDOWN_SECONDS
                )
                until = now + timedelta(seconds=cooldown)
                retry_sibling = True
            else:
                cooldown = retry_after if retry_after is not None else _DEFAULT_BLOCK_SECONDS
                until = now + timedelta(seconds=cooldown)
                retry_sibling = False

            retry_after_str = f"{retry_after}" if retry_after is not None else "unspecified"
            print(
                f"llm rate limit: 429 from model={resolved_model} "
                f"class={classification.failure_class} rule={classification.rule_id} "
                f"(retry_after={retry_after_str}s), "
                f"blocked until {until.isoformat()}",
                flush=True,
            )
            block_route_until(self.storage, resolved_model, until, route=route)
            if classification.failure_class == "own_rpd" and route.provider_rpd is not None:
                # The provider's daily window is shared by all of its routes: stand them all down.
                exhaust_provider_daily_pool(self.storage, route=route)
            settle_route_reservation(
                self.storage,
                owner,
                resolved_model,
                route=route,
                # The most recent attempt is the one that got rejected as already-over-quota --
                # it never reached the model, so it shouldn't count against our own proactive
                # ledger (`block_route_until` above is what actually stops us re-hammering this
                # route; the request counters aren't load-bearing for that). Any *earlier* attempt
                # within this same call (e.g. a structured retry's first pass, which got a real
                # response that merely failed validation) did reach the provider and stays
                # charged -- so subtract exactly the rejected attempt, not the whole count.
                actual_requests=max(attempted_requests - 1, 0),
            )
            if retry_sibling:
                return None, True
            return self._deferred_handle(job, structured, messages, policy), False

        # `selection.transport` is the single source of truth for which transport *this call*
        # actually uses -- resolved once, in `select_route` (`llm_scheduler.py`), from the same
        # inputs (`route.transports`, `available_transports`, `policy.allow_dispatch_overflow`)
        # this branch used to re-derive independently. That duplication was itself a bug
        # (CodeRabbit, review/41): `_owner_for` and this branch could disagree about which
        # transport a given call used, since one read `route.transports` (the route's
        # *capability*) while the other combined it with policy/config afresh -- a direct call
        # under `allow_dispatch_overflow=False` still keyed its ledger reservation as if it always
        # dispatched, silently deduping two genuinely concurrent direct calls sharing a
        # `recipe_hash` into one reservation. Reading the same resolved value here, rather than
        # recomputing it, makes the two impossible to disagree.
        #
        # Compiled routes offer only `direct`; the v2 Worker is reached through
        # _enqueue_durable_policy_job. Any other transport is refused below rather than falling
        # through to a direct provider call using a runner-side API key (review/41).
        is_dispatch = selection.transport != "direct"
        direct_model = route.direct_model or resolved_model
        try:
            if not is_dispatch:
                if structured:
                    completion_fn = self._completion_fn()

                    def guarded_completion(**kwargs):
                        nonlocal attempted, attempted_requests
                        if isinstance(budget, _ProviderAttemptBudget):
                            budget.consume()
                            kwargs["num_retries"] = 0
                        attempted = True
                        attempted_requests += 1
                        return completion_fn(**kwargs)

                    result = self._run_structured_direct(
                        job,
                        structured[1],
                        resolved_model=direct_model,
                        route=route,
                        completion=guarded_completion,
                    )
                else:
                    # `policy` is intentionally omitted here: `_payload()` attaches
                    # allow_paid/allow_batch/submit_next/deadline_at only for a Worker dispatch
                    # payload -- they are scheduler-internal fields the direct LiteLLM
                    # `completion()` call does not accept.
                    # Passing `policy=policy` on this branch was a real bug (CodeRabbit,
                    # review/41): those keys reached `completion_fn(**payload)` on every direct
                    # policy-bearing call.
                    payload = self._payload(
                        job, resolved_model=direct_model, route=route, direct=True
                    )
                    completion_fn = self._completion_fn()
                    if isinstance(budget, _ProviderAttemptBudget):
                        budget.consume()
                        payload["num_retries"] = 0
                    attempted = True
                    attempted_requests += 1
                    streaming = bool(getattr(route, "stream_response", False))
                    if streaming:
                        payload["stream"] = True
                        payload["stream_options"] = {"include_usage": True}
                    response = completion_fn(**payload)
                    if (
                        streaming
                        and not hasattr(response, "choices")
                        and not isinstance(response, Mapping)
                    ):
                        response = assemble_chat_stream_chunks(response)
                    result = JobResult(
                        task=job.task,
                        recipe_hash=job.recipe_hash,
                        output=_response_mapping(response),
                        model=resolved_model,
                    )
            else:
                # Routes only advertise `direct`; the v2 Worker is reached through
                # _enqueue_durable_policy_job, never through route selection.
                raise LLMBackendError(f"unsupported LLM transport {selection.transport!r}")
        except requests.RequestException as exc:
            _cleanup()
            raise LLMBackendError("LLM request failed") from exc
        except BaseException as exc:
            if _is_rate_limited_or_capacity(exc):
                return _rate_limited(exc)
            _cleanup()
            raise

        result = _direct_result_provenance(result, job, route)
        input_rate, output_rate, _ = route.pricing.rates_at(datetime.now(UTC))
        actual_tokens, actual_cost = _priced_actual(
            result.output,
            input_per_token=input_rate,
            output_per_token=output_rate,
        )
        if result.model != resolved_model:
            result = replace(result, model=resolved_model)
        settle_route_reservation(
            self.storage,
            owner,
            resolved_model,
            route=route,
            actual_tokens=actual_tokens,
            actual_cost=actual_cost,
            actual_requests=max(attempted_requests, 1),
        )
        return result, False

    # Overridable for deterministic tests (no real wall-clock sleeps / clock).
    _sleep = staticmethod(time.sleep)

    @staticmethod
    def _now() -> datetime:
        return datetime.now(UTC)

    def _run_policy_job_paced(
        self,
        job: InferenceJob,
        policy: LLMRequestPolicy,
        structured: tuple[str, ResponseModel] | None,
        messages: list[dict[str, Any]],
    ) -> JobResult | JobHandle:
        """`_run_policy_job` with within-run rate pacing.

        A single logical dispatch that can't be placed *right now* only because a route's continuous
        RPM/TPM schedule is momentarily full, or because a real 429 briefly blocked it, is not given
        up on: this waits until a route is predicted to free up and retries, so one run drains its
        full *daily* quota while respecting average-rate spacing instead of bursting and stopping.
        It gives up (returns the deferred handle for the sweep / a later
        run) when nothing frees up before ``policy.deadline_at`` -- the daily quota is genuinely
        spent, or the run's own wall-clock budget would elapse first -- or once it has paced for
        ``_PACING_WAIT_BUDGET_SECONDS``, so a producer never parks a runner on a route window
        (producers enqueue and exit; review/58). With no
        ``deadline_at`` set there is nothing to pace against, so it behaves exactly like the
        unpaced path (one attempt, then defer). Reservations are settled/released inside each
        ``_run_policy_job`` attempt exactly as before; no intermediate deferred record is written
        between retries (the caller writes only the final outcome), so a paced retry never leaves a
        stale pending handle behind."""
        waited = 0.0
        while True:
            result = self._run_policy_job(job, policy, structured, messages)
            if isinstance(result, JobResult) or policy.deadline_at is None:
                return result
            selection = self._next_dispatch_eligibility(job, policy, structured, messages)
            if selection.model is None:
                wait = _pacing_wait_seconds(selection.retry_at, policy.deadline_at, self._now())
                if wait is None:
                    # Daily quota spent on every allowed route, or the soonest one to free up
                    # would do so after the run's own deadline -- give up pacing and let the
                    # caller's deferred handle stand (retried by the sweep / a later run).
                    print(
                        f"llm rate limit: {job.task} recipe={job.recipe_hash[:12]} giving up -- "
                        f"no allowed route frees up before the deadline "
                        f"({_format_rejected(selection.rejected)})",
                        flush=True,
                    )
                    return result
                step = max(wait, _PACING_MIN_SLEEP_SECONDS)
                reason = _format_rejected(selection.rejected)
            else:
                # A route freed up between the deferral and this check (the minute rolled). Retry
                # with only the tiny anti-hot-spin floor -- but the budget still applies here too,
                # so a persistent reserve race cannot outlast it either.
                step = _PACING_MIN_SLEEP_SECONDS
                reason = "reservation race"
            remaining = _pacing_budget_remaining(policy.purpose)
            if step > remaining:
                # Deferred, not failed: the sweep collects this handle on a later run. The budget
                # is cumulative per lane purpose, so later dispatches in this run cannot add back
                # up to the multi-dispatch hang this exists to prevent.
                print(
                    f"llm rate limit: {job.task} recipe={job.recipe_hash[:12]} deferring "
                    f"after {waited:.0f}s in this call "
                    f"({_PACING_WAIT_BUDGET_SECONDS - remaining:.0f}s of a "
                    f"{_PACING_WAIT_BUDGET_SECONDS:.0f}s lane budget) ({reason})",
                    flush=True,
                )
                _record_pacing(policy.purpose, deferred=True)
                return result
            if selection.model is None:
                print(
                    f"llm rate limit: {job.task} recipe={job.recipe_hash[:12]} pacing "
                    f"{wait:.0f}s ({reason})",
                    flush=True,
                )
            self._sleep(step)
            _record_pacing(policy.purpose, seconds=step)
            waited += step

    def _next_dispatch_eligibility(
        self,
        job: InferenceJob,
        policy: LLMRequestPolicy,
        structured: tuple[str, ResponseModel] | None,
        messages: list[dict[str, Any]],
    ) -> SelectionResult:
        """Read-only probe of the freshest ledger: which route (if any) is eligible right now.

        ``.model`` is set when some allowed route can be reserved right now (so a paced caller
        should retry immediately). Otherwise ``.retry_at`` is when the soonest allowed route is
        predicted to free up (``None`` if none ever will -- no eligible route), and ``.rejected``
        names why each allowed route was passed over (pacing log visibility)."""
        ledger, _ = load_llm_budget_cas(self.storage)
        budget = job.inputs.get("_provider_attempt_budget")
        max_provider_attempts = 2 if structured else 1
        if isinstance(budget, _ProviderAttemptBudget):
            if budget.used >= budget.limit:
                raise LLMBackendError("immediate provider-attempt limit reached")
            max_provider_attempts = min(max_provider_attempts, budget.limit - budget.used)
        admission_messages = self._admission_messages(messages, structured, policy)
        input_tokens = estimate_tokens(admission_messages)
        output_tokens = self._output_token_budget(job)
        per_attempt_tokens = input_tokens + output_tokens
        return select_route(
            policy,
            routes=ROUTE_REGISTRY,
            ledger=ledger,
            available_transports=(
                frozenset({"direct"}) if policy.require_direct else self._available_transports()
            ),
            estimated_tokens=per_attempt_tokens * max_provider_attempts,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            requests=max_provider_attempts,
            now=self._now(),
        )

    def _reconcile_deferred(self, handle: JobHandle) -> JobResult | None:
        """Retry a deferred handle: re-run the same gates fresh, complete if eligible now, or
        return another deferred handle (persisted back to the registry either way)."""
        if self.storage is None or not getattr(self.storage, "cas_capable", False):
            raise LLMBackendError("LLM scheduler requires a CAS-capable storage backend")
        deferred = handle.deferred_request
        assert deferred is not None
        if needs_moments_replan(handle):
            return None
        messages = [dict(message) for message in deferred.messages]
        inputs: dict[str, Any] = {"messages": messages, "max_tokens": deferred.output_token_budget}
        inputs.update(restored_typed_inputs(deferred))
        if deferred.timeout is not None:
            inputs["timeout"] = deferred.timeout
        if deferred.max_tokens_mode is not None:
            inputs["max_tokens_mode"] = deferred.max_tokens_mode
        # The lane (policy.purpose) selects per-lane reasoning controls on the direct path, as it
        # does for a job that was never deferred.
        inputs["llm_policy"] = deferred.policy
        if handle.structured_output:
            inputs["structured_output"] = handle.structured_output
        job = InferenceJob(task=handle.task, inputs=inputs, recipe_hash=handle.recipe_hash)
        structured = self._response_model(job)
        result = self._run_policy_job_paced(job, deferred.policy, structured, messages)
        write_deferred(self.storage, handle.recipe_hash, result)
        return None if isinstance(result, JobHandle) else result

    def _run_without_policy(
        self, job: InferenceJob, structured: tuple[str, ResponseModel] | None
    ) -> JobResult | JobHandle:
        """Preserve the pre-R13 request/response path exactly for callers without scheduler
        metadata (the returned ``model`` field is new, additive, and asserted by no pre-R13
        test)."""
        logical_model = canonical_model(self.config.model)
        route = (ROUTE_CANDIDATES.get(logical_model) or (None,))[0]
        if self.config.mode == "direct":
            direct_messages = (
                _messages_with_schema(_messages(job), structured[1])
                if structured
                and route is not None
                and route.structured_output_include_schema_in_prompt
                else _messages(job)
            )
            self._assert_route_context(route, direct_messages, self._output_token_budget(job))
            direct_model = route.direct_model if route is not None else logical_model
            if structured:
                result = self._run_structured_direct(
                    job, structured[1], resolved_model=direct_model, route=route
                )
                return _direct_result_provenance(replace(result, model=logical_model), job, route)
            direct_payload = self._payload(
                job, resolved_model=direct_model, route=route, direct=True
            )
            streaming = bool(getattr(route, "stream_response", False))
            if streaming:
                direct_payload["stream"] = True
                direct_payload["stream_options"] = {"include_usage": True}
            response = self._completion_fn()(**direct_payload)
            if streaming and not hasattr(response, "choices") and not isinstance(response, Mapping):
                response = assemble_chat_stream_chunks(response)
            return _direct_result_provenance(
                JobResult(
                    task=job.task,
                    recipe_hash=job.recipe_hash,
                    output=_response_mapping(response),
                    model=logical_model,
                ),
                job,
                route,
            )

        # Dispatch mode: the v2 Worker owns provider access (mode validation guarantees its URL).
        return self.enqueue_batch([job])[0]

    def reconcile(self, handle: JobHandle) -> JobResult | None:
        """Return a validated result when ready, or ``None`` while still pending -- uniformly for
        a deferred-direct handle (re-runs selection) or a genuine Worker dispatch (polls it)."""
        if handle.backend == "llm-dispatch-v2":
            if handle.deferred_request is not None:
                return self._reconcile_deferred(handle)
            poll_res = self.poll_batch([handle])
            result = poll_res.get(handle.ref)
            if isinstance(result, Exception):
                raise result
            return result
        if handle.backend != self.name:
            raise ValueError(f"cannot reconcile handle for backend {handle.backend!r}")
        if handle.deferred_request is not None:
            return self._reconcile_deferred(handle)
        # Any other handle was submitted to the retired v1 dispatch Worker.
        raise LLMDispatchTerminalError(
            f"handle {handle.ref!r} belongs to the retired v1 dispatch Worker"
        )

    def enqueue_batch(
        self, jobs: Sequence[InferenceJob]
    ) -> list[JobResult | JobHandle | Exception]:
        """Submit a batch of InferenceJobs to v2 dispatch with B2 payload staging.

        Directly writes B2 payload keys from the client before submitting the batch metadata
        to the ingress Worker. Applies client-side throttling to avoid submitting requests
        when daily caps or rate limits have been exhausted.
        """
        if not jobs:
            return []
        from citypods.compute.llm_work import validate_work_binding

        for job in jobs:
            validate_work_binding(job)

        if any(
            isinstance(job.inputs.get("llm_policy"), LLMRequestPolicy)
            and job.inputs["llm_policy"].allowed_route_ids is not None
            and not job.inputs["llm_policy"].queue_only
            for job in jobs
        ):
            raise ValueError("physical route allowlist requires queue_only dispatch")
        if any(job.inputs.get("reasoning_level") is not None for job in jobs):
            raise ValueError("dispatch cannot enforce explicit reasoning_level")
        if any(job.inputs.get("max_provider_attempts") is not None for job in jobs):
            raise ValueError("dispatch cannot enforce max_provider_attempts")
        enqueue_started = time.monotonic()
        telemetry_outcomes: list[tuple[InferenceJob, str, str | None]] = []

        if self.storage is None or not getattr(self.storage, "cas_capable", False):
            # run_inference() raises the same error for the analogous direct-dispatch case;
            # enqueue_batch reaches the deferred registry (look_up_deferred/write_deferred)
            # unconditionally below and must fail the same clear way, not with an opaque
            # AttributeError deep inside it.
            raise LLMBackendError(
                "LLM dispatch v2 batch enqueue requires a CAS-capable storage backend"
            )

        self._reset_daily_ingest_state_if_new_day()

        out: list[JobResult | JobHandle | None] = [None] * len(jobs)
        uncached_indices: list[int] = []
        # A job that already has a pending handle is still resubmitted: the Worker replays an
        # identical payload and supersedes a changed one (new payload and policy) on a queued row.
        # Only an in-flight row refuses a changed payload (idempotency_conflict); the handle is
        # kept for that case so the running attempt finishes and is polled normally.
        prior_pending: dict[int, JobHandle] = {}
        recovery_contexts: dict[int, dict[str, Any]] = {}
        recovery_generations: dict[int, str] = {}
        for i, job in enumerate(jobs):
            cached = look_up_deferred(self.storage, job.recipe_hash)
            if isinstance(cached, JobResult):
                out[i] = cached
                telemetry_outcomes.append((job, "cached_completed", None))
            else:
                if isinstance(cached, JobHandle):
                    prior_pending[i] = cached
                context = recovery_contexts[i] = self._structural_recovery_context(job)
                marker: dict[str, Any] = {}
                if not terminal_failure_retry_allowed(
                    self.storage,
                    job.recipe_hash,
                    recovery_context=context,
                    marker_snapshot=marker,
                    splittable=splittable(job.inputs),
                ):
                    _report_unadmissible_block(job, marker, context)
                    out[i] = LLMBackendError(
                        "LLM recipe awaits structural recovery or retry review"
                    )
                    telemetry_outcomes.append((job, "rejected", "terminal_recovery_blocked"))
                    continue
                reset = marker.get("retry_generation")
                valid_reset = isinstance(reset, str) and bool(re.fullmatch(r"[0-9a-f]{32}", reset))
                if marker.get("status") == "corrective_retry_submitted":
                    # The sweep has already enqueued a corrected payload under its own key.
                    # Re-enqueueing the original payload can resurrect an earlier failed job.
                    if isinstance(cached, JobHandle):
                        out[i] = cached
                        telemetry_outcomes.append((job, "prior_pending", "schema_correction"))
                        continue
                    if valid_reset:
                        out[i] = LLMBackendError("Corrective retry handle is missing")
                        telemetry_outcomes.append((job, "rejected", "missing_schema_correction"))
                        continue
                if marker.get("status") in {"retryable", "corrective_retry_submitted"}:
                    retry_count = marker.get("failure_count")
                    if valid_reset:
                        recovery_generations[i] = f"reset-{reset}-terminal-{retry_count or 0}"
                    elif (
                        marker.get("status") == "retryable"
                        and type(retry_count) is int
                        and retry_count > 0
                    ):
                        recovery_generations[i] = f"terminal-{retry_count}"
                if marker.get("status") == "structural_blocked":
                    generation = terminal_recovery_generation(
                        self.storage, job.recipe_hash, context, marker=marker
                    )
                    if generation:
                        recovery_generations[i] = generation
                uncached_indices.append(i)

        if not uncached_indices:
            record_enqueue_outcomes(
                telemetry_outcomes,
                elapsed_seconds=time.monotonic() - enqueue_started,
                payload_stage_seconds=0.0,
                request_seconds=0.0,
                persist_seconds=0.0,
                transport_retries=0,
            )
            return [cast("JobResult | JobHandle", r) for r in out]

        # Ingress this process already knows is closed costs nothing from here on: no payload is
        # staged and no request is made, and the job still yields a retryable deferred handle.
        closed: dict[int, str] = {}
        for idx in uncached_indices:
            reason = self._ingest_closed_reason(jobs[idx])
            if reason is not None:
                closed[idx] = reason
        if closed:
            for idx, reason in closed.items():
                job = jobs[idx]
                if idx in prior_pending:
                    # Already in flight under its previous payload (the cache above found its
                    # submitted handle). Keep following that one: a synthetic deferred handle
                    # would submit the work a second time and could overwrite the pending record
                    # while the Worker job is still running.
                    telemetry_outcomes.append((job, "prior_pending", reason))
                    out[idx] = prior_pending[idx]
                    continue
                policy = (
                    job.inputs.get("llm_policy") if isinstance(job.inputs, Mapping) else None
                ) or getattr(job, "policy", None)
                out[idx] = JobHandle(
                    task=job.task,
                    recipe_hash=job.recipe_hash,
                    backend="llm-dispatch-v2",
                    ref=f"deferred-daily-cap-{job.recipe_hash}",
                    # Keep the response contract: `_reconcile_deferred` rebuilds the job from it,
                    # and without it the retried reply would skip structured-result validation.
                    structured_output=self._structured_output(job),
                    deferred_request=DeferredLLMRequest(
                        messages=tuple(_messages(job)),
                        policy=policy or LLMRequestPolicy(),
                        output_token_budget=self._output_token_budget(job),
                        timeout=_job_timeout(job),
                        max_tokens_mode=_job_max_tokens_mode(job),
                        typed_inputs=typed_job_inputs(job.inputs),
                    ),
                )
                telemetry_outcomes.append((job, "client_ingress_closed", reason))
            uncached_indices = [idx for idx in uncached_indices if idx not in closed]
            if not uncached_indices:
                record_enqueue_outcomes(
                    telemetry_outcomes,
                    elapsed_seconds=time.monotonic() - enqueue_started,
                    payload_stage_seconds=0.0,
                    request_seconds=0.0,
                    persist_seconds=0.0,
                    transport_retries=0,
                )
                return [cast("JobResult | JobHandle", r) for r in out]

        if not self.config.dispatch_v2_url:
            for idx in uncached_indices:
                job = jobs[idx]
                out[idx] = self.run_inference(job)
            record_enqueue_outcomes(
                telemetry_outcomes,
                elapsed_seconds=time.monotonic() - enqueue_started,
                payload_stage_seconds=0.0,
                request_seconds=0.0,
                persist_seconds=0.0,
                transport_retries=0,
            )
            return [cast("JobResult | JobHandle", r) for r in out]

        prepared_jobs: list[dict[str, Any]] = []
        job_meta: list[tuple[int, InferenceJob, str | None, str, str]] = []
        payload_writes: list[tuple[str, bytes]] = []
        storage = self._storage_client()

        for idx in uncached_indices:
            job = jobs[idx]
            policy = (
                job.inputs.get("llm_policy") if isinstance(job.inputs, Mapping) else None
            ) or getattr(job, "policy", None)
            structured = self._response_model(job)
            structured_name, model = structured if structured else (None, None)
            allowed = (policy.allowed_models if policy and policy.allowed_models else None) or (
                self.config.model,
            )
            logical_model = canonical_model(allowed[0])
            job_id = str(uuid.uuid4())
            payload_key = f"payloads/{job_id}/request.json"

            # Deliberately NOT `policy=policy`/`output_token_budget=...` here, unlike v1's call
            # sites: those two kwargs are what makes _payload() fold allow_paid/allow_batch/
            # submit_next/timeout_class/allowed_models/output_token_budget/deadline_at into the
            # SAME dict as model/messages -- v1's own ingress (normalizeChatRequest in
            # the retired llm-dispatch-proxy Worker) stripped those policy-only fields back
            # out before ever building an upstream provider request, via its own field-by-field
            # allowlist. v2 has no equivalent step: gateway.js's upstreamRequestForRoute() just
            # spreads whatever this stored payload contains straight into the provider request
            # body. v2's protocol already carries every one of those fields it actually needs
            # (allowed_models/allow_paid) separately, in policy_json below -- so passing `policy`
            # here just leaked router-only bookkeeping into the literal HTTP body sent to Gemini/
            # Mistral/etc., which every provider correctly rejected as unrecognized fields
            # (Mistral: "Extra inputs are not permitted"; Groq: "property 'allow_batch' is
            # unsupported") -- a 100% dispatch failure rate invisible until AI Gateway routing was
            # fixed and its request/response logging became the first thing to ever show it.
            payload = self._payload(
                job,
                model,
                resolved_model=logical_model,
                schema_only=True,
            )
            canonical_payload_str = json.dumps(payload, sort_keys=True)
            request_digest = _dispatch_request_digest(payload, policy)
            idempotency_key = f"{job.recipe_hash}:durable-queue-v2" if job.recipe_hash else job_id
            generation = recovery_generations.get(idx)
            if generation:
                idempotency_key += f":recovery:{generation}"

            if storage is not None:
                # Unconditional PUT (no if_none_match/if_match): job_id is a fresh UUID for
                # every call, so there is no concurrent-writer race to guard against here.
                # Stage after the pure preparation loop so these independent B2 uploads can use
                # a small bounded pool rather than making a 1,000-job checkpoint serial.
                payload_writes.append((payload_key, canonical_payload_str.encode("utf-8")))

            messages = _messages(job)
            in_tokens = estimate_tokens(payload.get("messages", messages))
            if payload.get("structured_output"):
                in_tokens += structured_output_tokens(payload["structured_output"])
            out_tokens = self._output_token_budget(job)
            priority = policy.priority if policy else 1

            policy_json_payload = _dispatch_policy_json_payload(policy, allowed)
            # Each model the job may run on (primary, additional and backup) gets its own count,
            # so the Worker can size it on any route without a ratio.
            job_models = [
                canonical_model(name)
                for name in (*allowed, *(getattr(policy, "backup_models", ()) or ()))
            ]
            counted = (
                typed_counts_by_model(job_models, payload["systemone"])
                if isinstance(payload.get("systemone"), Mapping)
                else counts_by_model(
                    job_models,
                    payload.get("messages", messages),
                    payload.get("structured_output"),
                    payload.get("tools"),
                )
            )
            if counted:
                policy_json_payload["input_tokens_by_model"] = counted
                # Review/69: marks the counts as tokenizer-v1 (provider tokens) so the
                # Worker can tell a counted job from a legacy one during rollout.
                policy_json_payload["input_token_count_source"] = "tokenizer-v1"

            prepared_jobs.append(
                {
                    "id": job_id,
                    "idempotency_key": idempotency_key,
                    "request_digest": request_digest,
                    "prompt_family": job.task,
                    "input_token_estimate": in_tokens,
                    "max_output_token_estimate": out_tokens,
                    "payload_key": payload_key,
                    "priority": priority,
                    "policy_json": json.dumps(policy_json_payload),
                }
            )
            job_meta.append((idx, job, structured_name, logical_model, job_id))

        def _stage_payload(item: tuple[str, bytes]) -> None:
            payload_key, payload_body = item
            storage.put_cas(payload_key, payload_body, "application/json")

        payload_stage_started = time.monotonic()
        if payload_writes:
            workers = min(_BATCH_B2_IO_MAX_WORKERS, len(payload_writes))
            if workers > 1:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    for _ in pool.map(_stage_payload, payload_writes):
                        pass
            else:
                _stage_payload(payload_writes[0])
        payload_stage_seconds = time.monotonic() - payload_stage_started

        headers = {"content-type": "application/json"}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"

        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", "v2/jobs:enqueue-batch")
        transport_retries = 0
        request_started = time.monotonic()
        for attempt in range(2):
            try:
                response = self._session.post(
                    url,
                    json={"jobs": prepared_jobs},
                    headers=headers,
                    timeout=self.config.timeout_seconds,
                )
            except requests.RequestException as exc:
                if attempt == 0:
                    transport_retries = 1
                    # The coordinator may have accepted the first request even though its response
                    # was lost. Retry the *same* prepared envelope: its ids/payload keys are
                    # idempotent, so this avoids re-staging every B2 payload under fresh keys.
                    _emit_v2_dispatch_event(
                        "enqueue-batch-transport-retry",
                        batch_size=len(prepared_jobs),
                        transport_retry=1,
                    )
                    continue
                _emit_v2_dispatch_event(
                    "enqueue-batch", batch_size=len(prepared_jobs), unknown=len(prepared_jobs)
                )
                raise LLMBackendError("LLM dispatch v2 enqueue-batch request failed") from exc
            break
        request_seconds = time.monotonic() - request_started

        if response.status_code == 429:
            self._mark_daily_ingest_exhausted()
            _emit_v2_dispatch_event(
                "enqueue-batch",
                batch_size=len(prepared_jobs),
                deferred=len(job_meta),
                http_status=response.status_code,
            )
            for idx, job, _sname, _lmodel, _jid in job_meta:
                policy = (
                    job.inputs.get("llm_policy") if isinstance(job.inputs, Mapping) else None
                ) or getattr(job, "policy", None)
                out[idx] = JobHandle(
                    task=job.task,
                    recipe_hash=job.recipe_hash,
                    backend="llm-dispatch-v2",
                    ref=f"deferred-429-{job.recipe_hash}",
                    structured_output=self._structured_output(job),
                    deferred_request=DeferredLLMRequest(
                        messages=tuple(_messages(job)),
                        policy=policy or LLMRequestPolicy(),
                        output_token_budget=self._output_token_budget(job),
                        timeout=_job_timeout(job),
                        max_tokens_mode=_job_max_tokens_mode(job),
                        typed_inputs=typed_job_inputs(job.inputs),
                    ),
                )
                telemetry_outcomes.append((job, "deferred", "http_429"))
            record_enqueue_outcomes(
                telemetry_outcomes,
                elapsed_seconds=time.monotonic() - enqueue_started,
                payload_stage_seconds=payload_stage_seconds,
                request_seconds=request_seconds,
                persist_seconds=0.0,
                transport_retries=transport_retries,
            )
            return [cast("JobResult | JobHandle", r) for r in out]

        if response.status_code != 200:
            _emit_v2_dispatch_event(
                "enqueue-batch",
                batch_size=len(prepared_jobs),
                unknown=len(prepared_jobs),
                http_status=response.status_code,
            )
            # Only the known allowance wording is carried over, never the response text itself.
            reason = f": {DAILY_QUOTA_ERROR}" if DAILY_QUOTA_ERROR in response.text else ""
            raise LLMBackendError(
                f"LLM dispatch v2 enqueue-batch returned HTTP {response.status_code}{reason}"
            )

        try:
            data = response.json()
        except (TypeError, ValueError) as exc:
            _emit_v2_dispatch_event(
                "enqueue-batch", batch_size=len(prepared_jobs), unknown=len(prepared_jobs)
            )
            raise LLMBackendError("LLM dispatch v2 enqueue-batch returned malformed JSON") from exc
        if not isinstance(data, Mapping):
            _emit_v2_dispatch_event(
                "enqueue-batch", batch_size=len(prepared_jobs), unknown=len(prepared_jobs)
            )
            raise LLMBackendError("LLM dispatch v2 enqueue-batch returned a malformed response")

        accepted_entries = data.get("accepted")
        rejected_entries = data.get("rejected")
        if not isinstance(accepted_entries, list) or not isinstance(rejected_entries, list):
            _emit_v2_dispatch_event(
                "enqueue-batch", batch_size=len(prepared_jobs), unknown=len(prepared_jobs)
            )
            raise LLMBackendError("LLM dispatch v2 enqueue-batch omitted per-job outcomes")

        # The coordinator echoes back each entry's `submitted_id` (this client's own job_id)
        # rather than requiring the caller to match on `id` -- on an idempotent replay, `id` is
        # the ORIGINAL row's canonical id, which differs from the fresh job_id a retry always
        # generates locally (coordinator.js's enqueueBatch). Matching on submitted_id (which is
        # always present and always equal to what this call sent) makes acceptance detection
        # correct for both a fresh insert and a replay; the canonical `id` becomes this job's
        # JobHandle ref so later poll_batch calls resolve it.
        accepted_by_submitted_id: dict[str, str] = {}
        rejected_by_id: dict[str, str] = {}
        try:
            for accepted in accepted_entries:
                if (
                    not isinstance(accepted, Mapping)
                    or not isinstance(accepted.get("submitted_id"), str)
                    or not isinstance(accepted.get("id"), str)
                ):
                    raise ValueError("malformed accepted entry")
                submitted_id = accepted["submitted_id"]
                if submitted_id in accepted_by_submitted_id:
                    raise ValueError("duplicate accepted entry")
                accepted_by_submitted_id[submitted_id] = accepted["id"]
            for rejected in rejected_entries:
                if (
                    not isinstance(rejected, Mapping)
                    or not isinstance(rejected.get("id"), str)
                    or not isinstance(rejected.get("reason"), str)
                ):
                    raise ValueError("malformed rejected entry")
                rejected_id = rejected["id"]
                if rejected_id in rejected_by_id:
                    raise ValueError("duplicate rejected entry")
                rejected_by_id[rejected_id] = rejected["reason"]
        except ValueError as exc:
            _emit_v2_dispatch_event(
                "enqueue-batch", batch_size=len(prepared_jobs), unknown=len(prepared_jobs)
            )
            raise LLMBackendError(
                "LLM dispatch v2 enqueue-batch returned malformed outcomes"
            ) from exc

        accepted_count = 0
        replayed_count = 0
        deferred_count = 0
        rejected_count = 0
        unknown_count = 0
        rejection_reasons: dict[str, int] = {}
        deferred_writes: list[tuple[int, JobHandle]] = []
        for idx, job, structured_name, logical_model, job_id in job_meta:
            if job_id in accepted_by_submitted_id:
                canonical_id = accepted_by_submitted_id[job_id]
                accepted_count += 1
                if canonical_id == job_id:
                    self._daily_ingest_admitted += 1
                    telemetry_outcomes.append((job, "fresh_admitted", None))
                else:
                    replayed_count += 1
                    telemetry_outcomes.append((job, "replayed", None))
                handle = JobHandle(
                    task=job.task,
                    recipe_hash=job.recipe_hash,
                    backend="llm-dispatch-v2",
                    ref=canonical_id,
                    structured_output=structured_name,
                    model=logical_model,
                )
                deferred_writes.append((idx, handle))
                out[idx] = handle
            else:
                reason = rejected_by_id.get(job_id, "unknown")
                rejection_reasons[reason] = rejection_reasons.get(reason, 0) + 1
                if reason in _DEFERRED_INGRESS_REASONS:
                    deferred_count += 1
                    telemetry_outcomes.append((job, "deferred", reason))
                    policy = (
                        job.inputs.get("llm_policy") if isinstance(job.inputs, Mapping) else None
                    ) or getattr(job, "policy", None)
                    purpose = getattr(policy, "purpose", None)
                    if reason in _INGRESS_CLOSED_REASONS:
                        self._mark_daily_ingest_exhausted()
                    elif (
                        reason in _INGRESS_PURPOSE_CLOSED_REASONS
                        and isinstance(purpose, str)
                        and purpose
                    ):
                        # Only this lane is spent: keep building for every other purpose this
                        # process runs, but stop paying to stage work this one cannot submit.
                        self._mark_purpose_ingest_exhausted(purpose)
                    handle = JobHandle(
                        task=job.task,
                        recipe_hash=job.recipe_hash,
                        backend="llm-dispatch-v2",
                        ref=f"deferred-{reason}-{job.recipe_hash}",
                        structured_output=self._structured_output(job),
                        deferred_request=DeferredLLMRequest(
                            messages=tuple(_messages(job)),
                            policy=policy or LLMRequestPolicy(),
                            output_token_budget=self._output_token_budget(job),
                            timeout=_job_timeout(job),
                            max_tokens_mode=_job_max_tokens_mode(job),
                            typed_inputs=typed_job_inputs(job.inputs),
                        ),
                    )
                    deferred_writes.append((idx, handle))
                    out[idx] = handle
                elif reason == "idempotency_conflict" and idx in prior_pending:
                    # In flight under its previous payload (e.g. across a payload-shape change):
                    # keep following the existing handle rather than failing the item.
                    telemetry_outcomes.append((job, "prior_pending", reason))
                    out[idx] = prior_pending[idx]
                elif reason == "idempotency_conflict":
                    rejected_count += 1
                    telemetry_outcomes.append((job, "rejected", reason))
                    out[idx] = LLMBackendError(
                        f"LLM dispatch v2 idempotency conflict for job {job_id}"
                    )
                elif reason == "unknown":
                    unknown_count += 1
                    telemetry_outcomes.append((job, "unknown", reason))
                    out[idx] = _LLMBatchItemError(
                        f"LLM dispatch v2 enqueue-batch omitted job {job_id}", retryable=True
                    )
                else:
                    rejected_count += 1
                    telemetry_outcomes.append((job, "rejected", reason))
                    message = f"LLM dispatch v2 rejected job {job_id}: {reason}"
                    out[idx] = (
                        LLMDispatchRejectedError(message, reason=reason)
                        if reason in _TERMINAL_INGRESS_REASONS
                        else LLMBackendError(message)
                    )

        def _persist_deferred(item: tuple[int, JobHandle]) -> None:
            idx, handle = item
            recipe_hash = jobs[idx].recipe_hash
            write_deferred(
                storage,
                recipe_hash,
                handle,
                recovery_context=recovery_contexts[idx],
                packet=packet_facts(jobs[idx].inputs),
            )

        persist_started = time.monotonic()
        if deferred_writes:
            workers = min(_BATCH_B2_IO_MAX_WORKERS, len(deferred_writes))
            if workers > 1:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    for _ in pool.map(_persist_deferred, deferred_writes):
                        pass
            else:
                _persist_deferred(deferred_writes[0])
        persist_seconds = time.monotonic() - persist_started

        _emit_v2_dispatch_event(
            "enqueue-batch",
            batch_size=len(prepared_jobs),
            accepted=accepted_count,
            replayed=replayed_count,
            deferred=deferred_count,
            rejected=rejected_count,
            unknown=unknown_count,
            transport_retry=transport_retries,
            **{f"rejected_{reason}": count for reason, count in sorted(rejection_reasons.items())},
        )
        record_enqueue_outcomes(
            telemetry_outcomes,
            elapsed_seconds=time.monotonic() - enqueue_started,
            payload_stage_seconds=payload_stage_seconds,
            request_seconds=request_seconds,
            persist_seconds=persist_seconds,
            transport_retries=transport_retries,
        )

        return [cast("JobResult | JobHandle | Exception", r) for r in out]

    def poll_batch(self, handles: Sequence[JobHandle]) -> dict[str, JobResult | None | Exception]:
        """Poll multiple v2 handles in a single request and fetch completed results directly
        from B2."""
        v2_handles = [h for h in handles if h.backend == "llm-dispatch-v2"]
        if not v2_handles:
            return {}
        if not self.config.dispatch_v2_url:
            return {h.ref: None for h in v2_handles}

        # The ingress Worker caps both enqueue and poll payloads. Callers such as
        # the daily deferred sweep deliberately hand us their whole pending registry, so enforce
        # that transport limit here rather than depending on every caller to remember it.
        results: dict[str, JobResult | None | Exception] = {}
        for start in range(0, len(v2_handles), _WORKER_BATCH_LIMIT):
            chunk = v2_handles[start : start + _WORKER_BATCH_LIMIT]
            try:
                results.update(self._poll_batch_chunk(chunk))
            except Exception as exc:  # noqa: BLE001 -- isolate one failed chunk from its siblings
                error = _LLMBatchItemError(
                    "LLM dispatch v2 poll-batch chunk was unavailable", retryable=True
                )
                error.__cause__ = exc
                results.update({handle.ref: error for handle in chunk})
                for task in sorted({handle.task for handle in chunk}):
                    record_submission_telemetry(
                        "llm_pending_poll",
                        task=task,
                        unknown=sum(handle.task == task for handle in chunk),
                        error=type(exc).__name__,
                    )
        return results

    def _record_outcomes(
        self,
        storage: Any,
        handles: Sequence[JobHandle],
        statuses: Mapping[str, Mapping[str, Any]],
        results: Mapping[str, JobResult | None | Exception],
        usage_by_ref: Mapping[str, Mapping[str, Any]],
    ) -> None:
        """Add one row per job this poll saw settle (review/78 §8.1). A requeued, pending or
        unreadable job has not settled and gets none."""
        if storage is None:
            return
        settled: list[tuple[JobHandle, Mapping[str, Any], str]] = []
        for handle in handles:
            status = statuses.get(handle.ref)
            value = results.get(handle.ref)
            if not status or status.get("state") not in ("completed", "failed"):
                continue
            if isinstance(value, JobResult):
                settled.append((handle, status, "completed"))
            elif isinstance(value, LLMStructuredOutputError):
                settled.append((handle, status, "invalid"))
            elif isinstance(value, LLMDispatchTerminalError):
                # A reply this poll rejected for the last time reports "completed" in the status.
                settled.append((handle, status, "failed"))
        if not settled:
            return
        with ThreadPoolExecutor(max_workers=min(_POLL_RESULT_MAX_WORKERS, len(settled))) as pool:
            packets = list(
                pool.map(lambda item: deferred_packet(storage, item[0].recipe_hash), settled)
            )
        rows = []
        for (handle, status, outcome), packet in zip(settled, packets, strict=True):
            facts = dict(status)
            value = results.get(handle.ref)
            if outcome == "failed" and not facts.get("terminal_reason"):
                failure_class = getattr(value, "failure_class", None)
                facts["terminal_reason"] = getattr(value, "terminal_reason", None) or (
                    f"provider_{failure_class}" if failure_class else None
                )
            rows.append(
                outcome_row(
                    answered_items=_answered_items(
                        handle.structured_output, value, (packet or {}).get("items")
                    ),
                    recipe_hash=handle.recipe_hash,
                    job_id=handle.ref,
                    result=outcome,
                    status=facts,
                    packet=packet,
                    usage=usage_by_ref.get(handle.ref),
                )
            )
        write_rows(storage, rows)

    def _poll_batch_chunk(
        self, v2_handles: Sequence[JobHandle]
    ) -> dict[str, JobResult | None | Exception]:
        """Poll one Worker-sized v2 status batch.

        Kept separate from :meth:`poll_batch` so each Worker-sized response can retain its
        per-handle outcomes. A bad terminal item becomes an exception for that handle; siblings
        remain authoritative and callers may isolate only the bad or unknown handles.
        """

        ids = [h.ref for h in v2_handles]
        headers = {"content-type": "application/json"}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"

        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", "v2/jobs:poll-batch")
        try:
            response = self._session.post(
                url,
                json={"ids": ids},
                headers=headers,
                timeout=self.config.timeout_seconds,
            )
        except requests.RequestException as exc:
            _emit_v2_dispatch_event(
                "poll-batch", batch_size=len(v2_handles), unknown=len(v2_handles)
            )
            raise LLMBackendError("LLM dispatch v2 poll-batch request failed") from exc

        if response.status_code != 200:
            _emit_v2_dispatch_event(
                "poll-batch",
                batch_size=len(v2_handles),
                unknown=len(v2_handles),
                http_status=response.status_code,
            )
            raise LLMBackendError(
                f"LLM dispatch v2 poll-batch returned HTTP {response.status_code}"
            )

        try:
            data = response.json()
        except (TypeError, ValueError) as exc:
            _emit_v2_dispatch_event(
                "poll-batch", batch_size=len(v2_handles), unknown=len(v2_handles)
            )
            raise LLMBackendError("LLM dispatch v2 poll-batch returned malformed JSON") from exc
        if not isinstance(data, Mapping) or not isinstance(data.get("statuses"), list):
            _emit_v2_dispatch_event(
                "poll-batch", batch_size=len(v2_handles), unknown=len(v2_handles)
            )
            raise LLMBackendError("LLM dispatch v2 poll-batch omitted per-handle outcomes")
        statuses: dict[str, Mapping[str, Any]] = {}
        try:
            for status in data["statuses"]:
                if not isinstance(status, Mapping) or not isinstance(status.get("id"), str):
                    raise ValueError("malformed status entry")
                status_id = status["id"]
                if status_id in statuses:
                    raise ValueError("duplicate status entry")
                statuses[status_id] = status
        except ValueError as exc:
            _emit_v2_dispatch_event(
                "poll-batch", batch_size=len(v2_handles), unknown=len(v2_handles)
            )
            raise LLMBackendError("LLM dispatch v2 poll-batch returned malformed outcomes") from exc
        missing = data.get("missing", [])
        if (
            not isinstance(missing, list)
            or any(not isinstance(ref, str) or ref not in ids for ref in missing)
            or set(missing).intersection(statuses)
        ):
            _emit_v2_dispatch_event(
                "poll-batch", batch_size=len(v2_handles), unknown=len(v2_handles)
            )
            raise LLMBackendError("LLM dispatch v2 poll-batch returned malformed absence proof")
        missing = set(missing)
        results: dict[str, JobResult | None | Exception] = {}
        storage = self._storage_client()
        usage_by_ref: dict[str, Mapping[str, Any]] = {}

        def _resolve_completed(
            h: JobHandle,
            result_key: str,
            completed_model: str | None = None,
            completed_route_id: str | None = None,
        ):
            """Fetch, validate and persist one completed job's result.

            Runs on a worker thread. Each handle touches only keys derived from its own
            ``recipe_hash`` (the result object, plus write_deferred's canonical record and index
            pointers), so concurrent handles never write the same key. Returns one of
            ``("pending", None)``, ``("error", exc)`` or ``("done", JobResult)`` rather than
            mutating shared state, so the caller merges everything on the main thread.

            ``completed_model``, when the Worker's poll-batch response supplied one, is the model
            actually served by the route the job completed on (resolved from its durable
            ``lease_route_id``) -- not necessarily ``h.model``, which is only ever the PRIMARY
            model guessed at enqueue time (``allowed_models[0]``) and never updated afterward. A
            job that escalated to a backup model must be recorded as such; falling back to
            ``h.model`` here would silently misattribute a backup's result to the primary model.
            """
            try:
                # A concurrent consumer may have persisted this recipe and retired its B2
                # result since our status read. Prefer the canonical completed record.
                local = look_up_deferred(storage, h.recipe_hash)
                if isinstance(local, JobResult):
                    if isinstance(local.output, Mapping) and isinstance(
                        local.output.get("usage"), Mapping
                    ):
                        usage_by_ref[h.ref] = local.output["usage"]
                    return "done", local
                raw = storage.get_bytes(result_key) if storage is not None else None
                body = raw[0] if raw else None
                if not body:
                    # Never persist an empty/unreadable result as completed: per
                    # citypods/compute/llm_deferred.py's write_deferred, a completed record is
                    # terminal and never downgraded back to pending, so caching {} here would be
                    # permanent. Treat it as still pending; a later poll (once B2
                    # read-after-write consistency catches up) can resolve it correctly.
                    return "pending", None
                is_sse = result_key.endswith(".sse")
                if is_sse:
                    output = assemble_chat_stream(body)
                    # Before the schema check: a rejected reply used tokens too.
                    if isinstance(output.get("usage"), Mapping):
                        usage_by_ref[h.ref] = output["usage"]
                    if h.structured_output:
                        problem = structured_reply_problem(output)
                        if problem is not None:
                            return "reject", (result_key, problem)
                else:
                    output = json.loads(body.decode("utf-8"))
                if isinstance(output, Mapping) and isinstance(output.get("usage"), Mapping):
                    usage_by_ref[h.ref] = output["usage"]
                res = self._completed_dispatch_result(
                    task=h.task,
                    recipe_hash=h.recipe_hash,
                    output=output,
                    structured_output=h.structured_output,
                    model=completed_model or h.model,
                    route_id=completed_route_id,
                )
                if completed_route_id:
                    route = ROUTE_REGISTRY.get(completed_route_id)
                    if route is not None:
                        res = replace(
                            res,
                            upstream_model=route.upstream_model or None,
                        )
                write_deferred(storage, h.recipe_hash, res)
            except LLMBackendError as exc:
                return "error", exc
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                # A stored result that isn't valid UTF-8/JSON must fail only THIS job. Before the
                # parallel rewrite an uncaught exception here would abort the serial for-loop
                # partway through, losing every handle after it in iteration order; under
                # list(pool.map(...)) the blast radius is worse -- ALL results are collected
                # before any are merged, so one bad body would silently lose every sibling's
                # already-resolved outcome too. Wrap and return it exactly like a validation
                # failure instead.
                return "error", LLMBackendError(
                    f"LLM dispatch v2 unreadable result body for job {h.ref}: {exc}"
                )
            except Exception as exc:  # noqa: BLE001 -- isolate storage failure to this job
                error = LLMBackendError(f"LLM dispatch v2 result resolution failed for job {h.ref}")
                error.__cause__ = exc
                return "error", error
            return "done", res

        # Partition first, so the B2-bound work is a single parallel phase. Everything else here
        # is pure bookkeeping over the already-fetched statuses.
        completed: list[tuple[JobHandle, str, str | None, str | None]] = []
        payload_keys: dict[str, str | None] = {}
        for h in v2_handles:
            st = statuses.get(h.ref)
            if not st:
                # Only the new explicit absence list is authoritative. Old Workers and partial
                # responses retain the existing unknown/retry path, never destructive recovery.
                local = look_up_deferred(storage, h.recipe_hash) if h.ref in missing else None
                if isinstance(local, JobResult):
                    results[h.ref] = local
                elif h.ref in missing:
                    results[h.ref] = LLMDispatchMissingError(
                        f"LLM dispatch v2 confirmed missing job {h.ref}"
                    )
                else:
                    results[h.ref] = _LLMBatchItemError(
                        f"LLM dispatch v2 poll-batch omitted job {h.ref}", retryable=True
                    )
                continue
            state = st.get("state")
            if state == "completed" and st.get("result_key"):
                route_id = st.get("route_id")
                if route_id is not None and not isinstance(route_id, str):
                    results[h.ref] = LLMBackendError(
                        "LLM dispatch v2 poll-batch returned malformed route identity"
                    )
                    continue
                completed.append((h, st["result_key"], st.get("model"), route_id))
                payload_keys[h.ref] = st.get("payload_key")
            elif state == "failed":
                results[h.ref] = LLMDispatchTerminalError(
                    f"LLM dispatch v2 job {h.ref} failed permanently",
                    terminal_reason=st.get("terminal_reason"),
                    terminal_catalog_digest=st.get("terminal_catalog_digest"),
                    diagnostic=st.get("terminal_diagnostic"),
                    payload_key=st.get("payload_key"),
                )
            else:
                results[h.ref] = None

        # Each completed job costs several sequential B2 round trips (the result GET, plus
        # write_deferred's own read/pointer/canonical writes), and they are pure I/O wait. Running
        # them serially made the daily sweep's runtime scale with the number of completions; a
        # small pool cuts that several-fold without changing any per-handle semantics. Ordering is
        # irrelevant -- results are keyed by ref, and the handles are independent.
        resolved: list[tuple[JobHandle, str, Any]] = []
        if completed:
            workers = min(_POLL_RESULT_MAX_WORKERS, len(completed))
            if workers > 1:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    outcomes = list(pool.map(lambda item: _resolve_completed(*item), completed))
            else:
                outcomes = [_resolve_completed(*item) for item in completed]
            for (h, _key, _model, _route_id), (kind, value) in zip(
                completed, outcomes, strict=True
            ):
                resolved.append((h, kind, value))

        acked_refs: list[str] = []
        consumed: list[tuple[str, str, str | None]] = []
        result_keys = {h.ref: key for h, key, _model, _route_id in completed}
        for h, kind, value in resolved:
            if kind == "done":
                results[h.ref] = value
                acked_refs.append(h.ref)
                consumed.append((h.ref, result_keys[h.ref], payload_keys.get(h.ref)))
            elif kind == "reject":
                rej_key, failure_class = value
                outcome = self._reject_result(h.ref, rej_key, failure_class)
                status = outcome.get("status") if isinstance(outcome, Mapping) else None
                if status in ("requeued", "failed"):
                    if storage is not None and hasattr(storage, "delete"):
                        try:
                            storage.delete(rej_key)
                        except Exception:  # noqa: BLE001 -- best-effort result cleanup
                            pass
                if status in ("requeued", "ignored"):
                    results[h.ref] = None
                elif status == "failed":
                    results[h.ref] = LLMDispatchTerminalError(
                        f"LLM dispatch v2 job {h.ref} failed permanently",
                        terminal_reason=outcome.get("terminal_reason")
                        or f"provider_{failure_class}",
                        diagnostic={"failure_class": failure_class, "status": 200},
                        payload_key=payload_keys.get(h.ref),
                    )
                elif status == "unsupported":
                    # Older Worker without /v2/jobs:reject-result: keep legacy behavior.
                    results[h.ref] = LLMStructuredOutputError(
                        "structured dispatched response failed Pydantic validation",
                    )
                else:
                    # Ambiguous network/5xx error: the coordinator may already have requeued the
                    # job, so do NOT emit LLMStructuredOutputError (which triggers schema-retry).
                    results[h.ref] = LLMBackendError(
                        f"LLM dispatch v2 reject-result failed for job {h.ref}",
                    )
            elif kind == "error":
                results[h.ref] = value
            else:
                results[h.ref] = None

        # Only now, with each result durably in the deferred registry, tell the coordinator it may
        # retire those jobs and their B2 objects. Deliberately excludes the "error" handles: a
        # result that failed structured-output validation is exactly what the sweep's
        # schema-correction path re-reads, so its row must survive.
        retired = self._retire_consumed(storage, consumed) if consumed else set()
        self._ack_batch([ref for ref in acked_refs if ref not in retired])
        self._record_outcomes(storage, v2_handles, statuses, results, usage_by_ref)

        _emit_v2_dispatch_event(
            "poll-batch",
            batch_size=len(v2_handles),
            completed=sum(isinstance(value, JobResult) for value in results.values()),
            pending=sum(value is None for value in results.values()),
            failed=sum(
                isinstance(value, Exception)
                and not isinstance(value, (_LLMBatchItemError, LLMDispatchMissingError))
                for value in results.values()
            ),
            missing=sum(isinstance(value, LLMDispatchMissingError) for value in results.values()),
            unknown=sum(isinstance(value, _LLMBatchItemError) for value in results.values()),
        )
        by_task: dict[str, dict[str, int]] = {}
        for handle in v2_handles:
            value = results.get(handle.ref)
            if handle.ref not in results or isinstance(value, _LLMBatchItemError):
                outcome = "unknown"
            elif isinstance(value, LLMDispatchMissingError):
                outcome = "missing"
            elif isinstance(value, Exception):
                outcome = "failed"
            elif isinstance(value, JobResult):
                outcome = "completed"
            else:
                outcome = "pending"
            counts = by_task.setdefault(handle.task, {})
            counts[outcome] = counts.get(outcome, 0) + 1
        for task, counts in sorted(by_task.items()):
            record_submission_telemetry("llm_pending_poll", task=task, **counts)

        return results

    def _retire_consumed(
        self, storage, consumed: Sequence[tuple[str, str, str | None]]
    ) -> set[str]:
        """Delete consumed jobs' B2 objects, then retire their rows. Returns the retired refs.

        Safety is by consumption, not age: ``consumed`` holds only jobs the coordinator reported
        ``completed`` whose result this call has already persisted with ``write_deferred``, and
        the keys are the ones the coordinator reported for THAT row. The Worker deletes a row only
        if it is still ``completed`` with the same ``result_key`` (a job superseded after our
        poll is left alone). Anything not retired -- a delete failure, an older Worker, a
        superseded row -- falls back to the plain ack and the Worker's scheduled cleanup. A
        concurrent consumer that polled before the delete sees the missing result as pending, not
        an error (see ``_resolve_completed``), and finds the persisted record on its next lookup.
        Best-effort: never turns a successful poll into an error.
        """
        if (
            not self.config.dispatch_v2_client_retire
            or not self.config.dispatch_v2_url
            or storage is None
            or not hasattr(storage, "delete")
        ):
            return set()

        def _delete(item: tuple[str, str, str | None]) -> tuple[str, str] | None:
            ref, result_key, payload_key = item
            try:
                for key in (payload_key, result_key):
                    if key:
                        storage.delete(key)
            except Exception:  # noqa: BLE001 -- leave this job to the ack/cleanup path
                return None
            return ref, result_key

        workers = min(_POLL_RESULT_MAX_WORKERS, len(consumed))
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                deleted = [item for item in pool.map(_delete, consumed) if item]
        else:
            deleted = [item for item in map(_delete, consumed) if item]
        if not deleted:
            return set()

        headers = {"content-type": "application/json"}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        retired = self._post_retire_items(
            [{"id": ref, "result_key": key} for ref, key in deleted], headers
        )
        _emit_v2_dispatch_event(
            "retire-batch", batch_size=len(consumed), deleted=len(deleted), retired=len(retired)
        )
        return retired

    def retire_failed_dispatched(self, storage, handle: JobHandle, error: Exception) -> bool:
        """Retire a failed v2 job by consumption (P6). Best-effort; True once the row is gone.

        Call only after the terminal failure is durably recorded client-side (the sweep's failure
        marker, written before the pending handle is deleted). Deletes the failed row's B2
        payload, then asks the coordinator to delete the row only while it is still ``failed``
        with that same ``payload_key``. Anything else -- no payload key from an older Worker, a
        delete failure, a superseded row -- falls back to the Worker's age-based cleanup.
        Schema correction re-reads *completed* results only, so it is unaffected; the failure
        itself stays visible in the marker, ``route_failures`` and the AI Gateway log.
        """
        payload_key = getattr(error, "payload_key", None)
        if (
            not getattr(error, "marker_persisted", False)
            or handle.backend != "llm-dispatch-v2"
            or not payload_key
            or not self.config.dispatch_v2_client_retire
            or not self.config.dispatch_v2_url
            or storage is None
            or not hasattr(storage, "delete")
        ):
            return False
        try:
            storage.delete(payload_key)
        except Exception:  # noqa: BLE001 -- leave this job to the Worker's cleanup
            return False
        headers = {"content-type": "application/json"}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        retired = self._post_retire_items(
            [{"id": handle.ref, "state": "failed", "payload_key": payload_key}], headers
        )
        _emit_v2_dispatch_event(
            "retire-batch", batch_size=1, deleted=1, retired=len(retired), state="failed"
        )
        return handle.ref in retired

    def _post_retire_items(self, items: list[dict[str, str]], headers: dict[str, str]) -> set[str]:
        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", "v2/jobs:retire-batch")
        retired: set[str] = set()
        for start in range(0, len(items), _WORKER_BATCH_LIMIT):
            chunk = items[start : start + _WORKER_BATCH_LIMIT]
            try:
                response = self._session.post(
                    url,
                    json={"items": chunk},
                    headers=headers,
                    timeout=self.config.timeout_seconds,
                )
                if response.status_code != 200:
                    continue
                body = response.json()
            except (requests.RequestException, ValueError):
                continue
            # Untrusted shape: a malformed body must not raise out of the poll (the results are
            # already persisted), and only refs this chunk actually sent may count as retired.
            reported = body.get("retired") if isinstance(body, dict) else None
            if not isinstance(reported, list):
                continue
            sent = {item["id"] for item in chunk}
            retired.update(ref for ref in reported if isinstance(ref, str) and ref in sent)
        return retired

    def _reject_result(
        self, job_id: str, result_key: str, failure_class: str
    ) -> Mapping[str, Any] | None:
        """Report an empty or invalid structured raw streamed reply back to the coordinator.

        Returns the coordinator response mapping on HTTP 200, or ``None`` if the endpoint is
        unavailable (older Worker or transient request error), leaving the job un-acked so nothing
        is lost.
        """
        if not self.config.dispatch_v2_url:
            return None
        headers = {"content-type": "application/json"}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", "v2/jobs:reject-result")
        try:
            response = self._session.post(
                url,
                json={
                    "id": job_id,
                    "result_key": result_key,
                    "failure_class": failure_class,
                },
                headers=headers,
                timeout=self.config.timeout_seconds,
            )
            if response.status_code in (404, 405):
                return {"status": "unsupported"}
            if response.status_code != 200:
                return None
            body = response.json()
            return body if isinstance(body, Mapping) else None
        except (requests.RequestException, ValueError):
            return None

    def _ack_batch(self, refs: Sequence[str]) -> None:
        """Tell the v2 coordinator these jobs' results are durably persisted client-side.

        The coordinator retires an acked job immediately instead of holding it for
        ``COMPLETED_RETENTION_DAYS`` (38), which is what keeps its SQLite `jobs` table and the
        matching B2 payload/result objects small -- see review/44 "Consumption ack". Call this
        only after ``write_deferred`` has succeeded for every ref.

        Best-effort by design: the result is already durable on our side, so a failed ack costs
        nothing but a later purge. It must never turn a successful poll into an error.
        """
        if not refs or not self.config.dispatch_v2_url:
            return
        headers = {"content-type": "application/json"}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", "v2/jobs:ack-batch")
        for start in range(0, len(refs), _WORKER_BATCH_LIMIT):
            chunk = list(refs[start : start + _WORKER_BATCH_LIMIT])
            try:
                self._session.post(
                    url, json={"ids": chunk}, headers=headers, timeout=self.config.timeout_seconds
                )
            except requests.RequestException:
                return

    def cancel_batch(self, refs: Sequence[str]) -> Mapping[str, tuple[str, ...]]:
        """Cancel submitted v2 jobs that no longer have a consumer.

        This is intentionally limited to coordinator-backed UUID references.  Legacy v1 handles
        are left to their now-idle worker/TTL path; sending them to a v2 endpoint would create an
        ambiguous cross-worker cancellation contract.
        """
        if not refs or not self.config.dispatch_v2_url:
            return {"cancelled": (), "in_flight": (), "not_found": ()}
        headers = {"content-type": "application/json"}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", "v2/jobs:cancel-batch")
        combined: dict[str, list[str]] = {"cancelled": [], "in_flight": [], "not_found": []}
        for start in range(0, len(refs), _WORKER_BATCH_LIMIT):
            try:
                response = self._session.post(
                    url,
                    json={"ids": list(refs[start : start + _WORKER_BATCH_LIMIT])},
                    headers=headers,
                    timeout=self.config.timeout_seconds,
                )
                if response.status_code != 200:
                    raise LLMBackendError(
                        f"LLM dispatch v2 cancel-batch returned HTTP {response.status_code}"
                    )
                data = response.json()
                if not isinstance(data, Mapping):
                    raise LLMBackendError("LLM dispatch v2 cancel-batch returned malformed JSON")
                for key in combined:
                    values = data.get(key, [])
                    if not isinstance(values, list) or not all(
                        isinstance(value, str) for value in values
                    ):
                        raise LLMBackendError(
                            "LLM dispatch v2 cancel-batch returned malformed results"
                        )
                    combined[key].extend(values)
            except requests.RequestException as exc:
                raise LLMBackendError("LLM dispatch v2 cancel-batch request failed") from exc
        return {key: tuple(value) for key, value in combined.items()}

    def terminal_feed(
        self, cursor: Mapping[str, Any] | None, *, limit: int = 500
    ) -> Mapping[str, Any]:
        """Read one bounded v2 terminal feed page without observing pending jobs."""
        if not self.config.dispatch_v2_url:
            raise LLMBackendError("LLM dispatch v2 terminal feed requires LLM_DISPATCH_V2_URL")
        headers = {"content-type": "application/json"}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", "v2/jobs:terminal-feed")
        try:
            response = self._session.post(
                url,
                json={"cursor": cursor, "limit": limit},
                headers=headers,
                timeout=self.config.timeout_seconds,
            )
        except requests.RequestException as exc:
            raise LLMBackendError(f"LLM dispatch v2 terminal-feed request failed: {exc}") from exc
        if response.status_code != 200:
            error_body = response.text.replace("\n", " ")[:300]
            raise LLMBackendError(
                f"LLM dispatch v2 terminal-feed returned HTTP {response.status_code}: {error_body}"
            )
        try:
            data = response.json()
        except (TypeError, ValueError) as exc:
            raise LLMBackendError("LLM dispatch v2 terminal-feed returned malformed JSON") from exc
        if not isinstance(data, Mapping) or not isinstance(data.get("terminals"), list):
            raise LLMBackendError("LLM dispatch v2 terminal-feed returned malformed data")
        return data

    def dispatch_v2_stats(self, *, limit: int = 20, detail: bool = False) -> Mapping[str, Any]:
        """Return the v2 scheduler's bounded, authenticated operational snapshot.

        This is deliberately separate from :meth:`poll_batch`: the snapshot describes the
        scheduler's whole queue, while polling observes only the client's deferred handles. It
        carries no prompt or completion content and lets the deferred sweep distinguish an empty
        client registry from a coordinator that is still carrying work. ``detail`` remains opt-in
        because detailed scheduler diagnostics read historical queue state; routine producer
        telemetry must retain the constant-cost default snapshot.
        """
        if not self.config.dispatch_v2_url:
            raise LLMBackendError("LLM dispatch v2 stats requires LLM_DISPATCH_V2_URL")
        headers = {}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        query = f"detail=1&limit={limit}" if detail else f"limit={limit}"
        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", f"v2/stats?{query}")
        try:
            response = self._session.get(url, headers=headers, timeout=self.config.timeout_seconds)
        except requests.RequestException as exc:
            raise LLMBackendError("LLM dispatch v2 stats request failed") from exc
        if response.status_code != 200:
            raise LLMBackendError(f"LLM dispatch v2 stats returned HTTP {response.status_code}")
        try:
            data = response.json()
        except (TypeError, ValueError) as exc:
            raise LLMBackendError("LLM dispatch v2 stats returned malformed JSON") from exc
        if not isinstance(data, Mapping):
            raise LLMBackendError("LLM dispatch v2 stats returned a malformed response")
        return data

    def dispatch_v2_ingress_status(self, purpose: str | None = None) -> Mapping[str, Any]:
        """Return the v2 coordinator's admission preflight for ``purpose``.

        Read-only on the Worker. ``open`` says whether a new job for this purpose would be
        admitted right now and ``reasons`` why not (daily row budget, pending-queue cap, daily job
        cap, the lane's own budget). Advisory: enqueue re-checks everything.
        """
        if not self.config.dispatch_v2_url:
            raise LLMBackendError("LLM dispatch v2 ingress status requires LLM_DISPATCH_V2_URL")
        headers = {}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        query = f"?{urlencode({'purpose': purpose})}" if purpose else ""
        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", f"v2/ingress-status{query}")
        try:
            response = self._session.get(url, headers=headers, timeout=self.config.timeout_seconds)
        except requests.RequestException as exc:
            raise LLMBackendError("LLM dispatch v2 ingress status request failed") from exc
        if response.status_code != 200:
            raise LLMBackendError(
                f"LLM dispatch v2 ingress status returned HTTP {response.status_code}"
            )
        try:
            data = response.json()
        except (TypeError, ValueError) as exc:
            raise LLMBackendError("LLM dispatch v2 ingress status returned malformed JSON") from exc
        if not isinstance(data, Mapping) or not isinstance(data.get("open"), bool):
            raise LLMBackendError("LLM dispatch v2 ingress status returned a malformed response")
        return data

    def dispatch_v2_route_stats(self) -> Mapping[str, Any]:
        """Return the v2 Worker's cheap per-route view (``GET /v2/stats?routes=1``).

        Read-only and unmetered: one row per route that has a ledger, never the job scan that
        ``?detail=1`` does (about 79,000 Durable Object rows a call, the 2026-10-13 outage).
        """
        if not self.config.dispatch_v2_url:
            raise LLMBackendError("LLM dispatch v2 route stats require LLM_DISPATCH_V2_URL")
        headers = {}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", "v2/stats?routes=1")
        try:
            response = self._session.get(url, headers=headers, timeout=self.config.timeout_seconds)
        except requests.RequestException as exc:
            raise LLMBackendError("LLM dispatch v2 route stats request failed") from exc
        if response.status_code != 200:
            raise LLMBackendError(
                f"LLM dispatch v2 route stats returned HTTP {response.status_code}"
            )
        try:
            data = response.json()
        except (TypeError, ValueError) as exc:
            raise LLMBackendError("LLM dispatch v2 route stats returned malformed JSON") from exc
        if not isinstance(data, Mapping) or not isinstance(
            (data.get("routes") or {}).get("all"), list
        ):
            raise LLMBackendError("LLM dispatch v2 route stats returned a malformed response")
        return data

    def dispatch_v2_pack_ceiling(
        self, model: str, prompt_family: str, *, output_budget: int = 0
    ) -> Mapping[str, Any]:
        """Return the Worker's packing preflight for ``model`` and ``prompt_family``.

        Read-only (``GET /v2/calibration?model=``): ``pack_ceiling_input_estimate`` is the largest
        chars/4 input estimate a packet may carry and still be admissible on the smallest free
        route of the model, from its tightest size limit over the p95 packing ratio (review/55).
        An ``output_budget`` also reserves that many tokens inside the route's context and burst
        limits, and ``pack_ceiling_token_limit`` gives the matching provider-token limit for a
        producer that counts with the model's own tokenizer.
        """
        if not self.config.dispatch_v2_url:
            raise LLMBackendError("LLM dispatch v2 packing ceiling requires LLM_DISPATCH_V2_URL")
        headers = {}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        params: dict[str, Any] = {"model": model, "prompt_family": prompt_family}
        budget = _positive_int(output_budget)
        if budget is not None:
            params["output_budget"] = budget
        query = urlencode(params)
        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", f"v2/calibration?{query}")
        try:
            response = self._session.get(url, headers=headers, timeout=self.config.timeout_seconds)
        except requests.RequestException as exc:
            raise LLMBackendError("LLM dispatch v2 packing ceiling request failed") from exc
        if response.status_code != 200:
            raise LLMBackendError(
                f"LLM dispatch v2 packing ceiling returned HTTP {response.status_code}"
            )
        try:
            data = response.json()
        except (TypeError, ValueError) as exc:
            raise LLMBackendError(
                "LLM dispatch v2 packing ceiling returned malformed JSON"
            ) from exc
        if not isinstance(data, Mapping):
            raise LLMBackendError("LLM dispatch v2 packing ceiling returned a malformed response")
        return data

    def dispatch_v2_calibration(self, route_id: str, prompt_family: str) -> Mapping[str, Any]:
        """Return the input ratio the v2 claim applies to ``route_id`` and ``prompt_family``.

        Read-only on the Worker (one calibration row). ``input_ratio_effective`` is what the
        claim multiplies a job's chars/4 estimate by before comparing it with the route's
        ``hard_input_ceiling``.
        """
        if not self.config.dispatch_v2_url:
            raise LLMBackendError("LLM dispatch v2 calibration requires LLM_DISPATCH_V2_URL")
        headers = {}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        query = urlencode({"route_id": route_id, "prompt_family": prompt_family})
        url = urljoin(self.config.dispatch_v2_url.rstrip("/") + "/", f"v2/calibration?{query}")
        try:
            response = self._session.get(url, headers=headers, timeout=self.config.timeout_seconds)
        except requests.RequestException as exc:
            raise LLMBackendError("LLM dispatch v2 calibration request failed") from exc
        if response.status_code != 200:
            raise LLMBackendError(
                f"LLM dispatch v2 calibration returned HTTP {response.status_code}"
            )
        try:
            data = response.json()
        except (TypeError, ValueError) as exc:
            raise LLMBackendError("LLM dispatch v2 calibration returned malformed JSON") from exc
        ratio = data.get("input_ratio_effective") if isinstance(data, Mapping) else None
        if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not ratio > 0:
            raise LLMBackendError("LLM dispatch v2 calibration returned a malformed response")
        return data

    def _settle_dispatched_reservation(self, handle: JobHandle, output: Mapping[str, Any]) -> None:
        """Settle a Worker-owned reservation from its terminal raw response.

        This deliberately precedes structured-output validation at reconciliation time: malformed
        output still consumed the provider request and must not leave its quota reservation
        inflight while the sweep submits its bounded corrective retry.
        """
        if handle.owner is not None and handle.model is not None and self.storage is not None:
            route = ROUTE_REGISTRY.get(handle.route_id) if handle.route_id else None
            if route is None:
                # A physical route can be retired between queue submission and reconciliation.
                # Locate its persisted reservation before falling back to a currently configured
                # logical candidate: settlement/release must use the physical ledger key that was
                # actually charged, not whichever provider happens to rank first today.
                ledger, _ = load_llm_budget_cas(self.storage)
                reservation_route_id = ledger.find_inflight_owner(handle.owner)
                if reservation_route_id:
                    route = LLMRoute(
                        model=handle.model,
                        transport="direct",
                        free=True,
                        quota=QuotaPolicy(),
                        pricing=PricingPolicy(),
                        route_id=reservation_route_id,
                    )
                else:
                    route = (ROUTE_CANDIDATES.get(canonical_model(handle.model)) or (None,))[0]
            if route is not None and getattr(self.storage, "cas_capable", False):
                # Price against the rate captured on the handle at reservation time, not
                # whatever `ROUTES` says right now -- config can change between a dispatch and
                # its eventual reconciliation. Fall back to an uncosted token-only settlement for
                # a handle that predates this field rather than guessing a rate.
                if handle.input_per_token is not None and handle.output_per_token is not None:
                    actual_tokens, actual_cost = _priced_actual(
                        output,
                        input_per_token=handle.input_per_token,
                        output_per_token=handle.output_per_token,
                    )
                else:
                    actual_tokens, actual_cost = _usage_tokens(output), None
                settle_route_reservation(
                    self.storage,
                    handle.owner,
                    handle.model,
                    route=route,
                    actual_tokens=actual_tokens,
                    actual_cost=actual_cost,
                    # `None` for a handle written before this field existed -- `settle()` leaves
                    # the request count untouched rather than guessing, same as it already does
                    # for `actual_tokens`/`actual_cost` on an unpriced legacy handle.
                    actual_requests=handle.attempted_requests,
                )

    def retry_malformed_dispatched(self, handle: JobHandle) -> JobHandle:
        """Clone a completed request with one corrective instruction."""
        if handle.backend != "llm-dispatch-v2":
            raise LLMBackendError(
                f"schema correction is not supported for backend {handle.backend!r}"
            )
        return self._retry_malformed_dispatched_v2(handle)

    def _retry_malformed_dispatched_v2(self, handle: JobHandle) -> JobHandle:
        """Stage and enqueue one v2 schema-correction payload.

        The v2 ingress cannot read B2, so the corrected request is written first and its digest
        and token estimate are sent alongside the payload key. The coordinator clones the source
        job's policy and output budget into a new idempotency namespace, then the malformed source
        is consumption-acked by the caller after the replacement handle and correction marker are
        durable.
        """
        if not self.config.dispatch_v2_url:
            raise LLMBackendError("schema correction requires LLM_DISPATCH_V2_URL")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,128}", handle.ref):
            raise LLMBackendError(
                "LLM schema-correction requires a valid dispatch v2 job reference"
            )

        storage = self._storage_client()
        if storage is None:
            raise LLMBackendError("LLM schema correction requires a storage backend")
        original_key = f"payloads/{handle.ref}/request.json"
        raw = storage.get_bytes(original_key)
        body = raw[0] if raw else None
        if body is None:
            raise LLMBackendError("LLM schema-correction could not read the original v2 payload")
        try:
            payload = json.loads(body)
        except (TypeError, ValueError) as exc:
            raise LLMBackendError(
                "LLM schema-correction found an invalid original v2 payload"
            ) from exc
        if not isinstance(payload, Mapping) or not isinstance(payload.get("messages"), list):
            raise LLMBackendError("LLM schema-correction found no valid messages in the v2 payload")

        corrected_messages = [dict(message) for message in payload["messages"]]
        corrected_messages.append(
            {
                "role": "user",
                "content": (
                    "Retry this task. Your previous response failed local schema validation. "
                    "Return only one JSON object that exactly matches the requested response "
                    "schema. Put the JSON in the assistant message content; reasoning text alone "
                    "is not a response."
                ),
            }
        )
        if getattr(handle, "task", "") == "agenda-chapter-locate":
            corrected_messages.append(
                {
                    "role": "user",
                    "content": (
                        "For this locator retry, use only supplied transcript unit IDs and times. "
                        "If distinct agenda items share one start time, reconsider the conflicting "
                        "anchors: use another supplied unit only for a transcript-supported later "
                        "start; otherwise keep the most specific chapter and omit a more general "
                        "duplicate heading. Never invent a timestamp or add an arbitrary offset."
                    ),
                }
            )
        corrected_payload = dict(payload)
        corrected_payload["messages"] = corrected_messages
        if handle.structured_output and not corrected_payload.get("structured_output"):
            # Legacy quota deferrals lost the contract before the original payload was staged.
            corrected_payload["structured_output"] = {
                "name": handle.structured_output,
                "schema": response_model(handle.structured_output).model_json_schema(),
            }
        canonical_payload = json.dumps(corrected_payload, sort_keys=True)
        # Keep this key stable across a lost HTTP response and a client retry. The corrected
        # payload is deterministic, so overwriting this one source-specific object cannot change
        # an already-accepted correction and avoids orphaning a fresh object on every retry.
        corrected_key = f"payloads/{handle.ref}/schema-correction.json"
        request_digest = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
        input_token_estimate = estimate_tokens(corrected_messages)
        if corrected_payload.get("structured_output"):
            input_token_estimate += structured_output_tokens(corrected_payload["structured_output"])

        try:
            storage.put_cas(
                corrected_key,
                canonical_payload.encode("utf-8"),
                "application/json",
            )
        except Exception as exc:
            raise LLMBackendError("LLM schema-correction payload staging failed") from exc

        headers = {"content-type": "application/json"}
        if self.config.dispatch_v2_auth_token:
            headers["authorization"] = f"Bearer {self.config.dispatch_v2_auth_token}"
        url = urljoin(
            self.config.dispatch_v2_url.rstrip("/") + "/",
            f"v2/jobs/{handle.ref}:schema-retry",
        )
        body = {
            "corrected_payload_key": corrected_key,
            "corrected_request_digest": request_digest,
            "corrected_input_token_estimate": input_token_estimate,
        }
        try:
            response = self._session.post(
                url,
                json=body,
                headers=headers,
                timeout=self.config.timeout_seconds,
            )
            if response.status_code != 200:
                raise LLMBackendError(
                    f"LLM schema-correction enqueue returned HTTP {response.status_code}"
                )
            response_body = response.json()
            ref = response_body.get("id") if isinstance(response_body, Mapping) else None
            if not isinstance(ref, str) or not ref:
                raise LLMBackendError("LLM schema-correction response omitted a v2 job reference")
            _emit_v2_dispatch_event(
                "schema-retry", batch_size=1, schema_retry=1, singleton_fallback=0
            )
        except requests.RequestException as exc:
            # The request may have reached the Worker before the connection failed. Keep the
            # deterministic payload so a retry can safely reuse it if the clone was accepted.
            raise LLMBackendError("LLM schema-correction enqueue failed") from exc
        except (LLMBackendError, TypeError, ValueError):
            raise

        return JobHandle(
            task=handle.task,
            recipe_hash=handle.recipe_hash,
            backend="llm-dispatch-v2",
            ref=ref,
            structured_output=handle.structured_output,
            model=handle.model,
        )

    def ack_dispatched_ref(self, handle: JobHandle) -> None:
        """Ack a corrected dispatch after its replacement handle is durably persisted."""
        if handle.backend == "llm-dispatch-v2":
            self._ack_batch([handle.ref])

    poll = reconcile


class BatchingDispatchBackend:
    """Run-scoped collector for independent v2 queue-only jobs.

    Callers that already process their inputs concurrently can use this adapter without changing
    their per-item finalize path: a new queue-only job receives an ordinary pending ``JobHandle``
    immediately, while :meth:`flush` later submits all collected jobs through the v2 bulk API.
    Completed or already-pending deferred records still pass through the wrapped backend unchanged,
    so a retry can finalize cached work in the same run as before.

    This is deliberately a narrow adapter rather than a new transport.  It only collects jobs that
    are both ``queue_only`` and configured for v2; direct calls, v1 calls, and every non-policy
    task retain their existing timing and error behavior.
    """

    def __init__(self, backend: LiteLLMBackend):
        self._backend = backend
        self._queued: dict[str, tuple[InferenceJob, JobHandle]] = {}
        self._producer_observations: dict[tuple[str, str, str], dict[str, int]] = {}
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return self._backend.name

    @property
    def config(self) -> LLMBackendConfig:
        return self._backend.config

    @property
    def storage(self):
        return self._backend.storage

    @property
    def queued_count(self) -> int:
        with self._lock:
            return len(self._queued)

    def dispatch_v2_pack_ceiling(self, model: str, prompt_family: str) -> Mapping[str, Any]:
        return self._backend.dispatch_v2_pack_ceiling(model, prompt_family)

    def cancel_batch(self, refs: Sequence[str]) -> Mapping[str, tuple[str, ...]]:
        """Pass through cancellation for obsolete jobs before split parts are queued."""
        return self._backend.cancel_batch(refs)

    def _can_batch(self, job: InferenceJob) -> bool:
        policy = job.inputs.get("llm_policy") if isinstance(job.inputs, Mapping) else None
        return bool(
            isinstance(policy, LLMRequestPolicy)
            and policy.queue_only
            and self._backend.config.dispatch_v2_url
            and self._backend.storage is not None
            and getattr(self._backend.storage, "cas_capable", False)
            and job.recipe_hash
        )

    def run_inference(self, job: InferenceJob) -> JobResult | JobHandle:
        from citypods.compute.llm_work import validate_work_binding

        validate_work_binding(job)
        if not self._can_batch(job):
            return self._backend.run_inference(job)

        descriptor = job_descriptor(job)
        telemetry_key = (
            descriptor["purpose"],
            descriptor["task"],
            descriptor["primary_model"],
        )

        def _observe_locked(status: str) -> None:
            """Record one collector disposition while the collector lock is held."""
            observations = self._producer_observations.setdefault(telemetry_key, {})
            observations[status] = observations.get(status, 0) + 1

        existing = look_up_deferred(self._backend.storage, job.recipe_hash)
        if existing is not None:
            with self._lock:
                if isinstance(existing, JobResult):
                    _observe_locked("cached_completed")
                elif existing.deferred_request is not None:
                    _observe_locked("deferred_retry")
                else:
                    _observe_locked("prior_pending")
            return existing
        recovery_context_for = getattr(self._backend, "_structural_recovery_context", None)
        recovery_context = recovery_context_for(job) if callable(recovery_context_for) else None
        if not terminal_failure_retry_allowed(
            self._backend.storage,
            job.recipe_hash,
            recovery_context=recovery_context,
            splittable=splittable(job.inputs),
        ):
            # Preserve the wrapped backend's specific terminal-failure error message.
            return self._backend.run_inference(job)

        with self._lock:
            queued = self._queued.get(job.recipe_hash)
            if queued is not None:
                _observe_locked("duplicate_in_run")
                return queued[1]
            handle = JobHandle(
                task=job.task,
                recipe_hash=job.recipe_hash,
                backend="llm-dispatch-v2",
                ref=f"batch-pending:{job.recipe_hash}",
                model=canonical_model(self._backend.config.model),
            )
            self._queued[job.recipe_hash] = (job, handle)
            _observe_locked("candidate")
            return handle

    def enqueue_batch(
        self, jobs: Sequence[InferenceJob]
    ) -> list[JobResult | JobHandle | Exception]:
        """Collect a stage's existing ``dispatch_job_batch`` inputs without submitting yet."""
        return [self.run_inference(job) for job in jobs]

    def poll_batch(self, handles: Sequence[JobHandle]) -> dict[str, JobResult | None | Exception]:
        """Keep newly collected handles provisional until the run-level :meth:`flush`.

        ``dispatch_job_batch`` calls this after ``enqueue_batch`` as its normal immediate
        reconcile pass.  Returning no resolutions here leaves a provisional handle in the stage;
        the runner replays that episode after flush against the wrapped backend's durable record.
        """
        return {}

    def flush(self) -> list[BatchDispatchOutcome]:
        """Submit collected jobs durably; leave result reconciliation to the normal reader.

        A flush reports admission, not execution: polling an accepted/replayed job here can
        turn a terminal or malformed result into a false "failed to submit" error. The durable
        handle must instead reach the deferred sweep's schema-correction/terminal-retry path.
        Cached completed results still pass through unchanged.

        The collector is emptied before network I/O. Failed bulk requests retain the existing
        bounded recovery, while jobs added after a flush starts remain queued for the next flush.
        """
        with self._lock:
            jobs = [job for job, _handle in self._queued.values()]
            self._queued.clear()
            observations = self._producer_observations
            self._producer_observations = {}
        record_producer_observations(observations)
        results: list[JobResult | JobHandle | Exception] = []
        for chunk_start in range(0, len(jobs), _WORKER_BATCH_LIMIT):
            results.extend(
                _enqueue_batch_with_retry(
                    self._backend, jobs[chunk_start : chunk_start + _WORKER_BATCH_LIMIT]
                )
            )
        from citypods.compute.llm_work import validate_work_binding

        for job, result in zip(jobs, results, strict=True):
            work = validate_work_binding(job)
            if work is not None:
                work.result(job, result)
        return [
            BatchDispatchOutcome(job=job, result=result)
            for job, result in zip(jobs, results, strict=True)
        ]


class PerModelBatchingBackends:
    """Run-scoped, per-model backends that share one queue-only batch collector.

    Research lanes that compare several models over the same inputs (the retired tournament and
    R5 benchmark) needed its own ``LiteLLMBackend`` (the backend's configured
    model is what ``llm_tag_suggestions`` turns into ``allowed_models``). Both used to build that
    backend inside their innermost loop, which caused two distinct problems:

    * **One Worker request per job.** Every candidate generation and every pairwise comparison
      submitted on its own. review/44's 2026-08-18 retrospective identified exactly this per-job
      ingress shape as what broke the Workers Free request ceiling, and PR #1262 batched the
      production lanes but left these two.
    * **Reset client-side throttle state.** ``LiteLLMBackend`` accumulates daily-ingest admission
      and exhaustion state per instance, so rebuilding it per call discarded that state every
      time and the guard meant to stop submitting once headroom is gone could never trip.

    ``factory`` builds the real backend for one model; results are memoized for the run.
    :meth:`collecting` returns a :class:`BatchingDispatchBackend` around it, which hands each
    caller an ordinary pending ``JobHandle`` immediately and defers the actual submission to
    :meth:`flush`. A job whose deferred record already holds a result or a pending handle still
    passes straight through, so a later run finalizes prior work unchanged.

    When v2 is not configured (local runs, legacy v1) :meth:`collecting` returns the real backend
    untouched, so this never changes behavior for a deployment it does not apply to -- the same
    guard ``run.py`` applies before wrapping the tag/moment/chapter backends.
    """

    def __init__(self, factory: Callable[[str], LiteLLMBackend]):
        self._factory = factory
        self._real: dict[str, LiteLLMBackend] = {}
        self._batchers: dict[str, BatchingDispatchBackend] = {}

    def real(self, model: str) -> LiteLLMBackend:
        """The unwrapped backend, which reads durable records without collecting new work."""
        if model not in self._real:
            self._real[model] = self._factory(model)
        return self._real[model]

    def collecting(self, model: str) -> LiteLLMBackend | BatchingDispatchBackend:
        """The backend to build jobs against while preparing a run.

        Returns the backend unwrapped whenever batching cannot apply: v2 unconfigured (local runs,
        legacy v1), or a factory that returned something other than a real ``LiteLLMBackend`` (test
        doubles, a direct-only backend). Probed with ``getattr`` rather than an isinstance check so
        a substituted backend keeps its exact previous behavior instead of raising.
        """
        backend = self.real(model)
        if not getattr(getattr(backend, "config", None), "dispatch_v2_url", None):
            return backend
        if model not in self._batchers:
            self._batchers[model] = BatchingDispatchBackend(backend)
        return self._batchers[model]

    @property
    def queued_count(self) -> int:
        return sum(batcher.queued_count for batcher in self._batchers.values())

    def flush(self) -> list[BatchDispatchOutcome]:
        """Submit every collected job in one bounded batch per model."""
        outcomes: list[BatchDispatchOutcome] = []
        for batcher in self._batchers.values():
            outcomes.extend(batcher.flush())
        return outcomes

    @staticmethod
    def submission_errors(
        outcomes: Sequence[BatchDispatchOutcome],
    ) -> list[BatchDispatchOutcome]:
        """The outcomes whose submission failed outright.

        A failed submission is NOT a deferral: nothing was queued, so no later run picks it up on
        its own. Callers are expected to report these and exit non-zero rather than finishing
        green with the work silently dropped.
        """
        return [outcome for outcome in outcomes if isinstance(outcome.result, Exception)]


@dataclass(frozen=True)
class BatchDispatchOutcome:
    """One run-batched submission result paired with its original inference job."""

    job: InferenceJob
    result: JobResult | JobHandle | Exception


def _batch_item_retryable(value: object) -> bool:
    """Return whether a batch outcome is an unknown item-level result worth recovering."""
    return isinstance(value, _LLMBatchItemError) and value.retryable


def _enqueue_batch_with_retry(
    backend: LiteLLMBackend, jobs: Sequence[InferenceJob]
) -> list[JobResult | JobHandle | Exception]:
    """Submit one chunk and retry only unknown outcomes in one bounded recovery round."""
    try:
        initial = list(backend.enqueue_batch(jobs))
    except Exception as exc:  # noqa: BLE001 -- the whole response is unavailable
        initial = []
        retry_positions = list(range(len(jobs)))
        whole_failure = exc
    else:
        whole_failure = None
        if len(initial) != len(jobs):
            retry_positions = list(range(len(jobs)))
            initial = []
        else:
            retry_positions = [
                index for index, value in enumerate(initial) if _batch_item_retryable(value)
            ]

    if not retry_positions:
        return cast("list[JobResult | JobHandle | Exception]", initial)

    retry_jobs = [jobs[index] for index in retry_positions]
    if len(retry_jobs) > BATCH_RETRY_ISOLATION_THRESHOLD:
        _emit_v2_dispatch_event(
            "enqueue-batch-retry",
            batch_size=len(retry_jobs),
            batch_retry=1,
            singleton_fallback=0,
        )
        try:
            retry_results = list(backend.enqueue_batch(retry_jobs))
        except Exception as exc:  # noqa: BLE001 -- no further retry round is allowed
            # Name the cause. A fixed string here has left whole-chunk failures unexplained
            # (2026-12-02T23:52 onward: every chapter-title chunk failed for four consecutive
            # hourly sweeps with nothing in the log to say which pre-submit guard raised).
            reason = f"{type(exc).__name__}: {exc}"
            retry_results = [
                LLMBackendError(f"LLM dispatch v2 enqueue recovery batch failed: {reason}")
                for _job in retry_jobs
            ]
            if whole_failure is None:
                whole_failure = exc
        if len(retry_results) != len(retry_jobs):
            retry_results = [
                LLMBackendError("LLM dispatch v2 enqueue recovery omitted per-job outcomes")
                for _job in retry_jobs
            ]
    else:
        _emit_v2_dispatch_event(
            "enqueue-singleton-fallback",
            batch_size=len(retry_jobs),
            batch_retry=0,
            singleton_fallback=len(retry_jobs),
            request_count=len(retry_jobs),
        )
        retry_results = []
        for job in retry_jobs:
            try:
                one = list(backend.enqueue_batch([job]))
                retry_results.append(
                    one[0]
                    if len(one) == 1
                    else LLMBackendError("LLM dispatch v2 singleton enqueue omitted its outcome")
                )
            except Exception as exc:  # noqa: BLE001 -- isolate only this job
                retry_results.append(exc)

    if initial:
        merged = list(initial)
    else:
        if whole_failure is not None:
            fallback_error = (
                "LLM dispatch v2 enqueue recovery unavailable: "
                f"{type(whole_failure).__name__}: {whole_failure}"
            )
        else:
            fallback_error = "LLM dispatch v2 enqueue response omitted per-job outcomes"
        merged = [LLMBackendError(fallback_error) for _job in jobs]
    for index, value in zip(retry_positions, retry_results, strict=True):
        merged[index] = value
    return merged


def _poll_batch_with_retry(
    backend: LiteLLMBackend, handles: Sequence[JobHandle]
) -> dict[str, JobResult | None | Exception]:
    """Poll one chunk and retry only unknown handles in one bounded recovery round."""
    try:
        initial = dict(backend.poll_batch(handles))
    except Exception:  # noqa: BLE001 -- the whole response is unavailable
        initial = {}
        retry_handles = [h for h in handles if not h.ref.startswith("batch-pending:")]
        whole_failure = True
    else:
        whole_failure = False
        retry_handles = [
            handle
            for handle in handles
            if not handle.ref.startswith("batch-pending:")
            and isinstance(backend, LiteLLMBackend)
            and (handle.ref not in initial or _batch_item_retryable(initial[handle.ref]))
        ]

    if not retry_handles:
        return initial

    if len(retry_handles) > BATCH_RETRY_ISOLATION_THRESHOLD:
        _emit_v2_dispatch_event(
            "poll-batch-retry",
            batch_size=len(retry_handles),
            batch_retry=1,
            singleton_fallback=0,
        )
        try:
            retry_results = dict(backend.poll_batch(retry_handles))
        except Exception:  # noqa: BLE001 -- no further retry round is allowed
            retry_results = {}
    else:
        _emit_v2_dispatch_event(
            "poll-singleton-fallback",
            batch_size=len(retry_handles),
            batch_retry=0,
            singleton_fallback=len(retry_handles),
            request_count=len(retry_handles),
        )
        retry_results = {}
        for handle in retry_handles:
            try:
                one = dict(backend.poll_batch([handle]))
            except Exception:  # noqa: BLE001 -- leave this handle pending for a later sweep
                continue
            if handle.ref in one:
                retry_results[handle.ref] = one[handle.ref]

    for handle in retry_handles:
        if handle.ref in retry_results:
            outcome = retry_results[handle.ref]
            if _batch_item_retryable(outcome):
                # A second unknown response is still not evidence of failure. Leave the handle
                # absent so dispatch_job_batch preserves it and the deferred sweep can retry it.
                initial.pop(handle.ref, None)
            else:
                initial[handle.ref] = outcome
        else:
            # Neither poll returned trustworthy status for this handle. Absence is not a failure:
            # leave it pending so the caller keeps its durable JobHandle.
            initial.pop(handle.ref, None)
    if whole_failure and not retry_results:
        # Keep the existing pending handle when neither the original nor the recovery poll gave
        # trustworthy status data. The deferred sweep will make the next bounded attempt.
        return {}
    return initial


def dispatch_job_batch(
    backend: LiteLLMBackend, jobs: Sequence[InferenceJob]
) -> list[JobResult | JobHandle | Exception]:
    """Submit a whole run's jobs in one `enqueue_batch` call, then give any v2-backed pending
    handle one immediate reconcile pass via a single batched `poll_batch` call, instead of a
    caller submitting (and separately reconciling) one job at a time in a loop.

    Shared by every caller that used to build N `InferenceJob`s and call `run_inference` on each
    one individually -- `citypods/stages.py`'s chapter-agenda/chapter-locator stages, as of
    2026-08-18. See review/44's 2026-08-18 incident retrospective: the dispatch v2
    protocol/DO/`enqueue_batch`/`poll_batch`
    were always batch-capable end to end, but no caller ever actually accumulated more than one
    job per call before this -- every one submitted and reconciled a single job per iteration of
    its own loop, which is exactly the per-job Worker-request volume that incident flagged as the
    thing worth fixing next.

    `enqueue_batch(jobs)` is a strict, behavior-preserving generalization of calling
    `run_inference` once per job for a `queue_only=True` policy: both check `look_up_deferred`/
    write the resulting handle back per job, and both fall through the same
    `_enqueue_durable_policy_job` dispatch path -- `enqueue_batch` just does it for N jobs in one
    SQLite transaction and one Worker request instead of N of each. A handle with a
    ``deferred_request`` was never admitted by the Worker, so it is retained for a later
    submission attempt instead of wasting a status poll against its synthetic reference.

    Returns one entry per input job, in the same order, each either a `JobResult`, a `JobHandle`
    still pending, or an `Exception` if that specific job's own submission failed (the caller is
    expected to check for this and attribute it to that job, same as it would a `run_inference`
    raise in the old per-job code). Known per-job rejection errors are not retried. Unknown
    outcomes get one recovery round: sets larger than five stay batched, and smaller sets use
    isolated calls; a failed recovery round never recursively fans out.
    """
    if not jobs:
        return []

    results: list[JobResult | JobHandle | Exception] = []
    for chunk_start in range(0, len(jobs), _WORKER_BATCH_LIMIT):
        chunk = jobs[chunk_start : chunk_start + _WORKER_BATCH_LIMIT]
        results.extend(_enqueue_batch_with_retry(backend, chunk))

    pending_handles = [
        result
        for result in results
        if isinstance(result, JobHandle) and result.deferred_request is None
    ]
    if not pending_handles:
        return results
    polled = _poll_batch_with_retry(backend, pending_handles)
    return [
        (
            polled[r.ref]
            if isinstance(r, JobHandle) and r.ref in polled and polled[r.ref] is not None
            else r
        )
        for r in results
    ]


__all__ = [
    "BatchDispatchOutcome",
    "BatchingDispatchBackend",
    "LLMBackendConfig",
    "LLMBackendError",
    "LLMDispatchRejectedError",
    "LLMDispatchTerminalError",
    "LLMDispatchMissingError",
    "LLMStructuredOutputError",
    "LLMUpstreamPassthroughError",
    "LLM_TASKS",
    "LiteLLMBackend",
    "PerModelBatchingBackends",
    "SUPPORTED_MODELS",
    "TASK_PROMPTS",
    "TASK_VERSIONS",
    "dispatch_job_batch",
]


def dispatch_v2_ingress_open(
    purpose: str, *, backend: LiteLLMBackend | None = None
) -> tuple[bool, Mapping[str, Any] | None]:
    """Whether the v2 coordinator would admit new work for ``purpose`` right now.

    With no v2 Worker configured, returns ``(True, None)`` for direct-mode compatibility. When a
    configured v2 preflight errors, fails closed for this lane: otherwise an outage of the budget
    endpoint would make every producer assume unlimited headroom and continue building/submitting
    work while the coordinator is already rejecting it.
    """
    try:
        client = backend or LiteLLMBackend(LLMBackendConfig.from_env())
    except ValueError:
        return True, None
    if not client.config.dispatch_v2_url:
        return True, None
    try:
        status = client.dispatch_v2_ingress_status(purpose)
    except LLMBackendError as exc:
        print(f"llm ingress preflight for {purpose!r} failed ({exc}); closing lane", flush=True)
        return False, {"open": False, "purpose": purpose, "reasons": ["preflight_unavailable"]}
    return bool(status.get("open")), status


def _remember_tokenizer_offsets(data: Mapping[str, Any]) -> None:
    """Cache the Worker's learned tokenizer offset for local producer sizing."""
    model = data.get("model")
    offset = data.get("tokenizer_offset")
    if (
        isinstance(model, str)
        and model
        and isinstance(offset, (int, float))
        and not isinstance(offset, bool)
    ):
        from citypods.compute import token_count

        token_count.set_learned_offsets({model: offset})


def _positive_int(value: Any) -> int | None:
    """``value`` as a positive int, or None; rejects bool and non-positive values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if value > 0 else None


def _pack_ceiling_lookup(
    client: Any, model: str, prompt_family: str, output_budget: int
) -> Mapping[str, Any]:
    budget = _positive_int(output_budget)
    if budget is not None:
        return client.dispatch_v2_pack_ceiling(model, prompt_family, output_budget=budget)
    return client.dispatch_v2_pack_ceiling(model, prompt_family)


def dispatch_v2_pack_limits(
    models: Sequence[str],
    prompt_family: str,
    *,
    backend: Any = None,
    output_budget: int = 0,
) -> dict[str, dict[str, Any]]:
    """Per model, the Worker's packing preflight ceilings for raw and counted sizing.

    Each value has ``pack_ceiling_input_estimate`` (chars/4), ``pack_ceiling_token_limit``
    (provider tokens, when stated) and ``counted_admission``. Empty when no Worker is configured
    or the read fails; a model the Worker states no limit for is left out.
    """
    client = backend if hasattr(backend, "dispatch_v2_pack_ceiling") else None
    if client is None:
        try:
            client = LiteLLMBackend(LLMBackendConfig.from_env())
        except ValueError:
            return {}
    if not client.config.dispatch_v2_url:
        return {}
    details: dict[str, dict[str, Any]] = {}
    for model in models:
        try:
            data = _pack_ceiling_lookup(client, model, prompt_family, output_budget)
        except LLMBackendError as exc:
            print(
                f"llm packing ceiling lookup for {model} failed ({exc}); using the default",
                flush=True,
            )
            continue
        _remember_tokenizer_offsets(data)
        raw_ceiling = _positive_int(data.get("pack_ceiling_input_estimate"))
        token_limit = _positive_int(data.get("pack_ceiling_token_limit"))
        if token_limit is None:
            routes = data.get("routes")
            if isinstance(routes, list):
                token_values = [
                    limit
                    for route in routes
                    if isinstance(route, Mapping)
                    and (limit := _positive_int(route.get("token_limit"))) is not None
                ]
                if token_values:
                    token_limit = min(token_values)
        if raw_ceiling is None and token_limit is None:
            continue
        details[model] = {
            "pack_ceiling_input_estimate": raw_ceiling,
            "pack_ceiling_token_limit": token_limit,
            "counted_admission": data.get("counted_admission") is True,
        }
    return details


def dispatch_v2_pack_ceilings(
    models: Sequence[str],
    prompt_family: str,
    *,
    backend: Any = None,
    output_budget: int = 0,
) -> dict[str, int]:
    """Per model, the largest chars/4 packet estimate the Worker will admit on its smallest route.

    Empty when no Worker is configured or the read fails; a model the Worker states no limit for is
    left out. Callers then keep their configured packet ceilings.
    """
    details = dispatch_v2_pack_limits(
        models, prompt_family, backend=backend, output_budget=output_budget
    )
    return {
        model: info["pack_ceiling_input_estimate"]
        for model, info in details.items()
        if isinstance(info.get("pack_ceiling_input_estimate"), int)
    }


def _static_input_cap(route: LLMRoute, output_budget: int) -> int | None:
    """Largest raw input estimate that statically fits ``route`` with ``output_budget``.

    Mirrors the structural fit in ``structural_recovery_context`` (input plus output inside the
    context window, output inside its own limit, and hard-input/Gemini per-minute ceilings),
    but not the Worker's live learned caps or rejections. ``None`` means the output budget
    alone already exceeds the route, so no input estimate can statically fit it.
    """
    if output_budget > route.output_context_limit:
        return None
    room = route.input_context_limit - output_budget
    if room <= 0:
        return None
    ratio = float(getattr(route, "input_token_ratio", 1.0) or 1.0)
    if not math.isfinite(ratio) or ratio <= 0:
        ratio = 1.0
    caps = [math.floor(room / ratio)]
    if route.hard_input_ceiling:
        caps.append(math.floor(route.hard_input_ceiling / ratio))
    tpm = getattr(getattr(route, "quota", None), "tpm", None)
    if tpm:
        caps.append(math.floor(tpm / ratio))
        burst = getattr(route, "burst_tokens", None) or tpm
        burst_room = burst - output_budget
        if burst_room <= 0:
            return None
        caps.append(math.floor(burst_room / ratio))
    return min(caps)


def _static_input_cap_counted(route: LLMRoute, counted_input: int, output_budget: int) -> bool:
    """Whether a tokenizer-counted input fits ``route`` with ``output_budget``.

    Tokenizer-first comparison in the provider's own token units: no chars/4 ratio is
    applied. ``False`` when the output budget alone exceeds the route.
    """
    if output_budget > route.output_context_limit:
        return False
    if counted_input < 0:
        return False
    if counted_input + output_budget > route.input_context_limit:
        return False
    if route.hard_input_ceiling and counted_input > route.hard_input_ceiling:
        return False
    tpm = getattr(getattr(route, "quota", None), "tpm", None)
    if tpm:
        burst = getattr(route, "burst_tokens", None) or tpm
        if counted_input + output_budget > burst:
            return False
    return True


def _counted_inputs_by_model(
    messages: Any,
    models: Sequence[str],
    *,
    structured_output: Any = None,
    tools: Any = None,
    include_offset: bool = True,
) -> dict[str, int]:
    """Tokenizer-first input sizes per model, or ``{}`` when uncountable.

    Uses each model's own tokenizer when configured; models without a configured tokenizer
    are left out and callers fall back to the chars/4 estimate times the route ratio.
    ``structured_output``/``tools`` count the complete dispatch payload: a registered
    contract name resolves to its payload, anything else counts as supplied. Never raises:
    counting is advisory.
    """
    if not messages or not models:
        return {}
    try:
        if isinstance(structured_output, str) and structured_output:
            try:
                structured_output = contract_payload(structured_output)
            except Exception:  # noqa: BLE001 -- unknown contract; count the name itself
                pass
        counted = counts_by_model(
            list(dict.fromkeys(models)),
            list(messages),  # type: ignore[arg-type]
            structured_output if isinstance(structured_output, Mapping) else None,
            tools,
            include_offset=include_offset,
        )
        return {m: c for m, c in counted.items() if isinstance(c, int) and c >= 0}
    except Exception:  # noqa: BLE001 -- counting must never block reporting
        return {}


def _report_unadmissible_block(
    job: InferenceJob, marker: Mapping[str, Any], recovery_context: Mapping[str, Any] | None = None
) -> None:
    """Record a recipe the Worker refused as too large for every route and that is still blocked.

    Only no-fit-everywhere failures are recorded here: this runs after the Worker tried the
    policy-permitted routes and admitted none of them. A job refused on one route but
    accepted on another never reaches this path -- that is ordinary dispatch, not a failure.
    The tagger is left out: it re-plans such a recipe smaller and reports only what it cannot.
    The reported ``limit`` is output-aware: the largest raw input estimate that statically
    fits any policy-permitted route with this job's output budget. Input fitting is
    tokenizer-first: counted model tokens compare directly against route ceilings, with the
    chars/4 estimate times the route ratio only where a model cannot be counted. It still
    excludes the Worker's live learned caps/rejections, so a Worker refusal below that static
    cap remains possible and expected -- the report snapshots the live context (learned
    ceilings, generations, basis) alongside the static caps so that static-fit-no-live-fit
    pattern is visible in the tracker.
    """
    if marker.get("terminal_reason") != "unadmissible":
        return
    policy = job.inputs.get("llm_policy")
    if not isinstance(policy, LLMRequestPolicy):
        policy = None
    purpose = str(getattr(job.inputs.get("llm_policy"), "purpose", "") or job.task)
    if purpose.startswith("topic-tags"):
        return
    context = recovery_context if isinstance(recovery_context, Mapping) else {}
    context_estimate = context.get("input_estimate")
    context_budget = context.get("output_budget")
    messages = job.inputs.get("messages")
    if type(context_estimate) is int and context_estimate >= 0:
        input_estimate: int | None = context_estimate
    else:
        input_estimate = estimate_tokens(messages) if messages else None
    if type(context_budget) is int and context_budget > 0:
        output_budget = context_budget
    else:
        max_tokens = job.inputs.get("max_tokens", DEFAULT_OUTPUT_TOKEN_MARGIN)
        output_budget = (
            max(1, int(max_tokens)) if isinstance(max_tokens, int) else DEFAULT_OUTPUT_TOKEN_MARGIN
        )
    allowed_models = tuple(getattr(policy, "allowed_models", ()) or ())
    backup_models = tuple(getattr(policy, "backup_models", ()) or ())
    explicit_models = tuple(dict.fromkeys((*allowed_models, *backup_models)))
    context_models = context.get("models")
    if explicit_models:
        models = explicit_models
    elif isinstance(context_models, (list, tuple)):
        models = tuple(model for model in dict.fromkeys(context_models) if isinstance(model, str))
    else:
        models = ()
    allowed_route_ids = (
        set(policy.allowed_route_ids) if policy and policy.allowed_route_ids is not None else None
    )
    routes = []
    for model in models:
        for route in ROUTE_CANDIDATES.get(canonical_model(model), ()):
            if allowed_route_ids is not None and route.route_id not in allowed_route_ids:
                continue
            batch_allowed = bool(policy) and explicit_batch_route(route, policy)
            if route.dispatch_mode == "cloud_run_batch" and not batch_allowed:
                continue
            if policy and not policy.allow_paid and not route.free and not batch_allowed:
                continue
            if policy and route.experimental and not policy.allow_experimental:
                continue
            routes.append(route)
    limits = {
        route.route_id: route.hard_input_ceiling or route.input_context_limit for route in routes
    }
    caps: dict[str | None, int | None] = {}
    fitting: list[str | None] = []
    context_counted = context.get("counted_inputs")
    if isinstance(context_counted, Mapping) and context_counted:
        # The recovery context counted the complete dispatch payload (messages plus the
        # structured contract and tools) at admission time; reuse it so the static-fit
        # verdict describes the same request the Worker refused.
        counted_inputs = {
            str(model): int(value)
            for model, value in context_counted.items()
            if isinstance(value, int) and value >= 0
        }
    else:
        counted_inputs = _counted_inputs_by_model(
            messages,
            models,
            structured_output=job.inputs.get("structured_output"),
            tools=job.inputs.get("tools"),
        )
    counted_models = set(counted_inputs)
    for route in routes:
        cap = _static_input_cap(route, output_budget)
        caps[route.route_id] = cap
        counted = counted_inputs.get(route.model)
        if counted is None and route.model in counted_models:
            # Same model counted under an alias spelling: reuse the counted value.
            counted = next(
                (
                    counted_inputs[m]
                    for m in counted_models
                    if canonical_model(m) == canonical_model(route.model)
                ),
                None,
            )
        if counted is not None:
            if _static_input_cap_counted(route, counted, output_budget):
                fitting.append(route.route_id)
        elif input_estimate is not None and cap is not None and input_estimate <= cap:
            fitting.append(route.route_id)
    limit = max((cap for cap in caps.values() if cap is not None), default=None)
    identity = getattr(job.inputs.get("_llm_work"), "identity", None)
    generations = context.get("route_generations")
    learned = context.get("dispatch_v2_learned")
    live_snapshot = {
        "learned_input_caps": (
            dict(learned.get("input_caps"))
            if isinstance(learned, Mapping) and isinstance(learned.get("input_caps"), Mapping)
            else None
        ),
        "route_generations": (
            dict(generations)
            if isinstance(generations, Mapping)
            else list(generations)
            if isinstance(generations, (list, tuple))
            else None
        ),
    }
    record_oversize(
        lane=purpose,
        reason="refused_by_worker",
        uid=None if identity is None else str(identity),
        input_tokens=input_estimate,
        limit=limit,
        recipe_hash=job.recipe_hash,
        route_limits=limits,
        output_budget=output_budget,
        effective_input_caps=caps,
        fitting_routes=fitting,
        static_fit=None if input_estimate is None else bool(fitting),
        counted_input_tokens=counted_inputs or None,
        input_tokens_basis="counted" if counted_inputs else "estimated",
        live_ceiling_snapshot=live_snapshot,
    )


def structured_output_tokens(structured_output: Mapping[str, Any]) -> int:
    """What a structured output contract adds to a job's ``input_token_estimate``."""
    return math.ceil(len(json.dumps(structured_output)) / 4)


def contract_payload(name: str) -> dict[str, Any]:
    """The ``structured_output`` a queued job carries for a registered contract."""
    model = response_model(name)
    return {"name": model.__name__, "schema": model.model_json_schema()}


def contract_tokens(name: str) -> int:
    """``structured_output_tokens`` for a registered contract, for producers sizing packets."""
    return structured_output_tokens(contract_payload(name))


def dispatch_v2_pack_preflight(
    models: Sequence[str],
    prompt_family: str,
    *,
    backend: Any = None,
    output_budget: int = 0,
) -> tuple[list[Mapping[str, Any]], bool]:
    """Packing-preflight route rows plus the Worker's live admission basis.

    Returns ``(rows, counted_admission)``. ``counted_admission`` is true only when the Worker
    states that counted token admission is enabled; an older Worker that omits the field
    defaults to the compiled uncounted (raw chars/4) basis. Empty rows when no Worker is
    configured; a model whose read fails is left out.
    """
    client = backend if hasattr(backend, "dispatch_v2_pack_ceiling") else None
    if client is None:
        try:
            client = LiteLLMBackend(LLMBackendConfig.from_env())
        except ValueError:
            return [], False
    if not client.config.dispatch_v2_url:
        return [], False
    rows: list[Mapping[str, Any]] = []
    counted_admission = False
    for model in models:
        try:
            data = _pack_ceiling_lookup(client, model, prompt_family, output_budget)
        except LLMBackendError as exc:
            print(
                f"llm packing ceiling lookup for {model} failed ({exc}); using the default",
                flush=True,
            )
            continue
        _remember_tokenizer_offsets(data)
        if data.get("counted_admission") is True:
            counted_admission = True
        routes = data.get("routes")
        if isinstance(routes, list):
            routes = [route for route in routes if isinstance(route, Mapping)]
            offset = data.get("tokenizer_offset")
            for route in routes:
                if "tokenizer_offset" not in route and isinstance(offset, (int, float)):
                    route = {**route, "tokenizer_offset": offset}
                rows.append(route)
    return rows, counted_admission


def dispatch_v2_pack_routes(
    models: Sequence[str],
    prompt_family: str,
    *,
    backend: Any = None,
    output_budget: int = 0,
) -> list[Mapping[str, Any]]:
    """The packing-preflight route rows of every model, for ``packet_sizing.size_tiers``.

    Empty when no Worker is configured; a model whose read fails is left out."""
    rows, _counted = dispatch_v2_pack_preflight(
        models, prompt_family, backend=backend, output_budget=output_budget
    )
    return rows


def dispatch_v2_model_headroom(models: Sequence[str], *, backend: Any = None) -> dict[str, float]:
    """Usable route capacity per logical model, from the Worker's cheap route view.

    A model's headroom is the sum, over its catalog routes, of each route's ``capacity`` fraction
    (0 while the route is blocked). A route the Worker has no ledger for yet counts as fully
    available. Empty when no Worker is configured or the read fails: callers then treat every
    model as equally available and decide by their own backlog.
    """
    client = backend if hasattr(backend, "dispatch_v2_route_stats") else None
    if client is None:
        try:
            client = LiteLLMBackend(LLMBackendConfig.from_env())
        except ValueError:
            return {}
    if not client.config.dispatch_v2_url:
        return {}
    try:
        data = client.dispatch_v2_route_stats()
    except LLMBackendError as exc:
        print(f"llm route stats lookup failed ({exc}); balancing by backlog only", flush=True)
        return {}
    now = data.get("now")
    by_route = {
        str(row.get("route_id")): row for row in data["routes"]["all"] if isinstance(row, Mapping)
    }
    headroom: dict[str, float] = {}
    for model in models:
        total = 0.0
        for route in ROUTE_CANDIDATES.get(canonical_model(model), ()):
            row = by_route.get(str(route.route_id))
            if row is None:
                total += 1.0
                continue
            blocked = row.get("blocked_until")
            if (
                isinstance(now, (int, float))
                and isinstance(blocked, (int, float))
                and not isinstance(blocked, bool)
                and blocked > now
            ):
                continue
            capacity = row.get("capacity")
            if isinstance(capacity, (int, float)) and not isinstance(capacity, bool):
                value = float(capacity)
                total += max(0.0, value) if math.isfinite(value) else 1.0
            else:
                total += 1.0
        headroom[model] = total
    return headroom


_V2_LEARNED_INPUT_RATIOS: dict[tuple[str, str], float | None] = {}


def dispatch_v2_learned_input_ratio(
    route_id: str, prompt_family: str, *, backend: Any = None
) -> float | None:
    """The v2 Worker's claim-time input ratio for a route and prompt family, once per process.

    None when no v2 Worker is configured or the lookup fails; the caller then sizes with the
    route's catalog prior, as before. The result (including a failure) is cached for the process
    so a run makes at most one request per (route, family).
    """
    key = (route_id, prompt_family)
    if key in _V2_LEARNED_INPUT_RATIOS:
        return _V2_LEARNED_INPUT_RATIOS[key]
    client = backend if hasattr(backend, "dispatch_v2_calibration") else None
    if client is None:
        try:
            client = LiteLLMBackend(LLMBackendConfig.from_env())
        except ValueError:
            client = None
    ratio: float | None = None
    if client is not None and client.config.dispatch_v2_url:
        try:
            status = client.dispatch_v2_calibration(route_id, prompt_family)
            ratio = float(status["input_ratio_effective"])
        except LLMBackendError as exc:
            print(
                f"llm calibration lookup for {route_id}:{prompt_family} failed ({exc}); "
                "sizing with the catalog prior",
                flush=True,
            )
    _V2_LEARNED_INPUT_RATIOS[key] = ratio
    return ratio
