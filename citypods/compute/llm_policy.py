"""Provider-neutral model policy and route capabilities for the LLM scheduler."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any, Literal

DEFAULT_OUTPUT_TOKEN_MARGIN = 1024


@dataclass(frozen=True)
class LLMRequestPolicy:
    allowed_models: tuple[str, ...] | None = None
    allow_paid: bool = False
    # Research-only routes are never selected by ordinary pipeline work, even when their
    # transport credentials happen to be present on a runner.
    allow_experimental: bool = False
    deadline_at: datetime | None = None
    purpose: str = ""
    require_direct: bool = False
    submit_next: bool = False
    # Inert pending a real provider batch-submission API (review/33 §9 -- no route in ROUTES has
    # a confirmed server-side batch endpoint as of this field's addition). Plumbed through the
    # dispatch payload for forward compatibility only; nothing currently reads it to change
    # routing behavior.
    allow_batch: bool = True
    # Explicit, caller-opted-in permission to dispatch a route that also offers `direct` over a
    # synchronous Worker transport instead of calling the provider directly. No route offers one
    # since the v1 `llm-dispatch` Worker was retired, so this is inert until a route lists a
    # non-direct transport again. Default False: a route that can be reached directly always is,
    # matching review/33 §7's decision that Gemini's own free tier needs no Worker ("only build a
    # dedicated Gemini Worker later, and only if real usage shows it's needed"). This flag is the
    # sanctioned way for a future caller to reach *additional* capacity a direct call can't see --
    # concretely, a second configured account (`GEMINI_API_KEY_SECONDARY`) the Worker's per-route
    # ledger rotates onto once the direct route's own ledger entry is exhausted. See
    # review/41 for the incident (city discovery was silently routed through the Worker, breaking
    # its documented same-run-completion design) that motivated making this opt-in rather than
    # "dispatch whenever a Worker happens to be configured."
    allow_dispatch_overflow: bool = False
    # Durable Worker-queue admission. The caller submits work to the dispatch Worker and lets
    # that Worker's ledger decide when it reaches a provider. Enqueueing must not consume the
    # runner's provider RPD/RPM/TPM reservation.
    queue_only: bool = False
    # Worker dispatch lane.  ``fast`` drains short requests before a scheduled invocation risks
    # starting work it cannot finish; ``long`` opts into the bounded long-context timeout lane.
    timeout_class: Literal["fast", "long"] = "long"
    # llm-dispatch-v2's admission-time fast lane (review/44 "Bounded initial configuration"):
    # 0 sorts ahead of 1 in the scheduler DO's `ORDER BY priority ASC, created_at ASC`. Settable
    # only at submission (LiteLLMBackend.enqueue_batch reads this field directly); there is
    # deliberately no API to edit priority on an already-queued job.
    priority: Literal[0, 1] = 1
    # Models eligible only once a queued job looks stuck on `allowed_models` alone -- mirrors
    # `LaneConfig.backup_models`/`backup_after_attempts` (citypods/compute/llm_lanes.py). Only takes
    # effect for `queue_only=True` requests: the Worker's `jobs.attempts`/`schema_retry_count`
    # columns are the durable, cross-lease counters this gates on (see
    # workers/llm-dispatch-v2/src/routes.js's `backupModelsActive`/`modelsForJob`); direct-mode
    # dispatch has no equivalent persistent counter today and ignores these fields.
    backup_models: tuple[str, ...] = ()
    backup_after_attempts: int | None = None
    # Optional Worker-side narrowing within allowed_models. Exact route IDs never add routes and
    # remain a hard constraint even when backup_models become active.
    allowed_route_ids: tuple[str, ...] | None = None


@dataclass(frozen=True)
class DeferredLLMRequest:
    """The portable capsule stored on a deferred `JobHandle`: everything `LiteLLMBackend.
    reconcile()` needs to retry the request without the caller reconstructing it.

    Every policy-bearing call that can't complete synchronously returns a `JobHandle` -- uniformly,
    whether that's because nothing is eligible right now (this capsule; re-runs the same gates
    fresh on each `reconcile()`) or because a route is genuinely in flight at an external Worker
    (no capsule; `JobHandle.deferred_request is None` for that case). The caller never needs to
    know which. `messages` mirrors what `InferenceJob.inputs["messages"]` would have held; `policy`
    is the exact policy the request was originally submitted with.
    """

    messages: tuple[Mapping[str, Any], ...]
    policy: LLMRequestPolicy
    output_token_budget: int = DEFAULT_OUTPUT_TOKEN_MARGIN
    # The job's own ``inputs["timeout"]`` (e.g. a deadline-aware budget), so a rebuilt job keeps
    # it instead of falling back to the direct-call default. ``None`` when the job set none.
    timeout: float | None = None
    # ``"route_max"`` when the job asked for the route's own output limit (see
    # ``route_output_tokens``); a rebuilt job must keep it or it truncates at its reservation.
    max_tokens_mode: str | None = None
    # 0 denotes a legacy persisted capsule that predates complete request/policy preservation.
    metadata_version: int = 1
    # The job inputs, beyond the fields above, that shape the request (``TYPED_INPUT_KEYS``).
    # Without them a resubmitted judge job was sent as a chat prompt its route cannot take.
    typed_inputs: Mapping[str, Any] | None = None


TYPED_INPUT_KEYS = ("systemone", "karpo", "schema_min_items")


def typed_job_inputs(inputs: Mapping[str, Any]) -> dict[str, Any] | None:
    """The ``inputs`` a deferred capsule must keep to rebuild the same request."""
    kept = {key: inputs[key] for key in TYPED_INPUT_KEYS if inputs.get(key) is not None}
    return kept or None


def restored_typed_inputs(deferred: DeferredLLMRequest) -> dict[str, Any]:
    """The typed inputs to put back on a job rebuilt from ``deferred``.

    A capsule written before they were stored still holds a typed judge question set: its one
    message is the stand-in ``llm._messages`` made, the ``{state, questions}`` object as JSON.
    """
    if deferred.typed_inputs is not None:
        return dict(deferred.typed_inputs)
    purpose = deferred.policy.purpose
    if purpose != "judge:anchor" or len(deferred.messages) != 1:
        return {}
    try:
        request = json.loads(deferred.messages[0]["content"])
    except (KeyError, TypeError, ValueError):
        return {}
    if (
        not isinstance(request, dict)
        or set(request) != {"state", "questions"}
        or not isinstance(request["questions"], dict)
    ):
        return {}
    return {"systemone": request}


@dataclass(frozen=True)
class PeakWindow:
    tz: str
    start: time
    end: time
    multiplier: float


@dataclass(frozen=True)
class PricingPeriod:
    """One effective-dated rate card for a physical LLM route.

    ``input_per_token`` is the input rate for compatibility with the original route table.
    Windows multiply the period's rates; a period can therefore
    describe both ordinary/off-peak pricing and peak surcharges without provider-specific code.
    """

    effective_at: datetime
    input_per_token: float | None = None
    output_per_token: float | None = None
    windows: tuple[PeakWindow, ...] = ()


@dataclass(frozen=True)
class PricingPolicy:
    input_per_token: float = 0.0
    output_per_token: float = 0.0
    windows: tuple[PeakWindow, ...] = ()
    periods: tuple[PricingPeriod, ...] = ()
    cost_cap: float | None = None
    # A hard calendar-day spending ceiling. Unlike ``cost_cap`` (the existing billing-cycle
    # guard), this is for cautiously enabling a paid route in a recurring experiment.
    daily_cost_cap: float | None = None

    def rates_at(self, now: datetime | None = None) -> tuple[float, float, tuple[PeakWindow, ...]]:
        """Return ``(input, output, windows)`` at ``now``.

        A missing or invalid historical rate card falls back to the route's legacy fields.  This
        keeps pricing advisory: a bad pricing update cannot make a route unusable.
        """
        instant = now or datetime.now(UTC)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=UTC)
        instant = instant.astimezone(UTC)
        active = [
            period for period in self.periods if period.effective_at.astimezone(UTC) <= instant
        ]
        period = max(active, key=lambda candidate: candidate.effective_at) if active else None
        if period is None:
            return (
                self.input_per_token,
                self.output_per_token,
                self.windows,
            )
        return (
            self.input_per_token if period.input_per_token is None else period.input_per_token,
            self.output_per_token if period.output_per_token is None else period.output_per_token,
            period.windows or self.windows,
        )


@dataclass(frozen=True)
class QuotaPolicy:
    rpm: int | None = None
    rpd: int | None = None
    tpm: int | None = None
    tpd: int | None = None
    concurrency: int | None = None
    reset_timezone: str = "UTC"


@dataclass(frozen=True)
class LLMRoute:
    model: str
    transport: Literal["direct", "llm-dispatch-v2"]
    free: bool
    quota: QuotaPolicy
    pricing: PricingPolicy
    experimental: bool = False
    # Direct structured output may make one corrective retry. A queued dispatch Worker submits
    # exactly one upstream request and must reserve only that one, even when the caller's
    # structured-output contract is present.
    max_provider_attempts: int | None = None
    transports: tuple[Literal["direct", "llm-dispatch-v2"], ...] = ("direct",)
    # Physical route identity and direct LiteLLM adapter metadata.  Empty defaults preserve the
    # small hand-built routes used by unit tests and old callers; generated routes always fill all
    # fields and use ``route_id`` as their shared-ledger key.
    route_id: str = ""
    provider: str = ""
    dispatch_mode: str = ""
    provider_rpm: int | None = None
    provider_tpm: int | None = None
    # One daily request pool shared by every route of the provider (provider `rpd`): for providers
    # whose free tier is a single account-level limit, not a per-model one.
    provider_rpd: int | None = None
    provider_concurrency: int | None = None
    upstream_model: str = ""
    direct_model: str = ""
    api_base: str = ""
    ai_gateway_slug: str = ""
    ai_gateway_chat_path: str = ""
    ai_gateway_max_attempts: int | None = None
    stream_response: bool = False
    response_timeout_seconds: int | None = None
    chat_path: str = "/v1/chat/completions"
    api_key_env: str = ""
    account_id: str = ""
    # Structured-output METHOD (review/48 R10), resolved by the compiler per route: the route's own
    # verified method, else one verified for the same model elsewhere, else the provider's.
    # Direct calls shape requests from these fields exactly as the v2 Worker does.
    structured_output_method: str = "json_schema"
    structured_output_response_format: Literal["json_schema", "json_object", "none"] = "json_schema"
    structured_output_include_schema_in_prompt: bool = False
    structured_output_schema_strip_keys: tuple[str, ...] = ()
    # Provider-specific request parameters this route always sends (compile-validated allowlist,
    # e.g. `chat_template_kwargs: {enable_thinking: false}`). Stored as a JSON string so the frozen
    # route stays hashable; `request_params` decodes it.
    request_params_json: str = ""
    # How this route expresses each reasoning level a lane may ask for (JSON, like request_params).
    reasoning_controls_json: str = ""
    # Optional per-reasoning-level input token ceiling (JSON, e.g. {"on": 350000}).
    reasoning_input_ceilings_json: str = ""
    # Conservative defaults for hand-authored/test routes. Generated route catalogs materialize
    # provider- or route-specific values for every physical route.
    input_context_limit: int = 32768
    output_context_limit: int = 1024
    # A SEPARATE, tighter, opt-in ceiling from `input_context_limit`. Some providers' `tpm` is
    # enforced as a hard per-request cap with no burst room above it, no matter how idle the
    # account is (confirmed live against Gemini's free tier -- a single request over the usable
    # window fails outright, and the real usable ceiling can be well below both `tpm` and the
    # model's real context window). Others genuinely tolerate a burst well above their configured
    # `tpm` (confirmed live against NVIDIA's free tier), so this must never be derived from `tpm`
    # automatically -- only set it where a provider's hard-reject behavior has actually been
    # verified. `None` (the default) means "no extra ceiling beyond `input_context_limit`."
    hard_input_ceiling: int | None = None
    # Reviewed maximum provider-token credit a route can hold after idle (defaults to quota.tpm).
    burst_tokens: int | None = None
    # Provider tokens per `estimate_tokens` unit (chars/4) for this route's model family, measured
    # from real payload/result pairs. Multiply a raw estimate by this before comparing it with
    # `hard_input_ceiling`, `input_context_limit`, or `quota.tpm` (see `route_input_tokens`).
    input_token_ratio: float = 1.0
    # Additional logical model pools this one physical route serves (`also_serves` in
    # config/provider_limits.yml). The route keeps one ledger; it is simply a candidate in each.
    also_serves: tuple[str, ...] = ()
    # Characterization measurements (PR-5 / Initiative 20). All optional, defaulting to None.
    observed_on: str | None = None
    observed_rpm: float | None = None
    observed_burst: int | None = None
    observed_input_ceiling: int | None = None
    observed_recovery_seconds: float | None = None
    retry_after_trustworthy: bool | None = None
    upstream_429_default: str | None = None

    def __post_init__(self) -> None:
        # Hand-built fallback and test routes intentionally omit provider adapter metadata.  They
        # still need to be valid direct LiteLLM routes, so preserve their canonical model rather
        # than making every consumer remember an empty-string fallback.
        if not self.direct_model:
            object.__setattr__(self, "direct_model", self.model)


def explicit_batch_route(route: LLMRoute, policy: LLMRequestPolicy) -> bool:
    """Exempt only a pinned v2 batch anchor from hosted token-pricing eligibility."""
    return (
        route.dispatch_mode == "cloud_run_batch"
        and policy.queue_only
        and policy.purpose == "judge:anchor"
        and policy.allowed_models == (route.model,)
        and policy.allowed_route_ids == (route.route_id,)
        and not policy.backup_models
    )


_DEEPSEEK_WINDOW = PeakWindow("UTC", time(16, 30), time(0, 30), 0.5)


def _load_generated_catalog() -> tuple[list[LLMRoute], dict[str, str], dict[str, tuple[str, ...]]]:
    path = Path(__file__).with_name("llm_routes.json")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], {}, {}
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Invalid generated LLM route catalog at {path}; rerun scripts/compile_llm_limits.py"
        ) from exc

    def parse_time(value: Any) -> time:
        if isinstance(value, time):
            return value
        return time.fromisoformat(str(value))

    def parse_datetime(value: Any) -> datetime:
        parsed = (
            value
            if isinstance(value, datetime)
            else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        )
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    def parse_windows(raw_windows: Any) -> tuple[PeakWindow, ...]:
        windows = []
        for raw_window in raw_windows or ():
            windows.append(
                PeakWindow(
                    tz=str(raw_window.get("tz", "UTC")),
                    start=parse_time(raw_window["start"]),
                    end=parse_time(raw_window["end"]),
                    multiplier=float(raw_window.get("multiplier", 1.0)),
                )
            )
        return tuple(windows)

    result = []
    for item in raw.get("routes", []):
        if item.get("dispatch_mode") not in (None, "cloud_run_batch"):
            raise ValueError("unknown route dispatch mode")
        provider = str(item.get("provider", ""))
        raw_pricing = item.get("pricing") or {}
        periods = []
        for raw_period in raw_pricing.get("periods", ()):
            periods.append(
                PricingPeriod(
                    effective_at=parse_datetime(raw_period["effective_at"]),
                    input_per_token=(
                        float(raw_period["input_per_token"])
                        if raw_period.get("input_per_token") is not None
                        else None
                    ),
                    output_per_token=(
                        float(raw_period["output_per_token"])
                        if raw_period.get("output_per_token") is not None
                        else None
                    ),
                    windows=parse_windows(raw_period.get("windows")),
                )
            )
        result.append(
            LLMRoute(
                model=str(item["model"]),
                dispatch_mode=str(item.get("dispatch_mode") or ""),
                transport="direct",
                transports=tuple(item.get("transports", ("direct",))),
                free=bool(item.get("free", False)),
                quota=QuotaPolicy(
                    rpm=item.get("rpm"),
                    rpd=item.get("rpd"),
                    tpm=item.get("tpm"),
                    tpd=item.get("tpd"),
                    concurrency=item.get("concurrency"),
                    reset_timezone=str(item.get("reset_timezone", "UTC")),
                ),
                pricing=PricingPolicy(
                    input_per_token=float(item.get("input_per_token", 0) or 0),
                    output_per_token=float(item.get("output_per_token", 0) or 0),
                    windows=(_DEEPSEEK_WINDOW,) if provider == "deepseek" else (),
                    periods=tuple(periods),
                ),
                max_provider_attempts=None,
                route_id=str(item.get("route_id", item["model"])),
                provider=provider,
                provider_rpm=item.get("provider_rpm"),
                provider_tpm=item.get("provider_tpm"),
                provider_rpd=item.get("provider_rpd"),
                provider_concurrency=item.get("provider_concurrency"),
                upstream_model=str(item.get("upstream_model", "")),
                direct_model=str(item.get("direct_model", "")),
                api_base=str(item.get("api_base", "")),
                ai_gateway_slug=str(item.get("ai_gateway_slug", "")),
                ai_gateway_chat_path=str(item.get("ai_gateway_chat_path", "")),
                ai_gateway_max_attempts=item.get("ai_gateway_max_attempts"),
                chat_path=str(item.get("chat_path", "/v1/chat/completions")),
                api_key_env=str(item.get("api_key_env", "")),
                account_id=str(item.get("account_id", "")),
                structured_output_method=str(item.get("structured_output_method", "json_schema")),
                structured_output_response_format=str(
                    item.get("structured_output_response_format", "json_schema")
                ),
                structured_output_include_schema_in_prompt=bool(
                    item.get("structured_output_include_schema_in_prompt", False)
                ),
                structured_output_schema_strip_keys=tuple(
                    str(key) for key in item.get("structured_output_schema_strip_keys", ())
                ),
                input_context_limit=max(1, int(item.get("input_context_limit", 32768) or 32768)),
                output_context_limit=max(1, int(item.get("output_context_limit", 1024) or 1024)),
                request_params_json=(
                    json.dumps(item["request_params"], sort_keys=True)
                    if item.get("request_params")
                    else ""
                ),
                reasoning_controls_json=(
                    json.dumps(item["reasoning_controls"], sort_keys=True)
                    if item.get("reasoning_controls")
                    else ""
                ),
                reasoning_input_ceilings_json=(
                    json.dumps(item["reasoning_input_ceilings"], sort_keys=True)
                    if item.get("reasoning_input_ceilings")
                    else ""
                ),
                hard_input_ceiling=(
                    int(item["hard_input_ceiling"])
                    if item.get("hard_input_ceiling") is not None
                    else None
                ),
                burst_tokens=(
                    int(item["burst_tokens"]) if item.get("burst_tokens") is not None else None
                ),
                input_token_ratio=float(item.get("input_token_ratio") or 1.0),
                also_serves=tuple(str(model) for model in item.get("also_serves") or ()),
                observed_on=(
                    str(item["observed_on"]) if item.get("observed_on") is not None else None
                ),
                observed_rpm=(
                    float(item["observed_rpm"]) if item.get("observed_rpm") is not None else None
                ),
                observed_burst=(
                    int(item["observed_burst"]) if item.get("observed_burst") is not None else None
                ),
                observed_input_ceiling=(
                    int(item["observed_input_ceiling"])
                    if item.get("observed_input_ceiling") is not None
                    else None
                ),
                observed_recovery_seconds=(
                    float(item["observed_recovery_seconds"])
                    if item.get("observed_recovery_seconds") is not None
                    else None
                ),
                retry_after_trustworthy=(
                    bool(item["retry_after_trustworthy"])
                    if item.get("retry_after_trustworthy") is not None
                    else None
                ),
                upstream_429_default=(
                    str(item["upstream_429_default"])
                    if item.get("upstream_429_default") is not None
                    else None
                ),
                stream_response=bool(item.get("stream_response", False)),
                response_timeout_seconds=(
                    int(item["response_timeout_seconds"])
                    if item.get("response_timeout_seconds") is not None
                    else None
                ),
            )
        )
    aliases = {
        str(source): str(target)
        for source, target in (raw.get("model_aliases") or {}).items()
        if str(source) and str(target)
    }
    routing = {
        str(source): tuple(str(target) for target in targets if str(target))
        for source, targets in (raw.get("model_routing") or {}).items()
        if str(source) and targets
    }
    return result, aliases, routing


_GENERATED_ROUTES, MODEL_ALIASES, MODEL_ROUTING = _load_generated_catalog()


def canonical_model(model: str) -> str:
    """Return the shared logical model key for a legacy/provider-qualified selector."""
    current = model
    seen: set[str] = set()
    while current in MODEL_ALIASES and current not in seen:
        seen.add(current)
        current = MODEL_ALIASES[current]
    return current


# Physical route registry used for selection and the shared ledger.  ``ROUTES`` remains the
# stable logical-model compatibility view: one deterministic primary route per model for callers
# that only need to inspect capabilities.  ``ROUTE_CANDIDATES`` retains every provider/account
# route, so a logical model can spill across providers and accounts without a second config table.
ROUTE_REGISTRY: dict[str, LLMRoute] = {
    route.route_id or route.model: route for route in _GENERATED_ROUTES
}
ROUTE_CANDIDATES: dict[str, tuple[LLMRoute, ...]] = {}
for _route in _GENERATED_ROUTES:
    ROUTE_CANDIDATES.setdefault(_route.model, tuple())
    ROUTE_CANDIDATES[_route.model] += (_route,)
# Secondary pools after every primary one, matching the compiler's model_routes_map order: a pool's
# own routes stay first, and ``ROUTES``' primary-route view below prefers them.
for _route in _GENERATED_ROUTES:
    for _pool in _route.also_serves:
        ROUTE_CANDIDATES.setdefault(_pool, tuple())
        ROUTE_CANDIDATES[_pool] += (_route,)

ROUTES: dict[str, LLMRoute] = {
    model: candidates[0] for model, candidates in ROUTE_CANDIDATES.items()
}

# Source fallback for a checkout that has not run the compiler yet.  This is intentionally kept
# below the generated catalog and only supplies 11 routes during local development;
# CI and packaging always compile and commit ``llm_routes.json``.
if not _GENERATED_ROUTES:
    ROUTES = {
        "gemini/gemini-3-flash-preview": LLMRoute(
            model="gemini/gemini-3-flash-preview",
            transport="direct",
            transports=("direct",),
            free=True,
            quota=QuotaPolicy(
                rpm=5,
                rpd=20,
                tpm=250_000,
                reset_timezone="America/Los_Angeles",
            ),
            pricing=PricingPolicy(),
        ),
        "gemini/gemini-3.1-flash-lite": LLMRoute(
            model="gemini/gemini-3.1-flash-lite",
            transport="direct",
            transports=("direct",),
            free=True,
            # Real free-tier allowance for this route (raised from the initial rpd=20 safety ceiling
            # now that the tag lane paces within its per-minute budget rather than bursting and
            # stopping). Paired with `gemini-3.5-flash-lite` below, which has its own independent
            # free-tier pool, so tagging can draw on ~2x these numbers across the two routes.
            quota=QuotaPolicy(rpm=15, rpd=500, tpm=250_000, reset_timezone="America/Los_Angeles"),
            pricing=PricingPolicy(),
        ),
        "gemini/gemini-3.5-flash-lite": LLMRoute(
            model="gemini/gemini-3.5-flash-lite",
            transport="direct",
            transports=("direct",),
            free=True,
            # Independent free-tier pool from 3.1-flash-lite (separate model = separate provider
            # quota), so the tag lane can spill onto it once 3.1's per-minute/day window fills --
            # ~1000 tags/day
            # combined at 30 rpm across the two.
            quota=QuotaPolicy(rpm=15, rpd=500, tpm=250_000, reset_timezone="America/Los_Angeles"),
            pricing=PricingPolicy(),
        ),
        "mistral/mistral-large-2512": LLMRoute(
            model="mistral/mistral-large-2512",
            transport="direct",
            transports=("direct",),
            free=True,
            quota=QuotaPolicy(rpm=4, tpm=250_000),
            pricing=PricingPolicy(),
            max_provider_attempts=1,
        ),
        "mistral/mistral-medium-latest": LLMRoute(
            model="mistral/mistral-medium-latest",
            transport="direct",
            transports=("direct",),
            free=True,
            quota=QuotaPolicy(rpm=50, tpm=25_000),
            pricing=PricingPolicy(),
            max_provider_attempts=1,
        ),
        "kilo/stepfun/step-3.7-flash:free": LLMRoute(
            model="kilo/stepfun/step-3.7-flash:free",
            transport="direct",
            transports=("direct",),
            free=True,
            quota=QuotaPolicy(rpm=20, rpd=200, tpm=100_000),
            pricing=PricingPolicy(),
            max_provider_attempts=1,
        ),
        "kilo/nvidia/nemotron-3-ultra-550b-a55b:free": LLMRoute(
            model="kilo/nvidia/nemotron-3-ultra-550b-a55b:free",
            transport="direct",
            transports=("direct",),
            free=True,
            quota=QuotaPolicy(rpm=20, rpd=200, tpm=100_000),
            pricing=PricingPolicy(),
            max_provider_attempts=1,
        ),
        "opencode/mimo-v2.5-free": LLMRoute(
            model="opencode/mimo-v2.5-free",
            transport="direct",
            transports=("direct",),
            free=True,
            quota=QuotaPolicy(rpm=30, rpd=500, tpm=100_000),
            pricing=PricingPolicy(),
            max_provider_attempts=1,
        ),
        "opencode/nemotron-3-ultra-free": LLMRoute(
            model="opencode/nemotron-3-ultra-free",
            transport="direct",
            transports=("direct",),
            free=True,
            quota=QuotaPolicy(rpm=20, rpd=200, tpm=100_000),
            pricing=PricingPolicy(),
            max_provider_attempts=1,
        ),
    }
    ROUTE_REGISTRY = {route.model: route for route in ROUTES.values()}
    ROUTE_CANDIDATES = {model: (route,) for model, route in ROUTES.items()}


def estimate_tokens(messages: list[Mapping[str, Any]]) -> int:
    """Estimate input tokens from message content with the shared chars/4 heuristic.

    This raw, model-agnostic figure is what jobs carry as ``input_token_estimate``; the dispatch
    Worker scales it per route. Use ``route_input_tokens`` wherever a producer compares an
    estimate against one route's real limits.
    """
    characters = sum(len(str(message.get("content", ""))) for message in messages)
    return math.ceil(characters / 4)


def route_input_tokens(raw_estimate: int, route: LLMRoute | None) -> int:
    """Scale a raw ``estimate_tokens`` figure into ``route``'s own tokenizer units."""
    ratio = float(getattr(route, "input_token_ratio", 1.0) or 1.0)
    return math.ceil(max(0, raw_estimate) * ratio)


