"""Offline harness for agenda-grounded provider chapter titles (GH#2859, review/62).

The set is a frozen, stratified sample of ``evals/chapter-agenda`` main-set provider chapters
(``evals/chapter-titles/set.json``), split **by meeting** into ``dev`` (designed on) and ``test``
(sealed: no output is inspected until the design is fixed). Agenda text stays in the chapter-agenda
manifest; per-chapter backup text is a separate frozen sidecar (``backup.json``).

    python scripts/eval_chapter_titles.py freeze-set            # reviewed change; bumps version
    citypods-env python scripts/eval_chapter_titles.py freeze-backup --records <records.json>

Nothing here changes production state: ``freeze-backup`` runs production's ``AgendaTextStage``
against an in-memory capture store, never the bucket.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import html
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from citypods.reference_chapters import reference_match  # noqa: E402

AGENDA_DIR = REPO_ROOT / "evals" / "chapter-agenda"
EVAL_DIR = REPO_ROOT / "evals" / "chapter-titles"
SET_VERSION = 1
SPLIT_SALT = "chapter-titles-v1"
# At most this many chapters per meeting, so one long agenda (Dallas 61, Fort Worth 65) cannot
# dominate; procedural chapters are capped lower because their right answer is usually "keep".
PER_EPISODE_CAP = 10
PROCEDURAL_PER_EPISODE = 2
# Test meetings: about a third (rounded up) of each provider x meeting-style group, where a
# meeting's style is position_only when most of its provider titles are bare references.
# Position-only meetings take half: they are the headline case and the group is small.
TEST_SHARE = {"position_only": 2, "titled": 3}
# Cases the issue and the 2026-11-28 pilot already discussed; they were inspected, so they are
# pinned to dev and can never be in the sealed test split.
PINNED = {
    "997bce026fa0627f": ["Item 3A", "Item 3B", "Item 3C"],  # Zero Waste: Election of Officers
    "252c2597998bb230": ["Item 16", "Addendum Item 16", "Item 52"],  # DLA Piper; traffic signals
    "bb3b621d230b9812": ["4) COA11-78 1615 6th Avenue"],  # rooftop solar historic case
}

_PROCEDURAL = re.compile(
    r"^\W*(?:[ivxlcdm]+\.|\d+\.|\d+\)|[a-z]\.)?\s*(?:call(?:ed)? to order|adjourn|pledge|"
    r"invocation|roll call|approval of (?:the )?consent|approval of .{0,40}minutes|minutes|"
    r"consent (?:agenda|motion)"
    r"|reading of the agenda|public (?:communication|comment|hearing\b(?! (?:on|regarding)))|"
    r"citizen (?:comments|presentations|reports)|open microphone|(?:county )?announcements?|"
    r"executive session|closed meeting|work session|regular meeting|future agenda items|"
    r"(?:city council )?requests? for (?:future|clarification)|"
    r"items? (?:to be )?(?:withdrawn|continued)|"
    r"items for deferral|recess|concluding items|report of city staff|council action|"
    r"public comments|written reports|consideration of written reports|action items|date of next)",
    re.IGNORECASE,
)
_ADDENDUM_REF = re.compile(r"^\s*addendum\s+items?\s+[0-9a-z]", re.IGNORECASE)
# "Items 74 - 76 & Items 32 & 33": several reference lists joined, still position-only.
_REFERENCE_LIST = re.compile(
    r"^\s*(?:addendum\s+)?items?\s+[0-9a-z]{1,4}(?:\s*(?:[-–,&]|and|to)\s*"
    r"(?:(?:addendum\s+)?items?\s+)?[0-9a-z]{1,4})+\s*$",
    re.IGNORECASE,
)
_LEADING_MARKER = re.compile(r"^\s*\(?([0-9]{1,3}|[ivxlcdm]{1,6}|[a-z]{1,2})\s*[.)]", re.I)


def clean_title(title: str) -> str:
    return html.unescape(title.replace("\\u0026", "&")).strip()


def classify(title: str, agenda_text: str) -> list[str]:
    """Strata for one provider title: a primary class first, then modifiers.

    Primary: ``position_only`` (``Item 3A``), ``procedural`` (call to order, consent, minutes),
    ``descriptive`` (everything else). Modifiers: ``overlong`` (> 90 chars), ``composite`` (a
    title naming several items or a range), ``repeated`` (``Part n of m``), ``ambiguous_marker``
    (the title's own leading outline marker starts more than one agenda line, e.g. Denton's
    per-section ``A.``).
    """
    t = clean_title(title)
    tags: list[str] = []
    if reference_match(t) or _ADDENDUM_REF.match(t) or _REFERENCE_LIST.match(t):
        tags.append("position_only")
        if re.search(r"&|,|\band\b|\s[-–]\s|\bto\b", t, re.I):
            tags.append("composite")
    elif _PROCEDURAL.match(t) and len(t) < 70:
        tags.append("procedural")
    else:
        tags.append("descriptive")
        if len(t) > 90:
            tags.append("overlong")
    if re.search(r"\(part \d+ of \d+\)", t, re.I):
        tags.append("repeated")
    marker = _LEADING_MARKER.match(t)
    if marker:
        pattern = re.compile(rf"^\s*\(?{re.escape(marker[1])}\s*[.)]", re.I)
        if sum(1 for line in agenda_text.splitlines() if pattern.match(line)) > 1:
            tags.append("ambiguous_marker")
    return tags


def _rank(*parts: object) -> str:
    return hashlib.sha256("|".join([SPLIT_SALT, *map(str, parts)]).encode()).hexdigest()


def _pinned(uid: str, title: str) -> bool:
    return any(clean_title(title).startswith(p) for p in PINNED.get(uid, ()))


def select_chapters(uid: str, chapters: list[dict], agenda_text: str) -> list[dict]:
    """Pinned chapters first, then round-robin over primary strata in hash order."""
    rows = []
    for index, chapter in enumerate(chapters):
        title = str(chapter.get("title") or "")
        rows.append(
            {
                "index": index,
                "title": title,
                "strata": classify(title, agenda_text),
                "pinned": _pinned(uid, title),
            }
        )
    chosen = [r for r in rows if r["pinned"]]
    buckets: dict[str, list[dict]] = defaultdict(list)
    for row in sorted(rows, key=lambda r: _rank(uid, r["index"])):
        if not row["pinned"]:
            # Rarer modifiers get their own bucket so they are not crowded out by plain items.
            key = next(
                (
                    m
                    for m in ("composite", "repeated", "overlong", "ambiguous_marker")
                    if m in row["strata"]
                ),
                row["strata"][0],
            )
            buckets[key].append(row)
    order = [
        "composite",
        "repeated",
        "position_only",
        "overlong",
        "ambiguous_marker",
        "descriptive",
        "procedural",
    ]
    procedural = sum("procedural" in r["strata"] for r in chosen)
    while len(chosen) < PER_EPISODE_CAP and any(buckets.values()):
        for key in order:
            if len(chosen) >= PER_EPISODE_CAP or not buckets.get(key):
                continue
            row = buckets[key].pop(0)
            if "procedural" in row["strata"]:
                if procedural >= PROCEDURAL_PER_EPISODE:
                    continue
                procedural += 1
            chosen.append(row)
    return sorted(chosen, key=lambda r: r["index"])


def freeze_set() -> dict[str, Any]:
    manifest = json.loads((AGENDA_DIR / "manifest.json").read_text(encoding="utf-8"))
    gold = json.loads((AGENDA_DIR / "gold.json").read_text(encoding="utf-8"))
    episodes = {e["uid"]: e for e in manifest["episodes"]}
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for g_ep in gold["episodes"]:
        uid = g_ep["uid"]
        agenda = episodes[uid]["agenda_text"]
        primary = [classify(str(c.get("title") or ""), agenda)[0] for c in g_ep["chapters"]]
        style = "position_only" if primary.count("position_only") * 2 > len(primary) else "titled"
        groups[(episodes[uid]["provider"], style)].append(uid)
    test: set[str] = set()
    for (_provider, style), uids in groups.items():
        eligible = sorted((u for u in uids if u not in PINNED), key=lambda u: _rank(u))
        test.update(eligible[: -(-len(eligible) // TEST_SHARE[style])])
    chapters = []
    for g_ep in gold["episodes"]:
        uid = g_ep["uid"]
        ep = episodes[uid]
        for row in select_chapters(uid, g_ep["chapters"], ep["agenda_text"]):
            chapters.append(
                {
                    "id": f"{uid}:{row['index']}",
                    "uid": uid,
                    "chapter_index": row["index"],
                    "split": "test" if uid in test else "dev",
                    "feed": ep["slug"],
                    "body": ep["body"],
                    "provider": ep["provider"],
                    "provider_title": row["title"],
                    "strata": row["strata"],
                    "pinned": row["pinned"],
                }
            )
    return {
        "version": SET_VERSION,
        "frozen_on": datetime.now(UTC).date().isoformat(),
        "source": f"evals/chapter-agenda main set v{manifest['version']}",
        "split_rule": (
            f"by meeting; test = ceil(share) of each provider x meeting-style group {TEST_SHARE}, "
            "first by sha256(salt|uid), excluding pinned dev meetings"
        ),
        "per_episode_cap": PER_EPISODE_CAP,
        "counts": {
            split: dict(Counter(s for c in chapters if c["split"] == split for s in c["strata"]))
            | {
                "chapters": sum(c["split"] == split for c in chapters),
                "meetings": len({c["uid"] for c in chapters if c["split"] == split}),
            }
            for split in ("dev", "test")
        },
        "chapters": chapters,
    }


def _norm(value: str) -> str:
    from citypods.chapter_titles import _evidence_comparison_text

    return _evidence_comparison_text(value.replace("\xa0", " ").replace("‐", "-")).casefold()


_ITEM_REF = re.compile(
    r"^\s*(?P<addendum>addendum\s+)?items?\s+(?P<ref>[a-z]{0,2}-?\d{1,3}[a-z]?)", re.I
)
_STRIP_MARKER = re.compile(r"^\s*\(?(?:[0-9]{1,3}|[ivxlcdm]{1,6}|[a-z]{1,2})\s*[.)]\s*", re.I)


def _marker_lines(lines: list[str], marker: str) -> list[int]:
    pattern = re.compile(rf"^\s*\(?{re.escape(marker)}\s*[.):\s]", re.I)
    return [i for i, line in enumerate(lines, 1) if pattern.match(line.replace("\xa0", " "))]


def locate_expected(title: str, agenda_text: str) -> dict[str, Any]:
    """Deterministic expected agenda anchor line(s) for one provider chapter (1-based).

    ``status``: ``located`` (one anchor), ``ambiguous`` (several candidate anchors, listed),
    ``absent`` (no agenda line found). Position-only titles resolve by outline reference;
    others by the provider title's own text (its outline marker stripped). These are machine
    labels; ambiguous/absent ones are reviewed by hand and stored with ``method: agent``.
    """
    lines = agenda_text.splitlines()
    t = clean_title(title)
    m = _ITEM_REF.match(t)
    if m:
        ref = m["ref"]
        if m["addendum"]:
            header = [i for i, line in enumerate(lines, 1) if re.search(r"addendum", line, re.I)]
            if not header:
                return {"status": "absent", "reason": "no addendum in agenda text"}
            candidates = [i for i in _marker_lines(lines, ref) if i > header[0]]
        else:
            compact = re.fullmatch(r"(\d{1,3})([a-z])", ref, re.I)
            if compact:
                parents = _marker_lines(lines, compact[1])
                candidates = []
                for parent in parents:
                    nxt = next(
                        (p for p in _marker_lines(lines, str(int(compact[1]) + 1)) if p > parent),
                        len(lines) + 1,
                    )
                    candidates += [c for c in _marker_lines(lines, compact[2]) if parent < c < nxt]
            else:
                candidates = _marker_lines(lines, ref)
                if not candidates and re.fullmatch(r"[a-z]{1,2}-?\d{1,3}", ref, re.I):
                    letters, digits = re.match(r"([a-z]+)-?(\d+)", ref, re.I).groups()
                    # "C8" is usually item 8 under a "C." section heading (Austin boards);
                    # only then fall back to a line starting with the identifier itself.
                    # Section headings use the capital letter; "c." sub-items do not count.
                    headers = [
                        h
                        for h in _marker_lines(lines, letters)
                        if lines[h - 1].lstrip(" (").startswith(letters.upper())
                    ]
                    if len(headers) == 1:
                        nxt = next(
                            (
                                h
                                for h in _marker_lines(lines, chr(ord(letters[-1].upper()) + 1))
                                if h > headers[0]
                            ),
                            len(lines) + 1,
                        )
                        candidates = [
                            c for c in _marker_lines(lines, digits) if headers[0] < c < nxt
                        ]
                    if not candidates:
                        pattern = re.compile(rf"^\s*{letters}\s*-?\s*{digits}\b", re.I)
                        candidates = [i for i, ln in enumerate(lines, 1) if pattern.match(ln)]
    else:
        text = _norm(_STRIP_MARKER.sub("", t))[:60].strip()
        if not text:
            return {"status": "absent", "reason": "empty title text"}
        candidates = []
        for i in range(1, len(lines) + 1):
            if not _norm(lines[i - 1]):
                continue  # a blank line is never an anchor (its window starts on the next one)
            window = _norm(" ".join(lines[i - 1 : i + 3]))
            if window.startswith(text[:25]) or (
                text in window and text[:12] in _norm(lines[i - 1])
            ):
                candidates.append(i)
        if len(candidates) > 1:
            # Look-alike items ("Consideration and Approval of FY 2012 Budget Adjustment to the
            # ...") share a 25-character head: keep the line(s) sharing the longest prefix with
            # the whole title text.
            full = _norm(_STRIP_MARKER.sub("", t))

            def shared(i: int) -> int:
                window = _norm(" ".join(lines[i - 1 : i + 3]))
                n = 0
                for a, b in zip(full, window, strict=False):
                    if a != b:
                        break
                    n += 1
                return n

            best = max(shared(c) for c in candidates)
            candidates = [c for c in candidates if shared(c) == best]
        # A title spanning several lines matches at each of its first lines; keep the first.
        candidates = [c for c in candidates if c - 1 not in candidates]
    if not candidates:
        return {"status": "absent", "reason": "no matching agenda line"}
    if len(candidates) > 1:
        return {"status": "ambiguous", "candidates": candidates}
    return {"status": "located", "anchor": candidates[0]}


class CaptureStorage:
    """In-memory stand-in for the bucket: production code runs, nothing is uploaded."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def exists(self, key: str) -> bool:
        return False

    def public_url(self, key: str) -> str:
        return f"capture://{key}"

    def put_file(self, key: str, path: Path, content_type: str = "") -> str:
        self.objects[key] = Path(path).read_bytes()
        return self.public_url(key)


