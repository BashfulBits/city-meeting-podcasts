- **Worker (`authorizeRetry`).** Apply route-level `own_rpd`, `own_tpd`, `own_tpm`, `own_rpm`, and
  `unknown_429` quota/backoff feedback even when a job has already spent `MAX_429_RETRIES` (for
  example after earlier 503 retries). Previously any job with `attempts >= 2` exited early before
  blocking the route, leaving `gemini_3_8_flash_primary` to take 17 `own_rpd` 429s before 08:00
  UTC on 2027-01-01 and skipping `Retry-After` backoff on `orcarouter_zai_glm_5_3_flash_free`
  (`attempts >= 2`). `payment_required` remains owned by `completeBatch` so its streak is not
  incremented twice.
