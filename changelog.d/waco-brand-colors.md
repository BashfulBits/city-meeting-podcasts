fix: use Waco's current navy and yellow brand colors

Update Waco's configured colors to match its website style (#070353 navy and
#eecc1e yellow). Logo palette detection now prefers the configured brand
primary when a logo's color is close to it, skips same-hue shades as accents,
and falls back to the configured accent for single-color logos.
