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
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from citypods.chapter_title_window import (  # noqa: E402 -- the item-window tier (§14.13)
    CONTRACT as WINDOW_CONTRACT,
)
from citypods.chapter_title_window import (  # noqa: E402
    WINDOW_PROMPT,
    WINDOW_PROMPT_VERSION,
)
from citypods.provider_chapter_titles import (  # noqa: E402 -- the frozen prompt + checks
    _LEADING_MARKER,
    _PROCEDURAL,
    HARD_FLAGS,
    PROMPT_VERSION,
    SYSTEM_PROMPT,  # noqa: F401 (re-exported; tests check it is the production prompt)
    SYSTEM_PROMPTS,
    _norm,
    candidate_flags,
    chapter_block,
    clean_title,
    ensure_contract,
    item_agrees,
    locate_expected,
    numbered,
)
from citypods.reference_chapters import reference_match  # noqa: E402

# Prompt drafts measured on the dev split while titles-v2 was written (review/62 §14). Kept
# verbatim so their result files stay reproducible; only adopted versions live in production.
_TITLES_V2A = """You title chapters of a city government meeting recording for a podcast.
Each chapter already has a title from the video provider. Those titles are often bare agenda
positions ("Item 3B") or long, clipped agenda text. Using ONLY the agenda text given, find the
agenda line(s) each chapter covers and write two titles for it.

Matching:
- Match the exact item. "3B" is item B under section 3: not 3A, not 3C, not section 3 itself.
  For a bare position, use the previous and next chapters to place it in the agenda.
- match: "item" (one agenda item), "multiple" (the chapter covers several items, e.g. "Items
  4-6"), "section" (a section heading), "procedural" (call to order, roll call, pledge,
  invocation, minutes, public comment, adjournment, recess), or "none" (you cannot find it).
- line_start/line_end: the agenda line numbers of the matched lines. evidence_quote: text copied
  VERBATIM from those lines (at least the item's own words). For "none", use null, null and "".

Titles. A resident who has not seen the agenda reads them, the short one in a podcast app's
chapter list and the standard one on the meeting's web page.
- short_title: at most 40 characters AND at most 5 words. Name what
  sets this item apart from the others: the street address, the named project, program, place,
  person or organization. Prefer those words to category words such as Update, Report, Request,
  Discussion, Item or Resolution. Example (invented): "418 Elm Street porch changes", not "Historic
  Case Review".
- standard_title: at most 65 characters. The same subject plus the one or two most
  useful concrete facts from the item's own words: what is proposed, where, for whom, or which
  year. Example (invented): "Front porch steps and brick skirting at 418 Elm Street".
- Start with the subject. Never start with Consider, Discuss, Discussion, Approve, Approval,
  Authorize, Receive, Hold, Conduct, Review or Possible.
- No acronyms: spell them out from the agenda (e.g. "Planned Unit Development"). If the spelled
  out form does not fit, name the item without it ("Riverside Commons zoning"). Keep an
  acronym only if the agenda never spells it out and nothing else names the item. Common ones
  (ISD, EMS, FY) are fine.
- Leave out outline numbers ("3.A.", "12)"), sponsor or presenter names in brackets, "and any
  appropriate action", page headers, and dollar amounts or contract numbers unless they are the
  subject.
- Never state an outcome. An agenda lists what will be considered, not what happened: never write
  approved, passed, adopted, denied, awarded or rejected.
- Use only facts in the agenda text. Do not guess names, amounts, places or purposes.
- Never cut a title off mid-phrase or end with "..."; write a shorter title instead.
- For "procedural" chapters keep a plain name (e.g. "Call to Order", "Public Comment",
  "Consent Agenda", "Minutes of March 3").
- For "none", repeat the provider's title as both titles.
Return JSON only: {"chapters": [{"id": ..., "match": ..., "line_start": ..., "line_end": ...,
"evidence_quote": ..., "short_title": ..., "standard_title": ...}]} with one entry per chapter
id given, ids unchanged."""


def _derive(base: str, *edits: tuple[str, str]) -> str:
    for old, new in edits:
        assert base.count(old) == 1, old
        base = base.replace(old, new)
    return base


# titles-v2c (review/62 §14.10): titles-v2 without the neighbour-matching line, which v1 never had
# and which most likely caused v2's one-item shifts; five words becomes advice, as in the rubric.
_TITLES_V2C = _derive(
    SYSTEM_PROMPTS["titles-v2"],
    ("\n  For a bare position, use the previous and next chapters to place it in the agenda.", ""),
    (
        "short_title: 2 to 5 words, at most 40 characters.",
        "short_title: at most 40 characters; five words or fewer reads best.",
    ),
    (
        "- Count the words of each title before answering. If one is too long, drop words",
        "- Check the length of each title before answering. If one is too long, drop words",
    ),
)
DRAFT_PROMPTS = {"titles-v2a": _TITLES_V2A, "titles-v2c": _TITLES_V2C}
# The item-window tier (review/62 §14.13) has its own prompt and contract
# (``citypods.chapter_title_window``); variant ``w`` runs it.
PROMPTS = {**SYSTEM_PROMPTS, **DRAFT_PROMPTS, WINDOW_PROMPT_VERSION: WINDOW_PROMPT}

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

