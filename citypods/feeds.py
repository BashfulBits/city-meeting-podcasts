"""Build iTunes-compatible audio and video RSS feeds from normalized episodes."""

from __future__ import annotations

import json
from html import escape

from citypods import embedded_chapters as embedded
from citypods.chapters import episode_public_chapters
from citypods.durations import episode_served_duration_seconds, episode_source_duration_seconds
from citypods.models import City, Episode
from citypods.render import get_env
from citypods.slides import chapters_with_slides, episode_served_slides
from citypods.stages import TRANSCRIPT_MIME  # single source for transcript MIME types

# Podcasting 2.0 chapters media type (a JSON sidecar referenced per item). This surfaces
# chapters to apps even for direct enclosures we don't re-host, where embedding into the
# audio bytes isn't possible.
CHAPTERS_TYPE = "application/json+chapters"

# Fallback enclosure length when the byte size is unknown (a direct source we don't re-host):
# players re-check size at download time, and a HEAD per episode would be prohibitively expensive
# at scale. Hosted audio advertises the size recorded at upload (``audio_bytes``). See PLAN.md.
ENCLOSURE_LENGTH = "0"

# Human labels + display order for resource links (see LinksStage). Keys not listed here
# still render, after these, with a title-cased fallback label.
LINK_LABELS: dict[str, str] = {
    "agenda": "Agenda",
    "agenda_portal": "Agenda portal",
    "agenda_packet": "Agenda packet",
    "meeting_details": "Meeting details",
    "minutes": "Minutes",
    "transcript": "Transcript",
    "provider_transcript_original": "Original city-provided transcript",
    "documents": "Meeting documents",
    "canonical_video": "Watch the video",
    "meetings": "Official meetings page",
}


def link_label(key: str) -> str:
    return LINK_LABELS.get(key, key.replace("_", " ").title())


def ordered_links(links: dict | None) -> list[tuple[str, str]]:
    """``(label, url)`` pairs for a links dict, in display order (known kinds first, then
    alphabetical), with empties dropped. Shared by the feed notes and the city HTML page.

    Rejects a non-http(s) scheme (M5/MR-TM-01): these values ultimately reach an ``href``
    attribute with only HTML-entity escaping, no scheme check — the app's SSRF gate only guards
    URLs it fetches itself, not display-only links. A provider RSS ``<link>`` is scraped, not
    maintainer-authored, so a compromised/malformed upstream feed could otherwise render a
    clickable ``javascript:`` href in show notes and on the city page.
    """
    links = {
        k: v
        for k, v in (links or {}).items()
        if v and str(v).lower().startswith(("http://", "https://"))
    }
    order = list(LINK_LABELS)
    keys = sorted(links, key=lambda k: (order.index(k) if k in order else len(order), k))
    return [(link_label(k), links[k]) for k in keys]


def _provider_known_good(ep: Episode) -> dict | None:
    known_good = (ep.provider_transcript or {}).get("known_good")
    return known_good if isinstance(known_good, dict) else None


def _provider_transcript_url(ep: Episode) -> str | None:
    known_good = _provider_known_good(ep)
    if not known_good:
        return None
    return known_good.get("hosted_url") or known_good.get("url")


def episode_resource_links(ep: Episode) -> list[tuple[str, str]]:
    """Episode resource links, including the retained provider-source transcript document."""
    links = dict(ep.links or {})
    if url := _provider_transcript_url(ep):
        links["provider_transcript_original"] = url
    return ordered_links(links)


def podcast_transcript(ep: Episode) -> tuple[str, str] | None:
    """Feed-facing transcript URL + MIME.

    ASR/provider-aligned served-time transcripts own the Podcasting 2.0 tag once present.
    Until then, a synced known-good provider document may fill the slot while still appearing
    as a separate original-document download link.
    """
    if ep.transcript_synced and ep.transcript_hosted_url:
        return (
            ep.transcript_hosted_url,
            TRANSCRIPT_MIME.get(ep.transcript_format or "", "text/plain"),
        )

    known_good = _provider_known_good(ep)
    if not known_good or not known_good.get("synced"):
        return None
    fmt = known_good.get("format") or ""
    mime = TRANSCRIPT_MIME.get(fmt)
    if not mime:
        return None
    if url := _provider_transcript_url(ep):
        return (url, mime)
    return None


def _partial_source_disclaimer_html(ep: Episode) -> str:
    """Listener-facing disclaimer for a confirmed-partial episode (GH#851): the recording is
    real and published, just reproducibly shorter than the source claims. Factual, no
    unverifiable "request it" process claim, linked to the source watch page when known."""
    video_url = (ep.links or {}).get("canonical_video")
    note = "This recording appears incomplete — the audio is shorter than the meeting agenda."
    if video_url:
        note += (
            " A complete recording may be available from the city's "
            f'<a href="{escape(video_url)}">video page</a>.'
        )
    else:
        note += " A complete recording may be available from the city's video page."
    return f"<p><strong>Note:</strong> {note}</p>"


