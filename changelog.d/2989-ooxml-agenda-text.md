- **Extract DOCX and PPTX agenda packages served as HTML (GH#2989).** Fort Worth's Bid
  Opening `AgendaViewer.php` URLs return PowerPoint OOXML packages with `text/html`, which
  were decoded as ZIP noise and rejected as `placeholder-or-low-quality-html`.
  `extract_document` now detects OOXML by ZIP magic plus `[Content_Types].xml` and
  `word/document.xml`/`ppt/presentation.xml` before PDF metadata routing, extracts bounded
  paragraph text (DOCX) or slide text in presentation relationship order (PPTX), and reports
  `source_type` `docx`/`pptx`. Complete slide relationship lists are authoritative; invalid
  presentation metadata or any missing, malformed, declaration-bearing or over-budget
  referenced part rejects the package to empty text. XML entity declarations are rejected by
  Expat handlers independent of byte encoding, and read budget is reserved before
  decompression. No quality-version bump: the affected rows were never terminal and re-assess
  on their next due attempt; follow-up resets the three stored rows if needed.
