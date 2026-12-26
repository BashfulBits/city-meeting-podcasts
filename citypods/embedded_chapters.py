"""One chapter renderer for MP3 episodes: ID3, JSON sidecar and notes TOC (review/62 §13.3–13.5).

GH#2859 step (c). Behind ``embedded_chapter_overlays_enabled`` (site config, default false).

**Encode gate (§13.5, §14.19).** An episode with provider chapters is eligible for the MP3 step
once the ``chapter-titles`` lane has *finished* it for the episode's current ``chapters_hash``,
agenda artifact, prompt and pipeline version. Each chapter uses its validated LLM short title (at
most 45 characters); a chapter every model failed or declined uses the provider's own title,
title-cased and clipped to 45 characters (:func:`fallback_short_title`), so one failed chapter
never holds back a whole episode. Pending episodes keep their M4A; there is no timeout fallback.

**One chapter list, three renderings.** :func:`build_plan` turns the gated titles (and slide art,
when step (d) supplies it) into one list of entries in the §13.4 C4 layout. The MP3's ID3 tag,
the ``<podcast:chapters>`` JSON and the agenda TOC in the episode notes are all rendered from
that list, and the list itself is stored on the record (``audio.embedded.chapters``) when the MP3
is uploaded, so the three always describe the file being served.

**Artifacts.** The MP3 is transcoded once from the hosted M4A and stored under its own key
(``<m4a key stem>-ch<chapter set>.mp3``). When the titles reset and finish again over the same
audio, the MP3 gets one ID3 tag rewrite, no re-encode; until then the current MP3 keeps serving.
The M4A stays referenced, so turning the flag off falls back to it.

Hooks for later steps: ``art_for`` (step (d), slide art) supplies :class:`SlideArt` per episode;
``max_per_run`` and the newest-first order meter the backfill (step (e)).
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any

from citypods.id3_chapters import (
    Id3Chapter,
    Id3Image,
    build_tag,
    parse_tag,
    replace_tag,
    tag_length,
)

# Apple's chapter-title recommendation (§13.3 item 5). The `- s<n>` suffix may run past it.
EMBED_TITLE_LIMIT = 45
# Bump when the plan's layout or any rendering changes, so every MP3 is re-tagged once.
RENDERER_VERSION = "1"
MP3_ENCODER_LAME = "lame"
MP3_ENCODER_FLAME = "flame"
MP3_ENCODERS = (MP3_ENCODER_LAME, MP3_ENCODER_FLAME)
DEFAULT_MP3_ENCODER = MP3_ENCODER_LAME
# Mono CBR bitrate for chaptered MP3s. LAME at 96 kbps keeps the original key payload so every
# existing MP3 stays valid; a non-default encoder or bitrate is folded into the chapter-set hash.
DEFAULT_MP3_KBPS = 96
MP3_CONTENT_TYPE = "audio/mpeg"
# A slide starting this close to its agenda chapter's start is that chapter's own art (§13.4).
SLIDE_MATCH_MS = 2000
# Spotify reads description timestamps only when there are at least three (§13.3 item 3).
MIN_TOC_ENTRIES = 3
# A failed MP3 attempt for the same target is not retried for this long.
RETRY_AFTER = timedelta(hours=24)

GATE_FINISHED = "finished"
GATE_PENDING = "pending"
GATE_UNTITLED = "untitled"
GATE_NO_AGENDA = "no_agenda"
GATE_NOT_APPLICABLE = "not_applicable"

# Where a finished episode's short title for one chapter came from (review/62 §14.30 item 6).
# ``llm``: an agenda-grounded LLM title; ``transcript``: a transcript-grounded LLM title;
# ``position_only``: an LLM title that only names a position ("Item 65"); the other three serve
# the clipped provider title (``fallback_short_title``).
TITLE_SOURCE_LLM = "llm"
TITLE_SOURCE_TRANSCRIPT = "transcript"
TITLE_SOURCE_POSITION_ONLY = "position_only"
TITLE_SOURCE_PROVIDER_FALLBACK = "provider_fallback"
TITLE_SOURCE_ABSTAINED = "abstained"
TITLE_SOURCE_INVALID_SHORT = "invalid_short"
FALLBACK_TITLE_SOURCES = frozenset(
    {TITLE_SOURCE_PROVIDER_FALLBACK, TITLE_SOURCE_ABSTAINED, TITLE_SOURCE_INVALID_SHORT}
)


# ---------------------------------------------------------------------------------------------
# The encode gate
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TitleGate:
    """Whether an episode's chapters may be embedded, and with which short titles (by id)."""

    status: str
    reason: str = ""
    titles: Mapping[str, str] = field(default_factory=dict)
    # One ``TITLE_SOURCE_*`` per chapter id, set only on ``finished``.
    sources: Mapping[str, str] = field(default_factory=dict)

    @property
    def eligible(self) -> bool:
        return self.status == GATE_FINISHED


def _valid_short(entry: Any) -> str | None:
    short = entry.get("short") if isinstance(entry, Mapping) else None
    if not isinstance(short, str):
        return None
    short = " ".join(short.split())
    return short if 0 < len(short) <= EMBED_TITLE_LIMIT else None


