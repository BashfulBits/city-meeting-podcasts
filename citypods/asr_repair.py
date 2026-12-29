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
  is re-decoded; if the sequential decoder reads the same words the transcript is left untouched,
  and if it finds no speech in the span the looped text was invented over non-speech and is
  dropped.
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

# A real loop is long: the pilot's was 56 repeats, and the strongest others found in a dry run over
# 60 recent transcripts were 71, 24, 12, 12, 11 and 10. Fewer repeats were almost always real
# speech ("thank you" x4-7, case numbers like "two six zero zero zero zero seven five", a chorus of
# "aye"), and re-decoding them made the text worse (lost punctuation, numbers fused).
MIN_REPEATS = 10
MAX_PHRASE_WORDS = 4
MIN_PHRASE_CHARS = 4
# A short phrase ("no", "you") counts as a loop only when the run is longer still.
LONG_RUN = 14
WINDOW_PAD_S = 20.0
MAX_WINDOW_S = 600.0
# More suspects than this in one transcript means something is wrong with the episode, not a
# stray hallucination: leave it alone and report it for a person.
MAX_SPANS = 12
FRAGMENT_MAX_WORDS = 5
FRAGMENT_MAX_MEAN_P = 0.6
FRAGMENT_GAP_S = 60.0

# Unintelligible audio (GH#3215, review/67 §5.10): hum with ducked or garbled speech still gets
# decoded, and Whisper invents sentences for it. Mean word probability separates it: 0.52 over the
# State of the City 2024 recording against 0.96 on real speech and at least 0.87 in the worst of
# 109 real 30 s gold windows. Stretches are only *flagged* (reported and kept in the audit ledger),
# never hidden: heavily accented or poor-quality real speech may also score low, and that has to be
# checked before anything acts on the flag. Bump the version when the detection changes, so
# already-scored transcripts are scored again (reading the sidecar only, no re-decode).
LOW_CONFIDENCE_VERSION = "2"
LOW_CONFIDENCE_MAX_MEAN_P = 0.7
# A unit with fewer scored words than this is not judged.
LOW_CONFIDENCE_MIN_WORDS = 8
# How words are cut into units (:func:`confidence_units`). Independent of the flag threshold, so
# calibrating the threshold never moves a unit a reviewer has already labelled.
LOW_CONFIDENCE_PAUSE_S = 3.0
LOW_CONFIDENCE_DROP_P = 0.6
LOW_CONFIDENCE_RECOVER_P = 0.75
LOW_CONFIDENCE_MIN_UNIT_S = 10.0
LOW_CONFIDENCE_MAX_UNIT_S = 60.0
_SMOOTH_WORDS = 4  # words either side in the rolling mean the cuts follow
_JOIN_GAP_S = 30.0  # a short unit never joins a neighbour across a longer silence than this
LOW_CONFIDENCE_MAX_SPANS = 20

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


def validate_segments(segments: object) -> str | None:
    """Why *segments* cannot be repaired, or ``None`` when it has the shape every function here
    relies on: a list of segments with a numeric ``start``/``end``, a string ``text`` and timed
    ``words``."""
    if not isinstance(segments, list):
        return "segments is not a list"

    def number(value) -> bool:
        return isinstance(value, int | float) and not isinstance(value, bool)

    for i, seg in enumerate(segments):
        if not isinstance(seg, dict) or not (number(seg.get("start")) and number(seg.get("end"))):
            return f"segment {i} has no numeric start/end"
        if not isinstance(seg.get("text", ""), str):
            return f"segment {i} text is not a string"
        words = seg.get("words", [])
        if not isinstance(words, list):
            return f"segment {i} words is not a list"
        for w in words:
            if not (isinstance(w, dict) and isinstance(w.get("w"), str)):
                return f"segment {i} has a malformed word"
            if not (number(w.get("s")) and number(w.get("e"))):
                return f"segment {i} has a word without numeric times"
            if "p" in w and not number(w["p"]):
                return f"segment {i} has a non-numeric word probability"
    return None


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