_ADDENDUM_REF = re.compile(r"^\s*addendum\s+items?\s+[0-9a-z]", re.IGNORECASE)
# "Items 74 - 76 & Items 32 & 33": several reference lists joined, still position-only.
_REFERENCE_LIST = re.compile(
    r"^\s*(?:addendum\s+)?items?\s+[0-9a-z]{1,4}(?:\s*(?:[-–,&]|and|to)\s*"
    r"(?:(?:addendum\s+)?items?\s+)?[0-9a-z]{1,4})+\s*$",
    re.IGNORECASE,
)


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
WINDOW_BEFORE, WINDOW_AFTER, WINDOW_MAX_LINES = 6, 24, 90
BACKUP_CHARS = 4000
# (e) carries several documents per call, so each is capped near the supplement's median length.
BACKUP_CHARS_PER_ITEM = 2500


def ensure_title_contract():
    return ensure_contract(TITLE_CONTRACT)


_numbered = numbered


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


_chapter_block = chapter_block


def build_messages(
    variant: str,
    episode: dict,
    chapters: list[dict],
    rows: list[dict],
    backup: dict | None,
    backups: dict | None = None,
    prompt_version: str = PROMPT_VERSION,
) -> list[dict]:
    """Messages for one call: one chapter for b/c, every set chapter of a meeting for d/e.

    (e) is (d) with each chapter's first backup document, when it has one, placed under that
    chapter (capped at ``BACKUP_CHARS_PER_ITEM``); a chapter without one is exactly as in (d).
    """
    if variant == "w":
        from citypods.chapter_title_window import build_messages as window_messages

        return window_messages(
            body=episode.get("body") or "",
            published=episode.get("published", ""),
            agenda_text=episode["agenda_text"],
            chapters=chapters,
            rows=[(r["id"], r["chapter_index"]) for r in rows],
        )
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
    system = PROMPTS[prompt_version]
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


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


