- **Finished work stops needing the operator requeue path.** A terminal `done` work lease is now
  only written once the item's transcript **record** push lands and the run's budget is settled
  (`external_worker._settle_claims_done`, after the GH#1019 batch flush, so a killed worker never
  strands a reservation the reaper can no longer see), and `compute reconcile` no
  longer infers `done` from a visible artifact while the reconciled records still queue the item.
  That artifact is a run's write half, and treating it as completion stranded ~1,167 episodes behind
  terminal leases their own queue could never reopen (adoption only runs inside a claimed run).
  Discovery now keeps those candidates, re-claims them (`claim(..., adopt_terminal=True)`) and
  re-runs the cheap adoption path, so the missing record repairs itself. The R2B-02 suppression
  snapshot is now `failed`-only: a `done` settle writes nothing, and entries an older build left
  retire on read and are pruned by their bucket's next write. The audio orphan GC reopens
  settled lease when it deletes the transcript that verdict was inferred from. Backfill: no
  pipeline-version bump and no artifact invalidation — stuck items repair on their next claim
  (adoption where the transcript survives, re-transcription where the GC already removed it).
