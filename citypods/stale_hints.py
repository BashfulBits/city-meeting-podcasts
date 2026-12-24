"""Stale-feed hints: connect a feed that stopped getting episodes to the provider rows that
probably replaced it (GH#2982 follow-up).

A provider renaming a body ("... Affairs Committee" -> "... Affairs") makes every new meeting miss
the feed's body filter. The feed then looks merely *stale* ("131d old, maybe a recess") while the
renamed rows sit unmatched. This module links the two using only data the audit already holds
(the provider fetch, the record archive and the feed configs), so it adds no network calls:

* :func:`staleness_metrics` -- the stale arithmetic shared with ``audit.check_staleness``, which
  also reports feeds *approaching* the stale threshold.
* :func:`collect_stale_hints` -- unmatched provider rows, published after a stale/approaching feed's
  newest episode, whose label resembles that feed. Rows have the same shape as
  ``audit.collect_unexpected_bodies`` plus a ``stale_hint`` entry, so they flow into the
  ``unexpected-body`` finding and the remedy evidence bundle unchanged.

The match is a coarse screen. It never edits config; it is evidence for a human and for the
remedy classifier, which still validates every proposal locally.
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any

from citypods.bodies import (
    body_key,
    filter_by_body,
    matches,
    record_matches_body,
    source_body_filter,
    source_body_inclusions,
)
from citypods.models import City, Episode

# A feed is "approaching" stale once its newest episode is this fraction of the way to the stale
# threshold, early enough for a rename to be caught before the stale issue opens.
APPROACH_RATIO = 0.6
MAX_HINT_FEEDS = 3
# A feed that has gone quiet for a long time before gets longer before it is called stale: this
# much more than its longest recent gap, up to the cap (review/74).
LONG_GAP_MARGIN = 1.25
LONG_GAP_CAP_DAYS = 180.0
LONG_GAP_LOOKBACK_DAYS = 3 * 365

GENERIC_BODY_TOKENS = frozenset(
    {
        "and", "of", "the", "on", "for", "no", "number", "special", "called", "regular",
        "session", "sessions", "meeting", "meetings", "board", "boards", "director",
        "directors", "committee", "committees", "commission", "commissions", "district",
        "districts", "zone", "zones", "reinvestment", "tax", "increment", "financing", "tif",
        "city", "county",
    }
)  # fmt: skip


def meaningful_body_tokens(value: str) -> set[str]:
    return {t for t in body_key(value).split() if t and t not in GENERIC_BODY_TOKENS}


def staleness_metrics(
    episodes: list[Episode],
    now: datetime,
    *,
    archive_newest: datetime | None = None,
    factor: float = 5.0,
    min_samples: int = 4,
    floor_days: float = 45.0,
) -> dict[str, Any] | None:
    """Age, cadence and stale threshold for a feed's episodes, or None when there is no cadence."""
    if len(episodes) < min_samples:
        return None
    dates = sorted((e.published for e in episodes), reverse=True)
    gaps = [(dates[i] - dates[i + 1]).total_seconds() for i in range(len(dates) - 1)]
    median = statistics.median(gaps)
    if median <= 0:
        return None
    longest = max(
        gap
        for later, gap in zip(dates, gaps, strict=False)
        if (dates[0] - later).days <= LONG_GAP_LOOKBACK_DAYS
    )
    newest = max(archive_newest, dates[0]) if archive_newest else dates[0]
    age = (now - newest).total_seconds()
    threshold = max(
        factor * median,
        floor_days * 86400,
        min(LONG_GAP_MARGIN * longest, LONG_GAP_CAP_DAYS * 86400),
    )
    return {
        "newest": newest,
        "age_days": age / 86400,
        "cadence_days": median / 86400,
        "threshold_days": threshold / 86400,
        "stale": age > threshold,
        "ratio": age / threshold,
    }


def _selector_strings(source: Mapping[str, object]) -> list[str]:
    out: list[str] = []
    for key in ("body", "body_any", "body_exact"):
        value = source.get(key)
        items = [value] if isinstance(value, str) else (value if isinstance(value, list) else [])
        out.extend(re.sub(r"[*?]", " ", v) for v in items if isinstance(v, str) and v.strip())
    return out


def _feed_token_sets(city: City) -> list[set[str]]:
    texts = _selector_strings(city.source)
    texts.append(city.podcast_title or "")
    texts.append(city.slug.replace("-", " "))
    return [t for t in (meaningful_body_tokens(x) for x in texts) if t]


