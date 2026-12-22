"""Build the static, client-side meeting search index.

The index is generated from durable episode records, never rendered HTML.  Search is a render
concern: it reads already-produced content-addressed sidecars, makes no provider requests, and
publishes one bounded JSON shard per source for lazy browser loading.
"""

from __future__ import annotations

import gc
import gzip
import hashlib
import json
import logging
import re
import shutil
import signal
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from citypods import joint_participants
from citypods.archive_visibility import archive_policy_hash, is_archive_only, load_archive_index
from citypods.bodies import matches, source_body_filter, source_body_inclusions
from citypods.chapters import episode_served_chapters
from citypods.feeds import episode_resource_links, meeting_page_url
from citypods.models import City, Episode
from citypods.publication_selection import load_selection_index, select_search_publication
from citypods.records import load_records, record_to_episode, source_key, visible_records
from citypods.site import _clean_body_label
from citypods.tags import chapter_id

SEARCH_SCHEMA_VERSION = 4
SEARCH_CACHE_VERSION = "5"
SEARCH_ASSET = "minisearch-7.1.2.js"
SEARCH_LICENSE = "LICENSES/minisearch-7.1.2.txt"
SEARCH_FIELDS = (
    "title",
    "body",
    "city",
    "city_label",
    "date",
    "description",
    "tags",
    "link_labels_text",
    "chapters_text",
    "agenda_text",
    "backup_text",
    "backup_labels_text",
    "minutes_text",
    "roster_text",
    "votes_text",
    "transcript_text",
)
SHARD_SOFT_GZIP_BYTES = 1_000_000
SHARD_HARD_GZIP_BYTES = 2_000_000
SHARD_GZIP_COMPRESSLEVEL = 6
_MAX_TRANSCRIPT_SEGMENTS = 20_000
_MAX_TRANSCRIPT_TEXT_CHARS = 200_000
_MAX_TEXT_CHARS = 200_000
_MAX_ARTIFACT_CACHE_BYTES = 64 * 1024 * 1024


class _BoundedArtifactCache:
    """In-memory byte cache bounded by total payload size to prevent runner OOM."""

    def __init__(self, max_bytes: int = _MAX_ARTIFACT_CACHE_BYTES) -> None:
        self._max_bytes = max(0, max_bytes)
        self._entries: OrderedDict[str, bytes] = OrderedDict()
        self._total_bytes = 0

    def __contains__(self, key: object) -> bool:
        return key in self._entries

    def __getitem__(self, key: str) -> bytes:
        self._entries.move_to_end(key)
        return self._entries[key]

    def __setitem__(self, key: str, value: bytes) -> None:
        if len(value) > self._max_bytes:
            return
        prior = self._entries.pop(key, None)
        if prior is not None:
            self._total_bytes -= len(prior)
        self._entries[key] = value
        self._total_bytes += len(value)
        while self._total_bytes > self._max_bytes and self._entries:
            _, evicted = self._entries.popitem(last=False)
            self._total_bytes -= len(evicted)

    def clear(self) -> None:
        self._entries.clear()
        self._total_bytes = 0


def _clean(value: Any, limit: int = _MAX_TEXT_CHARS) -> str:
    if value is None:
        return ""
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text[:limit]


def _text_values(value: Any) -> list[str]:
    """Flatten small structured fields used by present/future tag, vote, and roster stages."""
    if value is None:
        return []
    if isinstance(value, str | int | float):
        return [_clean(value, 10_000)]
    if isinstance(value, dict):
        values: list[str] = []
        for key, item in value.items():
            # confidence/explanation/source are LLM-tag bookkeeping, not searchable content —
            # letting them through would leak a raw model sentence and a numeric confidence
            # score into the public per-episode search field and site-wide tag facet.
            if key not in {
                "evidence",
                "source_url",
                "method",
                "chapter_index",
                "confidence",
                "explanation",
                "source",
            }:
                values.extend(_text_values(item))
        return values
    if isinstance(value, list | tuple):
        values: list[str] = []
        for item in value:
            values.extend(_text_values(item))
        return values
    return []


def _read_artifact(
    storage: Any, key: str | None, *, cache: dict[str, bytes] | _BoundedArtifactCache
) -> bytes | None:
    """Read a sidecar once without retaining temporary files or touching a provider endpoint."""
    if not key or storage is None or not hasattr(storage, "get_file"):
        return None
    if key in cache:
        return cache[key]
    with tempfile.TemporaryDirectory(prefix="citypods-search-") as tmp:
        path = Path(tmp) / "artifact"
        try:
            if not storage.get_file(key, path) or not path.exists():
                return None
            data = path.read_bytes()
        except Exception:
            return None
    # Per-field extractors bound what reaches the public shard.  Do not byte-truncate JSON here:
    # that turns an otherwise valid word/backup sidecar into invalid JSON and silently loses it.
    cache[key] = data
    return data


