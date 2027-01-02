"""One judge pass over a city's episodes (review/53 PR3), driven by :class:`JudgeStage`.

A pass first collects answers for questions already in flight (each subject's ``pending`` pointers
in the episode's ``judging`` block name the recipe that will answer them, so a packet may span a
source's episodes), then plans what is
due -- every subject at the task's first tier by the anchor (Gemini Decision 1; JEV before
review/58 WP9) and one sibling chosen per entry for independence, the anchor again at the
escalation tier when its first-tier probability is in the band, and every tier for a deterministic
sample -- then packs, submits and records pointers. All state lives in ``Episode.judging`` (per
subject: judgments, pending, unbuildable); candidates themselves are never written, in shadow mode
or otherwise.

Independence (review/49 4c) holds across all three judges: none shares a family with the entry
or with another judge of it. A ``google`` anchor therefore judges no Gemini-produced entry, and
siblings come from outside the ``google`` family (see ``citypods.judging.families``).
"""

from __future__ import annotations

import math
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from typing import Any

from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm import LLMRetryBlockedError
from citypods.compute.llm_lanes import LaneConfig
from citypods.compute.llm_packing import ValidItems
from citypods.compute.llm_policy import ROUTE_CANDIDATES, canonical_model
from citypods.compute.llm_submission_telemetry import record as record_submission_telemetry
from citypods.compute.oversize_report import record_oversize
from citypods.judging import ledger
from citypods.judging.adjudication import (
    adjudication_unbuildable_key,
    adjudicator_for_group,
    choose_due,
    due_questions,
    in_sample,
    pending_adjudication,
    sibling_model_of,
    subject_adjudicator,
)
from citypods.judging.backends import (
    COUNTED_PACK_SHARE,
    DECISION_SIBLING_MODELS,
    REASON_MAX,
    STABILITY_ORDER,
    AdjudicatorBackend,
    ChatJudgeBackend,
    Item,
    JevBackend,
    Packet,
    anchor_backend_class,
    choose_options,
)
from citypods.judging.families import (
    UNKNOWN_FAMILY,
    anchor_family,
    anchor_for,
    choose_sibling_candidates,
    family_of,
    sibling_candidates,
)
from citypods.judging.packing import item_size, pack, pack_arms
from citypods.judging.probes import (
    Probe,
    is_probe_subject,
    order_key,
    probe_subject,
)
from citypods.judging.quotes import quote_valid
from citypods.judging.tasks import (
    EpisodeTexts,
    Evidence,
    Subject,
    TaskSpec,
    make_evidence,
    transcript_identity,
)
from citypods.judging.text_cache import TextCache
from citypods.storage.base import StorageReadUnavailable

ANCHOR_PURPOSE = "judge:anchor"
# The most packets one pass gives the anchors after the first together (review/58 12.9), unless
# ``judging.later_anchor_packets_per_run`` says otherwise. They never take over half the run cap.
DEFAULT_LATER_ANCHOR_PACKETS = 36
# Packets refused by their terminal-failure marker that one shadow model may skip in a pass.
SHADOW_BLOCKED_SKIP_LIMIT = 20
SIBLING_PURPOSE = "judge:sibling"
ADJUDICATOR_PURPOSE = "judge:adjudicator"
PURPOSES = {
    "anchor": ANCHOR_PURPOSE,
    "sibling": SIBLING_PURPOSE,
    "adjudicator": ADJUDICATOR_PURPOSE,
}
# Adjudicator packets: up to 20 questions (review/53 PR5) under a ceiling every adjudicator route
# clears; the BeatAPI DeepSeek leg, with a 128,000-token context, is the smallest.
ADJUDICATOR_CEILING = (60_000, 20)

# Chat sibling ceilings (review/53 PR3 "Packing"): Gemma's AI Studio routes have a 14,400-token
# hard ceiling and a 14,400-token minute budget. The Worker reserves estimate x its input ratio
# (1.4 for these keys) plus the forecast output (about 1,900), so a packet must stay under
# (14,400 - 1,900) / 1.4 = about 8,900 estimated tokens or it can never be admitted there
# (10,000 was measured to strand ~2,600 queued packets, 2026-10-16). Nemotron 3 Super about 24,000.
SIBLING_CEILINGS: dict[str, tuple[int, int]] = {
    "google/gemma-4-31b-it": (8_500, 25),
    "google/gemma-4-26b-a4b-it": (8_500, 25),
    "openrouter/nvidia/nemotron-3-super-120b-a12b:free": (24_000, 25),
    "openrouter/nvidia/nemotron-3.5-super-vl:free": (24_000, 25),
    # Groq's 7,000-token minute budget is also its hard input ceiling: (7,000 - ~1,900 forecast
    # output) leaves about 5,000, and the Worker's own packing figure tightens this further.
    "qwen/qwen3.8-27b": (4_500, 10),
}
DEFAULT_SIBLING_CEILING = (10_000, 20)
# Transcripts one pass may read to quote-check collected answers
# (overridden by site_config judging.quote_check_reads).
DEFAULT_QUOTE_CHECK_READS = 400


@dataclass
class JudgingContext:
    tasks: Sequence[TaskSpec]
    anchor: LaneConfig
    sibling: LaneConfig
    families: Mapping[str, str]
    # episode -> EpisodeTexts (transcript segments, chapters, tag definitions)
    texts_for: Callable[[Any], EpisodeTexts]
    # returns the deferred record for a recipe: JobResult, JobHandle or None
    look_up: Callable[[str], Any]
    # submits one packet's job; returns JobResult, JobHandle, or raises
    submit: Callable[[Packet, Any], Any]
    # True when a packet's job failed in a way only a smaller packet can fix.
    needs_split: Callable[[str], bool] = lambda _recipe: False
    # True when the provider's content filter refused a packet's job.
    content_refused: Callable[[str], bool] = lambda _recipe: False
    # Sibling size arms run side by side, name -> scale of the usual item limit (review/78 §11).
    # Empty: every packet is packed at the usual limits.
    sibling_size_arms: Mapping[str, float] = field(default_factory=dict)
    # Takes a pass's accepted-answer counts for the packet record (review/78 §10.3).
    record_valid: Callable[[ValidItems], None] = lambda _valid: None
    all_tiers_sample_rate: float = 0.05
    stop: Callable[[], bool] | None = None
    # purpose -> packets left this run. Shared across every source the run visits (the stage passes
    # the StageContext's dict and lock), so the lane's per-run cap binds the whole run.
    run_caps: dict[str, int] = field(default_factory=dict)
    run_caps_lock: Any = None
    later_anchor_packets: int = DEFAULT_LATER_ANCHOR_PACKETS
    # Plan and pack only: count what would be sent and submit nothing (the PR4 rehearsal).
    dry_run: bool = False
    # The Worker's learned input ratio for the anchor's route (None: unreadable, so packets are
    # sized for the unmeasured default). Packets must stay under the route's ceiling once scaled.
    anchor_input_ratio: float | None = None
    # purpose -> most packets that may be waiting at the Worker at once. A pass submits only into
    # the room left, so a backlog the providers drain slowly cannot grow the Worker queue without
    # bound (the PR4 shadow run queued ~8,500 jobs, adding ~3,300 a day against ~700 claimed).
    max_outstanding: dict[str, int] = field(default_factory=dict)
    # PR5: the adjudicator lane (None: adjudication is off) and the shares of subjects it samples.
    adjudicator: LaneConfig | None = None
    calibration_sample_rate: float = 0.0
    stability_sample_rate: float = 0.0
    # Transcripts one pass may read to check the quotes of answers it collects; an answer whose
    # evidence cannot be read yet waits (its marker stays) for a later pass.
    quote_check_reads: int = DEFAULT_QUOTE_CHECK_READS
    # Direct-storage retry when a CDN transcript rebuilds a different evidence digest.
    texts_for_origin: Callable[[Any], EpisodeTexts] | None = None
    # PR6: human-verified probes asked invisibly of each judge that has live work this pass, up to
    # ``probes_per_pass`` per judge, each probe once per judge and prompt version.
    probes: Sequence[Probe] = ()
    probes_per_pass: int = 0
    # PR6: finalized weekly-audit answers as ledger rows by subject id; each is appended to its
    # subject's ledger once (the judge lane is the only writer of the ``judging`` block).
    audit_rows: Mapping[str, Sequence[Mapping[str, Any]]] = field(default_factory=dict)
    # model -> usable route capacity from the Worker's cheap route view (0 when blocked). A missing
    # model counts as 1.0, so with no reading the choice is by backlog alone.
    sibling_headroom: dict[str, float] = field(default_factory=dict)
    # Per-pass load that decides which sibling takes a new subject: packets still waiting at the
    # Worker per model (read while collecting) and items assigned so far this pass.
    sibling_recipes: dict[str, set[str]] = field(default_factory=dict)
    sibling_assigned: Counter = field(default_factory=Counter)
    # model -> packets it may still take this pass under the sibling outstanding limit, which
    # applies to each judge model separately (set by _apply_backpressure; empty: unlimited).
    sibling_room: dict[str, int] = field(default_factory=dict)
    # model -> a tighter outstanding limit for that sibling than the purpose's (review/58 12.6:
    # a small-quota model must not queue more packets than it can drain in a day or two).
    sibling_max_outstanding: dict[str, int] = field(default_factory=dict)
    # model -> the Worker's packing ceiling (chars/4 estimate) for the model's smallest route.
    sibling_pack_ceilings: dict[str, int] = field(default_factory=dict)
    # model -> the Worker's provider-token packing limit for the same route, when stated.
    sibling_pack_token_limits: dict[str, int] = field(default_factory=dict)
    # Primary anchor model -> the Worker's provider-token packing limit, when stated.
    anchor_pack_token_limit: int | None = None
    # Shadow anchors (review/59 Karpo): model -> most packets one run may send it. They re-ask only
    # the first-tier "supported" tag question the lane's own anchor already judges, record under
    # their own model identity, and never enter ``anchor.models`` (no calibration, display or
    # escalation use). Empty: off.
    shadow_anchors: Mapping[str, int] = field(default_factory=dict)