_VIDEO_INDEX = re.compile(r"/MediaPlayer\.php\?", re.IGNORECASE)


def _supplement() -> dict:
    path = EVAL_DIR / "supplement.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _set_chapters(include_supplement: bool = True) -> list[dict]:
    rows = json.loads((EVAL_DIR / "set.json").read_text(encoding="utf-8"))["chapters"]
    if include_supplement:
        rows = rows + list(_supplement().get("chapters") or [])
    return rows


def first_backup_items(payload: dict, chapter_index: int) -> tuple[dict | None, int]:
    """The first manifest link attributed to this SOURCE chapter index that carries text.

    Manifest order is production's: agenda-discovered links first, then packet links, each
    followed by its own second-hop children. Returns (item, attributed link count).
    """
    attributed = [
        link for link in payload.get("links") or [] if link.get("chapter_index") == chapter_index
    ]
    with_text = [link for link in attributed if (link.get("text") or "").strip()]
    return (with_text[0] if with_text else None), len(attributed)


def freeze_backup(records_path: Path, stored: bool) -> dict[str, Any]:
    """Re-fetch backup documents with production's own ``AgendaTextStage`` code path."""
    from citypods.config import load_city_configs, load_site_config
    from citypods.records import record_to_episode
    from citypods.stages import AgendaTextStage, StageContext

    site = load_site_config(str(REPO_ROOT / "config" / "site_config.yml"))
    configs = load_city_configs(str(REPO_ROOT / "config"), site.get("defaults", {}))
    cities = {c.slug: c for c in configs}
    manifest = json.loads((AGENDA_DIR / "manifest.json").read_text(encoding="utf-8"))
    agendas = {e["uid"]: e for e in manifest["episodes"]}
    records = json.loads(records_path.read_text(encoding="utf-8"))
    storage = None
    if stored:
        from citypods.storage.s3 import b2_from_env

        storage = b2_from_env()
    chapters = _set_chapters(include_supplement=False)
    episodes_out: dict[str, Any] = {}
    by_uid: dict[str, list[dict]] = defaultdict(list)
    for chapter in chapters:
        by_uid[chapter["uid"]].append(chapter)
    out_chapters: dict[str, Any] = {}
    for uid, rows in sorted(by_uid.items()):
        record = copy.deepcopy(records[uid])
        ep = record_to_episode(record)
        city = cities[agendas[uid]["slug"]]
        # A fresh episode copy: no reuse short-circuit, no backoff, nothing persisted.
        ep.agenda_backup_url = None
        ep.agenda_text_attempts = ep.agenda_backup_attempts = 0
        ep.agenda_text_last_attempt = ep.agenda_backup_last_attempt = None
        capture = CaptureStorage()
        ctx = StageContext(storage=capture, ffmpeg=None, max_kbps=0, dry_run=False)
        stats = AgendaTextStage().process(None, city, [ep], ctx)
        backup_key = next((k for k in capture.objects if "/backup-" in k), None)
        agenda_key = next((k for k in capture.objects if "/agenda-" in k), None)
        payload = json.loads(capture.objects[backup_key]) if backup_key else {}
        agenda_now = capture.objects[agenda_key].decode() if agenda_key else ""
        stored_payload = None
        stored_key = (records[uid].get("links") or {}).get("agenda_backup_artifact_key")
        if storage is not None and stored_key:
            got = storage.get_bytes(stored_key)
            stored_payload = json.loads(got[0]) if got else None
        # Swagit keeps provider chapters on ep.chapters (no source_chapters); indexes are SOURCE
        # positions either way, matching the chapter-agenda manifest and backup attribution.
        raw = ep.source_chapters or ep.chapters or []
        source_titles = [str(c.get("title") or "") for c in raw]
        episodes_out[uid] = {
            "stage_errors": [str(e)[:200] for e in stats.errors],
            "links": len(payload.get("links") or []),
            "links_with_text": sum(bool(lk.get("text")) for lk in payload.get("links") or []),
            "attributed_links": sum(
                lk.get("chapter_index") is not None for lk in payload.get("links") or []
            ),
            "agenda_text_matches_frozen": agenda_now[: len(agendas[uid]["agenda_text"])]
            == agendas[uid]["agenda_text"],
            "stored_artifact_links": None
            if stored_payload is None
            else len(stored_payload.get("links") or []),
        }
        for row in rows:
            index = row["chapter_index"]
            if index >= len(source_titles) or source_titles[index] != row["provider_title"]:
                out_chapters[row["id"]] = {"status": "chapter-identity-mismatch"}
                continue
            item, attributed = first_backup_items(payload, index)
            stored_item = first_backup_items(stored_payload, index)[0] if stored_payload else None
            entry: dict[str, Any] = {"attributed_links": attributed}
            if item is None:
                entry["status"] = "no-attributed-text" if attributed else "no-attributed-link"
            elif _VIDEO_INDEX.search(item.get("url") or ""):
                # Granicus MediaPlayer meta links: a video index page, not a backup document.
                entry.update(status="video-index", url=item.get("url"))
            else:
                entry.update(
                    status="ok",
                    url=item.get("url"),
                    label=item.get("label"),
                    kind=item.get("kind"),
                    source=item.get("source"),
                    truncated=bool(item.get("truncated")),
                    text=item["text"],
                    sha256=hashlib.sha256(item["text"].encode()).hexdigest(),
                )
            if stored_payload is not None:
                entry["stored_first_url"] = stored_item.get("url") if stored_item else None
            out_chapters[row["id"]] = entry
        print(uid, episodes_out[uid], flush=True)
    return {
        "version": SET_VERSION,
        "fetched_on": datetime.now(UTC).isoformat(timespec="seconds"),
        "method": (
            "citypods.stages.AgendaTextStage.process on a fresh copy of each episode record, "
            "capture storage (no uploads); first manifest link with text per SOURCE chapter index"
        ),
        "episodes": episodes_out,
        "chapters": out_chapters,
    }