def title_gate(ep: Any) -> TitleGate:
    """The §13.5 gate for one episode.

    ``not_applicable``: no chapters of any source (provider, served or generated), so this lane
    never titles it. ``no_agenda``: chapters but no agenda artifact, so the lane cannot title it.
    ``pending``: titles not generated, in flight, or reset by a new agenda, chapter set, prompt
    or pipeline version. ``finished``: the lane finished; chapters without a valid LLM
    short title (``provider_fallbacks``, an abstention, a short title over 45 characters) use
    the fallback title, and the reason names which kinds did. ``untitled``: such a chapter has
    no provider title to fall back on either. Only ``finished`` encodes.
    """
    from citypods.provider_chapter_titles import (
        LOCATOR_VERSION,
        POSITION_ONLY,
        clean_title,
        current_state,
        fallback_short_title,
    )
    from citypods.stages import (
        _chapter_title_rows,
        _chapter_titles_current,
        _chapter_titles_identity,
        has_titleable_chapters,
    )

    if not has_titleable_chapters(ep):
        return TitleGate(GATE_NOT_APPLICABLE)
    chapters, ids = _chapter_title_rows(ep)
    if not chapters:
        return TitleGate(GATE_NOT_APPLICABLE)
    if not (ep.links or {}).get("agenda_text_artifact_key"):
        return TitleGate(GATE_NO_AGENDA)
    state = current_state(ep)
    if not state:
        stored = getattr(ep, "provider_chapter_titles", None)
        return TitleGate(GATE_PENDING, "reset" if stored else "not-started")
    if not _chapter_titles_current(state, _chapter_titles_identity(ep, chapters, ids)):
        return TitleGate(GATE_PENDING, "reset")
    if state.get("status") != "completed":
        return TitleGate(GATE_PENDING, "in-flight")
    if state.get("locator_version") != LOCATOR_VERSION:
        # A newer agenda locator will reopen this meeting's untitled chapters (review/62
        # §14.29): wait for it rather than encode now and rewrite the tag later.
        return TitleGate(GATE_PENDING, "reopen")
    titles: dict[str, str] = {}
    sources: dict[str, str] = {}
    stored_titles = state.get("titles") or {}
    fallbacks = set(state.get("provider_fallbacks") or ())
    abstained = set(state.get("abstained") or ())
    used: set[str] = set()
    for chapter, cid in zip(chapters, ids, strict=True):
        short = _valid_short(stored_titles.get(cid))
        if short is None:
            # Every model failed or declined this chapter, or its short title is unusable: the
            # provider's own title, title-cased and clipped to 45 characters (§14.19).
            short = _valid_short({"short": fallback_short_title(str(chapter.get("title") or ""))})
            if short is None:
                return TitleGate(GATE_UNTITLED, "no-provider-title")
            if cid in fallbacks:
                used.add("provider-fallbacks")
                sources[cid] = TITLE_SOURCE_PROVIDER_FALLBACK
            elif cid in abstained:
                used.add("abstained")
                sources[cid] = TITLE_SOURCE_ABSTAINED
            else:
                used.add("short-title")
                sources[cid] = TITLE_SOURCE_INVALID_SHORT
        elif POSITION_ONLY.match(clean_title(short)):
            sources[cid] = TITLE_SOURCE_POSITION_ONLY
        elif (stored_titles.get(cid) or {}).get("match") == "transcript":
            sources[cid] = TITLE_SOURCE_TRANSCRIPT
        else:
            sources[cid] = TITLE_SOURCE_LLM
        titles[cid] = short
    return TitleGate(GATE_FINISHED, ",".join(sorted(used)), titles=titles, sources=sources)


# ---------------------------------------------------------------------------------------------
# The chapter plan (§13.4 C4 layout)
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SlideArt:
    """One slide on the served clock, with its square art (step (d) supplies these)."""

    start: float
    end: float
    url: str
    data: bytes = b""
    mime: str = "image/jpeg"
    digest: str = ""  # stable identity when the bytes are not loaded yet (see ``slide_art``)
    ref: Any = field(default=None, compare=False, repr=False)  # the ``slide_art.SlideRef``


@dataclass(frozen=True)
class PlanEntry:
    element_id: str
    start_ms: int
    end_ms: int
    title: str
    toc: bool
    img: str | None = None
    img_sha: str | None = None

    def to_dict(self) -> dict:
        out = {
            "id": self.element_id,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "title": self.title,
            "toc": self.toc,
        }
        if self.img:
            out["img"] = self.img
            out["img_sha"] = self.img_sha
        return out

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PlanEntry:
        return cls(
            element_id=str(raw["id"]),
            start_ms=int(raw["start_ms"]),
            end_ms=int(raw["end_ms"]),
            title=str(raw["title"]),
            toc=bool(raw.get("toc", True)),
            img=raw.get("img") or None,
            img_sha=raw.get("img_sha") or None,
        )


