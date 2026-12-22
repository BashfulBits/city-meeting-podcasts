- **Feed health.** A batch of stale feeds is now one issue with a line per feed, not a parent plus
  one sub-issue each. `/stale dormant|pause|retire|activate <feeds|all>` on that issue opens one
  PR for all the named feeds. Open per-feed issues are folded in and closed by the next audit.
