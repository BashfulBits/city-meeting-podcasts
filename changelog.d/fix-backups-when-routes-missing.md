### Fixed

- **LLM dispatch: a missing model counts as a down primary.** Routes blocked because the provider
  says the model is not found, gone or forbidden now turn on a queued job's backups too.
