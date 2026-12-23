"""Single-process TPU worker: VAD (CPU pool) -> Whisper decode + word timestamps || diarization.

    python worker.py AUDIO... --out DIR [--telemetry-url URL] [--vad-workers 2] [--no-diar]
        [--no-words] [--chunk-s 30] [--dtype bf16|f32] [--batch 4] [--beams 1] [--max-length 256]

* Audio decodes once into POSIX shared memory (no pickling of waveforms, no temp files).
* The main process owns the TPU. Two driver threads share it: `whisper` (decode + alignment) and
  `diar` (segmentation, embeddings, turn embeddings); XLA queues both programs on the chip so
  one thread's host work (tokenizing, DTW, clustering) fills the other's device time.
* Results stay in RAM until written once to --out (use /dev/shm for benchmarks).
* Telemetry is a non-blocking background push (telemetry.py).
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import multiprocessing as mp
import os
import queue
import sys
import threading
import time
from multiprocessing import resource_tracker, shared_memory
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
SR = 16000


def _attach(name):
    shm = shared_memory.SharedMemory(name=name)
    try:
        resource_tracker.unregister(shm._name, "shared_memory")  # noqa: SLF001
    except Exception:  # noqa: BLE001
        pass
    return shm


def plan_chunks(speech, max_samples):
    plan, cur, dur = [], [], 0
    pieces = []
    for (
        c
    ) in speech:  # a padded VAD segment can exceed one chunk: split it into <= max_samples pieces
        a, e = int(c["start"]), int(c["end"])
        while e - a > max_samples:
            pieces.append({"start": a, "end": a + max_samples})
            a += max_samples
        pieces.append({"start": a, "end": e})
    for c in pieces:
        length = c["end"] - c["start"]
        if cur and dur + length > max_samples:
            plan.append(cur)
            cur, dur = [], 0
        cur.append((int(c["start"]), int(c["end"])))
        dur += length
    if cur:
        plan.append(cur)
    return plan


def prepare(
    path: str,
    chunk_s: float,
    min_silence_ms: int = 2000,
    skip_vad: bool = False,
    vad_threshold: float = 0.3,
    speech_pad_ms: int = 400,
) -> dict:
    from faster_whisper.audio import decode_audio
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    t0 = time.perf_counter()
    audio = decode_audio(path, sampling_rate=SR)
    t1 = time.perf_counter()
    shm = shared_memory.SharedMemory(create=True, size=audio.nbytes)
    np.ndarray(audio.shape, np.float32, shm.buf)[:] = audio
    speech = (
        []
        if skip_vad
        else get_speech_timestamps(
            audio,
            VadOptions(
                threshold=vad_threshold,
                max_speech_duration_s=30.0,
                min_silence_duration_ms=min_silence_ms,
                speech_pad_ms=speech_pad_ms,
            ),
        )
    )
    plan = plan_chunks(speech, int(chunk_s * SR))
    name = shm.name
    shm.close()
    try:
        resource_tracker.unregister(shm._name, "shared_memory")  # noqa: SLF001 - main owns the unlink
    except Exception:  # noqa: BLE001
        pass
    return {
        "path": path,
        "shm": name,
        "n": int(len(audio)),
        "plan": plan,
        "decode_s": t1 - t0,
        "vad_s": time.perf_counter() - t1,
    }


def _restore(t, starts, lens, plan):
    idx = min(max(0, int(np.searchsorted(starts, t, side="right")) - 1), len(lens) - 1)
    inner = min(max(t - starts[idx], 0.0), lens[idx])
    cum = 0.0
    for s, e in plan[idx]:
        length = (e - s) / SR
        if inner <= cum + length + 1e-6:
            return s / SR + (inner - cum)
        cum += length
    return plan[idx][-1][1] / SR


class Worker:
    def __init__(self, args, tel):
        import jax.numpy as jnp
        from whisper_tpu import TpuWhisper

        self.args, self.tel = args, tel
        t0 = time.perf_counter()
        self.w = (
            None
            if args.diar_only
            else TpuWhisper(
                dtype=jnp.float32 if args.dtype == "f32" else jnp.bfloat16,
                batch=args.batch,
                max_length=args.max_length,
                num_beams=args.beams,
                attn=args.attn,
            )
        )
        self.d = None
        if not args.no_diar:
            from diar_tpu import TpuDiarizer

            self.d = TpuDiarizer(
                args.seg_onnx,
                args.titanet_onnx,
                host_gather=args.host_gather,
                prep_threads=args.prep_threads,
                threshold=args.threshold,
            )
        self.load_s = time.perf_counter() - t0
        t1 = time.perf_counter()
        if self.w and not args.no_words:
            self.w.warm_align()
        if self.d:
            self.d.warmup(args.max_audio_s)
        self.warm_s = time.perf_counter() - t1
        self.pool = cf.ThreadPoolExecutor(max_workers=args.post_threads)
        self.out = {}
        self.sidecars = {}

    # -- whisper thread -------------------------------------------------------------------
    def run_whisper(self, info, audio):
        a = self.args
        t0 = time.perf_counter()
        chunks = [np.concatenate([audio[s:e] for s, e in seg]) for seg in info["plan"]]
        lens = [len(c) / SR for c in chunks]
        starts = np.concatenate([[0.0], np.cumsum(lens)[:-1]])
        ids = self.w.decode(chunks) if chunks else []
        t_dec = time.perf_counter()
        segs_per_chunk, langs = [], []
        for x in ids:
            s, lang = self.w.segments(x)
            segs_per_chunk.append(s)
            langs.append(lang)
        words_per_chunk = [[] for _ in chunks]
        if not a.no_words and chunks:
            self.w.set_langs(langs)
            texts = [" ".join(s["text"] for s in sc) for sc in segs_per_chunk]
            words_per_chunk = self.w.word_times(chunks, texts)
        t_words = time.perf_counter()
        segments = []
        for ci, (sc, wc) in enumerate(zip(segs_per_chunk, words_per_chunk)):
            rs = [
                (
                    _restore(s["start"] + starts[ci], starts, lens, info["plan"]),
                    _restore(s["end"] + starts[ci], starts, lens, info["plan"]),
                    s["text"],
                )
                for s in sc
            ]
            words = []
            for w, ws, we, p in wc:
                entry = {
                    "w": w,
                    "s": round(_restore(ws + starts[ci], starts, lens, info["plan"]), 3),
                    "e": round(_restore(we + starts[ci], starts, lens, info["plan"]), 3),
                }
                if p is not None:
                    entry["p"] = p
                words.append(entry)
            for s0, s1, txt in rs:
                segments.append({"start": round(s0, 3), "end": round(s1, 3), "text": txt})
            if words:
                segments.append({"words": words, "chunk": ci})
        langs_s = [self.w.tok.convert_ids_to_tokens(l) if l is not None else None for l in langs]
        return {
            "segments": segments,
            "decode_s": t_dec - t0,
            "words_s": t_words - t_dec,
            "restore_s": time.perf_counter() - t_words,
            "n_chunks": len(chunks),
            "langs": langs_s,
        }

    # -- diarization thread ---------------------------------------------------------------
    def run_diar(self, info, audio):
        t0 = time.perf_counter()
        dev, n = self.d.upload(audio)
        turns = self.d.diarize(dev, n)
        del dev
        return {
            "turns": turns,
            "sidecar": self.d.last_sidecar,
            "stats": dict(self.d.stats),
            "wall_s": time.perf_counter() - t0,
        }

    def _write(self, sid):
        p = Path(self.args.out) / f"{sid}.json"
        sc = self.sidecars.pop(sid, None)
        if sc is not None:  # sidecar first: the JSON's presence marks the recording as complete
            sp = p.with_name(f"{sid}.sidecar.npz")
            tmp = sp.with_name(sp.name + ".tmp")
            tmp.write_bytes(sc.to_bytes())
            tmp.rename(sp)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.out[sid]))
        tmp.rename(p)

    # -- one recording --------------------------------------------------------------------
    def process(self, info):
        shm = _attach(info["shm"])
        audio = np.ndarray((info["n"],), np.float32, shm.buf)
        t0 = time.perf_counter()
        with cf.ThreadPoolExecutor(max_workers=2) as ex:
            fw = None if self.args.diar_only else ex.submit(self.run_whisper, info, audio)
            fd = ex.submit(self.run_diar, info, audio) if self.d else None
            rw = (
                fw.result()
                if fw
                else {
                    "segments": [],
                    "decode_s": 0.0,
                    "words_s": 0.0,
                    "restore_s": 0.0,
                    "n_chunks": 0,
                }
            )
            rd = fd.result() if fd else None
        wall = time.perf_counter() - t0
        sid = Path(info["path"]).stem
        rec = {
            "id": sid,
            "audio_s": info["n"] / SR,
            "wall_s": wall,
            "prep": {k: info[k] for k in ("decode_s", "vad_s")},
            "whisper": {k: v for k, v in rw.items() if k != "segments"},
            "diar": rd["stats"] if rd else None,
            "diar_wall_s": rd["wall_s"] if rd else None,
        }
        from words_payload import to_words_payload

        art = {
            "transcript": rw["segments"],
            "words_sidecar": to_words_payload(rw["segments"]),
            "meta": rec,
        }
        if rd:  # engine artifact: keyed on audio + recipe only; the transcript is joined later (review/76)
            from citypods.diarize_cpu import cluster_summary

            sc = rd["sidecar"]
            art.update(
                {
                    "schema": 1,
                    "engine": sc.recipe["engine"],
                    "recipe": sc.recipe,
                    "model": "sherpa-onnx/pyannote-segmentation-3.0+nemo-titanet-small",
                    "embedding_version": sc.recipe["embedding_version"],
                    "turns": rd["turns"],
                    "clusters": cluster_summary(rd["turns"]),
                    "sidecar": f"{sid}.sidecar.npz",
                }
            )
            self.sidecars[sid] = sc
        else:
            art["turns"] = None
        self.out[sid] = art
        self.pool.submit(
            self._write, sid
        )  # off the TPU driver; tmp+rename so a preemption never leaves a partial file
        del audio
        shm.close()
        import _posixshmem

        _posixshmem.shm_unlink(shm._name)  # noqa: SLF001
        self.tel.emit({"type": "recording_done", **rec})
        return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--telemetry-url", default=os.environ.get("CITYPODS_TELEMETRY_URL"))
    ap.add_argument("--telemetry-interval", type=float, default=10.0)
    ap.add_argument("--vad-workers", type=int, default=2)
    ap.add_argument("--inflight", type=int, default=3)
    ap.add_argument("--post-threads", type=int, default=4)
    ap.add_argument("--no-diar", action="store_true")
    ap.add_argument(
        "--host-gather",
        action="store_true",
        help="CPU threads build embedding inputs (numpy memcpy) instead of a device gather",
    )
    ap.add_argument("--prep-threads", type=int, default=8)
    ap.add_argument(
        "--threshold", type=float, default=1.05, help="clustering threshold (squared distance / 2)"
    )
    ap.add_argument(
        "--diar-only", action="store_true", help="diarization job kind: no Whisper, no VAD"
    )
    ap.add_argument("--no-words", action="store_true")
    ap.add_argument("--chunk-s", type=float, default=30.0)
    ap.add_argument("--min-silence-ms", type=int, default=2000)
    ap.add_argument("--vad-threshold", type=float, default=0.3)
    ap.add_argument("--speech-pad-ms", type=int, default=400)
    ap.add_argument("--dtype", default="bf16", choices=["bf16", "f32"])
    ap.add_argument("--batch", type=int, default=4)
    ap.add_argument("--beams", type=int, default=1)
    ap.add_argument("--max-length", type=int, default=256)
    ap.add_argument("--attn", default="original")
    ap.add_argument("--seg-onnx", default=os.path.expanduser("~/models/seg.onnx"))
    ap.add_argument("--titanet-onnx", default=os.path.expanduser("~/models/titanet.onnx"))
    ap.add_argument("--max-audio-s", type=float, default=7200.0)
    ap.add_argument("--warm", action="store_true", help="process the first file once untimed")
    args = ap.parse_args()

    from telemetry import Telemetry

    tel = Telemetry(args.telemetry_url, interval_s=args.telemetry_interval)
    ctx = mp.get_context("spawn")
    pool = ctx.Pool(args.vad_workers)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    files = [
        f for f in args.audio if not (out_dir / f"{Path(f).stem}.json").exists()
    ]  # resume after preemption
    print(f"TODO {len(files)} of {len(args.audio)} files", flush=True)
    t_start = time.perf_counter()
    W = Worker(args, tel)
    print(f"READY load_s={W.load_s:.1f} warm_shapes_s={W.warm_s:.1f}", flush=True)
    tel.emit({"type": "ready", "load_s": W.load_s})

    # warm: compile everything on the first file, discard
    if args.warm:
        info = pool.apply(
            prepare,
            (
                files[0],
                args.chunk_s,
                args.min_silence_ms,
                args.diar_only,
                args.vad_threshold,
                args.speech_pad_ms,
            ),
        )
        tw = time.perf_counter()
        W.process(info)
        print(f"WARM {time.perf_counter() - tw:.1f}s (compile + first run)", flush=True)
        W.out.clear()

    sem = threading.Semaphore(args.inflight)
    ready: queue.Queue = queue.Queue()

    def feeder():
        futs = []
        for f in files:
            sem.acquire()
            futs.append(
                pool.apply_async(
                    prepare,
                    (
                        f,
                        args.chunk_s,
                        args.min_silence_ms,
                        args.diar_only,
                        args.vad_threshold,
                        args.speech_pad_ms,
                    ),
                )
            )
            ready.put(futs[-1])
        ready.put(None)

    threading.Thread(target=feeder, daemon=True).start()
    t_run = time.perf_counter()
    total_audio, recs = 0.0, []
    last_hb = time.perf_counter()
    while True:
        fut = ready.get()
        if fut is None:
            break
        info = fut.get()
        try:
            rec = W.process(info)
        except Exception as exc:  # noqa: BLE001 - record and continue; the lease/ledger marks it failed
            print(f"FAILED {Path(info['path']).stem}: {type(exc).__name__}: {exc}", flush=True)
            try:
                import _posixshmem

                _posixshmem.shm_unlink(_attach(info["shm"])._name)  # noqa: SLF001
            except Exception:  # noqa: BLE001
                pass
            sem.release()
            continue
        sem.release()
        recs.append(rec)
        total_audio += rec["audio_s"]
        print(
            f"{rec['id']} audio={rec['audio_s']:.0f}s wall={rec['wall_s']:.1f}s "
            f"whisper={rec['whisper']} diar={rec['diar_wall_s']}",
            flush=True,
        )
        if time.perf_counter() - last_hb > args.telemetry_interval:
            tel.emit(
                {
                    "type": "heartbeat",
                    "done": len(recs),
                    "audio_s": total_audio,
                    "x_realtime": total_audio / (time.perf_counter() - t_run),
                }
            )
            last_hb = time.perf_counter()
    run_s = time.perf_counter() - t_run
    pool.close()
    W.pool.shutdown(wait=True)
    t_w = time.perf_counter()
    summary = {
        "files": len(recs),
        "audio_s": total_audio,
        "run_s": run_s,
        "x_realtime": total_audio / run_s,
        "load_s": W.load_s,
        "warm_s": W.warm_s,
        "write_s": time.perf_counter() - t_w,
        "telemetry": tel.close(),
        "args": vars(args),
    }
    (out_dir / "_summary.json").write_text(json.dumps(summary, indent=1))
    print("SUMMARY", json.dumps({k: v for k, v in summary.items() if k != "args"}), flush=True)


if __name__ == "__main__":
    main()