@dataclass
class JudgingStats:
    counts: Counter = field(default_factory=Counter)
    episodes_complete: set[str] = field(default_factory=set)
    episodes_with_work: set[str] = field(default_factory=set)
    # Episodes whose texts could not be read this pass (TextsUnavailable): skipped, never complete.
    episodes_unavailable: set[str] = field(default_factory=set)
    # Episodes the bounded plan reached this pass; only these can be found complete.
    episodes_planned: set[str] = field(default_factory=set)
    # purpose -> recipes of packets still waiting at the Worker (read while collecting).
    outstanding: dict[str, set[str]] = field(default_factory=dict)
    # Consecutive unreadable record reads, and whether this pass has stopped trying to read them.
    lookup_streak: int = 0
    lookup_gave_up: bool = False
    lookup_waited: float = 0.0


class TextsUnavailable(Exception):
    """``texts_for`` could not read an episode's texts right now (a transient storage outage).

    The episode is skipped this pass and stays incomplete: nothing is marked unbuildable and the
    rest of the run goes on, so one unreadable transcript never aborts the lane."""


def _episode_uid(ep: Any) -> str:
    return str(getattr(ep, "uid", None) or getattr(ep, "guid", "") or "")


def _take_run_slot(ctx: JudgingContext, purpose: str) -> bool:
    def take() -> bool:
        left = ctx.run_caps.get(purpose)
        if left is None:
            return True
        if left <= 0:
            return False
        ctx.run_caps[purpose] = left - 1
        return True

    if ctx.run_caps_lock is None:
        return take()
    with ctx.run_caps_lock:
        return take()


def _return_run_slot(ctx: JudgingContext, purpose: str) -> None:
    def give() -> None:
        if purpose in ctx.run_caps:
            ctx.run_caps[purpose] += 1

    if ctx.run_caps_lock is None:
        give()
    else:
        with ctx.run_caps_lock:
            give()


# Share of the Worker's packing ceiling a packet may use: the ceiling is for the request as the
# Worker sizes it, including system prompt, item framing, and structured contract.
PACK_CEILING_SAFETY = 0.9
# The configured ceiling is the safe default used when the Worker cannot be read. When it can, the
# Worker's figure decides, up to this multiple of the default.
PACK_CEILING_GROWTH = 1.5


def _sibling_backend(
    model: str,
    pack_ceilings: Mapping[str, int] | None = None,
    token_limits: Mapping[str, int] | None = None,
) -> ChatJudgeBackend | JevBackend:
    """The packer for a sibling model (review/55 piece 2).

    Without a Worker figure: the configured ceiling. With one: 90% of the largest packet the Worker
    will admit on the model's smallest route (its tightest size limit over the p95 packing ratio),
    at most 1.5x the configured ceiling, applied to the complete serialized request so packets track
    admission instead of a hard-coded guess in both directions. When the Worker also states the
    provider-token limit, and the model's tokenizer can count, packets are sized in those tokens
    and sent with the same per-model counts for the Worker's own admission.
    """
    if model in DECISION_SIBLING_MODELS:
        # A decision model takes the anchor's typed questions and is sized as a later anchor is.
        decision = anchor_backend_class(model)()
        counted_limit = (token_limits or {}).get(model)
        worker = (pack_ceilings or {}).get(model)
        # Count in the model's own tokens only against a limit stated in them. With just the
        # Worker's chars/4 figure, size in that estimate so the two are comparable.
        if counted_limit or not worker:
            decision.use_token_counts(model, token_limit=counted_limit)
        if worker and not decision.counting_model:
            decision.max_total_tokens = min(
                decision.max_total_tokens, max(1, int(worker * PACK_CEILING_SAFETY))
            )
            decision.max_question_tokens = min(
                decision.max_question_tokens, decision.max_total_tokens
            )
        return decision
    total, items = SIBLING_CEILINGS.get(model, DEFAULT_SIBLING_CEILING)
    worker = (pack_ceilings or {}).get(model)
    if worker:
        # Never above the safe share of what the Worker will admit, however small; an item too big
        # for every structural same-model route remains payload_too_large. A Gemma item above
        # only Google's target is isolated intact for larger-route admission.
        total = max(1, min(int(total * PACK_CEILING_GROWTH), int(worker * PACK_CEILING_SAFETY)))
    overflow_limits = []
    if model.startswith("google/gemma-4-"):
        for route in ROUTE_CANDIDATES.get(canonical_model(model), ()):
            if not route.free or route.experimental or route.output_context_limit < 2048:
                continue
            capacity = max(0, route.input_context_limit - 2048)
            if route.hard_input_ceiling:
                capacity = min(capacity, route.hard_input_ceiling)
            overflow_limits.append(math.floor(capacity / route.input_token_ratio))
    overflow_limit = max(overflow_limits, default=0)
    backend = ChatJudgeBackend(
        max_total_tokens=total,
        max_items=items,
        allow_single_item_overflow=overflow_limit > 0,
        overflow_input_limit=overflow_limit or None,
    )
    worker_tokens = (token_limits or {}).get(model)
    if isinstance(worker_tokens, int) and not isinstance(worker_tokens, bool) and worker_tokens > 0:
        backend.use_token_counts(model)
        if backend.counting_model:
            ratio = (
                worker_tokens / worker
                if isinstance(worker, int) and not isinstance(worker, bool) and worker > 0
                else 1.0
            )
            token_total = min(
                int(worker_tokens * COUNTED_PACK_SHARE),
                int(total * ratio),
            )
            backend.max_total_tokens = max(1, token_total)
            backend.max_question_tokens = backend.max_total_tokens
    return backend


def _marker(packet: Packet, item: Item, subject: Subject) -> dict[str, Any]:
    return {
        "subject_id": subject.subject_id,
        "question_id": item.question_id,
        "judge_model": packet.judge_model,
        "prompt_version": item.question.prompt_version,
        "context_tier": item.tier,
        "evidence_digest": item.evidence.digest,
        "task": subject.task,
        "kind": item.question.kind,
        "qid": item.qid,
        "ref": packet.ref(item),
        "judge_role": packet.role,
        "purpose": packet.purpose,
        "recipe_hash": packet.recipe_hash,
        # A refusal of a one-item packet names the item (see ``_collect``).
        "packet_items": len(packet.items),
        "sample": item.sample,
        "options": [list(pair) for pair in item.options],
    }


def _adjudicator_backend() -> AdjudicatorBackend:
    total, items = ADJUDICATOR_CEILING
    return AdjudicatorBackend(max_total_tokens=total, max_items=items)


def _backend_for(role: str, model: str, ctx: JudgingContext | None = None):
    if role == "anchor":
        # By the anchor's own model, so a JEV answer collected after the swap parses as JEV's.
        # The measured input ratio is the primary anchor's route's; another anchor uses its default.
        ratio = (
            ctx.anchor_input_ratio
            if ctx is not None and model == ctx.anchor.primary_model
            else None
        )
        backend = anchor_backend_class(model)(ratio)
        token_limit = (
            ctx.anchor_pack_token_limit
            if ctx is not None and model == ctx.anchor.primary_model
            else None
        )
        backend.use_token_counts(model, token_limit=token_limit)
        return backend
    if role == "adjudicator":
        return _adjudicator_backend()
    return _sibling_backend(
        model,
        ctx.sibling_pack_ceilings if ctx is not None else None,
        ctx.sibling_pack_token_limits if ctx is not None else None,
    )


def _capped(item: Item, judge_model: str) -> Item:
    """``item`` carrying the smallest packet cap any of its subjects has for this judge."""
    question_id = _base_question_id(item.question.id)
    caps = [
        cap
        for subject in item.subjects
        if (cap := ledger.pack_cap(subject, question_id, judge_model))
    ]
    return replace(item, max_items=min(caps)) if caps else item


def _base_question_id(question_id: str) -> str:
    """A stored question id without its order suffix (``_r`` reversed, ``_s`` stability)."""
    for suffix in ("_r", STABILITY_ORDER):
        if question_id.endswith(suffix):
            return question_id.removesuffix(suffix)
    return question_id


def _record(packet: Packet, rows, stats: JudgingStats) -> None:
    for subject, row in rows:
        if ledger.append_judgment(subject, row):
            stats.counts["judgments_appended"] += 1


class _Defer:
    """Sentinel: an answer's evidence cannot be read yet, so its marker waits for a later pass."""


DEFER = _Defer()


def _choose_text(spec: TaskSpec, group: Sequence[Subject], options) -> str | None:
    by_id = {subject.subject_id: subject for subject in group}
    try:
        return "\n".join(f"{letter}: {by_id[sid].payload.get('quote')}" for letter, sid in options)
    except KeyError:
        return None


def _tag_evidence_for_quote(subject, item, texts, evidence):
    if (
        subject.task == "tag"
        and item.tier in ("T1", "T2")
        and (evidence is None or evidence.digest != item.evidence.digest)
    ):
        from citypods.judging.tag_task import _evidence as tag_evidence

        # The layout before LLM evidence's ``start`` was read, then the older T2 layout.
        for older in ({"quoted_start": False}, {"legacy": True}):
            old = tag_evidence(subject, item.tier, texts, **older)
            if old is not None and old.digest == item.evidence.digest:
                return old
    return evidence


def _evidence_text(
    subject: Subject,
    item: Item,
    marker: Mapping[str, Any],
    ctx: JudgingContext,
    episodes: Mapping[str, Any],
    read: set[str],
) -> str | _Defer | None:
    """The evidence a chat judge was sent, rebuilt from the transcript, for its quote check.

    ``None`` when it cannot be rebuilt identically (the digest differs, the episode is gone):
    the row is kept with ``quote_valid`` unset. ``DEFER`` when the transcript cannot be read now
    (an outage, or this pass's read budget is spent): the marker stays for the next pass."""
    from citypods.judging.tasks import task as task_spec

    if is_probe_subject(subject.subject_id):
        probe = next((p for p in ctx.probes if p.subject_id == subject.subject_id), None)
        if probe is None or probe.digest != item.evidence.digest:
            return None
        return probe.evidence
    episode = episodes.get(subject.episode_uid)
    if episode is None:
        return None
    uid = subject.episode_uid
    if uid not in read and len(read) >= ctx.quote_check_reads:
        return DEFER
    try:
        texts = ctx.texts_for(episode)
    except TextsUnavailable:
        return DEFER
    read.add(uid)
    spec = task_spec(subject.task)
    if item.question.kind == "choose":
        text = _choose_text(spec, spec.subjects(episode), item.options)
        evidence = make_evidence(item.tier, text) if text is not None else None
    else:
        evidence = spec.evidence(subject, item.tier, texts)
        evidence = _tag_evidence_for_quote(subject, item, texts, evidence)
    if evidence is None or evidence.digest != item.evidence.digest:
        if item.question.kind != "choose" and ctx.texts_for_origin is not None:
            try:
                origin_texts = ctx.texts_for_origin(episode)
            except (StorageReadUnavailable, TextsUnavailable):
                return DEFER
            evidence = spec.evidence(subject, item.tier, origin_texts)
            evidence = _tag_evidence_for_quote(subject, item, origin_texts, evidence)
        if evidence is None or evidence.digest != item.evidence.digest:
            return None
    return evidence.text


