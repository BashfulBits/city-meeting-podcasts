"""Whisper large-v3-turbo on TPU: async batched decode from RAM + on-device word timestamps.

Decode: batches are dispatched back to back (no per-batch host sync, no thread/queue batcher) and
fetched at the end. Word timestamps: a teacher-forced decoder pass over the generated text returns
the cross-attention of the model's alignment heads (z-score, median filter, head mean, all on the
device); only [tokens x frames] matrices come back and a numba DTW reads word boundaries.
"""

from __future__ import annotations

import time

import jax
import jax.numpy as jnp
import numpy as np

SR = 16000
CHUNK = 30 * SR
TOKENS_PER_SECOND = 50
ALIGN_HEADS = [
    (2, 4),
    (2, 11),
    (3, 3),
    (3, 6),
    (3, 11),
    (3, 14),
]  # large-v3-turbo generation_config

try:
    import numba

    @numba.njit(cache=True)
    def _dtw(cost):
        n, m = cost.shape
        c = np.full((n + 1, m + 1), np.inf)
        t = np.full((n + 1, m + 1), -1, np.int8)
        c[0, 0] = 0.0
        for j in range(1, m + 1):
            for i in range(1, n + 1):
                a, b, d = c[i - 1, j - 1], c[i - 1, j], c[i, j - 1]
                if a < b and a < d:
                    best, k = a, 0
                elif b < a and b < d:
                    best, k = b, 1
                else:
                    best, k = d, 2
                c[i, j] = cost[i - 1, j - 1] + best
                t[i, j] = k
        i, j = n, m
        pi, pj = [], []
        while i > 0 or j > 0:
            pi.append(i - 1)
            pj.append(j - 1)
            if i == 0:
                j -= 1
            elif j == 0:
                i -= 1
            else:
                k = t[i, j]
                if k == 0:
                    i -= 1
                    j -= 1
                elif k == 1:
                    i -= 1
                else:
                    j -= 1
        return np.array(pi[::-1]), np.array(pj[::-1])
except ImportError:  # pragma: no cover
    _dtw = None


