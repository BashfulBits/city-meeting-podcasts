- **The `chapter-titles` lane now saves its work mid-run.** It was missing from the lane
  checkpoint set (`tag`, `diarize`, `speaker-identity`, `judge`), so a run killed by GitHub's step
  timeout kept nothing: every run since generation went on ended cancelled or timed out and no
  title was ever stored, while the deferred sweep completed the jobs. The stage now works in
  chunks of 200 meetings, newest first, the run checkpoints between chunks, and once the stop
  signal is up the remaining chunks wait for the next run (GH#2859, review/62 §14.20).
