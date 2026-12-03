- **GH#2859 step (e) readiness: MP3 orphan GC, ID3/JSON/TOC sync audit, and `libmp3lame`
  checks.** `scripts/gc_audio.py` now manages `.mp3` chaptered audio artifacts alongside `.m4a`
  (referenced `audio.embedded.key` stays protected in `referenced_audio_keys`). Added
  `audit_episode_sync` (`citypods/embedded_chapters.py`, wired into `citypods/audit.py` and
  `scripts/audit_feeds.py` as `embedded-chapter-sync`) to verify ID3 `CTOC`/`CHAP`/`APIC`
  frames, `<podcast:chapters>` JSON, notes TOC, and stored plan agree (including a distinct
  `APIC`-per-`CHAP` fixture test). Added `libmp3lame` encoder checks to `audio.yml`,
  `audio-runner-image.yml`, and `ci.yml`. Refs #2859.
