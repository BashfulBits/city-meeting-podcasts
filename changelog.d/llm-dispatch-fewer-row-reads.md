- **The dispatch Worker reads fewer rows.** The claim skips models whose routes are all busy, and
  the sweep that switches backups on waits thirty minutes once a whole pass changes nothing. The
  Worker ran out of its daily row reads on 2026-12-27 and refused calls until the reset.
