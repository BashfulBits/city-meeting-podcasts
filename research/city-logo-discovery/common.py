"""Shared helpers for the city logo discovery experiment."""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse

from PIL import Image

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "cache"
OUT = ROOT / "out"
CACHE.mkdir(exist_ok=True)
OUT.mkdir(exist_ok=True)

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
CURL_DEFAULT_UA = "curl/8.7.1"
WIKI_UA = (
    "citypods-logo-research/1.0 "
    "(https://github.com/BashfulBits/city-meeting-podcasts) python-requests"
)


def _is_wiki(url: str) -> bool:
    h = host_of(url)
    return h.endswith(("wikimedia.org", "wikipedia.org", "wikidata.org"))


# Catalog entities from config/cities/*.yml (12 entities), plus 17 extra Texas cities
# used to widen the benchmark. `type` is city or county.
CATALOG = [
    ("addison-tx", "Addison", "TX", "city", "https://www.addisontx.gov"),
    ("arlington-tx", "Arlington", "TX", "city", "https://www.arlingtontx.gov"),
    ("austin-tx", "Austin", "TX", "city", "https://www.austintexas.gov"),
    ("dallas-tx", "Dallas", "TX", "city", "https://dallascityhall.com"),
    ("denton-county-tx", "Denton County", "TX", "county", "https://www.dentoncounty.gov"),
    ("denton-tx", "Denton", "TX", "city", "https://www.cityofdenton.com"),
    ("fort-worth-tx", "Fort Worth", "TX", "city", "https://www.fortworthtexas.gov"),
    ("gainesville-tx", "Gainesville", "TX", "city", "https://www.gainesville.tx.us"),
    ("pflugerville-tx", "Pflugerville", "TX", "city", "https://www.pflugervilletx.gov"),
    ("san-antonio-tx", "San Antonio", "TX", "city", "https://www.sa.gov"),
    ("travis-county-tx", "Travis County", "TX", "county", "https://www.traviscountytx.gov"),
    ("waco-tx", "Waco", "TX", "city", "https://www.waco-texas.com"),
]

EXTRA = [
    ("houston-tx", "Houston", "TX", "city", "https://www.houstontx.gov"),
    ("plano-tx", "Plano", "TX", "city", "https://www.plano.gov"),
    ("frisco-tx", "Frisco", "TX", "city", "https://www.friscotexas.gov"),
    ("garland-tx", "Garland", "TX", "city", "https://www.garlandtx.gov"),
    ("el-paso-tx", "El Paso", "TX", "city", "https://www.elpasotexas.gov"),
    ("amarillo-tx", "Amarillo", "TX", "city", "https://www.amarillo.gov"),
    ("corpus-christi-tx", "Corpus Christi", "TX", "city", "https://www.corpuschristitx.gov"),
    ("abilene-tx", "Abilene", "TX", "city", "https://www.abilenetx.gov"),
    ("round-rock-tx", "Round Rock", "TX", "city", "https://www.roundrocktexas.gov"),
    ("san-marcos-tx", "San Marcos", "TX", "city", "https://www.sanmarcostx.gov"),
    ("college-station-tx", "College Station", "TX", "city", "https://www.cstx.gov"),
    ("sugar-land-tx", "Sugar Land", "TX", "city", "https://www.sugarlandtx.gov"),
    ("grand-prairie-tx", "Grand Prairie", "TX", "city", "https://www.gptx.org"),
    ("mesquite-tx", "Mesquite", "TX", "city", "https://www.cityofmesquite.com"),
    ("killeen-tx", "Killeen", "TX", "city", "https://www.killeentexas.gov"),
    ("new-braunfels-tx", "New Braunfels", "TX", "city", "https://www.newbraunfels.gov"),
    ("league-city-tx", "League City", "TX", "city", "https://www.leaguecitytx.gov"),
]

SITES = [
    dict(slug=s, name=n, state=st, kind=k, url=u, catalog=True) for s, n, st, k, u in CATALOG
] + [dict(slug=s, name=n, state=st, kind=k, url=u, catalog=False) for s, n, st, k, u in EXTRA]
SITE_BY_SLUG = {s["slug"]: s for s in SITES}


def host_of(url: str) -> str:
    try:
        h = (urlparse(url).hostname or "").lower()
        return h.removeprefix("www.")
    except Exception:
        return ""


def same_site(a: str, b: str) -> bool:
    ha, hb = host_of(a), host_of(b)
    if not ha or not hb:
        return False
    return ha == hb or ha.endswith("." + hb) or hb.endswith("." + ha)


