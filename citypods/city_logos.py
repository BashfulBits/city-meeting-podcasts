"""Reviewed city-logo refresh, approval, and operator overrides.

The 29-city benchmark (``research/city-logo-discovery/REPORT.md``) found the best fallback
chain for current official logos: ``site_crawl -> site_metadata -> logo_cdn``.

This module makes that chain review-first:

* Discovery never edits ``citypods/assets/seals/`` and never installs a logo by itself.
  It writes proposals under ``.citypods-state/city-logos/`` for a reviewer, with one image
  option per method (``site_crawl``, ``site_metadata``, ``logo_cdn``, ``seal_search``) so the
  reviewer can compare them. ``seal_search`` looks for the city seal on Wikipedia/Commons, so
  new cities get a seal option too. The first method that finds a logo is marked recommended.
* Refresh re-fetches an approved/override source URL. When that URL serves a different
  image, the fallback chain runs again and writes a new proposal. The active logo stays
  in place until a reviewer approves the proposal.
* A small candidate (longest side below 400 px) triggers an automatic similar-image
  search for a larger copy: other candidates from the same site, URL size variants, then
  official-domain Bing image results checked by perceptual hash.
* Approval copies the image to ``citypods/assets/logos/`` and records its source URL and
  hashes in ``manifest.json``. Operator overrides live in ``config/city_logos.yml`` and
  win over approved logos and legacy committed seals.
"""

from __future__ import annotations

import hashlib
import html as html_mod
import io
import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlparse

import yaml
from bs4 import BeautifulSoup
from PIL import Image, ImageChops

from citypods.http import DEFAULT_TIMEOUT, LIBRARY_USER_AGENT, make_session
from citypods.models import City
from citypods.security import validate_source_url

ROOT = Path(__file__).resolve().parent.parent
LOGO_DIR = Path(__file__).resolve().parent / "assets" / "logos"
SEAL_DIR = Path(__file__).resolve().parent / "assets" / "seals"
MANIFEST_PATH = LOGO_DIR / "manifest.json"
OVERRIDES_PATH = ROOT / "config" / "city_logos.yml"
DEFAULT_WORK_DIR = ROOT / ".citypods-state" / "city-logos"

# Correct marks at or below 400 px get a similar-image search.
SMALL_LOGO_MAX_DIM = 400
# Perceptual-hash distance (64-bit dHash) still counted as the same image.
SIMILAR_HASH_MAX_DISTANCE = 10

STATES = {"TX": "Texas"}
WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
# Wikimedia API policy requires a descriptive User-Agent (the browser UA gets 429).
WIKIMEDIA_USER_AGENT = "citypods/0.1 (https://github.com/BashfulBits/city-meeting-podcasts)"
SEAL_DENY_WORDS = (
    "school",
    "university",
    "academy",
    "company",
    " co.",
    "press",
    "lock",
    "crown",
    "cork",
    "marker",
    "railway",
    "railroad",
)
IMAGE_EXT = (".png", ".svg", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".avif", ".bmp")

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


def _iso(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def author_key_for(author: str) -> str:
    """Stable per-city key shared with cover art and committed seals."""
    slug = re.sub(r"[^a-z0-9]+", "-", (author or "").lower())
    return re.sub(r"-+", "-", slug).strip("-")


def parse_author(author: str) -> tuple[str, str]:
    a = (author or "").removeprefix("City of ").strip()
    if "," in a:
        name, st = a.rsplit(",", 1)
        return name.strip(), STATES.get(st.strip(), st.strip())
    return a, ""


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _same_site(a: str, b: str) -> bool:
    ha, hb = _host(a), _host(b)
    if not ha or not hb:
        return False
    return ha == hb or ha.endswith("." + hb) or hb.endswith("." + ha)


def _clean_url(url: str, base: str) -> str:
    url = (url or "").strip().strip("'\"")
    if not url or url.startswith(("data:", "javascript:", "#")):
        return ""
    try:
        return urljoin(base, url)
    except ValueError:
        return ""


def _split_srcset(srcset: str) -> str:
    best, best_w = "", -1
    for part in (srcset or "").split(","):
        bits = part.strip().split()
        if not bits:
            continue
        weight = 0
        if len(bits) > 1 and bits[1].endswith("w"):
            try:
                weight = int(bits[1][:-1])
            except ValueError:
                weight = 0
        if weight >= best_w:
            best, best_w = bits[0], weight
    return best


# ---------------------------------------------------------------------------
# Fetching (every production fetch goes through the SSRF gate)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FetchResponse:
    url: str
    status: int
    body: bytes
    final_url: str


class Fetcher(Protocol):
    def get(self, url: str, *, max_bytes: int = 20_000_000) -> FetchResponse: ...


class GuardedFetcher:
    """Requests fetcher that validates every URL against the SSRF gate first.

    City-site WAFs often block the browser User-Agent with 403 but answer the default
    requests User-Agent. A 403/406 retries once with that library User-Agent, then caches
    the host so later requests use it directly.
    """

    def __init__(self, session=None):
        self._session = session
        self._library_ua_hosts: set[str] = set()

    @staticmethod
    def _host(url: str) -> str:
        return (urlparse(url).hostname or "").lower()

    def _headers(self, url: str) -> dict[str, str] | None:
        host = self._host(url)
        if host.endswith((".wikipedia.org", ".wikimedia.org")):
            return {"User-Agent": WIKIMEDIA_USER_AGENT}
        if host in self._library_ua_hosts:
            return {"User-Agent": LIBRARY_USER_AGENT}
        return None

    def get(self, url: str, *, max_bytes: int = 20_000_000) -> FetchResponse:
        validate_source_url(url, resolve=True)
        if self._session is None:
            self._session = make_session()
        resp = self._session.get(url, timeout=DEFAULT_TIMEOUT, headers=self._headers(url))
        if self._headers(url) is None and resp.status_code in (403, 406):
            retry = self._session.get(
                url,
                timeout=DEFAULT_TIMEOUT,
                headers={"User-Agent": LIBRARY_USER_AGENT},
            )
            if retry.status_code == 200:
                for host in {self._host(url), self._host(retry.url or url)}:
                    if host:
                        self._library_ua_hosts.add(host)
                resp = retry
        body = resp.content
        if len(body) > max_bytes:
            raise ValueError(f"response too large: {len(body)} bytes")
        return FetchResponse(url=url, status=resp.status_code, body=body, final_url=resp.url)


def _safe_get(fetcher: Fetcher, url: str, *, max_bytes: int = 20_000_000):
    if not url or not url.startswith(("http://", "https://")):
        return None
    try:
        return fetcher.get(url, max_bytes=max_bytes)
    except Exception:
        return None


def _fetch_text(fetcher: Fetcher, url: str) -> tuple[str | None, str, int]:
    resp = _safe_get(fetcher, url, max_bytes=8_000_000)
    if resp is None:
        return None, url, 0
    return resp.body.decode("utf-8", "replace"), (resp.final_url or url), resp.status


# ---------------------------------------------------------------------------
# Image decoding, perceptual hashing, and candidate records
# ---------------------------------------------------------------------------


def _dhash(img: Image.Image) -> str:
    rgba = img.convert("RGBA")
    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
    gray = Image.alpha_composite(bg, rgba).convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = list(gray.tobytes())
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] < px[row * 9 + col + 1])
    return f"{bits:016x}"


def dhash_distance(a: str, b: str) -> int:
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except (TypeError, ValueError):
        return 64


def _color_signature(img: Image.Image) -> str:
    rgba = img.convert("RGBA")
    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
    rgb = Image.alpha_composite(bg, rgba).convert("RGB").resize((4, 4), Image.Resampling.LANCZOS)
    raw = rgb.tobytes()
    return ",".join(f"{raw[i]:02x}{raw[i + 1]:02x}{raw[i + 2]:02x}" for i in range(0, len(raw), 3))


def _color_distance(left: str, right: str) -> float:
    def decode(value: str) -> list[int]:
        tokens = str(value or "").split(",")
        if not tokens or any(len(tok) != 6 for tok in tokens):
            return []
        try:
            return [channel for tok in tokens for channel in bytes.fromhex(tok)]
        except ValueError:
            return []

    a, b = decode(left), decode(right)
    if not a or len(a) != len(b):
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a)