def _call(
    backend: Any,
    messages: list[dict],
    max_tokens: int,
    contract: str = TITLE_CONTRACT,
    route_max: bool = False,
) -> dict:
    """One direct call. Provider/transport errors are retried, then recorded as route failures;
    an unparseable answer is the model's output (recorded, scored as invalid)."""
    import time

    from citypods.chapter_jobs import _response_content
    from citypods.compute.base import InferenceJob
    from citypods.compute.llm import LLMStructuredOutputError

    if contract == WINDOW_CONTRACT:
        from citypods.chapter_title_window import ensure_contract as ensure_window_contract

        ensure_window_contract()
    else:
        ensure_title_contract()
    job = InferenceJob(
        task="agenda-item-extract",
        recipe_hash=hashlib.sha256(json.dumps(messages).encode()).hexdigest()[:16],
        inputs={
            "messages": messages,
            "structured_output": contract,
            "max_tokens": max_tokens,
            # What the lane sends (``max_tokens_mode: route_max``): the route's whole output
            # limit, so a model that reasons first is not cut off before its answer.
            **({"max_tokens_mode": "route_max"} if route_max else {}),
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
    prompt_version: str = PROMPT_VERSION,
    bundle_chapters: int = 0,
    route_max: bool = False,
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
    if variant in {"d", "e", "w"}:
        units = defaultdict(list)
        for r in rows:
            units[r["uid"]].append(r)
        jobs = list(units.values())
    else:
        jobs = [[r] for r in rows]
    if bundle_chapters:
        if variant != "w":
            raise SystemExit("--bundle-chapters needs variant w")
        from citypods.chapter_title_window import (
            BUNDLE_PACK_CHARS,
            meeting_block,
            pack_bundles,
        )

        def _chars(unit: list[dict]) -> int:
            uid = unit[0]["uid"]
            return len(
                meeting_block(
                    body=unit[0]["body"],
                    published=agendas[uid].get("published", ""),
                    agenda_text=agendas[uid]["agenda_text"],
                    chapters=episodes[uid],
                    rows=[(r["id"], r["chapter_index"]) for r in unit],
                )
            )

        packed = pack_bundles(
            [(len(u), _chars(u)) for u in jobs],
            max_chapters=bundle_chapters,
            max_chars=BUNDLE_PACK_CHARS,
        )
        jobs = [[r for i in group for r in jobs[i]] for group in packed]
    if limit:
        jobs = jobs[:limit]

    def one(unit: list[dict]) -> dict:
        uid = unit[0]["uid"]
        episode = {**agendas[uid], "body": unit[0]["body"]}
        if bundle_chapters:
            from citypods.chapter_title_window import build_bundle_messages

            by_uid: dict[str, list[dict]] = {}
            for r in unit:
                by_uid.setdefault(r["uid"], []).append(r)
            messages = build_bundle_messages(
                [
                    {
                        "body": rs[0]["body"],
                        "published": agendas[u].get("published", ""),
                        "agenda_text": agendas[u]["agenda_text"],
                        "chapters": episodes[u],
                        "rows": [(r["id"], r["chapter_index"]) for r in rs],
                    }
                    for u, rs in by_uid.items()
                ]
            )
        else:
            messages = build_messages(
                variant,
                episode,
                episodes[uid],
                unit,
                backups.get(unit[0]["id"]),
                backups,
                prompt_version,
            )
        budget = 600 if variant in {"b", "c"} else 400 * len(unit) + 400
        # Never ask for more output than the direct route can return (Step 5: 4,080); a budget
        # over the limit is refused locally and would be miscounted as a route failure.
        budget = min(budget, output_cap)
        contract = WINDOW_CONTRACT if variant == "w" else TITLE_CONTRACT
        extra = {"route_max": True} if route_max else {}
        call = _call(backend, messages, budget, contract, **extra)
        call["ids"] = [r["id"] for r in unit]
        call["prompt_chars"] = sum(len(m["content"]) for m in messages)
        return call

    # Answered calls are checkpointed one JSON line each, so a slow free-tier route can be
    # stopped and resumed without repeating calls; route failures are retried on resume.
    import sys
    import threading

    stem = tag + run_stem(variant, model, split, prompt_version, bundle_chapters)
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
        "prompt_version": prompt_version,
        **({"bundle_chapters": bundle_chapters} if bundle_chapters else {}),
        "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "route_override": override,
        "calls": calls,
    }


# ---------------------------------------------------------------------------------------------
# Mechanical validation. Every check is deterministic; none is a quality judgment.
# ---------------------------------------------------------------------------------------------


def validate_candidate(
    cand: dict, gold: dict | None, agenda_text: str, provider_title: str
) -> dict[str, Any]:
    """Flags for one candidate. ``item_match`` is None when the gold is unknown or ambiguous.

    The mechanical flags and the item check are production's
    (``citypods.provider_chapter_titles``); only the gold anchor is eval-specific.
    """
    flags, span = candidate_flags(cand, agenda_text, provider_title)
    item_match = item_agrees(cand.get("match"), span, agenda_text.splitlines(), gold)
    flags["item_match"] = item_match
    hard = [k for k in HARD_FLAGS if flags[k]]
    if item_match is False:
        hard.append("wrong_item")
    flags["hard_failures"] = hard
    return flags


def score_run(run: dict) -> dict:
    """Parse every reply in a run file and validate each chapter candidate."""
    if run.get("variant") == "w":
        return score_window_run(run)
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


def score_window_run(run: dict) -> dict:
    """Variant ``w`` (the item-window tier): the window's own checks, and whether the window the
    locator chose is the gold item. Flags carry the keys ``summarize_scores`` reads."""
    from citypods.chapter_title_window import (
        chapter_windows,
        grounding_source,
        parse_window_answers,
        window_failures,
    )
    from citypods.provider_chapter_titles import _ACRONYM, COMMON_ACRONYMS

    agendas, episodes = _agendas(), _episode_chapters()
    spans = json.loads((EVAL_DIR / "spans.json").read_text(encoding="utf-8"))["chapters"]
    rows = {r["id"]: r for r in _set_chapters()}
    windows: dict[str, list[dict]] = {}
    per_chapter: dict[str, dict] = {}
    route_failures = unparseable = 0
    for call in run["calls"]:
        if not call.get("answered"):
            route_failures += len(call["ids"])
            for cid in call["ids"]:
                per_chapter[cid] = {"route_failure": True}
            continue
        try:
            parsed = parse_window_answers(call.get("content") or "")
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
            agenda = agendas[row["uid"]]["agenda_text"]
            if row["uid"] not in windows:
                windows[row["uid"]] = chapter_windows(agenda, episodes[row["uid"]])
            window = windows[row["uid"]][row["chapter_index"]]
            provider = clean_title(episodes[row["uid"]][row["chapter_index"]]["title"])
            fails = window_failures(cand, grounding_source(agenda, window, provider), provider)
            gold = spans.get(cid) or {}
            if gold.get("status") == "located" and window["status"] == "absent":
                # The locator found no line, so the title comes from the provider title, which
                # names this chapter: less detail, never another item.
                item_match = None
            elif gold.get("status") == "located":
                item_match = window["start"] <= gold["anchor"] <= window["end"]
            elif gold.get("status") == "absent":
                item_match = window["status"] == "absent"
            else:
                item_match = None
            short = (cand.get("short_title") or "").strip()
            standard = (cand.get("standard_title") or "").strip()
            acronyms = {a.rstrip("s") for t in (short, standard) for a in _ACRONYM.findall(t)}
            flags = {
                "tier": "window",
                "window": window,
                "item_match": item_match,
                "hard_failures": fails + (["wrong_item"] if item_match is False else []),
                "evidence_unverified": False,
                "invented_outcome": "invented_outcome" in fails,
                "clipped": "clipped" in fails,
                "short_overlong": "short_overlong" in fails,
                "standard_overlong": len(standard) > 75,
                "ungrounded": "ungrounded" in fails,
                "unchanged": provider.casefold() == standard.casefold(),
                "unexplained_acronyms": sorted(a for a in acronyms - COMMON_ACRONYMS if len(a) > 1),
            }
            per_chapter[cid] = {"candidate": {**cand, "match": "window"}, "flags": flags}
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
        # Prompt drafts of the same model are separate cells (titles-v1 keeps the r1/r2 names).
        if run.get("prompt_version", PROMPT_VERSION) != "titles-v1":
            name += f"|{run['prompt_version']}"
        if name in cells:
            raise SystemExit(f"two run files map to cell {name}: rename one or drop it")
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
    name: str,
    results: list[Path],
    slots: int = ROUND_LLM_SLOTS,
    supplement_n: int = 8,
    judge: str = "standard",
) -> tuple[dict, dict]:
    """The blind ranking payload and its key. ``judge="short"`` ranks the short titles (the
    title podcast apps show, review/62 §14): candidates are merged on the short title alone, so
    two cells with the same short title are one candidate, and each item says which to judge."""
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
        merged: dict[tuple[str, ...], list[str]] = {}
        shown: dict[tuple[str, ...], tuple[str, str]] = {}
        for cell, cand in pool.items():
            standard, short = cand["standard_title"].strip(), cand["short_title"].strip()
            text = (short,) if judge == "short" else (standard, short)
            merged.setdefault(text, []).append(cell)
            shown.setdefault(text, (standard, short))
        candidates = []
        for text, cell_names in merged.items():
            standard, short = shown[text]
            k = _rank(name, cid, *text)[:8]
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
                **({"judge": "short"} if judge == "short" else {}),
            }
        )
    meta = {
        "round": name,
        "judge": judge,
        "items": len(items),
        "cell_usage": dict(sorted(usage.items())),
    }
    return {"meta": meta, "items": items}, {"round": name, "key": key}


