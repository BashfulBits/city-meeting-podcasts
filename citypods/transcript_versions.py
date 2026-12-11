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
ASR_PIPELINE_VERSION = "4"
