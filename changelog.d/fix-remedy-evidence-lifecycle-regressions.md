- **Unexpected-body remedy PRs are reviewable at a glance.** Each accepted rule's report row now
  carries locally derived evidence (row count, date range, GUIDs) instead of only the model's
  rationale. Edits that put a recent meeting on a dormant, paused or retired feed are flagged as a
  lifecycle impact. Every applied rule is recorded in `tests/data/remedy_routed_labels.jsonl` and
  asserted against the real config. The PR body opens with a status block (rules applied, labels
  still unmatched, the issue stays open until the audit passes) and a reviewer checklist.
