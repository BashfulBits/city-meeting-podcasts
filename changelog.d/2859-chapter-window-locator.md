### Fixed

- **Chapter titles: the agenda locator finds labelled items (GH#2859, review/62 §14.29).** An
  item number alone on its line ("27.", "S2") now takes the text below it, a heading with no
  sub-items takes its paragraph, and "Item #R1", "Item B.1", "Item A" and Dallas titles with a
  leading item number are matched. Chapters with a usable agenda window: 42 → 4,574 of 10,793
  position-only titles, 757 → 1,264 of 1,968 provider-title fallbacks. A new `LOCATOR_VERSION`
  reopens only those chapters once; accepted titles stay, and the encode gate waits for it.
