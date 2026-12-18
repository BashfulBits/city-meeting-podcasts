- **Provider catalog context choices use readable ticket text.** Generated issue checkboxes and PR
  bullets now backtick the route ID and field and hide the evidence digest in an HTML comment, so
  `/apply` tickets no longer show raw hashes. Older `(context <digest>)` ticks still parse and are
  migrated automatically.
