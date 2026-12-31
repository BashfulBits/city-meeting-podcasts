"""Swagit provider (Granicus-owned).

Swagit has no public API/RSS, but its archive "view" page is server-rendered HTML: a
table of rows, each ``<a href="/videos/{id}">{body name}</a>`` + a date. One view lists
every body's meetings, so a city YAML selects one body via ``body:`` (substring match) —
e.g. "City Council Agenda Meetings". A feed may add ``body_any:`` with a list of explicit
alternative labels when one logical feed spans multiple provider bodies. Use
``body_includes`` for exact provider rows that are one-off naming exceptions; the feed-health
audit reports later rows with the same label or newly observed labels. Use
``scripts/discover_swagit.py`` to list the bodies.

A city YAML may set ``list_url`` (one view) or ``list_urls`` (several views, merged and
deduped by video id) — mirrors Granicus ``feed_url``/``feed_urls``. Useful when a city
splits one body across several dedicated view pages (e.g. regular meetings, work sessions,
special-called meetings) and a combined feed should carry all of them; omit ``body`` on
that combined feed to skip the per-body filter.

Media is a progressive MP4 behind an expiring (~1h) presigned S3 URL via
``/videos/{id}/download``, so episodes are ``media_kind="hls"`` (resolved lazily and
re-hosted as audio by the materialization pipeline, like CivicPlus).

Older meetings 302 to a *keyless* presigned URL (signs only the bucket prefix, no object), so
``/download`` is unusable; for those we fall back to the direct ``dfile`` MP4(s) embedded in the
``/videos/{id}`` page (issue #120). Single-segment meetings resolve directly; multi-segment ones
are concatenated into a single M4A by :class:`~citypods.concat.SwagitConcatPlanner` (issue #122).

Some recordings migrated from Granicus (San Antonio and Denton) get a keyed redirect to an object
that is missing or is an error page, while the file is still on Granicus's archive host under the
same name. Those resolve to ``archive-video.granicus.com``. Where that host lacks it too, the
video page's own player streams it from ``archive-stream.granicus.com`` (HLS), so that stream is the
last resort before a recording can be called removed.

List pages come in two table layouts that both parse into the same :class:`Episode` shape: the
current archive puts the date in a ``nowrap`` cell, while the legacy ``v3.swagit.com`` tables put
it after a ``<br/>`` inside the title cell. Legacy archives expose one ``?year=YYYY`` URL per
year; list it in ``list_urls`` and normal ``?page=N`` pagination preserves the year query.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests

from citypods.http import (
    DEFAULT_TIMEOUT,
    GRANICUS_STREAM_HOST,
    make_session,
    probe_source_media,
    source_media_is_gone,
)
from citypods.models import ChangeToken, Episode
from citypods.providers.base import MEDIA_DEAD, MEDIA_DEFERRED, MediaUnavailable, ProviderError
from citypods.security import validate_source_url
from citypods.swagit_proxy import get_with_worker_fallback

# Swagit list pages render one table row per recording.  Its first ``/videos/{id}``
# anchor names the meeting; the separate Links cell may provide first-party
# ``/agenda`` / ``/minutes`` documents.  Parse a bounded row rather than scanning
# the whole page so document links never bleed into a neighbouring meeting.
ROW_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
VIDEO_LINK_RE = re.compile(
    r"<a\b[^>]*\bhref\s*=\s*([\"'])(?:/)?videos/(\d+)\1[^>]*>([^<]+)</a>",
    re.IGNORECASE,
)
DATE_CELL_RE = re.compile(r"<td\b[^>]*\bnowrap\b[^>]*>\s*(.*?)\s*</td>", re.IGNORECASE | re.DOTALL)
DOCUMENT_LINK_RE = re.compile(
    r"<a\b[^>]*\bhref\s*=\s*([\"'])(?P<href>(?:/)?videos/(?P<id>\d+)/"
    r"(?P<kind>agenda|minutes))\1[^>]*>",
    re.IGNORECASE,
)
PAGE_LINK_RE = re.compile(r"[?&]page=(\d+)", re.IGNORECASE)
MAX_ARCHIVE_PAGES = 1_000

# Agenda-item links on a video page double as chapter markers:
#   <a class="playerControl" data-ts="51" data-end-ts="491" data-title="..." href="/play/ID/51">
CHAPTER_ANCHOR_RE = re.compile(r'<a\b[^>]*class="[^"]*playerControl[^"]*"[^>]*>', re.IGNORECASE)

# Legacy (older-meeting) video pages embed each agenda segment's media as inline JSON, e.g.
#   {"id":...,"seq":2,"title":"Call to Order","dfile":"https://.../01212014-616.h264.mp4",...}
# ``dfile`` is a direct, reachable MP4 — the fallback when ``/download`` is keyless (issue #120).
_SEGMENT_OBJ_RE = re.compile(r'\{[^{}]*"dfile"[^{}]*\}')
_DFILE_RE = re.compile(r'"dfile":"([^"]+)"')
_SEQ_RE = re.compile(r'"seq":(\d+)')
_TITLE_RE = re.compile(r'"title":"([^"]+)"')


@dataclass(frozen=True)
class TranscriptProbe:
    """Result of probing Swagit's conventional per-video transcript endpoint."""

    url: str
    status_code: int
    content: bytes


