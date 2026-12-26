- **Membership source zero-row check.** The scheduled feed-health audit now fetches each
  explicitly configured membership source and files a `membership-source-empty` warning when
  one returns zero rows, so a broken city roster page or parser becomes visible instead of
  silently stopping the ledger updates.
