#!/usr/bin/env python3
"""Report queued v2 dispatch jobs that no route would take.

Such a job is neither failed nor marked stranded: it waits until a route, limit or policy changes.
The Worker scans every queued job (``/v2/stats?no_route=1``) and states why each route of the
job's models refuses it. Cloud batch jobs are left out, since the cron never dispatches them. The
workflow keeps one rolling issue and closes it when nothing is found. It never changes config.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests


def fetch_report(url: str, token: str) -> dict[str, Any]:
    response = requests.get(
        urljoin(url.rstrip("/") + "/", "v2/stats"),
        params={"no_route": "1"},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    response.raise_for_status()
    return response.json()


def build_report(data: Mapping[str, Any]) -> tuple[str, bool]:
    """The issue body and whether any job was found."""
    # A Worker that predates the report answers with ordinary stats: fail, do not report "none".
    groups = data["groups"]
    total = sum(group["jobs"] for group in groups)
    lines = [f"{total} of {data['queued_scanned']} queued jobs have no route that would take them."]
    for group in groups:
        age_hours = max(0, data["now"] - group["oldest_created_at"]) / 3_600_000
        lines += [
            "",
            f"### `{group['purpose']}`: {group['jobs']} jobs, oldest {age_hours:.1f} h",
            "",
            "Models: " + ", ".join(f"`{model}`" for model in group["models"]),
            "",
            "| Route | Reason |",
            "|---|---|",
            *[f"| `{route}` | `{reason}` |" for route, reason in group["reasons"].items()],
            "",
            "Sample jobs: " + ", ".join(f"`{job}`" for job in group["sample_job_ids"]),
        ]
        if not group["reasons"]:
            lines.append("None of these models has a configured route.")
    return "\n".join(lines) + "\n", total > 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, help="write report.md and has_findings here")
    args = parser.parse_args(argv)
    report, found = build_report(
        fetch_report(
            os.environ["LLM_DISPATCH_V2_URL"], os.environ["LLM_DISPATCH_V2_AUTH_TOKEN"]
        )
    )
    print(report)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "report.md").write_text(report, encoding="utf-8")
        (args.out / "has_findings").write_text("true" if found else "false", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
