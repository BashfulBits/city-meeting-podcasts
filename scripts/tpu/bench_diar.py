"""Diarization-only profile on the accelerator: device time vs host time per stage.  python bench_diar.py FLAC..."""

import os
import sys
import time

import diar_tpu as d
import jax
import jax.numpy as jnp
import soundfile as sf

D = d.TpuDiarizer(
    "models/seg.onnx",
    "models/titanet.onnx",
    host_gather=os.environ.get("HOST_GATHER") == "1",
    prep_threads=int(os.environ.get("PREP_THREADS", "8")),
)
t = time.perf_counter()
D.warmup(600)
print(f"warmup {time.perf_counter() - t:.1f}s", flush=True)
for f in sys.argv[1:]:
    a, _ = sf.read(f, dtype="float32")
    dev, n = D.upload(a)
    dev.block_until_ready()
    D.diarize(dev, n)  # second pass = steady state
    t = time.perf_counter()
    D.diarize(dev, n)
    wall = time.perf_counter() - t
    print(
        f"{f.split('/')[-1]} audio={len(a) / 16000:.0f}s wall={wall:.2f}s x{len(a) / 16000 / wall:.0f}",
        {k: round(v, 3) for k, v in D.stats.items()},
        flush=True,
    )
# device-only microbenchmarks, same shapes, no host work in the timed region
dev = jnp.zeros(d.SR * 600 + d.WIN, jnp.float32)


def timeit(fn, n=5):
    fn()
    jax.block_until_ready(fn())
    t = time.perf_counter()
    for _ in range(n):
        r = fn()
    jax.block_until_ready(r)
    return (time.perf_counter() - t) / n


st = jnp.zeros(32, jnp.int32)
print("gather_windows B=32      %.4fs" % timeit(lambda: d.gather_windows(dev, st, 32)))
x = d.gather_windows(dev, st, 32)
print("segmentation B=32        %.4fs" % timeit(lambda: D.seg(x=x)[0]))
for S, B in ((160000, 32), (80000, 64), (32000, 128)):
    sp = jnp.zeros((B, D.K, 2), jnp.int32).at[:, 0, 1].set(S)
    w, nn = d.gather_spans(dev, sp, S, D.K)
    print(f"gather_spans S={S} B={B}  %.4fs" % timeit(lambda: d.gather_spans(dev, sp, S, D.K)))
    f, nf = d.fbank_norm(w, nn, d._MEL, d._HANN, S)
    print(
        f"fbank S={S} B={B}         %.4fs" % timeit(lambda: d.fbank_norm(w, nn, d._MEL, d._HANN, S))
    )
    print(f"titanet S={S} B={B}       %.4fs" % timeit(lambda: D.tit(audio_signal=f, length=nf)[1]))
