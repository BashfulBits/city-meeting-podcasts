# Offline R-budget + failed-job audit for review/65 section 13 (no live calls).
"""Compute per-meeting R budgets and summarize failed jobs from repo files only.

Target: double the largest rejected job (709,545 estimate tokens, WP8a HTTP 400),
then scale by largest applicable route window / doubled provider need.

Removal levels sweep several keep fractions per meeting (tuning) and fixed-max
targets (production mode: removal = 1 - max/full). Pooled caps report the max
over a model's pooled routes, per the maintainer decision (max of all pooled
v4.1 routes; OrcaRouter max vs BeatAPI max for v4.0).

Usage:
  python scripts/locator_r_budget.py --packet-index <packet-index.json>
  python scripts/locator_r_budget.py --audit-failures
  python scripts/locator_r_budget.py --pooled-cap deepseek/deepseek-v4.1-flash
  python scripts/locator_r_budget.py --packet-index <p> --levels 1.0,0.75,0.5
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LARGEST_REJECTED_ESTIMATE = 709_545
DOUBLED_TARGET_ESTIMATE = 2 * LARGEST_REJECTED_ESTIMATE
WORST_RATIO = 1.59  # MiniMax worst provider/estimate ratio, review/65 sec 13
ROUTE_WINDOW = 1_048_576  # MiniMax / Nemotron Ultra class provider tokens
R_RATIO = ROUTE_WINDOW / (DOUBLED_TARGET_ESTIMATE * WORST_RATIO)


def r_budget(estimate: int) -> int:
    return int(estimate * R_RATIO)


def pooled_estimate_cap(model_key: str) -> tuple[int, str]:
    """Max pooled-route budget in estimate tokens (max over the pool's routes)."""
    from citypods.chapter_locator import locator_max_output_tokens
    from citypods.compute.llm_policy import ROUTE_CANDIDATES, canonical_model

    output = locator_max_output_tokens(model_key)
    best, best_route = 0, ""
    for route in ROUTE_CANDIDATES.get(canonical_model(model_key), ()):
        room = route.input_context_limit - output
        if route.hard_input_ceiling is not None:
            room = min(room, route.hard_input_ceiling)
        ratio = route.input_token_ratio or 1.0
        cap = max(0, int(room / ratio))
        if cap > best:
            best, best_route = cap, route.route_id
    return best, best_route


def parse_levels(raw: str) -> list[float]:
    levels = [float(part) for part in raw.split(",") if part.strip()]
    if not levels or any(not 0.0 < level <= 1.0 for level in levels):
        raise ValueError("levels must be comma floats in (0, 1]")
    return levels


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--packet-index", type=Path)
    parser.add_argument("--audit-failures", action="store_true")
    parser.add_argument("--levels", default="1.0,0.75,0.5")
    parser.add_argument("--fixed-max", type=int, action="append", default=[])
    parser.add_argument("--pooled-cap", action="append", default=[])
    args = parser.parse_args(argv)

    print(f"doubled_target_estimate={DOUBLED_TARGET_ESTIMATE}")
    print(f"provider_need={int(DOUBLED_TARGET_ESTIMATE * WORST_RATIO)}")
    print(f"route_window={ROUTE_WINDOW} ratio={R_RATIO:.4f}")

    for model_key in args.pooled_cap:
        cap, route_id = pooled_estimate_cap(model_key)
        print(f"pooled_cap model={model_key} estimate={cap} via={route_id}")

    levels = parse_levels(args.levels)
    print(f"levels={levels} fixed_max={args.fixed_max or 'none'}")

    if args.packet_index:
        from citypods.chapter_locator_split import removal_for_fixed_max

        data = json.loads(args.packet_index.read_text())
        for packet in sorted(
            data.get("packets", []),
            key=lambda p: p.get("builder_input_token_estimate", 0),
            reverse=True,
        ):
            estimate = int(packet["builder_input_token_estimate"])
            kept = {level: int(estimate * level) for level in levels}
            removals = {
                max_tokens: round(removal_for_fixed_max(estimate, max_tokens), 4)
                for max_tokens in args.fixed_max
            }
            print(
                f"{packet['uid']} estimate={estimate} r_budget={r_budget(estimate)} "
                f"kept={kept} removal={removals or 'n/a'}"
            )

    if args.audit_failures:
        base = Path("evals/chapter-locator/results")
        candidate = base / ("2026-11-11-manual-review-v2-long-context-overflow-candidates.json")
        data = json.loads(candidate.read_text())
        print(f"attempt_outcomes={json.dumps(data.get('attempt_outcomes'))}")
        print(f"largest_admitted={json.dumps(data.get('largest_admitted_request'))}")
        print(f"token_ratio_range={json.dumps(data.get('provider_to_estimate_token_ratio_range'))}")
        split_eval = base / "2026-11-30-locator-split-eval/scores.json"
        if split_eval.exists():
            scores = json.loads(split_eval.read_text())
            print(f"split_eval_keys={sorted(scores.keys())[:10]}")
        else:
            print("split_eval scores.json not present")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
