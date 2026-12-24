- **TPU transcription turned on (GH#3334).** `transcript-asr` is listed under `gcp-tpu`, in the same
  change as recipe v6 and beam 1.
- **Unattended TPU dispatcher.** `tpu-dispatch.yml` keeps at most one Spot v5e VM transcribing,
  which deletes itself when done, and records each VM in a run log. Off until the repository
  variable `TPU_DISPATCH_ENABLED` is `true`.
