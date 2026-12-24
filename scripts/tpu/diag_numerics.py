"""TPU vs CPU numerics for the diarization stages on identical inputs.  python diag_numerics.py CLIP.flac"""

import sys

import diar_tpu as d
import jax
import jax.numpy as jnp
import numpy as np
import soundfile as sf
from onnx_to_jax import load_onnx_model

a, _ = sf.read(sys.argv[1], dtype="float32")
cpu = jax.devices("cpu")[0]
seg = jax.jit(load_onnx_model("models/seg.onnx"))
tit = jax.jit(load_onnx_model("models/titanet.onnx"))
mel, hann = jnp.asarray(d._slaney_mel()), jnp.asarray(np.hanning(401)[:-1].astype(np.float32))
rng = np.random.default_rng(0)
cos = lambda x, y: np.sum(x * y, -1) / np.linalg.norm(x, axis=-1) / np.linalg.norm(y, axis=-1)

# segmentation on 8 real windows
st = (np.arange(8) * 48000).astype(np.int32)
W = np.stack([a[s : s + d.WIN] for s in st])[:, None, :].astype(np.float32)


def run_seg(dev, prec):
    with jax.default_device(dev), jax.default_matmul_precision(prec):
        return np.asarray(seg(x=jnp.asarray(W))[0])


ref = run_seg(cpu, "highest")
for prec in ("default", "highest"):
    y = run_seg(jax.devices()[0], prec)
    print(
        f"seg TPU/{prec:8s} vs CPU: max|dlogp| {np.abs(y - ref).max():.4f}  argmax-class agreement {(y.argmax(-1) == ref.argmax(-1)).mean():.5f}"
    )

# features + TitaNet on 40 real spans of 1.5-9.5 s
spans = []
for _ in range(40):
    n = int(rng.uniform(1.5, 9.5) * 16000)
    s0 = int(rng.integers(0, len(a) - n))
    spans.append((s0, n))
S = 160000
wave = np.zeros((40, S), np.float32)
nn = np.zeros(40, np.int32)
for i, (s0, n) in enumerate(spans):
    wave[i, :n] = a[s0 : s0 + n]
    nn[i] = n


def feats_emb(dev, prec):
    with jax.default_device(dev), jax.default_matmul_precision(prec):
        f, nf = d.fbank_norm(jnp.asarray(wave), jnp.asarray(nn), mel, hann, S)
        e = tit(audio_signal=f, length=nf)[1]
        return np.asarray(f), np.asarray(e)


fr, er = feats_emb(cpu, "highest")
for prec in ("default", "highest"):
    f, e = feats_emb(jax.devices()[0], prec)
    c = cos(e, er)
    print(
        f"feat+TitaNet TPU/{prec:8s} vs CPU: feature max|diff| {np.abs(f - fr).max():.4f}  embedding cosine min {c.min():.5f} mean {c.mean():.5f}"
    )
# isolate: TPU TitaNet on CPU-computed features
for prec in ("default", "highest"):
    with jax.default_matmul_precision(prec):
        nf = (1 + (nn - 400) // 160).astype(np.int32)
        e = np.asarray(tit(audio_signal=jnp.asarray(fr), length=jnp.asarray(nf))[1])
    c = cos(e, er)
    print(f"TitaNet-only TPU/{prec:8s} (CPU features) cosine min {c.min():.5f} mean {c.mean():.5f}")
