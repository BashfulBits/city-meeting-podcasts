- **Raised `nvidia_z_ai_glm_5_3_flash` output limit from `4096` to `32768`.** The `4096` value
  was a stale lower bound from 2026-11-23 (#2818) that caused a live `judge:adjudicator`
  `output_budget_exhausted` failure (`4095` reasoning tokens) on 2027-01-02. PR #3922 already
  proved `32768` streamed output tokens succeed through AI Gateway (`456.53 s`, `2.80 MB SSE`).
  The limit stays below `MOMENTS_OUTPUT_TOKEN_BUDGET` (`36864`) so `r6-moments` is not admitted
  before a larger streamed test. No pipeline-version change and no backfill.
