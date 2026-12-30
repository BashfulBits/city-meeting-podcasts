"""Greedy, deterministic packing of judge items into packets (review/53 PR3).

Units are packed whole when they fit: a tag item is its own unit; a moment meeting's items for one
judge are one unit. A unit too large for the judge is split rather than skipped (review/53 PR4 dry
run: every meeting with more than 7 candidates lost its sibling, more than 19 lost both judges):
its ``choose`` items stay together (each lists every option in its own text, so choosing never
needs the per-candidate items beside it) and each candidate's items stay together. Evidence is
never truncated and an item is never split; only an item too large on its own is skipped and
counted as ``payload-too-large`` (the existing blocked outcome).
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from citypods.judging.backends import Item, Packet, estimate_tokens


@dataclass(frozen=True)
class PackResult:
    packets: tuple[Packet, ...]
    payload_too_large: int
    units_split: int = 0
    # (qid, estimated tokens) of each item counted in payload_too_large
    oversize: tuple[tuple[str, int], ...] = ()


def item_size(backend: Any, item: Item) -> int:
    """The item's estimated tokens as the judge's request will carry it (the backend knows the
    wire format; a backend without ``item_tokens`` is sized by the item's text)."""
    sizer = getattr(backend, "item_tokens", None)
    return sizer(item) if sizer is not None else estimate_tokens(item.text())


def _fits(items: Sequence[Item], sizes: Sequence[int], backend: Any) -> bool:
    sizer = getattr(backend, "packet_input_estimate", None)
    total = sizer(items) if sizer is not None else sum(sizes)
    return (
        bool(items)
        and max(sizes) <= backend.max_question_tokens
        and total <= backend.max_total_tokens
        and len(items) <= min([backend.max_items, *(i.max_items for i in items if i.max_items)])
    )


def _split(unit: Sequence[Item]) -> list[list[Item]]:
    """The choose items as one part, then each candidate's items as one part, in unit order."""
    choose = [item for item in unit if item.question.kind == "choose"]
    parts: dict[str, list[Item]] = {}
    for item in unit:
        if item.question.kind != "choose":
            parts.setdefault(item.subjects[0].subject_id, []).append(item)
    return ([choose] if choose else []) + list(parts.values())


def pack(
    units: Sequence[Sequence[Item]],
    backend: Any,
    *,
    purpose: str,
    role: str,
    judge_model: str,
) -> PackResult:
    packets: list[Packet] = []
    current: list[Item] = []
    too_large = 0
    oversize: list[tuple[str, int]] = []
    split = 0

    def flush() -> None:
        nonlocal current
        if current:
            packets.append(Packet(purpose, role, judge_model, tuple(current)))
        current = []

    def place(items: Sequence[Item], sizes: Sequence[int]) -> None:
        if not _fits(
            [*current, *items], [*[item_size(backend, i) for i in current], *sizes], backend
        ):
            flush()
        current.extend(items)

    for unit in units:
        if not unit:
            continue
        sizes = [item_size(backend, item) for item in unit]
        if _fits(unit, sizes, backend):
            place(unit, sizes)
            continue
        if len(unit) > 1:
            split += 1
        # Too large whole: fall back to the unit's parts, then to single items; only an item that
        # cannot fit on its own is skipped.
        for part in _split(unit) if len(unit) > 1 else [list(unit)]:
            part_sizes = [item_size(backend, item) for item in part]
            if _fits(part, part_sizes, backend):
                place(part, part_sizes)
                continue
            for item, size in zip(part, part_sizes, strict=True):
                if _fits([item], [size], backend):
                    place([item], [size])
                elif (
                    getattr(backend, "allow_single_item_overflow", False)
                    and getattr(backend, "overflow_input_limit", None) is not None
                    and backend.packet_input_estimate([item]) <= backend.overflow_input_limit
                ):
                    # The packing target is Google's preference, not a same-model context cap.
                    # Preserve indivisible evidence for normal Worker admission to larger routes.
                    flush()
                    packets.append(Packet(purpose, role, judge_model, (item,)))
                else:
                    too_large += 1
                    oversize.append((item.qid, size))
    flush()
    return PackResult(tuple(packets), too_large, split, tuple(oversize))


def arm_of(unit: Sequence[Item], arms: Sequence[str], judge_model: str) -> str:
    """The size arm of one work unit: fixed by its episode and judge, so a unit that is planned
    again (a later pass, a retry) keeps it."""
    key = f"{judge_model}|{unit[0].subjects[0].episode_uid}"
    return arms[int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) % len(arms)]


def _sized(backend: Any, scale: float, token_cap: int | None) -> Any:
    """``backend`` with its item limit scaled. Only a larger arm may also grow its token limit, and
    only up to ``token_cap``; shrinking tokens would turn a large single item into an oversize
    one."""
    sized = copy.copy(backend)
    sized.max_items = max(1, round(backend.max_items * scale))
    if scale > 1 and token_cap:
        tokens = backend.max_total_tokens
        sized.max_total_tokens = max(tokens, min(int(tokens * scale), token_cap))
    return sized


def pack_arms(
    units: Sequence[Sequence[Item]],
    backend: Any,
    arms: Mapping[str, float],
    *,
    purpose: str,
    role: str,
    judge_model: str,
    token_cap: int | None = None,
) -> PackResult:
    """``pack`` with each unit in one of several sizes side by side (review/78 §11).

    Packets come back in the order their first item was planned, so a run cap takes the same work
    first whatever its arm.
    """
    names = sorted(arms)
    groups: dict[str, list[Sequence[Item]]] = {name: [] for name in names}
    order: dict[int, int] = {}
    for unit in units:
        if unit:
            groups[arm_of(unit, names, judge_model)].append(unit)
            for item in unit:
                order[id(item)] = len(order)
    results = []
    for name in names:
        result = pack(
            groups[name],
            _sized(backend, arms[name], token_cap),
            purpose=purpose,
            role=role,
            judge_model=judge_model,
        )
        results.append((name, result))
    packets = [replace(packet, rung=name) for name, result in results for packet in result.packets]
    packets.sort(key=lambda packet: min(order[id(item)] for item in packet.items))
    return PackResult(
        tuple(packets),
        sum(result.payload_too_large for _name, result in results),
        sum(result.units_split for _name, result in results),
        tuple(entry for _name, result in results for entry in result.oversize),
    )
