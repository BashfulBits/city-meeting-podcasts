fix: use a logo's own background color for the cover card

Detect uniform opaque logo backgrounds from the border and fill the cover
title area with that color instead of adding a brand-color tile inside the
logo's square, which caused double-background borders.
