"""Generic per-body (committee/commission) handling shared across providers.

Each provider populates ``Episode.body`` with the meeting body it can infer. A city's
optional ``source.body`` and ``body_any`` filter a mixed feed by normalized substrings or globs;
``body_exact`` restricts complete normalized labels. These selectors produce per-body or family
subscriptions without changing provider records.
"""

from __future__ import annotations

import collections
import fnmatch
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TypeVar

from citypods.models import Episode

T = TypeVar("T")

# Granicus titles embed the body in free-form text that varies by city, e.g.:
#   "City Council on 2026-05-19 4:00 PM - May 19, 2026"   (Denton)
#   "Board of Adjustment - May 20, 2026"                  (Fort Worth)
#   "Planning and Zoning Commission - Regular Session - May 13, 2026"  (Arlington)
#   "City Council Worksession 5-26-26 - May 26, 2026"     (Pflugerville)
_ON_DATETIME = re.compile(r"\s+on\s+\d{4}-\d{2}-\d{2}.*$")  # Denton "<body> on <datetime> ..."
_DATE_SUFFIX = re.compile(r"\s*[-–]\s*[A-Za-z]+\.?\s+\d{1,2},\s*\d{4}\s*$")  # " - May 19, 2026"
_EMBEDDED_DATE = re.compile(r"\s+\d{1,2}[-/]\d{1,2}[-/]\d{2,4}\s*$")  # trailing " 5-26-26"


def granicus_body(title: str) -> str | None:
    t = _ON_DATETIME.sub("", title.strip())
    t = _DATE_SUFFIX.sub("", t)
    t = _EMBEDDED_DATE.sub("", t)
    t = t.strip(" -–")
    return t or None


_SUBTYPE = re.compile(r"\s*[-:]\s*[^-:]+$")  # trailing " - Regular Session" / ": Panel A"
# Non-semantic time/occurrence qualifiers stripped from the ENDS to merge variants of the
# same body (e.g. Evening/Afternoon, Special Called). Deliberately conservative: body-type
# words (council/commission/board/court/committee) and distinct meeting TYPES
# (worksession/briefing/agenda/retreat) are NOT here, so those stay separate feeds.
_QUALIFIERS = {
    "evening",
    "afternoon",
    "morning",
    "special",
    "regular",
    "joint",
    "called",
}


def canonical_body(body: str) -> str:
    """Normalize a body name (the display/feed name) so variants collapse to one feed.

    Strips a "<body> on <datetime> …" suffix (Granicus/Swagit titles that embed the
    meeting time), a trailing " - subtype"/": panel", then leading/trailing
    meeting-qualifier words (Evening/Afternoon/Worksession/Special/…), and title-cases
    ALL-CAPS names. E.g. "City Council on 2026-05-19 4:00 PM" -> "City Council";
    "ZONING COMMISSION" -> "Zoning Commission".
    """
    b = re.sub(r"\s+", " ", body).strip()
    b = _ON_DATETIME.sub("", b)  # drop "on <datetime> ..." (and any trailing parenthetical)
    b = _SUBTYPE.sub("", b).strip()
    tokens = b.split()
    while tokens and tokens[0].lower().strip(",") in _QUALIFIERS:
        tokens.pop(0)
    while tokens and tokens[-1].lower().strip(",") in _QUALIFIERS:
        tokens.pop()
    b = " ".join(tokens) or b
    return b.title() if b.isupper() else b  # fix ALL-CAPS Granicus titles


def body_key(body: str | None) -> str:
    """A normalized match key that merges spelling variants of the same body:
    lowercase, ``&``->``and``, drop punctuation, singularize words, collapse spaces.
    So "Historic & Cultural Landmarks Commission" and
    "Historic and Cultural Landmark Commission" share one key.

    A doubled label (see :func:`undoubled`) keys as the single name.
    """
    return " ".join(body_words(undoubled(body or "")))