_SVG_HREF_RE = re.compile(r"""(?:xlink:href|href)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
_SVG_URL_RE = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)\s"']+))\s*\)""", re.I)
_SVG_BLOCKED_RE = re.compile(
    r"<\s*(?:script|foreignObject|iframe|object|embed)\b|<!ENTITY|<\?xml-stylesheet", re.I
)


def _svg_is_self_contained(data: bytes) -> bool:
    """Reject SVG markup that can make a renderer fetch external resources."""
    text = data.decode("utf-8", "ignore")
    if _SVG_BLOCKED_RE.search(text) or "@import" in text.lower():
        return False
    for match in _SVG_HREF_RE.finditer(text):
        target = next((group for group in match.groups() if group is not None), "").strip()
        if not target:
            continue
        low = target.lower()
        if low.startswith("#") or low.startswith("data:image/"):
            continue
        return False
    for match in _SVG_URL_RE.finditer(text):
        target = next((group for group in match.groups() if group is not None), "").strip()
        low = target.lower()
        if low.startswith("#") or low.startswith("data:image/"):
            continue
        return False
    return True


_SVG_ROOT_RE = re.compile(r"<svg\b[^>]*>", re.I | re.S)
_SVG_DIM_RE = re.compile(r"""\b(width|height)\s*=\s*["']\s*([0-9.]+)\s*(?:px)?\s*["']""", re.I)
_SVG_VIEWBOX_RE = re.compile(
    r"""\bviewBox\s*=\s*["']\s*[-0-9.]+[\s,]+[-0-9.]+[\s,]+([0-9.]+)[\s,]+([0-9.]+)\s*["']""",
    re.I,
)
SVG_RENDER_MAX_DIM = 1024
SVG_RENDER_CAP_DIM = 2048


def _svg_size(data: bytes) -> tuple[float, float] | None:
    """Read the declared SVG width/height, falling back to its viewBox."""
    match = _SVG_ROOT_RE.search(data.decode("utf-8", "ignore"))
    if not match:
        return None
    root = match.group(0)
    dims = {
        key.lower(): float(value) for key, value in _SVG_DIM_RE.findall(root) if float(value) > 0
    }
    if "width" in dims and "height" in dims:
        return dims["width"], dims["height"]
    viewbox = _SVG_VIEWBOX_RE.search(root)
    if viewbox:
        width, height = float(viewbox.group(1)), float(viewbox.group(2))
        if width > 0 and height > 0:
            return width, height
    return None


def _svg_render_size(data: bytes) -> tuple[int, int] | None:
    """Pick a high-resolution raster size for an SVG, keeping its aspect ratio."""
    size = _svg_size(data)
    if size is None:
        return None
    width, height = size
    longest = max(width, height)
    target = min(max(longest, SVG_RENDER_MAX_DIM), SVG_RENDER_CAP_DIM)
    scale = target / longest
    return max(1, round(width * scale)), max(1, round(height * scale))


def _render_svg_png(data: bytes) -> bytes | None:
    if not data or not _svg_is_self_contained(data):
        return None
    target = _svg_render_size(data)
    rsvg = shutil.which("rsvg-convert")
    if rsvg:
        with tempfile.TemporaryDirectory() as td:
            svg = Path(td) / "in.svg"
            png = Path(td) / "out.png"
            svg.write_bytes(data)
            cmd = [rsvg, "-f", "png"]
            if target:
                cmd += ["-w", str(target[0]), "-h", str(target[1])]
            cmd += ["-o", str(png), str(svg)]
            try:
                subprocess.run(cmd, capture_output=True, timeout=30, check=False)
            except Exception:
                pass
            else:
                if png.exists():
                    return png.read_bytes()
    try:
        import cairosvg
    except ImportError:
        cairosvg = None
    if cairosvg is not None:
        try:
            if target:
                return cairosvg.svg2png(
                    bytestring=data, output_width=target[0], output_height=target[1]
                )
            return cairosvg.svg2png(bytestring=data)
        except Exception:
            pass
    exe = shutil.which("magick") or shutil.which("convert")
    if not exe:
        return None
    with tempfile.TemporaryDirectory() as td:
        svg = Path(td) / "in.svg"
        png = Path(td) / "out.png"
        svg.write_bytes(data)
        cmd = [exe, "-background", "none"]
        size = _svg_size(data)
        if target and size:
            density = max(72, round(72 * target[0] / size[0]))
            cmd += ["-density", str(density)]
        cmd += [str(svg)]
        if target:
            cmd += ["-resize", f"{target[0]}x{target[1]}!"]
        cmd += ["PNG32:" + str(png)]
        try:
            subprocess.run(cmd, capture_output=True, timeout=30, check=False)
        except Exception:
            return None
        return png.read_bytes() if png.exists() else None


@dataclass
class ImageCandidate:
    source_url: str
    method: str
    png_bytes: bytes
    width: int
    height: int
    kind: str
    dhash: str
    color_signature: str
    source_sha256: str
    source_page_url: str = ""
    context: str = ""
    rank_score: float = 0.0

    @property
    def max_dim(self) -> int:
        return max(self.width, self.height)

    @property
    def is_small(self) -> bool:
        return self.max_dim <= SMALL_LOGO_MAX_DIM

    def fingerprint(self) -> dict:
        return {
            "method": self.method,
            "source_url": self.source_url,
            "source_page_url": self.source_page_url,
            "source_sha256": self.source_sha256,
            "sha256": sha256_hex(self.png_bytes),
            "dhash": self.dhash,
            "color_signature": self.color_signature,
            "width": self.width,
            "height": self.height,
            "kind": self.kind,
            "context": self.context[:250],
            "rank_score": round(self.rank_score, 2),
        }


def decode_image(
    data: bytes,
    *,
    source_url: str,
    method: str,
    source_page_url: str = "",
    context: str = "",
) -> ImageCandidate | None:
    """Decode raster or SVG bytes into a normalized RGBA PNG candidate."""
    if not data:
        return None
    is_svg = b"<svg" in data[:4096].lower() or urlparse(source_url).path.lower().endswith(".svg")
    try:
        if is_svg:
            rendered = _render_svg_png(data)
            if not rendered:
                return None
            with Image.open(io.BytesIO(rendered)) as im:
                im.load()
                rgba = im.convert("RGBA")
                buf = io.BytesIO()
                rgba.save(buf, "PNG")
                png_bytes = buf.getvalue()
                width, height = rgba.size
                dhash = _dhash(rgba)
                color_signature = _color_signature(rgba)
            kind = "svg"
        else:
            with Image.open(io.BytesIO(data)) as im:
                im.load()
                rgba = im.convert("RGBA")
                width, height = rgba.size
                buf = io.BytesIO()
                rgba.save(buf, "PNG")
                png_bytes = buf.getvalue()
                dhash = _dhash(rgba)
                color_signature = _color_signature(rgba)
            kind = "raster"
    except Exception:
        return None
    if width < 1 or height < 1:
        return None
    return ImageCandidate(
        source_url=source_url,
        method=method,
        png_bytes=png_bytes,
        width=width,
        height=height,
        kind=kind,
        dhash=dhash,
        color_signature=color_signature,
        source_sha256=sha256_hex(data),
        source_page_url=source_page_url,
        context=context[:250],
    )


def _download_candidate(
    fetcher: Fetcher,
    url: str,
    *,
    method: str,
    source_page_url: str = "",
    context: str = "",
) -> ImageCandidate | None:
    resp = _safe_get(fetcher, url)
    if resp is None or resp.status != 200 or not resp.body:
        return None
    final = resp.final_url or url
    return decode_image(
        resp.body,
        source_url=final,
        method=method,
        source_page_url=source_page_url,
        context=context,
    )


# ---------------------------------------------------------------------------
# Candidate extraction (ported from the benchmark's winning site_crawl method)
# ---------------------------------------------------------------------------


