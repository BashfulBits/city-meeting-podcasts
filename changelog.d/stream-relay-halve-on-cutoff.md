### Fixed
- **Halve stream relay batches on cut-off responses.** When the Worker cuts off a multi-segment
  batch mid-response (for example after hitting the 10 ms CPU limit), `download_stream` now halves
  the batch size immediately down to 1 segment instead of retrying the same failing batch size
  three times. Single-segment cutoffs still retry up to three times before failing.