@dataclass(frozen=True)
class LowConfidenceSpan:
    """Adjoining flagged units: audio time ``start``..``end``, the words whose midpoint falls
    inside, and their mean probability."""

    start: float
    end: float
    words: int
    mean_p: float

    def as_dict(self) -> dict:
        return {
            "start": round(self.start),
            "end": round(self.end),
            "words": self.words,
            "mean_p": round(self.mean_p, 3),
        }


@dataclass(frozen=True)
class LowConfidencePolicy:
    """The detection settings. The threshold is committed in ``config/asr_low_confidence.yml`` so
    a reviewed PR can change it (GH#3215 calibration, :mod:`citypods.low_confidence_review`)."""

    max_mean_p: float = LOW_CONFIDENCE_MAX_MEAN_P
    min_words: int = LOW_CONFIDENCE_MIN_WORDS
    pause_s: float = LOW_CONFIDENCE_PAUSE_S
    drop_p: float = LOW_CONFIDENCE_DROP_P
    recover_p: float = LOW_CONFIDENCE_RECOVER_P
    min_unit_s: float = LOW_CONFIDENCE_MIN_UNIT_S
    max_unit_s: float = LOW_CONFIDENCE_MAX_UNIT_S

    def __post_init__(self) -> None:
        if not 0 < self.max_mean_p < 1:
            raise ValueError(f"max_mean_p must be between 0 and 1, got {self.max_mean_p}")
        if self.min_words < 1:
            raise ValueError(f"min_words must be at least 1, got {self.min_words}")
        if not self.pause_s > 0:
            raise ValueError(f"pause_s must be positive, got {self.pause_s}")
        if not 0 < self.drop_p <= self.recover_p < 1:
            raise ValueError("need 0 < drop_p <= recover_p < 1")
        if not 0 < self.min_unit_s <= self.max_unit_s:
            raise ValueError("need 0 < min_unit_s <= max_unit_s")

    @property
    def cut(self) -> str:
        """What decides where units begin and end. Labels of another cut are not comparable."""
        settings = (self.pause_s, self.drop_p, self.recover_p, self.min_unit_s, self.max_unit_s)
        floats = (repr(float(v)) for v in settings)
        return ":".join([LOW_CONFIDENCE_VERSION, *floats, str(self.min_words)])

    @property
    def version(self) -> str:
        """What a stored score was computed with: the code version alone for the default settings,
        else the settings too, so a committed change re-scores every transcript."""
        if self == LowConfidencePolicy():
            return LOW_CONFIDENCE_VERSION
        # repr() is exact for floats: two thresholds that classify a unit differently never
        # share a version.
        return f"{self.cut}:{self.max_mean_p!r}"


DEFAULT_LOW_CONFIDENCE_POLICY = LowConfidencePolicy()
LOW_CONFIDENCE_POLICY_PATH = "config/asr_low_confidence.yml"


def load_low_confidence_policy(path: str | os.PathLike = LOW_CONFIDENCE_POLICY_PATH):
    """The committed policy; the defaults when the file is absent. A malformed file raises: a
    typo must not silently score the whole catalog at a threshold nobody chose."""
    import yaml

    try:
        text = open(path, encoding="utf-8").read()  # noqa: PTH123, SIM115
    except FileNotFoundError:
        return DEFAULT_LOW_CONFIDENCE_POLICY
    data = yaml.safe_load(text)
    if data is None:  # an empty file: every setting at its default
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping")
    floats = ("max_mean_p", "pause_s", "drop_p", "recover_p", "min_unit_s", "max_unit_s")
    unknown = set(data) - {*floats, "min_words"}
    if unknown:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
    settings = {k: float(data[k]) for k in floats if k in data}
    if "min_words" in data:
        settings["min_words"] = int(data["min_words"])
    return LowConfidencePolicy(**settings)


@dataclass(frozen=True)
class ConfidenceUnit:
    """One stretch of speech with a roughly steady confidence, from its first word to its last.
    ``index`` is its position in the transcript."""

    index: int
    start: float
    end: float
    words: int
    mean_p: float
    text: str = ""