_DIFF_ORDER = ("cosmetic", "minor", "substantive")


def title_difference(a: str, b: str) -> str:
    """How far apart two candidate titles are (review/62 §14.14). ``cosmetic``: the same words
    after case, punctuation and ``&``/``and``; ``minor``: word sets overlap by at least 60%
    (Jaccard); otherwise ``substantive``. A ranker's order between cosmetic or minor variants is
    mostly taste, so head-to-head counts are also reported per difference."""

    def words(t: str) -> list[str]:
        return re.sub(r"[^a-z0-9 ]", "", t.lower().replace("&", "and")).split()

    wa, wb = words(a), words(b)
    if wa == wb:
        return "cosmetic"
    sa, sb = set(wa), set(wb)
    return "minor" if len(sa & sb) / len(sa | sb) >= 0.6 else "substantive"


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
    by_diff: dict[str, Counter] = {d: Counter() for d in _DIFF_ORDER}
    for item_id, ans in answers.items():
        item = items[item_id]
        order = ans["order"]
        judged = "short" if item.get("judge") == "short" else "standard"
        text = {c["key"]: c[judged] for c in item.get("candidates", [])}
        none += bool(ans.get("none_acceptable"))
        n = len(order)
        for hi, k_hi in enumerate(order):
            for k_lo in order[hi + 1 :]:
                both = k_hi in text and k_lo in text
                diff = title_difference(text[k_hi], text[k_lo]) if both else None
                for a in key[f"{item['chapter']}|{k_hi}"]:
                    for b in key[f"{item['chapter']}|{k_lo}"]:
                        wins[(a, b)] += 1
                        if diff:
                            by_diff[diff][(a, b)] += 1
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
        "head_to_head_by_difference": {
            diff: {
                f"{a} vs {b}": f"{w[(a, b)]}-{w[(b, a)]}"
                for a, b in sorted({tuple(sorted(pair)) for pair in w})
            }
            for diff, w in by_diff.items()
        },
    }


# ---------------------------------------------------------------------------------------------
# Frozen design (review/62 §12): variant d, one call per meeting, with a per-chapter fallback
# chain. A chapter whose answer fails a check the pipeline can make at run time goes to the
# next model; the provider title is kept only when every model has failed that chapter.
# ---------------------------------------------------------------------------------------------