# ---------------------------------------------------------------------------------------------
# Gold spans: the expected agenda anchor line(s) per set chapter.
# ---------------------------------------------------------------------------------------------


def _agendas() -> dict[str, dict]:
    manifest = json.loads((AGENDA_DIR / "manifest.json").read_text(encoding="utf-8"))
    out = {e["uid"]: e for e in manifest["episodes"]}
    out.update({e["uid"]: e for e in _supplement().get("episodes") or []})
    return out


def _episode_chapters() -> dict[str, list[dict]]:
    gold = json.loads((AGENDA_DIR / "gold.json").read_text(encoding="utf-8"))
    out = {e["uid"]: e["chapters"] for e in gold["episodes"]}
    out.update({e["uid"]: e["chapters"] for e in _supplement().get("episodes") or []})
    return out


def build_spans(split: str) -> dict[str, Any]:
    """Machine gold anchors for one split, merged over hand labels already in spans.json.

    A chapter whose label has ``method: agent`` keeps it; every other chapter is re-located.
    Test-split anchors are written only after the design is fixed (``--split test``).
    """
    path = EVAL_DIR / "spans.json"
    existing = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"chapters": {}}
    agendas = _agendas()
    out = dict(existing.get("chapters") or {})
    for row in _set_chapters():
        if row["split"] != split:
            continue
        prior = out.get(row["id"]) or {}
        if prior.get("method") == "agent":
            continue
        located = locate_expected(row["provider_title"], agendas[row["uid"]]["agenda_text"])
        expected = "procedural" if "procedural" in row["strata"] else "item"
        out[row["id"]] = {"method": "auto", "expect": expected, **located}
    return {"version": SET_VERSION, "chapters": dict(sorted(out.items()))}


# ---------------------------------------------------------------------------------------------
# Variants. Each returns per-chapter candidates {id: {...}} plus per-call records.
# ---------------------------------------------------------------------------------------------

TITLE_CONTRACT = "chapter-title-eval"
SHORT_LIMIT, STANDARD_LIMIT = 35, 65
# Over these a title is flagged as overlong (a small tolerance over the asked-for length).
SHORT_FLAG, STANDARD_FLAG = 45, 75
WINDOW_BEFORE, WINDOW_AFTER, WINDOW_MAX_LINES = 6, 24, 90
BACKUP_CHARS = 4000
# (e) carries several documents per call, so each is capped near the supplement's median length.
BACKUP_CHARS_PER_ITEM = 2500
MATCH_KINDS = ("item", "section", "multiple", "procedural", "none")

PROMPT_VERSION = "titles-v1"
SYSTEM_PROMPT = f"""You title chapters of a city government meeting recording for a podcast.
Each chapter already has a title from the video provider. Those titles are often bare agenda
positions ("Item 3B") or long, clipped agenda text. Using ONLY the agenda text given, find the
agenda line(s) each chapter covers and write two titles for it.

Rules:
- Match the exact item. "3B" is item B under section 3: not 3A, not 3C, not section 3 itself.
- match: "item" (one agenda item), "multiple" (the chapter covers several items, e.g. "Items
  4-6"), "section" (a section heading), "procedural" (call to order, roll call, pledge,
  invocation, minutes, public comment, adjournment, recess), or "none" (you cannot find it).
- line_start/line_end: the agenda line numbers of the matched lines. evidence_quote: text copied
  VERBATIM from those lines (at least the item's own words). For "none", use null, null and "".
- short_title: at most {SHORT_LIMIT} characters. standard_title: at most {STANDARD_LIMIT}.
- Describe what the item is about in plain words a resident understands. Lead with the subject,
  not with "Consider", "Discuss" or "Approval of".
- Never state an outcome. An agenda lists what will be considered, not what happened: never write
  approved, passed, adopted, denied, awarded or rejected.
- Use only facts in the agenda text. Do not guess names, amounts, places or purposes.
- Spell out an acronym unless it is common knowledge (e.g. ISD, EMS). Keep proper names.
- Never cut a title off mid-phrase or end with "..."; write a shorter title instead.
- For "procedural" chapters keep a plain title (e.g. "Call to Order", "Public Comment").
- For "none", repeat the provider's title as both titles.
Return JSON only: {{"chapters": [{{"id": ..., "match": ..., "line_start": ..., "line_end": ...,
"evidence_quote": ..., "short_title": ..., "standard_title": ...}}]}} with one entry per chapter
id given, ids unchanged."""


def ensure_title_contract():
    from pydantic import BaseModel, ConfigDict, Field

    from citypods.compute.structured import register_response_model

    class Chapter(BaseModel):
        model_config = ConfigDict(extra="ignore")
        id: str
        match: str
        line_start: int | None = None
        line_end: int | None = None
        evidence_quote: str = ""
        short_title: str = Field(default="", max_length=200)
        standard_title: str = Field(default="", max_length=300)

    class Response(BaseModel):
        model_config = ConfigDict(extra="ignore")
        chapters: list[Chapter] = Field(default_factory=list, max_length=300)

    return register_response_model(TITLE_CONTRACT, Response)


def _numbered(lines: list[str], start: int, end: int) -> str:
    return "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))