RESOURCE_MENTION_HEADING = "Referenced in this meeting (AI-extracted; links checked automatically):"
RESOURCE_MENTION_MAX_ROWS = 8


def episode_resource_mention_rows(ep: Episode) -> list[dict]:
    """Render-ready AI-extracted resource rows (review/64 §7), never mixed with official links.

    Defensive at the render boundary: only ``ok|recheck`` rows with an https URL and a label, at
    most 8, ordered by ``t_start``. The row label is the resolver's canonical label, never model
    text. Pure function of ``ep``; callers decide (via the default-off flag) whether to call it."""
    from citypods.resource_verify import renderable
    from citypods.security import SecurityError, validate_source_url

    rows: list[dict] = []
    for row in ep.resource_links_verified or []:
        if not isinstance(row, dict) or not renderable(row.get("status")):
            continue
        url, label = row.get("url"), row.get("label")
        if not isinstance(url, str) or not isinstance(label, str) or not label.strip():
            continue
        try:
            validate_source_url(url, resolve=False)
        except SecurityError:
            continue
        t = row.get("t_start")
        rows.append(
            {"label": label, "url": url, "t": int(t) if isinstance(t, int | float) else None}
        )
    rows.sort(key=lambda r: (r["t"] is None, r["t"] or 0))
    return rows[:RESOURCE_MENTION_MAX_ROWS]


