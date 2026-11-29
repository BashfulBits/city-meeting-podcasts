- **Review/62 agenda-grounded provider chapter titles: default-off overlay (GH#2859).** A new
  `chapter-titles` lane (`enrich --lane chapter-titles`, manual-dispatch workflow) writes
  validated agenda-grounded titles into a new lane-owned record block,
  `provider_chapter_titles`.
  - **Per-chapter chain.** Each job is pinned to one model of the chain Particle 1 → Nemotron 3.5
    Super VL (thinking off) → GLM 5.3 flash (low reasoning). A chapter that fails a mechanical
    check, or the new locator item cross-check, is asked again of the next model. It keeps its
    provider title only when all three fail.
  - **Two flags, both off.** Generation is gated by the new `provider_chapter_titles_enabled`.
    Serving reuses `reference_chapter_overlays_enabled`: the standard title goes to the chapters
    JSON and the meeting page, never to audio.
  - **Reasoning settings** are declared on the Nemotron and GLM routes and chosen only by this
    lane. The Kilo Nemotron setting is unverified.
  - **Reservations re-split.** The lane reserves ratio 25 (about 700 jobs/day), so every other
    non-live lane's reservation shrinks by about 15%. With the flag off, nothing is queued.
  - **Unchanged:** audio, pipeline versions and served output.
