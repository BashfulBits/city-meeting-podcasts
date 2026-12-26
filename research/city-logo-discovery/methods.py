"""Discovery methods evaluated against the current-logo benchmark."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote_plus, urlparse

from bs4 import BeautifulSoup
from common import (
    OUT,
    ROOT,
    WIKI_UA,
    clean_url,
    download_image,
    fetch_bytes,
    fetch_text,
    host_of,
    same_site,
    split_srcset,
)

REPO = ROOT.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

BENCH_DIR = OUT / "benchmark"
BENCH_DIR.mkdir(parents=True, exist_ok=True)

LOGO_RE = re.compile(r"\b(?:logos?|seals?|brand(?:ing)?|crests?|emblems?|wordmark)\b", re.I)
BAD_WORDS = (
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
    "alert",
    "statcounter",
    "analytics",
    "print-header-",
    "webfont",
)


def _save_result(method: str, slug: str, meta: dict) -> dict:
    out = {"method": method, "slug": slug, **meta}
    return out


# ---------------------------------------------------------------------------
# M1: Current baseline — Wikipedia/Commons "seal" search (scripts/fetch_seals.py)
# ---------------------------------------------------------------------------
def _load_fetch_seals():
    spec = importlib.util.spec_from_file_location(
        "citypods_fetch_seals", REPO / "scripts" / "fetch_seals.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def m1_wikipedia_seal(site: dict) -> dict:
    import requests

    from citypods.security import SecurityError, validate_source_url

    fs = _load_fetch_seals()
    method = "wiki_seal"
    author = (
        f"City of {site['name']}, {site['state']}"
        if site["kind"] == "city"
        else f"{site['name']}, {site['state']}"
    )
    name, state = fs.parse_author(author)
    session = requests.Session()
    session.headers.update({"User-Agent": WIKI_UA})
    try:
        title = fs._seal_title(session, name, state)
        if not title:
            return _save_result(
                method, site["slug"], {"status": "not_found", "author_parsed": f"{name}, {state}"}
            )
        import json as _json

        ibody, icode, _ = fetch_bytes(
            "https://en.wikipedia.org/w/api.php?action=query&titles="
            + quote_plus(title)
            + "&prop=imageinfo&iiprop=url%7Cextmetadata&iiurlwidth=1000&format=json"
        )
        if icode != 200:
            return _save_result(
                method,
                site["slug"],
                {"status": "error", "error": f"imageinfo http {icode}", "title": title},
            )
        page = next(iter(_json.loads(ibody).get("query", {}).get("pages", {}).values()), {})
        ii = (page.get("imageinfo") or [{}])[0]
        url = ii.get("thumburl") or ii.get("url") or ""
        if not url:
            return _save_result(method, site["slug"], {"status": "not_found", "title": title})
        try:
            validate_source_url(url, resolve=True)
        except SecurityError:
            return _save_result(
                method, site["slug"], {"status": "blocked_url", "title": title, "url": url}
            )
        dest = BENCH_DIR / method / site["slug"]
        import time as _time

        meta = download_image(url, dest)
        meta.update(
            {
                "status": "found" if meta.get("ok") else "download_failed",
                "title": title,
                "author_parsed": f"{name}, {state}",
            }
        )
        _time.sleep(0.7)
        return _save_result(method, site["slug"], meta)
    except Exception as exc:  # noqa: BLE001
        return _save_result(method, site["slug"], {"status": "error", "error": str(exc)[:200]})


# ---------------------------------------------------------------------------
# M2: Wikidata structured properties (P154 logo, P94 arms, P158 seal)
# ---------------------------------------------------------------------------
WIKIDATA_PROPS = [
    ("P154", "logo image"),
    ("P94", "coat of arms image"),
    ("P158", "seal image"),
    ("P8972", "small logo image"),
]


def _first_claim_value(entity: dict, prop: str) -> str | None:
    claims = entity.get("claims", {}).get(prop) or []
    # prefer normal/preferred rank; keep order otherwise
    ranked = sorted(
        claims,
        key=lambda c: {"preferred": 0, "normal": 1, "deprecated": 2}.get(
            c.get("rank", "normal"), 1
        ),
    )
    for c in ranked:
        try:
            dv = c["mainsnak"]["datavalue"]["value"]
            if isinstance(dv, str):
                return dv
        except Exception:
            continue
    return None


def m2_wikidata(site: dict) -> dict:
    method = "wikidata"
    slug = site["slug"]
    queries = [f"{site['name']}, {site['state']}", f"{site['name']} {site['state']}"]
    if site["kind"] == "county":
        queries.insert(0, f"{site['name']}, {site['state']}")
    import time

    try:
        candidate_ids: list[str] = []
        for q in queries:
            time.sleep(0.6)
            body, code, _ = fetch_bytes(
                "https://www.wikidata.org/w/api.php?"
                + f"action=wbsearchentities&search={quote_plus(q)}&language=en&uselang=en"
                + "&format=json&limit=10&type=item"
            )
            if code != 200:
                continue
            for hit in json.loads(body).get("search", []):
                qid = hit.get("id")
                if qid and qid not in candidate_ids:
                    candidate_ids.append(qid)
            if candidate_ids:
                break
        if not candidate_ids:
            return _save_result(method, slug, {"status": "not_found", "reason": "no entity"})
        ids = "|".join(candidate_ids[:12])
        time.sleep(0.6)
        body, code, _ = fetch_bytes(
            "https://www.wikidata.org/w/api.php?"
            + f"action=wbgetentities&ids={quote_plus(ids)}"
            + "&props=claims|descriptions|labels|sitelinks&languages=en&format=json"
        )
        if code != 200:
            return _save_result(method, slug, {"status": "error", "error": "wbgetentities failed"})
        entities = json.loads(body).get("entities", {})
        best, best_score = None, 0
        for qid, ent in entities.items():
            if "claims" not in ent:
                continue
            desc = ((ent.get("descriptions", {}).get("en") or {}).get("value") or "").lower()
            label = ((ent.get("labels", {}).get("en") or {}).get("value") or "").lower()
            score = 0
            if "texas" in desc:
                score += 20
            if site["kind"] in desc or "municipality" in desc:
                score += 10
            name_words = site["name"].lower().split()
            if all(w in label or w in desc for w in name_words):
                score += 5
            official = _first_claim_value(ent, "P856") or ""
            if official and same_site(official, site["url"]):
                score += 100
            # also match any official-website claim
            for c in ent.get("claims", {}).get("P856", []) or []:
                try:
                    val = c["mainsnak"]["datavalue"]["value"]
                    if isinstance(val, str) and same_site(val, site["url"]):
                        score += 100
                        break
                except Exception:
                    pass
            # site links can confirm
            enwiki = (ent.get("sitelinks", {}).get("enwiki") or {}).get("title") or ""
            if site["name"].lower() in enwiki.lower():
                score += 2
            if score > best_score:
                best, best_score = qid, score
        if not best or best_score < 10:
            return _save_result(
                method,
                slug,
                {
                    "status": "not_found",
                    "reason": f"no confident entity (best score {best_score})",
                    "candidates": candidate_ids[:3],
                },
            )
        ent = entities[best]
        props_found = {}
        chosen_file, chosen_prop = None, None
        for prop, label in WIKIDATA_PROPS:
            val = _first_claim_value(ent, prop)
            if val:
                props_found[prop] = val
                if chosen_file is None:
                    chosen_file, chosen_prop = val, f"{prop} ({label})"
        if not chosen_file:
            return _save_result(
                method,
                slug,
                {
                    "status": "not_found",
                    "qid": best,
                    "reason": "entity has no logo/seal claims",
                },
            )
        file_title = chosen_file if chosen_file.startswith("File:") else "File:" + chosen_file
        time.sleep(0.6)
        ibody, icode, _ = fetch_bytes(
            "https://commons.wikimedia.org/w/api.php?action=query&titles="
            + quote_plus(file_title)
            + "&prop=imageinfo&iiprop=url%7Cextmetadata&iiurlwidth=1000&format=json"
        )
        if icode != 200:
            return _save_result(
                method, slug, {"status": "error", "qid": best, "error": "commons imageinfo failed"}
            )
        pages = json.loads(ibody).get("query", {}).get("pages", {})
        page = next(iter(pages.values()), {})
        ii = (page.get("imageinfo") or [{}])[0]
        url = ii.get("thumburl") or ii.get("url") or ""
        ext = ii.get("extmetadata") or {}
        license_name = (ext.get("LicenseShortName") or {}).get("value", "")
        if not url:
            return _save_result(
                method, slug, {"status": "not_found", "qid": best, "file": chosen_file}
            )
        dest = BENCH_DIR / method / slug
        meta = download_image(url, dest)
        meta.update(
            {
                "status": "found" if meta.get("ok") else "download_failed",
                "qid": best,
                "property": chosen_prop,
                "file": chosen_file,
                "all_properties": props_found,
                "license": license_name,
            }
        )
        return _save_result(method, slug, meta)
    except Exception as exc:  # noqa: BLE001
        return _save_result(method, slug, {"status": "error", "error": str(exc)[:200]})


# ---------------------------------------------------------------------------
# M3: Official site metadata (JSON-LD, icons, manifest, og:image)
# ---------------------------------------------------------------------------
def _jsonld_logos(soup: BeautifulSoup, base: str) -> list[tuple[str, str]]:
    found = []
    for sc in soup.find_all("script", type="application/ld+json"):
        txt = sc.string or sc.get_text() or ""
        if '"logo"' not in txt.lower():
            continue
        try:
            data = json.loads(txt)
        except Exception:
            for mm in re.findall(r'"logo"\s*:\s*"([^"]+)"', txt):
                found.append((clean_url(mm, base), "jsonld"))
            for mm in re.findall(r'"logo"\s*:\s*\{[^}]*?"url"\s*:\s*"([^"]+)"', txt):
                found.append((clean_url(mm, base), "jsonld"))
            continue

        def walk(obj):
            if isinstance(obj, dict):
                if "logo" in obj:

                    def emit(lg):
                        if isinstance(lg, str):
                            found.append((clean_url(lg, base), "jsonld"))
                        elif isinstance(lg, dict):
                            u = lg.get("url") or lg.get("contentUrl") or ""
                            if u:
                                found.append((clean_url(u, base), "jsonld"))
                        elif isinstance(lg, list):
                            for item in lg:
                                emit(item)

                    emit(obj["logo"])
                for v in obj.values():
                    walk(v)
            elif isinstance(obj, list):
                for v in obj:
                    walk(v)

        walk(data)
    return [(u, s) for u, s in found if u.startswith(("http://", "https://"))]


def _size_score(sizes: str) -> int:
    best = 0
    for part in re.split(r"[\s,]+", (sizes or "").lower()):
        m = re.match(r"(\d+)x(\d+)", part)
        if m:
            best = max(best, int(m.group(1)) * int(m.group(2)))
        elif part == "any":
            best = max(best, 512 * 512)
    return best


def m3_site_metadata(site: dict) -> dict:
    method = "site_metadata"
    slug = site["slug"]
    try:
        html, code, final = fetch_text(site["url"], max_time=30)
        if code != 200 or not html:
            return _save_result(method, slug, {"status": "home_unreachable", "http": code})
        soup = BeautifulSoup(html, "html.parser")
        cands: list[dict] = []

        def add(url, source, priority):
            u = clean_url(url, final)
            if u.startswith(("http://", "https://")):
                cands.append({"url": u, "source": source, "priority": priority})

        for u, _s in _jsonld_logos(soup, final):
            add(u, "jsonld", 1)
        # manifest
        for link in soup.find_all("link", rel=True):
            rel = " ".join(
                link.get("rel") if isinstance(link.get("rel"), list) else [str(link.get("rel"))]
            )
            rl = rel.lower()
            href = link.get("href") or ""
            if "manifest" in rl and href:
                man_url = clean_url(href, final)
                mtext, mcode, mfinal = fetch_text(man_url, max_time=15)
                if mcode == 200:
                    try:
                        man = json.loads(mtext)
                        man_base = mfinal or man_url
                        for ic in man.get("icons", []) or []:
                            add(
                                clean_url(ic.get("src", ""), man_base),
                                "manifest",
                                2 + (0 if _size_score(ic.get("sizes", "")) >= 512 * 512 else 1),
                            )
                    except Exception:
                        pass
            if "apple-touch-icon" in rl and href:
                add(href, "apple-touch-icon", 3)
            elif "icon" in rl and href:
                add(href, "icon", 5)

        for m in soup.find_all("meta"):
            prop = (m.get("property") or m.get("name") or "").lower()
            if prop in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
                add(m.get("content") or "", prop, 4)

        if not cands:
            return _save_result(method, slug, {"status": "not_found", "reason": "no metadata"})
        # stable order by priority, then keep first per source
        cands.sort(key=lambda c: c["priority"])
        tried = []
        for cand in cands[:6]:
            dest = BENCH_DIR / method / slug
            meta = download_image(cand["url"], dest)
            tried.append({"url": cand["url"], "source": cand["source"], "ok": meta.get("ok")})
            if meta.get("ok") and meta.get("kind") and meta.get("width", 0) >= 16:
                meta.update({"status": "found", "source_type": cand["source"], "tried": tried[:4]})
                return _save_result(method, slug, meta)
        return _save_result(method, slug, {"status": "download_failed", "tried": tried})
    except Exception as exc:  # noqa: BLE001
        return _save_result(method, slug, {"status": "error", "error": str(exc)[:200]})


# ---------------------------------------------------------------------------
# M4: Official site header/CSS/brand-page crawl
# ---------------------------------------------------------------------------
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


def _extract_candidates(html: str, base_url: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict] = []

    def add(url, source, **kw):
        u = clean_url(url, base_url)
        if not u or not u.startswith(("http://", "https://")):
            return
        low = u.lower().split("?")[0]
        if low.endswith((".pdf", ".zip", ".doc", ".docx")):
            return
        out.append({"url": u, "source": source, **kw})

    for link in soup.find_all("link", rel=True):
        rel = " ".join(
            link.get("rel") if isinstance(link.get("rel"), list) else [str(link.get("rel"))]
        )
        rl = rel.lower()
        href = link.get("href") or ""
        if "manifest" in rl and href:
            man_url = clean_url(href, base_url)
            mtext, mcode, mfinal = fetch_text(man_url, max_time=15)
            if mcode == 200:
                try:
                    man = json.loads(mtext)
                    man_base = mfinal or man_url
                    for ic in man.get("icons", []) or []:
                        add(
                            clean_url(ic.get("src", ""), man_base),
                            "manifest",
                            context=(ic.get("src", "") + " manifest " + str(ic.get("sizes", ""))),
                        )
                except Exception:
                    pass
        elif "apple-touch-icon" in rl and href:
            add(href, "apple-touch-icon", context="apple touch icon")
        elif "icon" in rl and href:
            add(href, "icon", context="favicon icon")

    for m in soup.find_all("meta"):
        prop = (m.get("property") or m.get("name") or "").lower()
        if prop in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
            add(m.get("content") or "", "meta", context=prop)

    for u, _s in _jsonld_logos(soup, base_url):
        add(u, "jsonld", context="json-ld logo")

    for im in soup.find_all("img"):
        src = ""
        for attr in ("src", "data-src", "data-lazy-src", "srcset", "data-srcset"):
            raw_src = im.get(attr) or ""
            if attr.endswith("srcset"):
                raw_src = split_srcset(raw_src)
            candidate = clean_url(raw_src, base_url)
            if candidate.startswith(("http://", "https://")):
                src = raw_src
                break
        alt = im.get("alt") or ""
        title = im.get("title") or ""
        cls = " ".join(im.get("class") or [])
        iid = im.get("id") or ""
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
            pctx = (
                " ".join(parent.get("class") or [])
                + " "
                + (parent.get("id") or "")
                + " "
                + (parent.get("aria-label") or "")
            )
            if LOGO_RE.search(pctx) or any(
                k in pctx.lower() for k in ("header", "masthead", "site-", "bannerObject")
            ):
                anc.append(pctx[:80])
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
        add(ob.get("data") or ob.get("src") or "", "object", context=str(ob)[:200])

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
                {"url": "", "source": "inline_svg", "context": ctx[:300], "svg_markup": str(svg)}
            )

    # CSS background-image rules containing logos
    seen_css = set()
    for link in soup.find_all("link", rel=True):
        rel = link.get("rel") if isinstance(link.get("rel"), list) else [str(link.get("rel"))]
        if not any("stylesheet" in r.lower() for r in rel):
            continue
        u = clean_url(link.get("href") or "", base_url)
        if not u or "googleapis" in u or u in seen_css:
            continue
        seen_css.add(u)
        css, code, final = fetch_text(u, max_time=20)
        if code != 200 or not css:
            continue
        for m in re.finditer(r"([^{}]{0,200})\{([^{}]*)\}", css):
            sel, body = m.group(1), m.group(2)
            urls = re.findall(r"url\(\s*[\"']?([^)\"']+)", body)
            if not urls:
                continue
            sl = sel.lower()
            if LOGO_RE.search(sl) or "header-site-logo" in sl or "masthead" in sl:
                for raw in urls[:2]:
                    cu = clean_url(raw, final)
                    if cu.startswith(("http://", "https://")):
                        out.append(
                            {"url": cu, "source": "css", "context": (sel.strip() + " " + raw)[:300]}
                        )
        for raw in re.findall(r"url\(\s*[\"']?([^)\"']+)", css):
            if LOGO_RE.search(raw):
                cu = clean_url(raw, final)
                if cu.startswith(("http://", "https://")):
                    out.append({"url": cu, "source": "css", "context": raw[:300]})
    return out


def _find_brand_pages(html: str, base_url: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    found, seen = [], set()
    for a in soup.find_all("a", href=True):
        u = clean_url(a["href"], base_url)
        if not u.startswith(("http://", "https://")) or not same_site(u, base_url):
            continue
        text = " ".join(
            [
                a.get_text(" ", strip=True),
                a.get("aria-label") or "",
                a.get("title") or "",
                a["href"],
            ]
        ).lower()
        if any(k in text for k in BRAND_WORDS):
            if u in seen:
                continue
            seen.add(u)
            found.append(u)
    return found[:10]


SUBBRAND_WORDS = (
    "downtown",
    "chamber",
    "tourism",
    "visitor",
    "convention",
    "certificate",
    "achievement",
    "award",
    "accredited",
    "scenic city",
    "tree city",
    "silver star",
    "financial reporting",
    "best place",
    "anniversary",
    "communications",
    "marketing",
    "shop rock",
    "what's up",
    "holiday schedule",
    "150th",
    "spaces",
)


def _crawl_score(c: dict, depth: int = 0) -> float:
    url = c.get("url", "")
    path = urlparse(url).path.lower()
    base = path.rsplit("/", 1)[-1]
    alt_title = (c.get("alt", "") + " " + c.get("title", "")).lower()
    label_ctx = " ".join(
        [
            alt_title,
            base,
            (c.get("img_class", "") or "").lower(),
            (c.get("link_context", "") or "").lower(),
        ]
    )
    ctx = (c.get("context", "") + " " + url).lower()
    s = 0.0
    if LOGO_RE.search(ctx):
        s += 4
    if "logo" in base or "logo" in alt_title:
        s += 2
    if "seal" in ctx:
        s += 1
    if any(k in ctx for k in ("header", "masthead", "header-site-logo")):
        s += 3
    if "bannero" in ctx or "site-logo" in ctx or "sitelogo" in ctx:
        s += 6
    if "print-header" in ctx or "print-logo" in ctx:
        s += 3
    has_signal = bool(
        LOGO_RE.search(ctx)
        or "logo" in base
        or "logo" in alt_title
        or "bannero" in ctx
        or "header-site-logo" in ctx
        or "print-header" in ctx
        or "print-logo" in ctx
        or "site-logo" in ctx
        or "sitelogo" in ctx
    )
    if not has_signal:
        return -100.0
    if c["source"] == "css":
        s += 3
    if c["source"] == "inline_svg":
        s += 2
    if c["source"] == "jsonld":
        s -= 5
    if c["source"] == "manifest":
        s -= 2
    if c["source"] == "meta":
        s -= 6
    if path.endswith(".svg"):
        s += 2
    if "logo-mobile" in path or "mobile" in path:
        s -= 4
    if "sprite" in ctx:
        s -= 14
    if "icon" in base or "icon-" in base:
        s -= 4
    if re.search(r"-\d+x\d+\.(?:png|jpe?g|webp)$", base):
        s -= 4
    if any(b in ctx for b in BAD_WORDS):
        s -= 6
    if any(k in label_ctx for k in ("footer",)):
        s -= 2
    if c["source"] == "icon":
        s -= 3
    if c["source"] == "apple-touch-icon":
        s += 1
    # Prefer the city's own homepage header/brand asset over sub-brand pages.
    if depth == 0:
        s += 3
    else:
        s -= 3
    if any(k in label_ctx for k in SUBBRAND_WORDS):
        s -= 8
    return s


def m4_site_crawl(site: dict) -> dict:
    method = "site_crawl"
    slug = site["slug"]
    try:
        html, code, final = fetch_text(site["url"], max_time=30)
        if code != 200 or not html:
            return _save_result(method, slug, {"status": "home_unreachable", "http": code})
        cands = _extract_candidates(html, final)
        for c in cands:
            c["depth"] = 0
        pages = _find_brand_pages(html, final)
        for purl in pages[:4]:
            phtml, pcode, pfinal = fetch_text(purl, max_time=25)
            if pcode != 200 or not phtml:
                continue
            extra = _extract_candidates(phtml, pfinal)
            for c in extra:
                c["depth"] = 1
            cands.extend(extra)
        # dedupe
        seen, uniq = set(), []
        for c in cands:
            key = c.get("url") or ("svg:" + str(hash(c.get("svg_markup", ""))))
            if key in seen:
                continue
            seen.add(key)
            c["score"] = round(_crawl_score(c, c.get("depth", 0)), 2)
            uniq.append(c)
        uniq.sort(key=lambda c: c["score"], reverse=True)
        # try candidates, keep valid ones, pick best score + resolution bonus
        ranked = []
        tried = 0
        for c in uniq:
            if tried >= 10:
                break
            if c.get("score", 0) <= 0:
                continue
            c = dict(c)
            stem = BENCH_DIR / method / f"{slug}__{tried:02d}"
            tried += 1
            meta = download_image(c["url"], stem) if c["url"] else _save_inline_svg(c, stem)
            if not meta.get("ok"):
                continue
            w, h = meta.get("width", 0), meta.get("height", 0)
            if min(w, h) < 24:
                continue
            maxdim = max(w, h)
            ratio = maxdim / max(1, min(w, h))
            res_bonus = 4 if maxdim >= 600 else 3 if maxdim >= 300 else 2 if maxdim >= 150 else 0
            if maxdim < 64:
                res_bonus -= 4
            if ratio > 12:
                res_bonus -= 3
            meta["crawl_score"] = c.get("score", 0)
            meta["context"] = c.get("context", "")[:250]
            meta["candidate_source"] = c.get("source")
            meta["rank_score"] = round(c.get("score", 0) + res_bonus, 2)
            meta["stem"] = str(stem)
            ranked.append(meta)
        if not ranked:
            return _save_result(method, slug, {"status": "not_found", "pages": pages[:4]})
        ranked.sort(key=lambda m: m["rank_score"], reverse=True)
        chosen = ranked[0]
        # copy chosen preview to canonical path
        import shutil

        canonical = BENCH_DIR / method / f"{slug}.png"
        shutil.copy(chosen["png"], canonical)
        chosen.update(
            {
                "status": "found",
                "png": str(canonical),
                "top_candidates": [
                    {
                        "rank_score": m["rank_score"],
                        "url": m.get("url", ""),
                        "source": m.get("candidate_source"),
                        "size": [m.get("width"), m.get("height")],
                    }
                    for m in ranked[:3]
                ],
                "pages": pages[:4],
            }
        )
        return _save_result(method, slug, chosen)
    except Exception as exc:  # noqa: BLE001
        return _save_result(method, slug, {"status": "error", "error": str(exc)[:200]})


def _save_inline_svg(c: dict, stem: Path) -> dict:
    from common import render_svg_to_png
    from PIL import Image

    stem.parent.mkdir(parents=True, exist_ok=True)
    svg_path = stem.with_suffix(".svg")
    svg_path.write_text(c["svg_markup"])
    png_path = stem.with_suffix(".png")
    if not render_svg_to_png(svg_path, png_path):
        return {"ok": False}
    with Image.open(png_path) as im:
        w, h = im.size
    return {
        "ok": True,
        "url": "",
        "width": w,
        "height": h,
        "kind": "svg",
        "png": str(png_path),
        "raw": str(svg_path),
    }


# ---------------------------------------------------------------------------
# M5: Logo CDN / favicon services keyed by official domain
# ---------------------------------------------------------------------------
def m5_logo_cdn(site: dict) -> dict:
    method = "logo_cdn"
    slug = site["slug"]
    domain = host_of(site["url"])
    try:
        bbody, bcode, _ = fetch_bytes(f"https://api.brandfetch.io/v2/search/{domain}")
        bf_icon = ""
        bf_meta = {}
        if bcode == 200:
            try:
                hits = json.loads(bbody)
                for hit in hits:
                    if hit.get("domain", "").removeprefix("www.") == domain:
                        bf_icon = hit.get("icon", "")
                        bf_meta = {
                            "brandId": hit.get("brandId"),
                            "name": hit.get("name"),
                            "verified": hit.get("verified"),
                            "qualityScore": hit.get("qualityScore"),
                        }
                        break
            except Exception:
                pass
        candidates = []
        if bf_icon:
            big = bf_icon.replace("/w/128/h/128/", "/w/512/h/512/")
            candidates.append(("brandfetch", big))
        g_icon = f"https://www.google.com/s2/favicons?domain={domain}&sz=256"
        candidates.append(("google_favicon", g_icon))
        candidates.append(("icon_horse", f"https://icon.horse/icon/{domain}"))
        candidates.append(("unavatar", f"https://unavatar.io/{domain}"))
        tried = []
        for name, url in candidates:
            dest = BENCH_DIR / method / slug
            meta = download_image(url, dest)
            tried.append(
                {"provider": name, "ok": meta.get("ok"), "size": meta.get("width")}
                if meta.get("ok")
                else {"provider": name, "ok": False}
            )
            if meta.get("ok"):
                meta.update(
                    {"status": "found", "provider": name, "brandfetch": bf_meta, "tried": tried}
                )
                return _save_result(method, slug, meta)
        return _save_result(method, slug, {"status": "not_found", "tried": tried})
    except Exception as exc:  # noqa: BLE001
        return _save_result(method, slug, {"status": "error", "error": str(exc)[:200]})


# ---------------------------------------------------------------------------
# M6: Web image search (Bing) filtered to the official domain
# ---------------------------------------------------------------------------
def m6_image_search(site: dict) -> dict:
    method = "image_search"
    slug = site["slug"]
    query = f'"{site["name"]}" {site["state"]} official city logo'
    url = f"https://www.bing.com/images/search?q={quote_plus(query)}&form=HDRSC2"
    try:
        import html as html_mod

        raw, code, _ = fetch_text(url, max_time=25)
        if code != 200:
            return _save_result(
                method, slug, {"status": "not_found", "reason": "http_error", "http": code}
            )
        results = []
        for m in re.findall(r'm="(\{[^"]+\})"', raw):
            try:
                d = json.loads(html_mod.unescape(m))
                results.append(d)
            except Exception:
                continue
        if not results:
            return _save_result(method, slug, {"status": "not_found", "reason": "no results"})
        official = [
            d
            for d in results
            if same_site(d.get("purl", ""), site["url"])
            or same_site(d.get("murl", ""), site["url"])
        ]
        picked = official[0] if official else None
        meta = {
            "query": query,
            "n_results": len(results),
            "n_official": len(official),
            "top_results": [(d.get("murl"), d.get("purl")) for d in results[:3]],
        }
        if not picked:
            meta["status"] = "not_found"
            return _save_result(method, slug, meta)
        dest = BENCH_DIR / method / slug
        dl = download_image(picked.get("murl", ""), dest)
        dl.update(meta)
        dl["status"] = "found" if dl.get("ok") else "download_failed"
        return _save_result(method, slug, dl)
    except Exception as exc:  # noqa: BLE001
        return _save_result(method, slug, {"status": "error", "error": str(exc)[:200]})


METHODS = [
    ("wiki_seal", m1_wikipedia_seal),
    ("wikidata", m2_wikidata),
    ("site_metadata", m3_site_metadata),
    ("site_crawl", m4_site_crawl),
    ("logo_cdn", m5_logo_cdn),
    ("image_search", m6_image_search),
]