# A pending packet whose record could not be read this pass (storage outage). Its marker stays and
# it counts as outstanding, exactly like a packet still waiting at the Worker.
_UNREADABLE = object()
# This many unreadable reads in a row means storage itself is down, not one bad object. A down store
# would make each of thousands of markers wait out its own retry budget, so the pass instead waits
# for it to recover (probing the same record), for at most _RECOVERY_WAIT_SECONDS in total. If it
# does not recover in that time the rest are not tried this pass and keep their markers: giving up
# on the first blip (3 reads, 2026-10-17 run 38984100770) threw away a whole pass of collection.
_MAX_UNREADABLE_STREAK = 3
_RECOVERY_WAIT_SECONDS = 300.0
_RECOVERY_PROBE_SECONDS = 30.0
_sleep = time.sleep
_monotonic = time.monotonic


def _wait_for_storage(ctx: JudgingContext, recipe: str, stats: JudgingStats) -> Any:
    """Probe ``recipe`` until it reads or the pass's recovery budget is spent.

    The budget is wall-clock time, probes included: a failing read can itself take tens of
    seconds, so only the time actually spent here counts against ``_RECOVERY_WAIT_SECONDS``."""
    started = _monotonic()
    deadline = started + (_RECOVERY_WAIT_SECONDS - stats.lookup_waited)
    try:
        while (remaining := deadline - _monotonic()) > 0:
            _sleep(min(_RECOVERY_PROBE_SECONDS, remaining))
            try:
                record = ctx.look_up(recipe)
            except StorageReadUnavailable:
                stats.counts["lookup_probe_failed"] += 1
                continue
            stats.lookup_streak = 0
            stats.counts["lookup_recovered"] += 1
            waited = stats.lookup_waited + _monotonic() - started
            print(f"[judge] storage readable again after {waited:.0f}s", flush=True)
            return record
    finally:
        stats.lookup_waited += _monotonic() - started
    stats.lookup_gave_up = True
    print("[judge] storage still unavailable; skipping record reads for this pass", flush=True)
    return _UNREADABLE


# Pending-packet records are independent small reads, so they are fetched concurrently before the
# sequential collect below. Sequentially, ~2,800 records at ~0.3 s each is 14 minutes on a healthy
# store and unbounded on a slow one (runner reads stalled 2026-10-17). The whole prefetch is
# bounded: records not read by then stay pending and are collected on a later pass.
_PREFETCH_WORKERS = 8
_PREFETCH_BUDGET_SECONDS = 600.0


def _read_batch(
    recipes: Sequence[str],
    ctx: JudgingContext,
    deadline: float,
    records: dict[str, Any],
    stats: JudgingStats,
) -> bool:
    """Read ``recipes`` in parallel into ``records``; True when storage looks down.

    Stops as soon as ``_MAX_UNREADABLE_STREAK`` reads in a row fail with nothing read in between
    (a store that is down fails every read, each after its own deadline). Reads still running at
    ``deadline`` are stored as ``_UNREADABLE``; reads cancelled by a trip are left out."""
    executor = ThreadPoolExecutor(max_workers=min(_PREFETCH_WORKERS, len(recipes)))
    futures = {executor.submit(ctx.look_up, recipe): recipe for recipe in recipes}
    pending = set(futures)
    streak = 0
    tripped = False
    started = _monotonic()
    try:
        while pending and not tripped and (remaining := deadline - _monotonic()) > 0:
            done, pending = wait(pending, timeout=min(remaining, 30.0), return_when=FIRST_COMPLETED)
            for future in done:
                try:
                    records[futures[future]] = future.result()
                    streak = 0
                except Exception:  # noqa: BLE001 -- retried later, where a real error surfaces
                    stats.counts["prefetch_failed"] += 1
                    streak += 1
                    tripped = tripped or streak >= _MAX_UNREADABLE_STREAK
            if done and len(records) % 500 < len(done):
                print(
                    f"[judge] read {len(records)}/{len(futures)} pending records "
                    f"in {_monotonic() - started:.0f}s "
                    f"({stats.counts['prefetch_failed']} unavailable)",
                    flush=True,
                )
    finally:
        for future in pending:
            future.cancel()
            if not tripped:
                records[futures[future]] = _UNREADABLE
        executor.shutdown(wait=False, cancel_futures=True)
    if pending and not tripped:
        stats.counts["prefetch_timed_out"] += len(pending)
        print(
            f"[judge] record reads still running at the budget: {len(pending)} left pending "
            "for a later pass",
            flush=True,
        )
    return tripped


def _prefetch_records(
    subjects: Sequence[Subject], ctx: JudgingContext, stats: JudgingStats
) -> dict[str, Any]:
    """Records for every pending packet of ``subjects``, read in parallel within a time budget.

    Holds records that were read (a result, a handle, or ``None`` for a missing one) and
    ``_UNREADABLE`` for those that could not be. When consecutive reads fail the store is treated
    as down: the pass waits (bounded, ``_wait_for_storage``) for it to come back and retries the
    rest once in parallel; if it does not come back the rest keep their markers this pass."""
    recipes = list(
        dict.fromkeys(
            str(marker.get("recipe_hash") or "")
            for subject in subjects
            for marker in ledger.pending(subject)
            if marker.get("recipe_hash")
        )
    )
    if len(recipes) < 2:
        return {}
    stats.counts["prefetch_records"] = len(recipes)
    records: dict[str, Any] = {}
    deadline = _monotonic() + _PREFETCH_BUDGET_SECONDS
    for attempt in range(2):
        todo = [recipe for recipe in recipes if recipe not in records]
        if not todo or not _read_batch(todo, ctx, deadline, records, stats):
            break
        recovered = _wait_for_storage(ctx, todo[0], stats) if attempt == 0 else _UNREADABLE
        if recovered is _UNREADABLE:
            stats.lookup_gave_up = True
            break
        records[todo[0]] = recovered
    unread = [recipe for recipe in recipes if recipe not in records]
    for recipe in unread:
        records[recipe] = _UNREADABLE
    stats.counts["lookup_unavailable"] += len(unread)
    return records


def _look_up(ctx: JudgingContext, recipe: str, stats: JudgingStats) -> Any:
    """The packet's record, or ``_UNREADABLE`` when storage is unavailable for it (never raises)."""
    if stats.lookup_gave_up:
        stats.counts["lookup_unavailable"] += 1
        stats.counts["lookup_skipped"] += 1
        return _UNREADABLE
    try:
        record = ctx.look_up(recipe)
    except StorageReadUnavailable as exc:
        stats.counts["lookup_unavailable"] += 1
        stats.lookup_streak += 1
        print(f"[judge] record read unavailable for {exc.key}; keeping its marker", flush=True)
        if stats.lookup_streak >= _MAX_UNREADABLE_STREAK:
            return _wait_for_storage(ctx, recipe, stats)
        return _UNREADABLE
    stats.lookup_streak = 0
    return record


def _needs_split(ctx: JudgingContext, recipe: str) -> bool | None:
    """``ctx.needs_split``, or ``None`` when the record cannot be read just now."""
    try:
        return ctx.needs_split(recipe)
    except Exception as exc:  # noqa: BLE001 -- one unreadable record must not abort the lane
        print(f"[judge] failure record unreadable for {recipe}: {exc}", flush=True)
        return None


def _content_refused(ctx: JudgingContext, recipe: str) -> bool | None:
    """``ctx.content_refused``, or ``None`` when the record cannot be read just now."""
    try:
        return ctx.content_refused(recipe)
    except Exception as exc:  # noqa: BLE001 -- one unreadable record must not abort the lane
        print(f"[judge] failure record unreadable for {recipe}: {exc}", flush=True)
        return None


