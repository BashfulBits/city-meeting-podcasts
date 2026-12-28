"""Speaker identity, profile, and public-attribution helpers for R7.

The diarizer answers only "which voice cluster spoke when".  This module keeps the
separate, auditable answer to "may this cluster be shown as a named official".  Raw
reference audio is never persisted here: a profile contains only recipe-versioned
vectors and links back to the already-retained public meeting/time evidence.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Bump this for any change to what the identity projection *derives* -- cue vocabularies and
# extraction shapes, roster/section parsing, tier rules, the fusion or agreement rules. It is both
# `SpeakerIdentityStage.version` and part of the §C.5.7 projection fingerprint, so leaving it
# unchanged after such an edit means already-fingerprinted episodes keep their old projection and
# never observe the improvement. (Changes to *policy thresholds* need no bump: those are hashed
# into the fingerprint directly.)
# 1 -> 2: cue vocabularies (titles, recognition verbs, greeting rejection), roster section and
# name parsing, tier rules, name canonicalisation, and the member-confirmation rule all changed
# what this projection derives from unchanged inputs -- exactly the case described above.
IDENTITY_PIPELINE_VERSION = "2"
PILOT_SCOPE_VERSION = "2"
MIN_REFERENCE_MEETINGS = 2
# The flat "30 reviews x 30 days x 95% precision per calibration cell" gate that used to live
# here is gone: it multiplied as `30 x cities x bodies`, so no detection improvement could scale
# past it. `citypods.naming` now owns admission, keyed on signal combination and pooled globally.
PROFILE_REVIEW_ONLY_AFTER_DAYS = 180

# Titles that mean "this person sits on the body", across the naming conventions US municipal and
# county bodies actually use -- councils, commissions, boards, New England selectboards, NJ
# freeholder boards. Only *member* titles belong here: this vocabulary feeds `_ELECTED_TITLE_CUES`,
# so anything staff-ish added below would tier a City Manager or Clerk as a member and hand them
# the speaker page §C.4.1 withholds. That is why "Director", "Chief" and bare "Chair" are absent.
#
# Sorted longest-first because `_name_after` skips the *first* matching prefix: with ("mayor",)
# ahead of ("mayor","pro","tem"), "Mayor Pro Tem Brian Beck" would consume only "Mayor" and
# extract "Pro Tem Brian Beck" as the name.
_ANNOUNCEMENT_TITLES: tuple[tuple[str, ...], ...] = tuple(
    sorted(
        (
            ("council", "member"),
            ("council", "person"),
            ("council", "man"),
            ("council", "woman"),
            ("councilmember",),
            ("councilperson",),
            ("councilman",),
            ("councilwoman",),
            ("councilor",),
            ("councillor",),
            ("commissioner",),
            ("commission", "member"),
            ("committee", "member"),
            ("board", "member"),
            ("mayor",),
            ("mayor", "pro", "tem"),
            ("mayor", "pro", "tempore"),
            ("vice", "mayor"),
            ("deputy", "mayor"),
            ("chairman",),
            ("chairwoman",),
            ("chairperson",),
            ("vice", "chair"),
            ("alderman",),
            ("alderwoman",),
            ("alderperson",),
            ("selectman",),
            ("selectwoman",),
            ("selectperson",),
            ("freeholder",),
            ("assemblyman",),
            ("assemblywoman",),
            ("assemblymember",),
            ("assembly", "member"),
            ("trustee",),
            ("supervisor",),
            ("representative",),
            ("senator",),
            ("delegate",),
        ),
        key=len,
        reverse=True,
    )
)
# Handing the floor to someone. Deliberately keyed on the **verb alone**, never on who is
# presiding: requiring a presider title meant the verb had to follow it directly, so "the chair
# recognizes X" matched while "Chairman Smith calls on X" -- the presider named, which is at least
# as common -- matched nothing. Enumerating presiders could not fix that, because a name sits
# between the title and the verb.
#
# This is recall-first on purpose (maintainer direction, 2026-09-06): a spurious extraction such
# as "recognizes that we need" carries exactly one signal, so it cannot reach the two-signal
# agreement rule, cannot match a roster, and tiers as `other` -- it is discarded at no cost. A
# *missed* introduction, by contrast, silently costs a member their name.
_RECOGNITION_VERBS: tuple[tuple[str, ...], ...] = (
    ("recognizes",),
    ("recognises",),
    ("recognized",),
    ("recognised",),
    ("recognize",),
    ("recognise",),
    ("calls", "on"),
    ("yields", "to"),
    ("turns", "it", "over", "to"),
)
_RECOGNITION_CUES: tuple[tuple[str, ...], ...] = tuple(
    sorted(_RECOGNITION_VERBS, key=len, reverse=True)
)
_SELF_INTRO_CUES: tuple[tuple[str, ...], ...] = (
    ("my", "name", "is"),
    ("this", "is"),
    ("i'm",),
    ("i", "am"),
)
# Common single-word civic staff titles, matched loosely (any token, not an exact phrase) since
# real title wording varies too much ("Assistant Planner", "Senior Engineer", "City Attorney")
# to enumerate as fixed sequences the way `_ANNOUNCEMENT_TITLES` does for elected titles.
_STAFF_TITLE_WORDS = frozenset(
    {
        "administrator",
        "analyst",
        "assistant",
        "attorney",
        "chief",
        "clerk",
        "coordinator",
        "director",
        "engineer",
        "manager",
        "officer",
        "planner",
        "secretary",
        "specialist",
        "superintendent",
        "supervisor",
    }
)
_SELF_INTRODUCTION_WINDOW_SECONDS = 10.0
# Openers that precede a comma in ordinary speech. Without them "Thank you, Assistant Planner
# Matt Bodine" reads as the self-introduction of a person called "Thank you" -- and because
# `self-introduction + title-cue` is a *complete* staff combination, that name auto-publishes
# once the combination is trusted. The greeting is the addresser, never the addressee.
# Surname particles, which are conventionally lowercase. Requiring every token to be capitalised
# would drop "Ana de la Cruz" -- and `self-introduction + title-cue` is the *only* two-signal path
# a staff member has in a new city, so that name would simply never appear.
_NAME_PARTICLES = frozenset(
    {
        "de",
        "del",
        "de la",
        "della",
        "der",
        "van",
        "van der",
        "von",
        "da",
        "di",
        "la",
        "le",
        "el",
        "bin",
        "ibn",
        "al",
        "mac",
        "mc",
        "st",
        "ter",
        "ten",
        "dos",
        "das",
        "do",
    }
)
_GREETING_WORDS = frozenset(
    {
        "thank",
        "thanks",
        "thankyou",
        "good",
        "morning",
        "afternoon",
        "evening",
        "hello",
        "hi",
        "hey",
        "welcome",
        "yes",
        "no",
        "okay",
        "ok",
        "alright",
        "sorry",
        "excuse",
        "again",
        "next",
        "finally",
        "so",
        "well",
        "now",
        "also",
        "and",
        "but",
        "then",
    }
)
_NAME_STOP_WORDS = frozenset(
    {
        "about",
        "and",
        "by",
        "for",
        "from",
        "here",
        "is",
        "next",
        "now",
        "of",
        "on",
        "please",
        "speaking",
        "the",
        "to",
        "will",
        "with",
        # Recognition verbs. A title can legitimately precede one ("the mayor recognizes Jane
        # Doe"), and the title branch then starts scanning for a name at the verb -- yielding
        # "recognizes Jane Doe". Stopping here makes every title token safe to add, including the
        # chair/vice-chair variants that sit closest to these phrases. The recognition-cue branch
        # is unaffected: it scans from *after* the verb it already matched.
        "calls",
        "recognise",
        "recognises",
        "recognize",
        "recognizes",
        "recognised",
        "recognized",
        "yields",
        "turns",
    }
)


# Speaker tiers (review/31 §C.4.1). What a tier buys is deliberately asymmetric: members are
# human-confirmed and get a cross-meeting page; staff are named automatically with no page,
# because a page aggregates "everything this person said" and would compound an unverified
# attribution into something that reads as authoritative; everyone else is never named at all.
TIER_MEMBER = "member"
TIER_STAFF = "staff"
TIER_OTHER = "other"

# Roster section labels that mean "this person is on the body" vs "this person works for it".
# `agenda_text.parse_roster` emits the canonical "members"/"staff" from an attendance line's
# qualifier ("MEMBERS PRESENT:", "STAFF PRESENT:"); the extra spellings here accept raw section
# text from any other producer. A city publishing one flat `Present:` list yields no section at
# all, and `classify_speaker_tier` falls back to spoken-title vocabulary for those.
_ROSTER_MEMBER_SECTIONS = frozenset({"member", "members", "members present", "present", "council"})
_ROSTER_STAFF_SECTIONS = frozenset({"staff", "staff present", "administration"})

# Which cue kinds carry title evidence, and what kind. `chair_reference_candidates` emits
# "title-announcement" only when it matched `_ANNOUNCEMENT_TITLES` (elected), and
# `self_introduction_candidates` emits "name-then-title" only when it matched
# `_STAFF_TITLE_WORDS` -- so the producers already tell us which vocabulary fired.
_ELECTED_TITLE_CUES = frozenset({"title-announcement"})
_STAFF_TITLE_CUES = frozenset({"name-then-title"})
# Every cue kind that carries a spoken title, whichever vocabulary produced it. Derived rather
# than re-listed at the call site: a new cue kind added to either set above must not silently
# stop counting as title evidence in the naming gate.
TITLE_CUE_KINDS = _ELECTED_TITLE_CUES | _STAFF_TITLE_CUES


def classify_speaker_tier(
    display_name: str,
    *,
    roster: Iterable[Mapping[str, Any]] = (),
    cue_kinds: Iterable[str] = (),
) -> str:
    """Return the naming tier for `display_name` (review/31 §C.4.2).

    Roster *sections* first where a city's minutes separate members from staff, since that is
    authoritative; title cues as the fallback, because plenty of cities publish one flat
    ``Present:`` list that mixes the Clerk and Attorney in with members. When both signals fire,
    resolve to the member tier deliberately: uncertainty should buy *more* scrutiny, never less.
    """
    wanted = _norm(display_name)
    if not wanted:
        return TIER_OTHER
    section: str | None = None
    in_roster = False
    for item in roster:
        if not isinstance(item, Mapping) or _norm(item.get("name")) != wanted:
            continue
        in_roster = True
        raw_section = _norm(item.get("section") or item.get("role"))
        if raw_section:
            section = raw_section
            break
    if section in _ROSTER_MEMBER_SECTIONS:
        return TIER_MEMBER
    if section in _ROSTER_STAFF_SECTIONS:
        return TIER_STAFF

    kinds = set(cue_kinds)
    elected_cue = bool(kinds & _ELECTED_TITLE_CUES)
    staff_cue = bool(kinds & _STAFF_TITLE_CUES)
    if elected_cue:
        return TIER_MEMBER  # wins over a staff cue on purpose: more scrutiny, not less
    if staff_cue:
        return TIER_STAFF
    # No title evidence either way. An unsectioned roster hit still means the minutes place this
    # person on the body's attendance list, which is the best available member signal.
    return TIER_MEMBER if in_roster else TIER_OTHER


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).isoformat()


def _norm(value: object) -> str:
    return " ".join(str(value or "").casefold().split())


def body_key(city_slug: str, body: str | None) -> str:
    """Stable scope for a body-local identity registry."""
    digest = hashlib.sha1(_norm(body).encode()).hexdigest()[:10]
    return f"{city_slug}:{digest}"


def _pilot_row_matches_city(row: Mapping[str, Any], city_slug: str) -> bool:
    """Return whether a pilot row matches the given city slug or feed slug."""
    target = str(row.get("city") or "").strip()
    if not target:
        return False
    if target == "*":
        return True
    if target == city_slug:
        return True
    # Accept feed slugs that start with entity prefix
    # (e.g. 'denton-tx-city-council' vs 'denton-tx').
    if city_slug.startswith(f"{target}-"):
        return True
    return False


def pilot_selected(config: Mapping[str, Any], city_slug: str, body: str | None) -> bool:
    """Return whether an opt-in R7 pilot explicitly includes this city/body pair.

    An empty allowlist is deliberately not interpreted as "all".  Public-name calibration is a
    sensitive rollout, so enabling the subsystem without selecting a pilot stays fail-closed.
    To explicitly allow all cities or bodies, use wildcards ('*') or allow_all_cities: true.
    """
    if config.get("allow_all_cities") is True:
        if config.get("allow_all_bodies") is True:
            return True
        for row in config.get("pilot_bodies") or []:
            if isinstance(row, Mapping) and _pilot_row_matches(row, body):
                return True
        if not config.get("pilot_bodies"):
            return True
    for row in config.get("pilot_bodies") or []:
        if not isinstance(row, Mapping):
            continue
        if not _pilot_row_matches_city(row, city_slug):
            continue
        if _pilot_row_matches(row, body):
            return True
    return False


def _pilot_row_matches(row: Mapping[str, Any], body: str | None) -> bool:
    """Match an explicit body selector against raw provider body labels."""
    exact = _norm(row.get("body"))
    if exact == "*" or row.get("all_bodies") is True:
        return True
    actual = _norm(body)
    if exact and actual == exact:
        return True
    prefixes = [_norm(row.get("body_prefix"))]
    prefixes.extend(_norm(value) for value in row.get("body_prefixes") or [])
    for prefix in prefixes:
        if not prefix:
            continue
        if prefix == "*":
            return True
        if not actual.startswith(prefix):
            continue
        suffix = actual[len(prefix) :].lstrip(" -:;,–—")
        if suffix.split(" ", 1)[0] in {"joint", "section"}:
            continue
        return True
    return False


def pilot_capture_context(
    config: Mapping[str, Any], city_slug: str, body: str | None
) -> str | None:
    """Return the explicit capture context for one selected pilot body.

    Calibration evidence is only portable within a capture setup.  A provider name is too broad:
    one body can move from a dais mix to an audience mic without changing providers.  Keep the
    context on the allowlist row so enabling a new setup necessarily creates a new cell.
    """
    for row in config.get("pilot_bodies") or []:
        if not isinstance(row, Mapping):
            continue
        if not _pilot_row_matches_city(row, city_slug) or not _pilot_row_matches(row, body):
            continue
        context = str(row.get("capture_context") or "").strip()
        if not context:
            if row.get("city") == "*" or row.get("body") == "*":
                return f"{city_slug}-audio-v1"
            raise ValueError("each R7 pilot body requires a non-empty capture_context")
        return context
    if config.get("allow_all_cities") is True:
        return f"{city_slug}-audio-v1"
    return None


def speaker_id(city_slug: str, body: str | None, display_name: str) -> str:
    """Mint an opaque, body-scoped id only when a reviewer approves a person."""
    digest = hashlib.sha1(f"{body_key(city_slug, body)}:{_norm(display_name)}".encode()).hexdigest()
    return f"spk-{digest[:16]}"


def valid_speaker_id(value: object) -> bool:
    """Return whether ``value`` is safe for the public speaker-page path segment."""
    return isinstance(value, str) and bool(re.fullmatch(r"spk-[0-9a-f]{16}", value))


def empty_registry() -> dict[str, Any]:
    return {"version": 1, "people": {}, "history": []}


def load_registry(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty_registry()
    except (OSError, ValueError) as exc:
        raise ValueError(f"could not read speaker registry {path}") from exc
    if not isinstance(value, dict):
        raise ValueError("speaker registry must be a JSON object")
    value.setdefault("version", 1)
    value.setdefault("people", {})
    value.setdefault("history", [])
    return value


def save_registry(path: Path, registry: Mapping[str, Any]) -> None:
    _save_json(path, registry)


def load_turn_evidence(path: Path) -> dict[str, Any]:
    """Read the private per-turn embedding cache used by reviewer/identity workflows."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "episodes": {}}
    except (OSError, ValueError) as exc:
        raise ValueError(f"could not read speaker turn evidence {path}") from exc
    if not isinstance(value, dict):
        raise ValueError("speaker turn evidence must be a JSON object")
    value.setdefault("version", 1)
    value.setdefault("episodes", {})
    return value


