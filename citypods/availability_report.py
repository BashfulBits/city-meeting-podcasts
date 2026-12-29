"""On-demand history of which meetings have audio, which cannot, and which never had a video.

Reads only the persisted stores (``episodes.json`` and ``calendar.json``), so it covers what the
project has retained, not everything a city ever held. ``scripts/availability_report.py`` pulls the
state and writes the files.
"""

from __future__ import annotations

import csv
import io
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

from citypods.availability import CONFIRMED_PARTIAL, WITHHELD_STATES
from citypods.bodies import canonical_body

# Meeting statuses. PENDING is waiting on this pipeline, so it says nothing about the publisher.
AVAILABLE = "available"
PARTIAL = "partial"
UNAVAILABLE = "unavailable"
NO_VIDEO = "no_video"
CANCELLED = "cancelled"
PENDING = "pending"
STATUSES = (AVAILABLE, PARTIAL, UNAVAILABLE, NO_VIDEO, CANCELLED, PENDING)
# Statuses that get a dated row of their own.
LISTED = (UNAVAILABLE, NO_VIDEO, CANCELLED)

# Words that do not tell one board from another: "Briefing" on a video host is the calendar's
# "Council Briefing", and "City Plan Commission" is its "City Planning Commission".
_FILLER = frozenset(
    "the of and for city meeting meetings committee commission board regular special called "
    "agenda".split()
)
_SPELLINGS = {
    "planning": "plan",
    "adjustments": "adjustment",
    "homelessness": "homeless",
    "cultural": "culture",
    "parks": "park",
    "trails": "trail",
}
# Calendar rows that announce something without being a meeting.
_NOTICES = ("public notice", "possible quorum")
# Only a calendar can show these.
_CALENDAR_ONLY = frozenset({NO_VIDEO, CANCELLED})
# A calendar row this recent may simply not have its recording posted yet.
VIDEO_POSTING_DELAY = timedelta(days=14)
# Across two stores holding one recording, the earlier status in this tuple wins.
_PRECEDENCE = (AVAILABLE, PARTIAL, UNAVAILABLE, PENDING)


@dataclass(frozen=True)
class Meeting:
    city: str
    date: str  # YYYY-MM-DD
    body: str
    title: str
    status: str
    reason: str = ""
    url: str = ""
    uid: str = ""
    # A calendar row older than every stored recording of its body: the recording may only have
    # aged out of retention, so it is weaker evidence than other ``no_video`` rows.
    predates_recordings: bool = False
    # Some other board has a recording that day, so this one may be filed under its name.
    other_recording_that_day: bool = False


@dataclass
class CityReport:
    city: str
    meetings: list[Meeting] = field(default_factory=list)
    # Without a calendar source a meeting with no video is never seen at all.
    has_calendar: bool = False
    missing_sources: list[str] = field(default_factory=list)

    def counts(self) -> Counter:
        return Counter(meeting.status for meeting in self.meetings)


def _public_url(record: Mapping) -> str:
    """The meeting's page or media link, without the token an HLS manifest carries."""
    links = record.get("links") or {}
    url = str(links.get("canonical_video") or record.get("video_url") or links.get("agenda") or "")
    parts = urlsplit(url)
    if parts.path.endswith(".m3u8"):
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return url


def recording_status(record: Mapping) -> tuple[str, str]:
    """``(status, reason)`` for one stored recording."""
    availability = record.get("media_availability") or {}
    state = availability.get("operator_override") or availability.get("state")
    if state in WITHHELD_STATES:
        return UNAVAILABLE, str(state)
    audio = record.get("audio") or {}
    if audio.get("url"):
        return (PARTIAL, str(state)) if state == CONFIRMED_PARTIAL else (AVAILABLE, "")
    if audio.get("error"):
        return UNAVAILABLE, f"failing: {audio['error']}"
    return PENDING, ""


def _day(record: Mapping) -> str:
    try:
        return datetime.fromisoformat(str(record.get("published"))).date().isoformat()
    except ValueError:
        return ""


def _body(record: Mapping) -> str:
    return str(record.get("body") or "")


def _name_words(city: str, record: Mapping) -> frozenset[str]:
    """The words that identify a record's board, without filler or the city's own name."""
    own = set(city.split("-")[:-1])  # "san-antonio-tx" -> san, antonio
    words = re.findall(r"[a-z0-9]+", canonical_body(_body(record)).casefold())
    return frozenset(_SPELLINGS.get(w, w) for w in words if w not in _FILLER and w not in own)


def _same_board(left: frozenset[str], right: frozenset[str]) -> bool:
    """One name's words all appear in the other's. Errs towards calling a meeting recorded."""
    return bool(left and right) and (left <= right or right <= left)