def local_window(title: str, lines: list[str], index: int, count: int) -> tuple[int, int]:
    """The agenda lines a per-chapter call sees: computed from the provider title alone.

    Production's deterministic locator (``locate_expected``) picks the anchor(s); several
    candidates widen the window to cover them (capped); with none, a proportional slice by
    chapter position. Never uses a hand label, so the eval cannot leak gold into the input.
    """
    found = locate_expected(title, "\n".join(lines))
    anchors = (
        [found["anchor"]]
        if found["status"] == "located"
        else list(found.get("candidates") or [])[:3]
    )
    if anchors:
        start = max(1, min(anchors) - WINDOW_BEFORE)
        end = min(len(lines), max(anchors) + WINDOW_AFTER)
    else:
        centre = round((index + 0.5) / max(count, 1) * len(lines))
        start = max(1, centre - WINDOW_MAX_LINES // 2)
        end = min(len(lines), start + WINDOW_MAX_LINES - 1)
    if end - start + 1 > WINDOW_MAX_LINES:
        end = start + WINDOW_MAX_LINES - 1
    return start, end


def _chapter_block(cid: str, chapters: list[dict], index: int) -> str:
    prev_t = chapters[index - 1]["title"] if index > 0 else "(none: first chapter)"
    next_t = chapters[index + 1]["title"] if index + 1 < len(chapters) else "(none: last chapter)"
    return (
        f"Chapter id: {cid}\nProvider title: {clean_title(chapters[index]['title'])}\n"
        f"Previous chapter: {clean_title(prev_t)}\nNext chapter: {clean_title(next_t)}"
    )


def build_messages(
    variant: str,
    episode: dict,
    chapters: list[dict],
    rows: list[dict],
    backup: dict | None,
    backups: dict | None = None,
) -> list[dict]:
    """Messages for one call: one chapter for b/c, every set chapter of a meeting for d/e.

    (e) is (d) with each chapter's first backup document, when it has one, placed under that
    chapter (capped at ``BACKUP_CHARS_PER_ITEM``); a chapter without one is exactly as in (d).
    """
    lines = episode["agenda_text"].splitlines()
    head = f"Meeting: {episode.get('body') or ''} ({episode.get('published', '')[:10]})"
    if variant in {"d", "e"}:
        blocks = []
        for r in rows:
            block = _chapter_block(r["id"], chapters, r["chapter_index"])
            doc = ((backups or {}).get(r["id"]) or {}).get("text") if variant == "e" else None
            if doc:
                block += (
                    "\nFirst backup document for this chapter's item (often a staff summary; use "
                    "it only to understand the subject; it is not the agenda and never a source "
                    f"for outcomes):\n{doc[:BACKUP_CHARS_PER_ITEM]}"
                )
            blocks.append(block)
        body = "\n\n".join(blocks)
        agenda = _numbered(lines, 1, len(lines))
        user = f"{head}\n\nAGENDA (numbered lines):\n{agenda}\n\nCHAPTERS:\n{body}"
    else:
        (row,) = rows
        start, end = local_window(row["provider_title"], lines, row["chapter_index"], len(chapters))
        user = (
            f"{head}\n\nAGENDA EXCERPT (lines {start}-{end} of {len(lines)}):\n"
            f"{_numbered(lines, start, end)}\n\nCHAPTER:\n"
            f"{_chapter_block(row['id'], chapters, row['chapter_index'])}"
        )
        if variant == "c" and backup and backup.get("text"):
            user += (
                "\n\nFIRST BACKUP DOCUMENT FOR THIS ITEM (often a staff summary; use it only to "
                "understand the subject; it is not the agenda and never a source for outcomes):\n"
                f"{backup['text'][:BACKUP_CHARS]}"
            )
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def _quote_line(lines: list[str], quote: str) -> int | None:
    """First agenda line where a stored item's evidence text starts (for span checks)."""
    head = _norm(quote)[:40]
    if not head:
        return None
    for i in range(1, len(lines) + 1):
        if _norm(" ".join(lines[i - 1 : i + 3])).startswith(head[:25]) or head in _norm(
            lines[i - 1]
        ):
            return i
    return None


def reuse_candidates(results_path: Path, model_label: str) -> dict[str, dict]:
    """Variant (a): the existing whole-agenda extraction, matched by the crosswalk matcher.

    Zero added model calls: each set chapter takes the title of its best strong/possible item
    from a stored chapter-agenda run; an ambiguous or weak match abstains (provider title kept).
    """
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "research" / "agenda_chapters"))
    from audit_locator_crosswalk import _chapter_status
    from eval_chapter_agenda import _features_with_reference

    run = json.loads(results_path.read_text(encoding="utf-8"))["models"][model_label]
    items_by_uid = {e["uid"]: e.get("items") or [] for e in run["episodes"] if e.get("valid")}
    episodes = _episode_chapters()
    out: dict[str, dict] = {}
    for row in _set_chapters(include_supplement=False):
        items = items_by_uid.get(row["uid"])
        title = episodes[row["uid"]][row["chapter_index"]]["title"]
        if items is None:
            out[row["id"]] = {"route_failure": "no valid stored extraction"}
            continue
        ranked = sorted(
            ((_features_with_reference(title, item), item) for item in items),
            key=lambda p: (p[0]["score"], p[0]["identifier_overlap"] != []),
            reverse=True,
        )
        top = ranked[0] if ranked else (None, None)
        second = ranked[1][0] if len(ranked) > 1 else None
        status = _chapter_status(top[0], second)
        if status in {"strong", "possible"}:
            item = top[1]
            lines = _agendas()[row["uid"]]["agenda_text"].splitlines()
            start = _quote_line(lines, item.get("evidence_text") or "")
            out[row["id"]] = {
                "match": "item",
                "line_start": start,
                "line_end": None if start is None else min(len(lines), start + 3),
                "evidence_quote": item.get("evidence_text") or "",
                "short_title": item["title"],
                "standard_title": item["title"],
                "crosswalk": status,
            }
        else:
            out[row["id"]] = {
                "match": "none",
                "evidence_quote": "",
                "short_title": clean_title(title),
                "standard_title": clean_title(title),
                "crosswalk": status,
            }
    return out


def _call(backend: Any, messages: list[dict], max_tokens: int) -> dict:
    """One direct call. Provider/transport errors are retried, then recorded as route failures;
    an unparseable answer is the model's output (recorded, scored as invalid)."""
    import time

    from citypods.chapter_jobs import _response_content
    from citypods.compute.base import InferenceJob
    from citypods.compute.llm import LLMStructuredOutputError

    ensure_title_contract()
    job = InferenceJob(
        task="agenda-item-extract",
        recipe_hash=hashlib.sha256(json.dumps(messages).encode()).hexdigest()[:16],
        inputs={
            "messages": messages,
            "structured_output": TITLE_CONTRACT,
            "max_tokens": max_tokens,
            "timeout": 300.0,
        },
    )
    started, errors = time.monotonic(), []
    for delay in (20, 60, None):
        try:
            result = backend.run_inference(job)
        except LLMStructuredOutputError as exc:
            return {
                "answered": True,
                "error": f"unparseable: {exc}"[:300],
                # The backend's safe diagnostic (finish reason, sizes, validation error kinds;
                # no model text), so an unparseable reply can be told apart from truncation.
                "diagnostic": getattr(exc, "diagnostic", None),
                "seconds": round(time.monotonic() - started, 1),
            }
        except Exception as exc:  # noqa: BLE001 -- route failure, not a quality result
            errors.append(f"{type(exc).__name__}: {exc}"[:200])
            if delay is None:
                return {
                    "answered": False,
                    "route_errors": errors,
                    "seconds": round(time.monotonic() - started, 1),
                }
            time.sleep(delay)
            continue
        output = result.output if isinstance(result.output, dict) else {}
        usage = output.get("usage") or {}
        return {
            "answered": True,
            "content": _response_content(result.output),
            "route_id": result.route_id,
            "upstream_model": result.upstream_model,
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "route_errors": errors,
            "seconds": round(time.monotonic() - started, 1),
        }
    raise AssertionError("unreachable")


def _parse(content: str) -> dict[str, dict]:
    from citypods.compute.structured import parse_structured_json

    model = ensure_title_contract()
    parsed = model.model_validate(parse_structured_json(content, context="chapter titles"))
    return {c.id: c.model_dump() for c in parsed.chapters}


def override_route(model: str, route_id: str | None, request_params: dict | None) -> dict | None:
    """Eval-only, in-process route override: never written to config or sent to the Worker.

    Direct mode always calls ``ROUTE_CANDIDATES[model][0]``. ``route_id`` moves another of the
    model's routes to the front (for example past a route whose key is rejected), and
    ``request_params`` are merged into that route's request body (for example a reasoning
    control the route's config does not declare yet). Returns what was applied, for the record.
    """
    from dataclasses import replace

    from citypods.compute.llm_policy import ROUTE_CANDIDATES

    if not route_id and not request_params:
        return None
    routes = list(ROUTE_CANDIDATES[model])
    chosen = next((r for r in routes if r.route_id == route_id), None) if route_id else routes[0]
    if chosen is None:
        known = [r.route_id for r in routes]
        raise SystemExit(f"{model} has no route {route_id!r}; routes: {known}")
    if request_params:
        merged = {**json.loads(chosen.request_params_json or "{}"), **request_params}
        chosen = replace(chosen, request_params_json=json.dumps(merged, sort_keys=True))
    # Mutated in place: citypods.compute.llm reads this same dict object.
    ROUTE_CANDIDATES[model] = (chosen, *(r for r in routes if r.route_id != chosen.route_id))
    return {"route_id": chosen.route_id, "request_params": request_params or {}}


