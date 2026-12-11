"""Packet-size tiers: mixed by daily calls, deterministic, and never packed to a tiny route."""

from collections import Counter

from citypods.compute.packet_sizing import pick_tier, size_tiers


def _route(route_id, limit, daily):
    return {"route_id": route_id, "input_estimate_limit": limit, "daily_requests": daily}


def test_tiers_drop_tiny_routes_and_pool_equal_sizes():
    tiers = size_tiers(
        [
            _route("huge", 900_000, 100),
            _route("snug-a", 400_000, 300),
            _route("snug-b", 400_000, 300),
            _route("tiny", 20_000, 5000),
            _route("unstated", None, 50),
        ]
    )
    assert [tier.daily_requests for tier in tiers] == [600, 100]
    assert tiers[0].limit < 400_000 < tiers[1].limit < 900_000


def test_a_retired_largest_route_lowers_the_packing_sizes():
    routes = [_route("huge", 900_000, 100), _route("snug", 400_000, 300)]
    assert size_tiers(routes[1:])[-1].limit < size_tiers(routes)[-1].limit


def test_targets_are_deterministic_and_follow_daily_calls():
    tiers = size_tiers([_route("huge", 900_000, 100), _route("snug", 400_000, 300)])
    assert pick_tier(tiers, "episode:0") == pick_tier(tiers, "episode:0")
    picked = Counter(pick_tier(tiers, f"episode:{i}").limit for i in range(4000))
    assert 0.70 < picked[tiers[0].limit] / 4000 < 0.80
    assert pick_tier((), "x") is None


def test_smallest_fit_prefers_the_smallest_fitting_tier():
    from citypods.compute.packet_sizing import smallest_fitting_tier

    tiers = size_tiers([_route("huge", 900_000, 100), _route("snug", 400_000, 300)])
    assert [tier.limit for tier in tiers] == sorted(tier.limit for tier in tiers)
    small = smallest_fitting_tier(tiers, 10_000)
    assert small is not None and small.limit == tiers[0].limit
    # Exact-boundary fit: an estimate equal to the smallest tier's limit stays there.
    assert smallest_fitting_tier(tiers, tiers[0].limit) is not None
    assert smallest_fitting_tier(tiers, tiers[0].limit).limit == tiers[0].limit
    # One over the smallest limit spills to the next tier.
    assert smallest_fitting_tier(tiers, tiers[0].limit + 1).limit == tiers[-1].limit
    assert smallest_fitting_tier(tiers, 500_000).limit == tiers[-1].limit
    assert smallest_fitting_tier(tiers, 2_000_000) is None