def _validate_fetch_url(url: str) -> None:
    repo = ROOT.parent.parent
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    from citypods.security import validate_source_url

    validate_source_url(url, resolve=True)


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_fetch_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _curl(url: str, ua: str | None, max_time: int) -> tuple[bytes, int, str]:
    try:
        _validate_fetch_url(url)
        request = urllib.request.Request(url, headers={"User-Agent": ua or BROWSER_UA})
        opener = urllib.request.build_opener(_GuardedRedirect())
        with opener.open(request, timeout=max_time) as response:  # noqa: S310
            final = response.geturl()
            _validate_fetch_url(final)
            return response.read(), response.status, final
    except urllib.error.HTTPError as exc:
        return exc.read(), exc.code, exc.geturl() or url
    except Exception:
        return b"", 0, url


def fetch_bytes(
    url: str, *, max_time: int = 25, accept_ua: str | None = None
) -> tuple[bytes, int, str]:
    """Fetch with curl (default UA first; some municipal WAFs block browser UAs)."""
    if accept_ua is None and _is_wiki(url):
        accept_ua = WIKI_UA
    key = hashlib.sha1((url + "|" + (accept_ua or "auto")).encode()).hexdigest()
    cpath = CACHE / "http" / key
    cpath.parent.mkdir(exist_ok=True)
    meta_path = cpath.with_suffix(".meta")
    if cpath.exists() and meta_path.exists():
        code, final = meta_path.read_text().split(" ", 1)
        return cpath.read_bytes(), int(code), final
    attempts = [accept_ua] if accept_ua else [None, CURL_DEFAULT_UA, BROWSER_UA]
    body, code, final = b"", 0, url
    for round_no in range(3):
        for ua in attempts:
            body, code, final = _curl(url, ua, max_time)
            if code == 200 and body:
                break
        if code != 429:
            break
        time.sleep(1.5 * (round_no + 1))
    if code == 200:
        cpath.write_bytes(body)
        meta_path.write_text(f"{code} {final}")
    return body, code, final


def fetch_text(url: str, *, max_time: int = 25) -> tuple[str, int, str]:
    body, code, final = fetch_bytes(url, max_time=max_time)
    return body.decode("utf-8", "replace"), code, final


def clean_url(url: str, base: str) -> str:
    if not url:
        return ""
    url = url.strip().strip("'\"")
    if url.startswith("data:") or url.startswith("javascript:") or url.startswith("#"):
        return ""
    return urljoin(base, url)


def split_srcset(srcset: str) -> str:
    """Pick the widest candidate from a srcset string."""
    best, best_w = "", -1
    for part in srcset.split(","):
        bits = part.strip().split()
        if not bits:
            continue
        u = bits[0]
        w = 0
        if len(bits) > 1 and bits[1].endswith("w"):
            try:
                w = int(bits[1][:-1])
            except ValueError:
                w = 0
        if w >= best_w:
            best, best_w = u, w
    return best


def safe_name(s: str, n: int = 40) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", s)[:n].strip("_")


def _has_content(im: Image.Image) -> bool:
    rgba = im.convert("RGBA")
    r, g, b, a = rgba.split()
    if a.getextrema() == (0, 0):
        return False
    if a.getextrema() != (255, 255):
        return True
    return any(ch.getextrema() != (255, 255) for ch in (r, g, b))


def _trim_alpha(im: Image.Image) -> Image.Image:
    rgba = im.convert("RGBA")
    bbox = rgba.getchannel("A").getbbox()
    if bbox and bbox != (0, 0, rgba.width, rgba.height):
        pad = 4
        box = (
            max(0, bbox[0] - pad),
            max(0, bbox[1] - pad),
            min(rgba.width, bbox[2] + pad),
            min(rgba.height, bbox[3] + pad),
        )
        return rgba.crop(box)
    return rgba


def _trim_white(im: Image.Image) -> Image.Image:
    rgb = im.convert("RGB")
    # bbox of non-near-white pixels
    from PIL import ImageChops

    diff = ImageChops.difference(rgb, Image.new("RGB", rgb.size, (255, 255, 255)))
    bbox = diff.convert("L").point(lambda v: 255 if v > 12 else 0).getbbox()
    if bbox:
        pad = 4
        box = (
            max(0, bbox[0] - pad),
            max(0, bbox[1] - pad),
            min(rgb.width, bbox[2] + pad),
            min(rgb.height, bbox[3] + pad),
        )
        rgb = rgb.crop(box)
    return rgb.convert("RGBA")


_SVG_HREF_RE = re.compile(r"""(?:xlink:href|href)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
_SVG_URL_RE = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)\s"']+))\s*\)""", re.I)
_SVG_BLOCKED_RE = re.compile(
    r"<\s*(?:script|foreignObject|iframe|object|embed)\b|<!ENTITY|<\?xml-stylesheet", re.I
)


