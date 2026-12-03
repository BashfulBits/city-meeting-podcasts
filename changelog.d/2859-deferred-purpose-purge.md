- **Purge never-submitted deferred records for one purpose.** `citypods.compute.llm_deferred` gains
  `purge_unsubmitted_deferred`, and `scripts/llm_deferred_sweep.py` a `--purge-purpose <purpose>`
  mode (a dry run unless `--purge-apply` is given), exposed as the `purge_purpose` / `purge_apply`
  inputs of the weekly `llm-deferred-full-prune` workflow so a maintainer can clear one lane from
  the Actions UI. It deletes only that purpose's pending records whose `ref` is a refusal
  (`deferred-<reason>-<recipe>` or `deferred:<recipe>`): nothing at a Worker owns them, and only a
  resubmission of the same recipe could settle them, so a producer that has since changed how it
  builds that work (for example the bundled chapter-title request) can plan it again in its current
  shape instead of the old one. Submitted handles and completed records are never touched, each
  reread and compared before deletion, and the record's pending index pointers are removed with it.
  The mode cannot be combined with `--repair-index` or `--full-prune-only`, and the scheduled run
  never passes it.
