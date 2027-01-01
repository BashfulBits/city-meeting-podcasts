- **Judging (`_count_superseded_outstanding`).** Drop settled (`JobResult` or missing) `pending`
  markers for superseded subjects while keeping queued (`JobHandle`), unreadable, retired-role,
  and empty-recipe markers. Previously orphaned markers stayed in `episodes.json` forever after
  producers such as `r6-moments` regenerated candidates with new `subject_id`s (found 2027-01-01
  while diagnosing `review/79` row 39).