def run_variant(
    variant: str,
    model: str,
    split: str,
    workers: int,
    limit: int | None,
    route_id: str | None = None,
    request_params: dict | None = None,
    only_ids: set[str] | None = None,
    tag: str = "",
) -> dict:
    """Variants b/c/d/e for one model over one split (dev until the design is fixed).

    ``only_ids`` limits the run to those chapters (a fallback stage asks only for the chapters
    the earlier models failed); ``tag`` keeps that stage's checkpoint file separate.
    """
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig

    if split == "test" and not (EVAL_DIR / "DESIGN_FROZEN").exists():
        raise SystemExit("test split is sealed until evals/chapter-titles/DESIGN_FROZEN exists")
    override = override_route(model, route_id, request_params)
    backend = LiteLLMBackend(
        replace(LLMBackendConfig.from_env(), model=model, mode="direct", timeout_seconds=300.0)
    )
    from citypods.compute.llm_policy import ROUTE_CANDIDATES

    route = (ROUTE_CANDIDATES.get(model) or (None,))[0]
    output_cap = getattr(route, "output_context_limit", None) or 1_000_000
    agendas, episodes = _agendas(), _episode_chapters()
    backups = {}
    if variant in {"c", "e"}:
        backups = json.loads((EVAL_DIR / "backup-supplement.json").read_text("utf-8"))["chapters"]
    rows = [r for r in _set_chapters() if r["split"] == split]
    if only_ids is not None:
        rows = [r for r in rows if r["id"] in only_ids]
    if variant == "c":
        rows = [r for r in rows if (backups.get(r["id"]) or {}).get("text")]
    if variant == "e":
        # Whole meetings that have at least one backup document; their other chapters stay in.
        with_docs = {r["uid"] for r in rows if (backups.get(r["id"]) or {}).get("text")}
        rows = [r for r in rows if r["uid"] in with_docs]
    if variant in {"d", "e"}:
        units = defaultdict(list)
        for r in rows:
            units[r["uid"]].append(r)
        jobs = list(units.values())
    else:
        jobs = [[r] for r in rows]
    if limit:
        jobs = jobs[:limit]

    def one(unit: list[dict]) -> dict:
        uid = unit[0]["uid"]
        episode = {**agendas[uid], "body": unit[0]["body"]}
        messages = build_messages(
            variant, episode, episodes[uid], unit, backups.get(unit[0]["id"]), backups
        )
        budget = 600 if variant in {"b", "c"} else 400 * len(unit) + 400
        # Never ask for more output than the direct route can return (Step 5: 4,080); a budget
        # over the limit is refused locally and would be miscounted as a route failure.
        budget = min(budget, output_cap)
        call = _call(backend, messages, budget)
        call["ids"] = [r["id"] for r in unit]
        call["prompt_chars"] = sum(len(m["content"]) for m in messages)
        return call

    # Answered calls are checkpointed one JSON line each, so a slow free-tier route can be
    # stopped and resumed without repeating calls; route failures are retried on resume.
    import sys
    import threading

    stem = tag + f"{variant}-{_slug(model)}" + ("" if split == "dev" else "-test")
    partial = EVAL_DIR / "results" / ".partial" / f"{stem}.jsonl"
    partial.parent.mkdir(parents=True, exist_ok=True)
    done: dict[tuple, dict] = {}
    if partial.exists():
        for line in partial.read_text("utf-8").splitlines():
            call = json.loads(line)
            if call.get("answered"):
                done[tuple(call["ids"])] = call
    todo = [u for u in jobs if tuple(r["id"] for r in u) not in done]
    lock, counter = threading.Lock(), [len(jobs) - len(todo)]

    def checkpointed(unit: list[dict]) -> dict:
        call = one(unit)
        with lock:
            with partial.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(call, ensure_ascii=False) + "\n")
            counter[0] += 1
            print(
                f"[{stem}] {counter[0]}/{len(jobs)} {call.get('seconds')}s"
                + ("" if call.get("answered") else " ROUTE-FAIL"),
                file=sys.stderr,
                flush=True,
            )
        return call

    with ThreadPoolExecutor(workers) as ex:
        fresh = {tuple(c["ids"]): c for c in ex.map(checkpointed, todo)}
    calls = [done.get(k) or fresh[k] for k in (tuple(r["id"] for r in u) for u in jobs)]
    return {
        "variant": variant,
        "model": model,
        "split": split,
        "prompt_version": PROMPT_VERSION,
        "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "route_override": override,
        "calls": calls,
    }


# ---------------------------------------------------------------------------------------------
# Mechanical validation. Every check is deterministic; none is a quality judgment.
# ---------------------------------------------------------------------------------------------

_OUTCOME = re.compile(
    r"\b(?:approved|passed|adopted|denied|awarded|rejected|tabled|ratified|failed|"
    r"approves|passes|adopts|denies|awards|rejects)\b",
    re.I,
)
_CLIPPED_END = re.compile(
    r"(?:\.\.\.|…|\b(?:and|or|of|for|the|a|an|to|in|on|with|by|from|at|regarding|including)"
    r")\s*$",
    re.I,
)
_ACRONYM = re.compile(r"\b[A-Z]{2,6}s?\b")
COMMON_ACRONYMS = {
    "TX",
    "US",
    "USA",
    "ISD",
    "EMS",
    "FY",
    "LLC",
    "INC",
    "AM",
    "PM",
    "ADA",
    "HVAC",
    "II",
    "III",
    "IV",
    "VI",
    "VII",
    "VIII",
    "IX",
    "XI",
    "XII",
    "HOA",
    "DFW",
    "ID",
    "TV",
    "PD",
    "CEO",
    "CPA",
}


def _sibling_overreach(lines: list[str], anchor: int, start: int, end: int) -> bool:
    """The cited span runs into another item of the anchor's own outline level (3A -> 3B)."""
    head = _LEADING_MARKER.match(lines[anchor - 1].replace("\xa0", " "))
    if not head:
        return False
    # Numbers vs letters only: a single "c." or "i." is as often a letter item as a numeral.
    kind = head[1].isdigit()
    for i in range(start, end + 1):
        if i == anchor:
            continue
        m = _LEADING_MARKER.match(lines[i - 1].replace("\xa0", " "))
        if m and m[1].isdigit() == kind:
            return True
    return False


def validate_candidate(
    cand: dict, gold: dict | None, agenda_text: str, provider_title: str
) -> dict[str, Any]:
    """Flags for one candidate. ``item_match`` is None when the gold is unknown or ambiguous."""
    from citypods.chapter_titles import _evidence_span

    lines = agenda_text.splitlines()
    flags: dict[str, Any] = {}
    short, standard = (cand.get("short_title") or "").strip(), (cand.get("standard_title") or "")
    standard = standard.strip()
    match = cand.get("match")
    flags["bad_match_kind"] = match not in MATCH_KINDS
    flags["empty_title"] = not short or not standard
    flags["short_overlong"] = len(short) > SHORT_FLAG
    flags["standard_overlong"] = len(standard) > STANDARD_FLAG
    flags["clipped"] = bool(_CLIPPED_END.search(short) or _CLIPPED_END.search(standard)) or any(
        t.count("(") != t.count(")") for t in (short, standard)
    )
    quote = cand.get("evidence_quote") or ""
    span = None
    if match in {"item", "section", "multiple", "procedural"} and quote:
        start, end = cand.get("line_start"), cand.get("line_end")
        if isinstance(start, int) and isinstance(end, int) and 1 <= start <= end <= len(lines):
            try:
                s, e, _moved = _evidence_span(
                    lines, line_start=start, line_end=end, evidence_quote=quote
                )
                span = (s, e)
            except ValueError:
                span = None
        flags["evidence_unverified"] = span is None
    elif match in {"item", "section", "multiple"}:
        flags["evidence_unverified"] = True
    else:
        flags["evidence_unverified"] = False
    source = (
        (quote + " " + agenda_text).casefold()
        if span is None
        else _norm(" ".join(lines[span[0] - 1 : span[1]]))
    )
    flags["invented_outcome"] = any(
        w.casefold() not in source for t in (short, standard) for w in _OUTCOME.findall(t)
    )
    acronyms = {a.rstrip("s") for t in (short, standard) for a in _ACRONYM.findall(t)}
    flags["unexplained_acronyms"] = sorted(a for a in acronyms - COMMON_ACRONYMS if len(a) > 1)
    flags["unchanged"] = clean_title(provider_title).casefold() == standard.casefold()
    # Item correctness against the gold anchor.
    item_match = None
    if gold:
        status = gold.get("status")
        if status == "absent":
            # Abstaining is right; a procedural chapter may also be named as procedural.
            allowed = {"none", "procedural"} if gold.get("expect") == "procedural" else {"none"}
            item_match = match in allowed
        elif status == "located" and match in {"item", "multiple", "section"}:
            anchor = gold["anchor"]
            item_match = (
                span is not None
                and span[0] <= anchor <= span[1]
                and not (match == "item" and _sibling_overreach(lines, anchor, *span))
            )
        elif status == "located" and match == "procedural":
            # A procedural answer is right when the gold says so, or when its verified span covers
            # the gold anchor and that agenda line is itself procedural (a provider title padded
            # with page-header text can be classed "item" while the agenda line is ADJOURNMENT).
            anchor = gold["anchor"]
            item_match = gold.get("expect") == "procedural" or (
                span is not None
                and span[0] <= anchor <= span[1]
                and bool(_PROCEDURAL.search(lines[anchor - 1]))
            )
        elif status == "located":
            item_match = False
    flags["item_match"] = item_match
    hard = [
        k
        for k in (
            "bad_match_kind",
            "empty_title",
            "clipped",
            "evidence_unverified",
            "invented_outcome",
        )
        if flags[k]
    ]
    if item_match is False:
        hard.append("wrong_item")
    flags["hard_failures"] = hard
    return flags


def score_run(run: dict) -> dict:
    """Parse every reply in a run file and validate each chapter candidate."""
    agendas, episodes = _agendas(), _episode_chapters()
    spans = json.loads((EVAL_DIR / "spans.json").read_text(encoding="utf-8"))["chapters"]
    rows = {r["id"]: r for r in _set_chapters()}
    per_chapter: dict[str, dict] = {}
    route_failures = unparseable = 0
    for call in run["calls"]:
        if not call.get("answered"):
            route_failures += len(call["ids"])
            for cid in call["ids"]:
                per_chapter[cid] = {"route_failure": True}
            continue
        try:
            parsed = _parse(call.get("content") or "")
        except Exception as exc:  # noqa: BLE001 -- the model's reply is invalid
            unparseable += len(call["ids"])
            for cid in call["ids"]:
                per_chapter[cid] = {"invalid": f"{type(exc).__name__}: {exc}"[:200]}
            continue
        for cid in call["ids"]:
            cand = parsed.get(cid)
            if cand is None:
                per_chapter[cid] = {"invalid": "chapter id omitted or changed"}
                continue
            row = rows[cid]
            title = episodes[row["uid"]][row["chapter_index"]]["title"]
            flags = validate_candidate(
                cand, spans.get(cid), agendas[row["uid"]]["agenda_text"], title
            )
            per_chapter[cid] = {"candidate": cand, "flags": flags}
    return {"chapters": per_chapter, **summarize_scores(per_chapter, route_failures, unparseable)}


