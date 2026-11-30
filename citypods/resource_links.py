"""Sourced resource links mentioned in meetings — Tier 0 building blocks (review/64, GH#2250).

PR 1 of the plan: pure functions only. Nothing here fetches, renders, is imported by a stage, or
touches ``ep.links`` / ``official_links``.

Invariants (review/64 §1, SECURITY.md "LLM output is untrusted"):

* The model never emits a URL. :class:`ResourceMention` forbids extra fields, so a URL-bearing
  reply fails schema validation. A URL exists only if a resolver in :data:`RESOURCE_RESOLVERS`
  produced it from a closed set (a statute pattern, the episode's own agenda attachments, or a
  configured municipal-code template).
* Every mention must be grounded: its quote must be found verbatim (whitespace/casefold
  normalized) in the supplied window via :func:`citypods.moments.transcript_region`.
* Candidate URLs are checked with :func:`citypods.security.validate_source_url` (https only,
  per-resolver host allowlist). The live fetch / 200 / soft-404 gate is PR 3 (``verify()``); until
  then a candidate is *unverified* and must not be rendered.
* Only ``statute_or_code`` and ``city_document`` categories can resolve in v1.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field

from .moments import transcript_region
from .security import SecurityError, validate_source_url

RESOURCES_CONTRACT = "resource-mentions"
RESOURCES_PIPELINE_VERSION = "tier0-v1"
RESOLVER_TABLE_VERSION = "resolvers-v1"

MAX_WINDOWS = 12
WINDOW_RADIUS = 3  # segments either side of a cue
MAX_ROWS = 8
AGENDA_MATCH_MIN = 0.85
AGENDA_AMBIGUITY_MARGIN = 0.05

RENDERABLE_CATEGORIES = frozenset({"statute_or_code", "city_document"})


# --------------------------------------------------------------------------- flag


def resource_links_enabled(site_config: Mapping[str, Any] | None) -> bool:
    """The default-off master flag (``resource_links.enabled``). Missing or malformed ⇒ off."""
    block = (site_config or {}).get("resource_links")
    if not isinstance(block, Mapping):
        return False
    return block.get("enabled") is True


def resource_links_rollout_families(site_config: Mapping[str, Any] | None) -> list[str]:
    block = (site_config or {}).get("resource_links")
    if not isinstance(block, Mapping):
        return []
    families = block.get("rollout_meeting_families") or []
    return [str(f) for f in families] if isinstance(families, list) else []


# --------------------------------------------------------------------------- contract


class ResourceMention(BaseModel):
    """One mention. No URL field exists; ``extra='forbid'`` rejects one if a model sends it."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=2, max_length=200)
    category: Literal[
        "statute_or_code", "city_document", "study_or_report", "news_article", "portal", "other"
    ]
    quote: str = Field(min_length=3, max_length=400)
    window_id: str = Field(min_length=1, max_length=64)
    identifier: str | None = Field(default=None, max_length=80)


class ResourceMentionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mentions: list[ResourceMention] = Field(default_factory=list, max_length=12)


@dataclass(frozen=True)
class Window:
    window_id: str
    segments: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class Candidate:
    """A resolver's output. ``verify_needle`` is what PR 3's content check must find in the body."""

    resolver: str
    label: str
    url: str
    allowed_hosts: tuple[str, ...]
    verify_needle: str | None = None
    content_kind: Literal["html", "pdf"] = "html"


@dataclass
class EpisodeContext:
    """Closed inputs a resolver may use. No resolver reads anything else."""

    # Provider agenda attachments: [{"name": ..., "url": ...}, ...].
    agenda_attachments: Sequence[Mapping[str, Any]] = ()
    # Hosts already allowed for this feed (provider document hosts).
    provider_hosts: Sequence[str] = ()
    # Config-only per-city municipal code: {"host": "...", "url_template": "https://.../{section}"}.
    municipal_code: Mapping[str, Any] | None = None


@dataclass
class LedgerRow:
    title: str
    category: str
    quote: str
    window_id: str
    identifier: str | None
    source: Literal["tier0", "tier1"]
    grounded: bool
    t_start: float | None = None
    t_end: float | None = None
    resolver: str | None = None
    candidate_url: str | None = None
    label: str | None = None
    verify_needle: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    reject_reason: str | None = None

    @property
    def admitted(self) -> bool:
        return self.reject_reason is None and self.candidate_url is not None


# --------------------------------------------------------------------------- normalisation


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


