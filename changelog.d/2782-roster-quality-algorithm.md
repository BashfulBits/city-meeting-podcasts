### Fixed
- **Roster-quality audit (#2782): fewer false "disjoint" rosters, same signal for real ones.** The
  comparison now needs evidence on both sides: a roster is judged (and kept as a baseline) only with
  3+ distinct surnames, so a presider cue ("Cluck") or a junk fragment ("I)") neither condemns nor
  poisons the next roster. A roster that shares nobody with the body's baseline is held out of that
  baseline; a later roster that shares a name with it settles it as turnover (new mayor, election)
  and it stops being reported, while an uncorroborated outlier stays reported and never becomes the
  baseline. A roster holding only absentees is counted with the empty rosters, not as disjoint.
  Replayed over all 224 feeds' archived records: the six feeds in the issue drop to Fort Worth's
  one genuine wrong-text roster plus stale-parser empties, and no feed gains a finding.
- **Minutes roster parser v8 (#2782).** Reads `PRESENT: Chair A. Vice-Chair B. Commissioners: ...`
  (sentence-separated titled members) and a list wrapped between a first and last name, treats a
  bare `Commissioners:` list as present when only the absentees carry a status word, drops
  organisations/offices ("Community Services Department", "Committee Chairman") from names, and no
  longer reads a speaker-card sentence ("... recognized by Mayor Price but was not present") as an
  absent member. **Backfill:** `MINUTES_ROSTER_PARSER_VERSION` 7 -> 8, so cached minutes are
  re-parsed from their stored text artifact over following runs (one object read each, no provider
  fetch or OCR); nothing is deleted. On 224 archived minutes the old and new parsers agree on 220;
  the other four gained completed names or lost junk entries.
