- **The TPU dispatcher also runs diarization.** One Spot VM works on `transcript-diarize` next to
  the two for transcription, which are offered capacity and budget first. A preempted VM's
  spending is no longer counted twice (review/72 §16).
- **TPU VMs still set up when Google's Ubuntu mirrors are down.** Setup falls back to Ubuntu's main
  archive.