def save_turn_evidence(path: Path, evidence: Mapping[str, Any]) -> None:
    """Persist raw embedding vectors only in the private state ledger."""
    _save_json(path, evidence)


def save_evaluation(path: Path, evaluation: Mapping[str, Any]) -> None:
    """Persist the private, append-only shadow-match review ledger."""
    _save_json(path, evaluation)


def shadow_candidate_id(
    *, city_slug: str, body: str | None, episode_uid: str, recipe: str, turn: Mapping[str, Any]
) -> str:
    """Stable, privacy-safe identity for one reviewable shadow voice assignment."""
    payload = {
        "city": city_slug,
        "body": _norm(body),
        "episode_uid": episode_uid,
        "recipe": recipe,
        "start": turn.get("start"),
        "end": turn.get("end"),
        "cluster": turn.get("cluster"),
        "speaker_id": (turn.get("identity") or {}).get("speaker_id"),
    }
    return "r7-" + hashlib.sha1(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:20]


def reference_candidate_id(
    *,
    city_slug: str,
    body: str | None,
    episode_uid: str,
    recipe: str,
    proposed_name: str,
    cue_start: float,
    turn: Mapping[str, Any],
) -> str:
    """Return a stable id for a chair/title-led golden-reference candidate."""
    payload = {
        "city": city_slug,
        "body": _norm(body),
        "episode_uid": episode_uid,
        "recipe": recipe,
        "proposed_name": _norm(proposed_name),
        "cue_start": cue_start,
        "turn_start": turn.get("start"),
        "turn_end": turn.get("end"),
        "cluster": turn.get("cluster"),
    }
    return "r7-ref-" + hashlib.sha1(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:20]


