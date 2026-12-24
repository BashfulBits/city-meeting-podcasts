"""Agreement of TPU-path diarization variants with sherpa-onnx drafts over the gold clips.
python eval_diar_variants.py CLIPS_DIR DRAFT_DIR"""

import glob
import json
import os
import sys
import time

import diar_tpu as d
import numpy as np
import soundfile as sf
from scipy.optimize import linear_sum_assignment

clips, drafts = sys.argv[1], sys.argv[2]
RES = 0.02


def stats(ref, hyp):
    dur = max([t["end"] for t in ref] + [t["end"] for t in hyp]) + 1
    n = int(dur / RES)

    def grid(segs):
        ks = sorted({s["cluster"] for s in segs})
        idx = {k: i for i, k in enumerate(ks)}
        G = np.zeros((n, max(len(ks), 1)), bool)
        for s in segs:
            G[int(s["start"] / RES) : int(s["end"] / RES), idx[s["cluster"]]] = True
        return G, len(ks)

    A, nr = grid(ref)
    B, nh = grid(hyp)
    M = np.array(
        [[(A[:, i] & B[:, j]).sum() for j in range(B.shape[1])] for i in range(A.shape[1])]
    )
    ri, ci = linear_sum_assignment(-M)
    mp = dict(zip(ri, ci))
    sh = (A.sum(1) == 1) & (B.sum(1) == 1)
    aa, bb = A.argmax(1), B.argmax(1)
    ok = sum(1 for t in np.flatnonzero(sh) if mp.get(aa[t]) == bb[t]) / max(sh.sum(), 1)
    return (
        nr,
        nh,
        len(ref),
        len(hyp),
        (A.any(1) & B.any(1)).sum() / max((A.any(1) | B.any(1)).sum(), 1),
        ok,
    )


VARIANTS = json.loads(os.environ.get("VARIANTS", "{}")) or {
    "baseline": {},
    "excl_overlap": {"exclude_overlap": True},
    "no_span_ext": {"span_ext": False},
    "excl+no_ext": {"exclude_overlap": True, "span_ext": False},
    "min_embed_1.0": {"min_embed_s": 1.0},
    "min_embed_0.25": {"min_embed_s": 0.25},
}
files = sorted(glob.glob(f"{clips}/*.flac"))
audio = {os.path.basename(f)[:-5]: sf.read(f, dtype="float32")[0] for f in files}
refs = {k: json.load(open(f"{drafts}/{k}.json"))["prod"] for k in audio}
for name, kw in VARIANTS.items():
    D = d.TpuDiarizer("models/seg.onnx", "models/titanet.onnx", host_gather=True, **kw)
    D.warmup(600)
    rows = []
    t0 = time.perf_counter()
    for k, a in audio.items():
        dev, n = D.upload(a)
        turns = D.diarize(dev, n, turn_embeddings=False)
        rows.append(
            stats(
                refs[k],
                [{"start": t["start"], "end": t["end"], "cluster": t["cluster"]} for t in turns],
            )
        )
    print(
        f"{name:16s} {kw} | same spk {sum(r[0] == r[1] for r in rows)}/109 within1 {sum(abs(r[0] - r[1]) <= 1 for r in rows)} "
        f"| same turns {sum(r[2] == r[3] for r in rows)} | IoU {np.mean([r[4] for r in rows]):.4f} | label {np.mean([r[5] for r in rows]):.4f} min {min(r[5] for r in rows):.2f} | {time.perf_counter() - t0:.0f}s",
        flush=True,
    )
