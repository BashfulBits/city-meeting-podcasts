"""Concatenate gold clips into one ~2 h recording (real council speech) for throughput tests.

python make_long.py OUT.wav [--hours 2.0] DIR_OF_FLAC
"""

import argparse
import glob

import numpy as np
import soundfile as sf

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("dir")
ap.add_argument("--hours", type=float, default=2.0)
a = ap.parse_args()
parts, total = [], 0.0
for f in sorted(glob.glob(f"{a.dir}/*.flac")):
    x, sr = sf.read(f, dtype="float32")
    parts.append(x)
    total += len(x) / sr
    if total >= a.hours * 3600:
        break
sf.write(a.out, np.concatenate(parts), 16000, subtype="PCM_16")
print(f"{len(parts)} clips, {total / 3600:.2f} h -> {a.out}")
