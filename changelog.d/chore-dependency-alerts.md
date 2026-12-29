- **OpenTelemetry updated in the ASR lock.** `opentelemetry-*` moves from 1.44.0 to 1.45.2,
  closing two denial-of-service advisories in header parsing. The `transformers` and Pillow
  advisories that cannot or should not be fixed yet are recorded as accepted risk in review/22.
  Not output-affecting: no pipeline version changes and no stored artifacts are invalidated.
- **Blocked security upgrades announce themselves.** A weekly workflow opens an issue when
  WhisperX's pins admit the fixed torch or transformers. It stays green while they do not.
- **Renovate moves OpenTelemetry together.** Its packages pin each other exactly.
- **TPU VM Python pins are tracked.** They moved to `scripts/compute/tpu-requirements.txt`; the
  versions are unchanged.
