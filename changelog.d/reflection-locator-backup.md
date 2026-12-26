- **Reflection Beam Contributor chapter-locator backup.** Added the free Kilo
  `reflection/beam-contributor` route with `json_object` structured output and a 20,000-token
  output budget, plus tokenizer and family entries. The chapter-locator lane pools it with its
  other backups and lowers `backup_after_attempts` from 12 to 2, so failures hand over sooner;
  compiled lane reservations and retry ceilings follow.