def _jsonld_logos(soup: BeautifulSoup, base: str) -> list[str]:
    found: list[str] = []
    for sc in soup.find_all("script", type="application/ld+json"):
        txt = sc.string or sc.get_text() or ""
        if '"logo"' not in txt.lower():
            continue
        try:
            data = json.loads(txt)
        except Exception:
            for mm in re.findall(r'"logo"\s*:\s*"([^"]+)"', txt):
                found.append(_clean_url(mm, base))
            for mm in re.findall(r'"logo"\s*:\s*\{[^}]*?"url"\s*:\s*"([^"]+)"', txt):
                found.append(_clean_url(mm, base))
            continue

        def walk(obj):
            if isinstance(obj, dict):
                if "logo" in obj:

                    def emit(lg):
                        if isinstance(lg, str):
                            found.append(_clean_url(lg, base))
                        elif isinstance(lg, dict):
                            u = lg.get("url") or lg.get("contentUrl") or ""
                            if u:
                                found.append(_clean_url(u, base))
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
    return [u for u in found if u.startswith(("http://", "https://"))]


def _size_score(sizes: str) -> int:
    best = 0
    for part in re.split(r"[\s,]+", (sizes or "").lower()):
        m = re.match(r"(\d+)x(\d+)", part)
        if m:
            best = max(best, int(m.group(1)) * int(m.group(2)))
        elif part == "any":
            best = max(best, 512 * 512)
    return best


def _classes(tag) -> str:
    val = tag.get("class") or []
    return " ".join(val) if isinstance(val, (list, tuple)) else str(val)


def _extract_candidates(html: str, base_url: str, fetcher: Fetcher) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict] = []

    def add(url, source, **kw):
        u = _clean_url(url, base_url)
        if not u or not u.startswith(("http://", "https://")):
            return
        low = u.lower().split("?")[0]
        if low.endswith((".pdf", ".zip", ".doc", ".docx")):
            return
        out.append({"url": u, "source": source, "page_url": base_url, **kw})

    for link in soup.find_all("link", rel=True):
        rel = link.get("rel")
        rel_text = " ".join(rel) if isinstance(rel, (list, tuple)) else str(rel)
        rl = rel_text.lower()
        href = link.get("href") or ""
        if "manifest" in rl and href:
            man_url = _clean_url(href, base_url)
            mtext, _mfinal, mcode = _fetch_text(fetcher, man_url)
            if mcode == 200 and mtext:
                try:
                    man = json.loads(mtext)
                    man_base = _mfinal or man_url
                    for ic in man.get("icons", []) or []:
                        add(
                            _clean_url(str(ic.get("src", "")), man_base),
                            "manifest",
                            context=(
                                str(ic.get("src", "")) + " manifest " + str(ic.get("sizes", ""))
                            ),
                        )
                except Exception:
                    pass
        elif "apple-touch-icon" in rl and href:
            add(href, "apple-touch-icon", context="apple touch icon")
        elif rl == "icon" or "shortcut icon" in rl:
            add(href, "icon", context="favicon icon")

    for meta in soup.find_all("meta"):
        prop = (meta.get("property") or meta.get("name") or "").lower()
        if prop in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
            add(meta.get("content") or "", "meta", context=prop)

    for u in _jsonld_logos(soup, base_url):
        add(u, "jsonld", context="json-ld logo")

    for im in soup.find_all("img"):
        src = ""
        for attr in ("src", "data-src", "data-lazy-src", "srcset", "data-srcset"):
            raw_src = im.get(attr) or ""
            if attr.endswith("srcset"):
                raw_src = _split_srcset(raw_src)
            candidate = _clean_url(raw_src, base_url)
            if candidate.startswith(("http://", "https://")):
                src = raw_src
                break
        alt = im.get("alt") or ""
        title = im.get("title") or ""
        cls = _classes(im)
        iid = im.get("id") or ""
        anc: list[str] = []
        parent = im.parent
        depth = 0
        while (
            parent is not None
            and depth < 4
            and getattr(parent, "name", None)
            not in (
                None,
                "[document]",
            )
        ):
            if parent.name in ("header", "nav", "footer", "main"):
                anc.append(parent.name)
            pctx = " ".join(
                [_classes(parent), parent.get("id") or "", parent.get("aria-label") or ""]
            )
            if LOGO_RE.search(pctx) or any(
                k in pctx.lower() for k in ("header", "masthead", "site-", "bannero")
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
                    _classes(a_tag),
                    a_tag.get("href") or "",
                ]
            )[:120]
        context = " ".join([src, alt, title, cls, iid, " ".join(anc), a_ctx])[:400]
        add(
            src,
            "img",
            alt=alt[:100],
            title=title[:100],
            img_class=cls[:100],
            img_id=iid,
            ancestors=" ".join(anc)[:160],
            link_context=a_ctx,
            context=context,
        )

    for ob in soup.find_all(["object", "embed"]):
        add(ob.get("data") or ob.get("src") or "", "object", context=str(ob)[:200])

    seen_css: set[str] = set()
    for link in soup.find_all("link", rel=True):
        rel = link.get("rel")
        rel_text = " ".join(rel) if isinstance(rel, (list, tuple)) else str(rel)
        if "stylesheet" not in rel_text.lower():
            continue
        u = _clean_url(link.get("href") or "", base_url)
        if not u or not _same_site(u, base_url) or "googleapis" in u or u in seen_css:
            continue
        seen_css.add(u)
        if len(seen_css) > 8:
            break
        css, cfinal, ccode = _fetch_text(fetcher, u)
        if ccode != 200 or not css:
            continue
        for m in re.finditer(r"([^{}]{0,200})\{([^{}]*)\}", css):
            sel, body = m.group(1), m.group(2)
            urls = re.findall(r"url\(\s*[\"']?([^)\"']+)", body)
            if not urls:
                continue
            sl = sel.lower()
            if LOGO_RE.search(sl) or "header-site-logo" in sl or "masthead" in sl:
                for raw in urls[:2]:
                    cu = _clean_url(raw, cfinal)
                    if cu.startswith(("http://", "https://")):
                        add(cu, "css", context=(sel.strip() + " " + raw)[:300])
        for raw in re.findall(r"url\(\s*[\"']?([^)\"']+)", css):
            if LOGO_RE.search(raw):
                cu = _clean_url(raw, cfinal)
                if cu.startswith(("http://", "https://")):
                    add(cu, "css", context=raw[:300])
    return out


