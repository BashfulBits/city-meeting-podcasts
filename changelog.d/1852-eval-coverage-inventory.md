- **Per-task LLM evaluation coverage inventory (GH#1852).** `evals/coverage.yml` maps every
  `llm_lanes` purpose to a committed evaluation directory or a dated exemption, and
  `tests/test_eval_coverage.py` fails a lane with neither. `review/11` now carries the
  provenance-checked inventory and prioritized gap list: `chapter-agenda` is complete,
  `chapter-locator`, the three `judge:*` roles and `remedy:p3` are partial, and
  `topic-tags:tagger`, `r6-moments` and `interactive-classify` have no set yet. No shared
  runner, new eval set, model call, lane edit or pipeline-version change.
