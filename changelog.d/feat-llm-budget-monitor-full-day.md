### Changed

- **LLM budget monitor: a whole day.** The monitor now reports the previous UTC day instead of the
  few hours GitHub's late cron start happened to cover. `/v2/stats?detail=1` takes `utc_day`.
