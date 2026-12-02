- **Provider chapter titles: length per surface, absolute rubric and `titles-v2` eval (GH#2859).**
  review/62 §14 records two lengths: the short title (at most 45 characters; five words is advice
  only) for ID3 chapters, the JSON sidecar and description timestamps, and the standard title for
  the website. New `citypods/chapter_title_rubric.py` scores a served title 0-5 (grounded, specific,
  readable, detailed, fits), with the short title as the primary surface; the eval harness gains
  `--prompt`, `--tag`, `rubric`, `rubric-chain` and `rubric-round`. The `titles-v2` prompt was
  compared with `titles-v1` on the dev split. Particle 1 is no longer free, so the frozen chain and
  the `chapter-titles` lane's `models` are re-frozen as GLM 5.3 flash (`low`) then Nemotron (§14.9);
  `chain` now applies the locator cross-check and takes `--tag`. A short-title ranking round (r3,
  `export-round --judge short`, phone-friendly ranking page) preferred GLM `titles-v2` over GLM
  `titles-v1` 19-7 and showed the rubric does not separate models on the short title (§14.10). A
  draft `titles-v2c` (v2 without the neighbour-matching line) removed v2's one-item shifts on dev
  and gave the best GLM → Nemotron chain (§14.11); Nemotron's prompt makes no difference inside that
  chain (§14.12). To meet the maintainer's no-fallback-over-45-characters requirement, a new
  item-window tier (`citypods/chapter_title_window.py`, harness variant `w`) titles each chapter
  from a deterministic agenda window with a title-only prompt; on dev the four-tier chain gives
  every chapter an LLM title of at most 45 characters with no wrong item (§14.13). A ranking
  round (r4) found the window titles at least as good as GLM v2c's; `score-round` now splits
  head-to-head counts by how different the two titles are (§14.14). The default-off
  `chapter-titles` lane is now window-first: it sends only each chapter's item text and checks the
  titles against it, with no meeting-level stage (§14.15). Four more free models ran the window
  prompt on dev; none beats GLM, and MiniMax M3.1 flash is the measured standby (§14.16).
  None of it is adopted yet. The sealed test run of the window-first chain gave no wrong items
  and an app score of 4.653, with GLM titling 71 of 75 chapters (§14.17). MiniMax M3.1 flash is
  now the lane's third model, after GLM and Nemotron (§14.18). The window check now accepts
  common abbreviations, spelled-out numbers and acronyms the agenda spells out, so GLM titles
  every eval chapter; a chapter every model fails is encoded with the provider's title in
  headline case, cut to 45 characters, instead of keeping the whole episode off MP3 (§14.19).
  Every flag stays default off; nothing deployed.
- **Fixed:** the provider chapter-title evidence check treats typographic dashes (U+2010-U+2014,
  U+2212) as hyphens, so agendas that number items with them no longer fail every model.
