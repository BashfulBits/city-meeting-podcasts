### Added
- **Chapter-title source counts on `/admin/status` (GH#2859, review/62 §14.30 item 6):**
  `embedded_chapters.title_gate` records where each chapter's short title came from, and
  `status_counts()["chapter_titles"]` reports per-chapter counts (`llm`, `position_only`,
  `provider_fallback`, `abstained`, `invalid_short`) with fallback and position-only shares over
  finished episodes, so a title-quality regression shows even while episodes still finish.