def _find_brand_pages(html: str, base_url: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    found: list[str] = []
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        u = _clean_url(a["href"], base_url)
        if not u.startswith(("http://", "https://")) or not _same_site(u, base_url):
            continue
        text = " ".join(
            [
                a.get_text(" ", strip=True),
                a.get("aria-label") or "",
                a.get("title") or "",
                a["href"],
            ]
        ).lower()
        if any(k in text for k in BRAND_WORDS) and u not in seen:
            seen.add(u)
            found.append(u)
    return found[:10]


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
    if "footer" in label_ctx:
        s -= 2
    if c["source"] == "icon":
        s -= 3
    if c["source"] == "apple-touch-icon":
        s += 1
    if depth == 0:
        s += 3
    else:
        s -= 3
    if any(k in label_ctx for k in SUBBRAND_WORDS):
        s -= 8
    return s


# ---------------------------------------------------------------------------
# Fallback chain methods
# ---------------------------------------------------------------------------


@dataclass
class LogoSubject:
    entity: str
    key: str
    name: str
    state: str
    website: str
    author: str = ""
    feed_title: str = ""
    body: str = ""
    colors: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        if self.state:
            return f"{self.name}, {self.state}"
        return self.name


@dataclass
class MethodResult:
    method: str
    candidate: ImageCandidate | None
    pool: list[ImageCandidate] = field(default_factory=list)
    attempts: list[dict] = field(default_factory=list)
    pages: list[str] = field(default_factory=list)


def subject_from_city(city: City) -> LogoSubject:
    name, parsed_state = parse_author(city.podcast_author or city.slug)
    return LogoSubject(
        entity=city.city_entity or city.slug,
        key=author_key_for(city.podcast_author or ""),
        name=name,
        state=city.state or parsed_state,
        website=(city.city_website or "").strip(),
        author=city.podcast_author or "",
        feed_title=city.podcast_title or "",
        body=str(city.source.get("body") or ""),
        colors=tuple(city.colors or ()),
    )


def discover_site_crawl(subject: LogoSubject, fetcher: Fetcher) -> MethodResult:
    method = "site_crawl"
    attempts: list[dict] = []
    if not subject.website:
        return MethodResult(method, None, attempts=[{"method": method, "status": "no_website"}])
    home = _safe_get(fetcher, subject.website, max_bytes=8_000_000)
    if home is None or home.status != 200 or not home.body:
        attempts.append(
            {
                "method": method,
                "status": "home_unreachable",
                "http": getattr(home, "status", 0),
            }
        )
        return MethodResult(method, None, attempts=attempts)
    final = home.final_url or subject.website
    html = home.body.decode("utf-8", "replace")
    cands = _extract_candidates(html, final, fetcher)
    for c in cands:
        c["depth"] = 0
    pages = _find_brand_pages(html, final)
    for purl in pages[:4]:
        phtml, pfinal, pcode = _fetch_text(fetcher, purl)
        if pcode != 200 or not phtml:
            continue
        for c in _extract_candidates(phtml, pfinal, fetcher):
            c["depth"] = 1
            cands.append(c)
    seen: set[str] = set()
    uniq: list[dict] = []
    for c in cands:
        key = c.get("url")
        if not key or key in seen:
            continue
        seen.add(key)
        c["score"] = round(_crawl_score(c, c.get("depth", 0)), 2)
        uniq.append(c)
    uniq.sort(key=lambda c: c["score"], reverse=True)
    pool: list[ImageCandidate] = []
    tried = 0
    for c in uniq:
        if tried >= 10:
            break
        if c["score"] <= 0:
            continue
        tried += 1
        cand = _download_candidate(
            fetcher,
            c["url"],
            method=method,
            source_page_url=c.get("page_url", final),
            context=c.get("context", ""),
        )
        if cand is None:
            attempts.append({"source": c["source"], "url": c["url"], "status": "failed"})
            continue
        if min(cand.width, cand.height) < 24:
            continue
        maxdim = cand.max_dim
        ratio = maxdim / max(1, min(cand.width, cand.height))
        res_bonus = 4 if maxdim >= 600 else 3 if maxdim >= 300 else 2 if maxdim >= 150 else 0
        if maxdim < 64:
            res_bonus -= 4
        if ratio > 12:
            res_bonus -= 3
        cand.rank_score = round(c["score"] + res_bonus, 2)
        cand.context = c.get("context", "")[:250]
        pool.append(cand)
    if not pool:
        attempts.append({"method": method, "status": "not_found", "pages": pages[:4]})
        return MethodResult(method, None, attempts=attempts, pages=pages[:4])
    chosen = max(pool, key=lambda c: c.rank_score)
    attempts.append(
        {
            "method": method,
            "status": "found",
            "url": chosen.source_url,
            "rank_score": chosen.rank_score,
            "pages": pages[:4],
        }
    )
    return MethodResult(method, chosen, pool=pool, attempts=attempts, pages=pages[:4])


def discover_site_metadata(subject: LogoSubject, fetcher: Fetcher) -> MethodResult:
    method = "site_metadata"
    attempts: list[dict] = []
    if not subject.website:
        return MethodResult(method, None, attempts=[{"method": method, "status": "no_website"}])
    home = _safe_get(fetcher, subject.website, max_bytes=8_000_000)
    if home is None or home.status != 200 or not home.body:
        attempts.append(
            {
                "method": method,
                "status": "home_unreachable",
                "http": getattr(home, "status", 0),
            }
        )
        return MethodResult(method, None, attempts=attempts)
    final = home.final_url or subject.website
    soup = BeautifulSoup(home.body.decode("utf-8", "replace"), "html.parser")
    cands: list[tuple[int, str, str]] = []

    def add(url, source, priority):
        u = _clean_url(url, final)
        if u.startswith(("http://", "https://")):
            cands.append((priority, u, source))

    for u in _jsonld_logos(soup, final):
        add(u, "jsonld", 1)
    for link in soup.find_all("link", rel=True):
        rel = link.get("rel")
        rel_text = " ".join(rel) if isinstance(rel, (list, tuple)) else str(rel)
        rl = rel_text.lower()
        href = link.get("href") or ""
        if "manifest" in rl and href:
            man_url = _clean_url(href, final)
            mtext, _mfinal, mcode = _fetch_text(fetcher, man_url)
            if mcode == 200 and mtext:
                try:
                    man = json.loads(mtext)
                    man_base = _mfinal or man_url
                    for ic in man.get("icons", []) or []:
                        priority = 2 if _size_score(str(ic.get("sizes", ""))) >= 512 * 512 else 3
                        add(
                            _clean_url(str(ic.get("src", "")), man_base),
                            "manifest",
                            priority,
                        )
                except Exception:
                    pass
        if "apple-touch-icon" in rl and href:
            add(href, "apple-touch-icon", 4)
        elif rl == "icon" and href:
            add(href, "icon", 6)
    for meta in soup.find_all("meta"):
        prop = (meta.get("property") or meta.get("name") or "").lower()
        if prop in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
            add(meta.get("content") or "", prop, 5)
    cands.sort(key=lambda item: item[0])
    pool: list[ImageCandidate] = []
    for priority, url, source in cands[:6]:
        cand = _download_candidate(fetcher, url, method=method, context=source)
        attempts.append({"source": source, "url": url, "ok": cand is not None})
        if cand is not None and cand.width >= 16 and cand.height >= 16:
            cand.rank_score = -float(priority)
            pool.append(cand)
            return MethodResult(method, cand, pool=pool, attempts=attempts)
    if not cands:
        attempts.append({"method": method, "status": "not_found", "reason": "no metadata"})
    return MethodResult(method, None, attempts=attempts)


def _brandfetch_icon_512(icon: str) -> str:
    return icon.replace("/w/128/h/128/", "/w/512/h/512/")


def discover_logo_cdn(subject: LogoSubject, fetcher: Fetcher) -> MethodResult:
    method = "logo_cdn"
    domain = _host(subject.website)
    attempts: list[dict] = []
    if not domain:
        return MethodResult(method, None, attempts=[{"method": method, "status": "no_domain"}])
    candidates: list[tuple[str, str]] = []
    resp = _safe_get(fetcher, f"https://api.brandfetch.io/v2/search/{domain}", max_bytes=2_000_000)
    if resp is not None and resp.status == 200:
        try:
            for hit in json.loads(resp.body):
                if (hit.get("domain") or "").removeprefix("www.") == domain:
                    icon = hit.get("icon") or ""
                    if icon:
                        candidates.append(("brandfetch", _brandfetch_icon_512(icon)))
                    break
        except Exception:
            pass
    candidates.extend(
        [
            ("google_favicon", f"https://www.google.com/s2/favicons?domain={domain}&sz=256"),
            ("icon_horse", f"https://icon.horse/icon/{domain}"),
            ("unavatar", f"https://unavatar.io/{domain}"),
        ]
    )
    pool: list[ImageCandidate] = []
    for provider, url in candidates:
        cand = _download_candidate(fetcher, url, method=method, context=provider)
        if cand is not None and cand.width >= 16 and cand.height >= 16:
            pool.append(cand)
            attempts.append({"method": method, "provider": provider, "status": "found"})
            return MethodResult(method, cand, pool=pool, attempts=attempts)
        attempts.append({"provider": provider, "status": "failed"})
    return MethodResult(method, None, attempts=attempts)


def _api_json(fetcher: Fetcher, base: str, params: dict) -> dict:
    url = base + "?" + urlencode(params)
    resp = _safe_get(fetcher, url, max_bytes=2_000_000)
    if resp is None or resp.status != 200 or not resp.body:
        return {}
    try:
        data = json.loads(resp.body)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _seal_search_title(subject: LogoSubject, fetcher: Fetcher) -> str | None:
    """Find a city seal title on the city's Wikipedia article or Wikimedia Commons."""
    name, state = subject.name, subject.state
    state_name = STATES.get(state.upper(), state)
    state_abbr = state.lower() if len(state) == 2 else ""
    # 1. images on the city's own Wikipedia article
    for art in (f"{name}, {state_name}".strip(", "), name):
        if not art:
            continue
        data = _api_json(
            fetcher,
            WIKIPEDIA_API,
            {
                "action": "query",
                "titles": art,
                "prop": "images",
                "imlimit": "500",
                "redirects": "1",
                "format": "json",
            },
        )
        for page in (data.get("query") or {}).get("pages", {}).values():
            for img in page.get("images", []) or []:
                title = str(img.get("title") or "")
                if "seal" in title.lower() and "flag" not in title.lower():
                    return title
    # 2. Commons exact-title guesses
    for title in (
        f"File:Seal of {name}, {state_name}.svg",
        f"File:Seal of {name}.svg",
        f"File:Seal of {name}, {state_name}.png",
    ):
        data = _api_json(
            fetcher,
            COMMONS_API,
            {
                "action": "query",
                "titles": title,
                "prop": "imageinfo",
                "iiprop": "url",
                "format": "json",
            },
        )
        pages = (data.get("query") or {}).get("pages", {})
        if pages and "-1" not in pages:
            return title
    # 3. broadened Commons file search, filtered to plausible municipal seals
    data = _api_json(
        fetcher,
        COMMONS_API,
        {
            "action": "query",
            "generator": "search",
            "gsrsearch": f'"{name}" seal',
            "gsrnamespace": "6",
            "gsrlimit": "20",
            "format": "json",
        },
    )
    norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())  # noqa: E731
    name_n = norm(name)
    best, best_score = None, 0
    for page in (data.get("query") or {}).get("pages", {}).values():
        title = str(page.get("title") or "")
        tl = title.lower()
        if "seal" not in tl or name_n not in norm(title):
            continue
        if not tl.endswith((".svg", ".png", ".jpg")):
            continue
        if any(word in tl for word in SEAL_DENY_WORDS):
            continue
        # State guard: must clearly be the right state (avoids e.g. Arlington County, VA).
        state_ok = bool(state_name) and state_name.lower() in tl
        if state_abbr:
            state_ok = state_ok or bool(
                re.search(rf"(?<![a-z]){re.escape(state_abbr)}(?![a-z])", tl)
            )
        if not state_ok:
            continue
        score = 2 if f"seal of {name.lower()}" in tl else 1
        if score > best_score:
            best, best_score = title, score
    return best


