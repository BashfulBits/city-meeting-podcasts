- **Calendar state push:** Skip redundant `put_file` uploads and parallelize remote checks in
  `push_calendar_records_merged` when the merged `calendar.json` already matches durable storage
  (even if omitted from the sync manifest).
