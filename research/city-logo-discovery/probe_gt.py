"""Probe official city sites and gather current-logo candidates for ground truth."""

from __future__ import annotations

import json
import re
import sys
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from common import (
    OUT,
    SITES,
    clean_url,
    download_image,
    fetch_text,
    same_site,
    split_srcset,
)

BRAND_WORDS = (
    "brand",
    "logo",
    "seal",
    "visual identity",
    "style guide",
    "media kit",
    "press kit",
    "graphics",
    "identity",
    "marketing",
    "communications",
)
LOGOISH = ("logo", "seal", "brand", "crest", "emblem", "wordmark", "visual identity")
LOGO_RE = re.compile(
    r"\b(?:logos?|seals?|brand(?:ing)?|crests?|emblems?|wordmark|masthead)\b", re.I
)
BADISH = (
    "favicon",
    "facebook",
    "twitter",
    "instagram",
    "linkedin",
    "youtube",
    "pinterest",
    "flickr",
    "tiktok",
    "social",
    "sprite",
    "spacer",
    "pixel",
    "arrow",
    "search",
    "menu",
    "close",
    "play",
    "mobile-app",
    "app-store",
    "google-play",
    "badge",
)


def extract_candidates(html: str, base_url: str) -> list[dict]:
    """Return candidate image dicts from one HTML page."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict] = []

    def add(url, source, **kw):
        u = clean_url(url, base_url)
        if not u or not u.startswith(("http://", "https://")):
            return
        if any(u.lower().split("?")[0].endswith(ext) for ext in (".pdf", ".zip", ".doc", ".docx")):
            return
        out.append({"url": u, "source": source, **kw})

    # link icons / manifest
    for link in soup.find_all("link", rel=True):
        rel = " ".join(
            link.get("rel") if isinstance(link.get("rel"), list) else [str(link.get("rel"))]
        )
        rel_l = rel.lower()
        href = link.get("href") or ""
        if "manifest" in rel_l and href:
            man_url = clean_url(href, base_url)
            mtext, mcode, _ = fetch_text(man_url, max_time=15)
            if mcode == 200:
                try:
                    man = json.loads(mtext)
                    for ic in man.get("icons", []) or []:
                        add(
                            ic.get("src", ""),
                            "manifest",
                            sizes=ic.get("sizes", ""),
                            anchor="manifest icon",
                            context=(ic.get("src", "") + " " + str(ic.get("sizes", ""))),
                        )
                except Exception:
                    pass
        elif "apple-touch-icon" in rel_l and href:
            add(href, "apple-touch-icon", sizes=link.get("sizes", ""), context="apple touch icon")
        elif "icon" in rel_l and href:
            add(href, "icon", sizes=link.get("sizes", ""), context="favicon icon")

    # meta
    for m in soup.find_all("meta"):
        prop = (m.get("property") or m.get("name") or "").lower()
        if prop in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
            add(m.get("content") or "", "meta", context=prop)

    # json-ld logos
    for sc in soup.find_all("script", type="application/ld+json"):
        txt = sc.string or sc.get_text() or ""
        if '"logo"' not in txt.lower():
            continue
        try:
            data = json.loads(txt)
        except Exception:
            for mm in re.findall(r'"logo"\s*:\s*(?:"([^"]+)"|\{([^}]+)\})', txt):
                if mm[0]:
                    add(mm[0], "jsonld", context="json-ld logo")
                else:
                    u = re.search(r'"url"\s*:\s*"([^"]+)"', mm[1])
                    if u:
                        add(u.group(1), "jsonld", context="json-ld logo")
            continue

        def walk(obj):
            if isinstance(obj, dict):
                if "logo" in obj:
                    lg = obj["logo"]
                    if isinstance(lg, str):
                        add(lg, "jsonld", context="json-ld logo")
                    elif isinstance(lg, dict) and lg.get("url"):
                        add(lg["url"], "jsonld", context="json-ld logo")
                    elif isinstance(lg, list):
                        for item in lg:
                            if isinstance(item, str):
                                add(item, "jsonld", context="json-ld logo")
                            elif isinstance(item, dict) and item.get("url"):
                                add(item["url"], "jsonld", context="json-ld logo")
                for v in obj.values():
                    walk(v)
            elif isinstance(obj, list):
                for v in obj:
                    walk(v)

        walk(data)

    # img / source tags with context
    for im in soup.find_all("img"):
        src = im.get("src") or im.get("data-src") or im.get("data-lazy-src") or ""
        if not src and im.get("srcset"):
            src = split_srcset(im.get("srcset") or "")
        if not src and im.get("data-srcset"):
            src = split_srcset(im.get("data-srcset") or "")
        alt = im.get("alt") or ""
        title = im.get("title") or ""
        cls = " ".join(im.get("class") or [])
        iid = im.get("id") or ""
        # ancestor context
        anc = []
        parent = im.parent
        depth = 0
        while (
            parent is not None
            and depth < 4
            and getattr(parent, "name", None) not in (None, "[document]")
        ):
            if parent.name in ("header", "nav", "footer", "main"):
                anc.append(parent.name)
                if parent.name == "main":
                    break
            pcls = " ".join(parent.get("class") or [])
            pid = parent.get("id") or ""
            pa = parent.get("aria-label") or ""
            if LOGO_RE.search(pcls + " " + pid + " " + pa) or any(
                k in (pcls + " " + pid + " " + pa).lower() for k in ("header", "masthead", "site-")
            ):
                anc.append((pcls + " " + pid + " " + pa)[:80])
            parent = parent.parent
            depth += 1
        a_tag = im.find_parent("a")
        a_ctx = ""
        if a_tag is not None:
            a_ctx = " ".join(
                [
                    a_tag.get("aria-label") or "",
                    a_tag.get("title") or "",
                    a_tag.get_text(" ", strip=True)[:60],
                    " ".join(a_tag.get("class") or []),
                    a_tag.get("href") or "",
                ]
            )[:120]
        add(
            src,
            "img",
            alt=alt[:100],
            title=title[:100],
            img_class=cls[:100],
            img_id=iid,
            ancestors=" ".join(anc)[:160],
            link_context=a_ctx,
            context=" ".join([src, alt, title, cls, iid, " ".join(anc), a_ctx])[:400],
        )

    for ob in soup.find_all(["object", "embed"]):
        src = ob.get("data") or ob.get("src") or ""
        add(src, "object", context=str(ob)[:200])

    # inline SVGs that look like a logo/header mark
    for svg in soup.find_all("svg"):
        ctx = " ".join(
            [
                " ".join(svg.get("class") or []),
                svg.get("id") or "",
                svg.get("aria-label") or "",
                (svg.find("title").get_text()[:80] if svg.find("title") else ""),
            ]
        )
        a_tag = svg.find_parent("a")
        if a_tag is not None:
            ctx += " " + " ".join(
                [
                    a_tag.get("aria-label") or "",
                    a_tag.get("title") or "",
                    " ".join(a_tag.get("class") or []),
                    a_tag.get("href") or "",
                    a_tag.get_text(" ", strip=True)[:40],
                ]
            )
        header = svg.find_parent(["header", "nav"])
        if LOGO_RE.search(ctx) or (header is not None and len(ctx.strip()) < 120):
            out.append(
                {
                    "url": "",
                    "source": "inline_svg",
                    "context": ctx[:300],
                    "svg_markup": str(svg),
                    "svg_index": len(out),
                }
            )
    return out


def find_brand_pages(html: str, base_url: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    found: list[tuple[str, str]] = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        u = clean_url(href, base_url)
        if not u.startswith(("http://", "https://")) or not same_site(u, base_url):
            continue
        text = " ".join(
            [a.get_text(" ", strip=True), a.get("aria-label") or "", a.get("title") or "", href]
        ).lower()
        if any(k in text for k in BRAND_WORDS):
            if u in seen:
                continue
            seen.add(u)
            found.append((u, a.get_text(" ", strip=True)[:60]))
    return found[:12]


def score_guess(c: dict) -> float:
    ctx = (c.get("context", "") + " " + c.get("url", "")).lower()
    s = 0.0
    if LOGO_RE.search(ctx):
        s += 3
    if "logo" in ctx:
        s += 3
    if "seal" in ctx:
        s += 1
    if any(k in ctx for k in ("header", "masthead", "site-", "header-site-logo")):
        s += 3
    if any(k in ctx for k in ("nav",)):
        s += 1
    if c["source"] in ("jsonld", "manifest"):
        s += 3
    if c["source"] == "css":
        s += 4
    if c["source"] == "inline_svg":
        s += 2
    if c["source"] == "meta":
        s -= 2  # og:image is often a photo
    if urlparse(c.get("url", "")).path.lower().endswith(".svg"):
        s += 2
    if urlparse(c.get("url", "")).path.lower().endswith("logo-mobile.svg"):
        s -= 2
    if any(b in ctx for b in BADISH):
        s -= 4
    if any(k in ctx for k in ("footer",)):
        s -= 2
    if c["source"] == "icon":
        s -= 2
    if c["source"] == "apple-touch-icon":
        s += 1
    return s


def extract_css_candidates(html: str, base_url: str) -> list[dict]:
    """Find logo images referenced from stylesheet background-image rules."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict] = []
    seen_css = set()
    for link in soup.find_all("link", rel=True):
        rel = link.get("rel") if isinstance(link.get("rel"), list) else [str(link.get("rel"))]
        if not any("stylesheet" in r.lower() for r in rel):
            continue
        href = link.get("href") or ""
        u = clean_url(href, base_url)
        if not u or "googleapis" in u or u in seen_css:
            continue
        seen_css.add(u)
        css, code, final = fetch_text(u, max_time=20)
        if code != 200 or not css:
            continue
        # rules with logo-ish selector and a background url
        for m in re.finditer(r"([^{}]{0,200})\{([^{}]*)\}", css):
            sel, body = m.group(1), m.group(2)
            urls = re.findall(r"url\(\s*[\"']?([^)\"']+)", body)
            if not urls:
                continue
            sl = sel.lower()
            if LOGO_RE.search(sl) or "header-site-logo" in sl or "masthead" in sl:
                for raw in urls[:2]:
                    cu = clean_url(raw, final)
                    if not cu.startswith(("http://", "https://")):
                        continue
                    out.append(
                        {
                            "url": cu,
                            "source": "css",
                            "context": (sel.strip() + " " + raw)[:300],
                        }
                    )
        # any background url whose path mentions logo/seal
        for raw in re.findall(r"url\(\s*[\"']?([^)\"']+)", css):
            if LOGO_RE.search(raw):
                cu = clean_url(raw, final)
                if cu.startswith(("http://", "https://")):
                    out.append({"url": cu, "source": "css", "context": raw[:300]})
    return out