__all__ = [
    "DEFAULT_OUTPUT_TOKEN_MARGIN",
    "DeferredLLMRequest",
    "LLMRequestPolicy",
    "LLMRoute",
    "MODEL_ALIASES",
    "MODEL_ROUTING",
    "PeakWindow",
    "PricingPeriod",
    "PricingPolicy",
    "QuotaPolicy",
    "ROUTES",
    "ROUTE_CANDIDATES",
    "ROUTE_REGISTRY",
    "canonical_model",
    "estimate_tokens",
    "route_input_tokens",
]


def route_request_params(route: object) -> dict[str, Any]:
    """The provider-specific request parameters a compiled route always sends (may be empty)."""
    raw = getattr(route, "request_params_json", "") or ""
    return json.loads(raw) if raw else {}


def route_reasoning_controls(route: object, level: str | None) -> dict[str, Any]:
    """Request parameters that express ``level`` on this route (empty when unsupported/unset)."""
    raw = getattr(route, "reasoning_controls_json", "") or ""
    if not level or not raw:
        return {}
    return dict(json.loads(raw).get(level) or {})


def route_reasoning_input_ceiling(route: object, level: str | None) -> int | None:
    """Optional per-reasoning-level input token ceiling for ``level`` on ``route``."""
    raw = getattr(route, "reasoning_input_ceilings_json", "") or ""
    if not raw:
        return None
    ceilings = json.loads(raw)
    if level and ceilings.get(level) is not None:
        return int(ceilings[level])
    if level != "off" and ceilings.get("on") is not None:
        return int(ceilings["on"])
    return None


# The most output a "route_max" job is ever sent, whatever the route allows (a runaway reasoning
# loop should stop at a length limit and be reported, not run to the Worker's 720 s ceiling).
# Twin of gateway.js MAX_ROUTE_OUTPUT_TOKENS.
MAX_ROUTE_OUTPUT_TOKENS = 65_536


def route_output_tokens(route: object, requested: int, input_tokens: int) -> int:
    """The route's output limit, bounded by the room its input leaves in the context window.

    ``input_tokens`` is a raw ``estimate_tokens`` figure of the messages actually sent; it is
    scaled to the route's tokenizer first. When the input leaves no room the request keeps
    ``requested`` (the provider then rejects it as too large, as it did before route_max).
    Mirrors workers/llm-dispatch-v2/src/gateway.js:outputTokensForRoute for direct calls.
    """
    output_limit = min(int(getattr(route, "output_context_limit", 0) or 0), MAX_ROUTE_OUTPUT_TOKENS)
    if not output_limit:
        return requested
    input_limit = int(getattr(route, "input_context_limit", 0) or 0)
    if not input_limit or not input_tokens:
        return output_limit
    room = input_limit - route_input_tokens(input_tokens, route)
    return min(output_limit, room) if room > 0 else requested
