### Changed

- **Fresh ASR now gets the meeting's names, and ships with measured decode settings.** The same
  `ASR_PIPELINE_VERSION` 4 bump also changes `asr.transcribe()` to:
  - send the latest prior minutes roster and capitalized agenda terms (no title or body) as
    `hotwords` (at most 200 tokens). `initial_prompt` only reached the first 30 s once
    conditioning was off. The external GPU worker previously sent no prompt at all;
  - run VAD with threshold 0.3 and 20 s padding, which removes long dead air, hold music and
    closed-session hum without cutting speech in testing;
  - set `hallucination_silence_threshold=2.0`;
  - detect language per window (`multilingual=True`), so Spanish is not silently translated.
- **Evidence.** Measured on 109 human-transcribed 30 s windows from 42 sources: WER 4.42% → 4.23%,
  no
  unpunctuated windows (was 10), name recall 89.0% → 91.1%. 35 Spanish windows showed no
  translation. `large-v3`, batched decoding, VAD defaults and longer name lists were rejected.
- **Limits.** Hotwords are skipped for distil models. Agenda and roster text is not part of the
  ASR spec hash.
- **Dependencies.** `faster-whisper` floor raised to 1.2. A public-domain word list
  (`words_web2.txt.gz`, 0.75 MB)
  is bundled to tell names from ordinary words.
