- **Judge evaluation cohort re-asks a dropped question once, never twice, and varies a stuck
  one-item request.** A re-ask no longer repeats a question that an old packet held twice (every
  judge's response model rejects a repeated answer id, which had exhausted one Nemotron recipe),
  and a one-item packet whose answer was garbled is asked once more beside two other questions,
  storing only its own answer. Evaluation harness only; no pipeline-version bump, no stored record
  or audio invalidation, and nothing written to the judging ledger.