def naming_candidate_id(
    *,
    city_slug: str,
    body: str | None,
    episode_uid: str,
    recipe: str,
    cluster: str,
    proposed_name: str,
) -> str:
    """Return a stable id for one fused naming candidate (review/31 §C.3).

    Keyed on the *cluster*, not on a turn: the fused candidate is a claim about who a whole
    diarization cluster is, so re-running with more turns must land on the same review item rather
    than asking a human the same question again. Signals are excluded on purpose -- a later run
    finding a third agreeing signal is more evidence for the same question, not a new one.
    """
    payload = {
        "city": city_slug,
        "body": _norm(body),
        "episode_uid": episode_uid,
        "recipe": recipe,
        "cluster": cluster,
        "proposed_name": _norm(proposed_name),
    }
    return "r7-name-" + hashlib.sha1(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:20]


def chair_reference_candidates(
    words: Mapping[str, Any], turns: Iterable[Mapping[str, Any]], *, known_names: Iterable[str] = ()
) -> list[dict[str, Any]]:
    """Find conservative title/recognition cues followed by a clean diarized turn.

    This is review evidence only.  It never assigns the proposed name to a turn.  The cue can be a
    formal recognition (``the chair recognizes...``) or the shorter title-led announcement common
    in civic recordings (``Commissioner Jane Doe`` / ``Council Member Jane Doe``).  A candidate is
    emitted only when the next non-overlapped turn has a private embedding, so approval can create
    a real golden reference without copying audio into the review issue.
    """
    rows = list(_timed_word_rows(words))
    turn_rows = [row for row in turns if isinstance(row, Mapping)]
    known = {_norm(name): str(name).strip() for name in known_names if str(name).strip()}
    matches: list[dict[str, Any]] = []
    for index in range(len(rows)):
        for cue in _RECOGNITION_CUES:
            if not _sequence_at(rows, index, cue):
                continue
            name, end_index = _name_after(rows, index + len(cue), known)
            if name:
                # "The chair recognizes *Council Member* Jane Doe" carries an elected title just
                # as much as the title-led form does; `_name_after` steps over it silently, so
                # re-check for it here. Without this the naming gate would see only a bare
                # recognition, classify a council member as `other`, and never name them.
                spoke_title = any(
                    _sequence_at(rows, index + len(cue), title) for title in _ANNOUNCEMENT_TITLES
                )
                matches.append(
                    _reference_candidate(
                        rows,
                        turn_rows,
                        index,
                        end_index,
                        name,
                        "chair-recognition",
                        "title-announcement" if spoke_title else None,
                    )
                )
        for title in _ANNOUNCEMENT_TITLES:
            if not _sequence_at(rows, index, title):
                continue
            name, end_index = _name_after(rows, index + len(title), known)
            # A title-announcement immediately followed by a recognition verb is the presider
            # naming *themselves* ("Chairman Smith calls on Councilor Jane Doe"), not introducing
            # the next speaker -- so the candidate would attach Smith's name to Jane's turn.
            if name and any(_sequence_at(rows, end_index + 1, verb) for verb in _RECOGNITION_VERBS):
                name = None
            # Longest match wins, and no shorter one is tried at this position. `_ANNOUNCEMENT_
            # TITLES` is sorted longest-first, so "Mayor Pro Tem Brian Beck" matches the full
            # title; without stopping here ("mayor",) would also match and emit a second candidate
            # named "Pro Tem Brian Beck", which dedup cannot collapse because the names differ.
            if name:
                matches.append(
                    _reference_candidate(
                        rows,
                        turn_rows,
                        index,
                        end_index,
                        name,
                        "title-announcement",
                        "title-announcement",
                    )
                )
            break
    unique: dict[tuple[float, float, str], dict[str, Any]] = {}
    for candidate in matches:
        if not candidate:
            continue
        key = (
            float(candidate["start"]),
            float(candidate["end"]),
            _norm(candidate["display_name"]),
        )
        prior = unique.get(key)
        if (
            prior is None
            or (
                candidate["cue_kind"] == "chair-recognition"
                and prior["cue_kind"] != "chair-recognition"
            )
            or float(candidate["cue_start"]) < float(prior["cue_start"])
        ):
            unique[key] = candidate
    return list(unique.values())


