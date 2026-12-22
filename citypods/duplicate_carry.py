"""Move a duplicate record's work onto the record that is kept, so removing it loses nothing.

Two records for one recording were processed separately, so either may hold a transcript, tags,
judgments or chapters the other lacks. :func:`carry_over` fills the kept record's gaps in place.
It returns why a record must stay when something on it cannot be moved safely. What the kept
record already has is never replaced; the pruning script archives the removed record whole.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Mapping

from citypods.judging import subjects

# Fields that describe the record itself or its own media, never moved across.
_OWN_FIELDS = frozenset(
    {
        "uid",
        "provider_guid",
        "title",
        "body",
        "published",
        "media_kind",
        "video_url",
        "duration",
        "source_duration_seconds",
        "served_duration_seconds",
        "sources",
        "timeline",
        "audio",
        "media_availability",
        "integrity",
        "stage_completion",
        "links",
        "judging",
    }
)
# Tag output and its bookkeeping move together or not at all.
_TAG_FIELDS = (
    "tags",
    "chapter_tags",
    "llm_tag_candidates",
    "tags_llm_call_attempts",
    "tags_llm_recipe_hash",
    "tags_spec_hash",
    "tags_input_fingerprint",
)
_TAG_CONTENT = ("tags", "chapter_tags", "llm_tag_candidates")
# Positions in these are on the served clock, so they only fit a record cut the same way.
_TIMED_FIELDS = frozenset(
    {
        "transcript",
        "provider_transcript",
        "speakers",
        "chapters",
        "chapters_basis",
        "generated_chapters",
        "generated_chapters_spec_hash",
        "generated_agenda_candidates",
        "moments",
        "slides",
        "chapter_tags",
    }
)
_STAGES_FOR_FIELD = {
    "transcript": ("transcript",),
    "tags": ("tags",),
    "generated_agenda_candidates": ("chapter_agenda", "chapter_locator"),
    "generated_chapters": ("generated_chapters",),
    "moments": ("moments", "moment-admission", "video-clips"),
    "speakers": ("native_diarize", "speaker_identity"),
    "slides": ("slides",),
    "resources": ("resources",),
    "agenda_text": ("agenda_text",),
    "minutes_text": ("minutes_text",),
}


def _has(record: Mapping, field: str) -> bool:
    value = record.get(field)
    if field == "transcript":  # a block of retry counters alone is not a transcript
        return isinstance(value, Mapping) and bool(value.get("key") or value.get("words_key"))
    return value not in (None, "", [], {})


def _cut(record: Mapping) -> list[tuple]:
    segments = (record.get("timeline") or {}).get("segments") or []
    names = ("kind", "source_start", "source_end", "served_start", "served_end")
    return [
        tuple(round(v, 2) if isinstance(v, float) else v for v in (s.get(n) for n in names))
        for s in segments
    ]


def _same_clock(kept: Mapping, removed: Mapping) -> bool:
    """Whether a time in one record's audio is the same moment in the other's."""
    cut = _cut(removed)
    if _cut(kept) != cut:
        return False
    lengths = [r.get("served_duration_seconds") for r in (kept, removed)]
    if None in lengths:
        return bool(cut)  # with no cut list either, nothing shows the two are aligned
    return abs(float(lengths[0]) - float(lengths[1])) <= 1.0


def _renamed(value: object, old_uid: str, new_uid: str) -> object:
    """``value`` with every field that *is* the old UID pointed at the new one."""
    if isinstance(value, dict):
        return {k: _renamed(v, old_uid, new_uid) for k, v in value.items()}
    if isinstance(value, list):
        return [_renamed(v, old_uid, new_uid) for v in value]
    return new_uid if value == old_uid else value


def _candidates(record: Mapping) -> Iterable[tuple[Callable, Mapping]]:
    for row in record.get("llm_tag_candidates") or []:
        yield subjects.tag_subject_id, row
    moments = record.get("moments") or {}
    for field, make_id in (
        ("summary_candidates", subjects.summary_subject_id),
        ("pullquote_candidates", subjects.moment_subject_id),
        ("decision_candidates", subjects.decision_subject_id),
    ):
        for row in moments.get(field) or []:
            yield make_id, row
    if moments.get("episode_summary"):
        yield subjects.episode_summary_subject_id, moments["episode_summary"]


def _carry_judging(kept: dict, removed: Mapping, old_uid: str, new_uid: str) -> bool:
    """Add the removed record's judgments under the subject ids the kept record will ask for."""
    judging = removed.get("judging")
    if not isinstance(judging, Mapping) or not judging:
        return False
    new_ids = {
        make_id(old_uid, row): make_id(new_uid, row)
        for make_id, row in _candidates(removed)
        if isinstance(row, Mapping)
    }
    target = copy.deepcopy(kept.get("judging") or {})
    for name, value in judging.items():
        if name != "subjects":
            target.setdefault(name, copy.deepcopy(value))
    entries = target.setdefault("subjects", {})
    added = False
    for subject_id, entry in (judging.get("subjects") or {}).items():
        new_id = new_ids.get(subject_id, subject_id)
        if new_id not in entries:
            entries[new_id] = _renamed(_renamed(entry, subject_id, new_id), old_uid, new_uid)
            added = True
    if added:
        kept["judging"] = target
    return added


