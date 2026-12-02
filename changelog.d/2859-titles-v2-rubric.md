- **Provider chapter titles: length per surface, absolute rubric and `titles-v2` eval (GH#2859).**
  review/62 §14 records two lengths: the short title (at most 45 characters; five words is advice
  only) for ID3 chapters, the JSON sidecar and description timestamps, and the standard title for
  the website. New `citypods/chapter_title_rubric.py` scores a served title 0-5 (grounded, specific,
  readable, detailed, fits), with the short title as the primary surface; the eval harness gains
  `--prompt`, `--tag`, `rubric`, `rubric-chain` and `rubric-round`. The `titles-v2` prompt was
  compared with `titles-v1` on the dev split only and is not adopted (no better than `titles-v1` for
  Nemotron, mixed for GLM). Particle 1 is no longer free; on dev, GLM 5.3 flash (`low`, OrcaRouter)
  then Nemotron is within 0.01 of the old frozen chain. The sealed test split was not run.
  Default off; no config, flag or route change.
- **Fixed:** the provider chapter-title evidence check treats typographic dashes (U+2010-U+2014,
  U+2212) as hyphens, so agendas that number items with them no longer fail every model.