def undoubled(label: str) -> str:
    """``label`` without the repeat Granicus's hidden duplicate link used to add.

    "City Council City Council" reads "City Council". A dated name had its date stripped from
    the second copy only, so "Town Hall - May 1, 2020 Town Hall" reads "Town Hall". Stored
    records and maintainer decisions still carry such labels. Single words are left alone.
    """
    words = label.split()
    for i in range(1, len(words)):
        head, tail = " ".join(words[:i]), " ".join(words[i:])
        if len(words) - i >= 2 and (head == tail or granicus_body(head) == tail):
            return tail
    return label


def body_words(body: str | None) -> list[str]:
    """The normalized words of ``body``, repeated names included."""
    s = (body or "").lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in s.split()]


@dataclass(frozen=True)
class ExactBodyLabel:
    """A complete normalized provider label, never a substring or glob."""

    label: str


BodySelector = str | ExactBodyLabel | Sequence[str | ExactBodyLabel] | None


@dataclass(frozen=True)
class BodyInclusion:
    """One exact provider row allowed outside a feed's normal body selectors."""

    provider_guid: str
    body: str


def source_body_filter(source: Mapping[str, object]) -> BodySelector:
    """Return the body selector configured for one feed source.

    ``body`` remains the primary selector for existing feeds. ``body_any`` adds explicit
    alternatives without broadening a substring filter to unrelated bodies that happen to share
    words such as ``City Council``. ``body_exact`` restricts complete normalized labels,
    including provider-duplicated copies, without claiming suffixed proceedings.
    """
    primary = source.get("body")
    additional = source.get("body_any")
    exact = source.get("body_exact")
    for key, values in (("body_any", additional), ("body_exact", exact)):
        if values is not None and (
            not isinstance(values, list)
            or not values
            or any(not isinstance(value, str) or not value.strip() for value in values)
        ):
            raise ValueError(f"source.{key} must be a non-empty list of non-empty strings")
    if exact and any(not body_key(value) or "*" in value or "?" in value for value in exact):
        raise ValueError("source.body_exact must contain complete normalized labels, not globs")
    if additional is None and exact is None:
        return primary if isinstance(primary, str) and primary.strip() else None
    selectors: list[str | ExactBodyLabel] = []
    if isinstance(primary, str) and primary.strip():
        selectors.append(primary)
    selectors.extend(additional or [])
    selectors.extend(ExactBodyLabel(value) for value in (exact or []))
    return tuple(selectors) or None


def source_body_inclusions(source: Mapping[str, object]) -> tuple[BodyInclusion, ...]:
    """Return exact provider rows configured as one-off feed inclusions.

    The expected body label is retained with the provider GUID so audits can recognize a later
    occurrence of the same out-of-band label and report whether it has a known one-off precedent.
    """
    raw = source.get("body_includes")
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("source.body_includes must be a list of mappings")
    inclusions: list[BodyInclusion] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ValueError(f"source.body_includes[{index}] must be a mapping")
        provider_guid = item.get("provider_guid")
        body = item.get("body")
        if not isinstance(provider_guid, str) or not provider_guid.strip():
            raise ValueError(
                f"source.body_includes[{index}].provider_guid must be a non-empty string"
            )
        if not isinstance(body, str) or not body.strip():
            raise ValueError(f"source.body_includes[{index}].body must be a non-empty string")
        provider_guid = provider_guid.strip()
        if provider_guid in seen:
            raise ValueError(
                f"source.body_includes contains duplicate provider_guid {provider_guid!r}"
            )
        seen.add(provider_guid)
        inclusions.append(BodyInclusion(provider_guid=provider_guid, body=body.strip()))
    return tuple(inclusions)


def _selectors(needle: BodySelector) -> tuple[str | ExactBodyLabel, ...]:
    if needle is None:
        return ()
    if isinstance(needle, str):
        return (needle,) if needle.strip() else ()
    if isinstance(needle, ExactBodyLabel):
        return (needle,)
    return tuple(
        value
        for value in needle
        if isinstance(value, ExactBodyLabel) or (isinstance(value, str) and value.strip())
    )


