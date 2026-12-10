### Changed

- **Chapter titles: whole agenda items (GH#2859, review/62 §14.31).** A chapter's agenda window
  now stops at the next agenda line any chapter of the meeting points at (meetings take items out
  of order), is no longer cut at 12 lines or 1,500 characters (12,000 as a safety bound), and
  covers every item of a multi-item chapter ("Items 55 - 60").

### Added

- **Transcript-title eval (review/62 §14.32).** `scripts/eval_chapter_title_transcript.py` and a
  42-chapter set: the model chain titled 41. The tier stays off. The title eval gains
  `--route-max`, which sends the route's output limit as the lane does.