def collect(site: dict) -> dict:
    slug = site["slug"]
    base = site["url"]
    html, code, final = fetch_text(base, max_time=30)
    result = {
        "slug": slug,
        "name": site["name"],
        "url": base,
        "home_status": code,
        "candidates": [],
        "pages": [],
    }
    if code != 200 or not html:
        return result
    cands = extract_candidates(html, final) + extract_css_candidates(html, final)
    for c in cands:
        c["page"] = final
        c["depth"] = 0
    pages = find_brand_pages(html, final)
    result["pages"] = [p[0] for p in pages]
    for purl, _label in pages[:4]:
        phtml, pcode, pfinal = fetch_text(purl, max_time=25)
        if pcode != 200 or not phtml:
            continue
        pc = extract_candidates(phtml, pfinal) + extract_css_candidates(phtml, pfinal)
        for c in pc:
            c["page"] = pfinal
            c["depth"] = 1
        cands.extend(pc)
    # dedupe by url or svg markup
    seen = set()
    uniq = []
    for c in cands:
        key = c.get("url") or ("svg:" + str(hash(c.get("svg_markup", ""))))
        if key in seen:
            continue
        seen.add(key)
        c["pre_score"] = round(score_guess(c), 2)
        uniq.append(c)
    uniq.sort(key=lambda c: c["pre_score"], reverse=True)
    result["candidates"] = uniq[:14]
    return result


