# 66 — Apple Silicon (M-series) asymmetric diarization supervisor and MLX ASR worker

Status: **L0 — post-1.0 backlog; no implementation planned.** Moved from
[GH#2649](https://github.com/BashfulBits/city-meeting-podcasts/issues/2649) on 2026-11-30 so the
design lives in the repo; the issue is closed. Implements the self-hosted Mac Mini execution backend
envisioned in [review/11](11-technical-design-roadmap.md) §5.1 and
[review/12](12-hardening-and-efficiency.md) §H14 as a compute adapter against the locked
`InferenceJob` interface. Reopen (or file a new issue) when ASR/diarization throughput or cost on
GitHub Actions becomes the binding constraint. Everything below is the original issue text.

**Update 2026-12-10:** #2649 is reopened to add transcription capacity. CTranslate2 4.9.0 added an
experimental Apple GPU backend (`device="mps"`), so ASR can use faster-whisper with the same
settings as the other workers instead of MLX Whisper; the MLX parts below are superseded. A smoke
test on an M1 Max ran about 7x real time sequential and 15x batched on a short clip. **It is not
reliable yet:** with ctranslate2 4.9.2, longer files crash intermittently with `IndexError: vector`
inside `generate` (6 h batched failed every time; 1 h sequential failed 5 of 6; 1 h batched
passed 4 of 4), with or without language detection. Accuracy is not checked. The current plan and
settings are in the issue; diarization and the supervisor design still stand.

**Apple-native ports (same day):** the crash is specific to CTranslate2. MLX Whisper ran stably
(4.0 GB, 24x real time on 1 h with its cache capped) and Argmax's Core ML Whisper and speaker
separation ran too (about 1.9 GB and 1.6 GB). Their accuracy against `evals/asr-gold/` is
unchecked. Numbers are in #2649.

---

## Summary

Design and implementation guide for a self-hosted Apple Silicon (M-series / Mac Mini 24GB) inference worker. The worker runs local transcription (MLX Whisper `large-v3-turbo` on Apple Silicon Metal GPU) concurrently with speaker diarization (`sherpa-onnx` on CPU) using an asymmetric, dynamic two-tier supervisor architecture.

This implements the self-hosted Mac Mini execution backend envisioned in `review/11 §5.1` and `review/12 §H14` as a post-1.0 compute adapter against the locked `InferenceJob` (`task="transcribe" | "diarize"`) interface.

---

## Architectural Concept

Apple Silicon features heterogeneous CPU clusters (e.g. 6 Efficiency cores + 4–6 Performance/Super cores) and unified memory shared between CPU and Metal GPU. To allow continuous 24/7 background audio processing without impacting interactive desktop use (UI stutters, compilation, window server latency):

```
                                  [ Inference Job Queue ]
                                             │
                       ┌─────────────────────┴─────────────────────┐
                       ▼                                           ▼
            [ E-Core Steady Pool ]                      [ P-Core Booster Pool ]
            • QoS: Background (taskpolicy)              • QoS: Default
            • 2–3 workers × 1–2 threads                 • 2 workers × 2 threads
            • Run State: 24/7 Continuous                • Run State: SIGSTOP / SIGCONT
                       │                                           │
                       ▼                                           ▼
             ~14×–17× Real-time                          ~25×–30× Real-time
                                                                   ▲
                                                                   │ (Auto Pause / Resume)
                                                         [ Idle Watcher Daemon ]
                                                         CGEventSource + IOPMAssertion
```

1. **Steady Background Worker Pool (E-Cores):**
   - Runs continuously under Darwin `QOS_CLASS_BACKGROUND` (`taskpolicy -c background`).
   - The Darwin kernel schedules these predominantly onto the E-core cluster at lower clock and I/O priority, ensuring zero interference with interactive desktop tasks.
2. **Opportunistic Booster Worker Pool (P-Cores):**
   - Operates only when the user is away from the machine.
   - Throttled via kernel signals (`SIGSTOP` on user input; `SIGCONT` when idle > threshold, e.g. 90–120s).
   - Zero teardown overhead: models remain resident in unified RAM, resuming with zero warmup latency.
3. **Concurrent GPU ASR (MLX Whisper):**
   - Transcribes audio on the Metal GPU via MLX `large-v3-turbo` while CPU cores handle diarization.

---

## Key Technical Requirements & Guardrails

### 1. Process-Group Signaling (`os.killpg`)
- `sherpa-onnx` and audio preflight stages spawn child processes (e.g., `ffmpeg` for 16kHz audio normalization/decoding).
- Sending `SIGSTOP` to only the Python parent PID leaves child subprocesses running unthrottled on P-cores.
- **Requirement:** Workers must call `os.setpgrp()` on spawn; the supervisor must signal the entire process group: `os.killpg(os.getpgid(p_worker.pid), signal.SIGSTOP)`.

### 2. Thread Sizing vs. Process Concurrency (`review/31 §A.4`)
- Profiling on `pyannote-segmentation-3.0` + `titanet-small` demonstrates that setting 4–6 threads on a single ONNX session produces diminishing or negative returns due to thread synchronization overhead on small models.
- **Requirement:** Sizing must prioritize process concurrency over per-job thread counts:
  - E-core pool: 2 to 3 workers with `num_threads=1` or `2` (rather than 1 worker with 6 threads).
  - P-core pool: 2 workers with `num_threads=2`.

### 3. Unified Memory (UMA) & Peak RSS Gating
- 24GB Unified Memory is shared between macOS (~4–6GB), MLX Whisper (~3GB), and Sherpa-ONNX.
- From `review/31 §A.4`: Sherpa-ONNX peak RSS scales as `≈350MB base + ≈650MB per audio-hour`.
- A 4-hour meeting consumes ~3GB RSS; two concurrent 6-hour meetings consume ~8.5GB.
- **Requirement:** Must enforce the `MemoryReservation` predicted-peak-RSS model with best-fit-decreasing admission (`citypods/diarize.py`) to prevent exceeding ~16GB total worker RSS and triggering swap thrashing or Jetsam kills.

### 4. macOS Power & Sleep Management
- If the Mac Mini enters system sleep during idle periods, all background processing stalls.
- **Requirement:** The supervisor must hold a macOS power assertion (`IOPMAssertionCreateWithName(kIOPMAssertPreventUserIdleSystemSleep)`) so the system stays awake for background work while allowing display sleep.
- Must filter false-positive idle states (e.g. video playback, active audio output, or conferencing).

### 5. Lease & Lock Safety
- If a booster worker is `SIGSTOP`'d while holding an advisory file lock, SQLite write lock, or `work.json` lease, other workers could deadlock or fail lease reconciliation.
- **Requirement:** The booster worker must either yield gracefully at chunk/job boundaries or acquire short-lived, freeze-aware leases. A lease expires on its own, but it cannot release an advisory file lock or SQLite write lock held across a `SIGSTOP`; the worker must release any such lock before it is suspended (CodeRabbit review note, 2026-11-30).

---

## Phasing & Delivery Roadmap

- **Phase:** Post-1.0 Compute Infrastructure (following Phase H and Phase R 1.0 lock).
- **Location:** `workers/mac-mini-worker/` or a specialized `citypods.compute` backend adapter.
- **Related Specs:**
  - `review/11 §5.1` (Execution backend architecture & post-1.0 Mac-mini runner)
  - `review/12 §H14` (External worker adapters & compute dispatch)
  - `review/31 §A.4` (Sherpa-ONNX concurrency, per-job thread optimum, and memory model)