# A scored word while units are being cut: (start, end, probability, text).
_Word = tuple[float, float, float, str]


def _scored_words(segments: Sequence[dict]) -> list[_Word]:
    out = []
    for seg in segments:
        for w in seg.get("words") or []:
            p = w.get("p")
            if not isinstance(p, int | float) or isinstance(p, bool):
                continue
            start, end = float(w["s"]), float(w["e"])
            if (start + end) / 2 >= 0:
                out.append((start, end, float(p), str(w.get("w", "")).strip()))
    return sorted(out, key=lambda w: (w[0], w[1]))


def _mean(words: Sequence[_Word]) -> float:
    return sum(w[2] for w in words) / len(words)


def _split_at_pauses(words: list[_Word], pause_s: float) -> list[list[_Word]]:
    blocks: list[list[_Word]] = []
    end = 0.0
    for w in words:
        if not blocks or w[0] - end > pause_s:
            blocks.append([])
        blocks[-1].append(w)
        end = max(end, w[1])
    return blocks


def _split_at_changes(block: list[_Word], drop_p: float, recover_p: float) -> list[list[_Word]]:
    """Cut where the rolling mean falls below *drop_p* or climbs back above *recover_p*. The two
    levels differ so a stretch hovering between them is not chopped into pieces."""
    smooth = [
        _mean(block[max(0, i - _SMOOTH_WORDS) : i + _SMOOTH_WORDS + 1]) for i in range(len(block))
    ]
    low = smooth[0] < (drop_p + recover_p) / 2
    out: list[list[_Word]] = [[]]
    for w, level in zip(block, smooth, strict=True):
        if (low and level > recover_p) or (not low and level < drop_p):
            low = not low
            if out[-1]:
                out.append([])
        out[-1].append(w)
    return out


def _duration(words: Sequence[_Word]) -> float:
    return max(w[1] for w in words) - words[0][0]


def _split_long(words: list[_Word], max_s: float) -> list[list[_Word]]:
    """Cut a unit longer than *max_s* at its widest gap in the second half of that length."""
    out = []
    while len(words) > 1 and _duration(words) > max_s:
        fits = [i for i in range(1, len(words)) if words[i - 1][1] - words[0][0] <= max_s]
        if not fits:
            fits = [1]
        late = [i for i in fits if words[i][0] - words[0][0] >= max_s / 2] or fits[-1:]
        at = max(late, key=lambda i: (words[i][0] - words[i - 1][1], i))
        out.append(words[:at])
        words = words[at:]
    return [*out, words]


def _join_short(units: list[list[_Word]], policy: LowConfidencePolicy) -> list[list[_Word]]:
    """Fold each unit too short to judge into the neighbour closest to it in confidence. Scattered
    invented words between silences would otherwise each fall under ``min_words`` and never be
    scored."""

    def short(u):
        return len(u) < policy.min_words or _duration(u) < policy.min_unit_s

    i = 0
    while i < len(units):
        unit = units[i]
        if not short(unit):
            i += 1
            continue
        options = []
        for j in (i - 1, i + 1):
            if not 0 <= j < len(units):
                continue
            first, second = sorted((units[i], units[j]), key=lambda u: u[0][0])
            gap = second[0][0] - max(w[1] for w in first)
            joined = first + second
            if gap <= _JOIN_GAP_S and _duration(joined) <= policy.max_unit_s:
                options.append((abs(_mean(units[j]) - _mean(unit)), gap, j, joined))
        if not options:
            i += 1
            continue
        _, _, j, joined = min(options, key=lambda o: o[:3])
        units[min(i, j) : max(i, j) + 1] = [joined]
        i = min(i, j)  # the joined unit may still be short
    return units


