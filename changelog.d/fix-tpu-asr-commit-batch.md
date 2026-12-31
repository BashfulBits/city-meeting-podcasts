- **TPU transcription commits records once per run.** Each commit rewrites the whole
  `episodes.json` of every source in the batch, about 12 files per 32 transcripts, and Google
  bills the upload. The batch is now 128 records or 3 hours, which covers one worker run. A
  preempted VM loses no transcripts: they are already stored and the next run adopts them.
