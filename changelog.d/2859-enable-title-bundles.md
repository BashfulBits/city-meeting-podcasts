- **Enable bundled chapter-title requests** (`provider_chapter_titles_bundle_meetings`): the
  chapter-titles stage now packs several meetings' new title jobs for one model into one request
  instead of one job per meeting, as measured in review/62 §14.21 (4.3x fewer calls on the eval
  set, test rubric 4.747 → 4.787). Only new work is packed; a stored answer is applied as it
  stands, and a bundle of one stays the single-meeting job it was. Prompt, rubric, chain and
  stored-answer formats are unchanged, so nothing re-extracts and no served title changes; the
  4,865 single-meeting deferred records already in the registry are not batched retroactively.
