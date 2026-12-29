"""Weekly human review of the unintelligible-audio flag, and threshold calibration (GH#3215).

The stored-transcript audit flags stretches of speech whose mean word probability is below a
committed threshold (``config/asr_low_confidence.yml``,
:func:`citypods.asr_repair.find_low_confidence`). Whether a flagged stretch really is
unintelligible, and whether real speech just above the threshold is not, is a person's call. This
module turns that call into calibration data:

* **Package.** Once a week about :data:`SEGMENT_LIMIT` clips go into one rolling GitHub issue:
  flagged units (below the threshold) and near-misses (just above it), so labels land on both
  sides of the line. A clip is one unit of :func:`citypods.asr_repair.confidence_units`. Each has a
  listen link, its transcript text, and a "should hide", a "should keep" and a "don't care" box.
* **Ingest.** A maintainer's ``/apply`` (and the next weekly run, before it replaces the issue)
  reads the ticks. The issue body is untrusted: a clip is looked up by id in the durable review
  state, and only its stored times and scores are labelled; the body contributes nothing but the
  three boxes. "Don't care" is recorded, so the clip is not offered again, but is left out of the
  fit.
* **Suggest.** :func:`suggest_threshold` fits the threshold that best separates the labels and
  bootstraps it. A change is proposed, as a PR editing the config file, only with enough labels of
  both kinds, a bootstrap interval that excludes the current value, and a real drop in errors.

Nothing here hides anything from a transcript; the flag stays report-only.
"""

from __future__ import annotations

import hashlib
import html
import json
import random
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from citypods import asr_repair

REVIEW_NAME = "asr_low_confidence_review.json"
LABELS_NAME = "asr_low_confidence_labels.json"
SCHEMA = 1
ISSUE_LABEL = "asr-low-confidence-review"
ISSUE_MARKER = "<!-- citypods:asr-low-confidence v=1 -->"
_SEGMENT_MARKER = "<!-- citypods:asr-low-confidence-segment id={id} -->"
_SEGMENT_RE = re.compile(r"<!-- citypods:asr-low-confidence-segment id=([0-9a-f]{16}) -->")
HIDE_CHOICE = "should hide"
KEEP_CHOICE = "should keep"
SKIP_CHOICE = "don't care"

SEGMENT_LIMIT = 20
FLAGGED_SHARE = 13  # the rest are near-misses; either kind fills the other's shortfall
NEAR_MARGIN = 0.15  # a near-miss unit scores in [threshold, threshold + margin)
MAX_SIDECAR_READS = 60
MAX_SEGMENTS_PER_TRANSCRIPT = 2
EXCERPT_CHARS = 900
LISTEN_PAD_S = 5  # the link plays this much either side; only the clip itself is labelled
# Segments stay answerable for a few weeks after their issue is replaced.
KEEP_BATCHES = 4

# Calibration gates. Labels are clips, so one long hum stretch contributes several; the gates
# are deliberately conservative because a wrong threshold is applied to the whole catalog.
MIN_LABELS = 40
MIN_PER_CLASS = 10
MIN_ERROR_GAIN = 3
BOOTSTRAP_ROUNDS = 400
BOOTSTRAP_INTERVAL = (0.05, 0.95)
THRESHOLD_GRID = tuple(round(0.30 + i * 0.01, 2) for i in range(66))  # 0.30 .. 0.95


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _id(*parts: object) -> str:
    return hashlib.sha256("\0".join(str(p) for p in parts).encode()).hexdigest()[:16]


def _read(path: Path, key: str) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or not isinstance(data.get(key), dict):
        data = {"schema": SCHEMA, key: {}}
    return data


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, sort_keys=True, indent=1) + "\n")


def load_review(state_dir: Path) -> dict:
    return _read(Path(state_dir) / REVIEW_NAME, "segments")


def save_review(state_dir: Path, data: dict) -> None:
    _write(Path(state_dir) / REVIEW_NAME, data)


def load_labels(state_dir: Path) -> dict:
    return _read(Path(state_dir) / LABELS_NAME, "labels")


def save_labels(state_dir: Path, data: dict) -> None:
    _write(Path(state_dir) / LABELS_NAME, data)


def clip_id(sk: str, uid: str, key: str, cut: str, start: float, end: float) -> str:
    """One unit of one transcript. The cut settings are part of it: the same times cut with other
    settings are a new clip, which its old label neither covers nor hides from review."""
    return _id(sk, uid, key, cut, f"{start:.2f}", f"{end:.2f}")


