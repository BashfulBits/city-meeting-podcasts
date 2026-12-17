"""Detect and repair batched-decode failures in a finished ASR transcript (review/67 §5.13).

The GPU path decodes in batches and has no timestamps or silence-aware retries. On dense roll
calls (short answers from many voices) it can fall into a loop: one real Fort Worth zoning
meeting came back with five roll-call votes and the result replaced by "NEW SPEAKER 1." repeated.
The same audio decodes correctly with the sequential decoder, so the repair re-decodes only the
affected span sequentially and splices the result in.

Everything here is a pure function of the word-level sidecar (:func:`_to_words_json`) so that
the audit can run on any stored transcript, whichever worker (Modal, Beam, Cloud Batch, a Mac)
produced it. Two kinds of suspect are found:

* a **loop**: a phrase of 1-4 words repeated :data:`MIN_REPEATS` or more times in a row. The span
  is re-decoded. The test is deliberately lenient because the re-decode is harmless on speech that
  really repeats (it comes back the same, and the transcript is then left untouched).
* a **fragment**: a segment of at most :data:`FRAGMENT_MAX_WORDS` words with low mean word
  confidence next to a long stretch with no text. Whisper invents these over music and crowd
  noise. They are dropped, not re-decoded.

Nothing here talks to storage or loads a model; :mod:`citypods.ops.asr_audit` does that.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace

# Bump when detection or repair behaviour changes, so already-audited transcripts are re-audited.
REPAIR_VERSION = "1"

MIN_REPEATS = 4
MAX_PHRASE_WORDS = 4
MIN_PHRASE_CHARS = 4
# A short phrase ("you") counts as a loop only when the run is long.
LONG_RUN = 8
WINDOW_PAD_S = 20.0
MAX_WINDOW_S = 600.0
# More suspects than this in one transcript means something is wrong with the episode, not a
# stray hallucination: leave it alone and report it for a person.
MAX_SPANS = 12
FRAGMENT_MAX_WORDS = 5
FRAGMENT_MAX_MEAN_P = 0.6
FRAGMENT_GAP_S = 60.0

_NON_WORD = re.compile(r"\W+")
_FIX_SUFFIX = re.compile(r"-fix[0-9a-f]{12}(?=\.)")


def _norm(word: str) -> str:
    return _NON_WORD.sub("", str(word).lower())


@dataclass(frozen=True)
class Loop:
    """A repeated phrase, as an inclusive range of segment indexes and its time span."""

    first: int
    last: int
    start: float
    end: float
    phrase: str
    repeats: int


@dataclass
class RepairPlan:
    loops: list[Loop] = field(default_factory=list)
    fragments: list[int] = field(default_factory=list)  # segment indexes to drop
    too_many: bool = False

    @property
    def empty(self) -> bool:
        return not self.loops and not self.fragments


@dataclass
class RepairResult:
    segments: list[dict]
    notes: list[dict] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return any(n["action"] in ("redecoded", "dropped") for n in self.notes)


def _tokens(segments: Sequence[dict]) -> list[tuple[str, int, float, float]]:
    out = []
    for index, seg in enumerate(segments):
        words = seg.get("words") or []
        if words:
            for w in words:
                out.append((_norm(w.get("w", "")), index, float(w["s"]), float(w["e"])))
        else:
            for token in str(seg.get("text", "")).split():
                out.append((_norm(token), index, float(seg["start"]), float(seg["end"])))
    return out


def find_loops(segments: Sequence[dict]) -> list[Loop]:
    """Every phrase repeated :data:`MIN_REPEATS` or more times in a row, merged by overlap."""
    toks = _tokens(segments)
    norms = [t[0] for t in toks]
    spans: list[tuple[int, int, str, int]] = []  # token range [i, j), phrase, repeats
    for n in range(1, MAX_PHRASE_WORDS + 1):
        i = 0
        while i + n * MIN_REPEATS <= len(norms):
            phrase = norms[i : i + n]
            if norms[i] and norms[i + n : i + 2 * n] == phrase:
                reps, j = 2, i + 2 * n
                while norms[j : j + n] == phrase:
                    reps += 1
                    j += n
                long_enough = len("".join(phrase)) >= MIN_PHRASE_CHARS or reps >= LONG_RUN
                if reps >= MIN_REPEATS and long_enough:
                    spans.append((i, j, " ".join(phrase), reps))
                    i = j
                    continue
            i += 1
    spans.sort()
    merged: list[Loop] = []
    for i, j, phrase, reps in spans:
        first, last = toks[i][1], toks[j - 1][1]
        start, end = toks[i][2], toks[j - 1][3]
        if merged and first <= merged[-1].last:
            prev = merged[-1]
            strongest = prev.phrase if prev.repeats >= reps else phrase
            merged[-1] = Loop(
                prev.first,
                max(prev.last, last),
                min(prev.start, start),
                max(prev.end, end),
                strongest,
                max(prev.repeats, reps),
            )
        else:
            merged.append(Loop(first, last, start, end, phrase, reps))
    return merged


def find_fragments(segments: Sequence[dict], skip: set[int] = frozenset()) -> list[int]:
    """Short, low-confidence segments adjacent to a long stretch with no text."""
    found = []
    for i, seg in enumerate(segments):
        if i in skip:
            continue
        words = seg.get("words") or []
        probs = [w["p"] for w in words if isinstance(w.get("p"), int | float)]
        if not probs or len(words) > FRAGMENT_MAX_WORDS:
            continue
        if sum(probs) / len(probs) >= FRAGMENT_MAX_MEAN_P:
            continue
        before = seg["start"] - (segments[i - 1]["end"] if i else 0.0)
        after = segments[i + 1]["start"] - seg["end"] if i + 1 < len(segments) else 0.0
        if max(before, after) >= FRAGMENT_GAP_S:
            found.append(i)
    return found


def plan_repair(segments: Sequence[dict]) -> RepairPlan:
    loops = find_loops(segments)
    covered = {i for loop in loops for i in range(loop.first, loop.last + 1)}
    fragments = find_fragments(segments, covered)
    plan = RepairPlan(loops=loops, fragments=fragments)
    if len(loops) + len(fragments) > MAX_SPANS:
        plan.too_many = True
    return plan


def _windows(
    segments: Sequence[dict], loops: Sequence[Loop]
) -> list[tuple[int, int, int, int, Loop]]:
    """``(decode_lo, decode_hi, replace_lo, replace_hi, loop)`` segment index ranges.

    The decode range is each loop plus :data:`WINDOW_PAD_S` either side, so the decoder has
    context and a clean start, snapped outward to whole segments. Only the loop's own segments
    (the replace range) are swapped out; the padding keeps its original, better-punctuated text.
    Overlapping windows are merged."""
    ranges: list[list] = []
    for loop in loops:
        lo, hi = loop.first, loop.last
        while lo > 0 and segments[lo - 1]["start"] >= loop.start - WINDOW_PAD_S:
            lo -= 1
        while hi + 1 < len(segments) and segments[hi + 1]["end"] <= loop.end + WINDOW_PAD_S:
            hi += 1
        if ranges and lo <= ranges[-1][1] + 1:
            last = ranges[-1]
            last[1] = max(last[1], hi)
            last[3] = max(last[3], loop.last)
        else:
            ranges.append([lo, hi, loop.first, loop.last, loop])
    return [tuple(r) for r in ranges]  # type: ignore[misc]


def segment_dict(seg) -> dict:
    """One decoder segment (an object with ``.words``) as a word-sidecar segment dict."""
    words = []
    for w in getattr(seg, "words", None) or []:
        token = (getattr(w, "word", "") or "").strip()
        if not token:
            continue
        entry = {"w": token, "s": round(float(w.start), 3), "e": round(float(w.end), 3)}
        prob = getattr(w, "probability", None)
        if isinstance(prob, int | float):
            entry["p"] = round(float(prob), 4)
        words.append(entry)
    return {
        "start": round(float(seg.start), 3),
        "end": round(float(seg.end), 3),
        "text": (seg.text or "").strip(),
        "words": words,
    }


def _text_tokens(segments: Sequence[dict]) -> list[str]:
    return [t[0] for t in _tokens(segments) if t[0]]


def apply_repair(
    segments: Sequence[dict],
    plan: RepairPlan,
    redecode: Callable[[float, float], Sequence],
) -> RepairResult:
    """Re-decode each looped window and drop fragments; return the new segments and a note per
    span. A window whose re-decode matches the original, loops again or is empty is left as it
    was, so a false positive never changes the transcript."""
    notes: list[dict] = []
    replacements: dict[int, list[dict]] = {}
    removed: set[int] = set()
    for lo, hi, first, last, loop in _windows(segments, plan.loops):
        w0, w1 = segments[lo]["start"], segments[hi]["end"]
        base = {
            "kind": "loop",
            "start": segments[first]["start"],
            "end": segments[last]["end"],
            "phrase": loop.phrase,
            "repeats": loop.repeats,
        }
        if w1 - w0 > MAX_WINDOW_S:
            notes.append({**base, "action": "skipped", "reason": "window-too-long"})
            continue
        span_lo, span_hi = segments[first]["start"], segments[last]["end"]
        fresh = [segment_dict(s) for s in redecode(w0, w1)]
        fresh = [
            s
            for s in fresh
            if (s["text"] or s["words"]) and span_lo <= (s["start"] + s["end"]) / 2 <= span_hi
        ]
        original = list(segments[first : last + 1])
        if fresh and _text_tokens(fresh) == _text_tokens(original):
            # Speech that really repeats ("boom, boom, boom"): the decoders agree.
            notes.append({**base, "action": "confirmed"})
        elif not fresh or find_loops(fresh):
            reason = "still-looping" if fresh else "empty-redecode"
            notes.append({**base, "action": "unrepaired", "reason": reason})
        else:
            removed.update(range(first, last + 1))
            replacements[first] = fresh
            notes.append(
                {
                    **base,
                    "action": "redecoded",
                    "words_before": len(_text_tokens(original)),
                    "words_after": len(_text_tokens(fresh)),
                }
            )
    for i in plan.fragments:
        if i in removed:
            continue
        seg = segments[i]
        removed.add(i)
        notes.append(
            {
                "kind": "fragment",
                "action": "dropped",
                "start": seg["start"],
                "end": seg["end"],
                "text": seg["text"],
            }
        )
    out: list[dict] = []
    for i, seg in enumerate(segments):
        if i in replacements:
            out.extend(replacements[i])
        if i not in removed:
            out.append(seg)
    out.sort(key=lambda s: (s["start"], s["end"]))
    return RepairResult(segments=out, notes=notes)


def build_artifacts(
    segments: Sequence[dict], *, basis: str = "served", notes: Sequence[dict] = ()
) -> tuple[bytes, bytes]:
    """VTT and word-sidecar bytes for *segments*, built by the same functions the decoder uses.

    A ``repairs`` block records what was changed (a reader that ignores it sees an ordinary
    sidecar)."""
    from citypods import asr

    objs = [
        SimpleNamespace(
            start=s["start"],
            end=s["end"],
            text=s["text"],
            words=[
                SimpleNamespace(word=w["w"], start=w["s"], end=w["e"], probability=w.get("p"))
                for w in s.get("words", [])
            ],
        )
        for s in segments
    ]
    vtt = asr._to_vtt(objs)
    words = json.loads(asr._to_words_json(objs, basis))
    if notes:
        words["repairs"] = {"version": REPAIR_VERSION, "spans": list(notes)}
    body = json.dumps(words, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return vtt, body


def repaired_keys(asr_key: str, words_key: str, vtt: bytes, words: bytes) -> tuple[str, str]:
    """New content-addressed object keys. The name keeps its ``{uid}-asr-`` prefix, which the
    pipeline uses to recognise an ASR transcript, and gains ``-fix<digest>``."""
    digest = hashlib.sha256(vtt + b"\0" + words).hexdigest()[:12]

    def rename(key: str) -> str:
        key = _FIX_SUFFIX.sub("", key)
        ext = ".words.json" if key.endswith(".words.json") else os.path.splitext(key)[1]
        return f"{key[: len(key) - len(ext)]}-fix{digest}{ext}"

    return rename(asr_key), rename(words_key)
