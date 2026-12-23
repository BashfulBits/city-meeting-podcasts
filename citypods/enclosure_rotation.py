"""Daily dead-enclosure probes that rotate through the whole catalog (GH#3457).

A publisher can remove an old file at any time, and probing only the newest enclosures never sees
it. Each run probes a bounded number of the links the feeds serve:

* every link that failed before, until it answers again or the feed stops serving it;
* the next slice of links on publisher hosts, so each is visited about once a week;
* the next slice of our own hosted files with the rest of the budget.

The failures and the two cursors are kept in the storage bucket. Without them an issue would close
whenever the day's slice happened to hold no dead link. A link is reported once it has failed on
two runs at least :data:`CONFIRM_AFTER` apart.
"""

from __future__ import annotations

import hashlib
import json
import math
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from citypods.feeds import audio_enclosure
from citypods.models import Episode
from citypods.security import redact_subprocess_text

# Outside the managed audio and ``state/`` trees, so no reclaim or reconcile job deletes it.
STATE_KEY = "feed-health/enclosure_probes.json"
CONFIRM_AFTER = timedelta(hours=12)
# Publisher hosts answer 403 and 429 to throttle a caller, so neither proves a file is gone.
INCONCLUSIVE_STATUSES = frozenset({403, 429})
PUBLISHER_CYCLE_DAYS = 7
PUBLISHER_PAUSE_SECONDS = 0.5


@dataclass(frozen=True)
class Enclosure:
    hosted: bool
    # source_key -> uid. Two sources can serve one hosted file.
    owners: Mapping[str, str]


def served_url(episode: Episode, *, embedded_chapters: bool = False) -> str | None:
    """The link the audio feed publishes for ``episode``, which may be its chaptered MP3."""
    enclosure = audio_enclosure(episode, embedded_chapters=embedded_chapters)
    return enclosure[0] if enclosure else None


def served_enclosures(
    episodes: Iterable[tuple[str, Episode]], *, embedded_chapters: bool = False
) -> dict[str, Enclosure]:
    """The audio enclosure URLs of ``(source_key, episode)`` pairs that a feed publishes."""
    served: dict[str, Enclosure] = {}
    for source_key, episode in episodes:
        url = served_url(episode, embedded_chapters=embedded_chapters)
        if not url:
            continue
        owners = dict(served[url].owners) if url in served else {}
        owners.setdefault(source_key, episode.uid or episode.guid)
        served[url] = Enclosure(bool(episode.hosted_audio_url), owners)
    return served