# --------------------------------------------------------------------------- §8 quote screen

_PRIVACY_PATTERNS = (
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),  # email
    re.compile(r"(?<!\w)@\w{2,}"),  # handle
    re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)"),  # phone
    re.compile(
        r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?[A-Za-z][\w.]*(?:\s+[A-Za-z][\w.]*){0,3}\s+"
        r"(?:street|st|avenue|ave|road|rd|drive|dr|lane|ln|boulevard|blvd|court|ct|way|"
        r"circle|cir|trail|trl|parkway|pkwy)\b\.?",
        re.IGNORECASE,
    ),  # street address
    re.compile(
        r"\b(?:facebook|twitter|instagram|tiktok|linkedin|youtube|nextdoor|reddit|x)\.com\b|"
        r"\bfb\.me\b|\bt\.co\b|\blinktr\.ee\b|\bbit\.ly\b",
        re.IGNORECASE,
    ),  # social domains
    re.compile(r"\b(?:https?://|www\.)\S+", re.IGNORECASE),  # any spoken/typed URL
)
_COMMENTER_ROLES = frozenset({"commenter", "public", "public_commenter", "member_of_public"})


def quote_fails_privacy_screen(text: str) -> bool:
    """True when ``text`` looks like an address, phone, email, handle or social/personal URL."""
    return any(p.search(text or "") for p in _PRIVACY_PATTERNS)


def segment_is_commenter(segment: Mapping[str, Any]) -> bool:
    role = str(segment.get("speaker_role") or segment.get("role") or "").casefold()
    return role in _COMMENTER_ROLES


# --------------------------------------------------------------------------- grounding


def ground_mention(
    mention: ResourceMention, windows: Mapping[str, Window]
) -> tuple[float, float] | None:
    """Return the served-time ``(start, end)`` of the quote, or ``None`` (⇒ drop, count it).

    Unknown ``window_id`` and quotes not found verbatim in that window's segments are both
    ungrounded. This is deterministic and shared by Tier 0 and any future Tier 1.
    """
    window = windows.get(mention.window_id)
    if window is None:
        return None
    return transcript_region(mention.quote, window.segments)


def sanitize_identifier(mention: ResourceMention) -> str | None:
    """Null an identifier that does not appear verbatim inside the quote."""
    if not mention.identifier:
        return None
    return mention.identifier if _norm(mention.identifier) in _norm(mention.quote) else None


# --------------------------------------------------------------------------- Tier 0 cues

_CODE_NAMES = {
    "local government": "LG",
    "transportation": "TN",
    "property": "PR",
    "government": "GV",
    "tax": "TX",
    "water": "WA",
    "utilities": "UT",
}
_CODE_PATTERN = "|".join(sorted((re.escape(n) for n in _CODE_NAMES), key=len, reverse=True))
_TX_STATUTE_RE = re.compile(
    rf"\b(?P<code>{_CODE_PATTERN})\s+code,?\s+(?:§§?|section|sec\.?)\s*"
    r"(?P<section>\d{1,3}[A-Za-z]?\.\d{1,4}[A-Za-z]?)\b",
    re.IGNORECASE,
)
_INSTRUMENT_RE = re.compile(
    r"\b(?P<kind>resolution|ordinance)\s+(?:no\.?\s*|number\s+)?"
    r"(?P<ident>\d{2,4}-\d{1,4}[A-Za-z]?)\b",
    re.IGNORECASE,
)
_MUNI_RE = re.compile(
    r"(?:\b(?:section|sec\.?)|§)\s*(?P<section>\d{1,3}[-.]\d{1,4}(?:[-.]\d{1,4})?)\s+of\s+the\s+"
    r"(?:city|town)\s+code\b|\bUDC\s*(?:§|section|sec\.?)\s*(?P<udc>\d{1,3}[-.]\d{1,4}(?:[-.]\d{1,4})?)",
    re.IGNORECASE,
)
_CUE_RES = (_TX_STATUTE_RE, _INSTRUMENT_RE, _MUNI_RE)

# Open Meetings Act closed-session authority, Gov't Code §551.071–.089 (review/64 §5 rule 1).
_DENY_GV_551 = re.compile(r"^551\.0(?:7[1-9]|8[0-9])[A-Za-z]?$")


def _is_denylisted(code_abbr: str, section: str) -> bool:
    return code_abbr == "GV" and bool(_DENY_GV_551.match(section))


