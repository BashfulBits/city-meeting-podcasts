"""Split-neural diarization on TPU: pyannote-segmentation-3.0 + TitaNet-Small as JAX programs.

The recording is uploaded to the accelerator once; segmentation windows, per-speaker embedding
inputs (concatenated active spans), log-mel features and TitaNet all run on the device. Only the
tiny label arrays and 192-d embeddings come back; clustering (scipy ward) and assembly are numpy.
No sherpa-onnx at runtime. FP32 is the shipped precision (BF16 breaks segmentation parity).
"""

from __future__ import annotations

import time
from functools import partial

import jax
import jax.numpy as jnp
import numpy as np

from citypods import diarize_cpu as cpu
from citypods.diarize_sidecar import FRONT_END, DiarizeSidecar, embedding_version

SR = 16000
WIN = 160000  # 10 s segmentation window
FRAME_SHIFT = 270  # samples per segmentation frame
FRAME_RF = 991
# powerset class -> up to 3 local speakers (class 0 = silence; 4..6 = pairs)
_POWERSET = np.array(
    [[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1], [1, 1, 0], [1, 0, 1], [0, 1, 1]], dtype=np.int8
)
AUDIO_BUCKETS_S = (
    600,
    1800,
    3600,
    7200,
    14400,
)  # device audio is padded to these -> few distinct jit shapes
MAX_TURN_EMBED_S = 122.88  # production DIARIZE_MAX_EMBEDDING_TURN_SECONDS


