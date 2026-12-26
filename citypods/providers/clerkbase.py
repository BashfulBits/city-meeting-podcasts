"""ClerkBase / OnBoardGOV provider for public board and commission rosters.

OnBoardGOV hosts each tenant on a custom domain (for example
``onboardgov.fortworthtexas.gov``).  The public board-members page renders a
plain HTML table of current appointments, and its "All History" filter posts
the same form with ``board_member[active]=0`` to return past appointments too.
"""

from __future__ import annotations

import html
import re
from datetime import date, datetime
from urllib.parse import urljoin, urlsplit

import requests

from citypods.http import DEFAULT_TIMEOUT, make_session
from citypods.models import ChangeToken, Episode, MembershipRecord
from citypods.providers.base import ProviderError
from citypods.security import validate_source_url

_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_TD_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.IGNORECASE | re.DOTALL)
_LI_RE = re.compile(r"<li\b[^>]*>(.*?)</li>", re.IGNORECASE | re.DOTALL)
_MEMBER_LINK_RE = re.compile(
    r"<a\b[^>]*href=[\"']([^\"']*?/board-members/(\d+)[^\"']*)[\"'][^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_TITLE_ATTR_RE = re.compile(
    r"\btitle=(?P<quote>[\"'])(?P<value>.*?)(?P=quote)", re.IGNORECASE | re.DOTALL
)
_DATE_RANGE_RE = re.compile(r"(\d{1,2}/\d{1,2}/\d{2,4})\s*(?:-|–|—|\bto\b)\s*(.+)", re.IGNORECASE)


def _text(raw: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()


def _parse_date(raw: str) -> date | None:
    value = raw.strip().strip(".,;")
    if not value:
        return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _parse_date_range(raw: str) -> tuple[date | None, date | None]:
    match = _DATE_RANGE_RE.search(_text(raw))
    if not match:
        start = _parse_date(raw)
        return start, None
    start = _parse_date(match.group(1))
    end_text = match.group(2).strip()
    # "Life Term", "Present", or an empty end means an open-ended appointment.
    end = _parse_date(end_text)
    return start, end


def _cell_items(cell: str) -> list[str]:
    items = [_text(item) for item in _LI_RE.findall(cell)]
    items = [item for item in items if item]
    if items:
        return items
    text = _text(cell)
    return [text] if text else []


def _member_name(anchor: str, link_text: str) -> str:
    title = _TITLE_ATTR_RE.search(anchor)
    if title and html.unescape(title.group("value")).strip():
        return _text(html.unescape(title.group("value")))
    name = _text(link_text)
    if name.count(",") == 1:
        last, first = (part.strip() for part in name.split(",", 1))
        if first and last:
            return f"{first} {last}"
    return name


def _pick(values: list[str], index: int) -> str:
    if not values:
        return ""
    if index < len(values):
        return values[index]
    return values[-1] if len(values) == 1 else ""


def parse_board_members(content: bytes, page_url: str) -> list[MembershipRecord]:
    """Parse one ClerkBase/OnBoardGOV board-members table into membership rows.

    A single row can hold several appointments when a person serves on multiple
    boards; the Board, Position and Appointment Dates cells repeat one list item
    per appointment in that case.
    """
    text = content.decode("utf-8", errors="replace")
    records: list[MembershipRecord] = []
    seen: set[tuple] = set()
    for row in _TR_RE.findall(text):
        anchor = _MEMBER_LINK_RE.search(row)
        if anchor is None:
            continue
        href, member_id, link_text = anchor.groups()
        name = _member_name(anchor.group(0), link_text)
        if not name:
            continue
        cells = _TD_RE.findall(row)
        if len(cells) < 2:
            continue
        boards = _cell_items(cells[0])
        positions = _cell_items(cells[1]) if len(cells) >= 3 else []
        dates = _cell_items(cells[2]) if len(cells) >= 3 else _cell_items(cells[-1])
        count = max(len(boards), len(positions), len(dates), 1)
        member_url = urljoin(page_url, html.unescape(href))
        for index in range(count):
            body = _pick(boards, index)
            if not body:
                continue
            title = _pick(positions, index)
            start_date, end_date = _parse_date_range(_pick(dates, index))
            marker = (body.casefold(), name.casefold(), title.casefold(), start_date, end_date)
            if marker in seen:
                continue
            seen.add(marker)
            records.append(
                MembershipRecord(
                    body=body,
                    full_name=name,
                    title=title,
                    start_date=start_date,
                    end_date=end_date,
                    person_id=member_id,
                    member_type="Member",
                    source_url=member_url,
                )
            )
    return records


def _csrf_token(text: str) -> str | None:
    for tag in re.findall(r"<input\b[^>]*>", text, re.IGNORECASE):
        if "board_member[_token]" not in tag:
            continue
        value = re.search(r"\bvalue=[\"']([^\"']*)[\"']", tag, re.IGNORECASE)
        if value:
            return html.unescape(value.group(1))
    return None


class ClerkBaseProvider:
    """Membership-only provider for ClerkBase/OnBoardGOV public portals."""

    name = "clerkbase"
    capabilities: frozenset[str] = frozenset({"membership"})

    def validate(self, source: dict) -> None:
        self.validate_membership_source(source)

    def validate_membership_source(self, source: dict) -> None:
        url = source.get("board_members_url")
        parts = urlsplit(url) if isinstance(url, str) else None
        if parts is None or parts.scheme != "https" or not parts.netloc:
            raise ValueError("clerkbase membership source requires an https 'board_members_url'")
        if "include_history" in source and not isinstance(source["include_history"], bool):
            raise ValueError("clerkbase 'include_history' must be a boolean")
        validate_source_url(url, resolve=False)

    def detect_change(self, source: dict) -> ChangeToken | None:
        return None

    def fetch_episodes(self, source: dict) -> list[Episode]:
        # ClerkBase OnBoardGOV is a board-management portal, not a meeting video source.
        return []

    def resolve_media_url(self, episode: Episode, source: dict) -> str:
        return episode.video_url

    def video_deeplink(self, ref: str, t_seconds: float) -> str | None:
        return None

    def fetch_membership(self, source: dict) -> list[MembershipRecord]:
        self.validate_membership_source(source)
        url = source["board_members_url"]
        include_history = bool(source.get("include_history", True))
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
            records = parse_board_members(response.content, page_url)
            if not include_history:
                return records
            token = _csrf_token(response.content.decode("utf-8", errors="replace"))
            if not token:
                return records
            try:
                history_response = session.post(
                    page_url,
                    data={
                        "board_member[active]": "0",
                        "board_member[query]": "",
                        "board_member[_token]": token,
                    },
                    headers={"Turbo-Frame": "board-member-index"},
                    timeout=DEFAULT_TIMEOUT,
                )
            except requests.RequestException:
                return records
            if history_response.status_code != 200:
                return records
            history = parse_board_members(
                history_response.content, getattr(history_response, "url", None) or page_url
            )
            return history or records
