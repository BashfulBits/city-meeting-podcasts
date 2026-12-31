### Fixed

- The Workflow health issue now reports jobs that hit their timeout. GitHub records these as
  `cancelled`, so they were counted with superseded runs and never filed.
