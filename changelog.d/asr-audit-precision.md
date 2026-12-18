- **ASR audit flags only real loops.** The audit now treats a phrase repeated 10 or more times as a
  batched-decode loop (it flagged real speech at 4), drops a loop the sequential decoder finds no
  speech in, decodes windows straight from the hosted audio, and stops at a time budget.