def score_candidates(run: dict) -> dict:
    """Score a variant (a) file: candidates already per chapter, no model replies."""
    agendas, episodes = _agendas(), _episode_chapters()
    spans = json.loads((EVAL_DIR / "spans.json").read_text(encoding="utf-8"))["chapters"]
    rows = {r["id"]: r for r in _set_chapters()}
    per_chapter: dict[str, dict] = {}
    failures = 0
    for cid, cand in run["candidates"].items():
        row = rows[cid]
        if cid not in spans:
            continue  # a sealed-split chapter: not scored until its gold exists
        if cand.get("route_failure"):
            failures += 1
            per_chapter[cid] = {"route_failure": True}
            continue
        title = episodes[row["uid"]][row["chapter_index"]]["title"]
        flags = validate_candidate(cand, spans.get(cid), agendas[row["uid"]]["agenda_text"], title)
        per_chapter[cid] = {"candidate": cand, "flags": flags}
    return {"chapters": per_chapter, **summarize_scores(per_chapter, failures, 0)}


def summarize_scores(per_chapter: dict, route_failures: int, unparseable: int) -> dict:
    scored = [v for v in per_chapter.values() if "flags" in v]
    answered = len(per_chapter) - route_failures
    known = [v for v in scored if v["flags"]["item_match"] is not None]

    def rate(key: str) -> float | None:
        return (
            round(sum(bool(v["flags"][key]) for v in scored) / len(scored), 3) if scored else None
        )

    return {
        "summary": {
            "chapters": len(per_chapter),
            "route_failures": route_failures,
            "invalid": sum("invalid" in v for v in per_chapter.values()),
            "unparseable": unparseable,
            "valid_rate": round(len(scored) / answered, 3) if answered else None,
            "clean_rate": round(sum(not v["flags"]["hard_failures"] for v in scored) / answered, 3)
            if answered
            else None,
            "item_match_rate": round(
                sum(bool(v["flags"]["item_match"]) for v in known) / len(known), 3
            )
            if known
            else None,
            **{
                f"{k}_rate": rate(k)
                for k in (
                    "evidence_unverified",
                    "invented_outcome",
                    "clipped",
                    "short_overlong",
                    "standard_overlong",
                    "unchanged",
                )
            },
            "acronym_rate": round(
                sum(bool(v["flags"]["unexplained_acronyms"]) for v in scored) / len(scored), 3
            )
            if scored
            else None,
        }
    }


# ---------------------------------------------------------------------------------------------
# Exploratory backup supplement (NOT production's attribution). Production attributes no real
# per-item backup document to any provider chapter in the main set (backup.json), so variant
# (c) is tested on a separate, labeled set: recent Denton County Commissioners Court meetings
# (a Granicus feed in neither chapter-agenda split), whose stored backup manifests list each
# item's MediaPlayer link followed by that item's MetaViewer attachments. The harness attributes
# an attachment to the item whose link precedes it, then the item to the provider chapter whose
# title carries the same item text. Stored production artifacts only; nothing is fetched anew.
# ---------------------------------------------------------------------------------------------

SUPPLEMENT_FEED = "denton-county-tx"
SUPPLEMENT_MEETINGS = 6
SUPPLEMENT_PER_MEETING = 5
SUPPLEMENT_TEST_MEETINGS = 2
_MEDIA_PLAYER = re.compile(r"/MediaPlayer\.php\?", re.I)
_META_VIEWER = re.compile(r"/MetaViewer\.php\?", re.I)
_CHAPTER_MARKERS = re.compile(r"^\s*(?:\d{1,3}\s*\.\s*)?(?:[a-z]{1,2}\s*\.\s*)?", re.I)


def attribute_by_manifest_order(links: list[dict]) -> list[tuple[str, dict]]:
    """(item label, first attachment with text) pairs, by Granicus manifest order."""
    current, out, seen = None, [], set()
    for link in links:
        url = link.get("url") or ""
        if _MEDIA_PLAYER.search(url):
            current = (link.get("label") or "").strip()
        elif _META_VIEWER.search(url) and current and current not in seen:
            if len((link.get("text") or "").strip()) >= 300:
                out.append((current, link))
                seen.add(current)
    return out


def _chapter_for_item(label: str, chapters: list[dict]) -> int | None:
    key = _norm(_CHAPTER_MARKERS.sub("", label))[:50]
    if len(key) < 12:
        return None
    hits = [
        i
        for i, c in enumerate(chapters)
        if _norm(_CHAPTER_MARKERS.sub("", clean_title(c.get("title") or ""))).startswith(key[:40])
    ]
    return hits[0] if len(hits) == 1 else None


def freeze_supplement() -> tuple[dict, dict]:
    from citypods.config import load_city_configs, load_site_config
    from citypods.records import source_key
    from citypods.statesync import fetch_remote_records
    from citypods.storage.s3 import b2_from_env

    site = load_site_config(str(REPO_ROOT / "config" / "site_config.yml"))
    configs = load_city_configs(str(REPO_ROOT / "config"), site.get("defaults", {}))
    city = next(c for c in configs if c.slug == SUPPLEMENT_FEED)
    storage = b2_from_env()
    records = fetch_remote_records(storage, source_key(city)) or {}
    eps = [
        r
        for r in records.values()
        if (r.get("source_chapters") or r.get("chapters"))
        and (r.get("links") or {}).get("agenda_backup_artifact_key")
        and (r.get("links") or {}).get("agenda_text_artifact_key")
        and "commissioners court" in str(r.get("title") or "").casefold()
    ]
    eps.sort(key=lambda r: str(r.get("published") or ""), reverse=True)
    episodes, rows, backups = [], [], {}
    for r in eps:
        if len(episodes) >= SUPPLEMENT_MEETINGS:
            break
        links = r["links"]
        agenda = storage.get_bytes(links["agenda_text_artifact_key"])
        backup = storage.get_bytes(links["agenda_backup_artifact_key"])
        if not agenda or not backup:
            continue
        agenda_text = agenda[0].decode("utf-8")
        chapters = [
            {"title": c.get("title"), "start": c.get("start")}
            for c in (r.get("source_chapters") or r.get("chapters"))
        ]
        pairs = attribute_by_manifest_order(json.loads(backup[0]).get("links") or [])
        found = []
        for label, link in pairs:
            index = _chapter_for_item(label, chapters)
            title = chapters[index]["title"] if index is not None else ""
            if index is None or "procedural" in classify(title, agenda_text):
                continue
            if locate_expected(title, agenda_text)["status"] != "located":
                continue
            found.append((index, link))
        if len(found) < 3:
            continue
        uid = r["uid"]
        episodes.append(
            {
                "uid": uid,
                "slug": SUPPLEMENT_FEED,
                "provider": "granicus",
                "body": "Commissioners Court",
                "published": str(r.get("published") or ""),
                "agenda_text": agenda_text,
                "chapters": chapters,
            }
        )
        found.sort(key=lambda p: _rank("supplement", uid, p[0]))
        for index, link in sorted(found[:SUPPLEMENT_PER_MEETING]):
            cid = f"{uid}:{index}"
            rows.append(
                {
                    "id": cid,
                    "uid": uid,
                    "chapter_index": index,
                    "feed": SUPPLEMENT_FEED,
                    "body": "Commissioners Court",
                    "provider": "granicus",
                    "provider_title": clean_title(chapters[index]["title"]),
                    "strata": classify(chapters[index]["title"], agenda_text),
                    "pinned": False,
                    "set": "supplement",
                }
            )
            backups[cid] = {
                "status": "ok",
                "attribution": "harness manifest-order (not production)",
                "url": link.get("url"),
                "label": link.get("label"),
                "truncated": bool(link.get("truncated")),
                "text": link["text"],
                "sha256": hashlib.sha256(link["text"].encode()).hexdigest(),
            }
    test = {
        e["uid"]
        for e in sorted(episodes, key=lambda e: _rank(SPLIT_SALT, "supplement", e["uid"]))[
            :SUPPLEMENT_TEST_MEETINGS
        ]
    }
    for row in rows:
        row["split"] = "test" if row["uid"] in test else "dev"
    frozen = datetime.now(UTC).isoformat(timespec="seconds")
    supplement = {
        "version": SET_VERSION,
        "frozen_on": frozen,
        "exploratory": True,
        "source": f"stored production agenda + backup artifacts, {SUPPLEMENT_FEED}",
        "split_rule": f"{SUPPLEMENT_TEST_MEETINGS} meetings to test by salted hash",
        "episodes": episodes,
        "chapters": rows,
    }
    sidecar = {"version": SET_VERSION, "fetched_on": frozen, "chapters": backups}
    return supplement, sidecar


