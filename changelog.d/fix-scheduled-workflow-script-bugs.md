- **Scheduled-workflow failures fixed.** The daily P3 publisher and the raw-PDF agenda reset
  could not import the `scripts` package. Compile Changelog failed when `main` moved during the run; it now
  recompiles and pushes again. An ASR worker run failed when recording a learned runtime estimate
  lost a compare-and-swap race; that observation is now a warning. Provider-catalog lane repair
  wrote invalid YAML (`]]`) over a flow-style list, which blocked `/apply` route removals.