# ── Selection ─────────────────────────────────────────────────────────────────


@dataclass
class Segment:
    id: str
    kind: str  # "flagged" | "near"
    sk: str
    uid: str
    key: str
    title: str
    published: str
    audio_url: str
    start: float
    end: float
    words: int
    mean_p: float
    cut: str  # the unit settings the clip was cut with
    excerpt: str
    batch: str = ""


def _pools(ledger: Mapping, week: str) -> tuple[list[str], list[str]]:
    """Ledger keys of scored transcripts: those with flagged spans, and the rest. Each pool is in
    a deterministic order that changes every week, so batches rotate through the catalog."""
    flagged, other = [], []
    for k, entry in (ledger.get("entries") or {}).items():
        lc = entry.get("lc") if isinstance(entry, dict) else None
        if not isinstance(lc, dict) or not lc.get("scored_words"):
            continue
        (flagged if lc.get("spans") else other).append(k)

    def order(k):
        return _id(week, k)

    return sorted(flagged, key=order), sorted(other, key=order)


def _excerpt(text: str) -> str:
    text = text.strip()
    return text if len(text) <= EXCERPT_CHARS else text[: EXCERPT_CHARS - 1].rstrip() + "…"


def _flagged_units(units, policy, labelled: set[str], cid) -> list:
    return [u for u in units if asr_repair.is_low(u, policy) and cid(u) not in labelled]


def _near_units(units, policy, labelled: set[str], cid) -> list:
    near = [
        u
        for u in units
        if u.words >= policy.min_words
        and policy.max_mean_p <= u.mean_p < policy.max_mean_p + NEAR_MARGIN
        and cid(u) not in labelled
    ]
    return sorted(near, key=lambda u: (u.mean_p, u.index))


def select_segments(
    ledger: Mapping,
    records_for: Callable[[str], Mapping],
    read_segments: Callable[[str], list | None],
    policy: asr_repair.LowConfidencePolicy,
    *,
    week: str,
    labels: Mapping | None = None,
    limit: int = SEGMENT_LIMIT,
    flagged_share: int = FLAGGED_SHARE,
    max_reads: int = MAX_SIDECAR_READS,
) -> list[Segment]:
    """Up to *limit* clips: flagged units first (up to *flagged_share*), then near-misses.

    *records_for(sk)* returns that source's records; *read_segments(words_key)* returns a word
    sidecar's segments in served time, or ``None``. Reads are bounded by *max_reads*, clips that
    already carry a label are skipped, and one transcript contributes at most
    :data:`MAX_SEGMENTS_PER_TRANSCRIPT` clips."""
    labelled = set((labels or {}).get("labels", {}))
    flagged_pool, other_pool = _pools(ledger, week)
    cache: dict[str, tuple[dict, list] | None] = {}
    reads = 0

    def load(k: str):
        nonlocal reads
        if k in cache:
            return cache[k]
        cache[k] = None
        sk, uid = k.split("/", 1)
        rec = records_for(sk).get(uid)
        tr = rec.get("transcript") if isinstance(rec, dict) else None
        audio = rec.get("audio") if isinstance(rec, dict) else None
        url = audio.get("url") if isinstance(audio, dict) else None
        entry_key = (ledger.get("entries") or {}).get(k, {}).get("key")
        if not isinstance(tr, dict) or tr.get("key") != entry_key or not tr.get("words_key"):
            return None  # replaced since it was scored; the audit will score the new one
        if not isinstance(url, str) or not url.startswith("https://"):
            return None
        if reads >= max_reads:
            return None
        reads += 1
        segs = read_segments(tr["words_key"])
        if segs is None:
            return None
        cache[k] = (rec, asr_repair.confidence_units(segs, policy))
        return cache[k]

    out: list[Segment] = []
    per_transcript: dict[str, int] = {}
    used: set[str] = set()  # clip ids already in this batch (a later pass must not repeat them)

    def add(kind: str, k: str, rec: dict, unit) -> None:
        sk, uid = k.split("/", 1)
        key = rec["transcript"]["key"]
        out.append(
            Segment(
                # The cut is part of the id: the same stretch cut with other settings is a
                # different clip, and never overwrites what an older issue showed.
                id=_id(sk, uid, key, policy.cut, unit.start, unit.end, unit.mean_p),
                kind=kind,
                sk=sk,
                uid=uid,
                key=key,
                title=str(rec.get("title") or uid),
                published=str(rec.get("published") or "")[:10],
                audio_url=rec["audio"]["url"],
                start=unit.start,
                end=unit.end,
                words=unit.words,
                mean_p=unit.mean_p,
                cut=policy.cut,
                excerpt=_excerpt(unit.text),
                batch=week,
            )
        )
        per_transcript[k] = per_transcript.get(k, 0) + 1
        used.add(clip_id(sk, uid, key, policy.cut, unit.start, unit.end))

    def fill(kind: str, pool: list[str], target: int) -> None:
        for k in pool:
            if len(out) >= target or reads >= max_reads and k not in cache:
                return
            loaded = load(k)
            if loaded is None:
                continue
            rec, units = loaded
            sk, uid = k.split("/", 1)
            key = rec["transcript"]["key"]

            def cid(u, sk=sk, uid=uid, key=key):
                return clip_id(sk, uid, key, policy.cut, u.start, u.end)

            pick = _flagged_units if kind == "flagged" else _near_units
            for unit in pick(units, policy, labelled | used, cid):
                if len(out) >= target or per_transcript.get(k, 0) >= MAX_SEGMENTS_PER_TRANSCRIPT:
                    break
                add(kind, k, rec, unit)

    fill("flagged", flagged_pool, min(limit, flagged_share))
    # Near-misses come from any scored transcript, flagged ones included.
    fill("near", other_pool + flagged_pool, limit)
    if len(out) < limit:
        fill("flagged", flagged_pool, limit)  # not enough near-misses: more flagged instead
    return out


