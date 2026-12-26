fix: render SVG logo candidates at high resolution

Render SVG logos at a 1024 px long side (from their vector source) instead
of the small width/height declared in the SVG, so small site logos stay sharp.
