"""Official city-website council roster adapter.

Some cities publish their current Mayor and City Council roster only on an official
city web page, without a membership API.  This adapter reads a configured page URL
and recognizes the common official roster layouts:

* OpenCities (Granicus) cards. Five configured cities share this platform but not one layout:
  the card title is the person (Addison, Fort Worth, Arlington), the seat with the person beside
  it (Waco), or the seat with the person named in a sentence below it (San Antonio, whose mayor is
  only in the page's navigation).
* CivicPlus directory tables with ``Directory.aspx?EID=`` links, such as Gainesville.
* SharePoint council contact lists with ``Mayor:`` / ``District N:`` links, such as Dallas.

Rows are current-roster snapshots because these pages do not publish term dates.  Ingestion
dates the snapshot and ``query_members`` uses only the latest snapshot per source.
Consumers should merge them with dated sources (such as Legistar) where available.

A source may set ``expected_seats``. A page that yields any other number is an error, not a
roster: a redesign, a block page or a vacancy then reaches feed health instead of quietly
changing who is listed.
"""

from __future__ import annotations

import html
import re
from urllib.parse import urljoin, urlsplit

import requests

from citypods.http import DEFAULT_TIMEOUT, LIBRARY_USER_AGENT, USER_AGENT, make_session
from citypods.models import ChangeToken, Episode, MembershipRecord
from citypods.providers.base import ProviderError
from citypods.security import validate_source_url

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060]")
_ARTICLE_RE = re.compile(r"<article\b[^>]*>(.*?)</article>", re.IGNORECASE | re.DOTALL)
_HEADER_RE = re.compile(r"<header\b[^>]*>(.*?)</header>", re.IGNORECASE | re.DOTALL)
_OC_NAME_RE = re.compile(
    r"<h[1-6]\b[^>]*class=[\"'][^\"']*\blist-item-title\b[^\"']*[\"'][^>]*>(.*?)</h[1-6]>",
    re.IGNORECASE | re.DOTALL,
)
_HREF_RE = re.compile(r"<a\b[^>]*href=[\"']([^\"']+)[\"']", re.IGNORECASE | re.DOTALL)
_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_TD_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.IGNORECASE | re.DOTALL)
_DIRECTORY_LINK_RE = re.compile(
    r"<a\b[^>]*href=[\"']([^\"']*directory\.aspx\?eid=(\d+)[^\"']*)[\"'][^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_POSITION_RE = re.compile(
    r"\b(?:Ward|District|Mayor|Council(?:\s*Member|member)?|Place|Position)\b", re.IGNORECASE
)
_ANCHOR_RE = re.compile(
    r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL
)
_CONTACT_RE = re.compile(r"^(Mayor|District\s+\d+)\s*:\s*(.+)$", re.IGNORECASE)
# A card title that names a seat rather than a person: "Mayor", "District Five, Mayor Pro Tem".
_SEAT_LABEL_RE = re.compile(
    r"^(?:mayor(?:\s+pro[\s-]*tem(?:pore)?)?|(?:district|ward|place|position)\s+"
    r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen)"
    r"|at[\s-]large(?:\s+[\w ]+)?)(?:\s*,.*)?$",
    re.IGNORECASE,
)
_HONORIFIC_RE = re.compile(r"^(?:(?:mayor|council\s*member|dr\.?|hon\.?)\s+)+", re.IGNORECASE)
_PARAGRAPH_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
# The name ends at the sentence's full stop, not the one after an initial or an honorific.
_NAMED_IN_SENTENCE_RE = re.compile(
    r"council\s*member,\s+(.+?)(?<!\b[A-Z])(?<!\bDr)(?<!\bHon)\.(?:\s|$)", re.IGNORECASE
)


def _text(raw: str) -> str:
    value = _ZERO_WIDTH_RE.sub("", html.unescape(re.sub(r"<[^>]+>", " ", raw)))
    return re.sub(r"\s+", " ", value).strip()


def _add_record(
    records: list[MembershipRecord],
    seen: set[tuple],
    *,
    body: str,
    name: str,
    title: str,
    source_url: str,
    person_id: str | None = None,
) -> None:
    if not name:
        return
    marker = (body.casefold(), name.casefold(), title.casefold())
    if marker in seen:
        return
    seen.add(marker)
    records.append(
        MembershipRecord(
            body=body,
            full_name=name,
            title=title,
            person_id=person_id,
            member_type="Member",
            source_url=source_url,
            snapshot=True,
        )
    )


def _person(name: str) -> str:
    """``name`` without its honorific, or ``""`` when it is not a person's name."""
    name = _HONORIFIC_RE.sub("", name.strip(" -,\u00a0"))
    if _SEAT_LABEL_RE.match(name) or "@" in name or any(c.isdigit() for c in name):
        return ""
    return name


