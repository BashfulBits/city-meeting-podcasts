- **A wordless recording no longer crashes pull workers.** TPU, Modal and Beam workers called a
  cooldown method that only the GitHub worker had, so the run died instead of deferring the item.
