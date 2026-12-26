"""Build result contact sheets and compute summary metrics."""

from __future__ import annotations

import json
from pathlib import Path

from common import OUT, SITES
from contact_sheet import FONT, fit_image
from PIL import Image, ImageDraw, ImageFont

BENCH = OUT / "benchmark"
METHODS = ["wiki_seal", "wikidata", "site_metadata", "site_crawl", "logo_cdn", "image_search"]


def result_png(method: str, slug: str, results: dict) -> Path | None:
    rec = results.get(method, {}).get(slug, {})
    if rec.get("status") != "found":
        return None
    if method == "site_crawl":
        p = BENCH / method / f"{slug}.png"
        return p if p.exists() else None
    p = Path(rec.get("png") or BENCH / method / f"{slug}.png")
    return p if p.exists() else None


def draw_cell(sheet, draw, x, y, cell_w, cell_h, path, label, font):
    draw.rectangle([x, y, x + cell_w - 6, y + cell_h], fill=(255, 255, 255))
    if path:
        im = fit_image(Path(path), cell_w - 14, cell_h - 8)
        if im:
            sheet.paste(im, (x + (cell_w - 6 - im.width) // 2, y + (cell_h - im.height) // 2))
    else:
        draw.text((x + 6, y + cell_h // 2 - 6), "—", fill=(140, 140, 140), font=font)
    draw.text((x + 2, y + cell_h + 2), label[:30], fill=(40, 40, 40), font=font)


def build_matrix(columns, rows, dest: Path, cell_w=170, cell_h=140):
    """columns: [(key, title)], rows: [(label, {key: (path, sublabel)})]."""
    left = 124
    top = 26
    row_h = cell_h + 24
    width = left + len(columns) * cell_w + 8
    height = top + len(rows) * row_h + 12
    sheet = Image.new("RGB", (width, height), (240, 240, 240))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype(FONT, 12)
        bold = ImageFont.truetype(FONT, 14)
    except Exception:
        font = bold = ImageFont.load_default()
    for c, (_, title) in enumerate(columns):
        draw.text((left + c * cell_w + 4, 5), title[:26], fill=(20, 20, 20), font=bold)
    for r, (label, cells) in enumerate(rows):
        y = top + r * row_h
        draw.text((5, y + cell_h // 2 - 8), label[:18], fill=(20, 20, 20), font=bold)
        for c, (key, _) in enumerate(columns):
            x = left + c * cell_w
            path, sub = cells.get(key, (None, ""))
            draw_cell(sheet, draw, x, y, cell_w, cell_h, path, sub, font)
        draw.line([0, y + row_h - 2, width, y + row_h - 2], fill=(220, 220, 220), width=1)
    dest.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(dest, "JPEG", quality=88)
    return dest


def main():
    results = json.loads((BENCH / "results.json").read_text())
    gt = json.loads((OUT.parent / "ground_truth.json").read_text())
    sheets_dir = OUT / "sheets"
    sheets_dir.mkdir(parents=True, exist_ok=True)

    cols = [("gt", "GROUND TRUTH (current)")]
    cols += [(m, m) for m in METHODS if m != "image_search"]
    cols += [("image_search", "image_search")]

    rows = []
    for site in SITES:
        slug = site["slug"]
        cells = {
            "gt": (OUT.parent / gt[slug]["gt"], "ground truth"),
        }
        for m in METHODS:
            rec = results[m].get(slug, {})
            p = result_png(m, slug, results)
            if p and rec.get("width"):
                sub = f"{rec.get('width')}x{rec.get('height')}"
            else:
                sub = rec.get("status", "?")
            if m == "wikidata" and rec.get("property"):
                sub = rec["property"].split(" ")[0]
            if m == "site_metadata" and rec.get("source_type"):
                sub = rec["source_type"][:14]
            cells[m] = (p, sub)
        rows.append((slug.replace("-tx", ""), cells))

    # 29 cities, 5 rows per sheet x 8 columns is wide; use 3 sheets of 10 rows
    out = []
    for i in range(0, len(rows), 10):
        dest = sheets_dir / f"matrix-{i // 10 + 1}.jpg"
        build_matrix(cols, rows[i : i + 10], dest, cell_w=160, cell_h=132)
        out.append(str(dest))

    # Catalog comparison: current cover, current mark, GT, 5 methods (2 sheets of 6)
    catalog_slugs = [s["slug"] for s in SITES if s["catalog"]]
    cat_cols = [
        ("current_cover", "CURRENT COVER"),
        ("current_mark", "CURRENT MARK"),
        ("gt", "CURRENT GT"),
    ] + [(m, m) for m in ("wiki_seal", "wikidata", "site_metadata", "site_crawl", "logo_cdn")]
    cat_rows = []
    from citypods_mod import current_mark_for

    for slug in catalog_slugs:
        cov = OUT / "current_covers" / f"{slug}.jpg"
        if not cov.exists():
            matches = sorted((OUT / "current_covers").glob(f"{slug}-*.jpg"))
            preferred = [p for p in matches if p.name == f"{slug}-city-council.jpg"]
            if not preferred:
                preferred = [p for p in matches if p.name == f"{slug}-council.jpg"]
            if not preferred:
                preferred = [p for p in matches if "council" in p.name]
            if not preferred:
                preferred = [p for p in matches if "commissioners" in p.name]
            cov = (preferred or matches or [cov])[0]
        cells = {
            "current_cover": (cov, "current cover"),
            "current_mark": (current_mark_for(slug), "current seal/mark"),
            "gt": (OUT.parent / gt[slug]["gt"], "ground truth"),
        }
        for m in ("wiki_seal", "wikidata", "site_metadata", "site_crawl", "logo_cdn"):
            rec = results[m].get(slug, {})
            p = result_png(m, slug, results)
            cells[m] = (
                p,
                f"{rec.get('width', '')}x{rec.get('height', '')}" if p else rec.get("status", "?"),
            )
        cat_rows.append((slug.replace("-tx", ""), cells))
    for i in range(0, len(cat_rows), 6):
        dest = sheets_dir / f"catalog-compare-{i // 6 + 1}.jpg"
        build_matrix(cat_cols, cat_rows[i : i + 6], dest, cell_w=170, cell_h=140)
        out.append(str(dest))

    # Focused recommendation sheet: current used cover vs ground truth vs the 3 best methods
    rec_cols = [
        ("current_cover", "CURRENT USED COVER"),
        ("current_mark", "CURRENT MARK (seal)"),
        ("gt", "CURRENT OFFICIAL LOGO"),
        ("site_crawl", "site_crawl"),
        ("site_metadata", "site_metadata"),
        ("logo_cdn", "logo_cdn (Brandfetch)"),
    ]
    rec_rows = []
    for label, cells in cat_rows:
        rec_rows.append(
            (
                label,
                {
                    k: cells[k]
                    for k in (
                        "current_cover",
                        "current_mark",
                        "gt",
                        "site_crawl",
                        "site_metadata",
                        "logo_cdn",
                    )
                },
            )
        )
    for i in range(0, len(rec_rows), 6):
        dest = sheets_dir / f"recommendation-{i // 6 + 1}.jpg"
        build_matrix(rec_cols, rec_rows[i : i + 6], dest, cell_w=190, cell_h=150)
        out.append(str(dest))
    print("\n".join(out))


if __name__ == "__main__":
    main()