def find_windows(segments: Sequence[Mapping[str, Any]]) -> list[Window]:
    """Candidate windows around regex cues: ±:data:`WINDOW_RADIUS` segments, merged, ≤12.

    Windows containing any commenter-labelled segment are dropped (review/64 §8.3 window fence).
    Cue strings are matched per segment and across adjacent-segment joins so a cite split over a
    caption break is still found.
    """
    rows = list(segments)
    hit_indexes: list[int] = []
    for i, row in enumerate(rows):
        text = str(row.get("text") or "")
        pair = text + " " + str(rows[i + 1].get("text") or "") if i + 1 < len(rows) else text
        if any(r.search(text) for r in _CUE_RES) or (
            pair is not text
            and any(m.start() < len(text) < m.end() for r in _CUE_RES for m in r.finditer(pair))
        ):
            hit_indexes.append(i)
    spans: list[list[int]] = []
    for i in hit_indexes:
        lo, hi = max(0, i - WINDOW_RADIUS), min(len(rows) - 1, i + WINDOW_RADIUS)
        if spans and lo <= spans[-1][1] + 1:
            spans[-1][1] = max(spans[-1][1], hi)
        else:
            spans.append([lo, hi])
    windows: list[Window] = []
    for lo, hi in spans:
        chunk = tuple(rows[lo : hi + 1])
        if any(segment_is_commenter(s) for s in chunk):
            continue
        windows.append(Window(window_id=f"w{lo}", segments=chunk))
        if len(windows) >= MAX_WINDOWS:
            break
    return windows


def _window_text(window: Window) -> str:
    return " ".join(re.sub(r"\s+", " ", str(s.get("text") or "")).strip() for s in window.segments)


def tier0_mentions(window: Window) -> list[ResourceMention]:
    """Deterministic mentions found by the cue regexes. Quotes are the exact matched text."""
    text = _window_text(window)
    out: list[ResourceMention] = []
    seen: set[str] = set()
    for m in _TX_STATUTE_RE.finditer(text):
        key = _norm(m.group(0))
        if key in seen:
            continue
        seen.add(key)
        out.append(
            ResourceMention(
                title=m.group(0)[:200],
                category="statute_or_code",
                quote=m.group(0),
                window_id=window.window_id,
                identifier=m.group("section"),
            )
        )
    for m in _INSTRUMENT_RE.finditer(text):
        key = _norm(m.group(0))
        if key in seen:
            continue
        seen.add(key)
        out.append(
            ResourceMention(
                title=m.group(0)[:200],
                category="city_document",
                quote=m.group(0),
                window_id=window.window_id,
                identifier=m.group("ident"),
            )
        )
    for m in _MUNI_RE.finditer(text):
        key = _norm(m.group(0))
        if key in seen:
            continue
        seen.add(key)
        out.append(
            ResourceMention(
                title=m.group(0)[:200],
                category="statute_or_code",
                quote=m.group(0),
                window_id=window.window_id,
                identifier=m.group("section") or m.group("udc"),
            )
        )
    return out[:12]


# --------------------------------------------------------------------------- resolvers

Resolver = Callable[[ResourceMention, EpisodeContext], Candidate | None]


def _resolve_tx_statute(mention: ResourceMention, ctx: EpisodeContext) -> Candidate | None:
    if mention.category != "statute_or_code":
        return None
    m = _TX_STATUTE_RE.search(mention.quote)
    if not m:
        return None
    abbr = _CODE_NAMES[_norm(m.group("code"))]
    section = m.group("section").upper()
    if _is_denylisted(abbr, section):
        return None
    chapter = section.split(".", 1)[0]
    name = {v: k for k, v in _CODE_NAMES.items()}[abbr].title()
    host = "statutes.capitol.texas.gov"
    return Candidate(
        resolver="tx_statute",
        label=f"Texas {name} Code § {section}",
        url=f"https://{host}/Docs/{abbr}/htm/{abbr}.{quote(chapter)}.htm",
        allowed_hosts=(host,),
        verify_needle=section,
    )


def _resolve_municipal_code(mention: ResourceMention, ctx: EpisodeContext) -> Candidate | None:
    cfg = ctx.municipal_code
    if mention.category != "statute_or_code" or not cfg:
        return None
    m = _MUNI_RE.search(mention.quote)
    if not m:
        return None
    section = m.group("section") or m.group("udc")
    host = str(cfg.get("host") or "").lower()
    template = str(cfg.get("url_template") or "")
    if not host or "{section}" not in template:
        return None
    url = template.replace("{section}", quote(section, safe=""))
    if (urlsplit(url).hostname or "").lower() != host:
        return None
    return Candidate(
        resolver="municipal_code",
        label=f"City code § {section}",
        url=url,
        allowed_hosts=(host,),
        verify_needle=section,
    )