def build_plan(
    ep: Any,
    titles: Mapping[str, str],
    duration_seconds: float,
    slides: Sequence[SlideArt] = (),
) -> list[PlanEntry]:
    """Agenda chapters and nested slide entries, in start order.

    - Agenda chapters start on whole seconds (the JSON's resolution, so the two agree); the first
      starts at 0, and two chapters on the same second keep the first. Each runs to the next
      agenda chapter's start, the last to the end of the audio, and all are in the CTOC.
    - The slide showing at an agenda chapter's start is that chapter's art. Every later slide in
      the chapter is a nested entry outside the CTOC, titled ``<agenda title> - s<n>`` with ``n``
      from 2, ending at the next slide change or the chapter's end.
    """
    from citypods.stages import _chapter_title_rows

    chapters, ids = _chapter_title_rows(ep)
    duration_ms = int(round(float(duration_seconds) * 1000))
    rows: list[tuple[int, str]] = []
    for chapter, cid in sorted(
        zip(chapters, ids, strict=True), key=lambda pair: float(pair[0].get("start") or 0)
    ):
        start_ms = 0 if not rows else int(round(float(chapter.get("start") or 0))) * 1000
        if start_ms >= duration_ms or (rows and start_ms <= rows[-1][0]):
            continue
        rows.append((start_ms, titles[cid]))
    if not rows:
        return []
    art = sorted(
        (s for s in slides if (s.data or s.digest) and s.url and s.end > s.start),
        key=lambda s: s.start,
    )
    plan: list[PlanEntry] = []
    for index, (start_ms, title) in enumerate(rows):
        end_ms = rows[index + 1][0] if index + 1 < len(rows) else duration_ms
        cover = None
        nested: list[SlideArt] = []
        for slide in art:
            s_ms, e_ms = int(round(slide.start * 1000)), int(round(slide.end * 1000))
            if s_ms <= start_ms + SLIDE_MATCH_MS and e_ms > start_ms:
                cover = slide  # the latest slide on screen at the chapter's start
            elif start_ms + SLIDE_MATCH_MS < s_ms < end_ms:
                nested.append(slide)
        element = f"ch{index}"
        plan.append(
            PlanEntry(
                element,
                start_ms,
                end_ms,
                title,
                True,
                cover.url if cover else None,
                _art_id(cover) if cover else None,
            )
        )
        for n, slide in enumerate(nested, start=2):
            s_ms = int(round(slide.start * 1000))
            e_ms = int(round(nested[n - 1].start * 1000)) if n - 1 < len(nested) else end_ms
            if e_ms <= s_ms:
                continue
            plan.append(
                PlanEntry(
                    f"{element}s{n}",
                    s_ms,
                    min(e_ms, end_ms),
                    f"{title} - s{n}",
                    False,
                    slide.url,
                    _art_id(slide),
                )
            )
    return plan


def _art_id(slide: SlideArt) -> str:
    return slide.digest or _sha(slide.data)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _normalize_encoder(encoder: str) -> str:
    value = str(encoder).strip().lower()
    if value not in MP3_ENCODERS:
        raise ValueError(f"unknown MP3 encoder {encoder!r}")
    return value


def _normalize_kbps(kbps: int) -> int:
    try:
        value = int(kbps)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid MP3 bitrate {kbps!r}") from exc
    if value <= 0:
        raise ValueError(f"invalid MP3 bitrate {kbps!r}")
    return value


def _stored_mp3_format(embedded: Mapping[str, Any]) -> tuple[str, int]:
    """Encoder and bitrate of a stored MP3. Legacy records predate both fields; production
    chaptered MP3s before them were always stock LAME at 96 kbps (``audio_max_kbps``).
    Explicit stored values are kept as-is so an invalid one is reported, never defaulted."""
    raw_encoder = embedded.get("encoder")
    encoder = DEFAULT_MP3_ENCODER if raw_encoder is None else str(raw_encoder)
    raw_kbps = embedded.get("kbps")
    if raw_kbps is None:
        kbps = DEFAULT_MP3_KBPS
    else:
        try:
            kbps = int(raw_kbps)
        except (TypeError, ValueError):
            kbps = -1
    return encoder, kbps


def chapter_set_hash(
    plan: Sequence[PlanEntry],
    encoder: str = DEFAULT_MP3_ENCODER,
    kbps: int = DEFAULT_MP3_KBPS,
) -> str:
    """Identity of a plan: the MP3's key suffix, and what decides a tag rewrite.

    The default LAME encoder at 96 kbps keeps the original payload so existing keys stay valid.
    A non-default encoder or bitrate is folded into the hash, so FLAME or resized MP3s get their
    own keys and old files keep serving until the replacement is uploaded.
    """
    encoder = _normalize_encoder(encoder)
    kbps = _normalize_kbps(kbps)
    payload: list[Any] = [RENDERER_VERSION, [entry.to_dict() for entry in plan]]
    if encoder != DEFAULT_MP3_ENCODER or kbps != DEFAULT_MP3_KBPS:
        payload.append({"encoder": encoder, "kbps": kbps})
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def id3_tag(plan: Sequence[PlanEntry], images: Mapping[str, SlideArt] | None = None) -> bytes:
    """The ID3 tag for ``plan``. ``images`` maps an image sha to its art (APIC where present)."""
    images = images or {}
    return build_tag(
        Id3Chapter(
            element_id=entry.element_id,
            start_ms=entry.start_ms,
            end_ms=entry.end_ms,
            title=entry.title,
            image=(
                Id3Image(images[entry.img_sha].data, images[entry.img_sha].mime)
                if entry.img_sha in images
                else None
            ),
            in_toc=entry.toc,
        )
        for entry in plan
    )


# ---------------------------------------------------------------------------------------------
# Serving: the stored plan of the MP3 being served
# ---------------------------------------------------------------------------------------------


def served_plan(ep: Any) -> list[PlanEntry]:
    """The chapter plan embedded in the episode's current MP3, or [] when it has none.

    The MP3 serves only while it was made from the episode's current M4A: across a title reset
    it keeps serving, but a new M4A (new audio, or new provider chapters) falls back to the M4A
    until its titles finish and a new MP3 is made from it.
    """
    embedded = getattr(ep, "embedded_audio", None) or {}
    if not embedded.get("url") or not isinstance(embedded.get("chapters"), list):
        return []
    if embedded.get("source_key") != getattr(ep, "audio_key", None):
        return []
    try:
        return [PlanEntry.from_dict(raw) for raw in embedded["chapters"]]
    except (KeyError, TypeError, ValueError):
        return []


