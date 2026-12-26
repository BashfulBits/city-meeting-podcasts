### Fixed

- **LLM dispatch: backups when primaries are down.** A queued job whose primary routes are all
  failing now moves to its lane's backup models without first needing two failed calls it could
  never make. It also picks up backups added to the lane after it was queued.