# Re-frozen 2026-12-01 (review/62 §14.9): Particle 1 is no longer free, and GLM first matched
# the old chain on dev. The first frozen chain (§12) was Particle 1 -> Nemotron -> GLM (NVIDIA).
FROZEN_CHAIN: tuple[tuple[str, str | None, dict], ...] = (
    ("zai/glm-5.3-flash", "orcarouter_zai_glm_5_3_flash_free", {"reasoning_effort": "low"}),
    (
        "openrouter/nvidia/nemotron-3.5-super-vl:free",
        "nvidia_nemotron_3_5_super_vl_120b_a12b_free",
        {"chat_template_kwargs": {"enable_thinking": False}},
    ),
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


def lane_failures():
    """Production's run-time checks for one eval chapter, locator cross-check included.

    Returns ``failures(cid, entry)``: the eval's run-time failures (route, parse, omitted id,
    hard failures other than wrong item), then production's ``runtime_failures`` on the
    candidate, which adds ``locator_disagrees``. This is what the lane would move on.
    """
    from citypods.provider_chapter_titles import runtime_failures as production_failures

    agendas, episodes = _agendas(), _episode_chapters()
    rows = {r["id"]: r for r in _set_chapters()}

    def failures(cid: str, entry: dict | None) -> list[str]:
        reasons = runtime_failures(entry)
        if reasons or entry["flags"].get("tier") == "window":
            return reasons
        row = rows[cid]
        agenda = agendas[row["uid"]]["agenda_text"]
        provider = clean_title(episodes[row["uid"]][row["chapter_index"]]["title"])
        return production_failures(entry.get("candidate"), agenda, provider)[0]

    return failures


def compose_chain(stages: list[tuple[str, dict]], ids: list[str], failures=None) -> dict:
    """Pick each chapter's answer from the first stage whose answer passes the run-time checks.

    ``stages`` is (model, scored chapters) in chain order. ``failures(cid, entry)`` defaults to
    the eval's ``runtime_failures``; ``lane_failures()`` adds production's locator check. The
    result is scored against gold like a single run, plus where each chapter's title came from.
    """
    if failures is None:
        failures = lambda _cid, entry: runtime_failures(entry)  # noqa: E731
    chapters: dict[str, dict] = {}
    for cid in ids:
        tried = []
        for model, scored in stages:
            entry = scored.get(cid)
            if entry is None:
                continue  # this stage was not asked (an earlier one already passed)
            reasons = failures(cid, entry)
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


def run_chain(split: str, workers: int, chain=FROZEN_CHAIN, tag: str = "chain") -> dict:
    """Run the frozen chain for real: each later model is asked only for the failed chapters.

    A chapter moves on exactly when the lane would move it (``lane_failures``: production's
    run-time checks, locator cross-check included).
    """
    ids = [r["id"] for r in _set_chapters() if r["split"] == split]
    failures = lane_failures()
    remaining, stages, runs = set(ids), [], []
    for n, (model, route_id, params) in enumerate(chain, 1):
        if not remaining:
            break
        run = run_variant(
            "d", model, split, workers, None, route_id, params, remaining, f"{tag}{n}-"
        )
        scored = score_run(run)["chapters"]
        stages.append((model, scored))
        runs.append(run)
        remaining = {cid for cid in remaining if failures(cid, scored.get(cid))}
    composed = compose_chain(stages, ids, failures)
    return {
        "design": "d + fallback chain",
        "split": split,
        "chain": [m for m, _r, _p in chain],
        "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "stages": runs,
        **composed,
    }


# ---------------------------------------------------------------------------------------------
# Absolute rubric (review/62 §14). ``app`` scores the short title (ID3 chapters + JSON sidecar),
# ``page`` the standard title (meeting page). The item's own agenda text comes from the gold
# anchor, never from the candidate's own citation, so a wrong citation cannot earn "specific".
# ---------------------------------------------------------------------------------------------

SURFACE_FIELD = {"app": "short_title", "page": "standard_title"}


def _reference(lines: list[str], gold: dict | None) -> tuple[str, bool]:
    from citypods.chapter_title_rubric import item_text

    gold = gold or {}
    ref = item_text(lines, gold["anchor"]) if gold.get("status") == "located" else ""
    return ref, gold.get("expect") == "procedural"


def rubric_chapters(scored: dict, surface: str) -> dict[str, dict]:
    """The rubric for what each chapter would serve under one run (no chain, no locator).

    A clean answer is served as written (an abstention serves the provider title). An answer
    with a run-time failure would fall back, so the provider title is scored. A wrong item that
    passes the run-time checks is served in the eval and scores 0, the conservative reading.
    """
    from citypods.chapter_title_rubric import score_title

    agendas, episodes = _agendas(), _episode_chapters()
    spans = json.loads((EVAL_DIR / "spans.json").read_text(encoding="utf-8"))["chapters"]
    rows = {r["id"]: r for r in _set_chapters()}
    out: dict[str, dict] = {}
    for cid, entry in scored.items():
        row = rows[cid]
        lines = agendas[row["uid"]]["agenda_text"].splitlines()
        provider = clean_title(episodes[row["uid"]][row["chapter_index"]]["title"])
        ref, procedural = _reference(lines, spans.get(cid))
        flags = entry.get("flags") or {}
        cand = entry.get("candidate") or {}
        fails = runtime_failures(entry)
        if fails or cand.get("match") == "none":
            title, source, correct = provider, "provider", True
        else:
            if flags.get("tier") == "window":
                from citypods.chapter_title_window import served_titles

                cand = served_titles(cand)  # the page falls back to the short title, as served
            title, source = cand[SURFACE_FIELD[surface]].strip(), "model"
            correct = flags.get("item_match") is not False
        result = score_title(
            title,
            surface=surface,
            reference=ref,
            correct=correct,
            supported=True,
            procedural=procedural,
        )
        out[cid] = {"title": title, "source": source, **result}
    return out


def summarize_rubric(per_chapter: dict[str, dict]) -> dict:
    n = len(per_chapter)
    if not n:
        return {"chapters": 0}
    vals = list(per_chapter.values())

    def share(pred) -> float:
        return round(sum(1 for v in vals if pred(v)) / n, 3)

    return {
        "chapters": n,
        "mean_score": round(sum(v["score"] for v in vals) / n, 3),
        "full_marks": share(lambda v: v["score"] == 5),
        "grounded": share(lambda v: v["grounded"]),
        "specific": share(lambda v: v["specific"]),
        "detailed": share(lambda v: v["detailed"]),
        "readable": share(lambda v: v["readable"]),
        "fits": share(lambda v: v["fits"]),
        "over_five_words": share(lambda v: "over_five_words" in v["soft_flags"]),
        "provider_served": share(lambda v: v["source"] == "provider"),
        "median_chars": sorted(v["chars"] for v in vals)[n // 2],
        "median_words": sorted(v["words"] for v in vals)[n // 2],
        "issues": dict(Counter(i for v in vals for i in v["readability_issues"]).most_common()),
    }


def rubric_chain(paths: list[Path]) -> dict:
    """What production would serve from these runs, in this order, scored on both surfaces.

    Unlike ``compose_chain`` (eval checks, gold-only wrong item), this uses production's own
    ``runtime_failures`` (locator cross-check included), so a chapter moves on exactly when the
    lane would move it, and a wrong item is served only when the locator could not see it.
    """
    from citypods.chapter_title_rubric import score_title
    from citypods.provider_chapter_titles import runtime_failures as production_failures

    agendas, episodes = _agendas(), _episode_chapters()
    spans = json.loads((EVAL_DIR / "spans.json").read_text(encoding="utf-8"))["chapters"]
    stages = []
    for path in paths:
        run = json.loads(path.read_text(encoding="utf-8"))
        stages.append((path.name, score_run(run)["chapters"]))
    rows = {r["id"]: r for r in _set_chapters()}
    ids = [cid for cid in stages[0][1] if cid in rows]
    tiers = [
        any((e.get("flags") or {}).get("tier") == "window" for e in sc.values()) for _, sc in stages
    ]
    window_after = [any(tiers[k + 1 :]) for k in range(len(stages))]
    scores: dict[str, list[dict]] = {"app": [], "page": []}
    sources: Counter = Counter()
    wrong = 0
    for cid in ids:
        row = rows[cid]
        agenda = agendas[row["uid"]]["agenda_text"]
        provider = clean_title(episodes[row["uid"]][row["chapter_index"]]["title"])
        ref, procedural = _reference(agenda.splitlines(), spans.get(cid))
        chosen, skip_to_window = None, False
        for k, (name, scored) in enumerate(stages):
            entry = scored.get(cid) or {}
            cand = entry.get("candidate")
            if (entry.get("flags") or {}).get("tier") == "window":
                accepted = not runtime_failures(entry)
            else:
                accepted = cand is not None and not production_failures(cand, agenda, provider)[0]
            if skip_to_window and not tiers[k]:
                continue
            # With a window tier behind it, an abstention goes straight there: the window tier
            # titles chapters the agenda lacks from the provider title, and a later
            # meeting-level model would only be asked to find what is not there
            # (review/62 §14.13).
            if accepted and cand.get("match") == "none" and window_after[k]:
                skip_to_window = True
                continue
            if accepted:
                chosen = (name, entry, cand)
                break
        if chosen is None or chosen[2].get("match") == "none":
            titles = {"app": provider, "page": provider}
            correct, source = True, "provider" if chosen is None else "abstained"
        else:
            name, entry, cand = chosen
            correct = entry["flags"]["item_match"] is not False
            wrong += not correct
            if entry["flags"].get("tier") == "window":
                from citypods.chapter_title_window import served_titles

                cand = served_titles(cand)
            titles = {s: cand[SURFACE_FIELD[s]].strip() for s in scores}
            source = name
        sources[source] += 1
        for surface, out in scores.items():
            out.append(
                score_title(
                    titles[surface],
                    surface=surface,
                    reference=ref,
                    correct=correct,
                    supported=True,
                    procedural=procedural,
                )
            )
    n = len(ids)
    summary = {"chapters": n, "served_wrong_item": wrong, "sources": dict(sources)}
    for surface, vals in scores.items():
        summary[surface] = {
            "mean_score": round(sum(v["score"] for v in vals) / n, 3),
            "full_marks": round(sum(v["score"] == 5 for v in vals) / n, 3),
            **{
                p: round(sum(bool(v[p]) for v in vals) / n, 3)
                for p in ("grounded", "specific", "detailed", "readable", "fits")
            },
            "over_five_words": round(
                sum("over_five_words" in v["soft_flags"] for v in vals) / n, 3
            ),
        }
    return summary


def rubric_round(name: str, surface: str = "page") -> dict:
    """How far the rubric agrees with a ranked round: pairwise, on candidates whose scores differ.

    The ranking page asked the ranker to judge the standard title first, so ``page`` (standard
    title) is the like-for-like check; ``app`` scores the short titles of the same ranking.
    """
    from citypods.chapter_title_rubric import score_title

    rdir = EVAL_DIR / "rounds" / name
    key = json.loads((rdir / "key.json").read_text(encoding="utf-8"))["key"]
    items = {i["id"]: i for i in json.loads((rdir / "items.json").read_text("utf-8"))["items"]}
    answers = json.loads((rdir / "answers.json").read_text(encoding="utf-8"))
    spans = json.loads((EVAL_DIR / "spans.json").read_text(encoding="utf-8"))["chapters"]
    agendas = _agendas()
    field = "standard" if surface == "page" else "short"
    pairs: Counter = Counter()
    model_pairs: Counter = Counter()
    by_cell: dict[str, list[int]] = defaultdict(list)
    disagreements = []
    for item_id, ans in answers.items():
        item = items[item_id]
        cid = item["chapter"]
        lines = agendas[cid.split(":")[0]]["agenda_text"].splitlines()
        ref, procedural = _reference(lines, spans.get(cid))
        cands = {c["key"]: c for c in item["candidates"]}
        scores = {
            k: score_title(
                cands[k][field],
                surface=surface,
                reference=ref,
                # Only mechanically clean candidates were shown; the provider title is the item.
                correct="wrong_item" not in (ans.get("flags") or {}).get(k, []),
                supported="unsupported" not in (ans.get("flags") or {}).get(k, []),
                procedural=procedural,
            )
            for k in ans["order"]
        }
        for k in ans["order"]:
            for cell in key[f"{cid}|{k}"]:
                by_cell[cell].append(scores[k]["score"])
        order = ans["order"]
        for i, hi in enumerate(order):
            for lo in order[i + 1 :]:
                d = scores[hi]["score"] - scores[lo]["score"]
                verdict = "agree" if d > 0 else "disagree" if d < 0 else "tie"
                pairs[verdict] += 1
                if "provider" not in key[f"{cid}|{hi}"] + key[f"{cid}|{lo}"]:
                    model_pairs[verdict] += 1
                    if verdict == "disagree":
                        disagreements.append(
                            {
                                "chapter": cid,
                                "ranked_higher": cands[hi][field],
                                "higher_score": scores[hi],
                                "ranked_lower": cands[lo][field],
                                "lower_score": scores[lo],
                            }
                        )
    return {
        "round": name,
        "surface": surface,
        "pairs": dict(pairs),
        "model_vs_model_pairs": dict(model_pairs),
        "cells": {
            c: {"shown": len(v), "mean_score": round(sum(v) / len(v), 3)}
            for c, v in sorted(by_cell.items(), key=lambda kv: -sum(kv[1]) / len(kv[1]))
        },
        "disagreements": disagreements,
    }


def _slug(model: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", model.casefold()).strip("-")[:48]


def effective_prompt(variant: str, prompt: str | None) -> str:
    """The prompt a run records: variant ``w`` only runs the window prompt, the others never do."""
    if variant == "w":
        prompt = prompt or WINDOW_PROMPT_VERSION
        if prompt != WINDOW_PROMPT_VERSION:
            raise SystemExit(f"variant w runs the {WINDOW_PROMPT_VERSION} prompt, not {prompt}")
        return prompt
    prompt = prompt or PROMPT_VERSION
    if prompt == WINDOW_PROMPT_VERSION:
        raise SystemExit(f"the {WINDOW_PROMPT_VERSION} prompt runs only as variant w")
    return prompt


def run_stem(
    variant: str,
    model: str,
    split: str,
    prompt_version: str = PROMPT_VERSION,
    bundle_chapters: int = 0,
) -> str:
    """Result/checkpoint file stem. titles-v1 keeps its original names; later prompts add theirs.

    A bundled run (review/62 §14.21) names its bundle size, so it can neither resume from nor
    overwrite the one-call-per-meeting run of the same model."""
    suffix = "" if prompt_version == "titles-v1" else f"-{prompt_version}"
    bundle = f"-bundle{bundle_chapters}" if bundle_chapters else ""
    return f"{variant}-{_slug(model)}{suffix}{bundle}" + ("" if split == "dev" else "-test")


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
    ru.add_argument("--variant", choices=("b", "c", "d", "e", "w"), required=True)
    ru.add_argument("--model", action="append", required=True)
    ru.add_argument("--split", choices=("dev", "test"), default="dev")
    ru.add_argument("--workers", type=int, default=2)
    ru.add_argument("--limit", type=int, default=None, help="first N calls only (smoke test)")
    ru.add_argument(
        "--route-max", action="store_true", help="send the route's output limit, as the lane does"
    )
    ru.add_argument("--route", default=None, help="route_id to call instead of the primary route")
    ru.add_argument(
        "--request-param",
        action="append",
        default=[],
        metavar="KEY=JSON",
        help="eval-only request body parameter, e.g. reasoning_effort='\"low\"'",
    )
    ru.add_argument(
        "--prompt",
        choices=sorted(PROMPTS),
        default=None,
        help=f"default {WINDOW_PROMPT_VERSION} for variant w, {PROMPT_VERSION} otherwise",
    )
    ru.add_argument(
        "--tag", default="", help="prefix for the checkpoint and result file (e.g. repeat-)"
    )
    ru.add_argument(
        "--bundle-chapters",
        type=int,
        default=0,
        help="variant w only: pack whole meetings into calls of up to this many chapters "
        "(review/62 §14.21); 0 = one call per meeting",
    )
    re_ = sub.add_parser("reuse", help="variant (a) from a stored chapter-agenda run")
    re_.add_argument("--results", type=Path, required=True)
    re_.add_argument("--label", required=True, help="model label inside that results file")
    er = sub.add_parser("export-round", help="write a blind ranking round from run files")
    er.add_argument("--name", default="r1")
    er.add_argument("--slots", type=int, default=ROUND_LLM_SLOTS, help="LLM candidates per chapter")
    er.add_argument("--supplement", type=int, default=8, help="supplement chapters in the round")
    er.add_argument(
        "--judge",
        choices=("standard", "short"),
        default="standard",
        help="which title the ranker orders (short: the podcast-app title, review/62 §14)",
    )
    er.add_argument("runs", type=Path, nargs="+")
    sr = sub.add_parser("score-round", help="score saved answers (JSON export) for a round")
    sr.add_argument("--name", default="r1")
    sr.add_argument("answers", type=Path)
    ch = sub.add_parser("chain", help="run the frozen d + fallback chain (direct calls)")
    ch.add_argument("--split", choices=("dev", "test"), default="test")
    ch.add_argument("--workers", type=int, default=2)
    ch.add_argument(
        "--tag",
        default="chain",
        help="result file is TAG-d-SPLIT.json; checkpoints are TAG1-, TAG2-, ... (one per stage)",
    )
    cc = sub.add_parser("compose-chain", help="estimate the chain from full run files, no calls")
    cc.add_argument("runs", type=Path, nargs="+", help="variant d run files in chain order")
    sc = sub.add_parser("score", help="validate run files; print summaries")
    sc.add_argument("runs", type=Path, nargs="+")
    rb = sub.add_parser("rubric", help="absolute rubric (review/62 §14) for run files")
    rb.add_argument("--surface", choices=("app", "page"), action="append")
    rb.add_argument("runs", type=Path, nargs="+")
    rc = sub.add_parser("rubric-chain", help="rubric of what production serves from runs in order")
    rc.add_argument("runs", type=Path, nargs="+", help="variant d run files in chain order")
    rr = sub.add_parser("rubric-round", help="rubric vs a ranked round's order (agreement)")
    rr.add_argument("--surface", choices=("app", "page"), default="page")
    rr.add_argument("--verbose", action="store_true", help="list the disagreeing pairs")
    rr.add_argument("names", nargs="+")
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
        prompt = effective_prompt(args.variant, args.prompt)
        for model in args.model:
            params = {}
            for item in args.request_param:
                key, _, raw = item.partition("=")
                params[key] = json.loads(raw)
            run = run_variant(
                args.variant,
                model,
                args.split,
                args.workers,
                args.limit,
                args.route,
                params,
                tag=args.tag,
                prompt_version=prompt,
                bundle_chapters=args.bundle_chapters,
                route_max=args.route_max,
            )
            stem = args.tag + run_stem(
                args.variant, model, args.split, prompt, args.bundle_chapters
            )
            out = results_dir / f"{stem}.json"
            out.write_text(json.dumps(run, indent=1, ensure_ascii=False) + "\n", "utf-8")
            print(json.dumps({"model": model, **score_run(run)["summary"]}), flush=True)
        return 0
    if args.cmd == "export-round":
        payload, key = export_round(args.name, args.runs, args.slots, args.supplement, args.judge)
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
        result = run_chain(args.split, args.workers, tag=args.tag)
        out = results_dir / f"{args.tag}-d-{args.split}.json"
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
    if args.cmd == "rubric":
        for path in args.runs:
            run = json.loads(path.read_text(encoding="utf-8"))
            scored = (score_run(run) if "calls" in run else score_candidates(run))["chapters"]
            for surface in args.surface or ("app", "page"):
                summary = summarize_rubric(rubric_chapters(scored, surface))
                print(json.dumps({"run": path.name, "surface": surface, **summary}))
        return 0
    if args.cmd == "rubric-chain":
        print(json.dumps({"chain": [p.name for p in args.runs], **rubric_chain(args.runs)}))
        return 0
    if args.cmd == "rubric-round":
        for name in args.names:
            result = rubric_round(name, args.surface)
            if not args.verbose:
                result.pop("disagreements")
            print(json.dumps(result, indent=1, ensure_ascii=False))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