def _rank(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()


def _next_slice(urls: list[str], cursor: str, size: int) -> tuple[list[str], str]:
    """The ``size`` URLs that follow ``cursor`` in hash order, wrapping, and the new cursor."""
    if not urls or size <= 0:
        return [], cursor
    ranked = sorted((_rank(url), url) for url in urls)
    start = next((i for i, (rank, _) in enumerate(ranked) if rank > cursor), 0)
    chosen = [ranked[(start + i) % len(ranked)] for i in range(min(size, len(ranked)))]
    return [url for _, url in chosen], chosen[-1][0]


def _probe(url: str, head: Callable[[str], int]) -> int:
    """The HTTP status, or 0 for a network failure. Transient answers get one more try."""
    status = 0
    for _ in range(2):
        try:
            status = head(url)
        except Exception:  # noqa: BLE001 - an unreachable link is itself the result
            status = 0
        if not (status == 0 or status == 429 or status >= 500):
            break
    return status


def run_rotation(
    served: Mapping[str, Enclosure],
    state: dict,
    head: Callable[[str], int],
    *,
    audited_sources: Collection[str],
    budget: int,
    now: datetime,
    extra: Collection[str] = (),
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[dict, int]:
    """Probe this run's selection and return ``(new_state, probes_made)``.

    ``extra`` URLs are probed on top of ``budget``. Entries of sources outside ``audited_sources``
    are carried over untouched; an audited source's entry is dropped once no feed serves it.
    """
    failing = {}
    for url, entry in (state.get("failing") or {}).items():
        # Owners this run did not read are kept; the ones it read are replaced by what it saw.
        owners = {k: v for k, v in entry["owners"].items() if k not in audited_sources}
        if url in served:
            owners.update(served[url].owners)
        if owners:
            failing[url] = {**entry, "owners": owners}
    cursors = dict(state.get("cursors") or {})

    known = sorted(
        (url for url in failing if url in served),
        key=lambda url: failing[url].get("last_probe", ""),
    )[: max(1, budget // 2) if budget > 0 else 0]
    remaining = budget - len(known)
    publisher = [url for url, item in served.items() if not item.hosted and url not in failing]
    hosted = [url for url, item in served.items() if item.hosted and url not in failing]
    publisher_size = min(remaining, math.ceil(len(publisher) / PUBLISHER_CYCLE_DAYS))
    if not hosted:
        publisher_size = remaining
    else:
        # A small budget must still reach the hosted files.
        publisher_size = min(publisher_size, math.ceil(remaining / 2))
    publisher_slice, cursors["publisher"] = _next_slice(
        publisher, cursors.get("publisher", ""), publisher_size
    )
    hosted_slice, cursors["hosted"] = _next_slice(
        hosted, cursors.get("hosted", ""), remaining - len(publisher_slice)
    )

    selection = dict.fromkeys([*known, *publisher_slice, *hosted_slice])
    selection.update(dict.fromkeys(url for url in extra if url in served))
    stamp = now.isoformat()
    for url in selection:
        item = served[url]
        if not item.hosted:
            sleep(PUBLISHER_PAUSE_SECONDS)
        status = _probe(url, head)
        entry = failing.get(url)
        if status in INCONCLUSIVE_STATUSES:
            if entry:
                entry["last_probe"] = stamp
        elif 0 < status < 400:
            failing.pop(url, None)
        else:
            failing[url] = {
                "owners": {**(entry["owners"] if entry else {}), **item.owners},
                "status": status,
                "first_seen": entry["first_seen"] if entry else stamp,
                "last_seen": stamp,
                "last_probe": stamp,
            }
    return {"failing": failing, "cursors": cursors}, len(selection)


def confirmed_failures(state: Mapping) -> dict[str, list[tuple[str, dict]]]:
    """``source_key -> [(url, entry)]`` for links that failed on two runs far enough apart."""
    grouped: dict[str, list[tuple[str, dict]]] = {}
    for url, entry in sorted((state.get("failing") or {}).items()):
        age = datetime.fromisoformat(entry["last_seen"]) - datetime.fromisoformat(
            entry["first_seen"]
        )
        if age >= CONFIRM_AFTER:
            for source_key, uid in entry["owners"].items():
                grouped.setdefault(source_key, []).append((url, {**entry, "uid": uid}))
    return grouped


def _status_label(status: int) -> str:
    return f"HTTP {status}" if status else "network error"


def describe_failures(rows: list[tuple[str, dict]], *, examples: int = 3) -> str:
    """One source's failures as counts per status plus a few examples."""
    counts = Counter(_status_label(entry["status"]) for _, entry in rows)
    by_status = ", ".join(f"{label} x{n}" for label, n in counts.most_common())
    shown = "; ".join(
        f"uid={entry['uid']} {_status_label(entry['status'])} {redact_subprocess_text(url)}"
        for url, entry in rows[:examples]
    )
    return f"{len(rows)} served enclosure link(s) failing ({by_status}). Examples: {shown}"


def load_state(storage) -> dict | None:
    """The stored probe state, ``{}`` before the first run, or ``None`` when it cannot be read."""
    if storage is None:
        return None
    try:
        if not any(key == STATE_KEY for key, _ in storage.list_objects(STATE_KEY)):
            return {}
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "probes.json"
            if not storage.get_file(STATE_KEY, dest):
                return None
            data = json.loads(dest.read_text())
    except Exception as exc:  # noqa: BLE001 - an unreadable state must not take down the audit
        print(f"enclosure rotation: state unavailable ({redact_subprocess_text(str(exc))})")
        return None
    return data if isinstance(data, dict) else None


def save_state(storage, state: dict) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "probes.json"
        source.write_text(json.dumps(state, sort_keys=True))
        storage.put_file(STATE_KEY, source, "application/json")
