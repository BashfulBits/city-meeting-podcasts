- **One manual reset workflow.** "reset materialization", "clear terminal failures" and "reconcile
  stuck agenda jobs" are now operations of "Maintenance: resets". Each keeps its own lock and
  dry-run default, and an input meant for another operation is refused.