def _svg_is_self_contained(raw: str) -> bool:
    if _SVG_BLOCKED_RE.search(raw) or "@import" in raw.lower():
        return False
    for match in _SVG_HREF_RE.finditer(raw):
        target = next((group for group in match.groups() if group is not None), "").strip()
        if not target:
            continue
        low = target.lower()
        if low.startswith("#") or low.startswith("data:image/"):
            continue
        return False
    for match in _SVG_URL_RE.finditer(raw):
        target = next((group for group in match.groups() if group is not None), "").strip()
        low = target.lower()
        if low.startswith("#") or low.startswith("data:image/"):
            continue
        return False
    return True


def render_svg_to_png(svg_path: Path, png_path: Path, size: int = 1000) -> bool:
    """Render an SVG to PNG. Uses ImageMagick for normal vector SVGs (keeps alpha and
    white marks visible on transparent); falls back to macOS Quick Look for SVGs that
    embed raster images or that ImageMagick renders blank (e.g. CivicPlus logo.svg)."""
    try:
        raw = svg_path.read_text(errors="ignore")
    except Exception:
        raw = ""
    if not raw or not _svg_is_self_contained(raw):
        return False
    if "data:image" not in raw:
        p = subprocess.run(
            [
                "magick",
                "-background",
                "none",
                "-density",
                "200",
                str(svg_path),
                "-resize",
                f"{size}x{size}",
                "PNG32:" + str(png_path),
            ],
            capture_output=True,
        )
        if p.returncode == 0 and png_path.exists():
            try:
                with Image.open(png_path) as im:
                    if _has_content(im):
                        _trim_alpha(im).save(png_path, "PNG")
                        return True
            except Exception:
                pass
    ql_dir = png_path.parent / (png_path.stem + ".ql")
    ql_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["qlmanage", "-t", "-s", str(size), "-o", str(ql_dir), str(svg_path)], capture_output=True
    )
    produced = ql_dir / (svg_path.name + ".png")
    ok = False
    if produced.exists():
        try:
            with Image.open(produced) as im:
                _trim_white(im).save(png_path, "PNG")
                ok = png_path.exists()
        except Exception:
            ok = False
    shutil.rmtree(ql_dir, ignore_errors=True)
    return ok


def download_image(
    url: str,
    dest_stem: Path,
    *,
    max_bytes: int = 20_000_000,
) -> dict:
    """Download an image (raster or SVG). Returns metadata with a PNG preview when possible."""
    dest_stem.parent.mkdir(parents=True, exist_ok=True)
    meta: dict = {"url": url, "ok": False}
    if (
        not url.lower()
        .split("?")[0]
        .endswith((".png", ".svg", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".avif", ".bmp"))
    ):
        # Try anyway if no extension, but skip obvious PDFs
        if ".pdf" in url.lower():
            return meta
    body, code, final = fetch_bytes(url, max_time=30)
    meta.update({"status": code, "final_url": final, "bytes": len(body)})
    if code != 200 or not body or len(body) > max_bytes:
        return meta
    raw_path = None
    if b"<svg" in body[:2000] or url.lower().split("?")[0].endswith(".svg"):
        raw_path = dest_stem.with_suffix(".svg")
        raw_path.write_bytes(body)
        png_path = dest_stem.with_suffix(".png")
        if not render_svg_to_png(raw_path, png_path):
            meta["error"] = "svg render failed"
            return meta
        with Image.open(png_path) as im:
            im.load()
            meta.update({"width": im.width, "height": im.height})
        meta.update({"ok": True, "raw": str(raw_path), "png": str(png_path), "kind": "svg"})
        return meta
    # raster
    try:
        with Image.open(io.BytesIO(body)) as im:
            im.load()
            meta["format"] = im.format
            meta["width"], meta["height"] = im.size
            # Convert to PNG preview (keeps alpha, flattens nothing for now)
            preview = dest_stem.with_suffix(".png")
            rgba = im.convert("RGBA")
            rgba.save(preview, "PNG")
            raw_path = dest_stem.with_suffix("." + (im.format or "img").lower())
            raw_path.write_bytes(body)
    except Exception as exc:
        meta["error"] = f"decode failed: {exc}"
        return meta
    meta.update({"ok": True, "raw": str(raw_path), "png": str(preview), "kind": "raster"})
    return meta


def http_status(url: str) -> int:
    _, code, _ = fetch_bytes(url, max_time=20)
    return code


def clear_module_cache() -> None:
    if CACHE.exists():
        shutil.rmtree(CACHE)
    CACHE.mkdir(exist_ok=True)