def discover_seal_search(subject: LogoSubject, fetcher: Fetcher) -> MethodResult:
    method = "seal_search"
    attempts: list[dict] = []
    if not subject.name:
        return MethodResult(method, None, attempts=[{"method": method, "status": "no_name"}])
    title = _seal_search_title(subject, fetcher)
    if not title:
        attempts.append({"method": method, "status": "not_found"})
        return MethodResult(method, None, attempts=attempts)
    data = _api_json(
        fetcher,
        WIKIPEDIA_API,
        {
            "action": "query",
            "titles": title,
            "prop": "imageinfo",
            "iiprop": "url",
            "iiurlwidth": "1000",
            "format": "json",
        },
    )
    page = next(iter((data.get("query") or {}).get("pages", {}).values()), {})
    info = (page.get("imageinfo") or [{}])[0]
    url = str(info.get("thumburl") or info.get("url") or "")
    if not url:
        attempts.append({"method": method, "status": "no_imageinfo", "title": title})
        return MethodResult(method, None, attempts=attempts)
    cand = _download_candidate(
        fetcher,
        url,
        method=method,
        source_page_url=str(info.get("descriptionurl") or ""),
        context=f"Wikipedia/Commons seal: {title}",
    )
    if cand is None:
        attempts.append({"method": method, "status": "download_failed", "title": title, "url": url})
        return MethodResult(method, None, attempts=attempts)
    attempts.append({"method": method, "status": "found", "title": title, "url": cand.source_url})
    return MethodResult(method, cand, pool=[cand], attempts=attempts)


# ---------------------------------------------------------------------------
# Similar-image search for small logos
# ---------------------------------------------------------------------------


def _aspect_close(a: ImageCandidate, b: ImageCandidate) -> bool:
    ra = a.width / max(1, a.height)
    rb = b.width / max(1, b.height)
    return abs(ra - rb) <= 0.25 * max(ra, rb)


def _content_signature(candidate: ImageCandidate) -> tuple[str, float]:
    """Hash and aspect ratio of the visible logo content, ignoring padding and transparency."""
    with Image.open(io.BytesIO(candidate.png_bytes)) as im:
        rgba = im.convert("RGBA")
    rgb = rgba.convert("RGB")
    white = Image.new("RGB", rgba.size, (255, 255, 255))
    colored = ImageChops.difference(rgb, white).convert("L").point(lambda v: 255 if v > 25 else 0)
    opaque = rgba.getchannel("A").point(lambda v: 255 if v > 25 else 0)
    content = ImageChops.multiply(colored, opaque)
    bbox = content.getbbox()
    crop = rgba.crop(bbox) if bbox else rgba
    return _dhash(crop), crop.width / max(1, crop.height)


def _content_similar(seed: ImageCandidate, cand: ImageCandidate) -> bool:
    seed_hash, seed_aspect = _content_signature(seed)
    cand_hash, cand_aspect = _content_signature(cand)
    if dhash_distance(seed_hash, cand_hash) > SIMILAR_HASH_MAX_DISTANCE:
        return False
    return abs(seed_aspect - cand_aspect) <= 0.25 * max(seed_aspect, cand_aspect)


def _is_similar(seed: ImageCandidate, cand: ImageCandidate) -> bool:
    if dhash_distance(seed.dhash, cand.dhash) <= SIMILAR_HASH_MAX_DISTANCE and _aspect_close(
        seed, cand
    ):
        return True
    return _content_similar(seed, cand)


RESIZE_DIM_KEYS = {
    "width",
    "height",
    "w",
    "h",
    "maxwidth",
    "maxheight",
    "max_width",
    "max_height",
    "size",
    "sizes",
    "resize",
}
RESIZE_COMPANION_KEYS = {
    "mode",
    "crop",
    "fit",
    "quality",
    "q",
    "dpr",
    "ar",
    "aspect",
    "ratio",
}


def _size_variant_urls(url: str) -> list[str]:
    parsed = urlparse(url)
    if not parsed.scheme or "brandfetch" in parsed.netloc:
        return []
    variants: list[str] = []
    path = re.sub(r"-\d+x\d+(?=\.(?:png|jpe?g|webp|gif|svg)$)", "", parsed.path, flags=re.I)
    base = parsed._replace(path=path)
    if path != parsed.path:
        variants.append(base.geturl())
    pairs = parse_qsl(base.query, keep_blank_values=True)
    if any(key.lower() in RESIZE_DIM_KEYS for key, _value in pairs):
        drop = RESIZE_DIM_KEYS | RESIZE_COMPANION_KEYS
        kept = [(key, value) for key, value in pairs if key.lower() not in drop]
        if len(kept) != len(pairs):
            variant = base._replace(query=urlencode(kept)).geturl()
            if variant not in variants:
                variants.append(variant)
    return variants


def _bing_image_results(subject: LogoSubject, fetcher: Fetcher) -> list[tuple[str, str]]:
    query = f'"{subject.name}" {subject.state} official city logo'
    url = "https://www.bing.com/images/search?q=" + quote_plus(query) + "&form=HDRSC2"
    resp = _safe_get(fetcher, url, max_bytes=8_000_000)
    if resp is None or resp.status != 200 or not resp.body:
        return []
    raw = resp.body.decode("utf-8", "replace")
    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in re.findall(r'm="(\{[^"]+\})"', raw):
        try:
            data = json.loads(html_mod.unescape(m))
        except Exception:
            continue
        murl = data.get("murl") or ""
        purl = data.get("purl") or ""
        if not murl or murl in seen:
            continue
        seen.add(murl)
        results.append((murl, purl))
        if len(results) >= 30:
            break
    return results


