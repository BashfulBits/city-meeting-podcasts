- **SVG logo rendering in the logo review workflow.** `_render_svg_png` now uses
  `rsvg-convert` when available, and the `City logo reviews` workflow installs
  `librsvg2-bin`. Site-crawl SVG logos no longer fail on the Actions runner, so their
  review issues show the real logo option instead of a lower-ranked raster fallback.