def _collect(
    subjects: Sequence[Subject],
    ctx: JudgingContext,
    stats: JudgingStats,
    episodes: Mapping[str, Any] | None = None,
) -> None:
    """Turn finished in-flight questions into judgments; drop markers that can never finish.

    A record that cannot be read right now (``StorageReadUnavailable``, a transient storage outage)
    is not a missing record: its marker stays and counts as outstanding, and a later pass collects
    it. One unreadable object must never abort the whole lane.

    A chat judge's or adjudicator's answer is stored with ``quote_valid``: whether the quote in its
    reason occurs in the evidence it was sent (review/53 PR5).
    """
    from citypods.judging.tasks import task as task_spec

    episodes = episodes or {}
    outputs: dict[str, Any] = _prefetch_records(subjects, ctx, stats)
    read: set[str] = set()
    collected = [*subjects, *_probe_subjects(subjects)]
    # Items, not markers: one choose item leaves a marker on each subject it compares.
    packet_items: dict[str, dict[str, str]] = {}
    for subject in collected:
        for marker in ledger.pending(subject):
            recipe = str(marker.get("recipe_hash") or "")
            qids = packet_items.setdefault(recipe, {})
            qids[str(marker.get("qid") or "")] = str(marker.get("kind") or "")
    packet_sizes = {recipe: len(qids) for recipe, qids in packet_items.items()}
    split: dict[str, bool | None] = {}
    refused: dict[str, bool | None] = {}
    valid = ValidItems()
    for subject in collected:
        for marker in ledger.pending(subject):
            recipe = str(marker.get("recipe_hash") or "")
            if recipe not in outputs:
                outputs[recipe] = _look_up(ctx, recipe, stats) if recipe else None
            record = outputs[recipe]
            retired = _retired_role(marker, ctx)
            if retired and (record is _UNREADABLE or isinstance(record, JobHandle)):
                # A packet for a judge its lane no longer names (the JEV anchor, retired
                # 2026-11-05; the Gemma sibling, removed 2026-11-13) must not hold the current
                # judges' outstanding room. A queued one is let go; an unreadable one keeps its
                # marker until it can be read. An answer it already has is collected below and
                # kept under the retired model's own identity.
                if isinstance(record, JobHandle):
                    ledger.drop_pending(subject, marker)
                    stats.counts[f"retired_{retired}_pending_dropped"] += 1
                continue
            if record is _UNREADABLE or isinstance(record, JobHandle):
                stats.counts["still_pending"] += 1
                purpose = str(marker.get("purpose") or "")
                stats.outstanding.setdefault(purpose, set()).add(recipe)
                if purpose == SIBLING_PURPOSE:
                    ctx.sibling_recipes.setdefault(str(marker.get("judge_model") or ""), set()).add(
                        recipe
                    )
                continue
            if not isinstance(record, JobResult):
                # No record (a failed submission, a cancelled or structurally blocked packet): the
                # question becomes due again and is re-planned for the current judges. This is the
                # Slice 3a rebatch branch -- never an unchanged-recipe resubmission.
                if recipe and packet_sizes[recipe] > 1:
                    if recipe not in split:
                        split[recipe] = _needs_split(ctx, recipe)
                    if split[recipe] is None:
                        stats.counts["still_pending"] += 1  # read again on a later pass
                        continue
                    if split[recipe]:
                        ledger.set_pack_cap(
                            subject,
                            _base_question_id(str(marker.get("question_id") or "")),
                            str(marker.get("judge_model") or ""),
                            packet_sizes[recipe] // 2,
                        )
                        stats.counts["replanned_smaller"] += 1
                elif (
                    recipe
                    and marker.get("judge_role") == "anchor"
                    and marker.get("packet_items") == 1
                ):
                    if recipe not in refused:
                        refused[recipe] = _content_refused(ctx, recipe)
                    if refused[recipe] is None:
                        stats.counts["still_pending"] += 1
                        continue
                    if refused[recipe]:
                        ledger.mark_anchor_refused(subject, str(marker.get("judge_model") or ""))
                        stats.counts["anchor_refused"] += 1
                ledger.drop_pending(subject, marker)
                stats.counts["replanned"] += 1
                continue
            question_id = str(marker.get("question_id") or "")
            question = task_spec(subject.task).question(_base_question_id(question_id))
            tier = str(marker["context_tier"])
            item = Item(
                question=question,
                tier=tier,
                # Answers are keyed by qid; the digest is the one the question was asked with.
                evidence=Evidence(tier, "", str(marker["evidence_digest"])),
                subjects=(subject,),
                sample=str(marker.get("sample") or "routine"),
                options=tuple(tuple(pair) for pair in marker.get("options") or ()),
                order=question_id[len(question.id) :],
                asked_qid=str(marker["qid"]),
                asked_ref=str(marker.get("ref") or ""),
                asked_peers=(
                    tuple(packet_items[recipe].items())
                    if len(packet_items[recipe]) == marker.get("packet_items")
                    and all(packet_items[recipe].values())
                    else ()
                ),
            )
            role = str(marker.get("judge_role") or "")
            packet = Packet(
                str(marker.get("purpose") or ""),
                role,
                str(marker["judge_model"]),
                (item,),
            )
            rows = _backend_for(packet.role, packet.judge_model).parse(packet, record.output)
            evidence_text: str | _Defer | None = None
            # A decision model gives no reason, so there is no quote to check.
            quoted = role != "anchor" and packet.judge_model not in DECISION_SIBLING_MODELS
            if quoted and rows:
                evidence_text = _evidence_text(subject, item, marker, ctx, episodes, read)
                if evidence_text is DEFER:
                    stats.counts["quote_check_deferred"] += 1
                    continue  # keep the marker: the answer is recorded once it can be checked
            ledger.drop_pending(subject, marker)
            for _subject, row in rows:
                row["packet_id"] = recipe
                if quoted:
                    if isinstance(evidence_text, str):
                        row["quote_valid"] = quote_valid(row.get("reason"), evidence_text)
                        stats.counts[f"quote_{'valid' if row['quote_valid'] else 'invalid'}"] += 1
                    else:
                        stats.counts["quote_unchecked"] += 1
                    if row.get("reason"):
                        # Checked in full above; the stored copy stays short.
                        row["reason"] = str(row["reason"])[:REASON_MAX]
            if not rows:
                stats.counts["answer_missing"] += 1
            _record(packet, rows, stats)
            valid.add(recipe, item.asked_qid, 1 if rows else 0)
    ctx.record_valid(valid)
    stats.counts["quote_check_unique_episodes"] += len(read)
    _count_superseded_outstanding(subjects, ctx, stats, outputs)


def _import_audit(subjects: Sequence[Subject], ctx: JudgingContext, stats: JudgingStats) -> None:
    """Append finalized human audit answers to their subjects' ledgers (one vote each)."""
    if not ctx.audit_rows:
        return
    for subject in subjects:
        for row in ctx.audit_rows.get(subject.subject_id, ()):
            if ledger.append_judgment(subject, row):
                stats.counts["audit_imported"] += 1
                stats.episodes_with_work.add(subject.episode_uid)


def _probe_subjects(subjects: Sequence[Subject]) -> list[Subject]:
    """Probe subjects with answers in flight: they live in the ledger of the episode that carried
    them, under ``probe:<id>``, so a pass over that episode's subjects must collect them too."""
    found: list[Subject] = []
    stores = {id(subject.store): (subject.store, subject.episode_uid) for subject in subjects}
    for store, uid in stores.values():
        for subject_id, entry in (store.get("subjects") or {}).items():
            if is_probe_subject(subject_id) and isinstance(entry, dict) and entry.get("pending"):
                found.append(
                    Subject(
                        task=str(entry.get("task") or ""),
                        subject_id=subject_id,
                        episode_uid=uid,
                        group=None,
                        producer_model=None,
                        payload={},
                        store=store,
                    )
                )
    return found


def _add_probes(
    units: dict[tuple[str, str], list[list[Item]]], ctx: JudgingContext, stats: JudgingStats
) -> None:
    """Mix due probes into each judge's live packets (review/53 PR6).

    Only a judge with live work this pass gets any, so a probe never costs a packet of its own. A
    probe's subject lives in the ledger of the first live item's episode (its host), and is asked
    of a judge at most once per host and prompt version. The order rotates with the judge and the
    host, so over passes every probe reaches every judge in a different sequence; the report
    counts asks."""
    from citypods.judging.tasks import task as task_spec

    if not ctx.probes or ctx.probes_per_pass <= 0:
        return
    for (role, model), judge_units in list(units.items()):
        if role == "anchor" and model in ctx.shadow_anchors:
            continue
        host = next(
            (item.subjects[0] for unit in judge_units for item in unit if item.subjects), None
        )
        if host is None:
            continue
        probe_units: list[list[Item]] = []
        for probe in sorted(ctx.probes, key=lambda p: order_key(p, f"{model}|{host.subject_id}")):
            if len(probe_units) >= ctx.probes_per_pass:
                break
            question = task_spec(probe.task).question(probe.question_id)
            subject = probe_subject(probe, host)
            key = (
                subject.subject_id,
                question.id,
                model,
                question.prompt_version,
                probe.tier,
                probe.digest,
            )
            if any(ledger.key_of(r) == key for r in ledger.judgments(subject)) or ledger.has_key(
                subject, key
            ):
                continue
            item = Item(
                question,
                probe.tier,
                make_evidence(probe.tier, probe.evidence),
                (subject,),
                "probe",
            )
            probe_units.append([item])
            stats.counts[f"probes_asked:{role}"] += 1
        # Prepend so probes share the first packet instead of sitting at the tail where
        # backpressure and run caps cut them off on backlogged judges.
        judge_units[:0] = probe_units


def _retired_role(marker: Mapping[str, Any], ctx: JudgingContext) -> str | None:
    """The role of a packet asked of a model its lane no longer names, else None.

    An anchor packet for a model other than the lane's anchor (JEV, review/58 WP9), or a sibling
    packet for a model the sibling lane no longer lists (Gemma 4 31B, review/58 12.6)."""
    role = str(marker.get("judge_role") or "")
    model = str(marker.get("judge_model") or "")
    if role == "anchor" and model not in ctx.anchor.models and model not in ctx.shadow_anchors:
        return "anchor"
    if role == "sibling" and model and model not in ctx.sibling.models:
        return "sibling"
    return None


def _count_superseded_outstanding(
    subjects: Sequence[Subject],
    ctx: JudgingContext,
    stats: JudgingStats,
    outputs: dict[str, Any],
) -> None:
    """Count queued packets for superseded subjects, and drop their settled pending markers.

    A candidate whose evidence changes gets a new subject id, so its old subject's pending markers
    are never visited by ``_collect``. While the packet is still queued (or unreadable), the marker
    stays and counts toward the outstanding limit; once the packet has settled (``JobResult`` or
    missing record), the marker is dropped so it stops bloating ``episodes.json``."""
    current = {subject.subject_id for subject in subjects}
    stores: dict[int, tuple[dict[str, Any], str]] = {}
    for subject in subjects:
        stores.setdefault(id(subject.store), (subject.store, subject.episode_uid))
    for store, uid in stores.values():
        for subject_id, entry in (store.get("subjects") or {}).items():
            if subject_id in current or is_probe_subject(subject_id) or not isinstance(entry, dict):
                continue
            markers = entry.get("pending")
            if not markers:
                continue
            remaining = []
            dropped = False
            for marker in markers:
                recipe = (
                    str((marker or {}).get("recipe_hash") or "") if isinstance(marker, dict) else ""
                )
                if not recipe:
                    remaining.append(marker)
                    continue
                if recipe not in outputs:
                    outputs[recipe] = _look_up(ctx, recipe, stats)
                if _retired_role(marker, ctx):
                    remaining.append(marker)
                    continue  # never answered; holds no room for the current judges
                if outputs[recipe] is _UNREADABLE or isinstance(outputs[recipe], JobHandle):
                    purpose = str(marker.get("purpose") or "")
                    stats.outstanding.setdefault(purpose, set()).add(recipe)
                    if purpose == SIBLING_PURPOSE:
                        ctx.sibling_recipes.setdefault(
                            str(marker.get("judge_model") or ""), set()
                        ).add(recipe)
                    stats.counts["superseded_pending"] += 1
                    remaining.append(marker)
                else:
                    stats.counts["superseded_dropped"] += 1
                    dropped = True
            if dropped:
                if remaining:
                    entry["pending"] = remaining
                else:
                    entry.pop("pending", None)
                if uid:
                    stats.episodes_with_work.add(uid)