def _attr(tag: str, name: str) -> str | None:
    m = re.search(rf'\b{name}="([^"]*)"', tag)
    return m.group(1) if m else None


def parse_chapters(content: bytes) -> list[dict]:
    """Parse a Swagit video page's timestamped agenda items into chapter markers.

    Each ``playerControl`` anchor carries ``data-ts`` (start seconds), ``data-end-ts`` (end),
    and ``data-title``. Returns ``[{"start": int, "end": int|None, "title": str}, ...]`` sorted
    by start with duplicate starts collapsed. Pure (no network)."""
    text = content.decode("utf-8", errors="replace")
    by_start: dict[int, dict] = {}
    for tag in CHAPTER_ANCHOR_RE.findall(text):
        ts = _attr(tag, "data-ts")
        if ts is None or not ts.isdigit():
            continue
        start = int(ts)
        title = html.unescape(_attr(tag, "data-title") or "").strip()
        title = re.sub(r"\s+", " ", title)
        if not title:
            continue
        end_raw = _attr(tag, "data-end-ts")
        end = int(end_raw) if end_raw and end_raw.isdigit() else None
        by_start.setdefault(start, {"start": start, "end": end, "title": title})
    return [by_start[s] for s in sorted(by_start)]


def _list_urls(source: dict) -> list[str]:
    """A Swagit source may set ``list_url`` (one view) or ``list_urls`` (several views,
    merged) — useful when one meeting body is split across several dedicated view pages."""
    if source.get("list_urls"):
        return list(source["list_urls"])
    return [source["list_url"]] if source.get("list_url") else []


