#!/usr/bin/env python3
"""Serve the moments golden scoring page (review/68 section 8, maintainer 1-5 ratings).

Stdlib-only HTTP server. GET / renders one card per golden episode: stored
pull-quote moments (small episodes) with 1-5 rating buttons; large refused
episodes have no stored quotes yet, so the card says so honestly and will
show split output after a live run writes it into the same file shape.
POST /ratings (JSON {episode_uid, quote_index, score}) appends to
evals/moments-split/golden/ratings.json.

    python3 scripts/serve_moments_scorer.py --port 8791
    cloudflared tunnel --url http://localhost:8791   # temporary public link
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EPISODES = Path("evals/moments-split/golden/episodes.json")
RATINGS = Path("evals/moments-split/golden/ratings.json")

PAGE_HEAD = """<!doctype html>
<meta charset="utf-8"><title>Moments golden scoring</title>
<style>body{font-family:system-ui;margin:2rem;max-width:60rem}
.card{border:1px solid #999;border-radius:8px;padding:1rem;margin:1rem 0}
.q{margin:.5rem 0}button{margin-right:.25rem;padding:.2rem .6rem;cursor:pointer}
.done{opacity:.55}</style>
<h1>Moments golden set — rate each pull-quote 1 (bad) to 5 (great)</h1>
<p>No pass/fail line: your 1-5 scores are the human quality signal for the
split evaluation. Clicking a score saves it immediately.</p>
"""


def _cards(episodes: list[dict], ratings: list[dict] | None = None) -> str:
    rated = {(r["episode_uid"], r["quote_index"]) for r in (ratings or [])}

    def _n_quotes(ep: dict) -> int:
        return len((ep.get("unsplit") or {}).get("pull_quotes") or [])

    def _order(ep: dict) -> tuple[int, str]:
        uid = str(ep["episode_uid"])
        n = _n_quotes(ep)
        if n == 0:
            rank = 2
        elif all((uid, i) in rated for i in range(n)):
            rank = 1
        else:
            rank = 0
        return (rank, uid)

    episodes = sorted(episodes, key=_order)
    n_scorable = sum(1 for ep in episodes if _n_quotes(ep))
    n_quotes = sum(_n_quotes(ep) for ep in episodes)
    out = [
        PAGE_HEAD,
        f"<p><strong>{n_scorable} meetings with quotes ({n_quotes} quotes) "
        f"shown first; {len(episodes) - n_scorable} meetings with no stored "
        "quotes are at the bottom. Your saved scores stay saved.</p>",
    ]
    for ep in episodes:
        uid = html.escape(str(ep["episode_uid"]))
        out.append(f'<section class="card" id="{uid}">')
        out.append(f"<h2>{html.escape(str(ep.get('title') or uid))}</h2>")
        out.append(
            f"<p><code>{uid}</code> · {html.escape(str(ep.get('kind')))} · "
            f"chars/4≈{ep.get('chars4')} · segments={len(ep.get('segments') or [])}</p>"
        )
        unsplit = ep.get("unsplit") or {}
        quotes = unsplit.get("pull_quotes") or []
        if unsplit.get("pull_quotes") is None and ep.get("kind") == "large-refused":
            out.append(
                "<p>No stored moments for this episode (it was refused live). "
                "Its split quotes will appear here after the live split run.</p>"
            )
        elif not quotes:
            out.append("<p>No stored pull quotes for this episode.</p>")
        for index, quote in enumerate(quotes):
            text = html.escape(str(quote.get("quote") or quote.get("text") or ""))[:600]
            buttons = "".join(
                f"<button onclick=\"rate('{uid}',{index},{score},this)\">{score}</button>"
                for score in range(1, 6)
            )
            mark = " ✓ saved" if (str(ep["episode_uid"]), index) in rated else ""
            out.append(f'<div class="q">{text}<br>{buttons}{mark}</div>')
        out.append("</section>")
    out.append(
        "<script>async function rate(uid,i,s,btn){"
        "await fetch('/ratings',{method:'POST',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({episode_uid:uid,quote_index:i,score:s})});"
        "btn.parentElement.classList.add('done');btn.textContent='saved '+s;}</script>"
    )
    return "\n".join(out)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: object) -> None:  # keep output clean
        sys.stderr.write("scorer: " + (fmt % args) + "\n")

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        if self.path != "/":
            self.send_response(404)
            self.end_headers()
            return
        episodes = json.loads(EPISODES.read_text(encoding="utf-8"))
        ratings = json.loads(RATINGS.read_text(encoding="utf-8")) if RATINGS.exists() else []
        body = _cards(episodes, ratings).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        if self.path != "/ratings":
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            row = json.loads(self.rfile.read(length))
            score = int(row["score"])
            if not 1 <= score <= 5:
                raise ValueError("score out of range")
            entry = {
                "episode_uid": str(row["episode_uid"]),
                "quote_index": int(row["quote_index"]),
                "score": score,
                "at": datetime.now(UTC).isoformat(),
            }
        except (ValueError, KeyError, TypeError) as exc:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(str(exc).encode())
            return
        rows = json.loads(RATINGS.read_text(encoding="utf-8")) if RATINGS.exists() else []
        rows.append(entry)
        RATINGS.write_text(json.dumps(rows, indent=1), encoding="utf-8")
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8791)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"scorer listening on http://{args.host}:{args.port}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
