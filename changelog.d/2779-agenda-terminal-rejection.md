- **Agenda rejections now settle when the bytes do (#2779).** `ambiguous-native-and-ocr` and
  `corrupted-native-text` are deterministic in the document — native text extraction and the OCR
  probe are pure functions of the file — so re-assessing identical content could only reproduce the
  same verdict while the attempt counter climbed forever. After `AGENDA_TERMINAL_ATTEMPTS` (3)
  identical rejections the stored assessment is marked `terminal`, and `AgendaTextStage`
  short-circuits before `assess_agenda_document` whenever the fetched bytes hash to the same
  `document_hash` at the same source URL, skipping the OCR pass and leaving the record (and any
  retained known-good artifact) untouched. `check_agenda_quality` excludes terminal assessments from
  the `agenda-quality` issue — they are still counted as assessed and named in an
  "Excluded: N document(s)" note when the issue fires for other reasons — so a feed whose
  remaining rejections are all settled can close, and the leftover population is a decision
  backlog (accept the native layer, or widen the OCR budget) rather than a retry. Excluded does not
  mean invisible: a report-only `agenda-quality-settled` finding names the settled population on
  every audit run (it is listed in the audit script's `_NON_ISSUE_CHECKS`, so it prints with the
  run's findings and files nothing), and it never ages out of the report the way the
  recency-bounded open-rejection alert does. `placeholder-or-low-quality-html` stays
  non-terminal: a viewer shell can legitimately resolve to a real document on a later fetch. A
  changed document hash or an agenda-quality pipeline version bump reopens the assessment. Design
  note: `review/29` §8.