def confidence_units(segments: Sequence[dict], policy: LowConfidencePolicy) -> list[ConfidenceUnit]:
    """The transcript's scored words cut into units, in time order: at pauses, then where
    confidence changes level, then bounded between ``min_unit_s`` and ``max_unit_s`` where the
    neighbouring words allow. Words without a probability are ignored, and the result does not
    depend on how the decoder cut segments. The mean is rounded to the sidecar's own precision
    (4 places), so a unit sitting exactly on a threshold is not moved across it by float
    summation error."""
    pieces: list[list[_Word]] = []
    for block in _split_at_pauses(_scored_words(segments), policy.pause_s):
        for piece in _split_at_changes(block, policy.drop_p, policy.recover_p):
            pieces.extend(_split_long(piece, policy.max_unit_s))
    return [
        ConfidenceUnit(
            index=i,
            start=round(words[0][0], 2),
            end=round(max(w[1] for w in words), 2),
            words=len(words),
            mean_p=round(_mean(words), 4),
            text=" ".join(w[3] for w in words),
        )
        for i, words in enumerate(_join_short(pieces, policy))
    ]


def adjoins(earlier: ConfidenceUnit, later: ConfidenceUnit) -> bool:
    """Whether two units are neighbours with no long silence between them."""
    return later.index == earlier.index + 1 and later.start - earlier.end <= _JOIN_GAP_S


def is_low(unit: ConfidenceUnit, policy: LowConfidencePolicy) -> bool:
    return unit.words >= policy.min_words and unit.mean_p < policy.max_mean_p


@dataclass
class LowConfidenceReport:
    """What :func:`find_low_confidence` found. ``scored_words`` is 0 when the sidecar carries no
    word probabilities (schema v1, or a provider transcript), and then nothing can be flagged."""

    spans: list[LowConfidenceSpan] = field(default_factory=list)
    scored_words: int = 0
    flagged_words: int = 0
    flagged_seconds: float = 0.0
    version: str = LOW_CONFIDENCE_VERSION

    def as_dict(self) -> dict:
        data = {
            "v": self.version,
            "scored_words": self.scored_words,
            "flagged_words": self.flagged_words,
            "flagged_seconds": round(self.flagged_seconds),
        }
        if self.spans:
            data["spans"] = [s.as_dict() for s in self.spans[:LOW_CONFIDENCE_MAX_SPANS]]
            if len(self.spans) > LOW_CONFIDENCE_MAX_SPANS:
                data["spans_omitted"] = len(self.spans) - LOW_CONFIDENCE_MAX_SPANS
        return data


def find_low_confidence(
    segments: Sequence[dict],
    policy: LowConfidencePolicy = DEFAULT_LOW_CONFIDENCE_POLICY,
) -> LowConfidenceReport:
    """Stretches whose words have a mean probability below ``policy.max_mean_p``.

    A unit (see :func:`confidence_units`) is flagged when it holds at least ``policy.min_words``
    scored words and their mean is below the threshold; adjoining flagged units are merged into
    one span. Report only: nothing here changes the transcript."""
    units = confidence_units(segments, policy)
    report = LowConfidenceReport(scored_words=sum(u.words for u in units), version=policy.version)
    run: list[ConfidenceUnit] = []

    def close() -> None:
        if not run:
            return
        words = sum(u.words for u in run)
        report.spans.append(
            LowConfidenceSpan(
                start=run[0].start,
                end=run[-1].end,
                words=words,
                mean_p=sum(u.mean_p * u.words for u in run) / words,
            )
        )
        report.flagged_words += words
        report.flagged_seconds += sum(u.end - u.start for u in run)
        run.clear()

    for unit in units:
        if not is_low(unit, policy):
            close()
            continue
        if run and not adjoins(run[-1], unit):
            close()
        run.append(unit)
    close()
    return report


def plan_repair(segments: Sequence[dict]) -> RepairPlan:
    loops = find_loops(segments)
    covered = {i for loop in loops for i in range(loop.first, loop.last + 1)}
    fragments = find_fragments(segments, covered)
    plan = RepairPlan(loops=loops, fragments=fragments)
    if len(loops) + len(fragments) > MAX_SPANS:
        plan.too_many = True
    return plan


