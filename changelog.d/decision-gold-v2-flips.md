### Fixed
- Flip 4 remaining `evals/judge/decision/gold.json` verdicts from `true` to `false` where the
  underlying item contradicts the `prompt_version="2"` rubric (follow-up to #3711):
  - `decision-36c740608c97-supported` (informal direction request, no vote)
  - `decision-46d4927420de-final` (failed substitute amendment vote)
  - `decision-e40e12d5b958-final` (executive session)
  - `decision-98433fe77368-final` (staff-requested deferral/postponement)