def _apply_backpressure(ctx: JudgingContext, stats: JudgingStats) -> None:
    """Shrink each purpose's run cap to the room left under its outstanding-packet limit.

    The sibling limit applies to each judge model on its own: a backlog on one model (2,800
    Gemma 31B packets, 2026-10-16) must not stop the pool's other models taking new work, so the
    purpose's room is the sum of every sibling model's room.
    """
    ctx.sibling_room.clear()
    for purpose, limit in ctx.max_outstanding.items():
        outstanding = len(stats.outstanding.get(purpose, ()))
        room = max(0, int(limit) - outstanding)
        if purpose == SIBLING_PURPOSE:
            ctx.sibling_room.update(
                {
                    model: max(
                        0,
                        min(int(limit), int(ctx.sibling_max_outstanding.get(model, limit)))
                        - len(ctx.sibling_recipes.get(model, ())),
                    )
                    for model in ctx.sibling.models
                }
            )
            for model, available in ctx.sibling_room.items():
                stats.counts[f"outstanding_model:{model}"] = len(ctx.sibling_recipes.get(model, ()))
                stats.counts[f"outstanding_room:{model}"] = available
            room = sum(ctx.sibling_room.values())
        stats.counts[f"outstanding:{purpose}"] = outstanding
        if ctx.run_caps_lock is not None:
            ctx.run_caps_lock.acquire()
        try:
            left = ctx.run_caps.get(purpose)
            ctx.run_caps[purpose] = room if left is None else min(left, room)
        finally:
            if ctx.run_caps_lock is not None:
                ctx.run_caps_lock.release()
        gauges = (
            [
                (model, len(ctx.sibling_recipes.get(model, ())), available)
                for model, available in sorted(
                    {
                        **dict.fromkeys(ctx.sibling_recipes, 0),
                        **ctx.sibling_room,
                    }.items()
                )
            ]
            if purpose == SIBLING_PURPOSE
            else [("(purpose total)", outstanding, room)]
        )
        for model, model_outstanding, model_room in gauges:
            record_submission_telemetry(
                "llm_judge_backpressure",
                purpose=purpose,
                model=model,
                outstanding=model_outstanding,
                limit=(
                    int(limit)
                    if purpose != SIBLING_PURPOSE
                    else min(int(limit), int(ctx.sibling_max_outstanding.get(model, limit)))
                    if model in ctx.sibling_room
                    else None
                ),
                room=model_room,
                run_cap=ctx.run_caps.get(purpose),
            )
        if room == 0:
            stats.counts[f"run_cap_outstanding:{purpose}"] += 1


def _due_tiers(
    subject: Subject, spec: TaskSpec, role: str, ctx: JudgingContext, model: str | None = None
) -> list[tuple]:
    tiers: list[tuple[str, str]] = [(spec.first_tier, "routine")]
    if role == "anchor" and spec.escalation:
        tier, low, high = spec.escalation
        for question in spec.questions:
            if question.kind != "validate":
                continue
            value = ledger.anchor_value(
                subject,
                question.id,
                spec.first_tier,
                model or ctx.anchor.primary_model,
            )
            if value is not None and low <= value <= high:
                tiers.append((tier, "escalation"))
                break
    if in_sample(subject.subject_id, ctx.all_tiers_sample_rate):
        tiers.extend((tier, "all_tiers") for tier in spec.tiers if tier != spec.first_tier)
    seen: set[str] = set()
    return [(t, s) for t, s in tiers if not (t in seen or seen.add(t))]


def _item_budget(ctx: JudgingContext) -> dict[str, int] | None:
    """Items one pass can submit per purpose: run-cap packets left times the fullest packet.

    None when either purpose is uncapped. Planning stops once both budgets are met, so a pass reads
    only the transcripts it can act on instead of the whole backlog (the first PR4 dry run spent
    over an hour planning a cold backlog it could submit a fraction of)."""
    anchor_left = ctx.run_caps.get(ANCHOR_PURPOSE)
    sibling_left = ctx.run_caps.get(SIBLING_PURPOSE)
    if anchor_left is None or sibling_left is None:
        return None
    sibling_items = max(
        (_sibling_backend(model).max_items for model in ctx.sibling.models),
        default=DEFAULT_SIBLING_CEILING[1],
    )
    return {
        ANCHOR_PURPOSE: max(0, anchor_left)
        * anchor_backend_class(ctx.anchor.primary_model).max_items,
        SIBLING_PURPOSE: max(0, sibling_left) * sibling_items,
    }


def plan(
    episodes: Sequence[Any],
    ctx: JudgingContext,
    stats: JudgingStats,
    item_budget: Mapping[str, int] | None = None,
    *,
    bounded: bool = False,
) -> dict[tuple[str, str], list[list[Item]]]:
    """Units of due items per (role, judge model), in recent-first episode order.

    A ``bounded`` (submitting) plan stops before the next episode when ``ctx.stop`` fires or once
    every purpose has ``item_budget`` items planned; episodes it does not reach stay dirty for a
    later pass. The completeness re-plan is unbounded over the episodes already planned."""
    units: dict[tuple[str, str], list[list[Item]]] = {}

    def planned(purpose: str) -> int:
        role = "anchor" if purpose == ANCHOR_PURPOSE else "sibling"
        return sum(len(unit) for (r, _m), us in units.items() if r == role for unit in us)

    for ep in episodes:
        if bounded:
            if ctx.stop is not None and ctx.stop():
                stats.counts["plan_stopped"] += 1
                break
            if item_budget is not None and all(
                planned(purpose) >= budget for purpose, budget in item_budget.items()
            ):
                stats.counts["plan_budget_reached"] += 1
                break
        stats.episodes_planned.add(_episode_uid(ep))
        texts: EpisodeTexts | None = None
        for spec in ctx.tasks:
            subjects = spec.subjects(ep)
            if not subjects:
                continue
            if texts is None:
                try:
                    texts = ctx.texts_for(ep)
                except TextsUnavailable:
                    stats.counts["texts_unavailable"] += 1
                    stats.episodes_unavailable.add(_episode_uid(ep))
                    break
            per_question = [q for q in spec.questions if q.kind != "choose"]
            group_units: dict[tuple[str, str], list[Item]] = {}
            for subject in subjects:
                anchor_model = _anchor_of(ctx, [subject])
                used = _models_used(subject)
                sibling = _pick_sibling(
                    _sibling_pool(ctx, subject.producer_model, anchor_model, used), used, ctx
                )
                if sibling is None:
                    stats.counts["no_independent_sibling"] += 1
                    if family_of(subject.producer_model, ctx.families) == UNKNOWN_FAMILY:
                        stats.counts["unknown_producer_family"] += 1
                if anchor_model is None:
                    stats.counts["no_independent_anchor"] += 1
                elif anchor_model != ctx.anchor.primary_model:
                    stats.counts[f"second_anchor:{anchor_model}"] += 1
                judges = ([("anchor", anchor_model)] if anchor_model else []) + (
                    [("sibling", sibling)] if sibling else []
                )
                if subject.task == "tag":
                    judges += [
                        ("anchor", shadow)
                        for shadow in sorted(ctx.shadow_anchors)
                        if shadow != anchor_model
                        and anchor_for([subject.producer_model], [shadow], ctx.families) == shadow
                    ]
                for role, model in judges:
                    shadow = role == "anchor" and model in ctx.shadow_anchors
                    for tier, sample in _due_tiers(subject, spec, role, ctx, model):
                        if shadow and (tier != spec.first_tier or sample != "routine"):
                            continue
                        evidence = spec.evidence(subject, tier, texts)
                        if evidence is None:
                            # Recorded so an unchanged episode is not revisited for it every pass
                            # (episode_needs_judging); a new transcript re-opens it.
                            if shadow:
                                continue
                            if texts.identity and not ctx.dry_run:
                                for question in per_question:
                                    ledger.mark_unbuildable(
                                        subject,
                                        ledger.unbuildable_key(
                                            question.id, model, question.prompt_version, tier
                                        ),
                                        texts.identity,
                                    )
                            continue
                        for question in per_question:
                            if shadow and question.id != "supported":
                                continue
                            key = (
                                subject.subject_id,
                                question.id,
                                model,
                                question.prompt_version,
                                tier,
                                evidence.digest,
                            )
                            if ledger.has_key(subject, key):
                                # Judged already; a sampled subject is asked once more, worded
                                # differently, so the report can count the judge's flips (PR5).
                                if not shadow and _stability_due(
                                    subject, question, model, tier, sample, key, ctx
                                ):
                                    stats.episodes_with_work.add(subject.episode_uid)
                                    units.setdefault((role, model), []).append(
                                        [
                                            Item(
                                                question,
                                                tier,
                                                evidence,
                                                (subject,),
                                                "stability",
                                                order=STABILITY_ORDER,
                                            )
                                        ]
                                    )
                                continue
                            item = Item(question, tier, evidence, (subject,), sample)
                            if not shadow:
                                stats.episodes_with_work.add(subject.episode_uid)
                            if spec.selection_policy == "top_k_per_group":
                                group_units.setdefault((role, model), []).append(item)
                            else:
                                units.setdefault((role, model), []).append([item])
            _plan_choose(spec, subjects, texts, ctx, group_units)
            for judge, items in group_units.items():
                if items:
                    units.setdefault(judge, []).append(items)
    return units


def _stability_due(
    subject: Subject,
    question,
    model: str,
    tier: str,
    sample: str,
    key: tuple,
    ctx: JudgingContext,
) -> bool:
    """Whether this already-judged question should be asked again as a stability probe.

    A deterministic ``stability_sample_rate`` share of subjects, at the first tier on the routine
    pass, once the original answer is recorded (a pending one has nothing to compare with yet)."""
    if sample != "routine" or ctx.stability_sample_rate <= 0:
        return False
    if not in_sample(f"{subject.subject_id}:stability", ctx.stability_sample_rate):
        return False
    if not any(ledger.key_of(row) == key for row in ledger.judgments(subject)):
        return False
    again = (key[0], f"{question.id}{STABILITY_ORDER}", *key[2:])
    return not ledger.has_key(subject, again)


