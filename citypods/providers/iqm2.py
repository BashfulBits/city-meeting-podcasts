"""Accela IQM2 public portal membership adapter.

IQM2 portals render a ``/Citizens/Board`` page with one heading per board and a list of
``Board-Member`` rows below it.  The roster is plain server-rendered HTML, so a
membership-only provider needs no API key or browser automation.

Portal limitation: the board list has no term dates or active/inactive flag.  Rows are
recorded as undated current members; a portal that keeps former members listed will
include them.  Consumers should merge with dated sources (Legistar) where available.
"""

from __future__ import annotations

import html
import re
from urllib.parse import urljoin, urlsplit

import requests

from citypods.http import DEFAULT_TIMEOUT, make_session
from citypods.models import ChangeToken, Episode, MembershipRecord
from citypods.providers.base import ProviderError
from citypods.security import validate_source_url

_BOARD_HEADING_RE = re.compile(
    r"<h2\b[^>]*>.*?<a\b[^>]*class=[\"'][^\"']*department-link[^\"']*[\"'][^>]*"
    r"href=[\"']([^\"']*/Citizens/Board/[^\"']+)[\"'][^>]*>(.*?)</a>.*?</h2>",
    re.IGNORECASE | re.DOTALL,
)
_MEMBER_BLOCK_RE = re.compile(
    r"<div\b[^>]*class=[\"'][^\"']*committee-member[^\"']*[\"'][^>]*>(.*?)</div>",
    re.IGNORECASE | re.DOTALL,
)
_MEMBER_LINK_RE = re.compile(
    r"<a\b[^>]*href=[\"']([^\"']*/Citizens/Board-Member/(\d+)[^\"']*)[\"'][^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_TITLE_RE = re.compile(
    r"<p\b[^>]*class=[\"'][^\"']*member-name[^\"']*[\"'][^>]*>(.*?)</p>",
    re.IGNORECASE | re.DOTALL,
)


def _text(raw: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()


def parse_board_page(content: bytes, page_url: str) -> list[MembershipRecord]:
    """Parse every board and committee-member row from an IQM2 ``Board`` page."""
    text = content.decode("utf-8", errors="replace")
    headings = list(_BOARD_HEADING_RE.finditer(text))
    records: list[MembershipRecord] = []
    seen: set[tuple] = set()
    for index, heading in enumerate(headings):
        board = _text(heading.group(2)).rstrip(":").strip()
        if not board:
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        section = text[heading.end() : end]
        for block in _MEMBER_BLOCK_RE.findall(section):
            link = _MEMBER_LINK_RE.search(block)
            if link is None:
                continue
            href, member_id, name_html = link.groups()
            name = _text(name_html)
            if not name:
                continue
            title_match = _TITLE_RE.search(block)
            title = _text(title_match.group(1)) if title_match else ""
            source_url = urljoin(page_url, html.unescape(href))
            marker = (board.casefold(), member_id, name.casefold())
            if marker in seen:
                continue
            seen.add(marker)
            records.append(
                MembershipRecord(
                    body=board,
                    full_name=name,
                    title=title,
                    person_id=member_id,
                    member_type="Member",
                    source_url=source_url,
                )
            )
    return records


class IQM2Provider:
    """Membership-only provider for Accela IQM2 public portals."""

    name = "iqm2"
    capabilities: frozenset[str] = frozenset({"membership"})

    def validate(self, source: dict) -> None:
        self.validate_membership_source(source)

    def validate_membership_source(self, source: dict) -> None:
        url = source.get("boards_url")
        parts = urlsplit(url) if isinstance(url, str) else None
        if parts is None or parts.scheme != "https" or not parts.netloc:
            raise ValueError("iqm2 membership source requires an https 'boards_url'")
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
        url = source["boards_url"]
        with make_session() as session:
            try:
                response = session.get(url, timeout=DEFAULT_TIMEOUT)
            except requests.RequestException as exc:
                raise ProviderError(f"GET {url} failed: {exc}") from exc
            if response.status_code >= 400:
                raise ProviderError(
                    f"GET {url} returned {response.status_code}",
                    status_code=response.status_code,
                )
            page_url = getattr(response, "url", None) or url
            return parse_board_page(response.content, page_url)
