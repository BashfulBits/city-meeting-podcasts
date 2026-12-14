- **Fort Worth LIAC feed matches its renamed body again (#2982); archival agenda rejections no
  longer hold `agenda-quality` open (#2989).** The Granicus body was renamed from "Legislative and
  Intergovernmental Affairs Committee" to "Legislative and Intergovernmental Affairs", so every
  new meeting fell outside the feed's body filter and the feed went stale; the new label is now
  in `body_any`. `check_agenda_quality` skips rejected agendas for meetings older than 730 days
  (counted as assessed and named in the finding note): they are archive history that no
  extractor tuning will fix.
