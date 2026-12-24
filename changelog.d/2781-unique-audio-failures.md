- **Audio failures are counted once per recording.** `deferred-audio` and `dead-audio` counted a
  recording held by two sources twice (the same 38 Austin recordings made up most of #2781). The
  issue now links example recordings for each error code, and a publisher answering HTTP 5xx is
  stored as `source-http-<status>` instead of `error`. No stored data change; old records keep
  their code until their next attempt.
