- **Unexpected-body remedy PRs are checked against the audit before they open.** After applying
  edits, the remedy re-runs the audit's own matcher on the collected evidence; an accepted label
  that still matches no feed fails verification instead of shipping, and the report states how many
  labels remain for manual review. Labels that are only a respelling of a body accepted in the same
  run (`Task Force` vs `Taskforce`) are now routed to that body's feed rather than left in manual
  review by a different batch.
