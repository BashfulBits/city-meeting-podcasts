### Changed

- **Provider chapter titles are now generated (GH#2859).** `provider_chapter_titles_enabled` is
  on, and the `chapter-titles` workflow runs every two hours, fired by the dispatch Worker with a
  GitHub schedule fallback. Titles are stored but not yet served (review/62 §14.20).

### Added

- **Chapter-title grounding monitor (GH#2859).** When the lane rejects an answer only because a
  capitalised word is not in the agenda, it also records, in shadow, whether a Title Case rule
  would accept it. After each run the workflow keeps one GitHub issue with the counts, examples
  and a recommendation on enabling the rule. Served titles do not use it (review/62 §14.20).
