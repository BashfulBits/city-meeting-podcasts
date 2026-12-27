#!/usr/bin/env python3
"""Run the feed-health checks on feeds a pull request adds, before it merges (review/74).

A new city or feed used to reach ``main`` without ever being audited, so the first daily audit
filed what onboarding missed: feeds for bodies that stopped meeting, and provider labels that no
feed claims and nobody recorded as excluded.

This blocks on:

* ``stale`` or ``drift`` on a new feed: declare its ``lifecycle`` or fix its selector;
* ``unexpected-body`` on a source that only new feeds use: claim each label with a feed, or record
  the exclusion in ``config/remedy_dispositions.yml``.

It reads the live provider listing and no stored records. It files no issue and writes nothing. A
provider it cannot reach is reported and does not block.

Usage: ``check_new_feeds.py config/cities/x.yml config/feeds/x-council.yml ...``
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path, PurePosixPath

from citypods.audit import Finding, audit_all
from citypods.config import load_city_configs, load_site_config
from citypods.models import City
from citypods.records import source_key

_FEED_CHECKS = frozenset({"stale", "drift"})


def added_slugs(paths: list[str]) -> tuple[set[str], set[str]]:
    """Split added config paths into (feed slugs, city entity slugs)."""
    feeds: set[str] = set()
    entities: set[str] = set()
    for raw in paths:
        path = PurePosixPath(raw)
        if path.suffix != ".yml" or path.name.startswith("_"):
            continue
        if str(path.parent) == "config/feeds":
            feeds.add(path.stem)
        elif str(path.parent) == "config/cities":
            entities.add(path.stem)
    return feeds, entities


def cities_in_scope(cities: list[City], feeds: set[str], entities: set[str]) -> list[City]:
    """Every feed of an affected city: body coverage needs a source's sibling selectors."""
    affected = entities | {c.city_entity for c in cities if c.slug in feeds and c.city_entity}
    return [c for c in cities if c.slug in feeds or c.city_entity in affected]


def split_findings(
    findings: list[Finding], scope: list[City], new_feeds: set[str]
) -> tuple[list[Finding], list[Finding]]:
    """Return (blocking, inconclusive) findings for the new feeds."""
    by_source: dict[str, set[str]] = {}
    for city in scope:
        by_source.setdefault(source_key(city), set()).add(city.slug)
    new_sources = [slugs for slugs in by_source.values() if slugs <= new_feeds]
    new_source_slugs = set().union(*new_sources) if new_sources else set()
    blocking = [
        f
        for f in findings
        if (f.check in _FEED_CHECKS and f.slug in new_feeds)
        or (f.check == "unexpected-body" and f.slug in new_source_slugs)
    ]
    inconclusive = [f for f in findings if f.check == "unreachable" and f.slug in new_feeds]
    return blocking, inconclusive


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("added", nargs="*", help="config files this change adds")
    ap.add_argument("--site-config", default="config/site_config.yml")
    ap.add_argument("--config-dir", default="config")
    args = ap.parse_args(argv)

    feeds, entities = added_slugs(args.added)
    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    feeds |= {c.slug for c in cities if c.city_entity in entities}
    scope = cities_in_scope(cities, feeds, entities)
    if not feeds or not scope:
        print("No new feeds to check.")
        return 0

    # An empty output directory keeps any local record store out: a new feed has no history.
    with tempfile.TemporaryDirectory() as tmp:
        findings = audit_all(scope, site_config=site_config, output_dir=Path(tmp) / "docs")
    blocking, inconclusive = split_findings(findings, scope, feeds)

    for f in inconclusive:
        print(f"::warning::{f.slug}: provider unreachable, not checked: {f.message}")
    for f in blocking:
        print(f"::error::{f.slug} [{f.check}] {f.message}")
    print(f"Checked {len(feeds)} new feed(s): {len(blocking)} blocking finding(s).")
    if not blocking:
        return 0
    print(
        "\nstale: set the feed's `lifecycle` (paused, dormant or retired) with a reason.\n"
        "drift: the selector or source returns nothing; fix it.\n"
        "unexpected-body: add the label to a feed, or record a decision or rule in "
        "config/remedy_dispositions.yml."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