def main():
    only = sys.argv[1:] or None
    out_dir = OUT / "gt_probe"
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {}
    for site in SITES:
        if only and site["slug"] not in only:
            continue
        slug = site["slug"]
        print("probe", slug, flush=True)
        res = collect(site)
        kept = []
        for i, c in enumerate(res["candidates"][:10]):
            stem = out_dir / slug / f"{i:02d}"
            meta = {
                "url": c.get("url", ""),
                "source": c["source"],
                "context": c.get("context", "")[:250],
                "alt": c.get("alt", ""),
                "page": c.get("page", ""),
                "pre_score": c.get("pre_score", 0),
            }
            if c["source"] == "inline_svg":
                svg_path = stem.with_suffix(".svg")
                svg_path.parent.mkdir(parents=True, exist_ok=True)
                svg_path.write_text(c["svg_markup"])
                meta["raw"] = str(svg_path)
                meta["png"] = str(stem.with_suffix(".png"))
                meta["kind"] = "svg"
                meta["ok"] = True
                import subprocess

                subprocess.run(
                    [
                        "magick",
                        "-background",
                        "none",
                        "-density",
                        "200",
                        str(svg_path),
                        "-resize",
                        "1000x1000>",
                        meta["png"],
                    ],
                    capture_output=True,
                )
            else:
                meta.update(download_image(c["url"], stem))
            if meta.get("ok"):
                kept.append(meta)
        res["candidates"] = kept
        manifest[slug] = res
        print(f"  home={res['home_status']} pages={len(res['pages'])} imgs={len(kept)}", flush=True)
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
