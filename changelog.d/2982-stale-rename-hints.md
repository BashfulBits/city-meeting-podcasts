- **A stale feed now points at the provider rows that probably replaced it (#2982 follow-up).**
  When a feed is stale, or past 60% of its stale threshold, the audit looks for provider rows
  published after its newest episode that match no feed's body filter and share meaningful words
  with that feed (`citypods/stale_hints.py`, no extra network calls). Matches are (a) appended to
  the feed's `stale` finding as a possible rename, (b) resurfaced in `unexpected-body` even when
  the label is already archived (so a failed or auto-resolved remedy no longer hides a still-broken
  filter), and (c) added to the remedy evidence as `stale_hint` and described in the classifier
  prompt, so the existing LLM classification and PR can propose the `body_any` union with that
  context. Dormant, paused and retired feeds are not hinted. Verified against the live Fort Worth
  provider: exactly the one renamed label is linked to the right feed, no other feed is flagged.
