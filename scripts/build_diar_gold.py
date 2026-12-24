"""Stage A of the diarization gold set: draft turns for every candidate clip, with candidate stats.

    python scripts/build_diar_gold.py draft [--workers 4]   # -> ~/.cache/citypods/diar-gold/draft/
    python scripts/build_diar_gold.py select                # picks the labeling set

Candidates are the ASR gold context clips (~/.cache/citypods/asr-gold/samples/<sid>/context.wav).
Two drafts per clip with the production engine (sherpa-onnx, same recipe as citypods/diarize.py):
  prod  threshold 1.05  (what production ships)
  lo    threshold 0.60  (deliberately over-split: a labeler MERGES clusters, which exposes
                         merged-speaker errors instead of letting a draft anchor the label)
Everything stays under ~/.cache (private); nothing is written to the repository.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
from pathlib import Path

ASR = Path.home() / ".cache/citypods/asr-gold/samples"
OUT = Path.home() / ".cache/citypods/diar-gold"
MODELS = Path.home() / ".cache/citypods-diarize"


def _draft(sid: str, variants=(("prod", 1.05),)) -> dict:
    import sherpa_onnx
    import soundfile as sf

    audio, sr = sf.read(ASR / sid / "context.wav", dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(1)
    res = {"sid": sid, "duration": len(audio) / sr}
    for name, thr in variants:
        cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
            segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                    model=str(MODELS / "sherpa-onnx-pyannote-segmentation-3-0/model.onnx"),
                    window_shift_ratio=0.3,
                ),
                num_threads=1,
            ),
            embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(MODELS / "nemo-titanet-small.onnx"), num_threads=1
            ),
            clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=thr),
        )
        segs = sherpa_onnx.OfflineSpeakerDiarization(cfg).process(audio).sort_by_start_time()
        res[name] = [
            {"start": round(s.start, 3), "end": round(s.end, 3), "cluster": f"S{s.speaker}"}
            for s in segs
        ]
    return res


def _run(job) -> str:
    sid, variants = job
    p = OUT / "draft" / f"{sid}.json"
    have = json.loads(p.read_text()) if p.exists() else {}
    need = tuple(v for v in variants if v[0] not in have)
    if need:
        have.update(_draft(sid, need))
        p.write_text(json.dumps(have))
    return sid


VARIANTS = (
    ("prod", 1.05),
)  # the over-split "lo" variant is added for selected clips only (see bundle)


def draft(workers: int, sids=None) -> None:
    (OUT / "draft").mkdir(parents=True, exist_ok=True)
    sids = sids or sorted(p.parent.name for p in ASR.glob("*/context.wav"))
    with mp.get_context("spawn").Pool(workers) as pool:
        for i, sid in enumerate(pool.imap_unordered(_run, [(x, VARIANTS) for x in sids]), 1):
            print(i, len(sids), sid, flush=True)


def kind(body: str) -> str:
    b = (body or "").lower()
    if "plan" in b or "zoning" in b or "platting" in b:
        return "planning"
    if "council" in b:
        return "council"
    return "other"


def stats(sid: str) -> dict:
    d = json.loads((OUT / "draft" / f"{sid}.json").read_text())
    meta = json.loads((ASR / sid / "meta.json").read_text())
    prod, lo = d["prod"], d.get("lo", d["prod"])
    n_prod, n_lo = len({t["cluster"] for t in prod}), len({t["cluster"] for t in lo})
    ov = sum(
        max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))
        for i, a in enumerate(prod)
        for b in prod[i + 1 : i + 6]
        if a["cluster"] != b["cluster"]
    )
    speech = sum(t["end"] - t["start"] for t in prod)
    return {
        "sid": sid,
        "kind": kind(meta["body"]),
        "body": meta["body"],
        "city": meta["city_slug"],
        "title": meta["title"],
        "duration": d["duration"],
        "speakers_prod": n_prod,
        "speakers_lo": n_lo,
        "turns": len(prod),
        "overlap_s": round(ov, 1),
        "speech_s": round(speech, 1),
        "turn_rate_per_min": round(len(prod) / (d["duration"] / 60), 1),
        # clusters that only appear after lowering the threshold: where merge errors would hide
        "split_gap": n_lo - n_prod,
    }


def select(n_planning=12, n_council=12, n_simple=8) -> None:
    rows = [stats(p.stem) for p in sorted((OUT / "draft").glob("*.json"))]

    def hard(r):  # many voices, many changes
        return (r["speakers_prod"], r["split_gap"], r["turns"])

    pick, used_ep = [], set()

    def take(pool, n, tag):
        for r in sorted(pool, key=hard, reverse=True):
            ep = json.loads((ASR / r["sid"] / "meta.json").read_text())["episode_uid"]
            if ep in used_ep or r["city"] in {
                x["city"]
                for x in pick
                if x["tag"] == tag and sum(1 for y in pick if y["city"] == r["city"]) >= 2
            }:
                continue
            used_ep.add(ep)
            pick.append({**r, "tag": tag})
            if sum(1 for x in pick if x["tag"] == tag) >= n:
                break

    take([r for r in rows if r["kind"] == "planning"], n_planning, "planning")
    take([r for r in rows if r["kind"] == "council"], n_council, "council")
    # simple: few voices, clean turns (committees/boards), for the easy end of the range
    simple = [
        r
        for r in rows
        if r["kind"] == "other" and 1 <= r["speakers_prod"] <= 3 and r["duration"] > 200
    ]
    take(sorted(simple, key=lambda r: (-r["turns"],)), n_simple, "simple")
    for r in pick:
        r.update(json.loads((ASR / r["sid"] / "meta.json").read_text()) and {})
    (OUT / "selection.json").write_text(json.dumps(pick, indent=1))
    print(
        len(pick),
        "selected;",
        {t: sum(1 for x in pick if x["tag"] == t) for t in ("planning", "council", "simple")},
    )


def bundle() -> None:
    """Stage B: playable clips + tasks.json for the labeling page (reads selection.json)."""
    import subprocess

    global VARIANTS
    sel = json.loads((OUT / "selection.json").read_text())
    VARIANTS = (("prod", 1.05), ("lo", 0.60))
    draft(4, [r["sid"] for r in sel])
    (OUT / "clips").mkdir(exist_ok=True)
    (OUT / "labels").mkdir(exist_ok=True)
    tasks = []
    for r in sel:
        sid = r["sid"]
        mp3 = OUT / "clips" / f"{sid}.mp3"
        if not mp3.exists():
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    str(ASR / sid / "context.wav"),
                    "-ac",
                    "1",
                    "-b:a",
                    "64k",
                    str(mp3),
                ],
                check=True,
            )
        d = json.loads((OUT / "draft" / f"{sid}.json").read_text())
        tasks.append(
            {
                k: r[k]
                for k in (
                    "sid",
                    "tag",
                    "body",
                    "city",
                    "title",
                    "duration",
                    "speakers_prod",
                    "speakers_lo",
                    "turns",
                    "overlap_s",
                )
            }
            | {"draft": d["lo"], "draft_prod": d["prod"]}
        )
    (OUT / "tasks.json").write_text(json.dumps(tasks))
    print(len(tasks), "tasks ->", OUT / "tasks.json")


def export() -> None:
    """Finished labels -> citypods.speaker_benchmark gold format ({"cases":[{id,turns}]})."""
    cases = []
    for p in sorted((OUT / "labels").glob("*.json")):
        d = json.loads(p.read_text())
        if d.get("status") == "done":
            cases.append(
                {
                    "id": d["sid"],
                    "turns": [
                        {
                            "start": t["start"],
                            "end": t["end"],
                            "cluster": t["speaker"],
                            "overlap": bool(t.get("overlap")),
                        }
                        for t in d["turns"]
                    ],
                }
            )
    (OUT / "gold_diarization.json").write_text(json.dumps({"cases": cases}, indent=1))
    print(len(cases), "finished cases ->", OUT / "gold_diarization.json")


def _clip_turns(path: Path, start: float, win_s: float) -> list[dict]:
    """Turns of a whole-meeting diarization that fall in one window, rebased to window time."""
    return [
        {
            "start": round(max(t["start"] - start, 0), 3),
            "end": round(min(t["end"] - start, win_s), 3),
            "cluster": f"S{t['cluster']}",
        }
        for t in json.loads(Path(path).read_text())["turns"]
        if t["end"] > start and t["start"] < start + win_s
    ]


def long_batch(full_dir: str, n_windows: int = 30, win_s: float = 480.0) -> None:
    """Batch 2: 8-minute windows from FULL hearings (whole-meeting TPU diarization, two thresholds).

    full_dir/th1.05 and full_dir/th0.60 hold <episode_uid>.json written by
    scripts/tpu/worker.py --diar-only.
    Windows are chosen for speaker-change density and distinct speakers (staff + public voices).
    The over-split draft (th0.60) is clipped to the window and rebased so the labeler merges.
    """
    import subprocess

    eps = json.loads(
        Path("/tmp/opencode/dev/episodes.json").read_text()
    )  # uid -> (kind, city, title, url, dur)
    root = Path(full_dir)
    cands = []
    for uid, (kind, city, title, url, dur) in eps.items():
        p1, p0 = root / "th1.05" / f"{uid}.json", root / "th0.60" / f"{uid}.json"
        if not (p1.exists() and p0.exists()):
            continue
        prod = json.loads(p1.read_text())["turns"]
        for w0 in range(0, int(max(dur - win_s, 1)), 60):
            ts = [t for t in prod if t["end"] > w0 and t["start"] < w0 + win_s]
            labs = [t["cluster"] for t in sorted(ts, key=lambda t: t["start"])]
            changes = sum(1 for a, b in zip(labs, labs[1:], strict=False) if a != b)
            speakers = len(set(labs))
            overlap = sum(1 for t in ts if t.get("overlap"))
            cands.append(
                {
                    "uid": uid,
                    "kind": kind,
                    "city": city,
                    "title": title,
                    "url": url,
                    "start": w0,
                    "speakers": speakers,
                    "changes": changes,
                    "overlap": overlap,
                    "score": min(speakers, 10) * changes + overlap,
                }
            )
    picked, used = [], {}
    quota = {"planning": n_windows * 4 // 10, "council": n_windows - n_windows * 4 // 10}
    for r in sorted(cands, key=lambda r: -r["score"]):
        if len([x for x in picked if x["kind"] == r["kind"]]) >= quota[r["kind"]]:
            continue
        taken = used.setdefault(r["uid"], [])
        if len(taken) >= 2 or any(abs(r["start"] - s) < win_s for s in taken) or r["speakers"] < 3:
            continue
        taken.append(r["start"])
        picked.append(r)
    (OUT / "clips").mkdir(exist_ok=True)
    tasks = json.loads((OUT / "tasks.json").read_text())
    have = {t["sid"] for t in tasks}
    for r in picked:
        sid = hashlib_sid(r["uid"], r["start"])
        if sid in have:
            continue
        mp3 = OUT / "clips" / f"{sid}.mp3"
        if not mp3.exists():
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-loglevel",
                    "error",
                    "-ss",
                    str(r["start"]),
                    "-t",
                    str(win_s),
                    "-i",
                    r["url"],
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-b:a",
                    "64k",
                    str(mp3),
                ],
                check=True,
            )

        lo = _clip_turns(root / "th0.60" / f"{r['uid']}.json", r["start"], win_s)
        pr = _clip_turns(root / "th1.05" / f"{r['uid']}.json", r["start"], win_s)
        tasks.append(
            {
                "sid": sid,
                "tag": f"{r['kind']}-long",
                "body": r["title"],
                "city": r["city"],
                "title": f"{r['title']} (window at {r['start'] // 60} min)",
                "duration": win_s,
                "speakers_prod": len({t["cluster"] for t in pr}),
                "speakers_lo": len({t["cluster"] for t in lo}),
                "turns": len(pr),
                "overlap_s": r["overlap"],
                "draft": lo,
                "draft_prod": pr,
            }
        )
    (OUT / "tasks.json").write_text(json.dumps(tasks))
    print(
        len(picked),
        "windows added;",
        len(tasks),
        "tasks total;",
        {k: sum(1 for x in picked if x["kind"] == k) for k in ("planning", "council")},
    )


def hashlib_sid(uid: str, start: int) -> str:
    import hashlib

    return hashlib.sha1(f"{uid}:{start}".encode()).hexdigest()[:12]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["draft", "select", "bundle", "export", "long"])
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--full-dir", default="/tmp/opencode/v5/full")
    a = ap.parse_args()
    {
        "draft": lambda: draft(a.workers),
        "select": select,
        "bundle": bundle,
        "export": export,
        "long": lambda: long_batch(a.full_dir),
    }[a.cmd]()