def _timed_word_rows(words: Mapping[str, Any]) -> Iterable[dict[str, Any]]:
    rows = list(words.get("word_segments") or words.get("words") or [])
    for segment in words.get("segments") or []:
        if isinstance(segment, Mapping) and isinstance(segment.get("words"), list):
            rows.extend(segment["words"])
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        start = row.get("start", row.get("s"))
        end = row.get("end", row.get("e"))
        raw = str(row.get("word", row.get("w", row.get("text", "")))).strip()
        token = re.sub(r"[^\w'-]", "", raw.casefold())
        if isinstance(start, int | float) and isinstance(end, int | float) and token:
            yield {"start": float(start), "end": float(end), "raw": raw, "token": token}


def _sequence_at(rows: list[dict[str, Any]], index: int, sequence: tuple[str, ...]) -> bool:
    return [row["token"] for row in rows[index : index + len(sequence)]] == list(sequence)


def _name_after(
    rows: list[dict[str, Any]], start: int, known: Mapping[str, str]
) -> tuple[str | None, int]:
    for title in _ANNOUNCEMENT_TITLES:
        if _sequence_at(rows, start, title):
            start += len(title)
            break
    for length in range(min(4, len(rows) - start), 0, -1):
        candidate = rows[start : start + length]
        tokens = [row["token"] for row in candidate]
        if any(token in _NAME_STOP_WORDS for token in tokens):
            continue
        normalized = " ".join(tokens)
        if normalized in known:
            return known[normalized], start + length - 1
    collected: list[str] = []
    end_index = start - 1
    for index in range(start, min(len(rows), start + 4)):
        row = rows[index]
        token = row["token"]
        if token in _NAME_STOP_WORDS:
            break
        collected.append(row["raw"].strip(" ,:;.!?"))
        end_index = index
        if row["raw"].rstrip().endswith((",", ";", ":", ".", "!", "?")):
            break
    name = " ".join(part for part in collected if part).strip()
    return (name if name and any(char.isalpha() for char in name) else None), end_index


