"""Ballotpedia city council membership adapter (best-effort fallback).

Ballotpedia city pages publish a ``City council`` officeholder table for the largest
cities and a mayoral infobox.  The public HTML is readable with a browser User-Agent
(the shared guarded session supplies one).  Coverage is not universal: smaller cities
normally have only federal/state officials and no city council table, so this adapter
returns an empty list there rather than fabricating a roster.

The paid Ballotpedia API is not used.  Configure an explicit ``page_url`` per city so
we never rely on guessed titles or silent search.
"""

from __future__ import annotations

import html
import re
from datetime import date, datetime
from urllib.parse import urlsplit

import requests

from citypods.http import DEFAULT_TIMEOUT, make_session
from citypods.models import ChangeToken, Episode, MembershipRecord
from citypods.providers.base import ProviderError
from citypods.security import validate_source_url

_TABLE_RE = re.compile(r"<table\b[^>]*>(.*?)</table>", re.IGNORECASE | re.DOTALL)
_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_CELL_RE = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.IGNORECASE | re.DOTALL)
_SUP_RE = re.compile(r"<sup\b.*?</sup>", re.IGNORECASE | re.DOTALL)
_LINK_RE = re.compile(
    r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL
)
_MAYOR_RE = re.compile(
    r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(\s*Mayor of\s+[^<]+?)\s*</a>",
    re.IGNORECASE | re.DOTALL,
)
_ASSUMED_OFFICE_RE = re.compile(r"Assumed office:\s*</b>\s*([^<]+)", re.IGNORECASE)
_DISTRICT_TITLE_RE = re.compile(
    r"\b(District\s+[A-Za-z0-9-]+|Place\s+[A-Za-z0-9-]+|Ward\s+[A-Za-z0-9-]+|"
    r"At[- ]Large(?:\s+[A-Za-z0-9-]+)?|Position\s+[A-Za-z0-9-]+)\b",
    re.IGNORECASE,
)
_CITY_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)


def _text(raw: str) -> str:
    stripped = _SUP_RE.sub(" ", raw)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", stripped))).strip()


def _parse_date(raw: str) -> date | None:
    value = _text(raw).strip(".,;")
    if not value:
        return None
    if re.fullmatch(r"\d{4}", value):
        try:
            return date(int(value), 1, 1)
        except ValueError:
            return None
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _end_date(raw: str) -> date | None:
    parsed = _parse_date(raw)
    if parsed is None:
        return None
    if re.fullmatch(r"\d{4}", _text(raw).strip(".,;")):
        # A year-only term end means "during that year"; keep the member current through it.
        return date(parsed.year, 12, 31)
    return parsed


def _office_title(office: str) -> str:
    match = _DISTRICT_TITLE_RE.search(office)
    if match:
        return match.group(1).strip()
    return office.strip()


def _city_name(text: str) -> str:
    match = _H1_RE.search(text)
    heading = _text(match.group(1)) if match else ""
    if not heading:
        title = _CITY_TITLE_RE.search(text)
        heading = _text(title.group(1)) if title else ""
    return heading.split(",", 1)[0].strip()


def _profile_link(cell: str) -> str | None:
    match = _LINK_RE.search(cell)
    if match is None:
        return None
    url = html.unescape(match.group(1))
    return url if url.startswith(("https://", "http://")) else None


