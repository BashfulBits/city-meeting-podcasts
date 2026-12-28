#!/usr/bin/env python3
"""Run the feed-health checks on feeds a pull request adds, before it merges (review/74).

A new city or feed used to reach ``main`` without ever being audited, so the first daily audit
filed what onboarding missed: feeds for bodies that stopped meeting, and provider labels that no
feed claims and nobody recorded as excluded.

This blocks on:

* ``stale`` or ``drift`` on a new feed: declare its ``lifecycle`` or fix its selector;
* ``unexpected-body`` on a source that only new feeds use: claim each label with a feed, or record
  the exclusion in ``config/remedy_dispositions.yml``;
* ``unfetchable-media``: a few recordings of each new feed, spread from oldest to newest, are
  resolved and probed. A feed blocks when two are not there (404/410 or an error page), or all of
  the ones it could tell about. Otherwise they are warnings.

It reads the live provider listing and no stored records. It files no issue and writes nothing. A
provider it cannot reach is reported and does not block.

Usage: ``check_new_feeds.py config/cities/x.yml config/feeds/x-council.yml ...``
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from citypods.audit import Finding, audit_all, shared_listing
from citypods.bodies import filter_by_body, source_body_filter, source_body_inclusions
from citypods.config import load_city_configs, load_site_config
from citypods.http import make_session, probe_source_media
from citypods.models import City, Episode
from citypods.providers import get_provider
from citypods.providers.base import MediaUnavailable, ProviderError
from citypods.records import source_key
from citypods.security import redact_subprocess_text

_FEED_CHECKS = frozenset({"stale", "drift"})
_SAMPLES_PER_FEED = 5
# Keeps a city with dozens of feeds inside the job's time limit.
_MAX_PROBES = 200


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


def spread_sample(episodes: list[Episode], size: int = _SAMPLES_PER_FEED) -> list[Episode]:
    """Up to ``size`` episodes spaced evenly by date, always the oldest and the newest.

    Publishers lose or move recordings by era (a platform migration), which the newest few miss.
    """
    ordered = sorted(episodes, key=lambda e: e.published)
    if len(ordered) <= size:
        return ordered
    return [ordered[round(i * (len(ordered) - 1) / (size - 1))] for i in range(size)]


def probe_feed_media(
    city: City,
    provider,
    episodes: list[Episode],
    probe: Callable[[str], str],
    seen: dict[tuple[str, str], str],
) -> list[Finding]:
    """Resolve and probe a sample of ``city``'s recordings.

    ``seen`` caches answers by source and guid: publishers number their own recordings, so two
    cities can use one guid for different media.
    """
    selected = filter_by_body(
        episodes, source_body_filter(city.source), source_body_inclusions(city.source)
    )
    gone: list[str] = []
    answers: list[str] = []
    for episode in spread_sample(selected):
        key = (source_key(city), episode.guid)
        answer = seen.get(key)
        if answer is None and len(seen) >= _MAX_PROBES:
            answer = "unknown"
        if answer is None:
            try:
                answer = probe(provider.resolve_media_url(episode, city.source))
            except MediaUnavailable as exc:
                # ``deferred`` is a multi-part meeting the pipeline plans separately.
                answer = "gone" if exc.code == "dead" else "skip"
            except (ProviderError, ValueError):
                answer = "unknown"
            seen[key] = answer
        answers.append(answer)
        if answer == "gone":
            page = episode.links.get("canonical_video") or episode.video_url
            gone.append(f"{episode.published:%Y-%m-%d} {redact_subprocess_text(page)}")
    findings: list[Finding] = []
    known = sum(answer in ("ok", "gone") for answer in answers)
    if gone:
        blocking = len(gone) >= 2 or len(gone) == known
        findings.append(
            Finding(
                city.slug,
                "unfetchable-media",
                "error" if blocking else "warn",
                f"{len(gone)} of {len(answers)} sampled recordings are not there: "
                + "; ".join(gone),
            )
        )
    unknown = answers.count("unknown")
    if unknown:
        findings.append(
            Finding(
                city.slug,
                "unfetchable-media",
                "warn",
                f"{unknown} of {len(answers)} sampled recordings could not be checked "
                "(refused or unreachable from here, or past the run's probe limit)",
            )
        )
    return findings


def check_media(cities: list[City], feeds: set[str]) -> list[Finding]:
    """:func:`probe_feed_media` for every new feed that polls its provider."""
    session = make_session()
    seen: dict[tuple[str, str], str] = {}
    listings: dict = {}
    findings: list[Finding] = []
    for city in cities:
        if city.slug not in feeds or not city.lifecycle.polls_provider():
            continue
        provider = shared_listing(get_provider(city.provider), city.provider, listings)
        try:
            episodes = provider.fetch_episodes(city.source)
        except ProviderError as exc:
            # A second request for the listing, so ``audit_all`` may not have seen it fail.
            message = f"recordings not checked: {redact_subprocess_text(str(exc))}"
            findings.append(Finding(city.slug, "unfetchable-media", "warn", message))
            continue
        findings.extend(
            probe_feed_media(
                city,
                provider,
                episodes,
                lambda url: probe_source_media(url, session=session),
                seen,
            )
        )
    return findings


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
    media = check_media(scope, feeds)
    blocking += [f for f in media if f.severity == "error"]
    for f in media:
        if f.severity != "error":
            print(f"::warning::{f.slug} [{f.check}] {f.message}")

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
        "config/remedy_dispositions.yml.\n"
        "unfetchable-media: open the linked pages. Find the publisher's other copy or fix the "
        "provider's resolver before onboarding; a recording the publisher really removed is fine "
        "to merge past."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
