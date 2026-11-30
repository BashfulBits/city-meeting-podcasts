- **Review/64 PR 2: resource-links eval set and scorer (GH#2250).** New `evals/resource-links/`
  (agenda-text units from the committed chapter-agenda main and holdout sets, README, a candidate
  labeling sheet) and `scripts/eval_resource_links.py`. Gold is human-only: until labeled, scores
  report "pending human labels" and claim no precision or recall. No production change.