def _seconds(ms: int) -> int | float:
    return ms // 1000 if ms % 1000 == 0 else round(ms / 1000, 3)


def chapters_json(plan: Sequence[PlanEntry]) -> str:
    """The ``<podcast:chapters>`` document: agenda chapters only (no ``toc: false`` entries)."""
    chapters = []
    for entry in plan:
        if not entry.toc:
            continue
        item: dict[str, Any] = {
            "startTime": _seconds(entry.start_ms),
            "endTime": _seconds(entry.end_ms),
            "title": entry.title,
        }
        if entry.img:
            item["img"] = entry.img
        chapters.append(item)
    return json.dumps({"version": "1.2.0", "chapters": chapters}, indent=2) + "\n"


def _hms(ms: int) -> str:
    hours, rem = divmod(ms // 1000, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}"


def toc_lines(plan: Sequence[PlanEntry]) -> list[str]:
    """``H:MM:SS Title`` per agenda chapter; never a slide entry. Empty below three chapters."""
    lines = [f"{_hms(entry.start_ms)} {entry.title}" for entry in plan if entry.toc]
    return lines if len(lines) >= MIN_TOC_ENTRIES else []


def toc_html(plan: Sequence[PlanEntry]) -> str:
    lines = toc_lines(plan)
    if not lines:
        return ""
    return "<p><strong>Chapters</strong></p><p>" + "<br>".join(escape(x) for x in lines) + "</p>"


def toc_text(plan: Sequence[PlanEntry]) -> str:
    lines = toc_lines(plan)
    return "Chapters:\n" + "\n".join(lines) if lines else ""


# ---------------------------------------------------------------------------------------------
# The MP3 step
# ---------------------------------------------------------------------------------------------


@dataclass
class EmbedStats:
    transcoded: int = 0
    retagged: int = 0
    current: int = 0
    bytes_written: int = 0
    gate: dict[str, int] = field(default_factory=dict)
    deferred: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def defer(self, reason: str) -> None:
        self.deferred[reason] = self.deferred.get(reason, 0) + 1


def mp3_key(audio_key: str, chapter_set: str) -> str:
    stem = audio_key[:-4] if audio_key.endswith(".m4a") else audio_key
    return f"{stem}-ch{chapter_set}.mp3"


def transcode_args(
    binary: str,
    src: Path,
    dest: Path,
    kbps: int,
    encoder: str = DEFAULT_MP3_ENCODER,
) -> list[str]:
    """M4A to MP3 with no metadata: the ID3 tag is written by :func:`id3_tag`, not ffmpeg.

    ``encoder="flame"`` passes FFmpeg's opt-in ``-flame 1`` flag; it requires an ffmpeg built
    with the FLAME patch. The default stock-LAME command is unchanged.
    """
    encoder = _normalize_encoder(encoder)
    args = [
        binary,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src),
        "-map",
        "0:a:0",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-c:a",
        "libmp3lame",
        "-b:a",
        f"{kbps}k",
        "-ac",
        "1",
    ]
    if encoder == MP3_ENCODER_FLAME:
        args.extend(["-flame", "1"])
    args.extend(["-id3v2_version", "0", "-write_id3v1", "0", str(dest)])
    return args


Runner = Callable[[list[str], float], None]
Prober = Callable[[Path], float | None]


# A transcode may start just before the audio window closes, so its limit has to fit in the step's
# tail. Production averaged about 32x realtime per thread (2026-12-25, 1,547 audio hours), so
# 12x leaves room for a slow one; a FLAME encode that hangs would otherwise run for hours.
TRANSCODE_TIMEOUT_MIN_SECONDS = 20 * 60.0
TRANSCODE_TIMEOUT_MAX_SECONDS = 100 * 60.0
TRANSCODE_TIMEOUT_MIN_SPEED = 12.0


def transcode_timeout_seconds(duration_seconds: float | None) -> float:
    """Wall-clock limit for one M4A to MP3 transcode; the maximum when the length is unknown."""
    if not duration_seconds or duration_seconds <= 0:
        return TRANSCODE_TIMEOUT_MAX_SECONDS
    scaled = duration_seconds / TRANSCODE_TIMEOUT_MIN_SPEED
    return min(max(scaled, TRANSCODE_TIMEOUT_MIN_SECONDS), TRANSCODE_TIMEOUT_MAX_SECONDS)


def _run(cmd: list[str], timeout: float) -> None:
    subprocess.run(cmd, check=True, capture_output=True, timeout=timeout)


def _recently_failed(embedded: Mapping[str, Any], target: str, now: datetime) -> bool:
    failed = embedded.get("failed") or {}
    if failed.get("target") != target:
        return False
    try:
        return now - datetime.fromisoformat(str(failed.get("at"))) < RETRY_AFTER
    except ValueError:
        return False


def slide_art_refs(ep: Any) -> list[SlideArt]:
    """The episode's slides that get square art, by identity only: nothing is fetched or drawn."""
    from citypods.slide_art import slide_refs

    return [
        SlideArt(r.start, r.end, r.art_url, b"", "image/jpeg", r.digest, r) for r in slide_refs(ep)
    ]


