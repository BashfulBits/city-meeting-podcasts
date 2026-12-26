"""Assemble the verified ground-truth current logo database from probe output."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from common import OUT

# slug -> (chosen probe index or explicit path, accepted indices, note, source)
GT = {
    "addison-tx": (
        1,
        [1],
        "Current round ADDISON logo used in site header",
        "css header-site-logo",
    ),
    "arlington-tx": (
        4,
        [4, 1, 3],
        "Current 'Arlington The American Dream City' logo",
        "site img coa-vertical.png",
    ),
    "austin-tx": (
        1,
        [1, 0],
        "Current 'A Austin' logo (not the city seal)",
        "site theme COA_logo.png",
    ),
    "dallas-tx": (
        5,
        [5, 4],
        "Current 'D City of Dallas' logo (not the old seal)",
        "og:image COD-Facebook.jpg",
    ),
    "denton-county-tx": (0, [0], "Current Denton County wordmark logo", "site header bannerObject"),
    "denton-tx": (
        "out/denton/denton_logo_XL.png",
        [],
        "Current 2025 City of Denton rebrand logo",
        "city SmugMug brand assets (linked from city Marketing page)",
    ),
    "fort-worth-tx": (0, [0], "Current FORT WORTH wordmark logo", "css header-site-logo"),
    "gainesville-tx": (0, [0], "Current Gainesville Texas logo", "site header bannerObject"),
    "pflugerville-tx": (4, [4, 3], "Current Pflugerville wordmark logo", "site header asset"),
    "san-antonio-tx": (
        1,
        [1, 0],
        "Current City of San Antonio header lockup",
        "site print-header logo",
    ),
    "travis-county-tx": (
        0,
        [0],
        "Current 2025 Travis County wordmark logo",
        "site header Logo2025.svg",
    ),
    "waco-tx": (1, [1, 0], "Current City of Waco logo", "site print-header logo"),
    "houston-tx": (
        0,
        [0],
        "Houston still uses its seal as the current header mark",
        "site header seal",
    ),
    "plano-tx": (0, [0], "Current Plano City of Excellence logo", "site header"),
    "frisco-tx": (3, [3, 0], "Current FRISCO Progress in Motion logo", "site header"),
    "garland-tx": (1, [1, 0], "Current GARLAND logo (horizontal header lockup)", "site header"),
    "el-paso-tx": (0, [0], "Current EP TX City of El Paso logo", "site header svg"),
    "amarillo-tx": (1, [1], "Current AMARILLO logo (white version)", "site header"),
    "corpus-christi-tx": (0, [0], "Current City of Corpus Christi logo", "site header"),
    "abilene-tx": (0, [0, 1], "Current City of Abilene Texas logo", "site header"),
    "round-rock-tx": (7, [7, 2], "Current Round Rock Texas wordmark", "site header"),
    "san-marcos-tx": (0, [0], "Current San Marcos Texas wordmark", "site header"),
    "college-station-tx": (0, [0, 9], "Current College Station logo", "site header logo"),
    "sugar-land-tx": (0, [0], "Current Sugar Land Texas wordmark", "site header bannerObject"),
    "grand-prairie-tx": (0, [0, 1, 2], "Current Grand Prairie Texas logo", "site header"),
    "mesquite-tx": (0, [0], "Current Mesquite Texas logo", "site header"),
    "killeen-tx": (0, [0], "Current Killeen Texas logo", "site header"),
    "new-braunfels-tx": (0, [0], "Current City of New Braunfels logo", "site header"),
    "league-city-tx": (8, [8], "Current League City Texas wordmark", "site header bannerObject"),
}


def main():
    manifest = json.loads((OUT / "gt_probe" / "manifest.json").read_text())
    dest_dir = OUT / "ground_truth"
    dest_dir.mkdir(parents=True, exist_ok=True)
    db = {}
    for slug, (chosen, accepted, note, source) in GT.items():
        if isinstance(chosen, str):
            src_path = OUT.parent / chosen
            url, w, h = "", 1024, 535
        else:
            cand = manifest[slug]["candidates"][chosen]
            src_path = Path(cand["png"])
            url = cand.get("url", "")
            w, h = cand.get("width"), cand.get("height")
        if not src_path.exists():
            print("MISSING GT", slug, src_path)
            continue
        out = dest_dir / f"{slug}.png"
        shutil.copy(src_path, out)
        alts = []
        for idx in accepted:
            if idx == chosen:
                continue
            cand = manifest[slug]["candidates"][idx]
            if cand.get("png") and Path(cand["png"]).exists():
                alt = dest_dir / f"{slug}__alt{idx}.png"
                shutil.copy(cand["png"], alt)
                alts.append(str(alt.relative_to(OUT.parent)))
        db[slug] = {
            "gt": str(out.relative_to(OUT.parent)),
            "accepted_variants": alts,
            "source_url": url,
            "width": w,
            "height": h,
            "note": note,
            "source": source,
        }
    (OUT.parent / "ground_truth.json").write_text(json.dumps(db, indent=2))
    print("wrote", len(db), "ground-truth entries")


if __name__ == "__main__":
    main()