def _reference_candidate(
    rows: list[dict[str, Any]],
    turns: list[Mapping[str, Any]],
    cue_index: int,
    name_end_index: int,
    name: str,
    cue_kind: str,
    title_cue: str | None,
) -> dict[str, Any] | None:
    cue_start = float(rows[cue_index]["start"])
    cue_end = float(rows[name_end_index]["end"])
    source = next(
        (
            turn
            for turn in turns
            if isinstance(turn.get("start"), int | float)
            and isinstance(turn.get("end"), int | float)
            and float(turn["start"]) <= cue_start
            and float(turn["end"]) >= cue_end
        ),
        None,
    )
    source_end = float(source["end"]) if source else cue_end
    eligible = [
        turn
        for turn in turns
        if isinstance(turn.get("start"), int | float)
        and isinstance(turn.get("end"), int | float)
        and float(turn["start"]) >= source_end - 0.15
        and float(turn["start"]) <= source_end + 20.0
        and not turn.get("overlap")
        and isinstance(turn.get("embedding"), list)
        and turn.get("embedding")
        and (source is None or turn.get("cluster") != source.get("cluster") or turn is not source)
    ]
    if not eligible:
        return None
    target = min(eligible, key=lambda turn: float(turn["start"]))
    cue_text = " ".join(row["raw"] for row in rows[cue_index : name_end_index + 1])
    return {
        "kind": "chair-reference",
        "cue_kind": cue_kind,
        "title_cue": title_cue,
        "cue_text": cue_text,
        "cue_start": cue_start,
        "cue_end": cue_end,
        "display_name": name,
        "start": float(target["start"]),
        "end": float(target["end"]),
        "cluster": target.get("cluster"),
        "transcript_text_hash": target.get("transcript_text_hash"),
    }


def _name_then_title(
    rows: list[dict[str, Any]], start: int, known: Mapping[str, str]
) -> tuple[str | None, int] | None:
    """Match "<Name>, <staff title>" at `start` -- a self-introduction with no framing phrase
    (review/31 §C.3), distinct from `_name_after`'s "cue phrase, then a name" shape."""
    collected: list[str] = []
    end_index = start - 1
    saw_break = False
    for index in range(start, min(len(rows), start + 4)):
        row = rows[index]
        if row["token"] in _NAME_STOP_WORDS or row["token"] in _STAFF_TITLE_WORDS:
            break
        collected.append(row["raw"].strip(" ,:;.!?"))
        end_index = index
        if row["raw"].rstrip().endswith((",", ";", ":")):
            saw_break = True
            break
        if row["raw"].rstrip().endswith((".", "!", "?")):
            return None
    if not saw_break or not collected:
        return None
    name = " ".join(part for part in collected if part).strip()
    if not name or not any(char.isalpha() for char in name):
        return None
    # Two independent guards, because this shape is otherwise "any phrase ending in a comma".
    # A greeting word anywhere in the span rules it out, and every token must read as a proper
    # noun -- ASR capitalises names, so "Thank you" and "Good morning" fail on their second
    # token while "Matt Bodine" and an all-caps "MATT BODINE" both pass.
    if any(row["token"] in _GREETING_WORDS for row in rows[start : end_index + 1]):
        return None
    parts = [part for part in collected if part]
    # The *first* token must read as a proper noun; later ones may be lowercase surname
    # particles. Greeting rejection above already handles "Thank you," and "Good morning,"
    # independently, so this check does not have to cover every token to be effective.
    if not parts:
        return None
    uniformly_lowercase = all(part == part.casefold() for part in parts)
    if not uniformly_lowercase:
        if not parts[0][:1].isupper():
            return None
        if not all(
            part[:1].isupper() or part.casefold().strip(".") in _NAME_PARTICLES
            for part in parts[1:]
        ):
            return None
    # A known-attendee roster (when one parsed) corrects the raw ASR name text to the official
    # spelling below; without one (a new city, or unparseable minutes) this signal still fires
    # on the title check alone -- roster narrowing is a quality improvement, not a requirement.
    normalized = " ".join(row["token"] for row in rows[start : end_index + 1])
    title_index = next(
        (
            index
            for index in range(end_index + 1, min(len(rows), end_index + 5))
            if rows[index]["token"] in _STAFF_TITLE_WORDS
        ),
        None,
    )
    if title_index is None:
        return None
    return known.get(normalized, name), title_index


