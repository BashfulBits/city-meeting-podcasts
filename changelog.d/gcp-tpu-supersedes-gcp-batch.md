- **The Google TPU worker replaces the `gcp-batch` GPU campaign (docs).** `review/72` (Whisper and
  diarization on Spot TPU) is now in the repository and records `gcp-tpu` as the Google Cloud path,
  because it is cheaper per audio-hour. `review/67` is marked superseded (the campaign never ran);
  its decode recipe, transcript audit and refresh policy stay in force. The TPU worker is not
  running yet, and no code or production behaviour changes (GH#3334).
