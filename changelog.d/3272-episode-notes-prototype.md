### Added

- Design note [review/70](review/70-episode-notes-and-meeting-page.md) and a throwaway prototype
  (`scripts/prototype_episode_notes.py`) for sectioned episode notes built from stored moments
  data (GH#3272). It sets the sequence: design the meeting page with every stored data layer
  first, find the extraction gaps it exposes, then build the notes. No pipeline, config or
  production behavior changes.
