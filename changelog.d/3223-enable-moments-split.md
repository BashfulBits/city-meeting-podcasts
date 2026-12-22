- **Moments split enabled for oversize packets (GH#3223).** The moments workflow now sets
  `CITYPODS_MOMENTS_SPLIT=1`; only packets that fit no usable primary route split, while
  `CITYPODS_MOMENTS_FIT_SMALLEST` stays off. After the split is confirmed, a pending unsplit
  v2 job is cancelled and its deferred record discarded; fitting packets keep it. If
  cancellation is not confirmed the episode waits. `BatchingDispatchBackend.cancel_batch`
  passes cancellation through, and legacy unsubmitted capsules replan before splitting.
- **Moments split eval scripts (GH#3223).** Moved the golden builder, offline scorer, live runner,
  and ratings server to `evals/moments-split/`; added `validate_moments_split.py` and
  `results-validation.json` for a six-case offline validation (3 positive pass, 3 negative controls
  caught). Recorded review/70 summary-merge evidence and the GLM dev rerun in the round log.
