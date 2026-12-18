#!/usr/bin/env python3
"""Serve the decision labeling scoring page (review/71).

Stdlib-only HTTP server. GET / renders one card per row in
``evals/judge/decision/labeling/decision-labeling-sheet.csv`` with
``yes`` / ``no`` / ``unsure`` buttons for ``outcome_correct`` and
``final_vote``, an optional ``correct_type`` input, and ``notes``.

POST /label updates that row atomically in the CSV.
POST /build-gold runs ``decision_labels_to_gold.build_gold`` and writes
``evals/judge/decision/gold.json``, returning the summary JSON.

    python3 scripts/serve_decision_scorer.py --port 8792
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import os
import sys
import tempfile
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from citypods.judging.decision_task import DECISION_TASK  # noqa: E402
from citypods.judging.probes import parse_probes  # noqa: E402
from citypods.judging.tasks import EpisodeTexts, Subject, task  # noqa: E402
from scripts.build_decision_labeling_sheet import COLUMNS  # noqa: E402
from scripts.decision_labels_to_gold import build_gold, summarize  # noqa: E402

DEFAULT_SHEET = Path("evals/judge/decision/labeling/decision-labeling-sheet.csv")
DEFAULT_EVIDENCE = Path("evals/judge/decision/labeling/decision-labeling-sheet.evidence.json")
DEFAULT_GOLD = Path("evals/judge/decision/gold.json")
DEFAULT_EPISODES = Path("evals/moments-split/golden/episodes.json")
_LOCK = threading.Lock()

PAGE_HEAD = """<!doctype html>
<meta charset="utf-8"><title>Decision labeling scorer</title>
<style>
body{font-family:system-ui,-apple-system,sans-serif;margin:2rem auto;max-width:64rem;
     padding:0 1rem;line-height:1.45}