# ── Issue rendering and parsing ───────────────────────────────────────────────


def fmt_time(seconds: float) -> str:
    seconds = max(0, round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_time(text: str) -> float:
    parts = text.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"not a time: {text!r}")
    value = 0
    for p in parts:
        value = value * 60 + int(p)
    return float(value)


def _safe(text: str) -> str:
    """Transcript text is untrusted: no HTML, no markdown structure, one line."""
    text = re.sub(r"\s+", " ", text).strip()
    text = html.escape(text, quote=False)
    return re.sub(r"([`*_\[\]#|~])", r"\\\1", text)


def render_issue(
    segments: list[Segment],
    policy: asr_repair.LowConfidencePolicy,
    *,
    week: str,
    status: str,
) -> str:
    lines = [
        f"## Low-confidence audio review, {week}",
        "",
        "Each clip below is one stretch of speech with a roughly steady transcription confidence, "
        f"either flagged as possibly unintelligible (mean word confidence below "
        f"**{policy.max_mean_p:g}**) or just above that line. Listen, then tick **one** box:",
        "",
        f"- **{HIDE_CHOICE}** if the audio is unintelligible and the transcript text is invented.",
        f"- **{KEEP_CHOICE}** if it is real, followable speech, even if hard to hear.",
        f"- **{SKIP_CHOICE}** if it does not matter either way: unimportant, borderline, or a mix.",
        "",
        f"Each link plays {LISTEN_PAD_S} s either side for context; judge only the clip's own "
        "times. Leave a clip unticked to skip it for now. Comment `/apply` when done (the next "
        "weekly run also records whatever is ticked before it replaces this issue). Nothing is "
        "hidden from any transcript: the labels only calibrate the threshold, and a change to it "
        "arrives as a PR for review.",
        "",
        f"**Calibration:** {status}",
        "",
    ]
    for n, seg in enumerate(segments, 1):
        kind = "flagged" if seg.kind == "flagged" else "near-miss, not flagged"
        start, end = fmt_time(seg.start), fmt_time(seg.end)
        lo, hi = max(0, int(seg.start) - LISTEN_PAD_S), int(seg.end) + 1 + LISTEN_PAD_S
        lines += [
            f"### {n}. {_safe(seg.title)} ({seg.published}), {start}–{end}",
            "",
            f"{kind}; mean confidence {seg.mean_p:.2f}. [Listen]({seg.audio_url}#t={lo},{hi})",
            "",
            f"> {_safe(seg.excerpt) or '(no text)'}",
            "",
            _SEGMENT_MARKER.format(id=seg.id),
            f"- [ ] {HIDE_CHOICE}",
            f"- [ ] {KEEP_CHOICE}",
            f"- [ ] {SKIP_CHOICE}",
            "",
        ]
    lines.append(ISSUE_MARKER)
    return "\n".join(lines) + "\n"


@dataclass
class Decision:
    segment_id: str
    hide: bool | None  # None: the reviewer does not care either way


@dataclass
class ParseResult:
    decisions: list[Decision] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    unanswered: int = 0