def self_introduction_candidates(
    words: Mapping[str, Any], turns: Iterable[Mapping[str, Any]], *, known_names: Iterable[str] = ()
) -> list[dict[str, Any]]:
    """Find a speaker naming themselves within the first ~10s of their own turn.

    A second automatic evidence signal alongside `chair_reference_candidates` (review/31 §C.3):
    staff presenters and public commenters frequently self-introduce at a podium ("MY NAME IS
    REZA...", "MATT BODINE, ASSISTANT PLANNER...") -- not universal, so this is one more
    candidate for human confirmation, exactly like `chair_reference_candidates`, never a direct
    assignment. The corroborated span is the turn itself (the speaker is naming *themselves*),
    unlike the chair-cue case, which corroborates the *next* turn after the cue.
    """
    rows = list(_timed_word_rows(words))
    turn_rows = [row for row in turns if isinstance(row, Mapping)]
    known = {_norm(name): str(name).strip() for name in known_names if str(name).strip()}
    matches: list[dict[str, Any]] = []
    for turn in turn_rows:
        start, end = turn.get("start"), turn.get("end")
        if (
            turn.get("overlap")
            or not isinstance(turn.get("embedding"), list)
            or not turn.get("embedding")
            or not isinstance(start, int | float)
            or not isinstance(end, int | float)
        ):
            continue
        window_end = min(float(end), float(start) + _SELF_INTRODUCTION_WINDOW_SECONDS)
        window = [row for row in rows if float(start) <= row["start"] < window_end]
        for index in range(len(window)):
            for cue in _SELF_INTRO_CUES:
                if not _sequence_at(window, index, cue):
                    continue
                name, name_end = _name_after(window, index + len(cue), known)
                if name:
                    matches.append(
                        _self_introduction_candidate(
                            window, turn, index, name_end, name, "self-stated"
                        )
                    )
            title_match = _name_then_title(window, index, known)
            if title_match:
                name, name_end = title_match
                matches.append(
                    _self_introduction_candidate(
                        window, turn, index, name_end, name, "name-then-title"
                    )
                )
    unique: dict[tuple, dict[str, Any]] = {}
    for candidate in matches:
        # A "name-then-title" match can also fire on a shorter trailing substring of the same
        # name anchored to the same title word (e.g. "Bodine," alone, inside "Matt Bodine,");
        # key on the title's own position rather than the extracted name so the earliest
        # (longest) name wins instead of both surviving as separate candidates.
        if candidate["cue_kind"] == "name-then-title":
            key = (
                float(candidate["start"]),
                float(candidate["end"]),
                "name-then-title",
                float(candidate["cue_end"]),
            )
        else:
            key = (
                float(candidate["start"]),
                float(candidate["end"]),
                _norm(candidate["display_name"]),
            )
        prior = unique.get(key)
        if prior is None or float(candidate["cue_start"]) < float(prior["cue_start"]):
            unique[key] = candidate
    return list(unique.values())


def _self_introduction_candidate(
    rows: list[dict[str, Any]],
    turn: Mapping[str, Any],
    cue_index: int,
    name_end_index: int,
    name: str,
    cue_kind: str,
) -> dict[str, Any]:
    cue_text = " ".join(row["raw"] for row in rows[cue_index : name_end_index + 1])
    return {
        "kind": "self-introduction",
        "cue_kind": cue_kind,
        # Only the name-then-title shape carries a spoken title; "my name is Reza" carries none.
        "title_cue": cue_kind if cue_kind in TITLE_CUE_KINDS else None,
        "cue_text": cue_text,
        "cue_start": float(rows[cue_index]["start"]),
        "cue_end": float(rows[name_end_index]["end"]),
        "display_name": name,
        "start": float(turn["start"]),
        "end": float(turn["end"]),
        "cluster": turn.get("cluster"),
        "transcript_text_hash": turn.get("transcript_text_hash"),
    }


def public_turn(turn: Mapping[str, Any]) -> dict[str, Any]:
    """Remove identity vectors before a diarization artifact can receive a public URL."""
    return {key: value for key, value in turn.items() if key not in {"embedding", "identity"}}


def _save_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    # Streamed, not built as one string: the turn-evidence ledger holds every turn's embedding,
    # and `json.dumps` of it added several GiB at the end of a diarize run, which lost the runner.
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(dict(value), handle, indent=2, sort_keys=True)
        handle.write("\n")
    temporary.replace(path)


def _parse_time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _person_by_name(
    registry: dict[str, Any], name: str, *, body_key_value: str
) -> tuple[str, dict[str, Any]] | None:
    wanted = _norm(name)
    for ident, person in (registry.get("people") or {}).items():
        if not isinstance(person, dict) or person.get("body_key") != body_key_value:
            continue
        aliases = [person.get("display_name"), *(person.get("aliases") or [])]
        if any(_norm(alias) == wanted for alias in aliases):
            return str(ident), person
    return None


def observe_attendance(
    registry: dict[str, Any],
    *,
    city_slug: str,
    body: str | None,
    episode_uid: str,
    published: datetime,
    roster: Iterable[Mapping[str, Any]],
    votes: Iterable[Mapping[str, Any]] = (),
) -> None:
    """Append official minutes evidence without asserting an elected-office term.

    Attendance is a candidate prior for later matching, never a proof that a person spoke.
    New names deliberately remain un-enrolled until a reviewer creates golden voice references.
    """
    seen: dict[str, str] = {}
    sections: dict[str, str] = {}
    for item in roster:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        if name:
            seen[_norm(name)] = name
            section = _norm(item.get("section"))
            if section:
                sections[_norm(name)] = section
    for item in votes:
        for vote in item.get("votes", []) if isinstance(item, Mapping) else []:
            if isinstance(vote, Mapping) and vote.get("member"):
                name = str(vote["member"]).strip()
                seen.setdefault(_norm(name), name)
    for name in seen.values():
        scoped_body_key = body_key(city_slug, body)
        found = _person_by_name(registry, name, body_key_value=scoped_body_key)
        if found is None:
            ident = speaker_id(city_slug, body, name)
            person = {
                "speaker_id": ident,
                "display_name": name,
                "aliases": [],
                "body_key": body_key(city_slug, body),
                "membership": {
                    "first_seen": published.isoformat(),
                    "last_seen": published.isoformat(),
                },
                "references": [],
                "status": "probable",
            }
            registry.setdefault("people", {})[ident] = person
        else:
            ident, person = found
            membership = person.setdefault("membership", {})
            membership.setdefault("first_seen", published.isoformat())
            membership["last_seen"] = published.isoformat()
        # Remember which section of the minutes named this person, so `body_membership` can carry
        # the member/staff distinction through the weeks before the *next* meeting's minutes
        # publish. Without it a recurring staffer read back as an unsectioned roster hit, which
        # `classify_speaker_tier` resolves to `member` -- the tier that earns a speaker page.
        # Latest explicit section wins; minutes that omit sections never erase a known one.
        section = sections.get(_norm(name))
        if section:
            person["section"] = section
        registry.setdefault("history", []).append(
            {
                "kind": "attendance",
                "speaker_id": ident,
                "episode_uid": episode_uid,
                "observed_at": _iso(),
                "published": published.isoformat(),
            }
        )


