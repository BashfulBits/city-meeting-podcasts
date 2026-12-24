- **ASR recipe v6: greedy decoding (beam 1) for every worker (GH#3334; held for the TPU cutover).**
  `defaults.asr_beam_size` goes from 5 to 1 and `ASR_PIPELINE_VERSION` from "5" to "6". On the 109
  human gold windows beam 1 scored 4.03% WER against 4.41% and cut T4 generation time about 9-10%
  (review/73 §4.5). Kaggle and Modal take the beam from this one setting, so both move with it;
  Modal redeploys on the config change. **Backfill:** stored v5 fresh-ASR transcripts are
  invalidated gradually, not at once. The work queue marks them `refresh`, workers replace them
  only after every untranscribed episode has been offered a claim, newest first, inside each
  backend's budget, and the old transcript stays served until replaced
  (`defaults.asr_refresh_stale_transcripts: false` turns that off). About 14,936 transcripts
  (about 18,500 audio-hours) were stored at the 2026-12-06 snapshot. Kaggle dispatch follows the
  same phases as the other pull workers (#3336), so it refreshes too. This lands together with the
  Google TPU transcription route and the retirement of `gcp-batch`; do not merge it alone.
