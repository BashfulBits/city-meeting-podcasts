"""Build labeled contact sheets from candidate folders."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from common import OUT
from PIL import Image, ImageDraw, ImageFont

FONT = "/System/Library/Fonts/Supplemental/Arial.ttf"
if not Path(FONT).exists():
    FONT = "/System/Library/Fonts/Helvetica.ttc"


def fit_image(path: Path, box_w: int, box_h: int) -> Image.Image | None:
    try:
        im = Image.open(path).convert("RGBA")
        bg = Image.new("RGBA", im.size, (176, 176, 176, 255))
        im = Image.alpha_composite(bg, im).convert("RGB")
        im.thumbnail((box_w, box_h))
        return im
    except Exception:
        return None


def make_sheet(rows: list[dict], dest: Path, *, cell_w=160, cell_h=150, label_h=26, cols=10):
    row_h = cell_h + label_h
    width = cols * cell_w + 130
    height = len(rows) * row_h + 20
    sheet = Image.new("RGB", (width, height), (245, 245, 245))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype(FONT, 13)
        bold = ImageFont.truetype(FONT, 15)
    except Exception:
        font = bold = ImageFont.load_default()
    for r, row in enumerate(rows):
        top = 10 + r * row_h
        draw.text((6, top + 40), row["label"], fill=(20, 20, 20), font=bold)
        for c, cand in enumerate(row["candidates"][:cols]):
            x = 130 + c * cell_w
            y = top
            draw.rectangle([x, y, x + cell_w - 6, y + cell_h], fill=(255, 255, 255))
            png = cand.get("png")
            if png and Path(png).exists():
                im = fit_image(Path(png), cell_w - 14, cell_h - 8)
                if im:
                    sheet.paste(
                        im, (x + (cell_w - 6 - im.width) // 2, y + (cell_h - im.height) // 2)
                    )
            meta = (
                f"{c}: {cand.get('source', '')} {cand.get('width', '?')}x{cand.get('height', '?')}"
            )
            draw.text((x + 2, y + cell_h + 1), meta[:26], fill=(40, 40, 40), font=font)
            draw.text(
                (x + 2, y + cell_h + 12),
                f"s={cand.get('pre_score', '')}",
                fill=(120, 40, 0),
                font=font,
            )
    dest.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(dest, "JPEG", quality=88)
    return dest


def sheets_from_manifest(manifest_path: Path, out_dir: Path, prefix: str, per_sheet=6):
    manifest = json.loads(manifest_path.read_text())
    rows = []
    for slug, entry in manifest.items():
        label = slug.replace("-tx", "")
        rows.append({"label": label, "candidates": entry.get("candidates", [])})
    dests = []
    for i in range(0, len(rows), per_sheet):
        dest = out_dir / f"{prefix}-{i // per_sheet + 1}.jpg"
        make_sheet(rows[i : i + per_sheet], dest)
        dests.append(str(dest))
    return dests


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "gt"
    if which == "gt":
        print(
            sheets_from_manifest(OUT / "gt_probe" / "manifest.json", OUT / "sheets", "gt-probe", 6)
        )
