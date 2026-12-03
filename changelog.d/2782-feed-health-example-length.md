- **Feed-health issues keep the resolution text they need (#2782).** Consolidated findings were
  truncated to 180 characters except `agenda-quality`, which left `roster-quality` issues with a
  headline and no actionable rows or steps. `_LONG_EXAMPLE_CHECKS` now covers both checks, keeping
  their examples up to `_LONG_MAX_EXAMPLE_CHARS` (500) while every other check keeps the short form.
