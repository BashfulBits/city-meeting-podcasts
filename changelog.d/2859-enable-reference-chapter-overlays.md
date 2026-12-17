- **Enable serving for chaptered MP3s and provider chapter title overlays (GH#2859).** Sets
  `reference_chapter_overlays_enabled: true` after the throwaway-feed app check was clean, the
  daily `embedded-chapter-sync` audit had no findings, and `/admin/status` showed 17,957
  gate-finished episodes, 0 awaiting titles, 0.87% provider-title fallback chapters and 1,484
  chaptered MP3s. Feeds and meeting pages now serve chaptered MP3s where present, their JSON
  sidecars and notes TOC, and validated agenda-grounded chapter titles. Episodes without an MP3
  keep their M4A while the backfill continues at 25 uploads per audio shard per run. No
  re-encoding or pipeline change; turning the flag off returns feeds to the M4A immediately.
