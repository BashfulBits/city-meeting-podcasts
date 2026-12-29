- **Decision judge `supported` rubric (`v3`) & gold alignment:** Refined `SUPPORTED.instruction` in
  `citypods/judging/decision_task.py` to treat `Reading of the Agenda` announcements, withdrawals,
  and postponement previews without a vote as `false`, and to allow item/case-number-only
  transcript references when matching `Agenda item:`. Bumped `SUPPORTED.prompt_version` from `"2"`
  to `"3"` (`FINAL` remains `"2"`); existing `v2` `supported` judgments stay historical (not
  auto-invalidated or pooled with `v3`) while `v3` accumulates fresh. Also flipped
  `decision-f2a241d03e9d-final` (Executive Session) and `decision-b583a0fb50d2-supported`
  (`Reading of the Agenda`) to `false` in `evals/judge/decision/gold.json`.
