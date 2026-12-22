- **Judge evaluation cohort never re-asks a question that already has an answer.** When a
  packing rule changes a packet's recipe (as #3296's counted sizing did for the chat judges),
  the harness cut the packet to its unanswered questions instead of resending it whole, so stored
  answers are not asked, or overwritten, again. Evaluation harness only; no pipeline-version
  bump, no stored record or audio invalidation, nothing written to the judging ledger.
