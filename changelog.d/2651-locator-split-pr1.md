### Added
- Chapter locator: pure time-window split and deterministic merge functions for packets above the
  route cap (`citypods/chapter_locator_split.py`), a read-only packet recount script
  (`scripts/locator_split_recount.py`) and a `split` recipe key for split parts. Default off and
  not used by any stage: no routing-version bump, no recipe hash change for unsplit requests, no
  provider call (GH#2651, review/65; Refs #2651).