_CHOICES = {HIDE_CHOICE: True, KEEP_CHOICE: False, SKIP_CHOICE: None}


def parse_issue(body: str, review: Mapping) -> ParseResult:
    """The ticked decisions in an issue body, checked against the durable review state."""
    result = ParseResult()
    body = (body or "").replace("\r\n", "\n")
    known = review.get("segments") or {}
    matches = list(_SEGMENT_RE.finditer(body))
    seen: set[str] = set()
    gone = 0
    for i, m in enumerate(matches):
        seg_id = m.group(1)
        block = body[m.end() : matches[i + 1].start() if i + 1 < len(matches) else len(body)]
        if seg_id in seen:
            continue
        seen.add(seg_id)
        seg = known.get(seg_id)
        # A clip stored by the earlier fixed-minute review has no cut and cannot be labelled.
        if not isinstance(seg, dict) or "cut" not in seg:
            gone += 1
            continue
        ticked = [
            hide
            for choice, hide in _CHOICES.items()
            if re.search(rf"(?mi)^- \[x\] {re.escape(choice)}\s*$", block)
        ]
        if len(ticked) > 1:
            label = f"clip at {fmt_time(seg['start'])} of {seg.get('title', '')}"
            result.problems.append(f"{label}: more than one box ticked; skipped")
        elif not ticked:
            result.unanswered += 1
        else:
            result.decisions.append(Decision(seg_id, hide=ticked[0]))
    if gone:
        result.problems.append(f"{gone} clip(s) are no longer open for review; skipped")
    return result


def record_decisions(
    labels: dict,
    review: Mapping,
    decisions: Iterable[Decision],
    *,
    actor: str,
    issue: int | None,
    now: str | None = None,
) -> int:
    """One label per decided clip; the latest decision wins. Returns the number of labels written
    or changed."""
    now = now or _utc_now()
    changed = 0
    for d in decisions:
        seg = review["segments"][d.segment_id]
        cid = clip_id(*(seg[k] for k in ("sk", "uid", "key", "cut", "start", "end")))
        old = labels["labels"].get(cid)
        if old and old.get("hide") == d.hide and old.get("mean_p") == seg["mean_p"]:
            continue
        if not old or old.get("hide") != d.hide:
            changed += 1
        kept = ("sk", "uid", "key", "start", "end", "words", "mean_p", "cut", "kind")
        labels["labels"][cid] = {
            **{k: seg[k] for k in kept},
            "hide": d.hide,
            "segment": d.segment_id,
            "actor": actor,
            "issue": issue,
            "at": now,
        }
    return changed


def add_batch(review: dict, segments: Iterable[Segment], week: str) -> None:
    """Store the new batch and forget batches older than :data:`KEEP_BATCHES`."""
    for seg in segments:
        data = asdict(seg)
        data["batch"] = week
        review["segments"][seg.id] = data
    batches = sorted({s.get("batch", "") for s in review["segments"].values()}, reverse=True)
    keep = set(batches[:KEEP_BATCHES])
    review["segments"] = {k: v for k, v in review["segments"].items() if v.get("batch") in keep}


# ── Threshold suggestion ──────────────────────────────────────────────────────


@dataclass
class Suggestion:
    action: str  # "insufficient" | "hold" | "change"
    current: float
    labels: int = 0
    hide: int = 0
    keep: int = 0
    current_errors: int = 0
    best: float | None = None
    best_errors: int | None = None
    interval: tuple[float, float] | None = None
    reason: str = ""
    skipped: int = 0  # "don't care" labels, not fitted

    def status(self) -> str:
        counts = f"{self.labels} labelled clips ({self.hide} hide, {self.keep} keep)"
        if self.skipped:
            counts += f", plus {self.skipped} don't care"
        if self.action == "insufficient":
            return f"{counts}; {self.reason}."
        lo, hi = self.interval or (None, None)
        base = (
            f"{counts}. The current threshold {self.current:g} misclassifies "
            f"{self.current_errors}; the best fit {self.best:g} misclassifies {self.best_errors} "
            f"(90% bootstrap interval {lo:g}–{hi:g})."
        )
        if self.action == "change":
            return base + f" A PR proposes {self.best:g}."
        return base + f" No change proposed: {self.reason}."


def _errors(points: list[tuple[float, bool]], t: float) -> int:
    return sum(1 for p, hide in points if (p < t) != hide)


def _best(points: list[tuple[float, bool]], current: float) -> float:
    """The grid threshold with the fewest errors; ties go to the one nearest *current*, so an
    uninformative plateau never moves the threshold."""
    return min(THRESHOLD_GRID, key=lambda t: (_errors(points, t), abs(t - current), t))