def similar_image_search(
    subject: LogoSubject,
    seed: ImageCandidate,
    pool: list[ImageCandidate],
    fetcher: Fetcher,
    *,
    web_search: bool = True,
) -> tuple[ImageCandidate | None, dict]:
    """Find a larger visually similar image for a small or resized chosen logo."""
    info: dict = {
        "attempted": True,
        "reason": "small" if seed.is_small else "resized",
        "threshold_px": SMALL_LOGO_MAX_DIM,
        "seed": {
            "source_url": seed.source_url,
            "width": seed.width,
            "height": seed.height,
            "dhash": seed.dhash,
        },
        "matched": None,
        "origin": None,
        "match_count": 0,
    }
    matches: list[tuple[str, ImageCandidate]] = []
    for cand in pool:
        if cand.source_url == seed.source_url or cand.max_dim <= seed.max_dim:
            continue
        if _is_similar(seed, cand):
            matches.append(("site_candidates", cand))
    for url in _size_variant_urls(seed.source_url):
        cand = _download_candidate(
            fetcher, url, method=seed.method, source_page_url=seed.source_page_url
        )
        if cand is not None and cand.max_dim > seed.max_dim and _is_similar(seed, cand):
            matches.append(("url_variant", cand))
    if not matches and web_search:
        results = _bing_image_results(subject, fetcher)
        info["web_results"] = len(results)
        official = [
            item
            for item in results
            if _same_site(item[1], subject.website) or _same_site(item[0], subject.website)
        ]
        others = [item for item in results if item not in official]
        checked: list[dict] = []
        for url, page_url in (official + others)[:30]:
            if url == seed.source_url:
                continue
            cand = _download_candidate(fetcher, url, method=seed.method, source_page_url=page_url)
            if cand is None:
                status = "download_failed"
            elif cand.max_dim <= seed.max_dim:
                status = "not_larger"
            elif not _is_similar(seed, cand):
                status = "not_similar"
            else:
                status = "matched"
                matches.append(("web_image_search", cand))
            checked.append({"url": url[:200], "status": status})
            if len(matches) >= 5:
                break
        info["web_checked"] = checked
    if not matches:
        return None, info
    origin, best = max(matches, key=lambda pair: (pair[1].kind == "svg", pair[1].max_dim))
    raw_distance = dhash_distance(seed.dhash, best.dhash)
    distance = (
        raw_distance
        if raw_distance <= SIMILAR_HASH_MAX_DISTANCE and _aspect_close(seed, best)
        else dhash_distance(_content_signature(seed)[0], _content_signature(best)[0])
    )
    info.update(
        {
            "matched": {
                "source_url": best.source_url,
                "width": best.width,
                "height": best.height,
                "dhash": best.dhash,
                "kind": best.kind,
            },
            "origin": origin,
            "match_count": len(matches),
            "distance": distance,
            "upgraded": True,
        }
    )
    return best, info


@dataclass
class DiscoveryResult:
    chosen: ImageCandidate | None
    method: str | None
    attempts: list[dict] = field(default_factory=list)
    similar: dict = field(default_factory=dict)
    options: list[ImageCandidate] = field(default_factory=list)
    option_similar: dict[str, dict] = field(default_factory=dict)


CHAIN = (discover_site_crawl, discover_site_metadata, discover_logo_cdn, discover_seal_search)


def discover_logo(subject: LogoSubject, fetcher: Fetcher) -> DiscoveryResult:
    """Run every method for review options; the first found is recommended."""
    attempts: list[dict] = []
    options: list[ImageCandidate] = []
    chosen: ImageCandidate | None = None
    method: str | None = None
    option_similar: dict[str, dict] = {}
    for fn in CHAIN:
        try:
            res = fn(subject, fetcher)
        except Exception as exc:
            attempts.append(
                {
                    "method": getattr(fn, "__name__", "method"),
                    "status": "error",
                    "error": str(exc)[:200],
                }
            )
            continue
        attempts.extend(res.attempts)
        if res.candidate is None:
            continue
        is_recommended = chosen is None
        if is_recommended:
            method = res.method
        cand = res.candidate
        if cand.is_small or _size_variant_urls(cand.source_url):
            upgraded, similar = similar_image_search(
                subject, cand, res.pool, fetcher, web_search=cand.is_small
            )
            if similar:
                option_similar[res.method] = similar
            if upgraded is not None:
                cand = upgraded
        if is_recommended:
            chosen = cand
        options.append(cand)
    if chosen is None:
        return DiscoveryResult(None, None, attempts)
    similar = option_similar.get(method or "", {})
    return DiscoveryResult(
        chosen,
        method,
        attempts,
        similar,
        options=options,
        option_similar=option_similar,
    )


# ---------------------------------------------------------------------------
# Store: proposals, approved manifest, operator overrides
# ---------------------------------------------------------------------------


