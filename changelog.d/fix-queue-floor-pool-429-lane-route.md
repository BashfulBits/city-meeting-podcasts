- **A daily 429 moments after the day reset no longer spends a shared provider pool for 24 h.**
  `own_rpd` raised the route counter to the pool size and blocked until the next midnight, so one
  OrcaRouter request already in flight when 2026-11-30 rolled (answered at 00:00:00.5 UTC) opened
  the new day at `rpd_count 800/800` after 12 claims and stood down GLM, DeepSeek V4 Flash and HY3
  for the day. A daily 429 inside the first ten minutes of a reset is now treated as the previous
  window's answer: bounded retry, ledger untouched. A later daily 429 still spends the pool.
- **The NVIDIA GLM 5.3 Flash route is reachable.** `nvidia_z_ai_glm_5_3_flash` had no `model_key`,
  so it compiled under `z-ai/glm-5.3-flash` while every lane names `zai/glm-5.3-flash`; the route
  was present, free and unusable. It now compiles under the lane model, giving `judge:adjudicator`
  and `topic-tags:tagger` a third GLM leg, and a test fails any compiled route that no model's
  route list contains. `chapter-titles`, which spelled GLM with the NVIDIA route's key, now names
  the canonical model; it is disabled, and its GLM attempts can reach the other routes (see
  `review/62`). One compiled consequence: the two stood-down BeatAPI GLM routes no longer borrow
  OrcaRouter's `json_object` (a model-level method applies only when every route on that model
  agrees), so they fall back to BeatAPI's provider default `prompt_only`. Both are at `rpd: 0`, so
  nothing live changes; re-verify the method before either is served again.
- **Queued jobs whose lane dropped their model are retired.** 26 `judge:sibling` Gemma jobs dated
  from before 2026-11-13, when the lane removed Gemma; ingress would reject them today, but the
  model still has live catalog routes, so the unroutable sweep left them alone and no claim could
  spend the lane's budget on them. `_reconcileRetiredLaneModels` now fails them
  (`terminal_reason: retired_lane_model`, hourly, one 500-row page) so the producer rebuilds the
  work under Nemotron/Qwen.
- **A job whose every route refuses it is retired after a week instead of waiting forever.** The
  retirement above covers a lane that dropped the job's model; the other way a row was immortal on
  2026-11-30 (the `chapter-locator` rows on `deepseek/deepseek-v4-flash`, OrcaRouter blocked and the
  only BeatAPI leg cooling) is a job whose lane is intact but whose every route is blocked, cooling
  or at its daily cap. Nothing failed it and no producer re-planned it, so it held a lookahead slot
  indefinitely. The claim now fails such a job (`terminal_reason: route_stranded`) once every route
  it fits has refused it for `ROUTE_STRAND_AFTER_SECONDS` (604800, one week; `0` disables). The
  interval is tracked per job (`jobs.stranded_since`) from the first claim that observed the
  refusal and cleared by any claim that can route the job again, so it measures continuous refusal
  rather than queue age: a job that spent a week behind real work and only then saw its routes
  reach the day's cap is left queued, never failed for the backlog. A route hidden by an operator
  pause is not a refusal either (every pause expires within the hour). The check reuses the routes
  and gates the claim has already computed, so it reads no extra rows; a model the capacity ranking
  drops entirely (every route at cap) is probed at the head of its queue on an hourly cadence.
