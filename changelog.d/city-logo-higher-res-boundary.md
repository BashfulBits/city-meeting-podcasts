fix: find higher-resolution logos at the 400 px boundary

Treat 400 px logos as small enough for a similar-image search. Detect white
background cards with a feathered semi-transparent edge, so they fill the
cover with white instead of placing the logo on a brand-color tile.
