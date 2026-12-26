#!/usr/bin/env python3
"""Prototype the city-logo review sub-issue with full cover-art previews.

Renders a small set of cities from the benchmark candidates. Each option gets two
final-cover previews: normal and duotone. The banner always shows the city name and the
feed-name part that remains once the city name is removed. The script writes an
interactive HTML mock issue per city plus a small index page and the proposed GitHub
markdown.
"""

from __future__ import annotations

import base64
import html
import json
import re
import shutil
from pathlib import Path

from PIL import Image

from citypods.artwork import (
    author_key,
    banner_title,
    dominant_colors,
    is_light_logo,
    logo_palette,
    palette_hex,
    render_logo_cover,
)
from citypods.config import load_city_configs, load_site_config

ROOT = Path(__file__).resolve().parents[2]
RESEARCH = Path(__file__).resolve().parent
BENCH = RESEARCH / "out" / "benchmark"
RESULTS = BENCH / "results.json"
CURRENT_COVERS = RESEARCH / "out" / "current_covers"
OUT_ROOT = RESEARCH / "out" / "logo-issue-prototype"

CITIES = ["fort-worth-tx", "arlington-tx", "travis-county-tx"]
PARENT_ISSUE = 123
METHODS = ("site_crawl", "site_metadata", "logo_cdn")
VARIANTS = [
    ("normal", False),
    ("duotone", True),
]


def _aspect(width: int, height: int) -> tuple[float, str]:
    ratio = round(width / max(1, height), 2)
    if 0.95 <= ratio <= 1.05:
        label = "square"
    elif ratio > 1:
        label = "wide"
    else:
        label = "tall"
    return ratio, label


def _city_label(city) -> str:
    author = (city.podcast_author or city.slug).strip()
    return re.sub(r"^city of\s+", "", author, flags=re.I)


def _palette(logo_file: Path, city) -> dict[str, str]:
    seed = city.podcast_author or city.podcast_title or city.slug
    palette = logo_palette(Image.open(logo_file), city.colors, seed=seed)
    return palette_hex(palette)


def _banner_title(city) -> str:
    return banner_title(
        city.podcast_author or "",
        city.podcast_title or "",
        str(city.source.get("body") or ""),
    )


def render_preview_cover(
    city,
    logo_file: Path,
    dest: Path,
    *,
    duotone: bool,
) -> None:
    render_logo_cover(
        logo_file,
        dest,
        author=city.podcast_author or "",
        feed_title=city.podcast_title or "",
        wordmark="citymeetings.fyi",
        body=str(city.source.get("body") or ""),
        colors=city.colors or (),
        duotone=duotone,
    )


def _load_options(city, out: Path) -> list[dict]:
    results = json.loads(RESULTS.read_text())
    out.mkdir(parents=True, exist_ok=True)
    picked = []
    for method in METHODS:
        result = results.get(method, {}).get(city.slug)
        src = BENCH / method / f"{city.slug}.png"
        if not result or result.get("status") != "found" or not src.exists():
            continue
        picked.append((method, result, src))
    options = []
    for i, (method, result, src) in enumerate(picked, start=1):
        img = Image.open(src)
        width, height = img.size
        ratio, aspect = _aspect(width, height)
        filename = f"option-{i}-{method}.png"
        shutil.copyfile(src, out / filename)
        palette = _palette(src, city)
        options.append(
            {
                "id": i,
                "method": method,
                "recommended": i == 1,
                "filename": filename,
                "width": width,
                "height": height,
                "ratio": ratio,
                "aspect": aspect,
                "kind": "svg" if method == "site_crawl" else "raster",
                "source_url": result.get("url") or result.get("final_url") or "",
                "context": result.get("context") or result.get("source_type") or "",
                "detected": dominant_colors(img, 2),
                "palette": palette,
                "light_logo": is_light_logo(img),
                "covers": {},
            }
        )
    return options


def _cover_path(option_id: int, variant: str) -> str:
    return f"covers/option-{option_id}-{variant}.jpg"


def _render_all(city, options: list[dict], out: Path) -> None:
    shutil.rmtree(out / "covers", ignore_errors=True)
    (out / "covers").mkdir(parents=True, exist_ok=True)
    for opt in options:
        for variant, duotone in VARIANTS:
            name = f"option-{opt['id']}-{variant}.jpg"
            render_preview_cover(
                city,
                out / opt["filename"],
                out / "covers" / name,
                duotone=duotone,
            )
            opt["covers"][variant] = _cover_path(opt["id"], variant)
    current = CURRENT_COVERS / f"{city.slug}.jpg"
    if current.exists():
        shutil.copyfile(current, out / "current-cover.jpg")


