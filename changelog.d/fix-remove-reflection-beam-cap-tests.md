- **Tests no longer pin measured route caps.** The Reflection Beam Contributor tests stop asserting
  fixed input/output context limits, so provider-catalog `/apply` cap updates no longer fail the
  pre-merge test run. The limits stay measured by the daily and weekly probes.
