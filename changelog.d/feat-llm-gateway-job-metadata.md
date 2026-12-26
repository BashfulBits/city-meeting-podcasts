### Added

- **LLM dispatch: gateway logs name the job.** Calls through AI Gateway now carry
  `cf-aig-metadata` with the job id, purpose and attempt, so a logged failure can be traced to its
  job.
