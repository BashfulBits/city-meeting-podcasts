- **OpenTelemetry updated in the ASR lock.** `opentelemetry-*` moves from 1.44.0 to 1.45.2,
  closing two denial-of-service advisories in header parsing. The `transformers` and Pillow
  advisories that cannot or should not be fixed yet are recorded as accepted risk in review/22.
  Not output-affecting: no pipeline version changes and no stored artifacts are invalidated.
