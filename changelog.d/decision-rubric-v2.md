### Changed
- **Clarify `decision` judge rubric (`prompt_version` `1` → `2`) and include `Agenda item:` at T1.**
  Aligns `supported` with real committee actions (excluding housekeeping non-actions such as
  adjournments, speaker-limit suspensions, and agenda readings, while not rejecting votes solely
  for explanation details omitted from the excerpt) and aligns `final` with the board's final
  approval or denial of the item (excluding procedural votes, withdrawals, and deferrals).
  Includes the `Agenda item:` header in T1 evidence so judges can verify which item is voted on.
  Backfill story: previously stored `prompt_version="1"` judgments remain untouched in the
  append-only ledger; bumping `prompt_version` to `"2"` starts a fresh calibration cell and
  gradually re-scores items and gold probes under the new rubric. Also flipped 4 contradicting
  `final` verdicts in `evals/judge/decision/gold.json` and `decision-labeling-sheet.csv` and
  prefixed `Agenda item:` on the committed T1 probe/sidecar evidence.
