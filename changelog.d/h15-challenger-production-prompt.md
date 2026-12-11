- **H15 review challenger now uses production's ASR prompt.** `_generate_asr_challenger_candidate`
  passes the same `asr_initial_prompt(author, body, title)` as the ASR stage instead of `None`, and
  the challenger recipe id includes a short prompt hash so samples with different prompts do not
  share a recipe. Review-only: no `ASR_PIPELINE_VERSION`, artifact, or routing change. Earlier
  unprompted H15 results remain historical evidence, not a like-for-like comparison.