.bar{display:flex;gap:1rem;align-items:center;flex-wrap:wrap;padding:.75rem 1rem;
     border:1px solid #ccc;border-radius:8px;margin-bottom:1.5rem;background:#fafafa}
.card{border:1px solid #bbb;border-radius:8px;padding:1rem 1.25rem;margin:1rem 0}
.card.done{opacity:.68;background:#f8fbf8}
.meta{color:#555;font-size:.9rem;margin-bottom:.4rem}
.ev{white-space:pre-wrap;background:#f5f5f5;padding:.75rem;border-radius:6px;
    font-size:.88rem;max-height:18rem;overflow:auto;margin:.6rem 0}
.controls{display:flex;flex-wrap:wrap;gap:1rem;align-items:center;margin-top:.75rem}
.grp{display:flex;gap:.25rem;align-items:center}
button{padding:.25rem .65rem;cursor:pointer;border:1px solid #999;border-radius:4px;background:#fff}
button.active{background:#111;color:#fff;border-color:#111}
button.primary{background:#0b57d0;color:#fff;border-color:#0b57d0;padding:.4rem .9rem}
input[type=text]{padding:.25rem .5rem;border:1px solid #bbb;border-radius:4px}
pre#gold-out{background:#f5f5f5;padding:.75rem;border-radius:6px;display:none}
</style>
<h1>Decision &amp; vote labeling (review/71)</h1>
<p>Check each AI-recorded decision against the transcript excerpt: is the recorded outcome right
(<code>outcome_correct</code>), and does this vote finally decide the item rather than a procedural
step (<code>final_vote</code>)?</p>
"""

PAGE_FOOT = """
<script>
async function setLabel(id, field, value, btn) {
  const res = await fetch('/label', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id, [field]: value})
  });
  if (!res.ok) { alert('Save failed'); return; }
  const data = await res.json();
  if (btn) {
    for (const b of btn.parentElement.querySelectorAll('button')) b.classList.remove('active');
    btn.classList.add('active');
  }
  const card = document.getElementById('card-' + id);
  if (card && data.row && data.row.outcome_correct && data.row.final_vote) {
    card.classList.add('done');
  } else if (card) {
    card.classList.remove('done');
  }
  document.getElementById('progress').textContent = data.done + ' / ' + data.total + ' labeled';
}
async function buildGold() {
  const res = await fetch('/build-gold', {method: 'POST'});
  const out = document.getElementById('gold-out');
  out.style.display = 'block';
  out.textContent = JSON.stringify(await res.json(), null, 2);
}
</script>
"""


def _read_rows(sheet_path: Path) -> list[dict[str, str]]:
    with sheet_path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _write_rows_atomic(sheet_path: Path, rows: list[dict[str, str]]) -> None:
    sheet_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".sheet-", suffix=".csv", dir=str(sheet_path.parent))
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(tmp_name, sheet_path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _done_count(rows: list[dict[str, str]]) -> int:
    return sum(
        1
        for r in rows
        if (r.get("outcome_correct") or "").strip() and (r.get("final_vote") or "").strip()
    )


def _load_t2_map(rows: list[dict[str, str]], episodes_path: Path | None) -> dict[str, str]:
    if not episodes_path or not episodes_path.exists():
        return {}
    episodes = json.loads(episodes_path.read_text(encoding="utf-8"))
    by_prefix = {e["episode_uid"][:8]: e for e in episodes}
    out: dict[str, str] = {}
    for row in rows:
        prefix = row["meeting"].rsplit("(", 1)[-1].rstrip(")")
        ep = by_prefix.get(prefix)
        if not ep:
            continue
        m, s = map(int, row["time"].split(":"))
        start = float(m * 60 + s)
        texts = EpisodeTexts(
            segments=ep["segments"],
            chapters=tuple(
                (str(c["chapter_id"]), str(c.get("title") or ""), c["start"], c.get("end"))
                for c in ep["chapters"]
            ),
        )
        ch = next(
            (
                str(c["chapter_id"])
                for c in ep["chapters"]
                if str(c.get("title") or "")[:140] == row["agenda_item"]
            ),
            None,
        )
        subj = Subject(
            task="decision",
            subject_id="subj-tmp",
            episode_uid=ep["episode_uid"],
            group=ep["episode_uid"],
            producer_model=None,
            payload={
                "chapter_id": ch,
                "decision_type": row["recorded_type"],
                "explanation": row["recorded_explanation"],
                "quote": row["vote_quote"],
                "start": start,
                "end": start,
            },
        )
        t2 = DECISION_TASK.evidence(subj, "T2", texts)
        if t2:
            out[row["id"]] = t2.text
    return out


def render_page(
    rows: list[dict[str, str]],
    *,
    only_unsure: bool = False,
    t2_map: dict[str, str] | None = None,
) -> str:
    done = _done_count(rows)
    shown = (
        [
            r
            for r in rows
            if (r.get("outcome_correct") or "").strip().lower() == "unsure"
            or (r.get("final_vote") or "").strip().lower() == "unsure"
        ]
        if only_unsure
        else rows
    )
    bar = (
        '<div class="bar">'
        f'<strong id="progress">{done} / {len(rows)} labeled</strong>'
        + (f"<span>(showing {len(shown)} unsure)</span>" if only_unsure else "")
        + '<button class="primary" onclick="buildGold()">Build gold.json &amp; error rate</button>'
        + "</div>"
        + '<pre id="gold-out"></pre>'
    )
    cards: list[str] = []
    for row in shown:
        rid = html.escape(row["id"])
        is_done = bool(
            (row.get("outcome_correct") or "").strip() and (row.get("final_vote") or "").strip()
        )
        cls = "card done" if is_done else "card"

        def _btns(field: str, current: str, row_id: str = rid) -> str:
            cur = current.strip().lower()
            out = []
            for val in ("yes", "no", "unsure"):
                active = " active" if cur == val else ""
                out.append(
                    f'<button class="{active}" '
                    f"onclick=\"setLabel('{row_id}','{field}','{val}',this)\">{val}</button>"
                )
            return "".join(out)

        ctype = html.escape(row.get("correct_type") or "")
        notes = html.escape(row.get("notes") or "")
        t2_text = (t2_map or {}).get(row["id"])
        t2_block = (
            "<details open><summary><strong>T2 wider transcript (240s / 1,200 words)</strong>"
            f'</summary><div class="ev">{html.escape(t2_text)}</div></details>'
            if t2_text
            else ""
        )
        cards.append(
            f'<div class="{cls}" id="card-{rid}">'
            f'<div class="meta">{html.escape(row["meeting"])} · {html.escape(row["time"])} · '
            f"<strong>{html.escape(row['recorded_type'])}</strong></div>"
            f"<div><strong>Agenda:</strong> {html.escape(row['agenda_item'])}</div>"
            f'<div class="ev">{html.escape(row["evidence"])}</div>'
            f"{t2_block}"
            '<div class="controls">'
            f'<div class="grp"><span>outcome_correct:</span>'
            f"{_btns('outcome_correct', row.get('outcome_correct') or '')}</div>"
            f'<div class="grp"><span>final_vote:</span>'
            f"{_btns('final_vote', row.get('final_vote') or '')}</div>"
            f'<label>correct_type: <input type="text" value="{ctype}" size="12" '
            f"onchange=\"setLabel('{rid}','correct_type',this.value,null)\"></label>"
            f'<label>notes: <input type="text" value="{notes}" size="24" '
            f"onchange=\"setLabel('{rid}','notes',this.value,null)\"></label>"
            "</div></div>"
        )
    return PAGE_HEAD + bar + "\n".join(cards) + PAGE_FOOT


def update_row(sheet_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    rid = str(payload.get("id") or "")
    with _LOCK:
        rows = _read_rows(sheet_path)
        target = next((r for r in rows if r["id"] == rid), None)
        if target is None:
            raise KeyError(rid)
        for field in ("outcome_correct", "final_vote", "correct_type", "notes"):
            if field in payload:
                val = str(payload[field] or "").strip()
                if field in ("outcome_correct", "final_vote") and val not in (
                    "",
                    "yes",
                    "no",
                    "unsure",
                ):
                    raise ValueError(f"invalid {field}: {val}")
                target[field] = val
        _write_rows_atomic(sheet_path, rows)
        return {"ok": True, "row": target, "done": _done_count(rows), "total": len(rows)}


def build_gold_from_sheet(sheet_path: Path, evidence_path: Path, gold_path: Path) -> dict[str, Any]:
    with _LOCK:
        rows = _read_rows(sheet_path)
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        built = build_gold(rows, evidence, "decision-labeling-sheet", date.today().isoformat())
        parse_probes(task("decision"), built)
        gold_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".gold-", suffix=".json", dir=str(gold_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(built, indent=1) + "\n")
            os.replace(tmp_name, gold_path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return {"total": len(built), **summarize(rows)}


def make_handler(
    sheet_path: Path,
    evidence_path: Path,
    gold_path: Path,
    *,
    only_unsure: bool = False,
    t2_map: dict[str, str] | None = None,
):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = render_page(
                _read_rows(sheet_path), only_unsure=only_unsure, t2_map=t2_map
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                if self.path == "/label":
                    result = update_row(sheet_path, json.loads(raw))
                elif self.path == "/build-gold":
                    result = build_gold_from_sheet(sheet_path, evidence_path, gold_path)
                else:
                    self.send_error(404)
                    return
            except (KeyError, ValueError, json.JSONDecodeError) as exc:
                err = json.dumps({"error": str(exc)}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            out = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    return Handler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sheet", type=Path, default=DEFAULT_SHEET)
    ap.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE)
    ap.add_argument("--gold", type=Path, default=DEFAULT_GOLD)
    ap.add_argument("--episodes", type=Path, default=DEFAULT_EPISODES)
    ap.add_argument("--only-unsure", action="store_true")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8792)
    args = ap.parse_args(argv)
    t2_map = _load_t2_map(_read_rows(args.sheet), args.episodes) if args.only_unsure else {}
    server = ThreadingHTTPServer(
        (args.host, args.port),
        make_handler(
            args.sheet,
            args.evidence,
            args.gold,
            only_unsure=args.only_unsure,
            t2_map=t2_map,
        ),
    )
    print(f"Serving decision labeling scorer on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
