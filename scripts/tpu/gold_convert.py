"""Turn worker output (--out DIR of <sid>.json) into asr-gold results/<cfg>/<sid>.json for tools/score.py.

    python gold_convert.py WORKER_OUT_DIR CFG_NAME   (gold root: ~/.cache/citypods/asr-gold)
The score window is each sample's meta rel_window; a word counts if its midpoint is inside it.
Also writes `timing` = word-start differences against a reference results dir (default tpu_v6e_aligned).
"""

import difflib
import json
import statistics
import sys
from pathlib import Path

ROOT = Path.home() / ".cache/citypods/asr-gold"
src, cfg = Path(sys.argv[1]), sys.argv[2]
ref_cfg = sys.argv[3] if len(sys.argv) > 3 else "tpu_v6e_aligned"
out = ROOT / "results" / cfg
out.mkdir(parents=True, exist_ok=True)
allad = []
for f in sorted(src.glob("*.json")):
    if f.name.startswith("_"):
        continue
    sid = f.stem
    rec = json.loads(f.read_text())
    r0, r1 = json.loads((ROOT / "samples" / sid / "meta.json").read_text())["rel_window"]
    words = [w for seg in rec["transcript"] if "words" in seg for w in seg["words"]]
    inwin = [w for w in words if r0 <= (w["s"] + w["e"]) / 2 < r1]
    timing = None
    refp = ROOT / "results" / ref_cfg / f"{sid}.json"
    if refp.exists():
        ref = json.loads(refp.read_text()).get("words") or []
        a = [w["w"].strip().lower() for w in ref]
        b = [w["w"].strip().lower() for w in inwin]
        sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
        d = []
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                d += [abs(inwin[j1 + k]["s"] - ref[i1 + k]["s"]) for k in range(i2 - i1)]
        if d:
            allad += d
            d.sort()
            timing = {
                "matched_words": len(d),
                "median_abs_start_diff_s": round(statistics.median(d), 3),
                "p90": round(d[int(0.9 * len(d))], 3),
            }
    m = rec["meta"]
    (out / f"{sid}.json").write_text(
        json.dumps(
            {
                "text": " ".join(w["w"] for w in inwin),
                "words": inwin,
                "seconds": round(m["wall_s"], 2),
                "audio_seconds": m["audio_s"],
                "align_coverage": 1.0,
                "timing": timing,
                "hotwords": None,
                "initial_prompt": None,
            }
        )
    )
if allad:
    allad.sort()
    print(
        "timing vs",
        ref_cfg,
        "n",
        len(allad),
        "median",
        round(statistics.median(allad), 3),
        "p90",
        round(allad[int(0.9 * len(allad))], 3),
        "p99",
        round(allad[int(0.99 * len(allad))], 3),
    )