def refresh_membership_status(registry: dict[str, Any], *, now: datetime | None = None) -> None:
    current = now or _now()
    for person in (registry.get("people") or {}).values():
        if not isinstance(person, dict):
            continue
        last_seen = _parse_time((person.get("membership") or {}).get("last_seen"))
        if last_seen is None:
            person["status"] = "review_only"
        elif current - last_seen > timedelta(days=PROFILE_REVIEW_ONLY_AFTER_DAYS):
            person["status"] = "review_only"
        elif person.get("references"):
            person["status"] = "active"
        else:
            person["status"] = "probable"


def _cosine(left: Iterable[float], right: Iterable[float]) -> float:
    a, b = list(left), list(right)
    if not a or len(a) != len(b):
        return -1.0
    denom = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / denom if denom else -1.0


def qualified_profile(person: Mapping[str, Any], *, embedding_recipe: str) -> bool:
    """A public auto-match needs two meetings under the active embedding recipe."""
    references = [
        row
        for row in person.get("references", [])
        if isinstance(row, Mapping) and row.get("embedding_recipe") == embedding_recipe
    ]
    meetings = {str(row.get("episode_uid") or "") for row in references if row.get("embedding")}
    return person.get("status") == "active" and len(meetings - {""}) >= MIN_REFERENCE_MEETINGS