def _page_url(url: str, page: int) -> str:
    """Return a Swagit archive URL with its one-based page selector replaced."""
    parts = urlsplit(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != "page"
    ]
    query.append(("page", str(page)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _page_count(content: bytes) -> int:
    """Read the largest page number advertised by a Swagit archive page."""
    text = content.decode("utf-8", errors="replace")
    count = max((int(page) for page in PAGE_LINK_RE.findall(text)), default=1)
    if count > MAX_ARCHIVE_PAGES:
        raise ProviderError(f"archive advertises implausible page count: {count}")
    return count


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _s3_object_key(url: str) -> str:
    """The object key of a presigned S3 URL — the last path segment, ignoring the query. Empty
    string when the URL signs only the bucket *prefix* (``.../dallastx/?X-Amz-...``), which is the
    keyless-redirect signature for older Swagit meetings whose ``/download`` is broken (#120)."""
    return urlsplit(url).path.rsplit("/", 1)[-1]


# A Granicus recording migrated into Swagit's bucket: ``[/<site>]/<tenant>/<tenant>_<id>.mp4``,
# where the id is a UUID or, on the oldest San Antonio files, 32 hex digits.
_MIGRATED_KEY_RE = re.compile(
    r"(?:/[a-z0-9-]+)?/(?P<tenant>[a-z0-9-]+)/(?P<file>(?P=tenant)_"
    r"(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.mp4)"
)


def _granicus_archive_copy(location: str) -> str | None:
    """Where Granicus itself keeps a migrated recording, or ``None`` for any other key."""
    match = _MIGRATED_KEY_RE.fullmatch(urlsplit(location).path)
    if match is None:
        return None
    return f"https://archive-video.granicus.com/{match['tenant']}/{match['file']}"


def _granicus_stream_copy(location: str) -> str | None:
    """The HLS stream the video page's player uses for a migrated recording, or ``None``."""
    match = _MIGRATED_KEY_RE.fullmatch(urlsplit(location).path)
    if match is None:
        return None
    return (
        f"https://{GRANICUS_STREAM_HOST}/OnDemand/_definst_/swagitVideo/"
        f"{match['tenant']}/{match['file']}/playlist.m3u8"
    )


_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


def _get_download_redirect(
    session: requests.Session, episode: Episode
) -> tuple[requests.Response, str | None, bool]:
    """GET ``episode.video_url`` (``/videos/{id}/download``) without following redirects.

    Shared by :meth:`SwagitProvider.fetch_segment_objects`/``resolve_media_url`` (CR2-CP-21):
    both need the same redirect classification — a modern keyed-presigned redirect, a keyless
    redirect (issue #120), or an already-direct file — before branching on it differently.
    """
    try:
        resp = get_with_worker_fallback(session, episode.video_url, timeout=DEFAULT_TIMEOUT)
    except requests.RequestException as exc:
        raise ProviderError(f"GET {episode.video_url} failed: {exc}") from exc
    loc = resp.headers.get("Location")
    is_redirect = resp.status_code in _REDIRECT_STATUSES and bool(loc)
    return resp, loc, is_redirect


def parse_segment_objects(content: bytes) -> list[tuple[str, str]]:
    """Parse a Swagit video page's inline ``dfile`` segments, returning ``(url, title)`` pairs
    ordered by ``seq``.

    Each JSON object on older meeting pages carries a ``dfile`` (direct MP4), a ``seq`` (playback
    order), and a ``title`` (the agenda-item name). Returns pairs sorted by ``seq``; ``title``
    is an empty string when the field is absent. Pure (no network)."""
    text = content.decode("utf-8", errors="replace")
    found: list[tuple[int, str, str]] = []
    for obj in _SEGMENT_OBJ_RE.findall(text):
        df = _DFILE_RE.search(obj)
        if not df:
            continue
        seq = _SEQ_RE.search(obj)
        title_m = _TITLE_RE.search(obj)
        title = html.unescape(title_m.group(1)).strip() if title_m else ""
        found.append((int(seq.group(1)) if seq else 0, df.group(1), title))
    found.sort(key=lambda s: s[0])
    return [(url, title) for _, url, title in found]


def parse_media_segments(content: bytes) -> list[str]:
    """Parse a Swagit video page's inline ``dfile`` media segments, ordered by ``seq``.

    Older meetings render each agenda segment as a JSON object carrying a direct, reachable MP4
    (``dfile``); newer meetings have none (they use ``/download``). Returns the segment MP4 URLs
    in playback order. Pure (no network)."""
    return [url for url, _ in parse_segment_objects(content)]


def parse_list(content: bytes, origin: str) -> list[Episode]:
    """Parse a Swagit view page into episodes (all bodies; ``Episode.body`` set).

    Body filtering is applied generically downstream via ``source.body``. Pure (no
    network); media URLs are resolved later by ``resolve_media_url``.
    """
    text = content.decode("utf-8", errors="replace")
    episodes: list[Episode] = []
    for row in ROW_RE.findall(text):
        video = VIDEO_LINK_RE.search(row)
        if video is None:
            continue
        date_cell = DATE_CELL_RE.search(row)
        if date_cell is not None:
            raw_date = html.unescape(re.sub(r"<[^>]+>", " ", date_cell.group(1))).strip()
        else:
            # Legacy v3 layout: date is in the title cell after a <br/>:
            #   <td><a href="/videos/4154">City Council Meeting</a><br/>Dec 12, 2007</td>
            legacy_date = re.match(
                r"\s*<br\s*/?>\s*([^<]+?)\s*</td>", row[video.end() :], re.IGNORECASE
            )
            if legacy_date is None:
                continue
            raw_date = html.unescape(legacy_date.group(1)).strip()
        vid, raw_body = video.group(2), video.group(3)
        body_name = html.unescape(raw_body).strip()
        published = _parse_date(raw_date)
        if published is None:
            continue
        links = {"canonical_video": f"{origin}/videos/{vid}"}
        for document in DOCUMENT_LINK_RE.finditer(row):
            if document.group("id") != vid:
                continue
            links[document.group("kind").lower()] = urljoin(
                f"{origin.rstrip('/')}/", document.group("href")
            )
        episodes.append(
            Episode(
                guid=vid,
                title=f"{body_name} – {raw_date.strip()}",
                published=published,
                video_url=f"{origin}/videos/{vid}/download",
                media_kind="hls",
                body=body_name,
                # video_url is the expiring /download redirect; the canonical human watch
                # page is /videos/{id}, so link there rather than the download endpoint.
                # The list page's agenda/minutes links are official per-video documents.
                links=links,
            )
        )
    return episodes


def _parse_date(raw: str) -> datetime | None:
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(raw.strip(), fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


class SwagitProvider:
    name = "swagit"
    # Swagit's player uses /play/{video_id}/{seconds} for time-anchored navigation.
    # Verified from live page chapter anchors: href="/play/389304/51" etc.
    capabilities: frozenset[str] = frozenset({"deeplink"})

    def video_deeplink(self, ref: str, t_seconds: float) -> str | None:
        """Build ``{origin}/play/{video_id}/{t}`` from a Swagit video watch-page URL.

        ``ref`` must be a ``/videos/{id}`` canonical URL set by :func:`parse_list`.
        Returns ``None`` when ``ref`` cannot be parsed (safety guard).

        Verified format: ``https://<tenant>.swagit.com/play/<video_id>/<t_seconds>``
        (chapter anchors on live Swagit pages use this exact pattern).
        """
        parts = urlsplit(ref)
        path_parts = parts.path.rstrip("/").rsplit("/", 1)
        if len(path_parts) < 2 or not path_parts[1].isdigit():
            return None
        video_id = path_parts[1]
        origin = f"{parts.scheme}://{parts.netloc}"
        return f"{origin}/play/{video_id}/{int(t_seconds)}"

    def validate(self, source: dict) -> None:
        if not _list_urls(source):
            raise ValueError("swagit source requires 'list_url' or 'list_urls'")

    def detect_change(self, source: dict) -> ChangeToken | None:
        return None  # list page is one fetch; no cheap change probe

    def fetch_episodes(self, source: dict) -> list[Episode]:
        episodes: list[Episode] = []
        by_guid: dict[str, Episode] = {}
        with make_session() as session:
            for url in _list_urls(source):
                try:
                    # Direct-first, single-Worker-attempt-on-403 (GH#353 shape, PR #1011): a
                    # no-op pass-through to the plain direct GET when SWAGIT_PROXY_* is unset.
                    first = get_with_worker_fallback(session, url, timeout=DEFAULT_TIMEOUT)
                except requests.RequestException as exc:
                    raise ProviderError(f"GET {url} failed: {exc}") from exc
                # get_with_worker_fallback refuses redirects outright (allow_redirects=False), so
                # a 3xx is a real failure here too, not something requests already followed.
                if not (200 <= first.status_code < 300):
                    raise ProviderError(
                        f"GET {url} returned {first.status_code}", status_code=first.status_code
                    )
                pages = [first.content]
                for page in range(2, _page_count(first.content) + 1):
                    page_url = _page_url(url, page)
                    try:
                        response = get_with_worker_fallback(
                            session, page_url, timeout=DEFAULT_TIMEOUT
                        )
                    except requests.RequestException as exc:
                        raise ProviderError(f"GET {page_url} failed: {exc}") from exc
                    if not (200 <= response.status_code < 300):
                        raise ProviderError(
                            f"GET {page_url} returned {response.status_code}",
                            status_code=response.status_code,
                        )
                    pages.append(response.content)
                for content in pages:
                    for ep in parse_list(content, _origin(url)):
                        existing = by_guid.get(ep.guid)
                        if existing is None:  # dedup across views and archive pages
                            by_guid[ep.guid] = ep
                            episodes.append(ep)
                            continue
                        # Views/pages can overlap but expose different document availability. Keep
                        # the first recording's identity/title/date and fill only absent links.
                        for key, value in ep.links.items():
                            if value:
                                existing.links.setdefault(key, value)
        return episodes

    def fetch_chapters(self, episode: Episode, source: dict) -> tuple[list[dict], str | None]:
        """Fetch a video page and extract (chapter markers, transcript URL).

        One network call per episode, so the chapters stage budgets/spreads these. Returns
        ``([], None)`` on a page with no agenda items. The transcript URL is only returned when
        the page actually links it (so we never emit a transcript link a meeting doesn't have).
        """
        url = episode.links["canonical_video"]
        with make_session() as session:
            try:
                resp = get_with_worker_fallback(session, url, timeout=DEFAULT_TIMEOUT)
            except requests.RequestException as exc:
                raise ProviderError(f"GET {url} failed: {exc}") from exc
        if not 200 <= resp.status_code < 300:
            raise ProviderError(
                f"GET {url} returned {resp.status_code}", status_code=resp.status_code
            )
        chapters = parse_chapters(resp.content)
        transcript_path = f"/videos/{episode.guid}/transcript"
        transcript = f"{_origin(url)}{transcript_path}" if transcript_path in resp.text else None
        return chapters, transcript

    def transcript_url(self, episode: Episode) -> str:
        """Return the stable transcript endpoint for a Swagit video page."""
        url = episode.links.get("canonical_video")
        if not url:
            raise ProviderError(f"Swagit episode {episode.guid} has no canonical video URL")
        parts = urlsplit(url)
        match = re.fullmatch(r"/videos/([1-9][0-9]*)/?", parts.path)
        if not match:
            raise ProviderError(f"invalid Swagit video URL for {episode.guid}: {url}")
        return f"{_origin(url)}/videos/{match.group(1)}/transcript"

    def probe_transcript(self, episode: Episode, source: dict) -> TranscriptProbe:
        """Probe Swagit's conventional transcript endpoint and return its response bytes.

        Some Swagit pages expose a transcript download without advertising the link in the video
        page HTML. The caller owns persistence and retry/backoff state; this adapter only performs
        the tightly-shaped provider request.
        """
        url = self.transcript_url(episode)
        validate_source_url(url, resolve=True)
        with make_session() as session:
            try:
                resp = get_with_worker_fallback(session, url, timeout=DEFAULT_TIMEOUT)
            except requests.RequestException as exc:
                raise ProviderError(f"GET {url} failed: {exc}") from exc
        return TranscriptProbe(url=url, status_code=resp.status_code, content=resp.content)

    def fetch_segment_objects(self, episode: Episode, source: dict) -> list[tuple[str, str]] | None:
        """Return ``(url, title)`` pairs for keyless legacy meetings; ``None`` for modern ones.

        Called by :class:`~citypods.concat.SwagitConcatPlanner` during the timeline stage.

        * Returns ``None`` when ``/download`` resolves to a keyed presigned URL — the meeting
          is modern and ``resolve_media_url`` handles it normally.
        * Returns a list (possibly empty) for keyless meetings.  The caller checks the length:
          0 → dead (no usable media), 1 → single-segment (normal path), ≥2 → concat.

        Raises :class:`~citypods.providers.base.ProviderError` on unrecoverable network failure.
        """
        with make_session() as session:
            resp, loc, is_redirect = _get_download_redirect(session, episode)
            if is_redirect and _s3_object_key(loc):
                return None  # modern: keyed presigned URL
            if not is_redirect and resp.status_code < 400:
                return None  # already a direct file (non-redirect path)
            if not is_redirect:
                raise ProviderError(
                    f"download resolve for {episode.guid} returned {resp.status_code}"
                )
            return self._page_segment_objects(episode, source, session)

    def resolve_media_url(self, episode: Episode, source: dict) -> str:
        """Resolve an episode's audio source URL.

        Newer meetings: follow ``/videos/{id}/download`` to its presigned, keyed MP4. For older
        meetings that redirect 302s to a *keyless* presigned URL (signs only the bucket prefix,
        so ffmpeg fails — issue #120), fall back to the direct ``dfile`` MP4(s) scraped from the
        ``/videos/{id}`` page:

          * one segment  -> return it directly;
          * many segments -> planned by :class:`~citypods.concat.SwagitConcatPlanner`; when
            ``ep.sources`` is already populated the fast-path below returns without a network call.
            If the planner hasn't run (e.g. not registered), raises :data:`MEDIA_DEFERRED` so the
            pipeline backs off rather than churning the budget;
          * no segments  -> truly un-materializable; raised as :data:`MEDIA_DEAD`.
        """
        # Fast path: already planned as multi-segment concat by SwagitConcatPlanner.
        # _sources_by_id will build the full source→URL map from ep.sources; this return
        # value is only used as the single-source fallback and is ignored for concat episodes.
        if len(episode.sources) > 1:
            return episode.sources[0].ref

        with make_session() as session:
            resp, loc, is_redirect = _get_download_redirect(session, episode)
            if is_redirect and _s3_object_key(loc):
                # Keyed presigned MP4 from a redirect Location header: validate explicitly
                # before handing it to ffmpeg, the same gate Granicus's resolve_media_url has
                # (CR-CP-35) — a redirect target is not implicitly trusted just because the
                # request that produced it went through the SSRF-gated session.
                validate_source_url(loc, resolve=True)
                archive = _granicus_archive_copy(loc)
                if archive and source_media_is_gone(loc, session=session):
                    validate_source_url(archive, resolve=True)
                    stream = _granicus_stream_copy(loc)
                    # The stream is used unless the archive is known to be there: its answer varies
                    # from one GitHub runner request to the next, and a stream that cannot be told
                    # either way fails as a retryable error, never as a removed recording.
                    if (
                        stream
                        and probe_source_media(archive, session=session) != "ok"
                        and probe_source_media(stream, session=session) != "gone"
                    ):
                        validate_source_url(stream, resolve=True)
                        return stream
                    return archive
                return loc
            if not is_redirect and resp.status_code < 400:
                return episode.video_url  # already the file
            if not is_redirect:
                raise ProviderError(
                    f"download resolve for {episode.guid} returned {resp.status_code}"
                )
            # Keyless redirect: fall back to the page-scraped direct media (issue #120).
            segments = self._page_segments(episode, source, session)
        if len(segments) == 1:
            return segments[0]
        if len(segments) > 1:
            raise MediaUnavailable(
                f"{episode.guid}: legacy multi-segment meeting ({len(segments)} parts) — "
                "SwagitConcatPlanner not registered or probe failed; backing off",
                code=MEDIA_DEFERRED,
            )
        raise MediaUnavailable(
            f"{episode.guid}: /download is keyless and the video page exposes no usable media",
            code=MEDIA_DEAD,
        )

    def _page_segments(self, episode: Episode, source: dict, session) -> list[str]:
        """Fetch the ``/videos/{id}`` page and return its inline ``dfile`` segment URLs."""
        return [url for url, _ in self._page_segment_objects(episode, source, session)]

    def _page_segment_objects(
        self, episode: Episode, source: dict, session
    ) -> list[tuple[str, str]]:
        """Fetch the ``/videos/{id}`` page and return its inline ``(dfile, title)`` pairs."""
        url = episode.links["canonical_video"]
        try:
            resp = get_with_worker_fallback(session, url, timeout=DEFAULT_TIMEOUT)
        except requests.RequestException as exc:
            raise ProviderError(f"GET {url} failed: {exc}") from exc
        if not 200 <= resp.status_code < 300:
            raise ProviderError(
                f"GET {url} returned {resp.status_code}", status_code=resp.status_code
            )
        segments = parse_segment_objects(resp.content)
        # dfile URLs are scraped from page HTML, not implicitly trusted; validate each before
        # any caller (resolve_media_url, SwagitConcatPlanner) can hand it to ffmpeg.
        for dfile_url, _title in segments:
            validate_source_url(dfile_url, resolve=True)
        return segments
