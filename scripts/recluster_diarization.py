#!/usr/bin/env python3
"""Re-cut a stored diarization at a new threshold with no audio or models (review/73 §5).

    python scripts/recluster_diarization.py ENGINE.json SIDECAR.npz --threshold 0.9 -o OUT.json
    python scripts/recluster_diarization.py ENGINE.json SIDECAR.npz --threshold 0.7 \\
        --clusters 3,5 -o OUT.json

Reads a private engine artifact and its sidecar, re-cuts the stored clustering tree and re-assembles
the turns (exactly what a fresh diarization at that threshold would produce), carries each unchanged
turn's voiceprint over, and flags every turn whose span changed with ``needs_embedding`` (the only
step that still needs audio and a model).  Writes a NEW engine artifact; it never modifies the
inputs and never uploads anything.  Prints a one-screen diff so an operator can judge the change.

Nothing in the pipeline consumes the output until a person promotes it (review/73 §5.3).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from citypods.diarize_cpu import cluster_summary  # noqa: E402
from citypods.diarize_engine import build_engine_artifact, parse_engine_artifact  # noqa: E402
from citypods.diarize_sidecar import DiarizeSidecar, carry_embeddings, recut  # noqa: E402


def _summary(turns: list[dict]) -> str:
    dur: dict[str, float] = {}
    for t in turns:
        dur[t["cluster"]] = dur.get(t["cluster"], 0.0) + t["end"] - t["start"]
    return ", ".join(f"{c}:{s / 60:.1f}m" for c, s in sorted(dur.items(), key=lambda kv: -kv[1]))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("engine", type=Path, help="private engine artifact JSON")
    ap.add_argument("sidecar", type=Path, help="its sidecar (.sidecar.npz)")
    ap.add_argument("--threshold", type=float, required=True, help="new clustering threshold")
    ap.add_argument(
        "--clusters", default="", help="comma-separated cluster ids to re-cut (default: all)"
    )
    ap.add_argument("--operator", default="", help="who ran this (recorded in the provenance)")
    ap.add_argument("-o", "--out", type=Path, required=True)
    args = ap.parse_args(argv)

    art = parse_engine_artifact(args.engine.read_bytes())
    sidecar = DiarizeSidecar.from_bytes(args.sidecar.read_bytes())
    only = {c.strip() for c in args.clusters.split(",") if c.strip()} or None
    result = recut(sidecar, args.threshold, only_clusters=only)
    missing = carry_embeddings(result.turns, art.turns)

    recipe = json.loads(json.dumps(art.recipe))
    recipe["clustering"] = {**recipe.get("clustering", {}), "threshold": args.threshold}
    recipe["recut"] = {
        "parent_threshold": sidecar.threshold,
        "threshold": args.threshold,
        "clusters": sorted(only) if only else "all",
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "operator": args.operator,
    }
    out = build_engine_artifact(
        result.turns, recipe=recipe, sidecar_key=art.sidecar_key, clusters=result.clusters
    )
    args.out.write_text(json.dumps(out, separators=(",", ":")))
    print(
        f"threshold {sidecar.threshold} -> {args.threshold}"
        f"{' (clusters ' + ','.join(sorted(only)) + ' only)' if only else ''}"
    )
    print(
        f"  before: {len(cluster_summary(art.turns))} clusters, {len(art.turns)} turns: "
        f"{_summary(art.turns)}"
    )
    print(
        f"  after : {len(result.clusters)} clusters, {len(result.turns)} turns: "
        f"{_summary(result.turns)}"
    )
    print(f"  turns needing a new voiceprint (audio + model): {missing} of {len(result.turns)}")
    print(f"  wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