def suggest_threshold(
    labels: Mapping,
    current: float,
    *,
    seed: int = 3215,
    policy: asr_repair.LowConfidencePolicy | None = None,
) -> Suggestion:
    """With *policy*, only labels comparable with it are used: clips cut with its settings and
    holding at least its minimum word count (a threshold change alone keeps every label usable).
    "Don't care" labels are counted but never fitted."""

    def usable(v) -> bool:
        if not isinstance(v, dict) or not isinstance(v.get("mean_p"), int | float):
            return False
        if policy is None:
            return True
        return v.get("cut") == policy.cut and int(v.get("words", 0)) >= policy.min_words

    used = [v for v in (labels.get("labels") or {}).values() if usable(v)]
    points = [(float(v["mean_p"]), v["hide"]) for v in used if isinstance(v.get("hide"), bool)]
    n_hide = sum(1 for _, h in points if h)
    s = Suggestion("insufficient", current, len(points), n_hide, len(points) - n_hide)
    s.skipped = sum(1 for v in used if v.get("hide") is None)
    s.current_errors = _errors(points, current)
    if len(points) < MIN_LABELS:
        s.reason = f"a suggestion needs at least {MIN_LABELS}"
        return s
    if min(s.hide, s.keep) < MIN_PER_CLASS:
        s.reason = f"a suggestion needs at least {MIN_PER_CLASS} of each kind"
        return s
    s.best = _best(points, current)
    s.best_errors = _errors(points, s.best)
    rng = random.Random(seed)
    boots = sorted(
        _best([points[rng.randrange(len(points))] for _ in points], current)
        for _ in range(BOOTSTRAP_ROUNDS)
    )
    lo = boots[int(BOOTSTRAP_INTERVAL[0] * (len(boots) - 1))]
    hi = boots[int(BOOTSTRAP_INTERVAL[1] * (len(boots) - 1))]
    s.interval = (lo, hi)
    gain = s.current_errors - s.best_errors
    if lo <= current <= hi:
        s.action, s.reason = "hold", "the current threshold is inside the interval"
    elif gain < MIN_ERROR_GAIN:
        s.action, s.reason = "hold", f"the best fit saves fewer than {MIN_ERROR_GAIN} errors"
    else:
        s.action = "change"
    return s


# ── Config edit and PR text ───────────────────────────────────────────────────

THRESHOLD_BRANCH = "chore/asr-low-confidence-threshold"
_THRESHOLD_LINE = re.compile(r"(?m)^max_mean_p:[ \t]*[0-9.]+[ \t]*$")


def set_threshold(text: str, value: float) -> str:
    """Replace the single ``max_mean_p:`` line; anything else in the file is left as it is."""
    if len(_THRESHOLD_LINE.findall(text)) != 1:
        raise ValueError("expected exactly one top-level max_mean_p line")
    return _THRESHOLD_LINE.sub(f"max_mean_p: {value:.2f}", text)


def pr_body(s: Suggestion, issue_url: str = "") -> str:
    lo, hi = s.interval or (0, 0)
    rows = [
        "| | Threshold | Misclassified clips |",
        "|---|---:|---:|",
        f"| current | {s.current:g} | {s.current_errors} |",
        f"| proposed | {s.best:g} | {s.best_errors} |",
    ]
    source = f" ([review issue]({issue_url}))" if issue_url else ""
    return "\n".join(
        [
            "Proposed by the low-confidence audio review (GH#3215, review/67 §5.14)"
            f"{source}: the maintainer labels now confidently support a different threshold "
            "for the unintelligible-audio flag.",
            "",
            *rows,
            "",
            f"- Labelled clips: {s.labels} ({s.hide} should hide, {s.keep} should keep).",
            f"- 90% bootstrap interval of the best threshold: {lo:g}–{hi:g} "
            f"({BOOTSTRAP_ROUNDS} resamples); the current value is outside it.",
            f"- Gates: at least {MIN_LABELS} labels, {MIN_PER_CLASS} of each kind, and "
            f"{MIN_ERROR_GAIN} fewer errors.",
            "",
            "Merging changes only the flag: after it, the audit re-scores every stored "
            "transcript (sidecar reads, no re-decode). Nothing is hidden from any transcript.",
            "",
            "Labels are clips chosen near the current threshold, so the fit says where the "
            "line should sit, not how often the flag is right across the catalog.",
        ]
    )
