### Added

- **Several meetings in one title request (default off).** `provider_chapter_titles_bundle_meetings`
  packs the new `chapter-titles` jobs of up to 30 chapters from several meetings of one city into a
  single request per model, instead of one job per meeting. On the eval set, GLM 5.3 flash used 8
  calls instead of 35 for 223 chapters: test rubric 4.747 to 4.787, dev 4.777 to 4.723 without the
  count note; dev with the note is not measured (review/62 §14.21). A bundle
  states its chapter count and asks for exactly that many answers; a chapter it leaves out goes to
  the next model like any failed chapter. A queued bundle is followed by its recipe and its stored
  answer is applied to each meeting; a bundle the registry lost is asked again. The eval harness
  takes `--bundle-chapters N`.
