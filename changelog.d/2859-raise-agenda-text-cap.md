### Changed
- **Raise agenda text safety cap (GH#2859):** Raised `AGENDA_TEXT_MAX_CHARS` and
  `MAX_TEXT_CHARS` from `50_000` / `1_000_000` to `3_000_000` (~3× the longest 951-page packets in
  the catalog), re-extracting only previously truncated/50k-capped agendas while bounding
  `episode_tag_inputs` to `100_000` chars for non-chaptered episodes.