def matches(body: str | None, needle: BodySelector) -> bool:
    """True if any configured selector matches ``body``.

    Selectors remain normalized, case-insensitive substrings by default. A selector containing
    ``*`` or ``?`` is a normalized glob matched against the complete body label. This covers
    provider-generated families such as ``Purchasing Bids 7-16-2015`` without enumerating each
    dated label. ``ExactBodyLabel`` entries require a complete normalized label or duplicated copy.
    """
    body_key_value = body_key(body)
    for selector in _selectors(needle):
        if isinstance(selector, ExactBodyLabel):
            if matches_exact_body_label(body, selector.label):
                return True
            continue
        # Preserve glob metacharacters while applying the same punctuation/spacing normalization
        # as ordinary selectors. ``body_key`` deliberately removes punctuation, including ``*``.
        normalized = (
            body_key(selector.replace("*", " globstar ").replace("?", " globone "))
            .replace("globstar", "*")
            .replace("globone", "?")
        )
        if "*" in selector or "?" in selector:
            # "*Town Hall*" normalizes to "* town hall *"; padding lets it match a label that
            # starts or ends with the phrase.
            contains = normalized.startswith("* ") and normalized.endswith(" *")
            value = f" {body_key_value} " if contains else body_key_value
            if fnmatch.fnmatchcase(value, normalized):
                return True
        elif normalized in body_key_value:
            return True
    return False


def matches_exact_body_label(body: str | None, expected: str) -> bool:
    """True for an exact normalized label or a provider-duplicated copy of that label."""
    actual_words = body_key(body).split()
    expected_words = body_key(expected).split()
    if not actual_words or not expected_words or len(actual_words) % len(expected_words):
        return False
    repetitions = len(actual_words) // len(expected_words)
    return actual_words == expected_words * repetitions


def _included_guids(inclusions: Iterable[BodyInclusion]) -> set[str]:
    return {inclusion.provider_guid for inclusion in inclusions}


def _provider_guid(item: object) -> str | None:
    if isinstance(item, Mapping):
        for key in ("provider_guid", "video_guid", "guid"):
            value = item.get(key)
            if isinstance(value, str):
                return value
        return None
    for key in ("guid", "video_guid"):
        value = getattr(item, key, None)
        if isinstance(value, str):
            return value
    return None


def record_matches_body(
    record: Mapping[str, object],
    body: BodySelector,
    inclusions: Iterable[BodyInclusion] = (),
) -> bool:
    """Apply normal selectors or an exact provider-GUID inclusion to a persisted record."""
    inclusions = tuple(inclusions)
    if not _selectors(body) and not inclusions:
        return True
    return matches(record.get("body"), body) or _provider_guid(record) in _included_guids(
        inclusions
    )


def is_excluded(body: str | None, exclude: list[str]) -> bool:
    """True if ``body`` matches any denylist term (case-insensitive substring)."""
    return any(matches(body, term) for term in exclude)


def filter_by_body(
    episodes: list[Episode],
    body: BodySelector,
    inclusions: Iterable[BodyInclusion] = (),
) -> list[Episode]:
    included_guids = _included_guids(inclusions)
    if not _selectors(body) and not included_guids:
        return episodes
    return [e for e in episodes if matches(e.body, body) or _provider_guid(e) in included_guids]


def rank_by_body(
    items: Iterable[T],
    *,
    body_of: Callable[[T], str | None],
    published_of: Callable[[T], datetime | float | None],
) -> list[list[T]]:
    """Group ``items`` by canonical body and sort each group newest-first.

    Shared by every retention/scheduling boundary that ranks episodes or records within a
    body (materialize-set selection in ``stages.py``, priority buckets in ``ops/workqueue.py``,
    body-aware archive projection in ``records.py``) so they cannot independently drift on tie
    -breaking or the definition of "newest" for undated items. Undated items (``published_of``
    returns ``None``) sort last within their body, never before a dated item. ``published_of`` may
    return a ``datetime`` or a numeric timestamp — anything mutually orderable within one call.

    Returns one sorted list per body, in no particular inter-body order; callers that need a
    rank/bucket index just enumerate each group.
    """
    grouped: dict[str, list[T]] = collections.defaultdict(list)
    for item in items:
        grouped[body_key(canonical_body(body_of(item) or ""))].append(item)
    for group in grouped.values():
        group.sort(
            key=lambda item: (published_of(item) is not None, published_of(item)), reverse=True
        )
    return list(grouped.values())