def _loaded_art(
    ep: Any,
    titles: Mapping[str, str],
    duration_seconds: float,
    slides: Sequence[SlideArt],
    art_data: Callable[[SlideArt, Path], bytes | None] | None,
    workdir: str,
) -> list[SlideArt]:
    """The slides the plan uses, with their bytes; one that cannot be loaded is left out."""
    used = {e.img_sha for e in build_plan(ep, titles, duration_seconds, slides) if e.img_sha}
    loaded: dict[str, bytes] = {}
    for slide in slides:
        art_id = _art_id(slide)
        if art_id not in used or art_id in loaded:
            continue
        data = slide.data or (art_data(slide, Path(workdir)) if art_data is not None else None)
        if data:
            loaded[art_id] = data
    # Each occurrence keeps its own interval; the bytes of a repeated slide are loaded once.
    return [replace(s, data=loaded[_art_id(s)]) for s in slides if _art_id(s) in loaded]


def episode_needs_embedded_audio(
    ep: Any,
    art_for: Callable[[Any], Sequence[SlideArt]] | None = None,
    encoder: str = DEFAULT_MP3_ENCODER,
    kbps: int = DEFAULT_MP3_KBPS,
) -> bool:
    """Whether the MP3 step has work for this episode: finished titles, no MP3 matching them.

    The audio stage's own completion marker only covers the M4A, so a run that skips clean
    episodes would never admit one whose titles finished (or were reset) after its M4A was made.
    A recent failure still counts: the step itself defers it, which costs nothing.
    """
    gate = title_gate(ep)
    if not gate.eligible or not getattr(ep, "audio_key", None):
        return False
    embedded = dict(getattr(ep, "embedded_audio", None) or {})
    if embedded.get("source_key") != ep.audio_key or not embedded.get("key"):
        return True
    try:
        duration = float(embedded["duration_ms"]) / 1000
    except (KeyError, TypeError, ValueError):
        return True
    slides = list(art_for(ep)) if art_for is not None else []
    plan = build_plan(ep, gate.titles, duration, slides)
    return embedded.get("key") != mp3_key(ep.audio_key, chapter_set_hash(plan, encoder, kbps))