@dataclass
class _Window:
    """One decode of ``start``..``end`` seconds, serving one or more loops.

    Each loop keeps its own replacement interval (``(first, last, loop)``): when two windows
    overlap they share a single decode, but the ordinary speech between the loops is never
    replaced."""

    start: float
    end: float
    intervals: list[tuple[int, int, Loop]]


def _windows(segments: Sequence[dict], loops: Sequence[Loop]) -> list[_Window]:
    """Decode windows: each loop plus :data:`WINDOW_PAD_S` either side, so the decoder has context
    and a clean start. The padding is audio time, not segments, so it counts even where the
    transcript has no text. Overlapping windows are merged; the start is clamped at zero (ffmpeg
    stops at the end of the file)."""
    windows: list[_Window] = []
    for loop in loops:
        # The replacement is whole segments, which can reach past the looped words themselves.
        start = max(0.0, min(loop.start, segments[loop.first]["start"]) - WINDOW_PAD_S)
        end = max(loop.end, segments[loop.last]["end"]) + WINDOW_PAD_S
        if windows and start <= windows[-1].end:
            windows[-1].end = max(windows[-1].end, end)
            windows[-1].intervals.append((loop.first, loop.last, loop))
        else:
            windows.append(_Window(start, end, [(loop.first, loop.last, loop)]))
    return windows


def _clip(segments: Sequence[dict], lo: float, hi: float) -> list[dict]:
    """The part of freshly decoded *segments* that lies inside ``lo``..``hi``, by word midpoint.

    A decoded segment can straddle the edge of the interval being replaced; keeping all of it would
    repeat words the original transcript still has next to it."""
    out = []
    for seg in segments:
        words = seg.get("words") or []
        if not words:
            if lo <= (seg["start"] + seg["end"]) / 2 <= hi:
                out.append(seg)
            continue
        kept = [w for w in words if lo <= (w["s"] + w["e"]) / 2 <= hi]
        if len(kept) == len(words):
            out.append(seg)
        elif kept:
            out.append(
                {
                    "start": kept[0]["s"],
                    "end": kept[-1]["e"],
                    "text": " ".join(w["w"] for w in kept),
                    "words": kept,
                }
            )
    return out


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
    for window in _windows(segments, plan.loops):
        fresh_all: list[dict] | None = None
        for first, last, loop in window.intervals:
            span_lo, span_hi = segments[first]["start"], segments[last]["end"]
            base = {
                "kind": "loop",
                "start": span_lo,
                "end": span_hi,
                "phrase": loop.phrase,
                "repeats": loop.repeats,
            }
            if window.end - window.start > MAX_WINDOW_S:
                notes.append({**base, "action": "skipped", "reason": "window-too-long"})
                continue
            if fresh_all is None:
                fresh_all = [segment_dict(s) for s in redecode(window.start, window.end)]
            fresh = _clip([s for s in fresh_all if s["text"] or s["words"]], span_lo, span_hi)
            original = list(segments[first : last + 1])
            if fresh and _text_tokens(fresh) == _text_tokens(original):
                # Speech that really repeats ("boom, boom, boom"): the decoders agree.
                notes.append({**base, "action": "confirmed"})
            elif not fresh:
                # No speech inside the interval: a loop this long was invented over music, crowd
                # noise or silence. Drop it rather than leave it in the transcript.
                removed.update(range(first, last + 1))
                notes.append(
                    {
                        **base,
                        "action": "dropped",
                        "reason": "no speech in the re-decode",
                        "words_before": len(_text_tokens(original)),
                        "words_after": 0,
                    }
                )
            elif find_loops(fresh):
                notes.append({**base, "action": "unrepaired", "reason": "still-looping"})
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
    segments: Sequence[dict],
    *,
    basis: str = "served",
    notes: Sequence[dict] = (),
    original: dict | None = None,
) -> tuple[bytes, bytes]:
    """VTT and word-sidecar bytes for *segments*, built by the same functions the decoder uses.

    A ``repairs`` block records what was changed and, in *original*, the keys of the transcript it
    replaced (a reader that ignores the block sees an ordinary sidecar)."""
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
        if original:
            words["repairs"]["original"] = dict(original)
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