def _json_bytes(data: bytes | None) -> Any:
    if not data:
        return None
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _storage_key_from_public_url(storage: Any, url: str | None) -> str | None:
    """Recover an old sidecar key when only its own public URL was persisted.

    Older R3 records predate the explicit ``*_artifact_key`` fields.  We only reverse URLs that
    exactly live under this storage object's public prefix, avoiding arbitrary URL fetches and path
    traversal-like keys.
    """
    if not url or storage is None or not hasattr(storage, "public_url"):
        return None
    try:
        raw_prefix = str(storage.public_url(""))
    except Exception:
        return None
    parsed = urlsplit(url)
    prefixes = {
        raw_prefix if raw_prefix.endswith("/") else f"{raw_prefix}/",
        f"{raw_prefix.rstrip('/')}/",
    }
    prefix = next((candidate for candidate in prefixes if url.startswith(candidate)), None)
    if parsed.query or parsed.fragment or prefix is None:
        return None
    key = url[len(prefix) :]
    if not key or key.startswith("/") or any(part in {"", ".", ".."} for part in key.split("/")):
        return None
    return key


def _artifact_key(ep: Episode, kind: str, storage: Any) -> str | None:
    links = ep.links or {}
    if kind == "transcript":
        return ep.transcript_words_key or _storage_key_from_public_url(
            storage, ep.transcript_words_url
        )
    key = links.get(f"{kind}_artifact_key")
    if key:
        return str(key)
    # The initial R3 sidecars stored public artifact URLs before explicit object keys were added.
    # Prefer that URL over the similarly named provider-source URL on the Episode itself.
    artifact_url = links.get(f"{kind}_artifact")
    if artifact_url:
        recovered = _storage_key_from_public_url(storage, str(artifact_url))
        if recovered:
            return recovered
    url_field = {
        "agenda_text": "agenda_text_url",
        "agenda_backup": "agenda_backup_url",
        "minutes_text": "minutes_text_url",
    }.get(kind)
    return (
        _storage_key_from_public_url(storage, getattr(ep, url_field, None)) if url_field else None
    )


