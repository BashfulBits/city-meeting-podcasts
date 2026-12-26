"""Map catalog city slugs to the currently committed seal (if any)."""

from __future__ import annotations

from pathlib import Path

from common import ROOT

SEAL_DIR = ROOT.parent.parent / "citypods" / "assets" / "seals"

# podcast_author -> author_key (same slugify as citypods.artwork.author_key)
CURRENT_KEYS = {
    "addison-tx": "city-of-addison-tx",
    "arlington-tx": "city-of-arlington-tx",
    "austin-tx": "city-of-austin-tx",
    "dallas-tx": "city-of-dallas-tx",
    "denton-county-tx": "denton-county-tx",
    "denton-tx": "city-of-denton-tx",
    "fort-worth-tx": "city-of-fort-worth-tx",
    "gainesville-tx": "city-of-gainesville-tx",
    "pflugerville-tx": "city-of-pflugerville-tx",
    "san-antonio-tx": "city-of-san-antonio-tx",
    "travis-county-tx": "travis-county-tx",
    "waco-tx": "city-of-waco-tx",
}


def current_mark_for(slug: str) -> Path | None:
    key = CURRENT_KEYS.get(slug)
    if not key:
        return None
    p = SEAL_DIR / f"{key}.png"
    return p if p.exists() else None
