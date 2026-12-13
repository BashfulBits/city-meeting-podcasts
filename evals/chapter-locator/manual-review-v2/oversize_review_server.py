#!/usr/bin/env python3
"""Local review server for hand-scoring the over-cap split run (review/65 section 15).

Serves one page that walks every anchor of the ``run_oversize_split.py`` results with audio, the
transcript around the predicted start, and the agenda evidence for the claimed item. Verdicts are
written to ``verdicts.json`` in the results directory, so they survive a reload and can be scored
afterwards.

Read-only against the archive: it reads the durable records and the cached transcripts and never
writes outside the results directory and the audio cache. The meeting audio is copied once into
the audio cache and served from there. Playback uses short clips cut from that copy, not the whole
600 MB file: the public CDN ignores ``Range``, and a media element that streams a large file through
a quick tunnel still stalls after about one second, but a 1-15 MB clip plays to the end.

    python evals/chapter-locator/manual-review-v2/oversize_review_server.py \
        --results evals/chapter-locator/results/2026-12-12-oversize-split \
        --state-dir /tmp/citypods-state --cache-dir /tmp/recount-cache --port 8787
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import threading
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from citypods.chapter_locator import build_locator_units

HERE = Path(__file__).resolve().parent
TOLERANCE_S = 60.0
CHUNK = 1 << 18
# The archive host answers 403 without a user agent, so the copy asks as this tool.
USER_AGENT = "citypods-review/1"
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
# A clip starts this long before the anchor, so the listener hears the transition into the item.
LEAD_IN_S = 20.0


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def clock(seconds: float) -> str:
    total = int(round(seconds))
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def find_record(state_dir: Path, uid: str) -> dict[str, Any]:
    """The same episode can sit in more than one source; prefer a verified audio object."""
    found: list[dict[str, Any]] = []
    for path in sorted(state_dir.glob("sources/*/episodes.json")):
        try:
            data = read_json(path)
        except (OSError, ValueError):
            continue
        record = (data.get("episodes") or {}).get(uid)
        if isinstance(record, dict):
            found.append(record)
    if not found:
        return {}
    with_audio = [r for r in found if (r.get("audio") or {}).get("url")]
    verified = [r for r in with_audio if (r.get("audio") or {}).get("verification")]
    return (verified or with_audio or found)[0]


def words_file(cache_dir: Path, uid: str) -> Path | None:
    for pattern in (f"*__{uid}-*.words.json", f"*__{uid}*.words.json"):
        for path in sorted(cache_dir.glob(pattern)):
            return path
    return None


def nearest_chapter(chapters: list[dict[str, Any]], start: float) -> tuple[float, str]:
    if not chapters:
        return float("inf"), ""
    best = min(chapters, key=lambda chapter: abs(chapter["start"] - start))
    return abs(best["start"] - start), f"{clock(best['start'])} {best['title']}"


def unit_index(units: list[Any], unit_id: str) -> int | None:
    """List position of a unit id.

    Ids are one-based: ``u00001`` is the first unit, so ``u10050`` sits at position 10049. Reading
    the suffix as a position showed the unit *after* the anchor, whose text starts some seconds
    later than the marker clock on the card.
    """
    if not (unit_id.startswith("u") and unit_id[1:].isdigit()):
        return None
    position = int(unit_id[1:]) - 1
    if 0 <= position < len(units) and units[position].id == unit_id:
        return position
    return None


class AudioCache:
    """One local copy per meeting, with byte ranges, so the browser can seek."""

    def __init__(self, cache_dir: Path) -> None:
        self.dir = cache_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.status: dict[str, dict[str, Any]] = {}

    def path(self, uid: str) -> Path:
        return self.dir / f"{uid}.m4a"

    def prepare(self, uid: str, url: str | None) -> None:
        if not url:
            self.status[uid] = {"state": "none"}
            return
        target = self.path(uid)
        if target.exists() and target.stat().st_size > 0:
            self.status[uid] = {"state": "ready", "bytes": target.stat().st_size}
            return
        self.status[uid] = {"state": "pending", "bytes": 0, "total": None}
        threading.Thread(target=self._download, args=(uid, url), daemon=True).start()

    def _download(self, uid: str, url: str) -> None:
        target = self.path(uid)
        part = target.with_suffix(".part")
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                total = int(response.headers.get("Content-Length") or 0) or None
                seen = 0
                with part.open("wb") as handle:
                    while True:
                        block = response.read(CHUNK)
                        if not block:
                            break
                        handle.write(block)
                        seen += len(block)
                        self.status[uid] = {"state": "downloading", "bytes": seen, "total": total}
            part.replace(target)
            self.status[uid] = {"state": "ready", "bytes": target.stat().st_size}
        except Exception as error:  # noqa: BLE001 -- report the failure on the page
            part.unlink(missing_ok=True)
            self.status[uid] = {"state": "error", "error": str(error)}
        print(f"audio {uid}: {self.status[uid]['state']}", flush=True)


class ClipCache:
    """Cut short, small files from the local copy; a 600 MB stream stalls on a slow link."""

    # Speech at 40 kbit/s mono is clear and needs about 5 KB/s, so a clip also plays on a weak
    # cellular link where the 320 kbit/s original stalls after the first second.
    BITRATE = "40k"
    VERSION = "v2"

    def __init__(self, audio: AudioCache, out_dir: Path) -> None:
        self.audio = audio
        self.dir = out_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()

    def get(self, uid: str, start: float, length: float) -> Path | None:
        source = self.audio.path(uid)
        if self.audio.status.get(uid, {}).get("state") != "ready" or not source.exists():
            return None
        start = max(0.0, float(start))
        length = min(max(1.0, float(length)), 3600.0)
        target = self.dir / f"{self.VERSION}-{uid}-{int(start)}-{int(length)}.m4a"
        if target.exists() and target.stat().st_size > 0:
            return target
        with self.lock:
            if target.exists() and target.stat().st_size > 0:
                return target
            part = target.with_suffix(".part.m4a")
            command = [
                FFMPEG,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{start:.1f}",
                "-i",
                str(source),
                "-t",
                f"{length:.1f}",
                "-vn",
                "-ac",
                "1",
                "-c:a",
                "aac",
                "-b:a",
                self.BITRATE,
                "-movflags",
                "+faststart",
                "-avoid_negative_ts",
                "make_zero",
                str(part),
            ]
            try:
                result = subprocess.run(command, capture_output=True, timeout=300)
            except (OSError, subprocess.SubprocessError) as error:  # noqa: BLE001
                print(f"clip {target.name}: {error}", flush=True)
                part.unlink(missing_ok=True)
                return None
            if result.returncode != 0 or not part.exists() or part.stat().st_size == 0:
                print(
                    f"clip {target.name}: ffmpeg {result.returncode} "
                    f"{result.stderr.decode(errors='replace')[:200]}",
                    flush=True,
                )
                part.unlink(missing_ok=True)
                return None
            part.replace(target)
        return target


def build_payload(results: Path, state_dir: Path, cache_dir: Path) -> dict[str, Any]:
    run = read_json(results / "run.json")
    verdicts = {}
    verdict_path = results / "verdicts.json"
    if verdict_path.exists():
        verdicts = read_json(verdict_path)
    meetings = []
    for entry in run["meetings"]:
        uid = entry["uid"]
        meta = read_json(results / uid / "meeting.json")
        record = find_record(state_dir, uid)
        items = {
            int(item["index"]): item
            for item in ((record.get("generated_agenda_candidates") or {}).get("items") or [])
            if isinstance(item, dict) and isinstance(item.get("index"), int)
        }
        chapters = meta.get("provider_chapters") or []
        units: list[Any] = []
        path = words_file(cache_dir, uid)
        if path is not None:
            units, _source = build_locator_units(words_data=path.read_bytes(), vtt_data=None)
        audio = record.get("audio") or {}
        arms: dict[str, list[dict[str, Any]]] = {}
        for arm, rel in (("split", "split/merged.json"), ("single", "single/anchors.json")):
            anchor_path = results / uid / rel
            if not anchor_path.exists():
                continue
            rows = []
            for anchor in read_json(anchor_path)["anchors"]:
                item = items.get(int(anchor["agenda_item_index"]), {})
                distance, chapter = nearest_chapter(chapters, anchor["start_seconds"])
                index = unit_index(units, str(anchor.get("unit_id") or ""))
                before = after = ""
                text = anchor.get("transition_quote") or ""
                before_start = text_start = text_end = after_start = None
                if index is not None and index < len(units):
                    text = units[index].text
                    text_start, text_end = units[index].start, units[index].end
                    if index > 0:
                        before = units[index - 1].text
                        before_start = units[index - 1].start
                    if index + 1 < len(units):
                        after = units[index + 1].text
                        after_start = units[index + 1].start
                rows.append(
                    {
                        "key": f"{uid}:{arm}:{anchor['agenda_item_index']}:{anchor['unit_id']}",
                        "item": anchor["agenda_item_index"],
                        "unit_id": anchor.get("unit_id"),
                        "title": item.get("title") or anchor.get("title") or "?",
                        "ref": item.get("display_ref"),
                        "kind": item.get("kind"),
                        "start": anchor["start_seconds"],
                        "clock": clock(anchor["start_seconds"]),
                        "chapter": chapter,
                        "distance": None if distance == float("inf") else round(distance, 1),
                        "quote": anchor.get("transition_quote") or "",
                        "before": before,
                        "before_start": before_start,
                        "text": text,
                        "text_start": text_start,
                        "text_end": text_end,
                        "after": after,
                        "after_start": after_start,
                        "evidence": (item.get("evidence_text") or "")[:1200],
                        "cues": list(item.get("locator_cues") or [])[:6],
                        "confidence": anchor.get("confidence"),
                    }
                )
            arms[arm] = rows
        meetings.append(
            {
                "uid": uid,
                "title": meta["title"],
                "hours": round(float(meta["served_duration_seconds"]) / 3600, 1),
                "tokens": meta["input_estimate_tokens"],
                "items": meta["agenda_item_count"],
                "chapters": chapters,
                "audio_url": audio.get("url"),
                "arms": arms,
            }
        )
    return {"meetings": meetings, "verdicts": verdicts, "tolerance": TOLERANCE_S}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, default=Path("/tmp/citypods-state"))
    parser.add_argument("--cache-dir", type=Path, default=Path("/tmp/recount-cache"))
    parser.add_argument("--audio-cache", type=Path, default=Path("/tmp/review-audio"))
    parser.add_argument("--clip-cache", type=Path, default=Path("/tmp/review-clips"))
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    page = (HERE / "oversize_review_app.html").read_bytes()
    payload = build_payload(args.results, args.state_dir, args.cache_dir)
    verdict_path = args.results / "verdicts.json"
    audio = AudioCache(args.audio_cache)
    clips = ClipCache(audio, args.clip_cache)
    for meeting in payload["meetings"]:
        audio.prepare(meeting["uid"], meeting["audio_url"])

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep-alive lets a player fetch several ranges in a row

        def log_message(self, fmt: str, *params: Any) -> None:  # quieter console
            print(f"{self.address_string()} {fmt % params}", flush=True)

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _unavailable(self, uid: str) -> None:
            info = audio.status.get(uid) or {"state": "none"}
            body = json.dumps(info).encode()
            self.send_response(HTTPStatus.SERVICE_UNAVAILABLE)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Retry-After", "5")
            self.end_headers()
            self.wfile.write(body)

        def _serve_audio(self, uid: str) -> None:
            path = audio.path(uid)
            if audio.status.get(uid, {}).get("state") != "ready" or not path.exists():
                self._unavailable(uid)
                return
            self._serve_file(path)

        def _serve_clip(self, path_parts: str) -> None:
            parsed = urlparse(path_parts)
            uid = parsed.path.rsplit("/", 1)[-1]
            query = parse_qs(parsed.query)
            try:
                start = float((query.get("start") or ["0"])[0])
                length = float((query.get("length") or ["180"])[0])
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, b"bad clip range", "text/plain; charset=utf-8")
                return
            clip = clips.get(uid, start, length)
            if clip is None:
                self._unavailable(uid)
                return
            self._serve_file(clip)

        def _serve_file(self, path: Path) -> None:
            size = path.stat().st_size
            start, end, status = 0, size - 1, HTTPStatus.OK
            header = self.headers.get("Range") or ""
            if header.startswith("bytes="):
                spec = header[6:].split(",")[0].strip()
                first, _, last = spec.partition("-")
                try:
                    if first:
                        start = int(first)
                        if last:
                            end = min(int(last), size - 1)
                    elif last:
                        start = max(0, size - int(last))
                    else:
                        raise ValueError(spec)
                except ValueError:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if start >= size or start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = HTTPStatus.PARTIAL_CONTENT
            length = end - start + 1
            self.send_response(status)
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "max-age=3600")
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                with path.open("rb") as handle:
                    handle.seek(start)
                    left = length
                    while left > 0:
                        block = handle.read(min(CHUNK, left))
                        if not block:
                            break
                        self.wfile.write(block)
                        left -= len(block)
            except (BrokenPipeError, ConnectionResetError):  # browser aborted the seek
                pass

        def do_GET(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler API
            if self.path in {"/", "/index.html"}:
                self._send(HTTPStatus.OK, page, "text/html; charset=utf-8")
            elif self.path == "/api/data":
                self._send(
                    HTTPStatus.OK,
                    json.dumps(payload, ensure_ascii=False).encode(),
                    "application/json",
                )
            elif self.path == "/api/audio-status":
                self._send(
                    HTTPStatus.OK,
                    json.dumps(audio.status, ensure_ascii=False).encode(),
                    "application/json",
                )
            elif self.path.startswith("/api/audio/"):
                self._serve_audio(self.path.rsplit("/", 1)[-1].split("?", 1)[0])
            elif self.path.startswith("/api/clip/"):
                self._serve_clip(self.path)
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain; charset=utf-8")

        def do_HEAD(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler API
            if self.path.startswith("/api/audio/"):
                self._serve_audio(self.path.rsplit("/", 1)[-1].split("?", 1)[0])
            elif self.path.startswith("/api/clip/"):
                self._serve_clip(self.path)
            else:
                self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def do_POST(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler API
            if self.path != "/api/verdict":
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain; charset=utf-8")
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._send(HTTPStatus.BAD_REQUEST, b"bad json", "text/plain; charset=utf-8")
                return
            key = str(body.get("key") or "")
            verdict = body.get("verdict")
            if not key or verdict not in {"true", "false", "unsure", None}:
                self._send(HTTPStatus.BAD_REQUEST, b"bad verdict", "text/plain; charset=utf-8")
                return
            current = read_json(verdict_path) if verdict_path.exists() else {}
            if verdict is None:
                current.pop(key, None)
            else:
                current[key] = verdict
            write_json(verdict_path, current)
            self._send(HTTPStatus.OK, json.dumps({"ok": True}).encode(), "application/json")

    server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    total = sum(len(anchors) for m in payload["meetings"] for anchors in m["arms"].values())
    print(f"serving {args.port}: {total} anchors", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