def _swatches(detected: list[str]) -> str:
    if not detected:
        return "none detected (city config colors used)"
    return ", ".join(f"`{c}`" for c in detected)


def _issue_markdown(label: str, slug: str, key: str, options: list[dict], *, trigger: str) -> str:
    marker = {
        "entity": slug,
        "key": key,
        "parent_issue": PARENT_ISSUE,
        "reason": trigger,
        "options": [o["method"] for o in options],
    }
    lines = [
        f"<!-- citypods:city-logo-review {json.dumps(marker, sort_keys=True)} -->",
        "",
        f"## City logo review: {label}",
        "",
        f"Sub-issue of #{PARENT_ISSUE} \u00b7 entity `{slug}` \u00b7 key `{key}`",
        "",
        f"**Trigger:** {trigger}. The active logo or legacy seal stays in place until you approve "
        "an option.",
        "",
        "### Choose one logo option",
    ]
    for opt in options:
        mark = f"**Option {opt['id']} \u2014 {opt['method']} (recommended)**"
        if not opt["recommended"]:
            mark = f"Option {opt['id']} \u2014 {opt['method']}"
        lines.append(
            f"- [ ] {mark} \u00b7 {opt['width']} \u00d7 {opt['height']} px \u00b7 {opt['aspect']}"
        )
    lines.extend(
        [
            "",
            "### Cover options",
            "- [ ] Convert logo to duotone (use the city brand color scheme)",
            "",
            "Tick one logo option and set the cover option. Both cover variants are shown below.",
            "The banner always shows the city name, with the rest of the feed title below it.",
            "",
            "### Current cover art",
            "![Current cover](current-cover.jpg)",
            "",
            "### Option details",
        ]
    )
    for opt in options:
        lines.extend(
            [
                "",
                f"#### Option {opt['id']} \u2014 {opt['method']}"
                + (" (recommended)" if opt["recommended"] else ""),
                "",
                f"![Option {opt['id']} logo]({opt['filename']})",
                "",
                f"- Size: {opt['width']} \u00d7 {opt['height']} px \u00b7 {opt['aspect']} "
                f"({opt['ratio']}) \u00b7 {opt['kind']}",
                f"- Detected logo colors: {_swatches(opt['detected'])}"
                + (
                    "\n- Light logo: shown on a brand-color tile so it stays visible"
                    if opt["light_logo"]
                    else ""
                ),
                f"- Cover palette: `{opt['palette']['primary']}` primary, "
                f"`{opt['palette']['accent']}` accent",
                f"- Duotone palette: `{opt['palette']['duotone_dark']}` shadow, "
                f"`{opt['palette']['duotone_light']}` highlight (city brand colors)",
                f"- Source: [{opt['source_url']}]({opt['source_url']})",
                "",
                "<table>",
                "<tr><th>Normal</th><th>Duotone</th></tr>",
                f'<tr><td><img src="{opt["covers"]["normal"]}" width="320" '
                f'alt="Option {opt["id"]} normal"></td>'
                f'<td><img src="{opt["covers"]["duotone"]}" width="320" '
                f'alt="Option {opt["id"]} duotone"></td></tr>',
                "</table>",
            ]
        )
    lines.extend(
        [
            "",
            "---",
            "Generated by the reviewed city-logo tool. Images in this prototype use relative "
            "paths; a real issue uploads them to the public review bucket first.",
            "",
        ]
    )
    return "\n".join(lines)