def parse_city_page(content: bytes, page_url: str) -> list[MembershipRecord]:
    """Parse city council rows and the mayor from a Ballotpedia city page."""
    text = content.decode("utf-8", errors="replace")
    records: list[MembershipRecord] = []
    seen: set[tuple] = set()
    for table in _TABLE_RE.findall(text):
        rows = _TR_RE.findall(table)
        if not rows:
            continue
        header_cells = [_text(cell).casefold() for cell in _CELL_RE.findall(rows[0])]
        if "office" not in header_cells or "name" not in header_cells:
            continue
        office_index = header_cells.index("office")
        name_index = header_cells.index("name")
        assumed_index = next(
            (i for i, value in enumerate(header_cells) if "assumed office" in value), None
        )
        ends_index = next((i for i, value in enumerate(header_cells) if "term ends" in value), None)
        for row in rows[1:]:
            cells = _CELL_RE.findall(row)
            if max(office_index, name_index) >= len(cells):
                continue
            office = _text(cells[office_index])
            if "city council" not in office.casefold():
                continue
            name = _text(cells[name_index])
            name = re.sub(r"\[\d+\]$", "", name).strip()
            if not name:
                continue
            title = _office_title(office)
            start = (
                _parse_date(_text(cells[assumed_index]))
                if assumed_index is not None and assumed_index < len(cells)
                else None
            )
            end = (
                _end_date(_text(cells[ends_index]))
                if ends_index is not None and ends_index < len(cells)
                else None
            )
            profile = _profile_link(cells[name_index])
            marker = ("City Council", name.casefold(), title.casefold())
            if marker in seen:
                continue
            seen.add(marker)
            records.append(
                MembershipRecord(
                    body="City Council",
                    full_name=name,
                    title=title,
                    start_date=start,
                    end_date=end,
                    member_type="Member",
                    source_url=profile or page_url,
                )
            )

    city = _city_name(text)
    for match in _MAYOR_RE.finditer(text):
        href, raw_anchor_text = match.groups()
        anchor_text = _text(raw_anchor_text)
        prefix = "mayor of "
        if not anchor_text.casefold().startswith(prefix):
            continue
        rest = anchor_text[len(prefix) :].strip()
        name = rest
        if city:
            city_pattern = re.compile(rf"^{re.escape(city)}\b\s*", re.IGNORECASE)
            if city_pattern.search(rest):
                name = city_pattern.sub("", rest, count=1).strip()
        if not name:
            continue
        tail = text[match.end() : match.end() + 600]
        date_match = _ASSUMED_OFFICE_RE.search(tail)
        start = _parse_date(date_match.group(1)) if date_match else None
        marker = ("City Council", name.casefold(), "mayor")
        if marker in seen:
            continue
        seen.add(marker)
        profile = html.unescape(href)
        records.append(
            MembershipRecord(
                body="City Council",
                full_name=name,
                title="Mayor",
                start_date=start,
                member_type="Member",
                source_url=profile if profile.startswith(("https://", "http://")) else page_url,
            )
        )
    return sorted(records, key=lambda row: (row.title.casefold(), row.full_name.casefold()))


class BallotpediaProvider:
    """Membership-only fallback for city council rosters published by Ballotpedia."""

    name = "ballotpedia"
    capabilities: frozenset[str] = frozenset({"membership"})

    def validate(self, source: dict) -> None:
        self.validate_membership_source(source)

    def validate_membership_source(self, source: dict) -> None:
        url = source.get("page_url")
        parts = urlsplit(url) if isinstance(url, str) else None
        host = (parts.hostname or "").lower() if parts else ""
        if (
            parts is None
            or parts.scheme != "https"
            or host != "ballotpedia.org"
            and not host.endswith(".ballotpedia.org")
        ):
            raise ValueError(
                "ballotpedia membership source requires an https ballotpedia.org 'page_url'"
            )
        validate_source_url(url, resolve=False)

    def detect_change(self, source: dict) -> ChangeToken | None:
        return None

    def fetch_episodes(self, source: dict) -> list[Episode]:
        return []

    def resolve_media_url(self, episode: Episode, source: dict) -> str:
        return episode.video_url

    def video_deeplink(self, ref: str, t_seconds: float) -> str | None:
        return None

    def fetch_membership(self, source: dict) -> list[MembershipRecord]:
        self.validate_membership_source(source)
        url = source["page_url"]
        with make_session() as session:
            try:
                response = session.get(url, timeout=DEFAULT_TIMEOUT)
            except requests.RequestException as exc:
                raise ProviderError(f"GET {url} failed: {exc}") from exc
            # Ballotpedia's firewall answers some networks (GitHub's runners) with an empty
            # 202 bot challenge. Only a 200 is the page; anything else is not an empty roster.
            if response.status_code != 200:
                challenge = response.headers.get("x-amzn-waf-action") == "challenge"
                raise ProviderError(
                    f"GET {url} returned {response.status_code}"
                    + (" (bot challenge)" if challenge else ""),
                    status_code=response.status_code,
                )
            page_url = getattr(response, "url", None) or url
            return parse_city_page(response.content, page_url)
