#!/usr/bin/env python3
"""Write the on-demand media availability report (see ``citypods.availability_report``).

Read-only: pulls the record and calendar stores from the bucket and writes ``report.md``,
``summary.md`` (counts without the per-body tables) and ``meetings.csv`` under ``--out``.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from citypods.availability_report import build_city_report, render_csv, render_markdown
from citypods.config import load_city_configs, load_site_config
from citypods.records import (
    calendar_record_to_dict,
    load_calendar_records,
    load_records,
    records_path,
    source_key,
)
from citypods.state import resolve_state_dir
from citypods.statesync import pull_state
from citypods.storage import make_storage


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--city", default="", help="one city entity, e.g. austin-tx (default: all)")
    ap.add_argument("--out", default="availability-report")
    ap.add_argument("--site-config", default="config/site_config.yml")
    ap.add_argument("--config-dir", default="config")
    ap.add_argument("--state-dir", help="read this local state instead of pulling from the bucket")
    args = ap.parse_args(argv)

    site_config = load_site_config(args.site_config)
    sources: dict[str, set[str]] = {}
    for city in load_city_configs(args.config_dir, site_config.get("defaults", {})):
        sources.setdefault(city.city_entity or city.slug, set()).add(source_key(city))
    if args.city:
        if args.city not in sources:
            ap.error(f"unknown city {args.city!r}; choose from {', '.join(sorted(sources))}")
        sources = {args.city: sources[args.city]}

    if args.state_dir:
        state_dir = Path(args.state_dir)
    else:
        out = Path(args.out)
        state_dir = resolve_state_dir(site_config, out)
        # A failed download raises: a partial report would read as meetings that never existed.
        pull_state(
            make_storage(site_config, site_config.get("base_url", ""), out),
            state_dir,
            only_prefixes=tuple(f"sources/{key}/" for keys in sources.values() for key in keys),
        )

    now = datetime.now(UTC)
    reports = []
    for entity, keys in sorted(sources.items()):
        report = build_city_report(
            entity,
            [load_records(state_dir, key) for key in sorted(keys)],
            [
                {
                    uid: calendar_record_to_dict(row)
                    for uid, row in load_calendar_records(state_dir, key).items()
                }
                for key in sorted(keys)
            ],
            now=now,
        )
        report.missing_sources = sorted(k for k in keys if not records_path(state_dir, k).exists())
        reports.append(report)
    if not any(report.meetings for report in reports):
        print("no stored records found; not writing an empty report", file=sys.stderr)
        return 1

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.md").write_text(render_markdown(reports, now=now))
    (out / "summary.md").write_text(render_markdown(reports, now=now, by_body=False))
    (out / "meetings.csv").write_text(render_csv(reports))
    for report in reports:
        print(f"{report.city}: {dict(report.counts())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