def _html_escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _data_uri(path: Path) -> str:
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _preview_html(
    label: str, slug: str, key: str, options: list[dict], trigger: str, out: Path
) -> str:
    covers_embedded = {
        str(opt["id"]): {variant: _data_uri(out / rel) for variant, rel in opt["covers"].items()}
        for opt in options
    }
    current_cover = out / "current-cover.jpg"
    current_cover_uri = _data_uri(current_cover) if current_cover.exists() else ""
    option_cards = []
    for opt in options:
        recommended = '<span class="badge rec">recommended</span>' if opt["recommended"] else ""
        swatches = "".join(
            f'<span class="swatch" style="background:{c}" title="{c}"></span>'
            for c in [opt["palette"]["primary"], opt["palette"]["accent"]]
        )
        logo_uri = _data_uri(out / opt["filename"])
        light_note = (
            '<div class="muted">Light logo: shown on a brand-color tile</div>'
            if opt.get("light_logo")
            else ""
        )
        logo_bg = opt["palette"]["primary"] if opt.get("light_logo") else "#fff"
        option_cards.append(
            f"""
            <label class="option-card" data-option="{opt["id"]}">
              <input type="checkbox" class="option-check" data-option="{opt["id"]}"
                     {"checked" if opt["recommended"] else ""}>
              <img src="{logo_uri}" alt="Option {opt["id"]} logo"
                   style="background:{logo_bg}">
              <div class="option-meta">
                <strong>Option {opt["id"]} \u2014 {_html_escape(opt["method"])}</strong>
                {recommended}
                <div>{opt["width"]} \u00d7 {opt["height"]} px \u00b7 {opt["aspect"]}
                  ({opt["ratio"]})</div>
                <div class="muted">Detected: {_html_escape(", ".join(opt["detected"]) or "none")}
                  \u00b7 palette {swatches}</div>
                {light_note}
                <div class="muted source">Source: {_html_escape(opt["source_url"])}</div>
              </div>
            </label>
            """
        )
    all_variants = []
    for opt in options:
        cells = []
        for variant, duotone in VARIANTS:
            variant_label = "Duotone" if duotone else "Normal"
            cover_uri = covers_embedded[str(opt["id"])][variant]
            cells.append(
                f'<figure><img src="{cover_uri}" '
                f'alt="Option {opt["id"]} {variant_label}">'
                f"<figcaption>{variant_label}</figcaption></figure>"
            )
        all_variants.append(
            f"<h3>Option {opt['id']} \u2014 {_html_escape(opt['method'])}</h3>"
            f'<div class="variant-grid">{"".join(cells)}</div>'
        )
    markdown = _html_escape(_issue_markdown(label, slug, key, options, trigger=trigger))
    current_block = (
        f'<div class="muted">Current cover art uses a legacy seal:'
        f'<br><img class="current-cover" src="{current_cover_uri}" alt="Current cover"></div>'
        if current_cover_uri
        else '<div class="muted">No current cover art is on file for this city.</div>'
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>City logo review: {_html_escape(label)} (prototype)</title>
<style>
  :root {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
  body {{ margin: 0; background: #f6f8fa; color: #1f2328; }}
  main {{ max-width: 1080px; margin: 0 auto; padding: 28px 22px 60px; }}
  .issue {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 26px 30px; }}
  .eyebrow {{ color: #59636e; font-size: 13px; margin-bottom: 6px; }}
  h1 {{ margin: 0 0 8px; font-size: 28px; }}
  h2 {{ margin-top: 30px; border-bottom: 1px solid #d8dee4; padding-bottom: 6px; }}
  h3 {{ margin-top: 26px; }}
  .muted {{ color: #59636e; font-size: 13px; }}
  .badge {{ font-size: 12px; padding: 2px 8px; border-radius: 12px; margin-left: 4px; }}
  .rec {{ background: #dafbe1; color: #116329; }}
  .note {{ background: #fff8c5; border: 1px solid #d4a72c66; padding: 10px 14px;
           border-radius: 6px; font-size: 14px; margin: 16px 0; }}
  .options {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; margin: 14px 0; }}
  .option-card {{ display: block; border: 2px solid #d0d7de; border-radius: 8px; padding: 12px;
                  background: #fff; cursor: pointer; }}
  .option-card:has(input:checked) {{ border-color: #0969da; background: #f0f7ff; }}
  .option-card input {{ margin-right: 6px; }}
  .option-card img {{ width: 100%; height: 130px; object-fit: contain; background: #fff;
                      border: 1px solid #eaeef2; border-radius: 4px; margin: 8px 0; }}
  .option-meta {{ font-size: 13px; line-height: 1.45; }}
  .option-meta .source {{ overflow-wrap: anywhere; }}
  .swatch {{ display: inline-block; width: 12px; height: 12px; border-radius: 3px;
             vertical-align: middle; margin-left: 4px; border: 1px solid #0002; }}
  .preview-wrap {{ display: grid; grid-template-columns: 1fr 290px; gap: 20px;
                  align-items: start; }}
  .preview-wrap img {{ width: 100%; border-radius: 10px; border: 1px solid #d0d7de; }}
  .controls {{ border: 1px solid #d0d7de; border-radius: 8px; padding: 14px; background: #f6f8fa; }}
  .controls label {{ display: block; margin: 10px 0; font-size: 14px; }}
  .variant-grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; }}
  .variant-grid figure {{ margin: 0; font-size: 12px; color: #59636e; }}
  .variant-grid img {{ width: 100%; border: 1px solid #d0d7de; border-radius: 6px; }}
  pre {{ background: #f6f8fa; border: 1px solid #d0d7de; border-radius: 8px; padding: 16px;
         overflow-x: auto; font-size: 12px; white-space: pre-wrap; }}
  .current-cover {{ width: 240px; border: 1px solid #d0d7de; border-radius: 8px; }}
</style>
</head>
<body>
<main>
  <div class="issue">
    <div class="eyebrow">citypods \u00b7 sub-issue of <a href="#">
      #{PARENT_ISSUE} Add city: {_html_escape(label)}</a>
      \u00b7 labels: <span class="badge rec">city-logo</span>
      <span class="badge rec">needs:logo-review</span></div>
    <h1>City logo review: {_html_escape(label)}</h1>
    <p class="muted">Entity <code>{_html_escape(slug)}</code>
      \u00b7 key <code>{_html_escape(key)}</code>
      \u00b7 trigger: <code>{_html_escape(trigger)}</code></p>
    <div class="note"><strong>Interactive prototype.</strong> The duotone box updates the
      final cover preview. On real GitHub issues the boxes are static; the generated markdown
      shows both cover variants for each option.</div>

    <h2>Choose one logo option</h2>
    <div class="options">
      {"".join(option_cards)}
    </div>

    <h2>Cover options</h2>
    <div class="controls">
      <label><input type="checkbox" id="duotone"> Convert logo to duotone
        (use the city brand color scheme)</label>
      {current_block}
    </div>

    <h2>Final cover preview</h2>
    <div class="preview-wrap">
      <img id="cover" src="{covers_embedded[str(options[0]["id"])]["normal"]}"
           alt="Final cover preview">
      <div class="controls">
        <div><strong id="preview-title">Option {options[0]["id"]} \u2014
          {_html_escape(options[0]["method"])}</strong></div>
        <div class="muted" id="preview-detail">Normal</div>
        <p class="muted">The normal banner uses the chosen logo's detected colors. The
          duotone cover maps the logo to the city's brand colors. The banner shows the city
          name and the rest of the feed title.</p>
      </div>
    </div>

    <h2>All cover variants</h2>
    {"".join(all_variants)}

    <h2>Proposed GitHub issue markdown</h2>
    <pre>{markdown}</pre>
  </div>
</main>
<script>
const covers = {json.dumps(covers_embedded)};
const methods = {json.dumps({str(o["id"]): o["method"] for o in options})};
const optionChecks = [...document.querySelectorAll(".option-check")];
const duotone = document.getElementById("duotone");
const cover = document.getElementById("cover");
const title = document.getElementById("preview-title");
const detail = document.getElementById("preview-detail");
function currentOption() {{
  const hit = optionChecks.find((c) => c.checked);
  return hit ? hit.dataset.option : "1";
}}
function update() {{
  const id = currentOption();
  const d = duotone.checked;
  const variant = d ? "duotone" : "normal";
  cover.src = covers[id][variant];
  title.textContent = "Option " + id + " \u2014 " + methods[id];
  detail.textContent = d ? "Duotone" : "Normal";
}}
optionChecks.forEach((check) => check.addEventListener("change", () => {{
  if (check.checked) {{
    optionChecks.forEach((other) => {{ if (other !== check) other.checked = false; }});
  }} else if (!optionChecks.some((c) => c.checked)) {{
    check.checked = true;
  }}
  update();
}}));
duotone.addEventListener("change", update);
update();
</script>
</body>
</html>
"""


def _index_html(entries: list[dict]) -> str:
    tabs = []
    frames = []
    summaries = {}
    for i, entry in enumerate(entries):
        active = " active" if i == 0 else ""
        slug = entry["slug"]
        tabs.append(
            f'<button class="tab{active}" data-slug="{_html_escape(slug)}">'
            f"{_html_escape(entry['label'])}</button>"
        )
        preview_html = (entry["out"] / "preview.html").read_text()
        frames.append(
            f'<iframe class="frame{active}" data-slug="{_html_escape(slug)}" '
            f'title="{_html_escape(entry["label"])} logo review prototype" '
            f'srcdoc="{_html_escape(preview_html)}"></iframe>'
        )
        summaries[slug] = (
            f"{entry['label']} \u00b7 entity {slug} \u00b7 {len(entry['options'])} logo options "
            f"\u00b7 banner text: {entry['banner_title']}"
        )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>City logo review prototypes</title>
<style>
  :root {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
  body {{ margin: 0; background: #f6f8fa; color: #1f2328; }}
  header {{ max-width: 1080px; margin: 0 auto; padding: 20px 22px 10px; }}
  h1 {{ margin: 0 0 6px; font-size: 24px; }}
  .muted {{ color: #59636e; font-size: 14px; }}
  .tabs {{ display: flex; gap: 8px; margin-top: 12px; }}
  .tab {{ border: 1px solid #d0d7de; background: #fff; border-radius: 8px;
          padding: 8px 14px; font-size: 14px; cursor: pointer; }}
  .tab.active {{ background: #0969da; border-color: #0969da; color: #fff; }}
  .frame {{ display: none; width: 100%; height: calc(100vh - 150px); min-height: 720px;
            border: 0; }}
  .frame.active {{ display: block; }}
</style>
</head>
<body>
<header>
  <h1>City logo review prototypes</h1>
  <p class="muted" id="summary"></p>
  <div class="tabs">{"".join(tabs)}</div>
  <p class="muted">Three cities with different logo shapes, titles, and colors. The banner
    always shows the city name and the rest of the feed title.</p>
</header>
{"".join(frames)}
<script>
const summaries = {json.dumps(summaries)};
const tabs = [...document.querySelectorAll(".tab")];
const frames = [...document.querySelectorAll(".frame")];
function show(slug) {{
  tabs.forEach((tab) => tab.classList.toggle("active", tab.dataset.slug === slug));
  frames.forEach((frame) => frame.classList.toggle("active", frame.dataset.slug === slug));
  document.getElementById("summary").textContent = summaries[slug] || "";
}}
tabs.forEach((tab) => tab.addEventListener("click", () => show(tab.dataset.slug)));
show(tabs[0].dataset.slug);
</script>
</body>
</html>
"""


def _build_city(city, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    label = _city_label(city)
    key = author_key(city)
    options = _load_options(city, out)
    if not options:
        raise SystemExit(f"no benchmark options found for {city.slug}")
    _render_all(city, options, out)
    for trigger, name in (
        ("existing seal review", "issue.md"),
        ("source changed since last approval", "issue-refresh.md"),
    ):
        (out / name).write_text(_issue_markdown(label, city.slug, key, options, trigger=trigger))
    (out / "preview.html").write_text(
        _preview_html(label, city.slug, key, options, "existing seal review", out)
    )
    summary = [
        {
            "id": o["id"],
            "method": o["method"],
            "recommended": o["recommended"],
            "size": [o["width"], o["height"]],
            "aspect": o["aspect"],
            "detected": o["detected"],
            "light_logo": o["light_logo"],
            "source_url": o["source_url"],
            "covers": o["covers"],
        }
        for o in options
    ]
    (out / "prototype.json").write_text(json.dumps(summary, indent=2) + "\n")
    return {
        "slug": city.slug,
        "label": label,
        "key": key,
        "out": out,
        "options": options,
        "banner_title": _banner_title(city),
    }


def main() -> int:
    site = load_site_config(ROOT / "config" / "site_config.yml")
    cities = {c.slug: c for c in load_city_configs(ROOT / "config", site.get("defaults", {}))}
    missing = [slug for slug in CITIES if slug not in cities]
    if missing:
        raise SystemExit(f"unknown city slug(s): {', '.join(missing)}")
    entries = []
    for slug in CITIES:
        out = OUT_ROOT / slug
        entry = _build_city(cities[slug], out)
        entries.append(entry)
        print(f"wrote prototype for {slug} to {out}")
    (OUT_ROOT / "index.html").write_text(_index_html(entries))
    print(f"wrote index to {OUT_ROOT / 'index.html'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
