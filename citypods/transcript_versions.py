"""Pipeline versions shared by transcript ingestion and work-queue classification."""

from __future__ import annotations

# WhisperX replaces stable-ts for computed provider alignment. The new recipe applies to every
# provider source format, so all prior provider-align artifacts are gradually regenerated.
# Version 5 corrected the worker recipe to use the configured WhisperX CTC model rather than the
# faster-whisper transcription model. Version 6 preserved coarse provider timing windows through
# the process-local backend. Version 7 expands the safe CTC section envelope to approximately 4 GiB.
PROVIDER_ALIGN_PIPELINE_VERSION = "7"

# Fresh (faster-whisper) ASR. Bumped "3"->"4", 2026-12: no cross-segment conditioning (one bad
# segment could silently drop ~30 s), meeting vocabulary as hotwords, long-dead-air VAD,
# per-window language detection (review/67 §5.9-5.10). Transcripts from older versions stay
# served; workers replace them only once no untranscribed episode is waiting (review/67 §7.6).
# Provider-native and provider-aligned transcripts carry their own versions.
#
# "4"->"5", 2026-12: the GPU (batched) decode path gets VAD threshold 0.3. Its default VAD dropped
# stretches of clear speech (review/67 §5.12). Finished v3 and v4 transcripts are refreshed after
# the untranscribed backlog, newest first (review/67 §7.6); the CPU decode itself is unchanged.
#
# "5"->"6": greedy decoding (beam 1) for every worker, with the Google TPU worker taking
# transcripts at the same time (review/72 §14, review/73 §4.5, GH#3334). On the 109 human gold
# windows beam 1 scored 4.03% WER against 4.41% for beam 5 and cut T4 generation time about 9-10%.
# `beam_size` is part of the recipe hash, so this is one change for every lane. Finished v5
# transcripts are replaced after the untranscribed backlog, newest first (review/67 §7.6).
ASR_PIPELINE_VERSION = "6"