def _transcript_segments(
    data: bytes | None, chapters: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    payload = _json_bytes(data)
    if not isinstance(payload, dict):
        return []
    segments: list[dict[str, Any]] = []
    text_chars = 0
    for item in payload.get("segments") or []:
        if not isinstance(item, dict) or not item.get("text"):
            continue
        try:
            start = max(0.0, float(item.get("start", 0)))
        except (TypeError, ValueError):
            start = 0.0
        text = _clean(item["text"], min(12_000, _MAX_TRANSCRIPT_TEXT_CHARS - text_chars))
        if not text:
            continue
        chapter = None
        for index, candidate in enumerate(chapters or []):
            if start >= candidate["start"] and (
                index == len(chapters) - 1 or start < chapters[index + 1]["start"]
            ):
                chapter = candidate.get("id")
                break
        segments.append({"text": text, "start": round(start, 3), "chapter_id": chapter})
        text_chars += len(text)
        if len(segments) >= _MAX_TRANSCRIPT_SEGMENTS or text_chars >= _MAX_TRANSCRIPT_TEXT_CHARS:
            break
    return segments


def _document_text(data: bytes | None, *, backup: bool = False) -> tuple[str, list[str]]:
    if not data:
        return "", []
    if not backup:
        try:
            return _clean(data.decode("utf-8", errors="replace")), []
        except UnicodeDecodeError:  # defensive: retained for non-standard decoder implementations
            return "", []
    payload = _json_bytes(data)
    if not isinstance(payload, dict):
        return "", []
    parts = [_clean(payload.get("text"))]
    labels: list[str] = []
    for link in payload.get("links") or []:
        if not isinstance(link, dict):
            continue
        label = _clean(link.get("label"), 500)
        if label:
            labels.append(label)
        text = _clean(link.get("text"))
        if text:
            parts.append(text)
    return _clean(" ".join(part for part in parts if part)), labels


def _availability(ep: Episode) -> tuple[str, bool]:
    if ep.media_availability is None:
        return "unknown", False
    return ep.media_availability.effective_state(), ep.media_availability.is_withheld()


def _record_to_document(
    city: City,
    record: dict[str, Any],
    *,
    base_url: str,
    storage: Any,
    artifact_cache: dict[str, bytes] | _BoundedArtifactCache,
    participants: tuple[joint_participants.Participant, ...] = (),
) -> dict[str, Any] | None:
    # The aggregate is a discovery/reconciliation view.  A suppressed overlap already has a
    # durable canonical record in its dedicated source, so indexing it would recreate duplicates.
    integrity = record.get("integrity") if isinstance(record.get("integrity"), dict) else {}
    if integrity.get("aggregate_suppressed"):
        return None
    ep = record_to_episode(record)
    if not ep.uid:
        return None
    city_key = city.city_entity or city.slug
    city_label = city.podcast_author or city.city_entity or city.slug
    raw_body = ep.body or city.source.get("body") or city.podcast_title
    body = _clean_body_label(raw_body, city)
    availability, withheld = _availability(ep)
    chapters: list[dict[str, Any]] = []
    chapter_annotations = {
        annotation.get("chapter_id"): annotation
        for annotation in ep.chapter_tags
        if isinstance(annotation, dict)
    }
    for index, chapter in enumerate(episode_served_chapters(ep, with_source_index=True)):
        if not chapter.get("title"):
            continue
        try:
            start = round(float(chapter.get("start", 0)), 3)
        except (TypeError, ValueError):
            start = 0.0
        cid = chapter_id(ep, chapter, index)
        chapters.append(
            {
                "id": cid,
                "title": _clean(chapter["title"], 2_000),
                "start": start,
                "tags": [
                    tag.get("id")
                    for tag in (chapter_annotations.get(cid) or {}).get("tags", [])
                    if isinstance(tag, dict) and tag.get("id")
                ],
            }
        )
    agenda_data = _read_artifact(
        storage, _artifact_key(ep, "agenda_text", storage), cache=artifact_cache
    )
    backup_data = _read_artifact(
        storage, _artifact_key(ep, "agenda_backup", storage), cache=artifact_cache
    )
    minutes_data = _read_artifact(
        storage, _artifact_key(ep, "minutes_text", storage), cache=artifact_cache
    )
    transcript_data = _read_artifact(
        storage, _artifact_key(ep, "transcript", storage), cache=artifact_cache
    )
    agenda_text, _ = _document_text(agenda_data)
    backup_text, backup_labels = _document_text(backup_data, backup=True)
    minutes_text, _ = _document_text(minutes_data, backup=True)
    tags = [_clean(tag, 500) for tag in _text_values(record.get("tags") or getattr(ep, "tags", []))]
    admitted_quotes = " ".join(
        str(row.get("quote") or "")
        for row in ep.moment_pullquote_candidates
        if isinstance(row, dict) and row.get("admission") in {"admitted", "admitted_text_only"}
    )
    date = ep.published.date().isoformat()
    document = {
        "id": ep.uid,
        "uid": ep.uid,
        "title": _clean(ep.title, 2_000),
        "body": _clean(body, 1_000),
        "city": city_key,
        "city_label": _clean(city_label, 1_000),
        "date": date,
        "date_label": ep.published.strftime("%B %d, %Y").replace(" 0", " "),
        "year": ep.published.year,
        "media_availability_state": availability,
        "is_withheld": withheld,
        "page_url": meeting_page_url(city, ep, base_url),
        "links": [{"label": label, "url": url} for label, url in episode_resource_links(ep)],
        "tags": tags,
        "chapters": chapters,
        "segments": _transcript_segments(transcript_data, chapters),
        "agenda_text": agenda_text or None,
        "backup_text": backup_text or None,
        "backup_labels": backup_labels,
        "minutes_text": minutes_text or None,
        "roster_text": " ".join(_text_values(ep.minutes_roster)),
        "votes_text": " ".join(_text_values(ep.minutes_votes)),
        "description": _clean(
            " ".join(part for part in (ep.summary or ep.description, admitted_quotes) if part)
        ),
    }
    if participants:
        # review/63: proven ledger participants only; filter-only (not in SEARCH_FIELDS), additive,
        # and the label-derived ``body`` is kept as-is.  Absent for UIDs without a ledger row.
        document["official_label"] = document["body"]
        document["participants"] = [
            {"body_id": p.body_id, "label": _clean(p.label, 1_000)} for p in participants
        ]
    return document


def _shard_source(cities: Iterable[City]) -> dict[str, City]:
    representatives: dict[str, City] = {}
    for city in cities:
        representatives.setdefault(source_key(city), city)
    return representatives


def _shard_cities(cities: Iterable[City]) -> dict[str, list[City]]:
    grouped: dict[str, list[City]] = {}
    for city in cities:
        grouped.setdefault(source_key(city), []).append(city)
    return grouped


def _city_for_record(
    candidates: list[City], record: dict[str, Any], *, owner: City | None = None
) -> City:
    """Prefer a body-specific feed when one shares this source's record store."""
    if owner is not None:
        return owner
    body = str(record.get("body") or "").casefold()
    provider_guid = str(record.get("provider_guid") or "")
    for city in candidates:
        configured = source_body_filter(city.source)
        inclusions = source_body_inclusions(city.source)
        if provider_guid and any(
            provider_guid == inclusion.provider_guid for inclusion in inclusions
        ):
            return city
        if body:
            selectors = (configured,) if isinstance(configured, str) else configured or ()
            if any(matches(body, selector) for selector in selectors):
                return city
    return next((city for city in candidates if not source_body_filter(city.source)), candidates[0])


def _owner_resolver(candidates: list[City], plan: Any) -> Callable[[dict[str, Any]], City]:
    """Per-source record → owning-feed resolver, memoized on (body, provider GUID).

    ``_city_for_record`` re-parses every candidate feed's body selectors on each call, and a source
    can carry dozens of feeds (Fort Worth has ~50), so resolving per record made the record loop
    quadratic in feeds. Its inputs — this source's candidates plus the record's own body/GUID — are
    fixed for a whole source, so the answer is cacheable.
    """
    resolved: dict[tuple[str, str], City] = {}

    def resolve(record: dict[str, Any]) -> City:
        owner = plan.owner_by_uid.get(str(record.get("uid") or ""))
        if owner is not None:
            return owner
        key = (
            str(record.get("body") or "").casefold(),
            str(record.get("provider_guid") or ""),
        )
        city = resolved.get(key)
        if city is None:
            city = _city_for_record(candidates, record)
            resolved[key] = city
        return city

    return resolve


def _record_hasher(
    candidates: list[City],
    plan: Any,
    archive_version: str | None,
    participants: Mapping[str, Any],
) -> Callable[[dict[str, Any], str], str]:
    """Hash one record's cache inputs for a single source."""

    def hash_record(record: dict[str, Any], base: str) -> str:
        uid = str(record["uid"])
        return _shard_hash(
            {uid: record},
            candidates,
            base,
            selection=plan,
            archive_hash=archive_version or "",
            participants=participants,
        )

    return hash_record


def _legacy_record_hasher(
    public_by_uid: Mapping[str, dict[str, Any]],
    record_hash: Callable[[dict[str, Any], str], str],
    base_url: str,
) -> Callable[[str], str]:
    """The pre-migration absolute-base-URL record hash, computed only when it is compared."""
    cache: dict[str, str] = {}

    def legacy(uid: str) -> str:
        value = cache.get(uid)
        if value is None:
            value = record_hash(public_by_uid[uid], base_url)
            cache[uid] = value
        return value

    return legacy


def _facet_bodies(document: Mapping[str, Any]) -> set[str]:
    """Body facet values for one document: its own label plus proven ledger participants.

    A UID counts once per facet value (a set), never more than once per value.
    """
    bodies = {document["body"]} if document["body"] else set()
    bodies.update(p["label"] for p in document.get("participants", ()) if p.get("label"))
    return bodies


def _search_record_inputs(record: dict[str, Any]) -> dict[str, Any]:
    """The durable fields that can change an emitted search document.

    Availability probes and audio materialization bookkeeping change frequently but do not alter
    search output.  Excluding them makes the render cache useful instead of rebuilding every shard
    after routine health checks.
    """
    transcript = record.get("transcript") if isinstance(record.get("transcript"), dict) else {}
    availability = (
        record.get("media_availability")
        if isinstance(record.get("media_availability"), dict)
        else {}
    )
    integrity = record.get("integrity") if isinstance(record.get("integrity"), dict) else {}
    agenda = record.get("agenda_text") if isinstance(record.get("agenda_text"), dict) else {}
    backup = record.get("agenda_backup") if isinstance(record.get("agenda_backup"), dict) else {}
    minutes = record.get("minutes_text") if isinstance(record.get("minutes_text"), dict) else {}
    return {
        "uid": record.get("uid"),
        "title": record.get("title"),
        "body": record.get("body"),
        "published": record.get("published"),
        "summary": record.get("summary"),
        "description": record.get("description"),
        "links": record.get("links"),
        "tags": record.get("tags"),
        "chapter_tags": record.get("chapter_tags"),
        "agenda_text_url": agenda.get("url"),
        "agenda_backup_url": backup.get("url"),
        "minutes_text_url": minutes.get("url"),
        "minutes_votes": record.get("minutes_votes"),
        "minutes_roster": record.get("minutes_roster"),
        "transcript_words_key": transcript.get("words_key"),
        "transcript_words_url": transcript.get("words_url"),
        "chapters": record.get("chapters"),
        "source_chapters": record.get("source_chapters"),
        "chapters_basis": record.get("chapters_basis"),
        "timeline": record.get("timeline"),
        "availability": {
            "state": availability.get("state"),
            "operator_override": availability.get("operator_override"),
        },
        "aggregate_suppressed": integrity.get("aggregate_suppressed"),
    }


def _shard_hash(
    records: dict[str, Any],
    candidates: list[City],
    base_url: str,
    *,
    selection: Any = None,
    archive_hash: str = "",
    participants: Mapping[str, Any] | None = None,
) -> str:
    """Hash only local, durable inputs so unchanged shards skip sidecar reads and writes."""
    payload = {
        "version": SEARCH_CACHE_VERSION,
        "base_url": base_url.rstrip("/"),
        "records": {uid: _search_record_inputs(record) for uid, record in records.items()},
        "views": [
            {
                "slug": city.slug,
                "body": city.source.get("body"),
                "body_any": city.source.get("body_any"),
                "body_includes": city.source.get("body_includes"),
                **(
                    {"body_exact": city.source["body_exact"]} if "body_exact" in city.source else {}
                ),
                "entity": city.city_entity,
                "title": city.podcast_title,
                "author": city.podcast_author,
            }
            for city in candidates
        ],
    }
    if selection is not None and selection.policy_hash:
        payload["publication_selection"] = {
            "policy_hash": selection.policy_hash,
            "selected_uids": selection.selected_uids,
        }
    if archive_hash:
        payload["archive_only"] = archive_hash
    scoped = {
        uid: [[p.body_id, p.label] for p in participants[uid]]
        for uid in records
        if participants and uid in participants
    }
    if scoped:
        payload["participants"] = scoped
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _coverage(documents: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Return an exact, additive transcript-coverage numerator and denominator."""
    values = list(documents)
    return {
        "episode_count": len(values),
        "transcript_episode_count": sum(bool(document["segments"]) for document in values),
    }


def _write_search_asset(output_dir: Path) -> None:
    assets = Path(__file__).resolve().parent / "assets"
    sources = [(relative, assets / relative) for relative in (SEARCH_ASSET, SEARCH_LICENSE)]
    for _, source in sources:
        if not source.is_file():
            raise FileNotFoundError(f"missing vendored search asset: {source}")
    for relative, source in sources:
        target = output_dir / "assets" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _partial_cache_path(partials_dir: Path, src_key: str) -> Path:
    return partials_dir / f"{src_key}.json"


def _load_source_partial(partials_dir: Path, src_key: str) -> dict[str, Any] | None:
    path = _partial_cache_path(partials_dir, src_key)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _save_source_partial(partials_dir: Path, src_key: str, partial: dict[str, Any]) -> None:
    partials_dir.mkdir(parents=True, exist_ok=True)
    path = _partial_cache_path(partials_dir, src_key)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(partial, sort_keys=True) + "\n")
    tmp.replace(path)


def _migrate_legacy_partials(
    cache: dict[str, Any] | None,
    partials_dir: Path | None,
    valid_sources: Iterable[str],
) -> None:
    if cache is None or partials_dir is None:
        return
    legacy = cache.pop("partials", None)
    if not isinstance(legacy, dict) or not legacy:
        return
    valid = set(valid_sources)
    for src_key in list(legacy):
        entry = legacy.pop(src_key)
        if src_key in valid and isinstance(entry, dict):
            dest = _partial_cache_path(partials_dir, src_key)
            if not dest.exists():
                _save_source_partial(partials_dir, src_key, entry)


def build_search_index(
    state_dir: str | Path,
    cities: Iterable[City],
    output_dir: str | Path,
    base_url: str,
    *,
    storage: Any = None,
    cache: dict[str, Any] | None = None,
    stop: Callable[[], bool] | None = None,
    partials_dir: str | Path | None = None,
    on_checkpoint: Callable[[], None] | None = None,
    participants_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    """Build deterministic source shards and return the small public manifest.

    ``cache`` belongs in the existing render cache.  It makes the normal scheduled run avoid
    downloading every transcript/document sidecar when the durable records are unchanged.  ``stop``
    is checked before each restartable source/record unit.  A stopped build leaves the last complete
    manifest intact and returns ``None`` so its caller can avoid advertising a partial first build.
    """
    state_dir = Path(state_dir)
    output_dir = Path(output_dir)
    search_dir = output_dir / "data" / "search"
    all_cities = list(cities)
    representatives = _shard_source(all_cities)
    candidates_by_source = _shard_cities(all_cities)
    selection_index = load_selection_index(all_cities)
    archive_index = load_archive_index(all_cities)
    stored_by_source = {src_key: load_records(state_dir, src_key) for src_key in representatives}
    records_by_source = {k: visible_records(v) for k, v in stored_by_source.items()}
    plans = {
        src_key: select_search_publication(selection_index, src_key, records)
        for src_key, records in records_by_source.items()
    }
    for plan in plans.values():
        if plan.held:
            logging.getLogger(__name__).warning(
                "Search publication selection held: %s", plan.diagnostics
            )
            return None
    # Validate all identities before touching any shard so a conflict preserves the complete index.
    try:
        for src_key, records in records_by_source.items():
            for record in records.values():
                is_archive_only(archive_index, src_key, record)
    except ValueError as exc:
        logging.getLogger(__name__).warning("Search archive visibility held: %s", exc)
        return None
    # review/63: proven joint-meeting participants per source; a malformed ledger holds the build.
    ledger_dir = Path(participants_dir) if participants_dir is not None else None
    participants_by_source: dict[str, dict[str, tuple[joint_participants.Participant, ...]]] = {}
    try:
        for src_key in records_by_source:
            rows = joint_participants.load_source_ledger(
                src_key,
                ledger_dir or joint_participants.LEDGER_DIR,
                body_ids={city.slug for city in candidates_by_source[src_key]},
                # A ledger row may name a hidden duplicate; that is not an unknown UID.
                known_uids={str(uid) for uid in stored_by_source[src_key]},
            )
            participants_by_source[src_key] = joint_participants.proven_participants(rows)
    except joint_participants.LedgerError as exc:
        logging.getLogger(__name__).warning("Search participant ledger held: %s", exc)
        return None
    search_dir.mkdir(parents=True, exist_ok=True)
    resolved_partials_dir = Path(partials_dir) if partials_dir is not None else None
    _migrate_legacy_partials(cache, resolved_partials_dir, representatives)
    cache_shards = cache.setdefault("shards", {}) if cache is not None else {}
    partials = (
        cache.setdefault("partials", {})
        if cache is not None and resolved_partials_dir is None
        else {}
    )
    artifact_cache = _BoundedArtifactCache()
    manifest: list[dict[str, Any]] = []
    wanted_names = {"manifest.json"}

    for src_key, city in sorted(representatives.items()):
        filename = f"{src_key}.json"
        wanted_names.add(filename)
        shard_path = search_dir / filename
        records = records_by_source[src_key]
        plan = plans[src_key]
        candidates = candidates_by_source[src_key]
        source_participants = participants_by_source[src_key]
        archive_version = archive_policy_hash(archive_index, src_key)
        owner_city = _owner_resolver(candidates, plan)
        record_hash = _record_hasher(candidates, plan, archive_version, source_participants)

        digest = _shard_hash(
            records,
            candidates,
            base_url,
            selection=plan,
            archive_hash=archive_version,
            participants=source_participants,
        )
        cached = cache_shards.get(src_key)
        if (
            isinstance(cached, dict)
            and cached.get("version") == SEARCH_CACHE_VERSION
            and cached.get("hash") == digest
            and shard_path.exists()
            and isinstance(cached.get("manifest"), dict)
        ):
            manifest.append(cached["manifest"])
            continue

        base_path = urlsplit(base_url).path.rstrip("/")
        partial_hash = _shard_hash(
            {},
            candidates,
            base_path,
            selection=plan,
            archive_hash=archive_version,
        )
        legacy_partial_hash = _shard_hash(
            {},
            candidates,
            base_url,
            selection=plan,
            archive_hash=archive_version,
        )
        partial = (
            _load_source_partial(resolved_partials_dir, src_key)
            if resolved_partials_dir is not None
            else partials.get(src_key)
        )
        if (
            not isinstance(partial, dict)
            or partial.get("version") != SEARCH_CACHE_VERSION
            or partial.get("hash") not in {partial_hash, legacy_partial_hash}
            or not isinstance(partial.get("records"), dict)
        ):
            partial = {"version": SEARCH_CACHE_VERSION, "hash": partial_hash, "records": {}}
            if resolved_partials_dir is None:
                partials[src_key] = partial
        processed = partial["records"]
        documents: list[dict[str, Any]] = []
        public_records = [
            record
            for record in plan.public_items
            if not is_archive_only(archive_index, src_key, record)
        ]
        record_hashes = {
            str(record["uid"]): record_hash(record, base_path) for record in public_records
        }
        # The legacy (absolute-base-URL) hash exists only to keep pre-migration partial caches
        # valid, so compute it on demand: a cold build has nothing to compare against, and a warm
        # one only needs it for the handful of records whose current hash changed. Hashing every
        # record twice was half of this loop's cost.
        public_by_uid = {str(record["uid"]): record for record in public_records}
        legacy_hash = _legacy_record_hasher(public_by_uid, record_hash, base_url)

        for uid in list(processed):
            item = processed[uid]
            if uid not in record_hashes or not isinstance(item, dict):
                del processed[uid]
            elif item.get("hash") != record_hashes[uid]:
                if item.get("hash") != legacy_hash(uid):
                    del processed[uid]
        for record in public_records:
            uid = str(record["uid"])
            if uid in processed:
                document = processed[uid]["document"]
                if document:
                    document["page_url"] = meeting_page_url(
                        owner_city(record), record_to_episode(record), base_url
                    )
                    documents.append(document)
                continue
            if stop is not None and stop():
                if resolved_partials_dir is not None:
                    _save_source_partial(resolved_partials_dir, src_key, partial)
                if cache is not None:
                    cache["last_deferred"] = {
                        "source_key": src_key,
                        "processed_records": len(processed),
                        "total_records": len(public_records),
                        "completed_sources": len(manifest),
                        "total_sources": len(representatives),
                    }
                return None
            document = _record_to_document(
                owner_city(record),
                record,
                base_url=base_url,
                storage=storage,
                artifact_cache=artifact_cache,
                participants=source_participants.get(uid, ()),
            )
            processed[uid] = {"hash": record_hashes[uid], "document": document}
            if document:
                documents.append(document)
        documents.sort(key=lambda document: (document["date"], document["uid"]), reverse=True)
        coverage = _coverage(documents)
        transcript_coverage_pct = (
            round(100 * coverage["transcript_episode_count"] / coverage["episode_count"], 1)
            if coverage["episode_count"]
            else 0.0
        )
        facet_bodies = sorted({body for document in documents for body in _facet_bodies(document)})
        body_coverage = {
            body: _coverage(document for document in documents if body in _facet_bodies(document))
            for body in facet_bodies
        }
        city_key = city.city_entity or city.slug
        city_label = city.podcast_author or city.city_entity or city.slug
        shard = {
            "schema_version": SEARCH_SCHEMA_VERSION,
            "source_key": src_key,
            "city": city_key,
            "city_label": city_label,
            "body": _clean_body_label(city.source.get("body") or city.podcast_title, city),
            "fields": list(SEARCH_FIELDS),
            "documents": documents,
        }
        shard_bytes = (json.dumps(shard, indent=2, sort_keys=True) + "\n").encode()
        shard_path.write_bytes(shard_bytes)
        # Level 6 instead of gzip's default 9: measured on a real 21.5 MB shard, level 6 is ~2x
        # faster (75 vs 38 MB/s) for ~1% larger output. The catalog's shard bytes total several GB,
        # so this is tens of seconds per index build for no practical size cost.
        gzip_bytes = len(gzip.compress(shard_bytes, compresslevel=SHARD_GZIP_COMPRESSLEVEL))
        size_warning = (
            "hard"
            if gzip_bytes > SHARD_HARD_GZIP_BYTES
            else "soft"
            if gzip_bytes > SHARD_SOFT_GZIP_BYTES
            else None
        )
        shard_rel_url = (
            f"{base_path}/data/search/{filename}" if base_path else f"/data/search/{filename}"
        )
        entry = {
            "source_key": src_key,
            "city": city_key,
            "city_label": city_label,
            "body": shard["body"],
            "bodies": facet_bodies,
            "tags": sorted({tag for document in documents for tag in document["tags"]}),
            "shard_url": shard_rel_url,
            **coverage,
            "transcript_coverage_pct": transcript_coverage_pct,
            "body_coverage": body_coverage,
            "shard_bytes": len(shard_bytes),
            "shard_gzip_bytes": gzip_bytes,
            "size_warning": size_warning,
        }
        manifest.append(entry)
        cache_shards[src_key] = {"version": SEARCH_CACHE_VERSION, "hash": digest, "manifest": entry}
        if resolved_partials_dir is not None:
            _save_source_partial(resolved_partials_dir, src_key, partial)
        artifact_cache.clear()
        del partial, processed, documents
        # Young-generation sweep only. #2845 added a full (gen-2) collection here to bound runner
        # memory; a full collection walks the whole live heap, which on a mature catalog (tens of
        # thousands of records plus their timelines) costs ~0.4 s per source — ~30% of the build.
        # Collecting generations 0-1 keeps the per-source garbage bound (measured peak RSS is
        # unchanged) at roughly the cost of doing nothing.
        gc.collect(1)
        if on_checkpoint is not None:
            on_checkpoint()
        # Retain per-record documents so later source edits reuse unchanged sidecars.

    # Cached docs survive deploys.  Remove deleted-source shards and their cache entries so neither
    # browser search nor the next cache hit can serve a retired feed.
    for shard_path in search_dir.glob("*.json"):
        if shard_path.name not in wanted_names:
            shard_path.unlink()
    for src_key in list(cache_shards):
        if src_key not in representatives:
            del cache_shards[src_key]

    for src_key in list(partials):
        if src_key not in representatives:
            del partials[src_key]
    if resolved_partials_dir is not None and resolved_partials_dir.is_dir():
        for partial_file in resolved_partials_dir.glob("*.json"):
            if partial_file.stem not in representatives:
                partial_file.unlink()
    if cache is not None:
        cache.pop("last_deferred", None)
    manifest.sort(key=lambda shard: (shard["city_label"].casefold(), shard["source_key"]))
    manifest_payload = {
        "schema_version": SEARCH_SCHEMA_VERSION,
        "fields": list(SEARCH_FIELDS),
        "shards": manifest,
        "warnings": [
            {"source_key": shard["source_key"], "size_warning": shard["size_warning"]}
            for shard in manifest
            if shard["size_warning"]
        ],
    }
    (search_dir / "manifest.json").write_text(
        json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n"
    )
    _write_search_asset(output_dir)
    return manifest_payload


def build_search_site(
    *,
    state_dir: str | Path,
    output_dir: str | Path,
    context_path: str | Path,
    site_config_path: str | Path = "config/site_config.yml",
    config_dir: str | Path = "config",
    base_url: str | None = None,
) -> str:
    """Build with a resumable working checkpoint and a separate complete publication.

    The only durable inputs are the render job's records and handoff context. Storage is used
    solely by the existing indexer's sidecar readers. No state synchronization or writes occur.
    """
    import time

    from citypods.config import load_city_configs, load_site_config
    from citypods.site import render_index, render_search_page
    from citypods.storage import make_storage

    config = load_site_config(site_config_path)
    defaults = config.get("defaults", {})
    budget = float(defaults.get("search_index_budget_minutes", 120))
    if not 0 < budget <= 120:
        raise ValueError("search_index_budget_minutes must be greater than zero and at most 120")
    deadline = time.monotonic() + budget * 60
    context = json.loads(Path(context_path).read_text())
    resolved_base = base_url if base_url is not None else context["base_url"]
    cities = load_city_configs(config_dir, defaults)
    output = Path(output_dir).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    checkpoint = output.parent / ".citypods-search-checkpoint"
    search_paths = (
        "data/search",
        "search",
        f"assets/{SEARCH_ASSET}",
        f"assets/{SEARCH_LICENSE}",
        ".search-cache.json",
        ".search-partials",
    )

    def overlay(source: Path, target: Path) -> None:
        for relative in search_paths:
            src, dst = source / relative, target / relative
            if not src.exists():
                continue
            if src.is_dir():
                shutil.rmtree(dst, ignore_errors=True)
                shutil.copytree(src, dst)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

    def save_checkpoint(source: Path, name: str) -> None:
        checkpoint.mkdir(parents=True, exist_ok=True)
        replacement = checkpoint / f"{name}-next"
        shutil.rmtree(replacement, ignore_errors=True)
        replacement.mkdir()
        overlay(source, replacement)
        destination = checkpoint / name
        prior = checkpoint / f"{name}-prior"
        shutil.rmtree(prior, ignore_errors=True)
        if destination.exists():
            destination.rename(prior)
        try:
            replacement.rename(destination)
        except BaseException:
            if prior.exists():
                prior.rename(destination)
            raise
        shutil.rmtree(prior, ignore_errors=True)

    def prior_publication() -> str:
        complete = checkpoint / "complete"
        try:
            prior = json.loads((complete / "data/search/manifest.json").read_text())
            if not isinstance(prior["shards"], list):
                raise ValueError("invalid complete search manifest")
            for shard in prior["shards"]:
                filename = shard["shard_url"].rsplit("/", 1)[-1]
                shard_data = json.loads((complete / "data/search" / filename).read_text())
                if not isinstance(shard_data["documents"], list):
                    raise ValueError("invalid complete shard")
            if not (complete / "search/index.html").is_file():
                raise ValueError("missing complete search page")
        except (OSError, ValueError, KeyError, TypeError):
            return "deferred: no complete search index available"
        # Re-render navigation with current feed information, retaining all fresh non-search pages.
        navigation = render_index(
            cities, config, resolved_base, context["feed_info"], search_enabled=True
        )
        meta_path = output / "meta.json"
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        meta["search_shards"] = len(prior["shards"])
        overlay(complete, output)
        (output / "index.html").write_text(navigation)
        meta_path.write_text(json.dumps(meta, indent=2) + "\n")
        return "deferred: retaining complete prior site"

    with tempfile.TemporaryDirectory(prefix=".search-stage-", dir=output.parent) as temporary:
        staged = Path(temporary) / "site"
        shutil.copytree(output, staged)
        overlay(checkpoint / "working", staged)
        cache_path = staged / ".search-cache.json"
        try:
            cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
            if not isinstance(cache, dict):
                cache = {}
        except (OSError, ValueError):
            cache = {}
        enabled = bool(defaults.get("search", True))
        manifest: dict[str, Any] = {"shards": []}
        stop_signal_received = threading.Event()
        previous_handlers: dict[int, Any] = {}
        if threading.current_thread() is threading.main_thread():

            def _handle_stop_signal(_signum: int, _frame: Any) -> None:
                stop_signal_received.set()

            for sig in (signal.SIGTERM, signal.SIGINT):
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_stop_signal)

        def persist_working() -> None:
            cache_path.write_text(json.dumps(cache, sort_keys=True) + "\n")
            save_checkpoint(staged, "working")

        try:
            if enabled:
                built = build_search_index(
                    state_dir,
                    cities,
                    staged,
                    resolved_base,
                    storage=make_storage(config, resolved_base, staged),
                    cache=cache,
                    stop=lambda: stop_signal_received.is_set() or time.monotonic() >= deadline,
                    partials_dir=staged / ".search-partials",
                    on_checkpoint=persist_working,
                )
                persist_working()
                if built is None:
                    status = prior_publication()
                    progress = cache.get("last_deferred")
                    if isinstance(progress, dict):
                        status += (
                            f"; source {progress['source_key']}: "
                            f"{progress['processed_records']}/{progress['total_records']} records; "
                            f"{progress['completed_sources']}/{progress['total_sources']} sources"
                        )
                    return status
                manifest = built
                page = staged / "search" / "index.html"
                page.parent.mkdir(parents=True, exist_ok=True)
                page.write_text(render_search_page(config, resolved_base))
                cache_path.write_text(json.dumps(cache, sort_keys=True) + "\n")
            else:
                shutil.rmtree(staged / "search", ignore_errors=True)
                shutil.rmtree(staged / "data" / "search", ignore_errors=True)
                (staged / "assets" / SEARCH_ASSET).unlink(missing_ok=True)
                (staged / "assets" / SEARCH_LICENSE).unlink(missing_ok=True)
                shutil.rmtree(staged / ".search-partials", ignore_errors=True)
                cache_path.unlink(missing_ok=True)
            (staged / "index.html").write_text(
                render_index(
                    cities, config, resolved_base, context["feed_info"], search_enabled=enabled
                )
            )
            meta_path = staged / "meta.json"
            meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
            meta["search_shards"] = len(manifest["shards"])
            meta_path.write_text(json.dumps(meta, indent=2) + "\n")
        except Exception:
            logging.getLogger(__name__).exception("Search staging failed; retaining prior site")
            return prior_publication()
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
        # Both renames stay on the same filesystem. Restore the original on publication failure.
        backup = Path(temporary) / "prior-site"
        output.rename(backup)
        try:
            staged.rename(output)
        except BaseException:
            backup.rename(output)
            raise
        save_checkpoint(output, "complete")
        save_checkpoint(output, "working")
    return "complete" if enabled else "disabled"
