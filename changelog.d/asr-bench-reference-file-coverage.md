- **`asr-bench` can score a gold/held-out reference and reports coverage.** `citypods asr-bench`
  gains `--reference-file PATH` (score against a supplied reference/gold text instead of the
  episode's stored provider transcript — required for any gold gate, since a city transcript often
  does not exist) and two new per-row columns: `Cov` (hypothesis words / reference words) and `TS`
  (share of the audio timeline carrying a timed cue). Both are diagnostic-only: no decoding,
  artifact, or pipeline-version change. The columns make a batching comparison show what a WER-only
  table hides — the batched VAD path times more of the meeting while emitting fewer words.
  `--vtt-dir DIR` additionally writes the VTT each run produced (`<model>-b<batch>.vtt`), so a
  later, independent judge can score the exact cue text a config emitted instead of re-running
  the benchmark to recover it.
