"""One plain-language answer per new route: is it ready to add, and what happens next.

The request-cap tables in the rolling issue are evidence; this module turns the same evidence
into a single state and next step so a maintainer never has to read the tables to know what to
do. It only reads what `/apply` itself reads (`_verified_input_cap`, `_verified_output_cap`,
provider/LiteLLM output claims), so "ready" here means `/apply` will not defer for limits.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from citypods.provider_catalog.discovery import MAX_AUTO_MEASURE_ATTEMPTS

# Used only after the output search has finished without a measured value and neither the
# provider catalog nor LiteLLM publishes one. Mirrors the 4,096-token completion allowance the
# structured-output checks already use (review/48); the PR marks it provisional for review.
PROVISIONAL_OUTPUT_CONTEXT_LIMIT = 4_096

# The reason a planned candidate is not measured when its provider's catalog dropped it.
CATALOG_MISSING_NOTE = "the provider's catalog no longer lists it"

READY = "ready"
WAITING = "waiting"
ACTION = "action"

_NOT_RUN = {
    None,
    "",
    "not_selected",
    # Interrupted before a usable result: a later run must retry, not fall back to a default.
    "outage",
    "quota_deferred",
    "access_deferred",
    "pause_lost",
    "budget_exhausted",
    "deadline_or_reported_usage_overrun",
}
# Stubs stored when automatic discovery deliberately skips a candidate: nothing will measure it.
_NOT_MEASURED = {"below_automatic_quality_floor", "automatic_discovery_already_recorded"}
_SERVER_ERROR_REASONS = {"outage"}
_TIME_LIMITED = {"input_time_limited_lower_bound", "minimum_probe_too_slow"}


@dataclass(frozen=True)
class Readiness:
    state: str  # ready | waiting | action
    headline: str
    next_step: str
    input_cap: int | None = None
    output_cap: int | None = None
    output_source: str | None = None  # measured | provider | litellm | provisional


def _axis(discovery: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    return next(
        (
            row
            for row in discovery.get("axes") or []
            if isinstance(row, Mapping) and row.get("axis") == name
        ),
        {},
    )


def output_search_finished(discovery: Mapping[str, Any] | None) -> bool:
    """The output axis was actually searched (any outcome), not merely left unselected."""
    if not isinstance(discovery, Mapping):
        return False
    return _axis(discovery, "output").get("reason") not in _NOT_RUN


def output_cap_for(discovery, provider_claim=None):
    """(value, source) for the route's output_context_limit, or (None, None) if none exists yet.

    Preference order matches `/apply`: a verified measurement, the provider catalog claim, then
    LiteLLM. A provisional default applies only once the output search has run and found nothing.
    """
    from citypods.provider_catalog.apply import _verified_output_cap

    measured = _verified_output_cap(discovery)
    if measured:
        return measured, "measured"
    if type(provider_claim) is int and provider_claim > 0:
        return provider_claim, "provider"
    litellm = discovery.get("litellm") if isinstance(discovery, Mapping) else None
    litellm_output = litellm.get("output") if isinstance(litellm, Mapping) else None
    if type(litellm_output) is int and litellm_output > 0:
        return litellm_output, "litellm"
    if output_search_finished(discovery):
        return PROVISIONAL_OUTPUT_CONTEXT_LIMIT, "provisional"
    return None, None


def effective_input_cap(candidate):
    """The input evidence `/apply` uses: its own, or the larger one a sibling account holds."""
    from citypods.provider_catalog.apply import _verified_input_cap

    shared = candidate.shared_limits or {}
    return shared.get("input_cap") or _verified_input_cap(candidate.discovery)


def effective_output_cap(candidate, provider_claim=None):
    """(value, source) as `output_cap_for`, counting what sibling accounts hold."""
    shared = candidate.shared_limits or {}
    if shared.get("output"):
        return shared["output"], shared["output_source"]
    return output_cap_for(candidate.discovery, provider_claim)


def _waited(waits: int) -> str:
    return f"; the run retried {waits} time(s) with growing waits" if waits else ""


def _tokens(value: int) -> str:
    return f"{value:,}"


def candidate_readiness(candidate) -> Readiness:
    discovery = candidate.discovery
    cap = effective_input_cap(candidate)
    if not cap and (not isinstance(discovery, Mapping) or not discovery):
        if candidate.below_floor:
            return Readiness(
                ACTION,
                "Limits not tested: below the quality bar, so it is not measured automatically.",
                "Tick `ignore` to dismiss it, or run manual discovery if you still want it.",
            )
        note = getattr(candidate, "measure_note", None)
        if note == CATALOG_MISSING_NOTE:
            return Readiness(
                WAITING,
                f"Limits not tested: {note}.",
                "Nothing to do. It leaves this list when the weekly run rebuilds it; tick "
                "`ignore` to retire it sooner.",
            )
        return Readiness(
            WAITING,
            "Limits not tested yet" + (f": {note}." if note else "."),
            "Nothing to do. The next daily run tests it; this line updates when it has.",
        )

    discovery = discovery if isinstance(discovery, Mapping) else {}
    input_row = _axis(discovery, "input")
    if cap:
        admitted = cap["admitted_input"]
        evidence = candidate.evidence or {}
        output, source = effective_output_cap(candidate, evidence.get("output_context_limit"))
        speed = (
            " (limited by speed: larger inputs would not finish inside the 600 s budget that "
            "keeps calls under the Worker's 720 s ceiling)"
            if input_row.get("reason") in _TIME_LIMITED and not cap.get("shared_from")
            else ""
        )
        if output:
            how = {
                "measured": "measured",
                "provider": "from the provider catalog",
                "litellm": "from LiteLLM",
                "provisional": "provisional default; the output search found no value",
                "sibling": "shared with the other account on this endpoint",
            }[source]
            return Readiness(
                READY,
                f"**Ready to add.** Tested input cap {_tokens(admitted)} tokens{speed}; "
                f"output cap {_tokens(output)} ({how}).",
                "Tick `add`, then comment `/apply`. The PR you review carries exactly these "
                "values.",
                admitted,
                output,
                source,
            )
        return Readiness(
            WAITING,
            f"Input cap tested: {_tokens(admitted)} tokens{speed}. Output limit not tested yet.",
            "Nothing to do yet. The next daily run measures the output limit; checkboxes appear "
            "once it is ready.",
            admitted,
        )

    reason = input_row.get("reason") or discovery.get("reason")
    tries = discovery.get("auto_attempts")
    tries = tries if type(tries) is int and tries > 0 else 0
    retrying = tries < MAX_AUTO_MEASURE_ATTEMPTS and reason not in _NOT_MEASURED
    if reason in _SERVER_ERROR_REASONS and retrying:
        return Readiness(
            WAITING,
            "The provider returned server errors on the input test (retried within the run).",
            "Nothing to do. The daily run tests it again "
            f"(try {tries + 1} of {MAX_AUTO_MEASURE_ATTEMPTS}).",
        )
    if reason == "quota_deferred" and retrying:
        waits = discovery.get("quota_waits")
        waits = waits if type(waits) is int and waits > 0 else 0
        gave_up = discovery.get("quota_gave_up") is True
        what = (
            "The provider kept returning 429 (rate limited) on the input test, even after "
            "waiting 10 minutes."
            if gave_up
            else f"The provider rate-limited (429) the input test{_waited(waits)}."
        )
        return Readiness(
            WAITING,
            what,
            "Nothing to do. The daily run tests it again "
            f"(try {tries + 1} of {MAX_AUTO_MEASURE_ATTEMPTS}).",
        )
    if reason in _TIME_LIMITED:
        return Readiness(
            ACTION,
            "Too slow: even the smallest probe did not finish inside the 600 s time budget, "
            "so no cap can keep calls under the Worker's 720 s ceiling.",
            "Tick `ignore` unless you expect the provider to speed up.",
        )
    if reason in _NOT_MEASURED:
        if reason == "below_automatic_quality_floor":
            step = (
                "Tick `ignore` to dismiss it (automatic discovery skips models at or below "
                "the quality bar)."
            )
        else:
            step = (
                "Tick `ignore` to dismiss it, or run manual discovery if you want to re-measure it."
            )
        return Readiness(
            ACTION,
            "Limits not tested: the daily run does not measure this model automatically.",
            step,
        )
    if retrying and (discovery.get("retryable") is True or reason == "discovery_stopped_safely"):
        return Readiness(
            WAITING,
            "Input limit not found yet (partial result).",
            "Nothing to do. The daily run tests it again "
            f"(try {tries + 1} of {MAX_AUTO_MEASURE_ATTEMPTS}).",
        )
    if discovery.get("retryable") is True or reason in _SERVER_ERROR_REASONS:
        return Readiness(
            ACTION,
            f"Input limit still not found after {tries} automatic tries.",
            "Tick `add` and comment `/apply` to queue one more bounded test, or tick `ignore`.",
        )
    return Readiness(
        WAITING,
        "Input limit not tested yet.",
        "Nothing to do. The next daily run measures found candidates.",
    )


def needs_another_test(candidate) -> bool:
    """True when automatic retries exhausted without an input cap and `add` queues a retry."""
    discovery = candidate.discovery
    return bool(
        isinstance(discovery, Mapping)
        and discovery.get("retryable") is True
        and not effective_input_cap(candidate)
        and candidate_readiness(candidate).state == ACTION
    )
