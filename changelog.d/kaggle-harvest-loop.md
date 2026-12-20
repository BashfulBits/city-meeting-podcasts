- **Kaggle canary harvest loop finishes (review/73 §8).** `kaggle-harvest` now keeps its adoption
  log lines on stderr, so stdout is only the JSON summary. The canary's "harvest until done" step
  read that file, failed to parse it on the pass where the run finished, and then waited for
  `runs == harvested_runs` with `runs >= 1`, which can never hold again once the run leaves the
  active list; it would have polled for the full 170 passes. It now stops when nothing is pending.
