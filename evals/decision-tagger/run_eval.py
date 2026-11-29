"""Offline, resumable OpenRouter Decider evaluation runner (#2675 / #2705).

Calls ``perplexity/pplx-decider-v1.3:free`` and ``perplexity/pplx-decider-flash-v1.3:free``
directly against OpenRouter ``/api/alpha/decisions`` (38 ``noul`` questions per chapter) and
``/api/alpha/extractions`` (span recovery for selected tags). Never touches production dispatch
workers or Gemini Decision routes.

Usage:
    /usr/local/bin/citypods-env python3 evals/decision-tagger/run_eval.py --op decisions
    /usr/local/bin/citypods-env python3 evals/decision-tagger/run_eval.py --op extractions
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
INPUTS_PATH = HERE / "frozen_inputs.json"
CACHE_DIR = HERE / "cache"

DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"
EXTRACTIONS_URL = "https://openrouter.ai/api/alpha/extractions"

MODELS = {
    "v1.3": "perplexity/pplx-decider-v1.3:free",
    "flash-v1.3": "perplexity/pplx-decider-flash-v1.3:free",
}

TAG_RUBRIC = (
    "Decide whether the meeting segment supports the proposed topic tag. The tag is correct when "
    "the segment involves a specific project, contract, program or policy on the topic, even when "
    "it is approved routinely (for example on a consent agenda). It is not correct for a generic "
    "mention, a passing reference in a list or summary, a read-back of past items, or a "
    "general-purpose services contract not tied to a specific project or policy on the topic."
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects so the Authorization header stays on origin."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def _post_json(url: str, key: str, body: dict[str, Any]) -> tuple[int, dict[str, Any], float]:
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    }
    req = urllib.request.Request(url, json.dumps(body).encode(), headers)
    t0 = time.monotonic()
    try:
        with _OPENER.open(req, timeout=120) as resp:
            elapsed = time.monotonic() - t0
            return resp.status, json.loads(resp.read().decode()), elapsed
    except urllib.error.HTTPError as err:
        elapsed = time.monotonic() - t0
        raw = err.read()[:2000].decode(errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw_error": raw}
        return err.code, payload, elapsed
    except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
        elapsed = time.monotonic() - t0
        return 0, {"error": f"{type(err).__name__}: {err}"}, elapsed


def _call_with_retry(
    url: str, key: str, body: dict[str, Any], max_retries: int = 2
) -> tuple[int, dict[str, Any], float]:
    for attempt in range(max_retries + 1):
        status, payload, elapsed = _post_json(url, key, body)
        if status == 200:
            return status, payload, elapsed
        if status in (429, 500, 502, 503, 504) and attempt < max_retries:
            wait = 10.0 * (2**attempt)
            print(f"  HTTP {status}, retrying in {wait:.0f}s...")
            time.sleep(wait)
            continue
        return status, payload, elapsed
    return 0, {"error": "unreachable"}, 0.0


def _chapter_state(chapter: dict[str, Any]) -> str:
    return f"Chapter: {chapter['title']}\nTranscript:\n{chapter['text']}"


def run_decisions(
    inputs: dict[str, Any],
    model_aliases: list[str],
    key: str,
    pace: float,
    max_requests: int | None,
) -> tuple[int, int]:
    taxonomy = inputs["taxonomy"]
    questions = {
        tag["id"]: {
            "type": "noul",
            "instructions": f"{TAG_RUBRIC}\n\nProposed tag: {tag['label']}: {tag['description']}",
        }
        for tag in taxonomy
    }
    sent = 0
    for alias in model_aliases:
        model_id = MODELS[alias]
        out_dir = CACHE_DIR / alias / "decisions"
        for idx, ch in enumerate(inputs["chapters"]):
            cid = ch["chapter_id"]
            cache_path = out_dir / f"{cid}.json"
            if cache_path.exists():
                existing = json.loads(cache_path.read_text())
                if existing.get("status") == 200:
                    continue
            if max_requests is not None and sent >= max_requests:
                print(f"Reached --max-requests={max_requests}; stopping cleanly.")
                return 0, sent
            if sent > 0:
                time.sleep(pace)
            body = {"model": model_id, "state": _chapter_state(ch), "questions": questions}
            status, payload, elapsed = _call_with_retry(DECISIONS_URL, key, body)
            sent += 1
            record = {
                "model_alias": alias,
                "model_id": model_id,
                "chapter_id": cid,
                "status": status,
                "elapsed_s": round(elapsed, 3),
                "response": payload,
            }
            _write_atomic(cache_path, record)
            usage = payload.get("usage", {}) if isinstance(payload, dict) else {}
            print(
                f"[{alias}][decisions][{idx + 1}/{len(inputs['chapters'])}] "
                f"{cid}: HTTP {status} ({elapsed:.2f}s, "
                f"in={usage.get('input_tokens')}, out={usage.get('output_tokens')})"
            )
            if status == 429:
                print("Hit 429 rate limit; cached and stopping for resume.")
                return 2, sent
    return 0, sent


def _extraction_fingerprint(model_id: str, state: str, fields: dict[str, Any]) -> str:
    blob = json.dumps(
        {"model": model_id, "state": state, "fields": fields},
        sort_keys=True,
    ).encode()
    return hashlib.sha256(blob).hexdigest()


def run_extractions(
    inputs: dict[str, Any],
    model_aliases: list[str],
    key: str,
    pace: float,
    threshold: float,
    max_requests: int | None,
) -> tuple[int, int]:
    tax_by_id = {t["id"]: t for t in inputs["taxonomy"]}
    sent = 0
    for alias in model_aliases:
        model_id = MODELS[alias]
        dec_dir = CACHE_DIR / alias / "decisions"
        ext_dir = CACHE_DIR / alias / "extractions"
        for idx, ch in enumerate(inputs["chapters"]):
            cid = ch["chapter_id"]
            dec_path = dec_dir / f"{cid}.json"
            if not dec_path.exists():
                print(f"[{alias}][extractions] skipping {cid}: no decisions cache")
                continue
            dec = json.loads(dec_path.read_text())
            if dec.get("status") != 200:
                continue
            answers = dec["response"].get("answers", {})
            selected = sorted(
                tid
                for tid, ans in answers.items()
                if isinstance(ans, dict)
                and isinstance(ans.get("noul"), (int, float))
                and float(ans["noul"]) >= threshold
            )
            state = _chapter_state(ch)
            fields = {
                tid: {
                    "type": "text",
                    "instructions": (
                        f"Extract a verbatim quote from the transcript supporting the topic "
                        f"'{tax_by_id[tid]['label']}': {tax_by_id[tid]['description']}"
                    ),
                }
                for tid in selected
                if tid in tax_by_id
            }
            req_fp = _extraction_fingerprint(model_id, state, fields)
            cache_path = ext_dir / f"{cid}.json"
            if cache_path.exists():
                existing = json.loads(cache_path.read_text())
                cached_fp = existing.get("request_sha256")
                fp_ok = (
                    (cached_fp == req_fp)
                    if cached_fp
                    else (
                        existing.get("selected_tags") == selected
                        and existing.get("model_id") == model_id
                    )
                )
                if fp_ok and existing.get("status") in (200, "skipped_no_selected"):
                    continue
            if not selected:
                _write_atomic(
                    cache_path,
                    {
                        "model_alias": alias,
                        "model_id": model_id,
                        "chapter_id": cid,
                        "request_sha256": req_fp,
                        "status": "skipped_no_selected",
                        "selected_tags": [],
                        "response": {},
                    },
                )
                continue
            if max_requests is not None and sent >= max_requests:
                print(f"Reached --max-requests={max_requests}; stopping cleanly.")
                return 0, sent
            if sent > 0:
                time.sleep(pace)
            body = {"model": model_id, "state": state, "fields": fields}
            status, payload, elapsed = _call_with_retry(EXTRACTIONS_URL, key, body)
            sent += 1
            record = {
                "model_alias": alias,
                "model_id": model_id,
                "chapter_id": cid,
                "request_sha256": req_fp,
                "status": status,
                "elapsed_s": round(elapsed, 3),
                "selected_tags": selected,
                "response": payload,
            }
            _write_atomic(cache_path, record)
            print(
                f"[{alias}][extractions][{idx + 1}/{len(inputs['chapters'])}] "
                f"{cid}: HTTP {status} ({elapsed:.2f}s, tags={len(selected)})"
            )
            if status == 429:
                print("Hit 429 rate limit; cached and stopping for resume.")
                return 2, sent
    return 0, sent


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--op", choices=["decisions", "extractions", "all"], default="all")
    parser.add_argument(
        "--model",
        choices=list(MODELS.keys()) + ["all"],
        default="all",
    )
    parser.add_argument("--pace", type=float, default=3.2, help="Seconds between API calls")
    parser.add_argument("--threshold", type=float, default=0.5, help="Selection threshold")
    parser.add_argument("--max-requests", type=int, default=None)
    args = parser.parse_args()

    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        raise SystemExit("OPENROUTER_API_KEY is not set (run via /usr/local/bin/citypods-env).")

    inputs = json.loads(INPUTS_PATH.read_text())
    aliases = list(MODELS.keys()) if args.model == "all" else [args.model]
    remaining = args.max_requests

    if args.op in ("decisions", "all"):
        rc, sent = run_decisions(inputs, aliases, key, args.pace, remaining)
        if rc != 0:
            return rc
        if remaining is not None:
            remaining = max(0, remaining - sent)
    if args.op in ("extractions", "all"):
        rc, _ = run_extractions(inputs, aliases, key, args.pace, args.threshold, remaining)
        if rc != 0:
            return rc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