def carry_over(kept: dict, removed: Mapping) -> tuple[list[str], str | None]:
    """Fill gaps in ``kept`` from ``removed``; returns ``(moved fields, reason to keep removed)``.

    With a reason, ``kept`` is left untouched.
    """
    old_uid, new_uid = str(removed.get("uid") or ""), str(kept.get("uid") or "")
    if (removed.get("audio") or {}).get("key") and not (kept.get("audio") or {}).get("key"):
        return [], "only the duplicate has hosted audio"

    fields = [f for f in removed if f not in _OWN_FIELDS and f not in _TAG_FIELDS]
    fields = [f for f in fields if _has(removed, f) and not _has(kept, f)]
    if not any(_has(kept, f) for f in _TAG_CONTENT) and any(_has(removed, f) for f in _TAG_CONTENT):
        fields += [f for f in _TAG_FIELDS if _has(removed, f)]
    timed = sorted(_TIMED_FIELDS.intersection(fields))
    if timed and not _same_clock(kept, removed):
        return [], f"{', '.join(timed)} are timed against a different cut"

    for field in fields:
        kept[field] = _renamed(copy.deepcopy(removed[field]), old_uid, new_uid)
    moved = list(fields)
    if _carry_judging(kept, removed, old_uid, new_uid):
        moved.append("judging")
    links = {**(removed.get("links") or {}), **(kept.get("links") or {})}
    if links != (kept.get("links") or {}):
        kept["links"] = links
        moved.append("links")
    stages = dict(kept.get("stage_completion") or {})
    for field in moved:
        for stage in _STAGES_FOR_FIELD.get(field, ()):
            done = (removed.get("stage_completion") or {}).get(stage)
            if done is not None and (field == "transcript" or stage not in stages):
                stages[stage] = copy.deepcopy(done)
    if stages:
        kept["stage_completion"] = stages
    return moved, None


# Blocks whose object keys name their record: the pipeline reads ``{uid}-asr-`` to tell its own
# transcripts from official ones, so a moved file must be re-filed under the kept UID.
_NAMED_BLOCKS = ("transcript", "provider_transcript", "speakers")


def object_copies(record: Mapping, fields: Iterable[str], old_uid: str, new_uid: str) -> dict:
    """``{old key: new key}`` for the files in moved ``fields`` that are named after ``old_uid``."""
    copies: dict[str, str] = {}

    def walk(value: object) -> None:
        if isinstance(value, Mapping):
            for name, item in value.items():
                if str(name).endswith("key") and isinstance(item, str):
                    head, _, base = item.rpartition("/")
                    if base.startswith(f"{old_uid}-"):
                        copies[item] = f"{head}/{new_uid}{base[len(old_uid) :]}"
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for field in fields:
        if field in _NAMED_BLOCKS:
            walk(record.get(field))
    return copies


def repoint(record: dict, fields: Iterable[str], copies: Mapping[str, str]) -> None:
    """Point the moved ``fields`` of ``record`` (keys and URLs) at the copied files."""
    names = {old.rpartition("/")[2]: new.rpartition("/")[2] for old, new in copies.items()}

    def walk(value: object) -> object:
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, str):
            head, slash, base = value.rpartition("/")
            return f"{head}{slash}{names[base]}" if base in names else value
        return value

    for field in fields:
        if field in _NAMED_BLOCKS and field in record:
            record[field] = walk(record[field])
