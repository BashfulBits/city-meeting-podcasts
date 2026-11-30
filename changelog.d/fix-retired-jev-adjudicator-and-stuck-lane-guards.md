- **Retire the stood-down JEV adjudicator from `remedy:p3`.** BeatAPI withdrew free
  `typesafe/jev-1.13` on 2026-11-05 and its only route has been paused (`rpd: 0`) since review/58
  WP3a. A paused route is never paced and `_reconcileUnroutableJobs` deliberately refuses to fail a
  job that merely waits, so every P3 job indexed under it sat `queued` forever. The lane and both P3
  role plans now name `gemini/gemini-decision-1` (route `gemini_decision_1_primary`) for the
  adjudicator slot, through `DecisionBackend`. The slot keeps its `jev` role key so stored
  observations and role-plan fingerprints stay readable; schema-1 observation bindings are frozen to
  the JEV-era route on purpose. P3 stays closed until `config/remedy.yml` admits the new route.
- **Lane consistency now fails on a model with no live route.** `tests/test_llm_lanes.py` no longer
  allow-lists stood-down lane models (`_STOOD_DOWN_LANE_MODELS` is gone): a lane model must resolve
  to at least one route with `rpd != 0`, and the check reads the committed config rather than the
  process-cached registry. This is what kept JEV green while it stranded jobs.
- **Chapter titles retire pending jobs whose model left the lane.** `ProviderChapterTitlesStage`
  drops (and cancels) a stored pending entry pinned to a model no longer in the lane's chain, so the
  episode re-plans that chapter on the current chain instead of waiting forever on a handle the
  Worker only validates at admission. Mirrors the retirement chapter-agenda, chapter-locator and the
  judge lanes already perform.
- **Fix judge test isolation.** `tests/test_judging.py` installs its mechanics lanes through a
  per-test fixture instead of mutating the shared cached registry at import, which lost the patch
  (or leaked it into other modules) whenever `tests/test_llm_lanes.py` cleared the lane cache.