def _slaney_mel(n_fft=512, n_mels=80, sr=SR, fmax=7600.0):
    f_sp = 200.0 / 3
    hz2mel = lambda f: np.where(
        f >= 1000, 15 + np.log(np.maximum(f, 1e-9) / 1000) / (np.log(6.4) / 27), f / f_sp
    )
    mel2hz = lambda m: np.where(m >= 15, 1000 * np.exp((np.log(6.4) / 27) * (m - 15)), f_sp * m)
    pts = mel2hz(np.linspace(hz2mel(np.array(0.0)), hz2mel(np.array(float(fmax))), n_mels + 2))
    freqs = np.linspace(0, sr / 2, n_fft // 2 + 1)
    fdiff = np.diff(pts)
    ramps = pts[:, None] - freqs[None]
    lower = -ramps[:-2] / fdiff[:-1, None]
    upper = ramps[2:] / fdiff[1:, None]
    w = np.maximum(0, np.minimum(lower, upper))
    w *= (2.0 / (pts[2 : n_mels + 2] - pts[:n_mels]))[:, None]
    return w.astype(np.float32)


_MEL = None
_HANN = None


@partial(jax.jit, static_argnames=("S", "K"))
def gather_spans(audio, spans, S, K):
    """audio [N] f32, spans [B,K,2] int32 (start,end; unused rows 0,0) -> [B,S] concat + n [B].

    Index of output sample p inside span k is st_k + (p - start_pos_k). Writing the jumps between
    spans into a [B,S] delta and taking a cumsum gives every index with no binary search
    (searchsorted over S positions measured ~40x slower than all the model compute on TPU).
    """
    B = spans.shape[0]
    st, en = spans[..., 0], spans[..., 1]
    lens = en - st
    cum = jnp.cumsum(lens, axis=-1)
    prev_end = jnp.concatenate([jnp.zeros_like(en[:, :1]), en[:, :-1]], axis=1)
    jump = st - prev_end
    delta = (
        jnp.zeros((B, S), jnp.int32).at[jnp.arange(B)[:, None], cum - lens].add(jump, mode="drop")
    )
    pos = jnp.arange(S, dtype=jnp.int32)[None, :]
    idx = jnp.clip(jnp.cumsum(delta, axis=1) + pos, 0, audio.shape[0] - 1)
    n = jnp.minimum(cum[:, -1], S)
    wave = jnp.where(pos < n[:, None], audio[idx], 0.0)
    return wave, n


@partial(jax.jit, static_argnames=("S",))
def fbank_norm(wave, n, mel, hann, S):
    """TitaNet features matching sherpa-onnx (see comment below)."""
    F = 1 + (S - 400) // 160
    idx = jnp.arange(F)[:, None] * 160 + jnp.arange(400)[None, :]
    # sherpa-onnx NeMo front-end (calibrated to cosine 0.9999994 vs its own extractor):
    # 0.97 pre-emphasis, 25 ms periodic hann, 512 FFT, slaney mel to 7600 Hz, ln, unbiased per-feature norm
    wave = jnp.concatenate([wave[:, :1], wave[:, 1:] - 0.97 * wave[:, :-1]], axis=1)
    fr = wave[:, idx] * hann  # [B,F,400]
    p = jnp.abs(jnp.fft.rfft(fr, n=512, axis=-1)) ** 2
    m = jnp.log(jnp.maximum(jnp.einsum("bfk,mk->bfm", p, mel), 1.1920929e-07))  # [B,F,80]
    nf = jnp.maximum(1 + (n - 400) // 160, 1)
    valid = (jnp.arange(F)[None, :] < nf[:, None])[..., None]
    cnt = nf[:, None, None].astype(jnp.float32)
    mean = jnp.sum(jnp.where(valid, m, 0), axis=1, keepdims=True) / cnt
    var = jnp.sum(jnp.where(valid, (m - mean) ** 2, 0), axis=1, keepdims=True) / jnp.maximum(
        cnt - 1.0, 1.0
    )
    f = jnp.where(valid, (m - mean) / (jnp.sqrt(var) + 1e-5), 0.0)
    return jnp.transpose(f, (0, 2, 1)), nf.astype(jnp.int32)


@partial(jax.jit, static_argnames=("B",))
def gather_windows(audio, starts, B):
    return jax.vmap(lambda st: jax.lax.dynamic_slice(audio, (st,), (WIN,)))(starts)[:, None, :]


class TpuDiarizer:
    def __init__(
        self,
        seg_onnx,
        titanet_onnx,
        *,
        threshold=1.05,
        shift_ratio=0.3,
        seg_batch=32,
        min_on=0.3,
        min_off=0.5,
        dtype=jnp.float32,
        spans_k=64,
        embed_buckets=((2.0, 128), (5.0, 64), (10.5, 32)),
        host_gather=True,
        prep_threads=8,
        prefetch=6,
        precision="highest",
    ):
        from onnx_to_jax import load_onnx_model

        global _MEL, _HANN
        _MEL = jnp.asarray(_slaney_mel())
        _HANN = jnp.asarray(np.hanning(401)[:-1].astype(np.float32))
        self.seg = jax.jit(load_onnx_model(seg_onnx, dtype=dtype))
        self.tit = jax.jit(load_onnx_model(titanet_onnx, dtype=dtype))
        self.threshold, self.shift = threshold, int(WIN * shift_ratio)
        self.seg_batch, self.min_on, self.min_off = seg_batch, min_on, min_off
        self.K, self.buckets = spans_k, embed_buckets
        self.stats: dict[str, float] = {}
        self.host_gather = (
            host_gather  # build span concatenations with numpy memcpy instead of a device gather
        )
        self._host_audio = None
        self.prep_threads, self.prefetch, self._ex = prep_threads, prefetch, None
        # TPU float32 matmul/conv defaults to bfloat16 passes; embeddings need full float32 to match CPU/sherpa
        self.precision = precision

    # -- device helpers ------------------------------------------------------------------
    def upload(self, audio: np.ndarray):
        # pad to a 10-minute multiple so gather/fbank jits are shared across recordings
        n = next(
            (b * SR for b in AUDIO_BUCKETS_S if b * SR >= len(audio)),
            -(-len(audio) // (SR * 3600)) * SR * 3600,
        )
        buf = np.zeros(n + WIN, np.float32)
        buf[: len(audio)] = audio
        self._host_audio = buf
        return jax.device_put(buf), len(audio)

    def _host_batch(self, part, S, B, audio=None):
        """numpy memcpy of each item's spans into a zero-padded [B,S] buffer (releases the GIL)."""
        hw = np.zeros((B, S), np.float32)
        hn = np.zeros(B, np.int32)
        audio = self._host_audio if audio is None else audio
        for j, sp in enumerate(part):
            o = 0
            for a, b in sp:
                m = min(b - a, S - o)
                if m <= 0:
                    break
                hw[j, o : o + m] = audio[a : a + m]
                o += m
            hn[j] = o
        return hw, hn

    def _embed(self, dev_audio, spans, S, B, host_audio=None):
        """spans: list of [(a,b),...] per item -> [n,192] embeddings (np).

        ``host_audio`` is the padded host copy of ``dev_audio``; pass it explicitly when two
        recordings are in flight (``begin``/``finish``), since ``self._host_audio`` is only the most
        recently uploaded one."""
        host_audio = self._host_audio if host_audio is None else host_audio
        parts = [spans[i : i + B] for i in range(0, len(spans), B)]
        out, futs = [], {}
        use_host = self.host_gather and host_audio is not None
        if use_host and self.prep_threads > 1:
            ex = self._executor()
            for i in range(min(self.prefetch, len(parts))):
                futs[i] = ex.submit(self._host_batch, parts[i], S, B, host_audio)
        for i, part in enumerate(parts):
            if use_host:
                if self.prep_threads > 1:
                    if i + self.prefetch < len(parts):
                        futs[i + self.prefetch] = ex.submit(
                            self._host_batch, parts[i + self.prefetch], S, B, host_audio
                        )
                    hw, hn = futs.pop(i).result()
                else:
                    hw, hn = self._host_batch(part, S, B, host_audio)
                wave, n = jnp.asarray(hw), jnp.asarray(hn)
            else:
                arr = np.zeros((B, self.K, 2), np.int32)
                for j, sp in enumerate(part):
                    sp = sp[: self.K]
                    arr[j, : len(sp)] = sp
                wave, n = gather_spans(dev_audio, jnp.asarray(arr), S, self.K)
            feats, nf = fbank_norm(wave, n, _MEL, _HANN, S)
            _, emb = self.tit(audio_signal=feats, length=nf)
            out.append(emb[: len(part)])  # stays on device until the end of the loop
        return (
            np.concatenate([np.asarray(o) for o in out], 0)
            if out
            else np.zeros((0, 192), np.float32)
        )

    def _executor(self):
        if self._ex is None:
            import concurrent.futures as cf

            self._ex = cf.ThreadPoolExecutor(max_workers=self.prep_threads)
        return self._ex

    TURN_BUCKETS = ((0, 5, 5, 64), (5, 15, 15, 16), (15, 40, 40, 4), (40, 1e9, 123, 1))

    def warmup(self, max_audio_s: float = 7200.0):
        with jax.default_matmul_precision(self.precision):
            self._warmup(max_audio_s)

    def _warmup(self, max_audio_s):
        """Compile every shape the run can hit (all embedding buckets, every audio-length bucket)."""
        for ab in [b for b in AUDIO_BUCKETS_S if b <= max(600, max_audio_s)]:
            dev, _ = self.upload(np.zeros(SR * ab - 1, np.float32))
            gather_windows(
                dev, jnp.zeros(self.seg_batch, jnp.int32), self.seg_batch
            ).block_until_ready()
            for hi, B in self.buckets:
                self._embed(dev, [[(0, int(hi * SR))]], int(hi * SR), B)
            for _, _, S, B in self.TURN_BUCKETS:
                S = int(S * SR) if S != 123 else int(MAX_TURN_EMBED_S * SR)
                self._embed(dev, [[(0, S)]], S, B)
            del dev
        x = jnp.zeros((self.seg_batch, 1, WIN), jnp.float32)
        self.seg(x=x)[0].block_until_ready()

    # -- main entry ----------------------------------------------------------------------
    def diarize(self, dev_audio, n_samples: int, *, turn_embeddings=True):
        state = self.begin(dev_audio, n_samples)
        turns, sidecar, stats = self.finish(state, turn_embeddings=turn_embeddings)
        self.stats, self.last_sidecar = stats, sidecar
        return turns

    def begin(self, dev_audio, n_samples: int):
        """Device phase: segmentation and window embeddings.  Returns an opaque state for
        ``finish``.  Call right after ``upload`` (it captures that upload's host copy), from the
        thread that owns the chip."""
        with jax.default_matmul_precision(self.precision):
            return self._begin(dev_audio, n_samples, self._host_audio)

    def finish(self, state, *, turn_embeddings=True):
        """Host phase (clustering, turn assembly, sidecar) then the turn-embedding device pass.

        Safe to run on another thread while the owner thread ``begin``s the next recording: every
        input comes from ``state``, and the matmul precision context (thread-local in JAX) is
        entered here.  Returns ``(turns, sidecar, stats)``."""
        with jax.default_matmul_precision(self.precision):
            return self._finish(state, turn_embeddings)

    def _begin(self, dev_audio, n_samples: int, host_audio):
        t0 = time.perf_counter()
        n_win = cpu.num_windows(n_samples, self.shift)
        starts = (np.arange(n_win) * self.shift).astype(np.int32)
        B = self.seg_batch
        probs = []
        for i in range(0, n_win, B):
            st = np.zeros(B, np.int32)
            st[: len(starts[i : i + B])] = starts[i : i + B]
            x = gather_windows(dev_audio, jnp.asarray(st), B)
            y = self.seg(x=x)[0]  # [B, frames, 7] log-probs
            probs.append(jnp.argmax(y, axis=-1)[: len(starts[i : i + B])].astype(jnp.int8))
        cls = np.concatenate([np.asarray(p) for p in probs], 0)  # [n_win, frames]
        act = cpu.activity_from_classes(cls)  # [n_win, frames, 3]
        t_seg = time.perf_counter()

        t_a = time.perf_counter()
        items, spans = cpu.select_items(
            act, self.shift, n_samples
        )  # sherpa GetChunkSpeakerSampleIndexes
        t_sel = time.perf_counter() - t_a
        emb = np.zeros((len(items), 192), np.float32)
        # bucket by total duration
        dur = np.array([sum(b - a_ for a_, b in sp) for sp in spans]) / SR
        lo = 0.0
        for j, (hi, B2) in enumerate(self.buckets):
            last = j == len(self.buckets) - 1
            sel = np.flatnonzero((dur > lo) if last else (dur > lo) & (dur <= hi))
            if len(sel):
                S = int(hi * SR)
                emb[sel] = self._embed(dev_audio, [spans[i] for i in sel], S, B2, host_audio)
            lo = hi
        t_emb = time.perf_counter()
        return {
            "dev_audio": dev_audio,
            "host_audio": host_audio,
            "n_samples": n_samples,
            "n_win": n_win,
            "cls": cls,
            "act": act,
            "items": items,
            "emb": emb,
            "t0": t0,
            "t_seg": t_seg,
            "t_emb": t_emb,
            "t_sel": t_sel,
        }

    def _finish(self, st, turn_embeddings):
        act, items, emb, cls = st["act"], st["items"], st["emb"], st["cls"]
        n_samples = st["n_samples"]
        t_b = time.perf_counter()
        tree = cpu.complete_linkage(emb) if len(emb) else np.zeros((0, 4), np.float32)
        labels = cpu.cut_tree(tree, len(emb), self.threshold) if len(emb) else np.zeros(0, np.int64)
        t_clu = time.perf_counter() - t_b
        turns = cpu.assemble_turns(
            act,
            items,
            labels,
            n_samples,
            shift=self.shift,
            min_on=self.min_on,
            min_off=self.min_off,
        )
        sidecar = DiarizeSidecar(
            recipe=self.recipe(),
            n_samples=n_samples,
            classes=cls.astype(np.int8),
            items=np.asarray(items, np.int32).reshape(-1, 2),
            emb=emb.astype(np.float16),
            tree=tree,
        )
        t_asm = time.perf_counter()
        if turn_embeddings and turns:
            self._turn_embeddings(st["dev_audio"], turns, n_samples, st["host_audio"])
        t1 = time.perf_counter()
        stats = {
            "seg_s": st["t_seg"] - st["t0"],
            "win_emb_s": st["t_emb"] - st["t_seg"],
            "cluster_asm_s": t_asm - t_b,
            "turn_emb_s": t1 - t_asm,
            "total_s": (st["t_emb"] - st["t0"]) + (t1 - t_b),
            "n_windows": st["n_win"],
            "n_embeddings": len(items),
            "n_turns": len(turns),
            "select_s": st["t_sel"],
            "cluster_s": t_clu,
        }
        return turns, sidecar, stats

    def recipe(self) -> dict:
        """Everything that determines this engine's output (stored in the sidecar)."""
        return {
            "engine": "tpu-jax",
            "implementation": {
                "jax": jax.__version__,
                "platform": jax.devices()[0].platform,
                "matmul_precision": self.precision,
            },
            "segmentation_model": "sherpa-onnx/pyannote-segmentation-3.0",
            "embedding_model": "nemo-titanet-small",
            "embedding_version": embedding_version(),
            "front_end": FRONT_END,
            "window_shift_ratio": self.shift / cpu.WINDOW_SAMPLES,
            "min_duration_on": self.min_on,
            "min_duration_off": self.min_off,
            "clustering": {
                "method": "complete",
                "metric": "euclidean-unit",
                "threshold": self.threshold,
                "cut": cpu.threshold_to_cut(self.threshold),
            },
        }

    def _turn_embeddings(self, dev_audio, turns, n_samples, host_audio=None):
        lim = int(MAX_TURN_EMBED_S * SR)
        spans, order = [], []
        for i, t in enumerate(turns):
            a, b = max(0, int(t["start"] * SR)), min(n_samples, int(t["end"] * SR))
            if b - a > lim:
                b = a + lim
                t["embedding_truncated"] = True
            if b - a >= 400:
                spans.append([(a, b)])
                order.append(i)
        dur = np.array([sp[0][1] - sp[0][0] for sp in spans]) / SR
        for lo, hi, S, B in self.TURN_BUCKETS:
            sel = np.flatnonzero((dur > lo) & (dur <= hi))
            if len(sel):
                e = self._embed(
                    dev_audio,
                    [spans[i] for i in sel],
                    int(S * SR) if S != 123 else int(MAX_TURN_EMBED_S * SR),
                    B,
                    host_audio,
                )
                for i, v in zip(sel, e):
                    turns[order[i]]["embedding"] = v.tolist()