def materialize_embedded_audio(
    episodes: Sequence[Any],
    *,
    storage: Any,
    ffmpeg_binary: str,
    kbps: int,
    probe: Prober,
    run: Runner = _run,
    art_for: Callable[[Any], Sequence[SlideArt]] | None = None,
    stop: Callable[[], bool] | None = None,
    reserve: Callable[[], bool] | None = None,
    release: Callable[[], None] | None = None,
    max_per_run: int | None = None,
    m4a_current: Callable[[Any], bool] | None = None,
    present: Callable[[str], bool] | None = None,
    art_data: Callable[[SlideArt, Path], bytes | None] | None = None,
    now: datetime | None = None,
    encoder: str = DEFAULT_MP3_ENCODER,
) -> EmbedStats:
    """Give each gated, hosted episode an MP3 whose ID3 chapters match its finished titles.

    Newest first. An episode that is not eligible keeps whatever it serves today (its M4A, or an
    MP3 already made from earlier titles over the same M4A). Uploads (transcodes and tag
    rewrites) are what the backfill meters: ``reserve`` takes one from a run-wide budget and
    ``release`` returns it when the loop finds no upload is needed; ``max_per_run`` is a per-call
    cap for callers without one. ``m4a_current`` rejects an M4A
    left over from an older recipe, whose clock the current chapters may not match.
    ``present`` checks that a recorded MP3 still exists in storage; one that has gone missing is
    not current and is made again from the M4A. ``art_data`` supplies the bytes of a slide that
    ``art_for`` returned by identity only; a slide it cannot supply is left out of the chapters.
    ``encoder`` and ``kbps`` choose the MP3 encoder (stock LAME or FLAME) and bitrate; both are
    stored in the record and fold into the key when they differ from LAME at 96 kbps.
    """
    encoder = _normalize_encoder(encoder)
    kbps = _normalize_kbps(kbps)
    stats = EmbedStats()
    now = now or datetime.now(UTC)
    uploads = 0
    for ep in sorted(episodes, key=lambda e: e.published, reverse=True):
        gate = title_gate(ep)
        stats.gate[gate.status] = stats.gate.get(gate.status, 0) + 1
        if not gate.eligible:
            continue
        if not ep.audio_key or not ep.hosted_audio_url or ep.materialize_error:
            stats.defer("no-hosted-m4a")
            continue
        if m4a_current is not None and not m4a_current(ep):
            stats.defer("stale-m4a")
            continue
        embedded = dict(getattr(ep, "embedded_audio", None) or {})
        slides = list(art_for(ep)) if art_for is not None else []
        planned_slides = slides
        stored_encoder, stored_kbps = _stored_mp3_format(embedded)
        same_audio = (
            embedded.get("source_key") == ep.audio_key
            and bool(embedded.get("key"))
            and stored_encoder == encoder
            and stored_kbps == kbps
        )
        expected_art: set[str] = set()
        if same_audio:
            plan = build_plan(ep, gate.titles, embedded["duration_ms"] / 1000, slides)
            expected_art = {entry.img_sha for entry in plan if entry.img_sha}
            target = mp3_key(ep.audio_key, chapter_set_hash(plan, encoder, kbps))
            if embedded.get("key") == target and (present is None or present(target)):
                if "art_unavailable" in embedded:
                    embedded.pop("art_unavailable", None)
                    ep.embedded_audio = embedded
                stats.current += 1
                continue
        else:
            target = f"{ep.audio_key}#transcode"
            if encoder != DEFAULT_MP3_ENCODER or kbps != DEFAULT_MP3_KBPS:
                target = f"{target}:{encoder}:{kbps}"
        if _recently_failed(embedded, target, now):
            stats.defer("recent-failure")
            continue
        if stop is not None and stop():
            stats.defer("stop-signal")
            continue
        if (max_per_run is not None and uploads >= max_per_run) or (
            reserve is not None and not reserve()
        ):
            stats.defer("run-cap")
            continue
        uploads += 1
        label = ep.uid or ep.guid
        try:
            with tempfile.TemporaryDirectory() as tmp:
                audio = Path(tmp) / "audio.mp3"
                # A stored MP3 that has gone missing is made again from the M4A.
                if same_audio and storage.get_file(embedded["key"], audio):
                    duration_ms = int(embedded["duration_ms"])
                else:
                    same_audio = False
                    src = Path(tmp) / "audio.m4a"
                    if not storage.get_file(ep.audio_key, src):
                        raise OSError(f"hosted M4A {ep.audio_key} is missing")
                    run(
                        transcode_args(ffmpeg_binary, src, audio, kbps, encoder=encoder),
                        transcode_timeout_seconds(
                            ep.served_duration_seconds or ep.audio_duration_served
                        ),
                    )
                    probed = probe(audio)
                    if not probed or probed <= 0:
                        raise OSError("transcoded MP3 has no duration")
                    duration_ms = int(round(probed * 1000))
                slides = _loaded_art(ep, gate.titles, duration_ms / 1000, slides, art_data, tmp)
                plan = build_plan(ep, gate.titles, duration_ms / 1000, slides)
                if not plan:
                    raise ValueError("no chapters to embed")
                images = {_art_id(s): s for s in slides if s.data}
                out = Path(tmp) / "out.mp3"
                out.write_bytes(replace_tag(audio.read_bytes(), id3_tag(plan, images)))
                key = mp3_key(ep.audio_key, chapter_set_hash(plan, encoder, kbps))
                if same_audio and key == embedded.get("key"):
                    # A slide's art could not be loaded and the rest of the plan is what the
                    # stored MP3 already has: nothing to upload, so return the metered slot and
                    # wait for the art without recording a 24-hour failure.
                    uploads -= 1
                    if release is not None:
                        release()
                    if expected_art <= set(images):
                        if "art_unavailable" in embedded:
                            embedded.pop("art_unavailable", None)
                            ep.embedded_audio = embedded
                        stats.current += 1
                    else:
                        from citypods.slides import slides_repair_token

                        missing = sorted(
                            {
                                str(getattr(slide.ref, "source_key", "") or "")
                                for slide in planned_slides
                                if _art_id(slide) not in images
                            }
                            - {""}
                        )
                        embedded["art_unavailable"] = {
                            "at": now.isoformat(),
                            "slides_token": slides_repair_token(ep),
                            "keys": missing,
                        }
                        ep.embedded_audio = embedded
                        stats.defer("art-unavailable")
                    continue
                url = storage.put_file(key, out, MP3_CONTENT_TYPE)
                size = out.stat().st_size
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            # A TimeoutExpired message leads with the whole command, which the cut would keep
            # instead of the reason.
            reason = (
                f"transcode timed out after {exc.timeout:.0f}s"
                if isinstance(exc, subprocess.TimeoutExpired)
                else str(exc)[:300]
            )
            embedded["failed"] = {"target": target, "at": now.isoformat(), "error": reason}
            ep.embedded_audio = embedded
            stats.errors.append(f"{label}: embedded chapters: {exc}")
            continue
        ep.embedded_audio = {
            "format": "mp3",
            "key": key,
            "url": url,
            "bytes": size,
            "duration_ms": duration_ms,
            "source_key": ep.audio_key,
            "chapter_set": chapter_set_hash(plan, encoder, kbps),
            "renderer_version": RENDERER_VERSION,
            "encoder": encoder,
            "kbps": kbps,
            "chapters": [entry.to_dict() for entry in plan],
            "encoded_at": now.isoformat(),
        }
        stats.bytes_written += size
        if same_audio:
            stats.retagged += 1
        else:
            stats.transcoded += 1
    return stats


# ---------------------------------------------------------------------------------------------
# Status (/admin/status)
# ---------------------------------------------------------------------------------------------


def status_counts(episodes: Sequence[Any]) -> dict:
    """Gate states and MP3 coverage over the episodes the gate applies to, plus chapter-level
    title sources over finished episodes (review/62 §14.30 item 6), so a rise in provider-title
    fallbacks or position-only titles shows even while every episode still finishes. Also
    reports the served MP3 encoder/bitrate mix (``mp3_by_format``, e.g. ``flame:64``), so the
    FLAME 64 kbps rollout is visible without scanning episode records."""
    by_gate: dict[str, int] = {}
    reasons: dict[str, int] = {}
    by_source: dict[str, int] = {}
    by_format: dict[str, int] = {}
    on_mp3 = 0
    awaiting_retag = 0
    for ep in episodes:
        gate = title_gate(ep)
        if gate.status == GATE_NOT_APPLICABLE:
            continue
        by_gate[gate.status] = by_gate.get(gate.status, 0) + 1
        if gate.reason:
            key = f"{gate.status}:{gate.reason}"
            reasons[key] = reasons.get(key, 0) + 1
        for source in gate.sources.values():
            by_source[source] = by_source.get(source, 0) + 1
        if served_plan(ep):
            on_mp3 += 1
            embedded = dict(getattr(ep, "embedded_audio", None) or {})
            encoder, kbps = _stored_mp3_format(embedded)
            fmt = f"{encoder}:{kbps}"
            by_format[fmt] = by_format.get(fmt, 0) + 1
            if not gate.eligible:
                awaiting_retag += 1
    return {
        "by_gate": dict(sorted(by_gate.items())),
        "by_reason": dict(sorted(reasons.items())),
        "on_mp3": on_mp3,
        "mp3_awaiting_titles": awaiting_retag,
        "mp3_by_format": dict(sorted(by_format.items())),
        "chapter_titles": _title_source_summary(by_source),
    }


