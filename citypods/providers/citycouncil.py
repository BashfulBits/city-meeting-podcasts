"""Official city-website council roster adapter.

Some cities publish their current Mayor and City Council roster only on an official
city web page, without a membership API.  This adapter reads a configured page URL
and recognizes the common official roster layouts:

* OpenCities (Granicus) elected-official cards, such as Addison.
* CivicPlus directory tables with ``Directory.aspx?EID=`` links, such as Gainesville.
* SharePoint council contact lists with ``Mayor:`` / ``District N:`` links, such as Dallas.

Rows are current-roster snapshots because these pages do not publish term dates.  Ingestion
dates the snapshot and ``query_members`` uses only the latest snapshot per source.
Consumers should merge them with dated sources (such as Legistar) where available.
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


def _parse_opencities(text: str, page_url: str, body: str) -> list[MembershipRecord]:
    records: list[MembershipRecord] = []
    seen: set[tuple] = set()
    for article in _ARTICLE_RE.findall(text):
        header = _HEADER_RE.search(article)
        if header is None:
            continue
        header_html = header.group(1)
        name_match = _OC_NAME_RE.search(header_html)
        if name_match is None:
            continue
        name = _text(name_match.group(1))
        if not name:
            continue
        header_text = _text(header_html)
        title = re.sub(r"^\s*" + re.escape(name) + r"\s*", "", header_text, flags=re.I)
        title = title.strip(" -,\u00a0")
        href = _HREF_RE.search(header_html)
        source_url = urljoin(page_url, html.unescape(href.group(1))) if href else page_url
        _add_record(
            records,
            seen,
            body=body,
            name=name,
            title=title,
            source_url=source_url,
        )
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
            if response.status_code >= 400:
                raise ProviderError(
                    f"GET {url} returned {response.status_code}",
                    status_code=response.status_code,
                )
            page_url = getattr(response, "url", None) or url
            return parse_council_page(response.content, page_url, body=body)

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