def build_city_report(
    city: str,
    episode_stores: Iterable[Mapping[str, Mapping]],
    calendar_stores: Iterable[Mapping[str, Mapping]],
    *,
    now: datetime,
) -> CityReport:
    """Count each meeting once across every store the city's feeds read."""
    recordings: dict[str, Meeting] = {}
    known_ids: set[str] = set()  # uids and provider guids that already have a recording
    recorded_days: dict[str, set[frozenset[str]]] = {}
    for store in episode_stores:
        for uid, record in store.items():
            status, reason = recording_status(record)
            day = _day(record)
            known_ids.update(
                str(value)
                for value in (
                    uid,
                    record.get("provider_guid"),
                    *(record.get("absorbed_uids") or ()),
                )
                if value
            )
            if day:
                recorded_days.setdefault(day, set()).add(_name_words(city, record))
            current = recordings.get(uid)
            if current and _PRECEDENCE.index(current.status) <= _PRECEDENCE.index(status):
                continue
            recordings[uid] = Meeting(
                city=city,
                date=day,
                body=_body(record),
                title=str(record.get("title") or ""),
                status=status,
                reason=reason,
                url=_public_url(record),
                uid=uid,
            )

    calendar: dict[str, Mapping] = {}
    for store in calendar_stores:
        calendar.update(store)
    unrecorded: list[Meeting] = []
    newest = (now - VIDEO_POSTING_DELAY).date().isoformat()
    first_recording: dict[frozenset[str], str] = {}
    for day in sorted(recorded_days):
        for words in recorded_days[day]:
            first_recording.setdefault(words, day)
    for uid, row in calendar.items():
        day, words = _day(row), _name_words(city, row)
        if (
            not day
            or day > newest
            or uid in known_ids
            or str(row.get("video_guid") or "") in known_ids
            or any(_same_board(words, found) for found in recorded_days.get(day, ()))
            or any(notice in _body(row).casefold() for notice in _NOTICES)
        ):
            continue
        title = str(row.get("title") or "")
        if row.get("video_url"):
            # The calendar links a video that no stored recording matches yet.
            status, reason = PENDING, "linked on the calendar, not processed"
        elif any(word in title.casefold() for word in ("cancel", "postpone")):
            status, reason = CANCELLED, ""
        else:
            status, reason = NO_VIDEO, ""
        unrecorded.append(
            Meeting(
                city=city,
                date=day,
                body=_body(row),
                title=title,
                status=status,
                reason=reason,
                url=_public_url(row),
                uid=uid,
                predates_recordings=day
                < min(
                    (
                        first
                        for found, first in first_recording.items()
                        if _same_board(words, found)
                    ),
                    default="",
                ),
                other_recording_that_day=day in recorded_days,
            )
        )
    meetings = sorted(
        [*recordings.values(), *unrecorded], key=lambda m: (m.date, m.body, m.title, m.uid)
    )
    return CityReport(city=city, meetings=meetings, has_calendar=bool(calendar))


def _cell(value: str) -> str:
    """Provider text made safe for a spreadsheet, which would run a leading ``=`` as a formula."""
    return f"'{value}" if value.startswith(("=", "+", "-", "@", "\t", "\r")) else value


def render_csv(reports: Iterable[CityReport]) -> str:
    """Every dated unavailable, no-video and cancelled meeting."""
    out = io.StringIO()
    columns = list(Meeting.__dataclass_fields__)
    writer = csv.DictWriter(out, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for report in reports:
        for meeting in report.meetings:
            if meeting.status in LISTED:
                writer.writerow(
                    {
                        key: _cell(value) if isinstance(value, str) else value
                        for key, value in asdict(meeting).items()
                    }
                )
    return out.getvalue()


def _table(
    first: str, rows: Iterable[tuple[str, Counter]], unknown: frozenset[str] = frozenset()
) -> list[str]:
    """One count row per label; statuses in ``unknown`` show ``-`` rather than zero."""
    lines = [
        f"| {first} | Available | Partial | Unavailable | No video | Cancelled | Pending |",
        "|---|--:|--:|--:|--:|--:|--:|",
    ]
    for label, counts in rows:
        name = label.replace("|", "\\|").replace("\n", " ")
        cells = ("-" if s in unknown else str(counts[s]) for s in STATUSES)
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return lines


def _grouped(meetings: Iterable[Meeting], key) -> list[tuple[str, Counter]]:
    groups: dict[str, Counter] = {}
    for meeting in meetings:
        groups.setdefault(key(meeting), Counter())[meeting.status] += 1
    return sorted(groups.items())


def render_markdown(reports: list[CityReport], *, now: datetime, by_body: bool = True) -> str:
    """Counts per city, then per year and (for the artifact) per body."""
    lines = [
        "# Meeting media availability",
        "",
        f"Generated {now.date().isoformat()} from stored records, so it covers what the project "
        "has retained. `meetings.csv` dates every unavailable, no-video and cancelled meeting.",
        "",
        "- **Unavailable:** a recording exists but yields no audio (removed, empty or failing).",
        "- **No video:** on the city's calendar with no recording. Only cities with a calendar "
        "source can show this; `-` means it is unknown, not zero.",
        "- **Pending:** not processed yet, so it says nothing about the publisher.",
        "",
        "## Cities",
        "",
    ]

    def unknown(report: CityReport) -> frozenset[str]:
        return frozenset() if report.has_calendar else _CALENDAR_ONLY

    totals = _table("City", [])
    for report in reports:
        totals += _table("City", [(report.city, report.counts())], unknown(report))[2:]
    lines += totals
    for report in reports:
        lines += ["", f"## {report.city}", ""]
        if report.missing_sources:
            lines += [
                "**Incomplete:** no stored records for source(s) "
                f"{', '.join(report.missing_sources)}.",
                "",
            ]
        no_video = [m for m in report.meetings if m.status == NO_VIDEO]
        if elsewhere := sum(m.other_recording_that_day for m in no_video):
            lines += [
                f"{elsewhere} of the {len(no_video)} no-video meetings fall on a day when another "
                "board has a recording, so some may be filed under its name.",
                "",
            ]
        weak = sum(m.predates_recordings for m in no_video)
        if weak:
            lines += [
                f"{weak} of the no-video meetings are older than every stored recording of their "
                "body, so the recording may only have aged out.",
                "",
            ]
        years = _grouped(report.meetings, lambda m: m.date[:4] or "undated")
        lines += _table("Year", years, unknown(report))
        if by_body:
            lines += ["", "### By body", ""]
            bodies = _grouped(report.meetings, lambda m: m.body or "(none)")
            lines += _table("Body", bodies, unknown(report))
    return "\n".join(lines) + "\n"
