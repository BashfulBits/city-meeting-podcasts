"""Weekly human review of the unintelligible-audio flag, and threshold calibration (GH#3215).

The stored-transcript audit flags 60 s windows whose mean word probability is below a committed
threshold (``config/asr_low_confidence.yml``, :func:`citypods.asr_repair.find_low_confidence`).
Whether a flagged stretch really is unintelligible, and whether real speech just above the
threshold is not, is a person's call. This module turns that call into calibration data:

* **Package.** Once a week about :data:`SEGMENT_LIMIT` segments go into one rolling GitHub issue:
  flagged stretches (below the threshold) and near-misses (just above it), so labels land on both
  sides of the line. Each segment has a listen link, a short transcript excerpt, a "should hide"
  and a "should keep" box, and a "Hide only" range the reviewer can narrow.
* **Ingest.** A maintainer's ``/apply`` (and the next weekly run, before it replaces the issue)
  reads the ticks. The issue body is untrusted: a segment is looked up by id in the durable review
  state, and only its stored windows and scores are labelled; the body contributes nothing but the
  two boxes and the range. Each 60 s window becomes one label, ``hide`` or ``keep``.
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

SEGMENT_LIMIT = 12
FLAGGED_SHARE = 8  # the rest are near-misses; either kind fills the other's shortfall
MAX_SEGMENT_WINDOWS = 5
NEAR_MARGIN = 0.15  # a near-miss window scores in [threshold, threshold + margin)
MAX_SIDECAR_READS = 60
MAX_SEGMENTS_PER_TRANSCRIPT = 2
EXCERPT_CHARS = 280
# Segments stay answerable for a few weeks after their issue is replaced.
KEEP_BATCHES = 4

# Calibration gates. Labels are windows, so one long hum stretch contributes several; the gates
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


def window_id(sk: str, uid: str, key: str, start: float, end: float) -> str:
    """One window of one transcript. The window's length is part of it, so a label taken with
    60 s windows is never mistaken for one of a different window size."""
    return _id(sk, uid, key, round(start), round(end))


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
    windows: list[dict]  # {"start", "end", "words", "mean_p"}
    excerpt: str
    batch: str = ""

    @property
    def start(self) -> float:
        return self.windows[0]["start"]

    @property
    def end(self) -> float:
        return self.windows[-1]["end"]

    @property
    def mean_p(self) -> float:
        words = sum(w["words"] for w in self.windows)
        return sum(w["mean_p"] * w["words"] for w in self.windows) / max(1, words)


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


def _window_dict(w: asr_repair.ConfidenceWindow) -> dict:
    return {"start": w.start, "end": w.end, "words": w.words, "mean_p": w.mean_p}


def _excerpt(windows: Iterable[asr_repair.ConfidenceWindow]) -> str:
    text = " ".join(w.text for w in windows).strip()
    return text if len(text) <= EXCERPT_CHARS else text[: EXCERPT_CHARS - 1].rstrip() + "…"


def _flagged_runs(windows, policy, labelled: set[str], wid) -> list[list]:
    runs: list[list] = []
    for w in windows:
        if not asr_repair.is_low(w, policy) or wid(w) in labelled:
            continue
        if runs and runs[-1][-1].index == w.index - 1 and len(runs[-1]) < MAX_SEGMENT_WINDOWS:
            runs[-1].append(w)
        else:
            runs.append([w])
    return runs


def _near_windows(windows, policy, labelled: set[str], wid) -> list:
    near = [
        w
        for w in windows
        if w.words >= policy.min_words
        and policy.max_mean_p <= w.mean_p < policy.max_mean_p + NEAR_MARGIN
        and wid(w) not in labelled
    ]
    return sorted(near, key=lambda w: (w.mean_p, w.index))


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
    """Up to *limit* segments: flagged stretches first (up to *flagged_share*), then near-misses.

    *records_for(sk)* returns that source's records; *read_segments(words_key)* returns a word
    sidecar's segments in served time, or ``None``. Reads are bounded by *max_reads*, windows that
    already carry a label are skipped, and one transcript contributes at most
    :data:`MAX_SEGMENTS_PER_TRANSCRIPT` segments."""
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
        cache[k] = (rec, asr_repair.window_stats(segs, policy.window_s))
        return cache[k]

    out: list[Segment] = []
    per_transcript: dict[str, int] = {}
    used: set[str] = set()  # window ids already in this batch (a later pass must not repeat them)

    def add(kind: str, k: str, rec: dict, run: list) -> None:
        sk, uid = k.split("/", 1)
        key = rec["transcript"]["key"]
        out.append(
            Segment(
                # The shown windows and scores are part of the id: a later batch that groups
                # the same minutes differently (another threshold) is a different segment, and
                # never overwrites what an older issue showed.
                id=_id(sk, uid, key, kind, *((w.start, w.end, w.mean_p) for w in run)),
                kind=kind,
                sk=sk,
                uid=uid,
                key=key,
                title=str(rec.get("title") or uid),
                published=str(rec.get("published") or "")[:10],
                audio_url=rec["audio"]["url"],
                windows=[_window_dict(w) for w in run],
                excerpt=_excerpt(run),
                batch=week,
            )
        )
        per_transcript[k] = per_transcript.get(k, 0) + 1
        used.update(window_id(sk, uid, key, w.start, w.end) for w in run)

    def fill(kind: str, pool: list[str], target: int) -> None:
        for k in pool:
            if len(out) >= target or reads >= max_reads and k not in cache:
                return
            loaded = load(k)
            if loaded is None:
                continue
            rec, windows = loaded
            sk, uid = k.split("/", 1)
            key = rec["transcript"]["key"]

            def wid(w, sk=sk, uid=uid, key=key):
                return window_id(sk, uid, key, w.start, w.end)

            taken = labelled | used

            if kind == "flagged":
                candidates = _flagged_runs(windows, policy, taken, wid)
            else:
                candidates = [[w] for w in _near_windows(windows, policy, taken, wid)]
            for run in candidates:
                if len(out) >= target or per_transcript.get(k, 0) >= MAX_SEGMENTS_PER_TRANSCRIPT:
                    break
                add(kind, k, rec, run)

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
        "Each segment below is one stretch the audit flagged as possibly unintelligible audio "
        f"(mean word confidence below **{policy.max_mean_p:g}** over {policy.window_s:g} s "
        "windows), or one just above that line. Listen, then tick **one** box:",
        "",
        f"- **{HIDE_CHOICE}** if the stretch is unintelligible and its transcript text is "
        "invented. If only part of it is, edit the **Hide only** range to that part (whole "
        "minutes count when at least half of the minute is inside the range).",
        f"- **{KEEP_CHOICE}** if it is real, followable speech, even if hard to hear.",
        "",
        "Leave a segment unticked to skip it. Comment `/apply` when done (the next weekly run "
        "also records whatever is ticked before it replaces this issue). Nothing is hidden from "
        "any transcript: the labels only calibrate the threshold, and a change to it arrives as "
        "a PR for review.",
        "",
        f"**Calibration:** {status}",
        "",
    ]
    for n, seg in enumerate(segments, 1):
        kind = "flagged" if seg.kind == "flagged" else "near-miss, not flagged"
        per_minute = " · ".join(f"{fmt_time(w['start'])} {w['mean_p']:.2f}" for w in seg.windows)
        start, end = fmt_time(seg.start), fmt_time(seg.end)
        lines += [
            f"### {n}. {_safe(seg.title)} ({seg.published}), {start}–{end}",
            "",
            f"{kind}; mean confidence {seg.mean_p:.2f}. "
            f"[Listen {start}–{end}]({seg.audio_url}#t={round(seg.start)},{round(seg.end)})",
            "",
            f"Per minute: {per_minute}",
            "",
            f"> {_safe(seg.excerpt) or '(no text)'}",
            "",
            _SEGMENT_MARKER.format(id=seg.id),
            f"- [ ] {HIDE_CHOICE}",
            f"- [ ] {KEEP_CHOICE}",
            f"- Hide only: {start}-{end}",
            "",
        ]
    lines.append(ISSUE_MARKER)
    return "\n".join(lines) + "\n"


@dataclass
class Decision:
    segment_id: str
    hide: bool
    range: tuple[float, float] | None = None  # the hidden part, when "should hide"


@dataclass
class ParseResult:
    decisions: list[Decision] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    unanswered: int = 0


def parse_issue(body: str, review: Mapping) -> ParseResult:
    """The ticked decisions in an issue body, checked against the durable review state."""
    result = ParseResult()
    body = (body or "").replace("\r\n", "\n")
    known = review.get("segments") or {}
    matches = list(_SEGMENT_RE.finditer(body))
    seen: set[str] = set()
    for i, m in enumerate(matches):
        seg_id = m.group(1)
        block = body[m.end() : matches[i + 1].start() if i + 1 < len(matches) else len(body)]
        if seg_id in seen:
            continue
        seen.add(seg_id)
        seg = known.get(seg_id)
        if not isinstance(seg, dict):
            result.problems.append(f"segment {seg_id} is no longer open for review; skipped")
            continue
        hide = bool(re.search(rf"(?mi)^- \[x\] {re.escape(HIDE_CHOICE)}\s*$", block))
        keep = bool(re.search(rf"(?mi)^- \[x\] {re.escape(KEEP_CHOICE)}\s*$", block))
        label = f"segment at {fmt_time(seg['windows'][0]['start'])} of {seg.get('title', '')}"
        if hide and keep:
            result.problems.append(f"{label}: both boxes ticked; skipped")
            continue
        if not hide and not keep:
            result.unanswered += 1
            continue
        if keep:
            result.decisions.append(Decision(seg_id, hide=False))
            continue
        lo, hi = seg["windows"][0]["start"], seg["windows"][-1]["end"]
        found = re.search(r"(?mi)^- Hide only:\s*(.*?)\s*$", block)
        rng = (lo, hi)
        if found and found.group(1):
            try:
                a, b = (parse_time(t) for t in found.group(1).split("-", 1))
            except ValueError:
                result.problems.append(f"{label}: cannot read the Hide only range; skipped")
                continue
            if not lo <= a < b <= hi:
                result.problems.append(
                    f"{label}: Hide only must lie within {fmt_time(lo)}-{fmt_time(hi)}; skipped"
                )
                continue
            rng = (a, b)
        result.decisions.append(Decision(seg_id, hide=True, range=rng))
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
    """One label per window of each decided segment; the latest decision wins. Returns the
    number of labels written or changed."""
    now = now or _utc_now()
    changed = 0
    for d in decisions:
        seg = review["segments"][d.segment_id]
        for w in seg["windows"]:
            if d.hide and d.range is not None:
                inside = max(0.0, min(w["end"], d.range[1]) - max(w["start"], d.range[0]))
                hide = inside * 2 >= w["end"] - w["start"]
            else:
                hide = d.hide
            wid = window_id(seg["sk"], seg["uid"], seg["key"], w["start"], w["end"])
            old = labels["labels"].get(wid)
            new = {
                "sk": seg["sk"],
                "uid": seg["uid"],
                "key": seg["key"],
                "start": w["start"],
                "end": w["end"],
                "words": w["words"],
                "mean_p": w["mean_p"],
                "hide": hide,
                "segment": d.segment_id,
                "kind": seg.get("kind"),
                "actor": actor,
                "issue": issue,
                "at": now,
            }
            if not old or old.get("hide") != hide:
                changed += 1
            if not old or old.get("hide") != hide or old.get("mean_p") != w["mean_p"]:
                labels["labels"][wid] = new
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

    def status(self) -> str:
        if self.action == "insufficient":
            return (
                f"{self.labels} labelled minutes ({self.hide} hide, {self.keep} keep); "
                f"{self.reason}."
            )
        lo, hi = self.interval or (None, None)
        base = (
            f"{self.labels} labelled minutes ({self.hide} hide, {self.keep} keep). The current "
            f"threshold {self.current:g} misclassifies {self.current_errors}; the best fit "
            f"{self.best:g} misclassifies {self.best_errors} (90% bootstrap interval "
            f"{lo:g}–{hi:g})."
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
    """With *policy*, only labels comparable with it are used: windows of its length holding at
    least its minimum word count (a threshold change alone keeps every label usable)."""

    def usable(v) -> bool:
        if not isinstance(v, dict) or not isinstance(v.get("mean_p"), int | float):
            return False
        if policy is None:
            return True
        length = float(v.get("end", 0)) - float(v.get("start", 0))
        return abs(length - policy.window_s) < 1e-6 and int(v.get("words", 0)) >= policy.min_words

    points = [
        (float(v["mean_p"]), bool(v["hide"]))
        for v in (labels.get("labels") or {}).values()
        if usable(v)
    ]
    n_hide = sum(1 for _, h in points if h)
    s = Suggestion("insufficient", current, len(points), n_hide, len(points) - n_hide)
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
        "| | Threshold | Misclassified minutes |",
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
            f"- Labelled minutes: {s.labels} ({s.hide} should hide, {s.keep} should keep).",
            f"- 90% bootstrap interval of the best threshold: {lo:g}–{hi:g} "
            f"({BOOTSTRAP_ROUNDS} resamples); the current value is outside it.",
            f"- Gates: at least {MIN_LABELS} labels, {MIN_PER_CLASS} of each kind, and "
            f"{MIN_ERROR_GAIN} fewer errors.",
            "",
            "Merging changes only the flag: after it, the audit re-scores every stored "
            "transcript (sidecar reads, no re-decode). Nothing is hidden from any transcript.",
            "",
            "Labels are windows chosen near the current threshold, so the fit says where the "
            "line should sit, not how often the flag is right across the catalog.",
        ]
    )