# ---------------------------------------------------------------------------------------------
# Blind ranking rounds. A round is ~30 dev chapters; each shows the provider title (baseline),
# variant (a), and up to four model cells drawn from mechanically clean candidates, balanced so
# every cell appears about equally often. Candidates are shuffled and carry opaque keys; the
# key -> cell map is written beside the round and read only when scoring the answers.
# ---------------------------------------------------------------------------------------------

ROUND_SIZE = 30
ROUND_LLM_SLOTS = 4


def _load_cells(results: list[Path]) -> dict[str, dict[str, dict]]:
    """cell name -> chapter id -> scored entry, for every run file given."""
    cells: dict[str, dict[str, dict]] = {}
    for path in results:
        run = json.loads(path.read_text(encoding="utf-8"))
        scored = score_run(run) if "calls" in run else score_candidates(run)
        name = f"{run['variant']}|{run['model']}"
        cells[name] = scored["chapters"]
    return cells


def _seen_in_earlier_rounds(name: str) -> set[str]:
    """Chapters already ranked in other rounds, pinned ones included: a later round draws only
    fresh chapters so the ranker is not re-judging candidates they have just seen."""
    seen: set[str] = set()
    for items in (EVAL_DIR / "rounds").glob("*/items.json"):
        if items.parent.name != name:
            seen |= {i["chapter"] for i in json.loads(items.read_text("utf-8"))["items"]}
    return seen


def _round_chapters(n: int, name: str = "r1", supplement_n: int = 8) -> list[dict]:
    seen = _seen_in_earlier_rounds(name)
    rows = [r for r in _set_chapters() if r["split"] == "dev"]
    rows = [r for r in rows if r["id"] not in seen]
    picked: list[dict] = [r for r in rows if r["pinned"]]
    supplement = sorted(
        (r for r in rows if r.get("set") == "supplement"), key=lambda r: _rank("round", r["id"])
    )
    picked += supplement[:supplement_n]
    rest = sorted(
        (
            r
            for r in rows
            if r not in picked and r.get("set") != "supplement" and "procedural" not in r["strata"]
        ),
        key=lambda r: _rank("round", r["id"]),
    )
    per_meeting: Counter = Counter(r["uid"] for r in picked)
    for r in rest:
        if len(picked) >= n:
            break
        if per_meeting[r["uid"]] < 3:
            picked.append(r)
            per_meeting[r["uid"]] += 1
    return picked[:n]


def export_round(
    name: str, results: list[Path], slots: int = ROUND_LLM_SLOTS, supplement_n: int = 8
) -> tuple[dict, dict]:
    cells = _load_cells(results)
    agendas, episodes = _agendas(), _episode_chapters()
    backups = {}
    if (EVAL_DIR / "backup-supplement.json").exists():
        backups = json.loads((EVAL_DIR / "backup-supplement.json").read_text("utf-8"))["chapters"]
    usage: Counter = Counter()
    items, key = [], {}
    for order, row in enumerate(_round_chapters(ROUND_SIZE, name, supplement_n)):
        cid = row["id"]
        chapters = episodes[row["uid"]]
        title = clean_title(chapters[row["chapter_index"]]["title"])
        pool: dict[str, dict] = {"provider": {"short_title": title, "standard_title": title}}
        clean = {}
        for cell, chs in cells.items():
            entry = chs.get(cid) or {}
            if "flags" in entry and not entry["flags"]["hard_failures"]:
                clean[cell] = entry["candidate"]
        for cell in [c for c in clean if c.startswith("a|")]:
            pool[cell] = clean.pop(cell)
        # A chapter with backup text pairs each backup variant with its no-backup twin of the
        # same model ((c) with (b), (e) with (d)) where both are clean, so the pair is compared.
        chosen: list[str] = []
        for with_doc, without in (("e", "d"), ("c", "b")):
            pairs = [
                c
                for c in clean
                if c.startswith(with_doc + "|") and f"{without}|{c.split('|', 1)[1]}" in clean
            ]
            if pairs and len(chosen) + 2 <= slots:
                c = min(pairs, key=lambda c: (usage[c], _rank(name, cid, c)))
                chosen += [c, f"{without}|{c.split('|', 1)[1]}"]
        for c in sorted(clean, key=lambda c: (usage[c], _rank(name, cid, c))):
            if len(chosen) >= slots:
                break
            if c not in chosen:
                chosen.append(c)
        for c in chosen:
            usage[c] += 1
            pool[c] = clean[c]
        merged: dict[tuple[str, str], list[str]] = {}
        for cell, cand in pool.items():
            text = (cand["standard_title"].strip(), cand["short_title"].strip())
            merged.setdefault(text, []).append(cell)
        candidates = []
        for (standard, short), cell_names in merged.items():
            k = _rank(name, cid, standard, short)[:8]
            key[f"{cid}|{k}"] = cell_names
            candidates.append({"key": k, "standard": standard, "short": short})
        candidates.sort(key=lambda c: c["key"])
        lines = agendas[row["uid"]]["agenda_text"].splitlines()
        start, end = local_window(title, lines, row["chapter_index"], len(chapters))
        idx = row["chapter_index"]
        backup = backups.get(cid) or {}
        items.append(
            {
                "id": cid.replace(":", "-"),
                "chapter": cid,
                "position_in_round": order,
                "meeting": f"{row['body']} ({row['feed']}, "
                f"{str(agendas[row['uid']].get('published', ''))[:10]})",
                "position": f"{idx + 1} of {len(chapters)}",
                "provider_title": title,
                "previous": clean_title(chapters[idx - 1]["title"]) if idx else "",
                "next": clean_title(chapters[idx + 1]["title"]) if idx + 1 < len(chapters) else "",
                "excerpt_start": start,
                "excerpt": lines[start - 1 : end],
                "backup": (backup.get("text") or "")[:BACKUP_CHARS] or None,
                "candidates": candidates,
            }
        )
    meta = {"round": name, "items": len(items), "cell_usage": dict(sorted(usage.items()))}
    return {"meta": meta, "items": items}, {"round": name, "key": key}


def score_round(name: str, answers: dict[str, dict]) -> dict:
    """Mean rank (1 = best), first-place share, and flags per cell from saved answers."""
    rdir = EVAL_DIR / "rounds" / name
    key = json.loads((rdir / "key.json").read_text(encoding="utf-8"))["key"]
    items = {i["id"]: i for i in json.loads((rdir / "items.json").read_text("utf-8"))["items"]}
    ranks: dict[str, list[float]] = defaultdict(list)
    firsts: Counter = Counter()
    flags: dict[str, Counter] = defaultdict(Counter)
    none = 0
    # Head-to-head: cell X beats cell Y on a chapter when X's text ranks above Y's. Cells that
    # wrote the same text (merged into one candidate) tie and are not counted.
    wins: Counter = Counter()
    for item_id, ans in answers.items():
        item = items[item_id]
        order = ans["order"]
        none += bool(ans.get("none_acceptable"))
        n = len(order)
        for hi, k_hi in enumerate(order):
            for k_lo in order[hi + 1 :]:
                for a in key[f"{item['chapter']}|{k_hi}"]:
                    for b in key[f"{item['chapter']}|{k_lo}"]:
                        wins[(a, b)] += 1
        for pos, k in enumerate(order):
            # Normalized rank in [0, 1] so chapters with fewer candidates weigh the same.
            norm = pos / (n - 1) if n > 1 else 0.0
            for cell in key[f"{item['chapter']}|{k}"]:
                ranks[cell].append(norm)
                if pos == 0:
                    firsts[cell] += 1
                for f in (ans.get("flags") or {}).get(k, []):
                    flags[cell][f] += 1
    return {
        "round": name,
        "answered": len(answers),
        "none_acceptable": none,
        "cells": {
            cell: {
                "shown": len(v),
                "mean_norm_rank": round(sum(v) / len(v), 3),
                "first": firsts[cell],
                "flags": dict(flags[cell]),
            }
            for cell, v in sorted(ranks.items(), key=lambda kv: sum(kv[1]) / len(kv[1]))
        },
        "head_to_head": {
            f"{a} vs {b}": f"{wins[(a, b)]}-{wins[(b, a)]}"
            for a, b in sorted({tuple(sorted(pair)) for pair in wins})
        },
    }


# ---------------------------------------------------------------------------------------------
# Frozen design (review/62 §12): variant d, one call per meeting, with a per-chapter fallback
# chain. A chapter whose answer fails a check the pipeline can make at run time goes to the
# next model; the provider title is kept only when every model has failed that chapter.
# ---------------------------------------------------------------------------------------------

FROZEN_CHAIN: tuple[tuple[str, str | None, dict], ...] = (
    ("particle-ai/particle-1", None, {}),
    (
        "openrouter/nvidia/nemotron-3.5-super-vl:free",
        "nvidia_nemotron_3_5_super_vl_120b_a12b_free",
        {"chat_template_kwargs": {"enable_thinking": False}},
    ),
    ("z-ai/glm-5.3-flash", "nvidia_z_ai_glm_5_3_flash", {"reasoning_effort": "low"}),
)


def runtime_failures(entry: dict | None) -> list[str]:
    """Why a chapter's answer would be rejected in production, where no gold anchor exists.

    Route failures, unparseable replies, omitted ids and every hard failure except
    ``wrong_item`` (which needs the gold anchor) send the chapter to the next model. An answer
    that abstains (``match: none``) is valid and is not retried.
    """
    if not entry:
        return ["missing"]
    if entry.get("route_failure"):
        return ["route_failure"]
    if "invalid" in entry:
        return ["invalid"]
    return [f for f in entry["flags"]["hard_failures"] if f != "wrong_item"]