class TpuWhisper:
    def __init__(
        self,
        *,
        dtype=jnp.bfloat16,
        batch=4,
        max_length=256,
        num_beams=1,
        attn="original",
        checkpoint="openai/whisper-large-v3-turbo",
    ):
        from whisper_jax.pipeline_long_audio import create_pipeline

        self.batch, self.max_length = batch, max_length
        self.p = create_pipeline(
            checkpoint=checkpoint,
            dtype=dtype,
            batch_size=batch,
            max_length=max_length,
            encoder_attention_implementation=attn,
            decoder_attention_implementation="original",
            skip_special_tokens=True,
        )
        self.p.model.generation_config.num_beams = num_beams
        self.tok = self.p.tokenizer
        self.single_params = jax.tree_util.tree_map(lambda x: x[0], self.p.params)
        t = self.tok.convert_tokens_to_ids
        self.sot = [t("<|startoftranscript|>"), None, t("<|transcribe|>"), t("<|notimestamps|>")]
        self.eot = t("<|endoftext|>")
        self.stats: dict[str, float] = {}
        self._align_jit = {}
        self._enc_jit = None

    # ---------------------------------------------------------------- decode
    def decode(self, chunks: list[np.ndarray]):
        """Dispatch every batch, then fetch. Returns token-id arrays per chunk."""
        B = self.batch
        t0 = time.perf_counter()
        pending = []
        for i in range(0, len(chunks), B):
            part = chunks[i : i + B]
            padded = np.zeros((B, CHUNK), np.float32)
            for j, c in enumerate(part):
                padded[j, : len(c)] = c
            ids = self.p._execute_model(
                padded,
                None,
                language=None,
                task="transcribe",  # noqa: SLF001
                return_timestamps=True,
                max_length=self.max_length,
            )
            pending.append((ids, len(part)))
        out = []
        for ids, n in pending:
            out.extend(list(jax.device_get(ids)[:n]))
        self.stats["decode_s"] = time.perf_counter() - t0
        return out

    def segments(self, ids: np.ndarray):
        """token ids -> [{start,end,text}] in chunk-local time + detected language token."""
        text, extra = self.tok._decode_asr(  # noqa: SLF001
            [{"tokens": ids[None, :]}],
            return_timestamps=True,
            return_language=False,
            time_precision=0.02,
        )
        segs = []
        for ch in extra["chunks"]:
            s, e = ch["timestamp"]
            if s is None or not ch["text"].strip():
                continue
            segs.append(
                {
                    "start": float(s),
                    "end": float(e if e is not None else s),
                    "text": ch["text"].strip(),
                }
            )
        lang = next((int(x) for x in ids[:6] if 50259 <= int(x) <= 50357), None)
        return segs, lang

    # ----------------------------------------------------------- word timing
    def _get_align(self, L: int):
        if L in self._align_jit:
            return self._align_jit[L]
        model, pipe = self.p.model, self.p
        fe = pipe.feature_extractor

        def enc(params, audio):
            feats = jax.vmap(
                pipe._jax_feature_extractor,
                in_axes=(0, None, None, None, None, None, None, None, None),
            )(  # noqa: SLF001
                audio,
                fe.sampling_rate,
                fe.n_fft,
                fe.hop_length,
                fe.n_fft,
                fe.feature_size,
                0.0,
                8000.0,
                3000,
            )
            return model.encode(feats, params=params)[0]

        def attn(params, enc_h, ids, n_tok):
            out = model.decode(ids, (enc_h,), output_attentions=True, params=params)
            xa = jnp.stack(
                [out.cross_attentions[l][:, h] for l, h in ALIGN_HEADS], axis=1
            )  # [B,H,L,1500]
            xa = xa.astype(jnp.float32)
            tok_valid = (jnp.arange(L)[None, :] < n_tok[:, None])[:, None, :, None]
            cnt = jnp.maximum(n_tok, 1)[:, None, None, None].astype(jnp.float32)
            mean = jnp.sum(jnp.where(tok_valid, xa, 0), axis=2, keepdims=True) / cnt
            var = jnp.sum(jnp.where(tok_valid, (xa - mean) ** 2, 0), axis=2, keepdims=True) / cnt
            xa = (xa - mean) / (jnp.sqrt(var) + 1e-6)
            pad = jnp.pad(xa, ((0, 0), (0, 0), (0, 0), (3, 3)), mode="reflect")
            xa = jnp.median(jnp.stack([pad[..., k : k + 1500] for k in range(7)], 0), axis=0)
            # probability of each target token given its prefix (the text is teacher-forced), so each
            # word gets a confidence `p` like faster-whisper's `probability` (asr_repair's fragment rule
            # reads it); logits at position i-1 predict token i
            lp = jax.nn.log_softmax(out.logits.astype(jnp.float32), axis=-1)
            tok = jnp.exp(jnp.take_along_axis(lp[:, :-1], ids[:, 1:, None], axis=-1)[..., 0])
            tokp = jnp.concatenate([jnp.ones((ids.shape[0], 1), jnp.float32), tok], axis=1)  # [B,L]
            return jnp.mean(xa, axis=1), tokp  # [B,L,1500], [B,L]

        if self._enc_jit is None:
            self._enc_jit = jax.jit(enc)
        fn = jax.jit(attn)
        self._align_jit[L] = fn
        return fn

    def word_times(self, chunk_audio: list[np.ndarray], texts: list[str]):
        """Per chunk: list of (word, start_s, end_s) in chunk-local time."""
        B = self.batch
        t0 = time.perf_counter()
        tok_ids = [self.tok.encode(" " + t, add_special_tokens=False) if t else [] for t in texts]
        results = [None] * len(texts)
        mats = []
        order = np.argsort([len(t) for t in tok_ids])  # similar lengths share a bucket
        for i in range(0, len(order), B):
            idx = order[i : i + B]
            L = 64
            need = max(len(tok_ids[j]) for j in idx) + 4 + 1
            while L < need:
                L *= 2
            L = min(L, 448)  # decoder has 448 positions
            seq = np.zeros((B, L), np.int32)
            n_tok = np.zeros(B, np.int32)
            for r, j in enumerate(idx):
                s = self.sot[:1] + [self._lang(j)] + self.sot[2:] + tok_ids[j] + [self.eot]
                seq[r, : len(s)] = s
                n_tok[r] = len(s)
            audio = np.zeros((B, CHUNK), np.float32)
            for r, j in enumerate(idx):
                audio[r, : len(chunk_audio[j])] = chunk_audio[j]
            enc_h = self._enc_jit_call(jnp.asarray(audio))
            m = self._get_align(L)(self.single_params, enc_h, jnp.asarray(seq), jnp.asarray(n_tok))
            mats.append((idx, m[0], m[1], n_tok))
        self.stats["align_dispatch_s"] = time.perf_counter() - t0
        for idx, m, tp, n_tok in mats:
            m, tp = np.asarray(m), np.asarray(tp)
            for r, j in enumerate(idx):
                results[j] = self._dtw_words(m[r], tok_ids[j], len(chunk_audio[j]), tp[r])
        self.stats["align_s"] = time.perf_counter() - t0
        return results

    def _enc_jit_call(self, audio):
        if self._enc_jit is None:
            self._get_align(64)
        return self._enc_jit(self.single_params, audio)

    def warm_align(self, Ls=(64, 128, 256, 448)):
        B = self.batch
        enc_h = self._enc_jit_call(jnp.zeros((B, CHUNK), jnp.float32))
        for L in Ls:
            seq = jnp.zeros((B, L), jnp.int32)
            jax.block_until_ready(  # the align jit returns (attention, token probabilities)
                self._get_align(L)(self.single_params, enc_h, seq, jnp.full((B,), 8, jnp.int32))
            )

    _langs: dict = {}

    def set_langs(self, langs):  # language token per chunk (from decode)
        self._langs = dict(enumerate(langs))

    def _lang(self, j):
        return self._langs.get(j) or self.tok.convert_tokens_to_ids("<|en|>")

    def _dtw_words(self, mat, ids, n_samples, tokp=None):
        n = len(ids)
        if n == 0:
            return []
        nf = max(2, min(1500, -(-n_samples // 320)))
        m = mat[3 : 3 + n + 1, :nf].astype(np.float64)  # rows: notimestamps pos .. last text pos
        ti, tj = _dtw(-m)
        jumps = np.pad(np.diff(ti), (1, 0), constant_values=1).astype(bool)
        jt = tj[jumps] / TOKENS_PER_SECOND
        if len(jt) < n + 1:
            jt = np.pad(jt, (0, n + 1 - len(jt)), mode="edge")
        # A word starts at a token whose text begins with a space.  Its text is decoded from all of
        # its tokens together: a non-ASCII letter (Spanish accents) can span two byte tokens, which
        # decode to replacement characters one at a time.
        bounds = [0] + [k for k in range(1, n) if self.tok.decode([ids[k]]).startswith(" ")] + [n]

        def prob(a, b):  # mean probability of the word's tokens (text token k sits at index 4 + k)
            if tokp is None:
                return None
            return round(float(np.mean(tokp[4 + a : 4 + b])), 4)

        words = []
        for a, b in zip(bounds[:-1], bounds[1:]):
            text = self.tok.decode(list(ids[a:b])).strip()
            if text:
                words.append((text, float(jt[a]), float(jt[min(b, len(jt) - 1)]), prob(a, b)))
        return words