def _title_source_summary(by_source: Mapping[str, int]) -> dict:
    total = sum(by_source.values())
    fallback = sum(n for source, n in by_source.items() if source in FALLBACK_TITLE_SOURCES)
    position_only = by_source.get(TITLE_SOURCE_POSITION_ONLY, 0)

    def share(n: int) -> float:
        return round(n / total, 4) if total else 0.0

    return {
        "chapters": total,
        "by_source": dict(sorted(by_source.items())),
        "fallback_share": share(fallback),
        "position_only_share": share(position_only),
    }


# ---------------------------------------------------------------------------------------------
# Sync audit (review/62 §13.1 items 7–8, §13.4, §13.5 step (e))
# ---------------------------------------------------------------------------------------------


def read_id3_tag(storage: Any, key: str) -> bytes | None:
    """Read only the leading ID3v2 tag bytes of ``key`` via byte-range read, or full download."""
    if hasattr(storage, "get_range"):
        head = storage.get_range(key, 0, 9)
        if not head:
            return None
        total = tag_length(head)
        if total <= len(head):
            return head
        return storage.get_range(key, 0, total - 1)
    if hasattr(storage, "get_file"):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "audio.mp3"
            if not storage.get_file(key, dest):
                return None
            with dest.open("rb") as fh:
                head = fh.read(10)
                total = tag_length(head)
                if total <= len(head):
                    return head
                return head + fh.read(total - len(head))
    return None


_CONTENT_SHA = re.compile(r"[0-9a-f]{64}")
_JPEG_MAGIC = b"\xff\xd8"


def _audit_plan_structure(plan: Sequence[PlanEntry]) -> list[str]:
    issues: list[str] = []
    agenda = [e for e in plan if e.toc]
    if not agenda:
        return ["stored plan has no agenda chapters"]
    if agenda[0].start_ms != 0:
        issues.append(f"first agenda chapter starts at {agenda[0].start_ms}ms, expected 0")
    for idx, entry in enumerate(agenda):
        if not (0 < len(entry.title) <= EMBED_TITLE_LIMIT):
            issues.append(f"agenda chapter {entry.element_id} title length invalid")
        if entry.end_ms <= entry.start_ms:
            issues.append(f"agenda chapter {entry.element_id} ends at or before its start")
        if idx + 1 < len(agenda) and entry.end_ms != agenda[idx + 1].start_ms:
            issues.append(
                f"agenda chapter {entry.element_id} ends at {entry.end_ms}ms != "
                f"next start {agenda[idx + 1].start_ms}ms"
            )
    parent: PlanEntry | None = None
    slide_index = 2
    for entry in plan:
        if entry.toc:
            parent = entry
            slide_index = 2
            continue
        if parent is None:
            issues.append(f"slide entry {entry.element_id} precedes any agenda chapter")
            continue
        expected_title = f"{parent.title} - s{slide_index}"
        if entry.title != expected_title:
            issues.append(
                f"slide entry {entry.element_id} title {entry.title!r} != {expected_title!r}"
            )
        if entry.start_ms < parent.start_ms or entry.end_ms > parent.end_ms:
            issues.append(
                f"slide entry {entry.element_id} [{entry.start_ms}, {entry.end_ms}] "
                f"outside parent [{parent.start_ms}, {parent.end_ms}]"
            )
        if not entry.img or not entry.img_sha:
            issues.append(f"slide entry {entry.element_id} is missing image metadata")
        slide_index += 1
    return issues


