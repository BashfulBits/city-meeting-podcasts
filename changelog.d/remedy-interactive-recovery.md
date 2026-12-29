- **Recover timed-out interactive remedy classifications.** Before classifying unexpected bodies,
  the interactive script stores the exact batch evidence and workflow context under
  `state/remedy/interactive-recovery/`. A scheduled recovery workflow resumes one ready request
  when its deferred registry entry already holds a completed result (never resubmitting a pending
  job), reuses the cached classification through the original apply and PR flow, and removes the
  request only after a successful pass or a terminal invalid result.