def _hms(seconds: int) -> str:
    h, rem = divmod(max(0, int(seconds)), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def episode_resource_mentions_html(ep: Episode) -> str:
    """The labelled "Referenced in this meeting" block for ``content:encoded`` ("" when none)."""
    rows = episode_resource_mention_rows(ep)
    if not rows:
        return ""
    lis = "".join(
        f'<li><a href="{escape(r["url"])}" rel="nofollow noopener">{escape(r["label"])}</a>'
        + (f" — mentioned at {_hms(r['t'])}" if r["t"] is not None else "")
        + "</li>"
        for r in rows
    )
    return f"<p><strong>{escape(RESOURCE_MENTION_HEADING)}</strong></p><ul>{lis}</ul>"


def episode_notes_html(
    ep: Episode,
    *,
    resource_links: bool = False,
    chapter_plan: list[embedded.PlanEntry] | None = None,
) -> str:
    """Rich show-notes HTML (summary/description + a resource-link list) for
    ``content:encoded``. Returns "" when there's nothing richer than the plain ``<description>``
    (no summary, links, publication note, or confirmed-partial disclaimer), so those feeds stay
    clean.

    Body text: our own ``summary`` is plain text and is HTML-escaped; a provider ``description``
    is often already HTML (e.g. Granicus emits ``<p>...<a>``), so it's emitted raw. Everything
    lives inside a CDATA section in the template, so the only sequence we must neutralize is the
    CDATA terminator ``]]>``.

    ``chapter_plan`` (review/62 §13.3 item 3) adds the agenda-only ``H:MM:SS Title`` table of
    contents of the MP3 being served, after the body text."""
    pairs = episode_resource_links(ep)
    is_partial = bool(ep.media_availability and ep.media_availability.is_confirmed_partial())
    admitted = [
        row
        for row in ep.moment_pullquote_candidates
        if isinstance(row, dict) and row.get("admission") in {"admitted", "admitted_text_only"}
    ]
    mentions = episode_resource_mentions_html(ep) if resource_links else ""
    toc = embedded.toc_html(chapter_plan) if chapter_plan else ""
    if (
        not toc
        and not ep.summary
        and not pairs
        and not is_partial
        and not admitted
        and not ep.publication_note
        and not mentions
    ):
        return ""
    parts: list[str] = []
    if ep.publication_note:
        parts.append(f"<p><strong>Publication note:</strong> {escape(ep.publication_note)}</p>")
    if is_partial:
        parts.append(_partial_source_disclaimer_html(ep))
    if ep.summary:
        parts.append(f"<p>{escape(ep.summary)}</p>")
    elif ep.description:
        parts.append(ep.description)  # provider HTML, rendered as-is inside CDATA
    if toc:
        parts.append(toc)
    if pairs:
        lis = "".join(
            f'<li><a href="{escape(url)}">{escape(label)}</a></li>' for label, url in pairs
        )
        parts.append(f"<p>Resources:</p><ul>{lis}</ul>")
    if admitted:
        best = max(admitted, key=lambda row: float(row.get("quality_score") or 0))
        parts.append(
            "<p><strong>AI-assisted shareable moment:</strong> "
            f"{escape(str(best.get('quote') or ''))}</p>"
        )
        if best.get("why"):
            parts.append(f"<p><em>AI-written context:</em> {escape(str(best['why']))}</p>")
    # review/64: AI-derived links come last, under their own heading; ``pairs`` is never touched.
    parts.append(mentions)
    return "".join(parts).replace("]]>", "]]&gt;")


def chapters_json(
    ep: Episode,
    *,
    include_generated: bool = False,
    include_reference_overlays: bool = False,
    embedded_chapters: bool = False,
) -> str:
    """Render an episode's chapters as a Podcasting 2.0 chapters document (the JSON a
    ``<podcast:chapters>`` URL points to).

    Video slides (review/61) merge in as ``img`` on a matching agenda chapter or as extra
    ``"toc": false`` entries; an episode without slides renders exactly as before.

    With ``embedded_chapters`` (review/62 §13.5) an episode served as a chaptered MP3 renders the
    plan embedded in that MP3 instead: titled agenda chapters only, same starts as the ID3."""
    plan = embedded.served_plan(ep) if embedded_chapters else []
    if plan:
        return embedded.chapters_json(plan)
    public = sorted(
        episode_public_chapters(
            ep,
            include_generated=include_generated,
            include_reference_overlays=include_reference_overlays,
        ),
        key=lambda c: float(c.get("start", 0)),
    )
    slides = episode_served_slides(ep)
    if slides:
        chapters = chapters_with_slides(public, slides)
    else:
        chapters = [
            {"startTime": round(float(c["start"])), "title": str(c.get("title") or "")}
            for c in public
        ]
    return json.dumps({"version": "1.2.0", "chapters": chapters}, indent=2) + "\n"


def chapters_url(
    city: City,
    ep: Episode,
    base_url: str,
    *,
    include_generated: bool = False,
    embedded_chapters: bool = False,
) -> str | None:
    """Public URL of an episode's chapters JSON sidecar, or None when it has no chapters.
    Hosted alongside the feed under ``docs/<slug>/chapters/<uid>.json`` (see run.py)."""
    if not ep.uid:
        return None
    has_embedded = embedded_chapters and bool(embedded.served_plan(ep))
    if (
        not has_embedded
        and not episode_public_chapters(ep, include_generated=include_generated)
        and not episode_served_slides(ep)
    ):
        return None
    return f"{base_url.rstrip('/')}/{city.slug}/chapters/{ep.uid}.json"


def meeting_page_url(city: City, ep: Episode, base_url: str) -> str | None:
    """Stable public URL for one meeting's permalink page."""
    if not ep.uid:
        return None
    return f"{base_url.rstrip('/')}/{city.slug}/{ep.uid}/"


def _ordered(episodes: list[Episode], max_episodes: int) -> list[Episode]:
    ordered = sorted(episodes, key=lambda e: e.published, reverse=True)
    return ordered[:max_episodes]


def enclosure_url(episode: Episode, kind: str) -> str | None:
    """The enclosure URL for this episode in a feed of ``kind``, or None to omit it.

    - audio: a hosted/materialized M4A if present, else the direct source (Granicus).
      HLS episodes with no hosted audio yet are omitted (picked up a later run).
    - video: only direct-MP4 sources; HLS sources are audio-only (not re-hosted as video).

    A withheld media-availability verdict (suspected/confirmed empty, missing, invalid — H16 PR3)
    omits the episode from *both* feed kinds so a bad/empty enclosure is never published; its
    metadata (canonical watch page, agenda/minutes) still renders on the meeting page via ``links``.
    """
    av = episode.media_availability
    if av is not None and av.is_withheld():
        return None
    if kind == "audio":
        if episode.hosted_audio_url:
            return episode.hosted_audio_url
        if episode.media_kind == "direct":
            return episode.resolved_audio_url()
        return None
    # video
    if episode.media_kind == "direct":
        return episode.video_url
    return None


def audio_enclosure(ep: Episode, *, embedded_chapters: bool = False) -> tuple[str, str, str] | None:
    """``(url, type, length)`` of the audio feed's enclosure, or None to omit the episode.

    With ``embedded_chapters`` an episode that has a chaptered MP3 serves it (review/62 §13.5);
    otherwise the M4A or direct source as :func:`enclosure_url`. ``length`` is the recorded
    byte size of the hosted object, or ``ENCLOSURE_LENGTH`` when unknown.
    """
    url = enclosure_url(ep, "audio")
    if url is None:
        return None
    mp3 = ep.embedded_audio or {}
    if embedded_chapters and embedded.served_plan(ep) and mp3.get("bytes"):
        return str(mp3["url"]), embedded.MP3_CONTENT_TYPE, str(int(mp3["bytes"]))
    hosted = bool(ep.hosted_audio_url) and url == ep.hosted_audio_url
    size = ep.audio_bytes if hosted and isinstance(ep.audio_bytes, int) else None
    return url, "audio/mp4", str(size) if size and size > 0 else ENCLOSURE_LENGTH


def has_items(episodes: list[Episode], kind: str) -> bool:
    return any(enclosure_url(ep, kind) for ep in episodes)


def enclosure_duration(ep: Episode, kind: str) -> int | None:
    """Whole-second duration to advertise as ``<itunes:duration>`` for *kind*'s enclosure.

    For the **audio** feed this is the duration of the actual hosted object —
    ``served_duration_seconds`` (the canonical served/hosted clock, falling back to
    ``audio_duration_served``) — so a trimmed episode advertises its real played length, not the
    longer source duration. Falls back to ``source_duration_seconds`` (then ``ep.duration``) when
    no served duration is recorded (e.g. identity/direct audio that was never re-hosted). The
    **video** feed always uses the source duration. ``None`` when unknown."""
    if kind == "audio":
        served = episode_served_duration_seconds(ep)
        if served is not None:
            return int(round(served))
    source = episode_source_duration_seconds(ep)
    return int(round(source)) if source is not None else None


def build_rss(
    city: City,
    episodes: list[Episode],
    kind: str,
    base_url: str,
    *,
    meeting_pages: bool = True,
    include_generated_chapters: bool = False,
    resource_links: bool = False,
    embedded_chapters: bool = False,
) -> str:
    """Render an iTunes RSS feed.

    ``kind`` is "audio" or "video". Episodes with no enclosure for that kind (see
    :func:`enclosure_url`) are omitted. ``embedded_chapters`` serves the chaptered MP3, its
    chapters JSON and its agenda TOC in the notes for episodes that have one (audio feed only:
    the TOC's times are on the served audio clock).
    """
    if kind not in ("audio", "video"):
        raise ValueError(f"kind must be 'audio' or 'video', got {kind!r}")

    mime = "audio/mp4" if kind == "audio" else "video/mp4"
    site = base_url.rstrip("/")
    city_url = f"{site}/{city.slug}/"
    artwork_url = f"{city_url}artwork.jpg"

    items = []
    for ep in _ordered(episodes, city.max_episodes):
        if kind == "audio":
            enclosure = audio_enclosure(ep, embedded_chapters=embedded_chapters)
        else:
            video_url = enclosure_url(ep, kind)
            enclosure = (video_url, mime, ENCLOSURE_LENGTH) if video_url else None
        if enclosure is None:
            continue
        plan = embedded.served_plan(ep) if embedded_chapters and kind == "audio" else []
        toc = embedded.toc_text(plan)
        transcript = podcast_transcript(ep)
        items.append(
            {
                "ep": ep,
                "page_url": meeting_page_url(city, ep, base_url) if meeting_pages else None,
                "enclosure_url": enclosure[0],
                "enclosure_type": enclosure[1],
                "enclosure_length": enclosure[2],
                "description": f"{ep.description}\n\n{toc}" if toc else ep.description,
                "duration": enclosure_duration(ep, kind),
                "notes_html": episode_notes_html(
                    ep, resource_links=resource_links, chapter_plan=plan
                ),
                "chapters_url": chapters_url(
                    city,
                    ep,
                    base_url,
                    include_generated=include_generated_chapters,
                    embedded_chapters=embedded_chapters and kind == "audio",
                ),
                "transcript_url": transcript[0] if transcript else None,
                "transcript_mime": transcript[1] if transcript else None,
                "soundbite": _soundbite(ep),
            }
        )

    template = get_env().get_template("feed.xml.j2")
    return template.render(
        city=city,
        kind=kind,
        mime=mime,
        items=items,
        feed_url=f"{city_url}{kind}_feed.xml",
        city_url=city_url,
        artwork_url=artwork_url,
    )


def _soundbite(ep: Episode) -> dict[str, int] | None:
    admitted = [
        row
        for row in ep.moment_pullquote_candidates
        if isinstance(row, dict) and row.get("admission") in {"admitted", "admitted_text_only"}
    ]
    if not admitted:
        return None
    row = max(admitted, key=lambda candidate: float(candidate.get("quality_score") or 0))
    start = max(0, round(float(row.get("start") or 0)))
    end = round(float(row.get("end") or start))
    return {"start": start, "duration": max(0, end - start)}