def _resemblance(label: str, token_sets: Iterable[set[str]]) -> list[str]:
    """Best shared-token list between ``label`` and any of the feed's identifying texts, or []."""
    observed = meaningful_body_tokens(label)
    best: list[str] = []
    for tokens in token_sets:
        shared = sorted(observed & tokens)
        if len(shared) >= min(2, len(tokens)) and len(shared) / len(tokens) >= 0.5:
            if len(shared) > len(best):
                best = shared
    return best


def collect_stale_hints(
    episodes: list[Episode],
    records: Mapping[str, dict],
    *,
    related_cities: Iterable[City],
    now: datetime,
    exclude_target: Callable[[City], bool] | None = None,
) -> dict[str, dict[str, Any]]:
    """Unmatched provider rows that resemble a stale or soon-to-be-stale feed on this source.

    Archive-known labels are deliberately *not* suppressed here: a renamed body whose rows were
    archived (so ``unexpected-body`` auto-resolved) is still unmatched by every feed.
    """
    cities = list(related_cities)
    specs = []
    for city in cities:
        body = source_body_filter(city.source)
        inclusions = source_body_inclusions(city.source)
        if body is not None or inclusions:
            specs.append((body, inclusions))
    if not specs:
        return {}

    unmatched = [
        e
        for e in episodes
        if e.body
        and not any(
            matches(e.body, body) or any(e.guid == inc.provider_guid for inc in incs)
            for body, incs in specs
        )
    ]
    if not unmatched:
        return {}

    rows: dict[str, dict[str, Any]] = {}
    for city in cities:
        body = source_body_filter(city.source)
        inclusions = source_body_inclusions(city.source)
        if body is None and not inclusions:
            continue
        if not city.lifecycle.checks_staleness(now.date()):
            continue
        if exclude_target is not None and exclude_target(city):
            continue
        matched = sorted(filter_by_body(episodes, body, inclusions), key=lambda e: e.published)
        matched = matched[::-1][: city.max_episodes]
        archive_dates: list[datetime] = []
        for rec in records.values():
            if not record_matches_body(rec, body, inclusions):
                continue
            try:
                archive_dates.append(datetime.fromisoformat(str(rec.get("published"))))
            except ValueError:
                continue
        metrics = staleness_metrics(
            matched, now, archive_newest=max(archive_dates) if archive_dates else None
        )
        if metrics is None or metrics["ratio"] < APPROACH_RATIO:
            continue
        token_sets = _feed_token_sets(city)
        newest = metrics["newest"]
        for e in unmatched:
            if e.published <= newest:
                continue
            overlap = _resemblance(e.body, token_sets)
            if not overlap:
                continue
            row = rows.setdefault(
                body_key(e.body),
                {"body": e.body, "one_offs": [], "episodes": [], "stale_hint": {"feeds": []}},
            )
            if all(known.guid != e.guid for known in row["episodes"]):
                row["episodes"].append(e)
            feeds = row["stale_hint"]["feeds"]
            if len(feeds) < MAX_HINT_FEEDS and all(f["slug"] != city.slug for f in feeds):
                feeds.append(
                    {
                        "slug": city.slug,
                        "status": "stale" if metrics["stale"] else "approaching-stale",
                        "newest_matched": newest.date().isoformat(),
                        "age_days": round(metrics["age_days"]),
                        "cadence_days": round(metrics["cadence_days"]),
                        "threshold_days": round(metrics["threshold_days"]),
                        "shared_tokens": overlap,
                    }
                )
    return rows


def describe_hint(hint: Mapping[str, Any]) -> str:
    """One-line human text for an ``unexpected-body`` finding."""
    parts = [
        f"possible renamed body of {f['status']} feed `{f['slug']}` "
        f"(newest matched {f['newest_matched']}, {f['age_days']}d old vs ~{f['cadence_days']}d "
        "cadence)"
        for f in hint.get("feeds", [])
    ]
    return "; ".join(parts)


def stale_feed_notes(rows: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """Per-feed note appended to that feed's ``stale`` finding."""
    labels: dict[str, list[tuple[str, int, str]]] = {}
    for row in rows.values():
        eps: list[Episode] = row["episodes"]
        latest = max(e.published for e in eps).date().isoformat()
        for f in row["stale_hint"]["feeds"]:
            labels.setdefault(f["slug"], []).append((row["body"], len(eps), latest))
    notes = {}
    for slug, items in labels.items():
        shown = "; ".join(f"{b!r} ({n} row(s), latest {d})" for b, n, d in items[:3])
        notes[slug] = (
            f" The provider is publishing rows that no feed's body filter matches and that "
            f"resemble this feed: {shown}. This may be a renamed body rather than a recess -- "
            "check `source.body_any` (see the unexpected-body issue)."
        )
    return notes
