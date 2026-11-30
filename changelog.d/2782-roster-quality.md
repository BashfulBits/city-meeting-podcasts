- **Minutes rosters read titled attendance blocks; roster audit stops false "disjoint" (#2782).**
  Parser v6 reads one titled member per line under "members present, to-wit:" (Arlington) or a
  bare "Present" heading (Fort Worth), "Board Members:" headings without a status word (Denton),
  "Mayor Pro Tempore"/"Pro-Tem" titles and an "A." initial, keeps the presider a titled list
  omits, drops "I)"/"|" layout junk, and reads nobody from "A quorum was not present". The
  `roster-quality` check compares surnames, compares each body of a combined feed with itself,
  looks back two years only, and skips joint meetings. Re-simulated on stored minutes, 8 of the
  14 affected feeds clear; the rest hold one or two genuine leftovers each.