def _tokens(value: str) -> set[str]:
    return {t for t in re.split(r"[^\w]+", _norm(value)) if t}


def _token_set_ratio(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    inter = " ".join(sorted(ta & tb))
    ra = (inter + " " + " ".join(sorted(ta - tb))).strip()
    rb = (inter + " " + " ".join(sorted(tb - ta))).strip()
    return max(
        difflib.SequenceMatcher(None, inter, ra).ratio() if inter else 0.0,
        difflib.SequenceMatcher(None, inter, rb).ratio() if inter else 0.0,
        difflib.SequenceMatcher(None, ra, rb).ratio(),
    )


def _ident_in(name: str, ident: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(_norm(ident))}(?![\w-])", _norm(name)) is not None


def _attachment_candidate(
    ctx: EpisodeContext, resolver: str, scored: list[tuple[float, Mapping[str, Any]]]
) -> Candidate | None:
    scored = sorted(scored, key=lambda p: p[0], reverse=True)
    if not scored:
        return None
    best_score, best = scored[0]
    if len(scored) > 1 and best_score - scored[1][0] < AGENDA_AMBIGUITY_MARGIN:
        return None  # ambiguity ⇒ no link
    url = str(best.get("url") or "")
    host = (urlsplit(url).hostname or "").lower()
    hosts = tuple(h.lower() for h in ctx.provider_hosts)
    if not url or not host or not hosts:
        return None
    try:
        validate_source_url(url, allowed_hosts=hosts, resolve=False)
    except SecurityError:
        return None
    name = str(best.get("name") or "").strip()
    return Candidate(
        resolver=resolver,
        label=name[:200],
        url=url,
        allowed_hosts=hosts,
        verify_needle=None,
        content_kind="pdf" if url.lower().split("?", 1)[0].endswith(".pdf") else "html",
    )


def _resolve_agenda_packet(mention: ResourceMention, ctx: EpisodeContext) -> Candidate | None:
    if mention.category != "city_document" or _INSTRUMENT_RE.search(mention.quote):
        return None  # numbered instruments go to their stricter resolver
    scored = []
    for att in ctx.agenda_attachments:
        name = str(att.get("name") or "")
        if mention.identifier and not _ident_in(name, mention.identifier):
            continue
        score = _token_set_ratio(mention.title, name)
        if score >= AGENDA_MATCH_MIN:
            scored.append((score, att))
    return _attachment_candidate(ctx, "agenda_packet", scored)


def _resolve_numbered_instrument(mention: ResourceMention, ctx: EpisodeContext) -> Candidate | None:
    if mention.category != "city_document":
        return None
    m = _INSTRUMENT_RE.search(mention.quote)
    if not m:
        return None
    kind, ident = m.group("kind").casefold(), m.group("ident")
    scored = [
        (1.0, att)
        for att in ctx.agenda_attachments
        if kind in _norm(str(att.get("name") or ""))
        and _ident_in(str(att.get("name") or ""), ident)
    ]
    return _attachment_candidate(ctx, "numbered_instrument", scored)


RESOURCE_RESOLVERS: dict[str, Resolver] = {
    "tx_statute": _resolve_tx_statute,
    "municipal_code": _resolve_municipal_code,
    "numbered_instrument": _resolve_numbered_instrument,
    "agenda_packet": _resolve_agenda_packet,
}


def resolve(mention: ResourceMention, ctx: EpisodeContext) -> Candidate | None:
    """First resolver in the closed table that yields a candidate whose URL passes the static gate.

    Network is never touched here (``resolve=False``); PR 3's ``verify()`` re-validates with DNS
    and on every redirect hop.
    """
    if mention.category not in RENDERABLE_CATEGORIES:
        return None
    for fn in RESOURCE_RESOLVERS.values():
        cand = fn(mention, ctx)
        if cand is None:
            continue
        try:
            validate_source_url(cand.url, allowed_hosts=cand.allowed_hosts, resolve=False)
        except SecurityError:
            continue
        return cand
    return None


# --------------------------------------------------------------------------- orchestration


def process_mentions(
    mentions: Iterable[ResourceMention],
    windows: Mapping[str, Window],
    ctx: EpisodeContext,
    *,
    source: Literal["tier0", "tier1"] = "tier0",
) -> tuple[list[LedgerRow], int]:
    """Ground → privacy screen → resolve each mention; returns ``(rows, ungrounded_dropped)``.

    Ungrounded mentions are dropped (counted, not ledgered). Every grounded mention gets a ledger
    row; ``row.admitted`` marks those with an unverified candidate URL.
    """
    rows: list[LedgerRow] = []
    dropped = 0
    for mention in mentions:
        region = ground_mention(mention, windows)
        if region is None:
            dropped += 1
            continue
        row = LedgerRow(
            title=mention.title,
            category=mention.category,
            quote=mention.quote,
            window_id=mention.window_id,
            identifier=sanitize_identifier(mention),
            source=source,
            grounded=True,
            t_start=region[0],
            t_end=region[1],
        )
        if quote_fails_privacy_screen(mention.quote) or quote_fails_privacy_screen(mention.title):
            row.reject_reason = "privacy_screen"
        elif mention.category not in RENDERABLE_CATEGORIES:
            row.reject_reason = "category_not_rendered"
        else:
            cand = resolve(mention.model_copy(update={"identifier": row.identifier}), ctx)
            if cand is None:
                row.reject_reason = "unresolved"
            else:
                row.resolver = cand.resolver
                row.candidate_url = cand.url
                row.label = cand.label
                row.verify_needle = cand.verify_needle
                row.allowed_hosts = cand.allowed_hosts
        rows.append(row)
    return rows, dropped


def tier0_candidates(
    segments: Sequence[Mapping[str, Any]], ctx: EpisodeContext
) -> tuple[list[LedgerRow], int]:
    """Whole Tier 0 pass over a transcript: windows → mentions → ground/screen/resolve.

    Admitted rows are de-duplicated by candidate URL+label, ordered by ``t_start``, capped at
    :data:`MAX_ROWS`; rejected rows stay in the returned ledger rows.
    """
    windows = find_windows(segments)
    by_id = {w.window_id: w for w in windows}
    all_rows: list[LedgerRow] = []
    dropped = 0
    for w in windows:
        rows, d = process_mentions(tier0_mentions(w), by_id, ctx)
        all_rows.extend(rows)
        dropped += d
    seen: set[tuple[str, str]] = set()
    out: list[LedgerRow] = []
    admitted = 0
    for row in sorted(all_rows, key=lambda r: r.t_start or 0.0):
        if row.admitted:
            key = (row.candidate_url or "", row.label or "")
            if key in seen:
                continue
            seen.add(key)
            if admitted >= MAX_ROWS:
                row.reject_reason = "row_cap"
            else:
                admitted += 1
        out.append(row)
    return out, dropped


__all__ = [
    "RESOURCES_CONTRACT",
    "RESOURCES_PIPELINE_VERSION",
    "RESOURCE_RESOLVERS",
    "Candidate",
    "EpisodeContext",
    "LedgerRow",
    "ResourceMention",
    "ResourceMentionResponse",
    "Window",
    "find_windows",
    "ground_mention",
    "process_mentions",
    "quote_fails_privacy_screen",
    "resolve",
    "resource_links_enabled",
    "tier0_candidates",
    "tier0_mentions",
]


def ledger_entry(row: LedgerRow) -> dict[str, Any]:
    """JSON-safe ledger row for the sidecar. Never contains a model-supplied URL."""
    return {
        "title": row.title,
        "category": row.category,
        "quote": row.quote,
        "window_id": row.window_id,
        "identifier": row.identifier,
        "source": row.source,
        "grounded": row.grounded,
        "t_start": row.t_start,
        "t_end": row.t_end,
        "resolver": row.resolver,
        "candidate_url": row.candidate_url,
        "label": row.label,
        "reject_reason": row.reject_reason,
    }


def recipe_hash(
    *, transcript_key: str | None, agenda_key: str | None, language: str | None = None
) -> str:
    """Resources recipe hash (review/64 §9). Disjoint from ``moments_llm_recipe_hash`` by design:
    pipeline + resolver-table versions and the transcript/agenda identity only."""
    import hashlib
    import json

    payload = [
        RESOURCES_PIPELINE_VERSION,
        RESOLVER_TABLE_VERSION,
        transcript_key or "",
        agenda_key or "",
        language or "",
    ]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()[:16]
