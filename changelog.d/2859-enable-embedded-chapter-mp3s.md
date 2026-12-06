### Changed
- **Chaptered MP3 production on, serving off (GH#2859, review/62 §13.5 step (e)):**
  `embedded_chapter_overlays_enabled: true` with `embedded_chapters_per_run: 25`. The audio lane
  now encodes finished episodes, newest first, to 96 kbps mono MP3 with ID3 chapters and slide
  art. `reference_chapter_overlays_enabled` stays unset, so feeds keep serving the M4A.
