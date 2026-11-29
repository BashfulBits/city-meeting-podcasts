- **Review/62 agenda-grounded provider chapter titles (design + eval).** A frozen title-eval set
  (`evals/chapter-titles/`: dev split, sealed test split, gold agenda anchors, and an exploratory
  Denton County backup-document supplement) and an offline harness
  (`scripts/eval_chapter_titles.py`). The harness compares five variants across free-tier models,
  with deterministic validators, separate route-failure accounting, checkpointed resumable runs,
  eval-only in-process route overrides (`--route`, `--request-param`, e.g. to turn reasoning
  down) and blind ranking rounds. The frozen design is variant d with a per-chapter fallback chain
  (Particle → Nemotron → GLM); the provider title is kept only when every model fails a chapter.
  It was run once on the sealed test split. No production behavior, route, pipeline version or
  audio changes.