def compose_chain(stages: list[tuple[str, dict]], ids: list[str]) -> dict:
    """Pick each chapter's answer from the first stage whose answer passes the run-time checks.

    ``stages`` is (model, scored chapters) in chain order. The result is scored against gold
    like a single run, plus where each chapter's title came from.
    """
    chapters: dict[str, dict] = {}
    for cid in ids:
        tried = []
        for model, scored in stages:
            entry = scored.get(cid)
            if entry is None:
                continue  # this stage was not asked (an earlier one already passed)
            reasons = runtime_failures(entry)
            tried.append({"model": model, "failed": reasons})
            if not reasons:
                chapters[cid] = {**entry, "source": model, "tried": tried}
                break
        else:
            chapters[cid] = {"provider_fallback": True, "source": "provider", "tried": tried}
    final = [c for c in chapters.values() if "flags" in c]
    return {
        "chapters": chapters,
        "summary": {
            "chapters": len(ids),
            "sources": dict(Counter(c["source"] for c in chapters.values())),
            "provider_fallbacks": sum(c["source"] == "provider" for c in chapters.values()),
            "clean_rate": round(sum(not c["flags"]["hard_failures"] for c in final) / len(ids), 3)
            if ids
            else None,
            "wrong_item_rate": round(
                sum("wrong_item" in c["flags"]["hard_failures"] for c in final) / len(ids), 3
            )
            if ids
            else None,
            "unchanged_rate": round(sum(bool(c["flags"]["unchanged"]) for c in final) / len(ids), 3)
            if ids
            else None,
            "standard_overlong_rate": round(
                sum(bool(c["flags"]["standard_overlong"]) for c in final) / len(ids), 3
            )
            if ids
            else None,
        },
    }


def run_chain(split: str, workers: int, chain=FROZEN_CHAIN) -> dict:
    """Run the frozen chain for real: each later model is asked only for the failed chapters."""
    ids = [r["id"] for r in _set_chapters() if r["split"] == split]
    remaining, stages, runs = set(ids), [], []
    for n, (model, route_id, params) in enumerate(chain, 1):
        if not remaining:
            break
        run = run_variant(
            "d", model, split, workers, None, route_id, params, remaining, f"chain{n}-"
        )
        scored = score_run(run)["chapters"]
        stages.append((model, scored))
        runs.append(run)
        remaining = {cid for cid in remaining if runtime_failures(scored.get(cid))}
    composed = compose_chain(stages, ids)
    return {
        "design": "d + fallback chain",
        "split": split,
        "chain": [m for m, _r, _p in chain],
        "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "stages": runs,
        **composed,
    }


def _slug(model: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", model.casefold()).strip("-")[:48]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("freeze-set", help="write evals/chapter-titles/set.json (reviewed change)")
    fb = sub.add_parser("freeze-backup", help="re-fetch first backup items (needs network)")
    fb.add_argument("--records", type=Path, required=True, help="pulled episode records JSON")
    fb.add_argument("--compare-stored", action="store_true", help="also read stored artifacts")
    sub.add_parser("freeze-supplement", help="exploratory Denton County backup set (network)")
    sp = sub.add_parser("spans", help="(re)locate machine gold anchors for one split")
    sp.add_argument("--split", choices=("dev", "test"), default="dev")
    ru = sub.add_parser("run", help="run variant b/c/d for one or more models (direct calls)")
    ru.add_argument("--variant", choices=("b", "c", "d", "e"), required=True)
    ru.add_argument("--model", action="append", required=True)
    ru.add_argument("--split", choices=("dev", "test"), default="dev")
    ru.add_argument("--workers", type=int, default=2)
    ru.add_argument("--limit", type=int, default=None, help="first N calls only (smoke test)")
    ru.add_argument("--route", default=None, help="route_id to call instead of the primary route")
    ru.add_argument(
        "--request-param",
        action="append",
        default=[],
        metavar="KEY=JSON",
        help="eval-only request body parameter, e.g. reasoning_effort='\"low\"'",
    )
    re_ = sub.add_parser("reuse", help="variant (a) from a stored chapter-agenda run")
    re_.add_argument("--results", type=Path, required=True)
    re_.add_argument("--label", required=True, help="model label inside that results file")
    er = sub.add_parser("export-round", help="write a blind ranking round from run files")
    er.add_argument("--name", default="r1")
    er.add_argument("--slots", type=int, default=ROUND_LLM_SLOTS, help="LLM candidates per chapter")
    er.add_argument("--supplement", type=int, default=8, help="supplement chapters in the round")
    er.add_argument("runs", type=Path, nargs="+")
    sr = sub.add_parser("score-round", help="score saved answers (JSON export) for a round")
    sr.add_argument("--name", default="r1")
    sr.add_argument("answers", type=Path)
    ch = sub.add_parser("chain", help="run the frozen d + fallback chain (direct calls)")
    ch.add_argument("--split", choices=("dev", "test"), default="test")
    ch.add_argument("--workers", type=int, default=2)
    cc = sub.add_parser("compose-chain", help="estimate the chain from full run files, no calls")
    cc.add_argument("runs", type=Path, nargs="+", help="variant d run files in chain order")
    sc = sub.add_parser("score", help="validate run files; print summaries")
    sc.add_argument("runs", type=Path, nargs="+")
    args = parser.parse_args(argv)
    results_dir = EVAL_DIR / "results"
    if args.cmd == "freeze-backup":
        data = freeze_backup(args.records, args.compare_stored)
        out = EVAL_DIR / "backup.json"
        out.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(Counter(c["status"] for c in data["chapters"].values()))
        return 0
    if args.cmd == "freeze-set":
        out = EVAL_DIR / "set.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        data = freeze_set()
        out.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps(data["counts"], indent=1))
        return 0
    if args.cmd == "freeze-supplement":
        supplement, sidecar = freeze_supplement()
        for name, data in (("supplement.json", supplement), ("backup-supplement.json", sidecar)):
            text = json.dumps(data, indent=1, ensure_ascii=False) + "\n"
            (EVAL_DIR / name).write_text(text, encoding="utf-8")
        print(Counter(r["split"] for r in supplement["chapters"]), len(supplement["episodes"]))
        return 0
    if args.cmd == "spans":
        data = build_spans(args.split)
        out = EVAL_DIR / "spans.json"
        out.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(Counter((v["method"], v["status"]) for v in data["chapters"].values()))
        return 0
    results_dir.mkdir(parents=True, exist_ok=True)
    if args.cmd == "reuse":
        cands = reuse_candidates(args.results, args.label)
        run = {
            "variant": "a",
            "model": args.label,
            "source_results": args.results.name,
            "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "candidates": cands,
        }
        out = results_dir / f"a-{_slug(args.label)}.json"
        out.write_text(json.dumps(run, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {out}")
        return 0
    if args.cmd == "run":
        for model in args.model:
            params = {}
            for item in args.request_param:
                key, _, raw = item.partition("=")
                params[key] = json.loads(raw)
            run = run_variant(
                args.variant, model, args.split, args.workers, args.limit, args.route, params
            )
            stem = f"{args.variant}-{_slug(model)}" + ("" if args.split == "dev" else "-test")
            out = results_dir / f"{stem}.json"
            out.write_text(json.dumps(run, indent=1, ensure_ascii=False) + "\n", "utf-8")
            print(json.dumps({"model": model, **score_run(run)["summary"]}), flush=True)
        return 0
    if args.cmd == "export-round":
        payload, key = export_round(args.name, args.runs, args.slots, args.supplement)
        rdir = EVAL_DIR / "rounds" / args.name
        rdir.mkdir(parents=True, exist_ok=True)
        for fname, data in (("items.json", payload), ("key.json", key)):
            text = json.dumps(data, indent=1, ensure_ascii=False) + "\n"
            (rdir / fname).write_text(text, encoding="utf-8")
        print(json.dumps(payload["meta"], indent=1))
        return 0
    if args.cmd == "score-round":
        answers = json.loads(args.answers.read_text(encoding="utf-8"))
        print(json.dumps(score_round(args.name, answers), indent=1))
        return 0
    if args.cmd == "chain":
        result = run_chain(args.split, args.workers)
        out = results_dir / f"chain-d-{args.split}.json"
        out.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", "utf-8")
        print(json.dumps(result["summary"], indent=1))
        return 0
    if args.cmd == "compose-chain":
        stages = []
        for path in args.runs:
            run = json.loads(path.read_text(encoding="utf-8"))
            stages.append((run["model"], score_run(run)["chapters"]))
        split = json.loads(args.runs[0].read_text(encoding="utf-8"))["split"]
        ids = [r["id"] for r in _set_chapters() if r["split"] == split]
        ids = [cid for cid in ids if cid in stages[0][1]]
        print(json.dumps(compose_chain(stages, ids)["summary"], indent=1))
        return 0
    if args.cmd == "score":
        for path in args.runs:
            run = json.loads(path.read_text(encoding="utf-8"))
            scored = score_run(run) if "calls" in run else score_candidates(run)
            print(json.dumps({"run": path.name, **scored["summary"]}))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
