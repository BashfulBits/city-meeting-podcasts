### Fixed
- **Embedded-chapter sync audit flagged every slide-art MP3 (GH#3057, GH#2859):** slide art is
  identified by recipe and source slide (`square-neutral-shadow-v1:<file>`), but the audit compared
  that identity with the SHA-256 of the `APIC` bytes, so 51 feeds failed. Recipe-identified art is
  now checked for a JPEG `APIC` and for identical bytes per id; content-hash ids are compared as
  before.