def _audit_id3(plan: Sequence[PlanEntry], mp3_bytes: bytes) -> list[str]:
    length = tag_length(mp3_bytes)
    if length <= 0 or len(mp3_bytes) < length:
        return ["hosted MP3 has missing or truncated ID3v2 tag"]
    try:
        tag = parse_tag(mp3_bytes)
    except (ValueError, struct.error, UnicodeDecodeError, IndexError) as exc:
        return [f"hosted MP3 has malformed ID3v2 tag: {exc}"]
    issues: list[str] = []
    if tag.toc_flags != 0x03:
        issues.append(f"ID3 CTOC flags {tag.toc_flags:#x} != 0x03")
    expected_toc = [e.element_id for e in plan if e.toc]
    if tag.toc_children != expected_toc:
        issues.append(f"ID3 CTOC children {tag.toc_children} != {expected_toc}")
    if len(tag.chapters) != len(plan):
        issues.append(f"ID3 CHAP count {len(tag.chapters)} != plan count {len(plan)}")
        return issues
    # Bytes seen per art identity: one identity must always carry the same picture.
    art_bytes: dict[str, str] = {}
    for chap, entry in zip(tag.chapters, plan, strict=True):
        if chap["element_id"] != entry.element_id:
            issues.append(f"ID3 CHAP id {chap['element_id']!r} != {entry.element_id!r}")
        if chap["start_ms"] != entry.start_ms or chap["end_ms"] != entry.end_ms:
            issues.append(
                f"ID3 CHAP {entry.element_id} span [{chap['start_ms']}, {chap['end_ms']}] "
                f"!= [{entry.start_ms}, {entry.end_ms}]"
            )
        if chap["title"] != entry.title:
            issues.append(f"ID3 CHAP {entry.element_id} title {chap['title']!r} != {entry.title!r}")
        img = chap["image"]
        if entry.img_sha:
            if img is None:
                issues.append(f"ID3 CHAP {entry.element_id} missing APIC image")
            elif _CONTENT_SHA.fullmatch(entry.img_sha):
                if _sha(img.data) != entry.img_sha:
                    issues.append(f"ID3 CHAP {entry.element_id} APIC image digest mismatch")
            else:
                # Slide art is identified by its recipe and source slide (``slide_art.SlideRef``),
                # not by a hash of its bytes, so the bytes cannot be checked against the plan.
                if not img.data.startswith(_JPEG_MAGIC):
                    issues.append(f"ID3 CHAP {entry.element_id} APIC image is not a JPEG")
                elif art_bytes.setdefault(entry.img_sha, _sha(img.data)) != _sha(img.data):
                    issues.append(f"ID3 CHAP {entry.element_id} APIC image differs for one art id")
        elif img is not None:
            issues.append(f"ID3 CHAP {entry.element_id} carries unexpected APIC image")
    return issues


def audit_episode_sync(
    ep: Any,
    mp3_bytes: bytes | None = None,
    *,
    storage: Any | None = None,
) -> list[str]:
    """Verify ID3 chapters, ``<podcast:chapters>`` JSON and notes TOC agree (review/62 §13.5).

    Returns a list of mismatch descriptions (empty when in sync or no current MP3 is served).
    When ``mp3_bytes`` is omitted and ``storage`` is supplied, reads only the MP3's ID3 tag.
    """
    from citypods.feeds import chapters_json as render_chapters_json
    from citypods.feeds import episode_notes_html

    embedded = getattr(ep, "embedded_audio", None) or {}
    if not isinstance(embedded, Mapping) or not embedded.get("url"):
        return []
    if embedded.get("source_key") != getattr(ep, "audio_key", None):
        return []
    plan = served_plan(ep)
    if not plan:
        return ["stored embedded plan is missing or invalid"]

    issues = _audit_plan_structure(plan)
    stored_encoder, stored_kbps = _stored_mp3_format(embedded)
    try:
        expected_set = chapter_set_hash(plan, stored_encoder, stored_kbps)
    except ValueError:
        issues.append(
            f"stored embedded encoder/bitrate {stored_encoder!r}/{stored_kbps!r} is unknown"
        )
        expected_set = chapter_set_hash(plan)
    if embedded.get("chapter_set") and embedded["chapter_set"] != expected_set:
        issues.append(f"stored chapter_set {embedded['chapter_set']!r} != {expected_set!r}")
    if ep.audio_key and embedded.get("key") != mp3_key(ep.audio_key, expected_set):
        issues.append("stored embedded key does not match current chapter_set")

    agenda = [e for e in plan if e.toc]
    sidecar = json.loads(render_chapters_json(ep, embedded_chapters=True)).get("chapters") or []
    if len(sidecar) != len(agenda):
        issues.append(f"chapters JSON count {len(sidecar)} != agenda count {len(agenda)}")
    else:
        for item, entry in zip(sidecar, agenda, strict=True):
            if "toc" in item:
                issues.append(f"chapters JSON {entry.element_id} unexpectedly includes 'toc'")
            if item.get("title") != entry.title:
                issues.append(
                    f"chapters JSON {entry.element_id} title {item.get('title')!r} != "
                    f"{entry.title!r}"
                )
            if item.get("startTime") != _seconds(entry.start_ms) or (
                item.get("endTime") != _seconds(entry.end_ms)
            ):
                issues.append(f"chapters JSON {entry.element_id} timing mismatch")
            if item.get("img") != entry.img:
                issues.append(f"chapters JSON {entry.element_id} img mismatch")

    expected_toc = (
        [f"{_hms(e.start_ms)} {e.title}" for e in agenda] if len(agenda) >= MIN_TOC_ENTRIES else []
    )
    rendered_toc = toc_text(plan)
    if expected_toc:
        if rendered_toc != "Chapters:\n" + "\n".join(expected_toc):
            issues.append("notes TOC text disagrees with agenda plan")
        notes_html = episode_notes_html(ep, chapter_plan=plan)
        if toc_html(plan) not in notes_html or not all(
            escape(line) in notes_html for line in expected_toc
        ):
            issues.append("notes TOC HTML disagrees with agenda plan")
    elif rendered_toc or toc_html(plan):
        issues.append("notes TOC unexpectedly emitted below minimum entry count")

    tag_bytes = mp3_bytes
    if tag_bytes is None and storage is not None and embedded.get("key"):
        try:
            tag_bytes = read_id3_tag(storage, str(embedded["key"]))
        except Exception as exc:  # noqa: BLE001 -- audit surfaces storage read errors as mismatches
            issues.append(f"failed to read hosted MP3 ID3 tag: {exc}")
            return issues
        if tag_bytes is None:
            issues.append(f"hosted MP3 {embedded['key']!r} is missing or unreadable")
            return issues
    if tag_bytes is not None:
        issues.extend(_audit_id3(plan, tag_bytes))
    return issues
