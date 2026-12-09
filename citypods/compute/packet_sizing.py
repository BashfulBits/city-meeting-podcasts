"""Packet sizes for producers that can choose how much to put in one LLM call.

The Worker's packing preflight (``GET /v2/calibration?model=``) states, per route, the largest
chars/4 input it will admit and the route's daily request allowance. Daily calls are the scarce
unit, so packets are packed large, but not all to the largest route: that route's calls would run
out first and its jobs would wait while smaller routes sat idle. Packet sizes are instead mixed in
proportion to the calls available at each size. A packet sized for one route also fits every
larger one, and the Worker sends it to the smallest class that fits.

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
# (a different split is a different recipe, and would be submitted again).
LIMIT_GRID = 1.15
# Headroom under the Worker's limit: the producer's estimate and the packet wrapper are approximate.
PACK_SAFETY = 0.93


@dataclass(frozen=True)
class SizeTier:
    limit: int
    daily_requests: float


def _grid_floor(value: int) -> int:
    return int(LIMIT_GRID ** math.floor(math.log(value) / math.log(LIMIT_GRID)))


def size_tiers(routes: Iterable[Mapping[str, Any]]) -> tuple[SizeTier, ...]:
    """The packing tiers, smallest first, for the routes of a lane's models.

    ``routes`` are the preflight's route rows. A route stating no input limit is ignored; one
    stating no daily allowance counts as the largest allowance stated by any other.
    """
    rows: list[tuple[int, float | None]] = []
    seen: set[str] = set()
    for route in routes:
        limit = route.get("input_estimate_limit")
        route_id = str(route.get("route_id") or "")
        if route_id in seen or not isinstance(limit, (int, float)) or limit <= 1:
            continue
        seen.add(route_id)
        daily = route.get("daily_requests")
        rows.append((int(limit), float(daily) if isinstance(daily, (int, float)) else None))
    if not rows:
        return ()
    largest = max(limit for limit, _ in rows)
    default = max((daily for _, daily in rows if daily is not None), default=1.0)
    tiers: dict[int, float] = {}
    for limit, daily in rows:
        if limit < largest * MIN_TIER_SHARE:
            continue
        key = max(1, int(_grid_floor(limit) * PACK_SAFETY))
        tiers[key] = tiers.get(key, 0.0) + (default if daily is None else daily)
    return tuple(SizeTier(limit, daily) for limit, daily in sorted(tiers.items()) if daily > 0)


def pick_target(tiers: tuple[SizeTier, ...], seed: str) -> int | None:
    """The packing target for the packet identified by ``seed``: deterministic for a seed, and
    across seeds spread over the tiers in proportion to their daily requests."""
    total = sum(tier.daily_requests for tier in tiers)
    if total <= 0:
        return None
    point = int.from_bytes(hashlib.sha256(seed.encode()).digest()[:8], "big") / 2**64 * total
    for tier in tiers:
        point -= tier.daily_requests
        if point < 0:
            return tier.limit
    return tiers[-1].limit