def _anchor_exclusion(ctx: JudgingContext, anchor_model: str | None = None) -> frozenset[str]:
    """The anchor's family, which no sibling may share (review/58 WP9: a Gemini anchor and a
    Gemma sibling are both ``google``, so the sibling comes from the non-Google slot).

    ``anchor_model`` is the subject's own anchor (review/58 12.9: a Google-produced entry is
    anchored by a non-Google decision model); without one, the lane's primary anchor."""
    family = anchor_family(anchor_model or ctx.anchor.primary_model, ctx.families)
    return frozenset({family}) if family and family != UNKNOWN_FAMILY else frozenset()


def _anchor_of(ctx: JudgingContext, subjects: Sequence[Subject]) -> str | None:
    """The anchor for these subjects: the first active anchor model independent of every producer
    (review/58 12.9) that has not refused to read one of them, or None."""
    refused = frozenset().union(*(ledger.anchor_refusals(subject) for subject in subjects))
    return anchor_for(
        [subject.producer_model for subject in subjects],
        [model for model in ctx.anchor.models if model not in refused],
        ctx.families,
    )


def _sibling_pool(
    ctx: JudgingContext,
    producer_model: str | None,
    anchor_model: str | None,
    used: set[str] | frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """The sibling candidates for one subject, independent of its producer and its anchor.

    Slots are tried in order and a later slot is used only when no earlier one has an independent
    model, for rule subjects too (review/58 12.9): rule subjects are 94% of all subjects, and
    letting them balance into the ``secondary`` slot filled Qwen's per-model room and left the
    Nemotron-produced entries, which only that slot can judge, waiting.

    A subject keeps an independent sibling of any slot that already judged it or has a packet in
    flight (``used``), so a rule subject Qwen took under the old balancing is not asked again of
    Nemotron."""
    excluded = _anchor_exclusion(ctx, anchor_model)
    if used:
        kept = tuple(
            model
            for model in sibling_candidates(
                producer_model,
                ctx.sibling,
                ctx.families,
                allow_all_slots=True,
                exclude_families=excluded,
            )
            if model in used
        )
        if kept:
            return kept
    return sibling_candidates(producer_model, ctx.sibling, ctx.families, exclude_families=excluded)


def _models_used(subject: Subject) -> set[str]:
    """Judge models that already have a judgment or an in-flight packet for this subject."""
    return {
        str(row.get("judge_model"))
        for row in (*ledger.judgments(subject), *ledger.pending(subject))
        if row.get("judge_model")
    }


def _pick_sibling(
    candidates: Sequence[str], used: set[str], ctx: JudgingContext | None
) -> str | None:
    """The sibling for a subject with no recorded judge: the least-loaded independent candidate.

    A subject keeps the sibling that already judged it (or has a packet in flight): the ledger key
    includes the judge model, so switching would re-ask the same question of a second judge.
    Otherwise the candidate with the fewest packets waiting at the Worker, plus the items already
    assigned this pass, per unit of route headroom wins, ties going to lane order. A model whose
    routes are all blocked has no headroom and is skipped while another candidate has some.
    """
    if not candidates:
        return None
    for model in candidates:
        if model in used:
            return model
    if ctx is None or len(candidates) == 1:
        return candidates[0]

    def load(model: str) -> float:
        weight = ctx.sibling_headroom.get(model, 1.0)
        if weight <= 0 or ctx.sibling_room.get(model, 1) <= 0:
            return float("inf")
        per_packet = _sibling_backend(model).max_items
        waiting = len(ctx.sibling_recipes.get(model, ())) + ctx.sibling_assigned[model] / per_packet
        return waiting / weight

    chosen = min(enumerate(candidates), key=lambda pair: (load(pair[1]), pair[0]))[1]
    ctx.sibling_assigned[chosen] += 1
    return chosen


def _choose_evidence(spec: TaskSpec, subjects: Sequence[Subject], options) -> Evidence:
    """The evidence for a meeting's choose question: each option's quote beside its letter."""
    by_id = {s.subject_id: s for s in subjects}
    lines = [f"{letter}: {by_id[sid].payload.get('quote')}" for letter, sid in options]
    return make_evidence(spec.first_tier, "\n".join(lines))


def _plan_choose(spec, subjects, texts, ctx, group_units) -> None:
    choose = [q for q in spec.questions if q.kind == "choose"]
    if not choose or len(subjects) < 2:
        return
    question = choose[0]
    producers = [s.producer_model for s in subjects]
    anchor_model = _anchor_of(ctx, subjects)
    sibling = _pick_sibling(
        choose_sibling_candidates(
            producers,
            ctx.sibling,
            ctx.families,
            exclude_families=_anchor_exclusion(ctx, anchor_model),
        ),
        _models_used(subjects[0]),
        ctx,
    )
    judges = ([("anchor", anchor_model)] if anchor_model else []) + (
        [("sibling", sibling)] if sibling else []
    )
    for reverse, order in ((False, ""), (True, "_r")):
        options = choose_options(subjects, reverse=reverse)
        evidence = _choose_evidence(spec, subjects, options)
        for role, model in judges:
            key_subject = subjects[0]
            key = (
                key_subject.subject_id,
                f"{question.id}{order}",
                model,
                question.prompt_version,
                spec.first_tier,
                evidence.digest,
            )
            if ledger.has_key(key_subject, key):
                continue
            group_units.setdefault((role, model), []).append(
                Item(
                    question, spec.first_tier, evidence, tuple(subjects), "routine", options, order
                )
            )


def _largest_tier_evidence(spec: TaskSpec, subject: Subject, texts: EpisodeTexts):
    """The evidence at the largest tier this task's builder can produce for the subject."""
    for tier in reversed(spec.tiers):
        evidence = spec.evidence(subject, tier, texts)
        if evidence is not None:
            return tier, evidence
        if spec.name == "tag" and tier == "T2":
            return None
    return None


def plan_adjudication(
    episodes: Sequence[Any],
    ctx: JudgingContext,
    stats: JudgingStats,
    item_budget: int | None = None,
    *,
    bounded: bool = False,
) -> dict[tuple[str, str], list[list[Item]]]:
    """Units for the adjudicator: contested subject-questions and the calibration sample.

    Each goes to an adjudicator independent of its producer and its sibling, at the largest
    context tier, asked the same way whether it was contested or sampled. A transcript is read
    only for an episode that has something due. ``bounded`` stops at ``ctx.stop`` and at
    ``item_budget`` items (the adjudicator's run cap times its packet size)."""
    units: dict[tuple[str, str], list[list[Item]]] = {}
    lane = ctx.adjudicator
    if lane is None:
        return units
    primary = ctx.anchor.primary_model

    def anchor_of(group: Sequence[Subject]) -> str:
        # The subject's own anchor (review/58 12.9); the primary when none is independent, so a
        # stored reading by the primary is still compared as before.
        return _anchor_of(ctx, group) or primary

    planned = 0
    for ep in episodes:
        if bounded:
            if ctx.stop is not None and ctx.stop():
                stats.counts["adjudication_plan_stopped"] += 1
                break
            if item_budget is not None and planned >= item_budget:
                stats.counts["adjudication_budget_reached"] += 1
                break
        texts: EpisodeTexts | None = None
        for spec in ctx.tasks:
            subjects = spec.subjects(ep)
            if not subjects:
                continue
            work = [
                (subject, due)
                for subject in subjects
                for due in due_questions(
                    subject,
                    spec,
                    anchor_model=anchor_of([subject]),
                    calibration_rate=ctx.calibration_sample_rate,
                    families=ctx.families,
                )
            ]
            group_anchor = anchor_of(subjects)
            group_due = choose_due(
                subjects,
                spec,
                anchor_model=group_anchor,
                calibration_rate=ctx.calibration_sample_rate,
                families=ctx.families,
            )
            if not work and group_due is None:
                continue
            if texts is None:
                try:
                    texts = ctx.texts_for(ep)
                except TextsUnavailable:
                    stats.counts["texts_unavailable"] += 1
                    stats.episodes_unavailable.add(_episode_uid(ep))
                    break
            meeting: dict[str, list[Item]] = {}
            for subject, due in work:
                model = subject_adjudicator(
                    subject,
                    due.question.id,
                    lane,
                    ctx.families,
                    anchor_model=anchor_of([subject]),
                )
                if model is None:
                    stats.counts["no_independent_adjudicator"] += 1
                    continue
                built = _largest_tier_evidence(spec, subject, texts)
                if built is None:
                    stats.counts["adjudication_unbuildable"] += 1
                    if texts.identity and not ctx.dry_run:
                        ledger.mark_unbuildable(
                            subject,
                            adjudication_unbuildable_key(due.question, model),
                            texts.identity,
                        )
                    continue
                tier, evidence = built
                key = (
                    subject.subject_id,
                    due.question.id,
                    model,
                    due.question.prompt_version,
                    tier,
                    evidence.digest,
                )
                if ledger.has_key(subject, key):
                    continue
                stats.episodes_with_work.add(subject.episode_uid)
                stats.counts[f"adjudication_{due.sample}"] += 1
                item = Item(due.question, tier, evidence, (subject,), due.sample)
                if spec.selection_policy == "top_k_per_group":
                    meeting.setdefault(model, []).append(item)
                else:
                    units.setdefault(("adjudicator", model), []).append([item])
                    planned += 1
            if group_due is not None:
                key_subject = subjects[0]
                model = adjudicator_for_group(
                    subjects,
                    sibling_model_of(
                        key_subject,
                        group_due.question.id,
                        anchor_model=group_anchor,
                        families=ctx.families,
                    ),
                    lane,
                    ctx.families,
                    anchor_model=group_anchor,
                )
                if model is None:
                    stats.counts["no_independent_adjudicator"] += 1
                else:
                    for order, reverse in (("", False), ("_r", True)):
                        options = choose_options(subjects, reverse=reverse)
                        evidence = _choose_evidence(spec, subjects, options)
                        key = (
                            key_subject.subject_id,
                            f"{group_due.question.id}{order}",
                            model,
                            group_due.question.prompt_version,
                            spec.first_tier,
                            evidence.digest,
                        )
                        if ledger.has_key(key_subject, key):
                            continue
                        stats.episodes_with_work.add(key_subject.episode_uid)
                        stats.counts[f"adjudication_{group_due.sample}"] += 1
                        meeting.setdefault(model, []).append(
                            Item(
                                group_due.question,
                                spec.first_tier,
                                evidence,
                                tuple(subjects),
                                group_due.sample,
                                options,
                                order,
                            )
                        )
            for model, items in meeting.items():
                units.setdefault(("adjudicator", model), []).append(items)
                planned += len(items)
    return units


def run(episodes: Sequence[Any], ctx: JudgingContext) -> JudgingStats:
    # The per-pass texts cache below wraps ctx.texts_for; restore it so a reused context retries
    # reads that failed in this pass.
    texts_for = ctx.texts_for
    texts_for_origin = ctx.texts_for_origin
    cache = TextCache()
    try:
        return _run(episodes, ctx, cache)
    finally:
        ctx.texts_for = texts_for
        ctx.texts_for_origin = texts_for_origin
        cache.close()


def _run(episodes: Sequence[Any], ctx: JudgingContext, texts_cache: TextCache) -> JudgingStats:
    stats = JudgingStats()
    # Evidence is rebuilt when planning and again when deciding completeness; read each episode's
    # transcript once per pass. A read that failed stays failed for the pass (no second attempt).
    failures: dict[int, TextsUnavailable] = {}
    texts_for = ctx.texts_for
    texts_for_origin = ctx.texts_for_origin
    cache_value_bytes = 0
    cache_entry_sizes: dict[int, int] = {}
    cache_observations: Counter = Counter()
    origin_refreshed: set[int] = set()
    origin_failed: dict[int, StorageReadUnavailable | TextsUnavailable] = {}
    submit_valid = ValidItems()

    def measure_memory() -> None:
        nonlocal cache_value_bytes
        cache_value_bytes = sum(cache_entry_sizes.get(key, 0) for key in texts_cache.memory)
        cache_observations["transcript_cache_entries"] = len(texts_cache.memory)
        cache_observations["transcript_cache_peak_entries"] = max(
            cache_observations["transcript_cache_peak_entries"], len(texts_cache.memory)
        )
        cache_observations["transcript_cache_estimated_bytes"] = cache_value_bytes
        cache_observations["transcript_cache_peak_estimated_bytes"] = max(
            cache_observations["transcript_cache_peak_estimated_bytes"],
            cache_value_bytes + sys.getsizeof(texts_cache.memory),
        )

    def remember_texts(ep: Any, value: EpisodeTexts | TextsUnavailable) -> None:
        measure_started = time.perf_counter()
        if isinstance(value, TextsUnavailable):
            failures[id(ep)] = value
        else:
            failures.pop(id(ep), None)
            texts_cache.put(id(ep), value)
            cache_entry_sizes[id(ep)] = _estimate_text_cache_value_bytes(value)
        measure_memory()
        cache_observations["transcript_cache_measure_ms"] += int(
            (time.perf_counter() - measure_started) * 1000
        )

    def cache_origin_texts(ep: Any) -> EpisodeTexts:
        """Refresh a stale CDN entry from origin and replace its run-local cached value."""
        if texts_for_origin is None:
            raise TextsUnavailable("origin transcript fallback is not configured")
        if id(ep) in origin_refreshed:
            cached = texts_cache.get(id(ep))
            if isinstance(cached, EpisodeTexts):
                measure_memory()
                return cached
        if id(ep) in origin_failed:
            raise origin_failed[id(ep)]
        try:
            value = texts_for_origin(ep)
        except (StorageReadUnavailable, TextsUnavailable) as exc:
            origin_failed[id(ep)] = exc
            raise
        remember_texts(ep, value)
        origin_refreshed.add(id(ep))
        cache_observations["transcript_cache_origin_fallbacks"] += 1
        return value

    def cached_texts(ep: Any) -> EpisodeTexts:
        if id(ep) in failures:
            raise failures[id(ep)]
        cached = texts_cache.get(id(ep))
        measure_memory()
        if cached is not None:
            cache_observations["transcript_cache_hits"] += 1
            return cached
        else:
            cache_observations["transcript_cache_misses"] += 1
            try:
                value = texts_for(ep)
            except TextsUnavailable as exc:
                value = exc
            remember_texts(ep, value)
        if isinstance(value, TextsUnavailable):
            raise value
        return value

    ctx.texts_for = cached_texts
    if texts_for_origin is not None:
        ctx.texts_for_origin = cache_origin_texts

    def finish() -> JudgingStats:
        if submit_valid.rows():
            ctx.record_valid(submit_valid)
        completed = _finish(ordered, ctx, stats)
        measure_memory()
        cache_observations["transcript_cache_spills"] = texts_cache.spills
        cache_observations["transcript_cache_rehydrates"] = texts_cache.rehydrates
        cache_observations["transcript_cache_spill_bytes"] = texts_cache.spill_bytes
        cache_observations["transcript_cache_estimated_bytes"] = cache_value_bytes
        stats.counts.update(cache_observations)
        return completed

    ordered = sorted(episodes, key=lambda ep: str(getattr(ep, "published", "") or ""), reverse=True)
    all_subjects = [s for ep in ordered for spec in ctx.tasks for s in spec.subjects(ep)]
    episodes_by_uid = {_episode_uid(ep): ep for ep in ordered}
    ctx.sibling_recipes.clear()
    ctx.sibling_assigned.clear()
    _collect(all_subjects, ctx, stats, episodes_by_uid)
    _import_audit(all_subjects, ctx, stats)
    _apply_backpressure(ctx, stats)
    units = plan(ordered, ctx, stats, _item_budget(ctx), bounded=True)
    adjudicator_left = ctx.run_caps.get(ADJUDICATOR_PURPOSE)
    follow_up = plan_adjudication(
        ordered,
        ctx,
        stats,
        None if adjudicator_left is None else max(0, adjudicator_left) * ADJUDICATOR_CEILING[1],
        bounded=True,
    )
    for judge, judge_units in follow_up.items():
        units.setdefault(judge, []).extend(judge_units)
    _add_probes(units, ctx, stats)
    primary_anchor = ctx.anchor.primary_model
    # A later anchor (review/58 12.9) packs first, so the primary's backlog cannot take the whole
    # anchor run cap ahead of it every pass, but takes only its own limit, and half the cap at most.
    anchor_cap = ctx.run_caps.get(ANCHOR_PURPOSE)
    later_anchor_left = max(0, ctx.later_anchor_packets)
    if anchor_cap is not None:
        later_anchor_left = min(later_anchor_left, max(1, anchor_cap // 2))
    shadow_left = {model: max(0, int(cap)) for model, cap in ctx.shadow_anchors.items()}
    shadow_blocked = {model: 0 for model in ctx.shadow_anchors}
    order = sorted(
        units.items(),
        key=lambda pair: (
            pair[0][0],
            pair[0][0] == "anchor" and pair[0][1] == primary_anchor,
            pair,
        ),
    )
    for (role, model), judge_units in order:
        purpose = PURPOSES[role]
        shadow = role == "anchor" and model in ctx.shadow_anchors
        later_anchor = role == "anchor" and model != primary_anchor and not shadow
        backend = _backend_for(role, model, ctx)
        judge_units = [[_capped(item, model) for item in unit] for unit in judge_units]
        if role == "sibling" and ctx.sibling_size_arms:
            worker = ctx.sibling_pack_ceilings.get(model)
            result = pack_arms(
                judge_units,
                backend,
                ctx.sibling_size_arms,
                purpose=purpose,
                role=role,
                judge_model=model,
                # A counted model's limit is in its own tokens: leave it as it is.
                token_cap=int(worker * PACK_CEILING_SAFETY)
                if worker and not backend.counting_model
                else None,
            )
        else:
            result = pack(judge_units, backend, purpose=purpose, role=role, judge_model=model)
        stats.counts["payload_too_large"] += result.payload_too_large
        for qid, size in result.oversize:
            record_oversize(
                lane=purpose,
                reason="item_over_packet_limit",
                uid=qid,
                input_tokens=size,
                limit=backend.max_total_tokens,
                judge_model=model,
            )
        if result.units_split:
            stats.counts["units_split"] += result.units_split
        for packet in result.packets:
            if packet.items and all(item.sample == "probe" for item in packet.items):
                # Probes ride with live work and must never spend a slot on their own.
                stats.counts["probes_deferred_solo"] += len(packet.items)
                continue
            if ctx.stop is not None and ctx.stop():
                stats.counts["stopped"] += 1
                return finish()
            if role == "sibling" and ctx.sibling_room.get(model, 1) <= 0:
                stats.counts[f"run_cap_outstanding:{purpose}"] += 1
                break
            if shadow:
                if shadow_left[model] <= 0:
                    stats.counts[f"run_cap_shadow:{model}"] += 1
                    break
                shadow_left[model] -= 1
            if later_anchor:
                if later_anchor_left <= 0:
                    stats.counts[f"run_cap_share:{model}"] += 1
                    break
                later_anchor_left -= 1
            if ctx.dry_run:
                # A rehearsal of one real pass: it spends the shared run caps (submitting nothing),
                # so its counts and its bounded planning match what a scheduled run would send.
                if not _take_run_slot(ctx, purpose):
                    stats.counts[f"run_cap:{purpose}"] += 1
                    break
                stats.counts[f"dry_run_packets:{role}"] += 1
                if role == "sibling" and model in ctx.sibling_room:
                    ctx.sibling_room[model] -= 1
                stats.counts["dry_run_items"] += len(packet.items)
                stats.counts["dry_run_estimated_tokens"] += sum(
                    item_size(backend, item) for item in packet.items
                )
                continue
            if not _take_run_slot(ctx, purpose):
                stats.counts[f"run_cap:{purpose}"] += 1
                break
            job = backend.build(packet)
            try:
                outcome = ctx.submit(packet, job)
            except LLMRetryBlockedError as exc:
                _return_run_slot(ctx, purpose)
                if (
                    role == "anchor"
                    and not shadow
                    and len(packet.items) == 1
                    and _content_refused(ctx, job.recipe_hash)
                ):
                    # Refused until its retries ran out, leaving no marker to collect.
                    for subject in packet.items[0].subjects:
                        ledger.mark_anchor_refused(subject, model)
                    stats.counts["anchor_refused"] += 1
                if len(packet.items) > 1 and _needs_split(ctx, job.recipe_hash):
                    # The packet failed without ever leaving a marker: cap its items so a later
                    # pass packs them smaller.
                    for item in packet.items:
                        for subject in item.subjects:
                            ledger.set_pack_cap(
                                subject, item.question.id, model, len(packet.items) // 2
                            )
                if shadow and shadow_blocked[model] < SHADOW_BLOCKED_SKIP_LIMIT:
                    # Nothing was sent, and this packet stays blocked on every later pass, so it
                    # must not hold the shadow sample's slot ahead of packets that can run.
                    shadow_blocked[model] += 1
                    shadow_left[model] += 1
                    stats.counts[f"shadow_blocked:{model}"] += 1
                    continue
                stats.counts["errored"] += 1
                stats.counts[f"errored:{type(exc).__name__}"] += 1
                stats.counts[f"errored_submit:{model}:{_submit_error_reason(exc)}"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 -- a failed submission writes no marker
                _return_run_slot(ctx, purpose)
                stats.counts["errored"] += 1
                stats.counts[f"errored:{type(exc).__name__}"] += 1
                stats.counts[f"errored_submit:{model}:{_submit_error_reason(exc)}"] += 1
                continue
            stats.counts[f"packets:{role}"] += 1
            if role == "sibling" and model in ctx.sibling_room:
                ctx.sibling_room[model] -= 1
            stats.counts["items_submitted"] += len(packet.items)
            probes_in_packet = sum(1 for item in packet.items if item.sample == "probe")
            if probes_in_packet:
                stats.counts[f"probes_submitted:{model}"] += probes_in_packet
            if isinstance(outcome, JobResult):
                rows = backend.parse(packet, outcome.output)
                _record(packet, rows, stats)
                answered = {
                    (s.subject_id, r.get("question_id"), r.get("context_tier")) for s, r in rows
                }
                for item in packet.items:
                    ok = any(
                        (s.subject_id, item.question_id, item.tier) in answered
                        for s in item.subjects
                    )
                    submit_valid.add(packet.recipe_hash, item.qid, 1 if ok else 0)
            elif isinstance(outcome, JobHandle):
                for item in packet.items:
                    for subject in item.subjects:
                        ledger.add_pending(subject, _marker(packet, item, subject))
            else:
                stats.counts["errored"] += 1
    return finish()


_REJECTION_REASON = re.compile(r"rejected job \S+: ([a-z0-9_]{1,64})$")
_JOB_REFERENCE = re.compile(r"\bjob \S+")


def _submit_error_reason(exc: BaseException) -> str:
    """A bounded, payload-free label for a failed submission.

    The Worker's rejection reason when the message carries one. Otherwise the dispatch client's own
    ``LLMBackendError`` text (fixed phrases; job ids removed) as a slug, so a client-side refusal
    such as an idempotency conflict is told apart from a Worker rejection. Other exception types
    report their class only, since their messages may quote content."""
    message = str(exc)
    match = _REJECTION_REASON.search(message)
    if match:
        return match.group(1)
    if type(exc).__name__ not in ("LLMBackendError", "LLMRetryBlockedError"):
        return type(exc).__name__
    slug = re.sub(r"[^a-z]+", "_", _JOB_REFERENCE.sub("", message).lower()).strip("_")
    return slug[:64] or type(exc).__name__


def _estimate_text_cache_value_bytes(value: EpisodeTexts | TextsUnavailable) -> int:
    """Conservatively estimate retained parsed transcript bytes, excluding shared definitions.

    This is a deep ``sys.getsizeof`` walk of each cache value, not process RSS. Parsed transcript
    trees are acyclic JSON-like lists and mappings; repeated references are counted repeatedly,
    making the estimate conservative without allocating a visited-object set.
    """
    stack: list[Any] = [value]
    total = 0
    while stack:
        current = stack.pop()
        total += sys.getsizeof(current)
        if isinstance(current, EpisodeTexts):
            total += sys.getsizeof(vars(current))
            stack.extend((current.segments, current.chapters, current.identity))
        elif isinstance(current, Mapping):
            for key, nested in current.items():
                stack.extend((key, nested))
        elif isinstance(current, Sequence) and not isinstance(current, (str, bytes, bytearray)):
            stack.extend(current)
        elif isinstance(current, (set, frozenset)):
            stack.extend(current)
        elif isinstance(current, BaseException):
            stack.extend(current.args)
    return total


def _finish(episodes, ctx: JudgingContext, stats: JudgingStats) -> JudgingStats:
    """An episode is complete when nothing is due and nothing is in flight for it.

    Only episodes this pass planned are considered: one the bounded plan never reached was not
    examined and stays dirty. Their texts are cached, so this re-plan reads no transcript."""
    episodes = [ep for ep in episodes if _episode_uid(ep) in stats.episodes_planned]
    due = plan(episodes, ctx, JudgingStats())
    for judge, judge_units in plan_adjudication(episodes, ctx, JudgingStats()).items():
        due.setdefault(judge, []).extend(judge_units)
    due_episodes = {
        subject.episode_uid
        for units in due.values()
        for unit in units
        for item in unit
        for subject in item.subjects
    }
    for ep in episodes:
        uid = _episode_uid(ep)
        subjects = [s for spec in ctx.tasks for s in spec.subjects(ep)]
        if not subjects or uid in due_episodes or uid in stats.episodes_unavailable:
            continue
        if any(ledger.pending(s) for s in subjects):
            continue
        stats.episodes_complete.add(uid)
    return stats


def episode_needs_judging(
    ep: Any,
    tasks: Sequence[TaskSpec],
    *,
    anchor: LaneConfig,
    sibling: LaneConfig,
    families: Mapping[str, str],
    all_tiers_sample_rate: float,
    adjudicator: LaneConfig | None = None,
    calibration_sample_rate: float = 0.0,
    stability_sample_rate: float = 0.0,
    audit_rows: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> bool:
    """Whether a pass would find work for this episode, from stored judgments alone.

    This is the judge stage's dirtiness check (``stages.stage_is_dirty``). It reads no transcript,
    so an unchanged, fully judged episode costs nothing on the two-hourly cadence: a judgment is
    "present" when a row exists for the (subject, question, judge model, prompt version, tier),
    whatever its evidence digest. An episode without a transcript is never dirty -- every tier
    but a tag's matched spans needs one.
    """
    if not getattr(ep, "transcript_key", None):
        return False
    identity = transcript_identity(ep)
    ctx = JudgingContext(
        tasks=tasks,
        anchor=anchor,
        sibling=sibling,
        families=families,
        texts_for=lambda _ep: EpisodeTexts(),
        look_up=lambda _recipe: None,
        submit=lambda _packet, _job: None,
        all_tiers_sample_rate=all_tiers_sample_rate,
    )
    store = getattr(ep, "judging", None)
    if isinstance(store, dict) and any(
        isinstance(entry, dict) and entry.get("pending")
        for subject_id, entry in (store.get("subjects") or {}).items()
        if is_probe_subject(subject_id)
    ):
        return True  # a probe answer is in flight; its episode collects it
    for spec in tasks:
        subjects = spec.subjects(ep)
        for subject in subjects:
            if ledger.pending(subject):
                return True
            existing = {ledger.key_of(row) for row in ledger.judgments(subject)}
            if any(
                ledger.key_of(r) not in existing
                for r in (audit_rows or {}).get(subject.subject_id, ())
            ):
                return True  # a finalized audit answer waits to be imported
            rows = ledger.judgments(subject)
            skipped = ledger.unbuildable(subject)
            present = {
                (
                    r.get("question_id"),
                    r.get("judge_model"),
                    r.get("prompt_version"),
                    r.get("context_tier"),
                )
                for r in rows
            }
            anchor_model = _anchor_of(ctx, [subject])
            used = _models_used(subject)
            judge_model = _pick_sibling(
                _sibling_pool(ctx, subject.producer_model, anchor_model, used), used, None
            )
            judges = ([("anchor", anchor_model)] if anchor_model else []) + (
                [("sibling", judge_model)] if judge_model else []
            )
            for role, model in judges:
                for tier, _sample in _due_tiers(subject, spec, role, ctx, model):
                    for question in spec.questions:
                        if question.kind == "choose":
                            continue
                        if (question.id, model, question.prompt_version, tier) in present:
                            continue
                        key = ledger.unbuildable_key(
                            question.id, model, question.prompt_version, tier
                        )
                        if skipped.get(key) == identity:
                            continue
                        return True
            if stability_sample_rate > 0 and in_sample(
                f"{subject.subject_id}:stability", stability_sample_rate
            ):
                for _role, model in judges:
                    for question in spec.questions:
                        if question.kind == "choose":
                            continue
                        base = (question.id, model, question.prompt_version, spec.first_tier)
                        again = (f"{question.id}{STABILITY_ORDER}", *base[1:])
                        if base in present and again not in present:
                            return True
        if adjudicator is not None and pending_adjudication(
            subjects,
            spec,
            anchor_model=anchor.primary_model,
            calibration_rate=calibration_sample_rate,
            adjudicator=adjudicator,
            families=families,
            identity=identity,
            anchor_of=lambda group: _anchor_of(ctx, group) or anchor.primary_model,
        ):
            return True
        choose = [q for q in spec.questions if q.kind == "choose"]
        if choose and len(subjects) >= 2:
            first = subjects[0]
            asked = {(r.get("question_id"), r.get("judge_model")) for r in ledger.judgments(first)}
            producers = [s.producer_model for s in subjects]
            meeting_anchor = _anchor_of(ctx, subjects)
            judges = [meeting_anchor] if meeting_anchor else []
            meeting_sibling = _pick_sibling(
                choose_sibling_candidates(
                    producers,
                    sibling,
                    families,
                    exclude_families=_anchor_exclusion(ctx, meeting_anchor),
                ),
                _models_used(first),
                None,
            )
            if meeting_sibling:
                judges.append(meeting_sibling)
            for model in judges:
                for order in ("", "_r"):
                    if (f"{choose[0].id}{order}", model) not in asked:
                        return True
    return False
