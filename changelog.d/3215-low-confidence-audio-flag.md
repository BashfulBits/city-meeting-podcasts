- **Unintelligible audio is flagged by word confidence (GH#3215).** The stored-transcript audit
  (`asr-audit.yml`) now scores each ASR transcript in 60 s windows and flags stretches whose mean
  word probability is below 0.7, in the report, the log counts and the audit ledger (`lc`).
  It flags only and changes nothing. Transcripts already audited are re-scored from their word
  sidecar without a re-decode. Details in review/67 §5.14.