class LogoStore:
    def __init__(
        self,
        root: Path | str | None = None,
        *,
        logo_dir: Path | str | None = None,
        manifest_path: Path | str | None = None,
        overrides_path: Path | str | None = None,
        seal_dir: Path | str | None = None,
        work_dir: Path | str | None = None,
    ):
        if root is None:
            self.root = ROOT
            self.logo_dir = Path(logo_dir) if logo_dir is not None else LOGO_DIR
            self.manifest_path = Path(manifest_path) if manifest_path is not None else MANIFEST_PATH
            self.overrides_path = (
                Path(overrides_path) if overrides_path is not None else OVERRIDES_PATH
            )
            self.seal_dir = Path(seal_dir) if seal_dir is not None else SEAL_DIR
            self.work_dir = Path(work_dir) if work_dir is not None else DEFAULT_WORK_DIR
        else:
            base = Path(root)
            self.root = base
            self.logo_dir = (
                Path(logo_dir) if logo_dir is not None else base / "citypods/assets/logos"
            )
            self.seal_dir = (
                Path(seal_dir) if seal_dir is not None else base / "citypods/assets/seals"
            )
            self.manifest_path = (
                Path(manifest_path)
                if manifest_path is not None
                else self.logo_dir / "manifest.json"
            )
            self.overrides_path = (
                Path(overrides_path)
                if overrides_path is not None
                else base / "config/city_logos.yml"
            )
            self.work_dir = (
                Path(work_dir) if work_dir is not None else base / ".citypods-state/city-logos"
            )

    # --- path helpers ---
    def _rel(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return str(path)

    def _abs(self, image: str) -> Path:
        p = Path(image)
        return p if p.is_absolute() else self.root / p

    def image_path(self, record: dict) -> Path | None:
        image = str(record.get("image") or "").strip()
        if not image:
            return None
        return self._abs(image)

    # --- manifest ---
    def load_manifest(self) -> dict:
        if not self.manifest_path.exists():
            return {"version": 1, "logos": {}}
        data = json.loads(self.manifest_path.read_text())
        if not isinstance(data, dict):
            raise ValueError("logo manifest must be a JSON object")
        logos = data.setdefault("logos", {})
        if not isinstance(logos, dict):
            raise ValueError("logo manifest 'logos' must be an object")
        data.setdefault("version", 1)
        return data

    def save_manifest(self, data: dict) -> None:
        self._write_json(self.manifest_path, data)

    def approved(self, key: str) -> dict | None:
        if not key:
            return None
        entry = self.load_manifest()["logos"].get(key)
        return entry if isinstance(entry, dict) else None

    # --- operator overrides ---
    def load_overrides(self) -> dict:
        if not self.overrides_path.exists():
            return {}
        data = yaml.safe_load(self.overrides_path.read_text())
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError("config/city_logos.yml must be a mapping")
        out: dict = {}
        for entity, entry in data.items():
            if not isinstance(entry, dict):
                raise ValueError(f"city logo override for {entity!r} must be a mapping")
            out[str(entity)] = entry
        return out

    def save_overrides(self, data: dict) -> None:
        self.overrides_path.parent.mkdir(parents=True, exist_ok=True)
        text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        _atomic_write_text(self.overrides_path, text)

    def override(self, entity: str) -> dict | None:
        return self.load_overrides().get(entity)

    # --- proposals ---
    def proposal_dir(self, key: str) -> Path:
        return self.work_dir / "proposals" / key

    @staticmethod
    def _is_same_option(a: ImageCandidate, b: ImageCandidate) -> bool:
        return a is b or (a.source_url == b.source_url and a.method == b.method)

    @staticmethod
    def _option_record(
        candidate: ImageCandidate,
        *,
        option_id: int,
        image: str,
        recommended: bool,
        similar: dict | None,
    ) -> dict:
        ratio = round(candidate.width / max(1, candidate.height), 3)
        if 0.95 <= ratio <= 1.05:
            aspect = "square"
        elif ratio > 1:
            aspect = "wide"
        else:
            aspect = "tall"
        record = {
            "id": option_id,
            "image": image,
            "recommended": recommended,
            "small": candidate.is_small,
            "aspect_ratio": ratio,
            "aspect": aspect,
            **candidate.fingerprint(),
        }
        if similar:
            record["similar_search"] = similar
        return record

    def save_proposal(
        self,
        subject: LogoSubject,
        candidate: ImageCandidate,
        *,
        reason: str,
        previous: dict | None = None,
        similar: dict | None = None,
        attempts: list[dict] | None = None,
        options: list[ImageCandidate] | None = None,
        option_similar: dict[str, dict] | None = None,
        now: datetime | None = None,
    ) -> dict:
        pdir = self.proposal_dir(subject.key)
        if pdir.exists():
            shutil.rmtree(pdir)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "image.png").write_bytes(candidate.png_bytes)
        all_options = list(options or [])
        if not any(self._is_same_option(o, candidate) for o in all_options):
            all_options.insert(0, candidate)
        option_similar = option_similar or {}
        option_records: list[dict] = []
        recommended_seen = False
        for i, opt in enumerate(all_options, start=1):
            is_recommended = not recommended_seen and self._is_same_option(opt, candidate)
            if is_recommended:
                recommended_seen = True
                image = "image.png"
            else:
                image = f"option-{i}.png"
                (pdir / image).write_bytes(opt.png_bytes)
            option_records.append(
                self._option_record(
                    opt,
                    option_id=i,
                    image=image,
                    recommended=is_recommended,
                    similar=option_similar.get(opt.method),
                )
            )
        recommended = next((o for o in option_records if o["recommended"]), option_records[0])
        proposal = {
            "version": 1,
            "status": "pending",
            "entity": subject.entity,
            "key": subject.key,
            "label": subject.label,
            "created_at": _iso(now),
            "reason": reason,
            "image": "image.png",
            "recommended_option": recommended["id"],
            "options": option_records,
            "small": candidate.is_small,
            **candidate.fingerprint(),
            "similar_search": similar or {},
            "previous": previous or {},
            "attempts": (attempts or [])[:20],
            "preview_inputs": {
                "author": subject.author,
                "feed_title": subject.feed_title,
                "body": subject.body,
                "colors": list(subject.colors),
                "name": subject.name,
                "state": subject.state,
            },
        }
        self._render_proposal_covers(subject, pdir, proposal)
        self._write_json(pdir / "proposal.json", proposal)
        return proposal

    @staticmethod
    def _preview_args(subject: LogoSubject) -> dict:
        return {
            "author": subject.author,
            "feed_title": subject.feed_title,
            "body": subject.body,
            "colors": subject.colors,
        }

    def _render_proposal_covers(self, subject: LogoSubject, pdir: Path, proposal: dict) -> None:
        from citypods.artwork import (
            is_light_logo,
            light_logo_preview,
            logo_background_color,
            logo_palette,
            logo_tile_color,
            palette_from_colors,
            palette_hex,
            render_logo_cover,
        )

        args = self._preview_args(subject)
        seed = subject.author or subject.feed_title or subject.name
        for record in proposal.get("options") or []:
            image_path = pdir / str(record.get("image") or "image.png")
            logo = Image.open(image_path)
            palette = logo_palette(logo, subject.colors, seed=seed)
            record["light_logo"] = logo_background_color(logo) is None and is_light_logo(logo)
            record["palette"] = palette_hex(palette)
            covers = {}
            if record["light_logo"]:
                rel = f"covers/option-{record['id']}-logo.png"
                dest = pdir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                light_logo_preview(logo, logo_tile_color(palette)).save(dest, "PNG")
                covers["logo"] = rel
            for variant, duotone in (("normal", False), ("duotone", True)):
                rel = f"covers/option-{record['id']}-{variant}.jpg"
                render_logo_cover(
                    image_path,
                    pdir / rel,
                    wordmark="",
                    palette=palette,
                    duotone=duotone,
                    **args,
                )
                covers[variant] = rel
            record["covers"] = covers
        active_logo, active_record = self.active_logo(subject.entity, subject.key)
        if active_logo is None:
            return
        try:
            if active_record is None:
                palette = palette_from_colors(subject.colors, seed)
                duotone = False
            else:
                logo = Image.open(active_logo)
                palette = logo_palette(logo, subject.colors, seed=seed)
                duotone = bool(active_record.get("duotone", False))
            render_logo_cover(
                active_logo,
                pdir / "current-cover.jpg",
                wordmark="",
                palette=palette,
                duotone=duotone,
                **args,
            )
        except Exception:
            return  # an unreadable legacy seal must not block the proposal previews
        proposal["current_cover"] = "current-cover.jpg"

    def active_logo(self, entity: str, key: str) -> tuple[Path | None, dict | None]:
        """Return the active logo path and its record (None for a legacy seal)."""
        try:
            override = self.override(entity)
            if override:
                path = self.image_path(override)
                if path is not None and path.exists():
                    return path, override
        except Exception:
            pass
        try:
            approved = self.approved(key)
            if approved:
                path = self.image_path(approved)
                if path is not None and path.exists():
                    return path, approved
        except Exception:
            pass
        seal = self.seal_dir / f"{key}.png"
        return (seal, None) if seal.exists() else (None, None)

    def list_proposals(self) -> list[dict]:
        base = self.work_dir / "proposals"
        if not base.is_dir():
            return []
        out = []
        for pdir in sorted(base.iterdir()):
            pfile = pdir / "proposal.json"
            if not pfile.exists():
                continue
            try:
                proposal = json.loads(pfile.read_text())
            except Exception:
                continue
            if isinstance(proposal, dict):
                proposal.setdefault("image", "image.png")
                out.append(proposal)
        return out

    def _find_proposal(self, identifier: str) -> tuple[Path, dict] | None:
        proposals = self.list_proposals()
        for proposal in proposals:
            if identifier in (proposal.get("key"), proposal.get("entity")):
                key = str(proposal.get("key") or "")
                return self.proposal_dir(key), proposal
        return None

    def find_proposal(self, identifier: str) -> tuple[Path, dict] | None:
        return self._find_proposal(identifier)

    @staticmethod
    def _select_option(proposal: dict, option: str | int | None) -> dict:
        options = [o for o in (proposal.get("options") or []) if isinstance(o, dict)]
        if not options:
            if option not in (None, "", "recommended"):
                raise ValueError("proposal has no selectable options")
            return proposal
        if option is None or str(option).strip().lower() in ("", "recommended"):
            return next((o for o in options if o.get("recommended")), options[0])
        raw = str(option).strip().lower()
        for o in options:
            method = str(o.get("method") or "").lower()
            if raw in (str(o.get("id")), method, f"option-{o.get('id')}"):
                return o
        raise ValueError(f"unknown proposal option {option!r}")

    def approve(
        self,
        identifier: str,
        *,
        option: str | int | None = None,
        duotone: bool = False,
        approved_by: str = "operator",
        approval_ref: str = "",
        now: datetime | None = None,
    ) -> dict:
        found = self._find_proposal(identifier)
        if found is None:
            raise FileNotFoundError(f"no pending logo proposal for {identifier!r}")
        pdir, proposal = found
        selected = self._select_option(proposal, option)
        method = str(selected.get("method") or "").strip()
        source_url = str(selected.get("source_url") or "").strip()
        if method != "existing_seal" and not source_url.startswith(("http://", "https://")):
            raise ValueError("proposal has no source URL; refusing to approve")
        src = pdir / str(selected.get("image") or "image.png")
        if not src.exists():
            raise FileNotFoundError(f"proposal image missing: {src}")
        key = str(proposal.get("key") or "")
        if not key:
            raise ValueError("proposal has no key")
        data = src.read_bytes()
        self.logo_dir.mkdir(parents=True, exist_ok=True)
        dest = self.logo_dir / f"{key}.png"
        dest.write_bytes(data)
        color_signature = str(selected.get("color_signature") or "")
        if not color_signature:
            try:
                with Image.open(src) as im:
                    color_signature = _color_signature(im)
            except Exception:
                color_signature = ""
        entry = {
            "key": key,
            "entity": proposal.get("entity", ""),
            "image": self._rel(dest),
            "method": selected.get("method", ""),
            "source_url": source_url,
            "source_page_url": selected.get("source_page_url", ""),
            "source_sha256": selected.get("source_sha256", ""),
            "sha256": sha256_hex(data),
            "dhash": selected.get("dhash", ""),
            "color_signature": color_signature,
            "width": selected.get("width", 0),
            "height": selected.get("height", 0),
            "kind": selected.get("kind", ""),
            "approved_at": _iso(now),
            "approved_by": approved_by or "operator",
            "approval_ref": approval_ref,
            "duotone": bool(duotone),
            "similar_search": selected.get("similar_search", {}),
            "small": bool(selected.get("small", False)),
        }
        if selected.get("id") is not None:
            entry["option"] = selected.get("id")
            entry["aspect_ratio"] = selected.get("aspect_ratio")
        manifest = self.load_manifest()
        manifest["logos"][key] = entry
        self.save_manifest(manifest)
        shutil.rmtree(pdir, ignore_errors=True)
        return entry

    def reject(self, identifier: str) -> bool:
        found = self._find_proposal(identifier)
        if found is None:
            return False
        shutil.rmtree(found[0], ignore_errors=True)
        return True

    def add_override(
        self,
        subject: LogoSubject,
        source_file: Path | str,
        *,
        source_url: str = "",
        note: str = "",
        duotone: bool = False,
        added_by: str = "operator",
        now: datetime | None = None,
    ) -> dict:
        path = Path(source_file)
        if not path.exists():
            raise FileNotFoundError(f"override image not found: {path}")
        raw = path.read_bytes()
        cand = decode_image(
            raw,
            source_url=(source_url or "").strip() or str(path),
            method="operator_override",
        )
        if cand is None:
            raise ValueError(f"cannot decode override image: {path}")
        override_dir = self.logo_dir / "overrides"
        override_dir.mkdir(parents=True, exist_ok=True)
        dest = override_dir / f"{subject.key}.png"
        dest.write_bytes(cand.png_bytes)
        overrides = self.load_overrides()
        overrides[subject.entity] = {
            "key": subject.key,
            "image": self._rel(dest),
            "source_url": source_url.strip(),
            "source_sha256": sha256_hex(raw) if source_url.strip() else "",
            "sha256": sha256_hex(cand.png_bytes),
            "dhash": cand.dhash,
            "color_signature": cand.color_signature,
            "width": cand.width,
            "height": cand.height,
            "kind": cand.kind,
            "note": note,
            "duotone": bool(duotone),
            "approved_at": _iso(now),
            "approved_by": added_by or "operator",
        }
        self.save_overrides(overrides)
        return overrides[subject.entity]

    # --- helpers ---
    @staticmethod
    def _write_json(path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(path, json.dumps(data, indent=2, sort_keys=False) + "\n")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Resolution order used by cover art
# ---------------------------------------------------------------------------


def resolve_logo_record(
    city: City, store: LogoStore | None = None
) -> tuple[Path | None, dict | None]:
    """Active logo path plus override/approved record (None for a legacy seal)."""
    store = store or LogoStore()
    entity = city.city_entity or city.slug
    key = author_key_for(city.podcast_author or "")
    path, record = store.active_logo(entity, key)
    if path is None:
        return None, None
    return path.resolve(), record


def resolve_logo_path(city: City, store: LogoStore | None = None) -> Path | None:
    """Operator override -> approved refreshed logo -> legacy committed seal."""
    path, _record = resolve_logo_record(city, store)
    return path


# ---------------------------------------------------------------------------
# Refresh check + review-first proposals
# ---------------------------------------------------------------------------


@dataclass
class RefreshResult:
    entity: str
    key: str
    status: str
    method: str | None = None
    source_url: str | None = None
    message: str = ""
    proposal: dict | None = None

    def as_dict(self) -> dict:
        return {
            "entity": self.entity,
            "key": self.key,
            "status": self.status,
            "method": self.method,
            "source_url": self.source_url,
            "message": self.message,
        }


def check_source(record: dict, fetcher: Fetcher) -> tuple[str, dict]:
    """Fetch the active image source URL and compare it with the stored fingerprint."""
    url = str(record.get("source_url") or "").strip()
    if record.get("method") == "existing_seal" and not url:
        return "unchanged", {"source_url": ""}
    if not url:
        return "missing_source_url", {}
    resp = _safe_get(fetcher, url)
    if resp is None or resp.status != 200 or not resp.body:
        return "source_unreachable", {"source_url": url, "http": getattr(resp, "status", 0)}
    src_sha = sha256_hex(resp.body)
    detail = {"source_url": url, "source_sha256": src_sha}
    if src_sha == record.get("source_sha256"):
        return "unchanged", detail
    cand = decode_image(
        resp.body,
        source_url=resp.final_url or url,
        method=str(record.get("method") or ""),
    )
    if cand is not None:
        detail.update({"width": cand.width, "height": cand.height, "dhash": cand.dhash})
        old_dhash = str(record.get("dhash") or "")
        old_color = str(record.get("color_signature") or "")
        if (
            old_dhash
            and old_color
            and dhash_distance(cand.dhash, old_dhash) <= SIMILAR_HASH_MAX_DISTANCE
            and _color_distance(old_color, cand.color_signature) <= 24
        ):
            return "unchanged_reencoded", detail
    return "source_changed", detail


def run_refresh(
    store: LogoStore,
    subjects: list[LogoSubject],
    fetcher: Fetcher,
    *,
    now: datetime | None = None,
) -> list[RefreshResult]:
    results: list[RefreshResult] = []
    for subject in subjects:
        try:
            override = store.override(subject.entity)
            approved = store.approved(subject.key)
        except Exception as exc:
            results.append(
                RefreshResult(subject.entity, subject.key, "error", message=f"store error: {exc}")
            )
            continue
        active_kind = "override" if override else ("approved" if approved else None)
        record = override if override else approved
        if record:
            status, detail = check_source(record, fetcher)
            if status in ("unchanged", "unchanged_reencoded", "source_unreachable"):
                results.append(
                    RefreshResult(
                        subject.entity,
                        subject.key,
                        status,
                        method=str(record.get("method") or "") or None,
                        source_url=str(record.get("source_url") or "") or None,
                    )
                )
                continue
            discovery = discover_logo(subject, fetcher)
            previous = {
                "active": active_kind,
                "source_url": record.get("source_url", ""),
                "source_sha256": record.get("source_sha256", ""),
                "dhash": record.get("dhash", ""),
                "width": record.get("width", 0),
                "height": record.get("height", 0),
                "check": detail,
            }
            if discovery.chosen is None:
                results.append(
                    RefreshResult(
                        subject.entity,
                        subject.key,
                        f"{status}_no_candidate",
                        message=(
                            "source changed, but discovery found no replacement; active logo kept"
                        ),
                    )
                )
                continue
            proposal = store.save_proposal(
                subject,
                discovery.chosen,
                reason=status,
                previous=previous,
                similar=discovery.similar,
                attempts=discovery.attempts,
                options=discovery.options,
                option_similar=discovery.option_similar,
                now=now,
            )
            results.append(
                RefreshResult(
                    subject.entity,
                    subject.key,
                    f"{status}_proposed",
                    method=discovery.method,
                    source_url=discovery.chosen.source_url,
                    proposal=proposal,
                )
            )
            continue
        discovery = discover_logo(subject, fetcher)
        if discovery.chosen is None:
            results.append(RefreshResult(subject.entity, subject.key, "not_found"))
            continue
        seal = store.seal_dir / f"{subject.key}.png"
        reason = "existing_seal_review" if seal.exists() else "no_approved_logo"
        proposal = store.save_proposal(
            subject,
            discovery.chosen,
            reason=reason,
            similar=discovery.similar,
            attempts=discovery.attempts,
            options=discovery.options,
            option_similar=discovery.option_similar,
            now=now,
        )
        results.append(
            RefreshResult(
                subject.entity,
                subject.key,
                "proposed",
                method=discovery.method,
                source_url=discovery.chosen.source_url,
                proposal=proposal,
            )
        )
    return results