def profile_matches(
    registry: Mapping[str, Any],
    embedding: Iterable[float],
    *,
    embedding_recipe: str,
    allowed_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Rank eligible profiles by the best approved reference similarity."""
    matches: list[dict[str, Any]] = []
    for ident, person in (registry.get("people") or {}).items():
        if not isinstance(person, Mapping) or (
            allowed_ids is not None and ident not in allowed_ids
        ):
            continue
        if not qualified_profile(person, embedding_recipe=embedding_recipe):
            continue
        scores = [
            _cosine(embedding, row.get("embedding") or [])
            for row in person.get("references", [])
            if isinstance(row, Mapping) and row.get("embedding_recipe") == embedding_recipe
        ]
        if scores:
            matches.append(
                {
                    "speaker_id": ident,
                    "display_name": person.get("display_name"),
                    "score": max(scores),
                }
            )
    return sorted(matches, key=lambda row: float(row["score"]), reverse=True)


def calibration_cell(
    city_slug: str,
    body: str | None,
    engine_recipe: str,
    *,
    capture_context: str,
) -> str:
    """Return a body/recipe/capture-scoped calibration cell."""
    if not str(capture_context).strip():
        raise ValueError("R7 calibration requires an explicit capture context")
    return "|".join((city_slug, _norm(body), engine_recipe, _norm(capture_context)))


def roster_person_ids(
    registry: Mapping[str, Any], roster: Iterable[Mapping[str, Any]]
) -> set[str] | None:
    """Return registry ids supported by a parseable official roster, or ``None``.

    ``None`` deliberately differs from an empty set: missing or malformed minutes must make no
    correction, while a valid roster containing no profile holder must remove a stale projection.
    """
    names = {
        _norm(item.get("name"))
        for item in roster
        if isinstance(item, Mapping) and str(item.get("name") or "").strip()
    }
    if not names:
        return None
    matches: set[str] = set()
    for ident, person in (registry.get("people") or {}).items():
        if not isinstance(person, Mapping):
            continue
        known = {
            _norm(person.get("display_name")),
            *(_norm(alias) for alias in person.get("aliases") or []),
        }
        if names & (known - {""}):
            matches.add(str(ident))
    return matches


def assign_turn(
    turn: Mapping[str, Any],
    matches: list[Mapping[str, Any]],
    *,
    publish: bool,
    approved_names: Iterable[str] | None = None,
    confirmed: bool = False,
    minimum_score: float = 0.75,
) -> dict[str, Any]:
    """Attach the best unambiguous identity without ever exposing a raw embedding.

    `approved_names` is the set the naming gate cleared for *this cluster*. Publication requires
    the voice print to land on one of them: the gate's decision is about a specific (cluster,
    name) pair, so applying it to whatever name the voice match happened to rank first would let
    clearance earned by one person publish another. A disagreement is not an error -- the match
    is still recorded, as `shadow`, which is what puts it in front of a reviewer.

    Passing `None` means "no approval information", which publishes nothing.
    """
    result = dict(turn)
    if not matches:
        return result
    best = matches[0]
    runner_up = float(matches[1].get("score") or -1.0) if len(matches) > 1 else -1.0
    score = float(best.get("score") or -1.0)
    # The calibration policy controls publication; the gap still prevents a numerical tie from
    # becoming an identity candidate in the review queue.
    if score < minimum_score or score <= runner_up + 0.02:
        return result
    agreed = _norm(best.get("display_name")) in {_norm(name) for name in approved_names or ()}
    may_publish = publish and agreed
    result["identity"] = {
        "speaker_id": best.get("speaker_id"),
        "display_name": best.get("display_name"),
        "status": "confirmed"
        if may_publish and confirmed
        else "provisional"
        if may_publish
        else "shadow",
        "method": "voice-profile",
        "match_score": score,
    }
    return result


# Whole-string similarity at which an ASR-heard name is taken to be a misspelling of an official
# one. Calibrated against real civic name pairs rather than picked: "Gerard/Gerrard Hudspeth"
# (0.97), "Paul Meltzer/Melzer" (0.96), "Alison Maguire/McGuire" (0.93) and "Brian/Bryan Beck"
# (0.90) are the same person; "John Smith"/"Jane Smith" (0.80) and "Chris Watts"/"Chris Watkins"
# (0.83) are not. 0.90 separates them. Known limitation: homophone spellings that diverge more
# than that ("Vicky Bird"/"Vicki Byrd", 0.80) are *not* merged -- they fail safe to a review item
# rather than risk snapping one official's name onto another's.
_NAME_MATCH_RATIO = 0.90


def canonical_name(name: str, known_names: Iterable[str]) -> str:
    """Snap an ASR-heard name onto its official spelling from the minutes, when unambiguous.

    The correction path this project assumed it had, and did not: `fuse_proposals` groups on the
    *normalized* name, so "Vicky Bird" from a chair cue and "Vicki Byrd" from the roster were two
    separate candidates that each carried one signal and therefore both failed the agreement rule.
    A misspelled member produced no name at all -- fail-closed, but it also meant published
    minutes could never correct a spelling they never met.

    Only rewrites on an unambiguous match: a tie between two known names leaves the input alone,
    so two similarly-named officials on one body are never silently collapsed into one.
    """
    from difflib import SequenceMatcher

    wanted = _norm(name)
    if not wanted:
        return name
    candidates = {_norm(known): str(known).strip() for known in known_names if str(known).strip()}
    if wanted in candidates:
        return candidates[wanted]
    scored = sorted(
        (
            (SequenceMatcher(None, wanted, candidate).ratio(), spelling)
            for candidate, spelling in candidates.items()
            # A differing token count is a different name shape ("Deb Armintor" vs "Deb Armintor
            # Jr"), not a spelling variant of the same one.
            if len(candidate.split()) == len(wanted.split())
        ),
        reverse=True,
    )
    if not scored or scored[0][0] < _NAME_MATCH_RATIO:
        return name
    if len(scored) > 1 and scored[1][0] >= _NAME_MATCH_RATIO:
        return name  # ambiguous: two officials are equally plausible, so change nothing
    return scored[0][1]


def body_membership(
    registry: Mapping[str, Any], *, city_slug: str, body: str | None
) -> list[dict[str, Any]]:
    """Who currently sits on this body, carried forward from earlier meetings' minutes.

    A meeting's own minutes are typically published weeks after the recording, so for the whole
    window that matters most -- a new episode -- `ep.minutes_roster` is empty and a council member
    has no corroborating signal at all. This is the standing answer to "who is on this body",
    accumulated by `observe_attendance` from every prior meeting's roster and votes.

    Deliberately not a fixed "union of the last N meetings": `refresh_membership_status` already
    decays a person to `review_only` after `PROFILE_REVIEW_ONLY_AFTER_DAYS` without an
    appearance, so turnover expires on its own and there is no N to pick or to get wrong across
    an election.

    Scoped by `body_key`, so the Board of Ethics never lends its members to the City Council.
    Returns roster-shaped rows for reuse as tier evidence -- but the signal it backs is
    `SIGNAL_MEMBERSHIP`, never `SIGNAL_ROSTER`: this says a person belongs to the body, not that
    they attended *this* meeting, and the two must not share a precision bucket. It must also
    never reach `roster_person_ids`, which uses a real roster to *remove* names.
    """
    scoped = body_key(city_slug, body)
    rows: list[dict[str, Any]] = []
    for person in (registry.get("people") or {}).values():
        if (
            not isinstance(person, Mapping)
            or person.get("body_key") != scoped
            or person.get("status") not in {"active", "probable"}
        ):
            continue
        name = str(person.get("display_name") or "").strip()
        if not name:
            continue
        row: dict[str, Any] = {"name": name}
        # Carried forward alongside the name: a staffer recorded under `Staff Present:` must not
        # read back as an unsectioned roster hit, which tiers as `member`.
        section = str(person.get("section") or "").strip()
        if section:
            row["section"] = section
        rows.append(row)
    return rows


def cue_identity(
    display_name: str, *, signals: Iterable[str], speaker_id: str | None = None
) -> dict[str, Any]:
    """Identity for a name established by fused cues rather than by a voice profile.

    Without this, "staff are named automatically" would quietly mean "staff are named once a
    human has approved a golden reference for them" -- `assign_turn` can only ever name a cluster
    that already matches a stored voice print, and a presenter appearing in one meeting never
    gets one. `method` distinguishes the two provenances so a later audit can tell which names
    came from a voice match and which from agreeing cues.
    """
    return {
        "speaker_id": speaker_id,
        "display_name": display_name,
        "status": "provisional",
        "method": "cue-fusion",
        "signals": sorted(signals),
    }


def quote_attribution(
    candidate: Mapping[str, Any], turns: Iterable[Mapping[str, Any]]
) -> dict[str, Any] | None:
    """Project an identity only when one non-overlapped turn wholly covers a quote."""
    start, end = candidate.get("start"), candidate.get("end")
    if not isinstance(start, int | float) or not isinstance(end, int | float):
        return None
    covering = [
        turn
        for turn in turns
        if isinstance(turn, Mapping)
        and not turn.get("overlap")
        and isinstance(turn.get("start"), int | float)
        and isinstance(turn.get("end"), int | float)
        and float(turn["start"]) <= float(start)
        and float(turn["end"]) >= float(end)
        and isinstance(turn.get("identity"), Mapping)
        and turn["identity"].get("status") in {"provisional", "confirmed"}
    ]
    if len(covering) != 1:
        return None
    identity = covering[0]["identity"]
    return {
        "speaker_id": identity.get("speaker_id"),
        "display_name": identity.get("display_name"),
        "status": identity.get("status"),
        "method": identity.get("method"),
    }


__all__ = [
    "IDENTITY_PIPELINE_VERSION",
    "PILOT_SCOPE_VERSION",
    "MIN_REFERENCE_MEETINGS",
    "TITLE_CUE_KINDS",
    "TIER_MEMBER",
    "TIER_OTHER",
    "TIER_STAFF",
    "assign_turn",
    "body_key",
    "body_membership",
    "chair_reference_candidates",
    "calibration_cell",
    "canonical_name",
    "classify_speaker_tier",
    "cue_identity",
    "empty_registry",
    "load_registry",
    "load_turn_evidence",
    "naming_candidate_id",
    "observe_attendance",
    "profile_matches",
    "pilot_selected",
    "pilot_capture_context",
    "public_turn",
    "qualified_profile",
    "roster_person_ids",
    "quote_attribution",
    "reference_candidate_id",
    "refresh_membership_status",
    "save_registry",
    "save_evaluation",
    "save_turn_evidence",
    "self_introduction_candidates",
    "shadow_candidate_id",
    "speaker_id",
    "valid_speaker_id",
]
