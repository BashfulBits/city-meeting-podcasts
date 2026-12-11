"""Packet sizes for producers that can choose how much to put in one LLM call.

The Worker's packing preflight (``GET /v2/calibration?model=``) states, per route, the largest
input it will admit (``token_limit`` in the model's own tokens for a counted tier, else
``input_estimate_limit`` in chars/4) and the route's daily request allowance. Daily calls are
the scarce unit, so packets are packed large, but not all to the largest route: that route's
calls would run out first and its jobs would wait while smaller routes sat idle.

Two packing disciplines share these tiers. Proportional mixing (``pick_tier``) spreads packets
over tiers by daily calls. Fit-smallest (``smallest_fitting_tier``) sizes each packet to the
smallest tier that fits it, so short meetings keep small packets on small routes and only large
packets spend large-route capacity. Fit-smallest targets each tier at its tested max input and
output limits and never packs down to backup-only capacity: backups stay fallback-only.

Routes whose limit is far below the largest are not packed down to: a tiny packet spends a whole
call on little work. They still serve whatever small jobs arrive.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# A route whose limit is under this share of the largest is not a packing target.
MIN_TIER_SHARE = 1 / 3
# Limits are floored to a geometric grid so a small calibration drift does not re-split a packet
# (a different split is a different recipe, and would be submitted again). No further headroom is
# taken: the Worker's limit is already at its p95 packing ratio, above the ratio it admits at.
LIMIT_GRID = 1.05


@dataclass(frozen=True)
class SizeTier:
    limit: int
    daily_requests: float
    # Set when ``limit`` is in a model's own tokens rather than chars/4: the model to count with,
    # and any learned cap on the chars/4 estimate that still applies.
    model: str | None = None
    raw_cap: int | None = None


def _grid_floor(value: int) -> int:
    return int(LIMIT_GRID ** math.floor(math.log(value) / math.log(LIMIT_GRID)))


def size_tiers(
    routes: Iterable[Mapping[str, Any]], *, counted: bool = False
) -> tuple[SizeTier, ...]:
    """The packing tiers, smallest first, for the routes of a lane's models.

    ``routes`` are the preflight's route rows. A route stating no input limit is ignored; one
    stating no daily allowance counts as the largest allowance stated by any other. With
    ``counted``, limits are each route's ``token_limit`` and tiers are kept per model.
    """
    field = "token_limit" if counted else "input_estimate_limit"
    rows: list[tuple[int, float | None, str | None, int | None]] = []
    seen: set[str] = set()
    for route in routes:
        limit = route.get(field)
        route_id = str(route.get("route_id") or "")
        if route_id in seen or not isinstance(limit, (int, float)) or limit <= 1:
            continue
        seen.add(route_id)
        daily = route.get("daily_requests")
        model = str(route.get("model") or "") if counted else ""
        if counted and not model:
            continue
        cap = route.get("raw_estimate_cap") if counted else None
        rows.append(
            (
                int(limit),
                float(daily) if isinstance(daily, (int, float)) else None,
                model or None,
                int(cap) if isinstance(cap, (int, float)) and cap > 0 else None,
            )
        )
    if not rows:
        return ()
    largest = max(row[0] for row in rows)
    default = max((row[1] for row in rows if row[1] is not None), default=1.0)
    tiers: dict[tuple[int, str | None, int | None], float] = {}
    for limit, daily, model, cap in rows:
        if limit < largest * MIN_TIER_SHARE:
            continue
        key = (max(1, _grid_floor(limit)), model, cap)
        tiers[key] = tiers.get(key, 0.0) + (default if daily is None else daily)
    return tuple(
        SizeTier(limit, daily, model, cap)
        for (limit, model, cap), daily in sorted(
            tiers.items(), key=lambda item: (item[0][0], item[0][1] or "", item[0][2] or 0)
        )
        if daily > 0
    )


def pick_tier(tiers: tuple[SizeTier, ...], seed: str) -> SizeTier | None:
    """The packing target for the packet identified by ``seed``: deterministic for a seed, and
    across seeds spread over the tiers in proportion to their daily requests."""
    total = sum(tier.daily_requests for tier in tiers)
    if total <= 0:
        return None
    point = int.from_bytes(hashlib.sha256(seed.encode()).digest()[:8], "big") / 2**64 * total
    for tier in tiers:
        point -= tier.daily_requests
        if point < 0:
            return tier
    return tiers[-1]


def smallest_fitting_tier(
    tiers: tuple[SizeTier, ...],
    estimate: int,
    *,
    counted: int | None = None,
) -> SizeTier | None:
    """The smallest tier that fits a packet, or ``None`` when none fits.

    ``estimate`` is the packet's chars/4 size including its output contract. For a counted tier
    (``tier.model`` set), ``counted`` is the packet's tokenizer count for that model and the
    tier fits only when the counted size is within ``tier.limit`` and the raw estimate is
    within ``tier.raw_cap`` when one is stated. Raw tiers fit on the estimate alone. Tiers are
    already smallest-first, so the first fit is the smallest fit: short meetings keep small
    packets instead of spending large-route capacity.
    """
    for tier in tiers:
        if tier.model is None:
            if estimate <= tier.limit:
                return tier
            continue
        if counted is None:
            continue
        if counted > tier.limit:
            continue
        if tier.raw_cap is not None and estimate > tier.raw_cap:
            continue
        return tier
    return None
