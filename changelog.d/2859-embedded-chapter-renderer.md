### Added

- One chapter renderer for MP3 episodes behind `embedded_chapter_overlays_enabled` (default off,
  review/62 §13.5, GH#2859): ID3 chapters in the C4 layout, a titled-only JSON sidecar and an
  agenda-only `H:MM:SS Title` TOC in the episode notes, all from one stored chapter plan.
- Encode gate: an episode is transcoded to MP3 only once every chapter has an LLM short title of
  45 characters or fewer; pending and provider-fallback episodes keep their M4A. Counts are on
  `/admin/status`. A title reset gets one ID3 tag rewrite, no re-encode.

### Fixed

- Audio feed `<enclosure length>` carries the hosted object's recorded byte size instead of `0`.
