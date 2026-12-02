#!/usr/bin/env python3
"""Write the chapter-title grounding monitor report (review/62 §14.20).

Reads the episode archive the `chapter-titles` run just pulled and updated, and writes
``report.md`` (the rolling issue body), ``summary.json`` and ``has_data`` ("true" once at least one
grounding rejection is recorded) into ``--out``. The workflow files or updates the issue; this
script has no GitHub side effects.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from citypods.chapter_title_grounding import build  # noqa: E402
from citypods.config import load_site_config  # noqa: E402
from citypods.state import resolve_state_dir  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/site_config.yml")
    parser.add_argument(
        "--output-dir", default="docs", help="the run's output dir (state is beside it)"
    )
    parser.add_argument("--state-dir", help="override the resolved local state directory")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    state_dir = (
        Path(args.state_dir)
        if args.state_dir
        else resolve_state_dir(load_site_config(args.config), Path(args.output_dir))
    )
    summary, body = build(state_dir)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.md").write_text(body, "utf-8")
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", "utf-8")
    (args.out / "has_data").write_text("true" if summary["rejections"] else "false", "utf-8")
    print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
