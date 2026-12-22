- **Agenda parser fixes now heal stored rejections immediately.** A rejected agenda stayed in
  backoff for up to 30 days after the parser learned to read it (DOCX/PPTX served as HTML,
  GH#2989), so the `agenda-quality` finding outlived its fix. Format rejections stamped by an older
  extractor revision are retried on the next run; accepted agenda artifacts are not reprocessed.