def _parse_opencities(text: str, page_url: str, body: str) -> list[MembershipRecord]:
    records: list[MembershipRecord] = []
    seen: set[tuple] = set()
    named_in_sentence = False
    for article in _ARTICLE_RE.findall(text):
        header = _HEADER_RE.search(article)
        block = header.group(1) if header else article
        name_match = _OC_NAME_RE.search(block)
        if name_match is None:
            continue
        heading = _text(name_match.group(1))
        if header is None:
            # Seat-titled card with the person named below it (San Antonio).
            if not _SEAT_LABEL_RE.match(heading):
                continue
            sentence = next(
                (
                    found
                    for paragraph in _PARAGRAPH_RE.findall(article)
                    if (found := _NAMED_IN_SENTENCE_RE.search(_text(paragraph)))
                ),
                None,
            )
            if sentence is None:
                continue
            name, title = _person(sentence.group(1)), heading
            named_in_sentence = True
        else:
            beside = re.sub(r"^\s*" + re.escape(heading) + r"\s*", "", _text(block), flags=re.I)
            beside = beside.strip(" -,\u00a0")
            if _SEAT_LABEL_RE.match(heading):
                name, title = _person(beside), heading
            else:
                name, title = _person(heading), beside
        href = _HREF_RE.search(block)
        source_url = urljoin(page_url, html.unescape(href.group(1))) if href else page_url
        _add_record(records, seen, body=body, name=name, title=title, source_url=source_url)
    if named_in_sentence:
        # Such a page has no card for the mayor; the navigation links the mayor's biography.
        for href, anchor_html in _ANCHOR_RE.findall(text):
            if not urlsplit(href).path.casefold().endswith("/mayor/biography"):
                continue
            name = _person(_text(anchor_html))
            if name and name.casefold() != "biography":
                _add_record(
                    records,
                    seen,
                    body=body,
                    name=name,
                    title="Mayor",
                    source_url=urljoin(page_url, html.unescape(href)),
                )
                break
    return records


def _parse_directory_table(text: str, page_url: str, body: str) -> list[MembershipRecord]:
    records: list[MembershipRecord] = []
    seen: set[tuple] = set()
    for row in _TR_RE.findall(text):
        links = _DIRECTORY_LINK_RE.findall(row)
        if not links:
            continue
        name = ""
        person_id = None
        source_url = page_url
        for href, member_id, link_text in links:
            candidate = _text(link_text)
            if candidate:
                name = candidate
                person_id = member_id
                source_url = urljoin(page_url, html.unescape(href))
                break
        if not name:
            continue
        cells = [_text(cell) for cell in _TD_RE.findall(row)]
        title = next(
            (
                cell
                for cell in cells
                if cell and cell.casefold() != name.casefold() and _POSITION_RE.search(cell)
            ),
            "",
        )
        _add_record(
            records,
            seen,
            body=body,
            name=name,
            title=title,
            source_url=source_url,
            person_id=person_id,
        )
    return records


def _parse_contact_list(text: str, page_url: str, body: str) -> list[MembershipRecord]:
    records: list[MembershipRecord] = []
    seen: set[tuple] = set()
    for href, anchor_html in _ANCHOR_RE.findall(text):
        href_lower = href.casefold()
        if "/citycouncil/" not in href_lower and "/citymayor/" not in href_lower:
            continue
        match = _CONTACT_RE.match(_text(anchor_html))
        if match is None:
            continue
        title = re.sub(r"\s+", " ", match.group(1)).strip()
        person = re.sub(r"\s*\([^)]*\)\s*$", "", match.group(2)).strip()
        _add_record(
            records,
            seen,
            body=body,
            name=person,
            title=title,
            source_url=urljoin(page_url, html.unescape(href)),
        )
    return records


def parse_council_page(
    content: bytes, page_url: str, *, body: str = "City Council"
) -> list[MembershipRecord]:
    """Parse an official city council page in one of the supported page layouts."""
    text = _ZERO_WIDTH_RE.sub("", content.decode("utf-8", errors="replace"))
    for parser in (_parse_opencities, _parse_directory_table, _parse_contact_list):
        rows = parser(text, page_url, body)
        if rows:
            return rows
    return []


class CityCouncilProvider:
    """Membership-only provider for official city website council roster pages."""

    name = "citycouncil"
    capabilities: frozenset[str] = frozenset({"membership"})

    def validate(self, source: dict) -> None:
        self.validate_membership_source(source)

    def validate_membership_source(self, source: dict) -> None:
        url = source.get("page_url")
        parts = urlsplit(url) if isinstance(url, str) else None
        if parts is None or parts.scheme != "https" or not parts.netloc:
            raise ValueError("citycouncil membership source requires an https 'page_url'")
        body = source.get("body")
        if body is not None and (not isinstance(body, str) or not body.strip()):
            raise ValueError("citycouncil 'body' must be a non-empty string")
        seats = source.get("expected_seats")
        if seats is not None and (type(seats) is not int or seats < 1):
            raise ValueError("citycouncil 'expected_seats' must be a positive integer")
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
        body = str(source.get("body") or "City Council").strip()
        with make_session() as session:
            response = self._get_page(session, url, USER_AGENT)
            # Some city sites reject the browser UA, while CivicPlus rejects the library UA
            # with a 404.  Retry the opposite UA before treating the page as unavailable.
            if response.status_code in {403, 404}:
                response = self._get_page(session, url, LIBRARY_USER_AGENT)
            if response.status_code != 200:
                raise ProviderError(
                    f"GET {url} returned {response.status_code}",
                    status_code=response.status_code,
                )
            page_url = getattr(response, "url", None) or url
            rows = parse_council_page(response.content, page_url, body=body)
            seats = source.get("expected_seats")
            if seats is not None and len(rows) != seats:
                raise ProviderError(f"{url}: read {len(rows)} members, expected {seats}")
            return rows

    @staticmethod
    def _get_page(session, url: str, user_agent: str):
        try:
            return session.get(
                url,
                headers={"User-Agent": user_agent},
                timeout=DEFAULT_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise ProviderError(f"GET {url} failed: {exc}") from exc
