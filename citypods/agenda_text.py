"""Bounded extraction of agenda/packet/minutes documents.

The provider link is always the authority.  This module only extracts text and document links;
the stages decide which link may be persisted and retain source URLs/evidence for auditability.
"""

from __future__ import annotations

import csv
import io
import posixpath
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
import zipfile
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urljoin

_MINUTES_RE = re.compile(r"\bminutes?\b", re.I)
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
# A short alphanumeric case/item identifier such as "PD20-25", "ZA20-8", "SUP20-6", or "2026-0071"
# -- confirmed, on real live Granicus and Legistar agendas, to be the identifier a backup
# document's own filename/label or a per-item detail page repeats verbatim next to its parent
# item's title. Matching on this (or the full title text) is what replaces English-keyword
# matching (agenda/packet/backup/attachment/supporting) as the backup-document classification
# signal -- keyword phrases are English- and convention-specific; an item identifier embedded in
# a document's own name is not.
_ITEM_ID_RE = re.compile(r"\b[A-Za-z]{1,4}-?\d{2,4}(?:-\d{1,4})?\b")
MAX_TEXT_CHARS = 3_000_000
MAX_LINKS = 200
AGENDA_TEXT_MAX_CHARS = 3_000_000
BACKUP_ITEM_MAX_CHARS = 20_000
# Bumped 2 -> 3 (GH#1092): line-preserving placeholder classification, bounded native/OCR
# similarity, and scaled OCR budgets change the persisted quality decision.
AGENDA_TEXT_QUALITY_VERSION = "3"
# Bump when the extractor learns to read a document it used to reject (a new format or unwrap).
# Unlike the quality version this leaves accepted artifacts alone: it only lets stored
# ``placeholder-or-low-quality-html`` rejections skip their remaining backoff once, so a shipped
# parser fix heals them on the next run instead of up to 30 days later (GH#3322).
# 2: DOCX/PPTX packages served as HTML (GH#2989).
AGENDA_TEXT_EXTRACTOR_REVISION = "3"
OCR_MAX_PAGES = 120
OCR_MAX_OUTPUT_CHARS = AGENDA_TEXT_MAX_CHARS
OCR_PROBE_TIMEOUT_SECONDS = 15
OCR_FULL_TIMEOUT_SECONDS = 60
OCR_FULL_SECONDS_PER_PAGE = 5
OCR_MIN_CONFIDENCE = 60.0
OCR_MIN_ALPHA_CHARS = 100
_SIMILARITY_SAMPLE_CHARS = 8_000
_SIMILARITY_ACCEPTANCE_THRESHOLD = 0.6


class OcrUnavailableError(RuntimeError):
    """Raised when the bounded OCR fallback cannot find its required executables."""


@dataclass(frozen=True)
class DocumentLink:
    url: str
    label: str = ""
    source_url: str | None = None
    item_label: str | None = None
    kind: str = "backup"


@dataclass(frozen=True)
class AgendaTitleCandidate:
    """A structural main-agenda title candidate, with its source line for auditability."""

    title: str
    line_number: int


@dataclass(frozen=True)
class AgendaTextAssessment:
    """Bounded, explainable admission decision for one agenda candidate."""

    text: str
    source_url: str
    source_type: str
    method: str
    status: str
    eligibility: str
    reason: str
    pipeline_version: str = AGENDA_TEXT_QUALITY_VERSION
    native_chars: int = 0
    ocr_chars: int = 0
    page_count: int = 0
    native_ocr_similarity: float | None = None
    ocr_mean_confidence: float | None = None
    truncated: bool = False

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "eligibility": self.eligibility,
            "method": self.method,
            "reason": self.reason,
            "pipeline_version": self.pipeline_version,
            "extractor_revision": AGENDA_TEXT_EXTRACTOR_REVISION,
            "source_url": self.source_url,
            "native_chars": self.native_chars,
            "ocr_chars": self.ocr_chars,
            "page_count": self.page_count,
            "native_ocr_similarity": self.native_ocr_similarity,
            "ocr_mean_confidence": self.ocr_mean_confidence,
            "truncated": self.truncated,
        }


_BARE_NUMBER_RE = re.compile(r"^(?:\d+|[IVXLC]+)\.$", re.I)
_BARE_LETTER_RE = re.compile(r"^[A-Z]\.$")
_NUMBERED_TITLE_RE = re.compile(
    r"^(?P<prefix>(?:\d+|[IVXLC]+)(?:\.\s*[A-Z])?\.)\s*(?P<title>\S.*)$", re.I
)
_MARKDOWN_HEADING_RE = re.compile(r"^#{1,6}\s+(?P<title>\S.*?)(?:\s+#+)?$")
_ALL_CAPS_TITLE_RE = re.compile(r"^[A-Z][A-Z0-9 &'’/,:;()\-]{2,}$")
_AGENDA_MARKER_RE = re.compile(r"^AGENDA(?:\s+ITEMS?)?$", re.I)
_NON_TITLE_LABELS = frozenset(
    {
        "AGENDA",
        "AGENDA ITEM",
        "AGENDA ITEMS",
        "ATTACHMENT",
        "EXECUTIVE SESSION",
        "NOTICE OF PUBLIC MEETING",
        "CURRENT COMMISSIONERS",
        "EX-OFFICIO MEMBERS",
    }
)


def _clean_url(url: str) -> str:
    return url.rstrip('.,);]}>"')


def extract_pdf_text(content: bytes) -> str:
    return _extract_pdf(content)[0]


def extract_pdf_links(content: bytes, source_url: str | None = None) -> list[DocumentLink]:
    return _extract_pdf(content, source_url=source_url)[1]


def _extract_pdf(
    content: bytes, *, source_url: str | None = None
) -> tuple[str, list[DocumentLink]]:
    """Extract both text and URI annotations from one PdfReader pass."""
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError:
        # pypdf is a required dependency (pyproject.toml declares "pypdf>=5.0"); its absence here
        # means a broken environment, not a malformed document. This used to decode the PDF's own
        # raw bytes as UTF-8 and return that as "extracted text" -- real PDF container syntax and
        # compressed-stream bytes decode into plausible-looking, keyword-bearing noise rather than
        # raising, so it slipped past the quality gate (see the %PDF- guard added to
        # _is_placeholder_text as a second layer) and was persisted as a genuine
        # agenda_text_artifact. Treat this like any other unreadable native PDF instead: return no
        # text so assess_agenda_document's existing suspicious-native/OCR path handles it.
        return "", []
    links: list[DocumentLink] = []
    texts: list[str] = []
    try:
        reader = PdfReader(io.BytesIO(content))
        for page in reader.pages:
            texts.append(page.extract_text() or "")
            for annot in page.get("/Annots", []) or []:
                obj = annot.get_object()
                action = obj.get("/A") if obj else None
                uri = action.get("/URI") if action else None
                if uri:
                    url = _clean_url(str(uri))
                    links.append(
                        DocumentLink(
                            url,
                            url,
                            source_url,
                            kind="minutes" if _MINUTES_RE.search(url) else "backup",
                        )
                    )
    except (TypeError, ValueError, KeyError, PyPdfError):
        # PyPdfError (pypdf.errors.PdfReadError, DependencyError, etc.) previously wasn't caught
        # here, so a genuinely malformed PDF raised straight out of this function instead of
        # degrading gracefully like every other bad-PDF case does. That didn't produce the
        # raw-bytes corruption this module now guards against (the uncaught exception propagated
        # to AgendaTextStage's own per-candidate try/except, which just skips the candidate rather
        # than decoding anything) -- but it also meant a malformed PDF never got the chance at the
        # OCR-repair path below, unlike every other "native extraction is untrustworthy" case.
        #
        # Discard whatever partial text/links were collected before the failure rather than
        # returning them: the failure can land after several pages already appended to `texts`,
        # and if that partial prefix happens to pass the native quality checks on its own,
        # assess_agenda_document would accept a truncated agenda and skip OCR recovery entirely.
        return "", []
    text = "\n".join(texts)[:MAX_TEXT_CHARS]
    return text, _dedupe_links(links + _links_from_text(text, source_url))


_PLACEHOLDER_RE = re.compile(
    r"(?:documentviewer\.php|\bloading(?:\.\.\.|…)?\b|not currently published|"
    r"please wait|javascript (?:is )?required|an error occurred|unable to load)",
    re.I,
)
# The PDF file signature. Real extracted text never starts with this -- only raw, undecoded PDF
# container bytes do (e.g. GH's raw-agenda-bytes bug: a pypdf-import failure silently falling back
# to `content.decode("utf-8", errors="ignore")` on the whole PDF file, see _extract_pdf). That
# leaked binary reads as substantial, keyword-bearing prose to every heuristic below it -- a
# compressed content stream decodes into alpha-heavy noise that easily clears the 200-alpha-char
# and agenda_content_score thresholds by chance -- so it needs its own unambiguous, structural
# signal rather than relying on the score-based checks to catch it.
_RAW_PDF_HEADER_RE = re.compile(r"^\s*%PDF-\d")
_NOTICE_RE = re.compile(
    r"\b(?:cancel(?:led|ed)?|no meeting|meeting (?:is )?(?:postponed|rescheduled)|"
    r"meeting notice|meeting has been canceled|"
    r"no (?:bid reading|meeting)s? (?:is |are )?scheduled|"
    r"will not (?:conduct|hold) (?:a |the )?(?:bid reading|meeting))\b",
    re.I,
)
# "No action will be taken" is the one-page quorum notice Austin posts when members attend an
# event or forum together (#2779). A short agenda can say it of one part ("no action will be taken
# in executive session") and still carry numbered items, so a numbered item keeps it an agenda.
_QUORUM_NOTICE_RE = re.compile(r"\bno action will be taken\b", re.I)
_NUMBERED_AGENDA_ITEM_RE = re.compile(r"^[ \t]*\d{1,3}\.[ \t]+[A-Za-z]", re.M)
_AGENDA_NUMBER_RE = re.compile(r"(?:^|\n)\s*(?:\d+|[IVXLC]+)(?:\.[A-Z])?\.", re.I)
_GLYPH_TOKEN_SEQUENCE_RE = re.compile(r"(?:/[A-Za-z0-9_-]+[\s\n]*){5,}")
_READABLE_WORD_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]{2,}")
_BULLET_PREFIX_RE = re.compile(
    r"^(?:(?:[\u00c5\u212b]\s+)|(?:[•·\uf0b7\u25aa\u25cf\u25cb\u2022\u2023\u2043*–—\-]\s*))+"
)


def _alpha_chars(text: str) -> int:
    return sum(char.isalpha() for char in text)


def _repeated_line_ratio(text: str) -> float:
    lines = [_normalize_ws(line).casefold() for line in text.splitlines() if _normalize_ws(line)]
    if len(lines) < 3:
        return 0.0
    return 1.0 - (len(set(lines)) / len(lines))


def agenda_content_score(text: str) -> int:
    """Return a small deterministic score for visible agenda-like content."""
    if not text:
        return 0
    normalized = _normalize_ws(text).casefold()
    score = 0
    if re.search(r"\bagenda(?: items?)?\b", normalized):
        score += 1
    if _AGENDA_NUMBER_RE.search(text):
        score += 2
    if extract_agenda_title_candidates(text, max_items=20):
        score += 2
    if _alpha_chars(text) >= 500:
        score += 1
    return score


def _is_corrupted_native_text(text: str) -> bool:
    """Detect unreadable native PDF extraction from missing ToUnicode maps or broken fonts.

    PyPDF extracts literal glyph-name tokens (e.g. '/i255', '/1/2/3') or unmapped character
    sequences when a font lacks a valid ToUnicode CMap. This check catches unusable extractions
    while preserving clean multilingual, accented, and legitimate Unicode texts.
    """
    if not text or len(text) < 40:
        return False
    # Strip URLs so legitimate URL path slashes do not trigger slash checks
    no_urls = _URL_RE.sub("", text)
    if not no_urls:
        return False
    # 1. Pervasive PDF glyph-name tokens (e.g. /i255/1/5/6/7)
    if no_urls.count("/") / len(no_urls) > 0.05 or bool(_GLYPH_TOKEN_SEQUENCE_RE.search(no_urls)):
        return True
    # 2. Repeated unmapped replacement characters (U+00FF 'ÿ', U+FFFD) or control bytes
    unmapped_count = text.count("\u00ff") + text.count("\ufffd")
    if unmapped_count >= 5 and (unmapped_count / len(text) > 0.01):
        return True
    if sum(1 for c in text if ord(c) < 32 and c not in "\n\r\t") >= 5:
        return True
    # 3. Garbled character mappings where letters do not form readable words
    alpha_total = _alpha_chars(text)
    if alpha_total >= 200:
        words = _READABLE_WORD_RE.findall(text)
        alpha_in_words = sum(len(w) for w in words)
        if alpha_in_words / alpha_total < 0.50:
            return True
    return False


def _is_placeholder_text(text: str) -> bool:
    normalized = _normalize_ws(text)
    if not normalized:
        return True
    if _RAW_PDF_HEADER_RE.match(normalized):
        return True
    if _PLACEHOLDER_RE.search(normalized):
        # A real agenda can contain the word "loading" in a footnote, so only classify it as a
        # placeholder when the document is otherwise short/boilerplate or the shell signature is
        # unambiguous.
        if "documentviewer.php" in normalized.casefold() or "not currently published" in (
            normalized.casefold()
        ):
            return True
        if len(normalized) <= 500 or agenda_content_score(text) == 0:
            return True
    compact = re.sub(r"[^a-z0-9]+", "", normalized.casefold())
    return (
        bool(compact)
        and len(normalized) <= 180
        and (
            normalized.lower().startswith(("http://", "https://"))
            or bool(re.fullmatch(r"[\w./-]+(?:\.pdf)?", normalized, re.I))
        )
    )


def _is_short_notice(text: str, lines: str | None = None) -> bool:
    """``lines`` is the text before whitespace was collapsed, where item numbers start lines."""
    if not text or len(text) > 1_000:
        return False
    if _NOTICE_RE.search(text):
        return True
    return bool(
        _QUORUM_NOTICE_RE.search(text)
        and not _NUMBERED_AGENDA_ITEM_RE.search(text if lines is None else lines)
    )


# The publisher itself says there is no agenda ("This agenda is not currently published"), which
# Granicus serves for older meetings that never had one. Nothing is wrong with extraction, so the
# feed-health audit must not ask a human to inspect it.
AGENDA_NOT_PUBLISHED_REASON = "agenda-not-published"
# sha256 of the Granicus AgendaViewer "not currently published" body. Assessments recorded before
# the dedicated reason existed carry this hash with the generic placeholder reason.
_GRANICUS_NOT_PUBLISHED_HASHES = frozenset(
    {"96075776f783fdd68189d7dfa02a8515d5697b6d76b632209342235e2f41e4a1"}
)


_UNPUBLISHED_NOTICE_RE = re.compile(r"\bthis agenda is not currently published\b", re.I)


def _is_publisher_unpublished_notice(text: str) -> bool:
    """The publisher's whole-page notice, not a real agenda that merely uses the phrase."""
    normalized = _normalize_ws(text)
    return len(normalized) <= 500 and bool(_UNPUBLISHED_NOTICE_RE.search(normalized))


def is_unpublished_agenda(assessment: dict | None) -> bool:
    """Whether a stored assessment records the publisher's own "no agenda published" answer."""
    if not isinstance(assessment, dict):
        return False
    reason = assessment.get("reason")
    return reason == AGENDA_NOT_PUBLISHED_REASON or (
        reason == "placeholder-or-low-quality-html"
        and assessment.get("document_hash") in _GRANICUS_NOT_PUBLISHED_HASHES
    )


# An assessment is *terminal* when re-assessing the same bytes with the same quality pipeline
# cannot change the answer. Native-text extraction and the OCR probe are both pure functions of the
# document, so `ambiguous-native-and-ocr` and `corrupted-native-text` reproduce exactly on every
# retry: what is left is a decision (accept the native layer, widen the OCR budget, or stop
# trying), not another attempt. `empty-document` is byte-for-byte the same too: a publisher's
# zero-byte upload can never clear an OCR retry (#2779). `placeholder-or-low-quality-html` is
# deliberately *not* terminal -- it usually means the fetch landed on a viewer shell, which the
# portal (or our unwrap) can legitimately change between runs (#2779).
AGENDA_TERMINAL_REASONS = frozenset(
    {"ambiguous-native-and-ocr", "corrupted-native-text", "empty-document"}
)
AGENDA_TERMINAL_ATTEMPTS = 3


def is_terminal_agenda_rejection(assessment: dict | None) -> bool:
    """Whether a stored assessment is a settled verdict on an unchanged document (#2779).

    True once a deterministic rejection reason has been reproduced ``AGENDA_TERMINAL_ATTEMPTS``
    times under the current :data:`AGENDA_TEXT_QUALITY_VERSION`. The enrichment stage then skips
    the native-text/OCR pass for the same ``document_hash``, and the daily audit stops reporting it
    as work needing a human. A changed document (different hash) or a quality-pipeline version bump
    starts a fresh assessment, so neither a replaced agenda nor a corrected extractor stays stuck.
    """
    if not isinstance(assessment, dict):
        return False
    if assessment.get("status") != "rejected":
        return False
    if str(assessment.get("pipeline_version") or "") != AGENDA_TEXT_QUALITY_VERSION:
        return False
    if str(assessment.get("reason") or "") not in AGENDA_TERMINAL_REASONS:
        return False
    return int(assessment.get("assessment_attempts", 0) or 0) >= AGENDA_TERMINAL_ATTEMPTS


def is_rejected_by_older_extractor(quality: dict | None) -> bool:
    """Whether the latest assessment is a format rejection an older extractor produced."""
    if not isinstance(quality, dict):
        return False
    latest = quality.get("last_assessment") or quality
    return (
        latest.get("status") == "rejected"
        and latest.get("reason") == "placeholder-or-low-quality-html"
        and latest.get("extractor_revision") != AGENDA_TEXT_EXTRACTOR_REVISION
        and not is_unpublished_agenda(latest)
    )


def with_extractor_retry_consumed(quality: dict) -> dict:
    """Mark the current extractor as having tried, so a failed refetch backs off normally."""
    if not is_rejected_by_older_extractor(quality):
        return quality
    updated = dict(quality)
    if isinstance(updated.get("last_assessment"), dict):
        latest = updated["last_assessment"] = dict(updated["last_assessment"])
    else:
        latest = updated
    latest["extractor_revision"] = AGENDA_TEXT_EXTRACTOR_REVISION
    return updated


def classify_agenda_text(text: str) -> str:
    """Return the shared coarse class used by production and chapter research."""
    normalized = _normalize_ws(text)
    if not normalized:
        return "empty"
    if "not currently published" in normalized.casefold():
        return "unpublished-placeholder"
    if _is_placeholder_text(text):
        return "viewer-placeholder"
    if _is_short_notice(normalized, text):
        return "short-notice"
    return "complete"


def agenda_chapter_eligible(quality: dict | None) -> bool:
    """Whether an accepted artifact is suitable input for agenda-item/chapter extraction."""
    return bool(
        isinstance(quality, dict)
        and quality.get("status") == "accepted"
        and quality.get("eligibility") == "agenda"
    )


def _pdf_page_count(content: bytes) -> int:
    try:
        from pypdf import PdfReader

        return len(PdfReader(io.BytesIO(content)).pages)
    except Exception:  # noqa: BLE001 - page count is diagnostic, not an extraction prerequisite
        return 0


def _ocr_page_numbers(page_count: int) -> list[int]:
    if page_count <= 0:
        return [1]
    pages = {1, min(page_count, OCR_MAX_PAGES)}
    if page_count > 2:
        pages.add((page_count + 1) // 2)
    return sorted(pages)


def _pdf_pages_text(content: bytes, pages: list[int], page_count: int) -> str:
    """Native text of just ``pages`` (1-based); "" if they are the whole document or unreadable.

    The caller falls back to the whole native text, which is what it would compare anyway when
    the probe already covers every page.
    """
    if not 0 < len(pages) < page_count:
        return ""
    try:
        from pypdf import PdfReader
        from pypdf.errors import DependencyError, PdfReadError
    except ImportError:
        return ""
    try:
        reader = PdfReader(io.BytesIO(content))
        texts = [
            reader.pages[page - 1].extract_text() or ""
            for page in pages
            if 0 < page <= len(reader.pages)
        ]
    except (DependencyError, PdfReadError, TypeError, ValueError, KeyError, IndexError):
        return ""
    return "\n".join(texts)[:AGENDA_TEXT_MAX_CHARS]


def _ocr_pdf_pages(
    content: bytes,
    pages: list[int],
    *,
    timeout: int,
    preserve_lines: bool = False,
) -> tuple[str, float | None]:
    """Render selected PDF pages and return Tesseract text plus mean word confidence.

    By default each page comes back as one space-joined line, which is what agenda assessment was
    built on. ``preserve_lines`` keeps Tesseract's own line breaks, which attendance parsing needs:
    a heading such as "PRESENT:" is only a heading at the start of a line.
    """
    if not shutil.which("pdftocairo") or not shutil.which("tesseract"):
        raise OcrUnavailableError
    with tempfile.TemporaryDirectory(prefix="citypods-ocr-") as temp_dir:
        root = Path(temp_dir)
        pdf_path = root / "agenda.pdf"
        pdf_path.write_bytes(content)
        texts: list[str] = []
        confidences: list[float] = []
        deadline = time.monotonic() + timeout
        for page in pages:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("ocr", timeout)
            image_prefix = root / f"page-{page}"
            subprocess.run(
                [
                    "pdftocairo",
                    "-png",
                    "-scale-to",
                    "2400",
                    "-singlefile",
                    "-f",
                    str(page),
                    "-l",
                    str(page),
                    str(pdf_path),
                    str(image_prefix),
                ],
                check=True,
                capture_output=True,
                timeout=remaining,
            )
            image_path = image_prefix.with_suffix(".png")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("ocr", timeout)
            proc = subprocess.run(
                ["tesseract", str(image_path), "stdout", "--psm", "6", "tsv"],
                check=True,
                capture_output=True,
                text=True,
                timeout=remaining,
            )
            rows = csv.DictReader(proc.stdout.splitlines(), delimiter="\t")
            page_words: list[str] = []
            lines: dict[tuple[str, str, str], list[str]] = {}
            for row in rows:
                word = (row.get("text") or "").strip()
                try:
                    confidence = float(row.get("conf") or -1)
                except ValueError:
                    confidence = -1
                if word:
                    page_words.append(word)
                    line_key = (
                        row.get("block_num") or "",
                        row.get("par_num") or "",
                        row.get("line_num") or "",
                    )
                    lines.setdefault(line_key, []).append(word)
                    if confidence >= 0:
                        confidences.append(confidence)
            if page_words:
                if preserve_lines:
                    texts.append("\n".join(" ".join(words) for words in lines.values()))
                else:
                    texts.append(" ".join(page_words))
                if sum(len(item) for item in texts) >= OCR_MAX_OUTPUT_CHARS:
                    break
        text = "\n".join(texts)
        return text[:OCR_MAX_OUTPUT_CHARS], (
            sum(confidences) / len(confidences) if confidences else None
        )


def assess_agenda_document(
    content: bytes,
    *,
    content_type: str,
    source_url: str,
    ocr_runner=None,
) -> tuple[AgendaTextAssessment, list[DocumentLink]]:
    """Assess one fetched agenda candidate and optionally recover suspicious PDFs with OCR."""
    ooxml_kind = _ooxml_kind(content)
    is_pdf = ooxml_kind is None and _is_pdf(content_type, source_url, content)
    source_type = "pdf" if is_pdf else (ooxml_kind or "html")
    if not content.strip():
        # A 200 with an empty body is the publisher's stored document, not a transient failure:
        # the same URL returns the same zero bytes and OCR can only fail on them again, so the
        # verdict settles as `empty-document` instead of the retryable `ocr-probe-failed` (#2779).
        return (
            AgendaTextAssessment(
                "",
                source_url,
                source_type,
                "none",
                "rejected",
                "unknown",
                "empty-document",
            ),
            [],
        )
    native, discovered = extract_document(content, content_type=content_type, source_url=source_url)
    page_count = _pdf_page_count(content) if is_pdf else 0
    native = native[:AGENDA_TEXT_MAX_CHARS]
    native_alpha = _alpha_chars(native)
    native_score = agenda_content_score(native)
    native_corrupted = _is_corrupted_native_text(native)
    native_suspicious = (
        _is_placeholder_text(native)
        or native_corrupted
        or native_alpha < 200
        or native_score == 0
        or _repeated_line_ratio(native) > 0.55
    )

    if _is_short_notice(native) and not _is_placeholder_text(native) and not native_corrupted:
        return (
            AgendaTextAssessment(
                native,
                source_url,
                source_type,
                "native",
                "accepted",
                "notice",
                "short-notice",
                native_chars=len(native),
                page_count=page_count,
                truncated=len(native) >= AGENDA_TEXT_MAX_CHARS,
            ),
            discovered,
        )
    if not is_pdf and not native_suspicious:
        return (
            AgendaTextAssessment(
                native,
                source_url,
                source_type,
                "native",
                "accepted",
                "agenda",
                "native-quality-pass",
                native_chars=len(native),
                truncated=len(native) >= AGENDA_TEXT_MAX_CHARS,
            ),
            discovered,
        )
    if is_pdf and not native_suspicious:
        return (
            AgendaTextAssessment(
                native,
                source_url,
                source_type,
                "native",
                "accepted",
                "agenda",
                "native-quality-pass",
                native_chars=len(native),
                page_count=page_count,
                truncated=len(native) >= AGENDA_TEXT_MAX_CHARS,
            ),
            discovered,
        )
    if not is_pdf and native_suspicious:
        return (
            AgendaTextAssessment(
                "",
                source_url,
                source_type,
                "none",
                "rejected",
                "unknown",
                AGENDA_NOT_PUBLISHED_REASON
                if _is_publisher_unpublished_notice(native)
                else "placeholder-or-low-quality-html",
                native_chars=len(native),
            ),
            discovered,
        )

    pages = _ocr_page_numbers(page_count)
    runner = ocr_runner or _ocr_pdf_pages
    try:
        # OCR keeps its own line breaks: the content score's numbering and title heuristics are
        # line-anchored, so a page joined into one line scored lower than the same page's native
        # text and a scan with a sparse text layer could never be "materially better" (#2779).
        probe_text, probe_confidence = runner(
            content, pages, timeout=OCR_PROBE_TIMEOUT_SECONDS, preserve_lines=True
        )
    except Exception as exc:  # noqa: BLE001 - convert tool failures into durable diagnostics
        if native_corrupted:
            reason = "corrupted-native-text"
        elif isinstance(exc, subprocess.TimeoutExpired):
            reason = "ocr-timeout"
        elif isinstance(exc, OcrUnavailableError):
            reason = "ocr-unavailable"
        else:
            reason = "ocr-probe-failed"
        return (
            AgendaTextAssessment(
                "",
                source_url,
                "pdf",
                "none",
                "rejected",
                "unknown",
                reason,
                native_chars=len(native),
                page_count=page_count,
            ),
            discovered,
        )
    probe_score = agenda_content_score(probe_text)
    probe_alpha = _alpha_chars(probe_text)
    if (
        probe_alpha < OCR_MIN_ALPHA_CHARS
        or (probe_confidence is not None and probe_confidence < OCR_MIN_CONFIDENCE)
        or probe_score == 0
    ):
        return (
            AgendaTextAssessment(
                "",
                source_url,
                "pdf",
                "none",
                "rejected",
                "unknown",
                "corrupted-native-text" if native_corrupted else "ambiguous-native-and-ocr",
                native_chars=len(native),
                ocr_chars=len(probe_text),
                page_count=page_count,
                ocr_mean_confidence=probe_confidence,
            ),
            discovered,
        )

    # The probe reads only a few pages, so it is compared with the native text of those same
    # pages. Against the whole document a long agenda could never reach the threshold (#2779).
    native_similarity = _bounded_text_similarity(
        _pdf_pages_text(content, pages, page_count) or native, probe_text
    )
    materially_better = (
        probe_alpha >= max(OCR_MIN_ALPHA_CHARS, native_alpha * 2) and probe_score > native_score
    )
    if not materially_better and native_suspicious and native_alpha >= OCR_MIN_ALPHA_CHARS:
        materially_better = probe_score > native_score and probe_alpha >= native_alpha * 1.5
    if not materially_better and native_corrupted:
        # Corrupted native PDF text (e.g. broken font encodings or glyph dumps) cannot be used
        # even if OCR word counts happen to be lower than the corrupted stream's token count.
        materially_better = probe_score > 0 and probe_alpha >= OCR_MIN_ALPHA_CHARS
    if not materially_better and native_similarity < _SIMILARITY_ACCEPTANCE_THRESHOLD:
        return (
            AgendaTextAssessment(
                "",
                source_url,
                "pdf",
                "none",
                "rejected",
                "unknown",
                "corrupted-native-text" if native_corrupted else "ambiguous-native-and-ocr",
                native_chars=len(native),
                ocr_chars=len(probe_text),
                page_count=page_count,
                native_ocr_similarity=native_similarity,
                ocr_mean_confidence=probe_confidence,
            ),
            discovered,
        )
    if materially_better:
        try:
            full_text, full_confidence = runner(
                content,
                list(range(1, min(page_count, OCR_MAX_PAGES) + 1)),
                timeout=max(
                    OCR_FULL_TIMEOUT_SECONDS,
                    OCR_FULL_SECONDS_PER_PAGE * max(1, min(page_count, OCR_MAX_PAGES)),
                ),
                preserve_lines=True,
            )
        except Exception as exc:  # noqa: BLE001 - required OCR failure is durable and retryable
            if native_corrupted:
                reason = "corrupted-native-text"
            elif isinstance(exc, subprocess.TimeoutExpired):
                reason = "ocr-timeout"
            elif isinstance(exc, OcrUnavailableError):
                reason = "ocr-unavailable"
            else:
                reason = "ocr-full-failed"
            return (
                AgendaTextAssessment(
                    "",
                    source_url,
                    "pdf",
                    "none",
                    "rejected",
                    "unknown",
                    reason,
                    native_chars=len(native),
                    ocr_chars=len(probe_text),
                    page_count=page_count,
                    native_ocr_similarity=native_similarity,
                    ocr_mean_confidence=probe_confidence,
                ),
                discovered,
            )
        full_text = full_text[:AGENDA_TEXT_MAX_CHARS]
        full_alpha = _alpha_chars(full_text)
        score_insufficient = (
            agenda_content_score(full_text) == 0
            if native_corrupted
            else agenda_content_score(full_text) <= native_score
        )
        if (
            full_alpha < OCR_MIN_ALPHA_CHARS
            or (full_confidence is not None and full_confidence < OCR_MIN_CONFIDENCE)
            or score_insufficient
        ):
            return (
                AgendaTextAssessment(
                    "",
                    source_url,
                    "pdf",
                    "none",
                    "rejected",
                    "unknown",
                    "corrupted-native-text" if native_corrupted else "ocr-full-quality-failed",
                    native_chars=len(native),
                    ocr_chars=len(full_text),
                    page_count=page_count,
                    native_ocr_similarity=native_similarity,
                    ocr_mean_confidence=full_confidence,
                    truncated=len(full_text) >= AGENDA_TEXT_MAX_CHARS,
                ),
                discovered,
            )
        return (
            AgendaTextAssessment(
                full_text,
                source_url,
                "pdf",
                "ocr",
                "accepted",
                "agenda",
                "ocr-materially-better",
                native_chars=len(native),
                ocr_chars=len(full_text),
                page_count=page_count,
                native_ocr_similarity=native_similarity,
                ocr_mean_confidence=full_confidence,
                truncated=len(full_text) >= AGENDA_TEXT_MAX_CHARS,
            ),
            discovered,
        )
    if native_corrupted:
        return (
            AgendaTextAssessment(
                "",
                source_url,
                "pdf",
                "none",
                "rejected",
                "unknown",
                "corrupted-native-text",
                native_chars=len(native),
                ocr_chars=len(probe_text),
                page_count=page_count,
                native_ocr_similarity=native_similarity,
                ocr_mean_confidence=probe_confidence,
            ),
            discovered,
        )
    return (
        AgendaTextAssessment(
            native,
            source_url,
            "pdf",
            "native",
            "accepted",
            "agenda",
            "native-ocr-agreement",
            native_chars=len(native),
            ocr_chars=len(probe_text),
            page_count=page_count,
            native_ocr_similarity=native_similarity,
            ocr_mean_confidence=probe_confidence,
            truncated=len(native) >= AGENDA_TEXT_MAX_CHARS,
        ),
        discovered,
    )


def extract_pdf_layout_text(content: bytes) -> str:
    """Extract a PDF's visual reading layout using the existing pypdf dependency.

    This is intentionally a lightweight representation rather than a lossy PDF-to-HTML or OCR
    conversion. It preserves indentation/line separation for agenda heading experiments while the
    normal text extractor remains the stable, bounded artifact used elsewhere.
    """
    try:
        from pypdf import PdfReader
        from pypdf.errors import DependencyError, PdfReadError
    except ImportError:
        # Same reasoning as _extract_pdf's ImportError branch: a missing pypdf is a broken
        # environment, not a malformed document, and raw PDF bytes must never be handed back as
        # if they were extracted text.
        return ""
    try:
        reader = PdfReader(io.BytesIO(content))
        return "\n".join(
            page.extract_text(extraction_mode="layout") or "" for page in reader.pages
        )[:MAX_TEXT_CHARS]
    except (DependencyError, PdfReadError, TypeError, ValueError, KeyError):
        return _extract_pdf(content)[0]


def _is_pdf(content_type: str, source_url: str | None, content: bytes | None = None) -> bool:
    """PDF by content type, URL suffix, or -- when ``content`` is given -- the file signature.

    Some portals serve a real PDF as ``application/octet-stream`` from an extensionless URL
    (swagit ``/videos/N/agenda``); without the byte check those fall into the HTML path and are
    rejected as placeholder-or-low-quality-html."""
    return (
        "pdf" in content_type.lower()
        or (source_url or "").lower().split("?", 1)[0].endswith(".pdf")
        or (content is not None and content.lstrip()[:5] == b"%PDF-")
    )


def _links_from_text(text: str, source_url: str | None) -> list[DocumentLink]:
    return [
        DocumentLink(
            _clean_url(raw),
            _clean_url(raw),
            source_url,
            kind="minutes" if _MINUTES_RE.search(raw) else "backup",
        )
        for raw in _URL_RE.findall(text)
    ]


def extract_html(
    content: bytes | str, source_url: str | None = None
) -> tuple[str, list[DocumentLink]]:
    raw = content.decode("utf-8", errors="ignore") if isinstance(content, bytes) else content
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return _URL_RE.sub("", raw)[:MAX_TEXT_CHARS], _dedupe_links(
            [
                DocumentLink(
                    _clean_url(u),
                    u,
                    source_url,
                    kind="minutes" if _MINUTES_RE.search(u) else "backup",
                )
                for u in _URL_RE.findall(raw)
            ]
        )
    soup = BeautifulSoup(raw, "html.parser")
    for node in soup.find_all(["script", "style", "nav", "footer", "noscript"]):
        node.decompose()
    links: list[DocumentLink] = []
    for anchor in soup.find_all("a", href=True):
        href = urljoin(source_url or "", str(anchor.get("href")))
        if not href.lower().startswith("http"):
            continue
        label = " ".join(anchor.get_text(" ", strip=True).split())
        haystack = f"{label} {href}"
        # Every same-origin-validated link on the page becomes a backup-document candidate --
        # not gated on English keywords (agenda/packet/backup/attachment/supporting), since a
        # different city's agenda platform may label these links entirely differently (or not
        # label them with words at all, e.g. Legistar's bare "File #" links). Bounded by
        # MAX_LINKS and, at the fetch site (AgendaTextStage), by the same SSRF-gated
        # same-origin/domain checks every other candidate link already goes through -- this is a
        # classification change, not a change to what is safe to fetch. Real attribution to a
        # specific agenda item happens later (attribute_links_by_content / the position-based
        # fallback), not here.
        kind = "minutes" if _MINUTES_RE.search(haystack) else "backup"
        links.append(DocumentLink(_clean_url(href), label, source_url, label or None, kind))
    return soup.get_text("\n", strip=True)[:MAX_TEXT_CHARS], _dedupe_links(links)


def extract_html_outline(content: bytes | str) -> str:
    """Return a small Markdown-like outline from semantic HTML agenda headings.

    Standard heading elements are retained, as are Granicus-style links carrying an ``Agenda``
    CSS class. This supplements, rather than replaces, the full plain text: it deliberately does
    not infer headings from typography such as arbitrary bold text.
    """
    raw = content.decode("utf-8", errors="ignore") if isinstance(content, bytes) else content
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return ""
    soup = BeautifulSoup(raw, "html.parser")
    for node in soup.find_all(["script", "style", "nav", "footer", "noscript"]):
        node.decompose()
    lines: list[str] = []
    seen: set[str] = set()
    for node in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "a"]):
        if node.name == "a":
            classes = node.get("class") or []
            if not any(str(css_class).casefold() == "agenda" for css_class in classes):
                continue
            level = 2
        else:
            level = int(node.name[1])
        title = _normalize_ws(node.get_text(" ", strip=True))
        key = title.casefold()
        if len(title) < 3 or key in seen:
            continue
        seen.add(key)
        lines.append(f"{'#' * level} {title}")
    return "\n".join(lines)[:MAX_TEXT_CHARS]


def extract_agenda_outline(
    content: bytes, *, content_type: str = "", source_url: str | None = None
) -> str:
    """Create a lightweight format-aware agenda outline for title-selection evaluation.

    Callers preserve it separately from ``extract_document``'s full text so a future prompt can
    use visual/semantic heading evidence without losing the original searchable agenda artifact.
    """
    if _is_pdf(content_type, source_url, content):
        return extract_pdf_layout_text(content)
    return extract_html_outline(content)


def extract_agenda_pdf(content: bytes) -> str:
    return extract_pdf_text(content)


def extract_agenda_html(content: bytes) -> str:
    return extract_html(content)[0]


def extract_agenda_text(
    agenda_url: str | None, agenda_portal_url: str | None, session
) -> str | None:
    url = agenda_portal_url or agenda_url
    if not url:
        return None
    try:
        from citypods.http import fetch_document_bytes

        content, content_type = fetch_document_bytes(session, url, timeout=30)
        text, _ = extract_document(
            content,
            content_type=content_type,
            source_url=url,
        )
        text = re.sub(r"\s+", " ", text).strip()[:AGENDA_TEXT_MAX_CHARS]
        return text if len(text) >= 20 else None
    except Exception:
        return None


def extract_agenda_title_candidates(
    text: str, *, max_items: int = 200
) -> list[AgendaTitleCandidate]:
    """Return conservative, line-structured title candidates from a main agenda.

    This is intentionally a *candidate* extractor, not a claim that every listed line was
    discussed or deserves a chapter. It recognizes numbered items and all-caps section headings
    after an ``AGENDA`` marker when present, while retaining source-line evidence for benchmark
    review. Backup/packet text is never passed here.
    """
    if max_items < 1:
        raise ValueError("max_items must be positive")
    candidates: list[AgendaTitleCandidate] = []
    seen: set[str] = set()
    after_marker = False
    pending_prefix: str | None = None
    current_section_prefix: str | None = None

    def add(title: str, line_number: int) -> None:
        normalized = _normalize_ws(title)
        key = normalized.casefold()
        if (
            len(normalized) < 3
            or len(normalized) > 2_000
            or key in {label.casefold() for label in _NON_TITLE_LABELS}
            or key in seen
            or len(candidates) >= max_items
        ):
            return
        seen.add(key)
        candidates.append(AgendaTitleCandidate(normalized, line_number))

    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for line_number, raw_line in enumerate(lines, start=1):
        line = _normalize_ws(raw_line)
        if not line:
            continue
        line = _BULLET_PREFIX_RE.sub("", line).strip()
        if not line:
            continue
        if _AGENDA_MARKER_RE.fullmatch(line):
            after_marker = True
            pending_prefix = None
            current_section_prefix = None
            continue
        markdown_heading = _MARKDOWN_HEADING_RE.fullmatch(line)
        if markdown_heading:
            add(markdown_heading.group("title"), line_number)
            continue
        if _BARE_LETTER_RE.fullmatch(line) and (pending_prefix or current_section_prefix):
            pending_prefix = f"{pending_prefix or current_section_prefix} {line}"
            continue
        if _BARE_NUMBER_RE.fullmatch(line):
            pending_prefix = line
            current_section_prefix = line
            continue
        numbered = _NUMBERED_TITLE_RE.fullmatch(line)
        if numbered:
            prefix = numbered.group("prefix")
            section = re.match(r"^(?:\d+|[IVXLC]+)\.", prefix, re.I)
            if section:
                current_section_prefix = section.group(0)
            clean_title = _BULLET_PREFIX_RE.sub("", numbered.group("title")).strip()
            add(f"{prefix} {clean_title}", line_number)
            pending_prefix = None
            continue
        if pending_prefix:
            # PDF extraction often puts an item's numeric prefix and its title on separate lines.
            # Consume exactly the immediate meaningful continuation; attachment labels should not
            # become titles and leave the prefix available for the actual following title.
            if line.casefold() not in {"attachment:", "attachment"}:
                add(f"{pending_prefix} {line}", line_number)
                pending_prefix = None
            continue
        if after_marker and _ALL_CAPS_TITLE_RE.fullmatch(line):
            add(line, line_number)
    return candidates


def agenda_title_similarity(left: str, right: str) -> float:
    """Return tolerant title similarity for extraction evaluation, not an attribution claim."""

    def normalize(value: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", _normalize_ws(value).casefold()).strip()

    left_norm, right_norm = normalize(left), normalize(right)
    if not left_norm or not right_norm:
        return 0.0
    if min(len(left_norm), len(right_norm)) >= 8 and (
        left_norm in right_norm or right_norm in left_norm
    ):
        return 1.0
    return SequenceMatcher(a=left_norm, b=right_norm).ratio()


def _bounded_text_similarity(left: str, right: str) -> float:
    """Compare bounded normalized samples without allowing hostile inputs to consume the run.

    The persisted diagnostic is exact only when both normalized inputs fit the sample bound. When
    their lengths make the acceptance threshold mathematically impossible, the cheap upper bound is
    returned instead of running ``SequenceMatcher``. Otherwise the comparison uses a fixed prefix;
    the quality gate only needs a conservative agreement signal, not a whole-document similarity.
    """
    left_norm = _normalize_ws(left).casefold()
    right_norm = _normalize_ws(right).casefold()
    if not left_norm or not right_norm:
        return 0.0
    upper_bound = 2 * min(len(left_norm), len(right_norm)) / (len(left_norm) + len(right_norm))
    if upper_bound < _SIMILARITY_ACCEPTANCE_THRESHOLD:
        return upper_bound
    return SequenceMatcher(
        a=left_norm[:_SIMILARITY_SAMPLE_CHARS],
        b=right_norm[:_SIMILARITY_SAMPLE_CHARS],
    ).ratio()


def attribute_links_to_chapters(
    links: list[tuple[int, str]], chapters: list[dict], pdf_page_count: int
) -> list[tuple[int | None, str | None, str]]:
    """Order-based fallback attribution: distribute links across chapters proportionally by
    page-order position. Kept as the graceful fallback (review/29 §6a's original design) for when
    ``attribute_links_by_content`` finds no identifier/title match at all -- not guaranteed
    precise, good enough for "which item is this probably about" rather than a hard guarantee."""
    if not chapters:
        return [(None, None, url) for _, url in links]
    total_pages = max(1, pdf_page_count)
    out: list[tuple[int | None, str | None, str]] = []
    for page_index, url in links:
        chapter_index = min(len(chapters) - 1, (max(0, page_index) * len(chapters)) // total_pages)
        out.append((chapter_index, chapters[chapter_index].get("title"), url))
    return out


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def item_identifiers(title: str) -> list[str]:
    """Short alphanumeric case/item identifiers found in a chapter title (e.g. "PD20-25" out of
    "Zoning Case PD20-25"). Confirmed, on real Granicus and Legistar agendas, to be the string a
    backup document's own filename/label or per-item detail page repeats verbatim -- a stronger,
    more broadly generalizable signal than the title's full text (which may be paraphrased or
    truncated in a document label) or page/text position alone."""
    return [m.group(0) for m in _ITEM_ID_RE.finditer(title)]


def chapter_text_matches(candidate_text: str, chapter_title: str) -> bool:
    """Does ``candidate_text`` (a link's own label/URL, or a fetched page's extracted text)
    plausibly belong to ``chapter_title``? Prefers an item identifier match (see
    ``item_identifiers``); falls back to the whitespace-normalized full title as a substring."""
    if not candidate_text or not chapter_title:
        return False
    haystack = _normalize_ws(candidate_text).casefold()
    identifiers = item_identifiers(chapter_title)
    if identifiers:
        # A boundary-aware match, not raw containment: "PD20-2" is a substring of
        # "PD20-25" (a different, longer case number), so a plain `in` check would attribute a
        # backup document to the wrong item whenever one case number is a prefix of another.
        return any(
            re.search(rf"(?<![0-9a-z]){re.escape(identifier.casefold())}(?![0-9a-z])", haystack)
            for identifier in identifiers
        )
    return _normalize_ws(chapter_title).casefold() in haystack


def attribute_links_by_content(
    links: list[DocumentLink], chapters: list[dict]
) -> list[tuple[int | None, str | None, DocumentLink]]:
    """Attribute each link to a chapter by matching an item/case identifier or the chapter title
    itself against the link's own label/URL text -- platform-agnostic (validated against real
    Legistar and Granicus agendas, see review/29), unlike ``attribute_links_to_chapters``'s
    page-position proxy. A link that matches no chapter is left unattributed (``None``) rather
    than guessed; callers should fall back to ``attribute_links_to_chapters`` for those."""
    result: list[tuple[int | None, str | None, DocumentLink]] = []
    for link in links:
        haystack = f"{link.label or ''} {link.url}"
        matched: tuple[int, str] | None = None
        for index, chapter in enumerate(chapters):
            title = str(chapter.get("title") or "")
            if title and chapter_text_matches(haystack, title):
                matched = (index, title)
                break
        if matched is None:
            result.append((None, None, link))
        else:
            result.append((matched[0], matched[1], link))
    return result


def resolve_chapter_spans(
    text: str, chapter_titles: list[str]
) -> tuple[str, list[tuple[int, int] | None]]:
    """Locate each chapter title, in order, within ``text`` and return (a) the
    whitespace-normalized/casefolded text those offsets are valid against, and (b) one
    ``(start, end)`` span per chapter -- text between title *i* and title *i+1* belongs to
    chapter *i*. A title not found (out of order, paraphrased, or simply absent from this
    document) resolves to ``None`` for that chapter rather than a guessed span; the next
    found title still anchors the span *before* it correctly, since the search cursor only
    advances on an actual match.

    Text before the first resolved title (meeting-notice boilerplate, hearing sign-up
    instructions -- typically NOT part of any agenda item) belongs to no chapter and is exactly
    what callers should treat as excluded preamble.
    """
    norm_text = _normalize_ws(text).casefold()
    starts: list[int | None] = []
    cursor = 0
    for title in chapter_titles:
        norm_title = _normalize_ws(title).casefold()
        if not norm_title:
            starts.append(None)
            continue
        idx = norm_text.find(norm_title, cursor)
        if idx == -1:
            starts.append(None)
            continue
        starts.append(idx)
        cursor = idx + len(norm_title)
    spans: list[tuple[int, int] | None] = []
    for i, start in enumerate(starts):
        if start is None:
            spans.append(None)
            continue
        end = next((nxt for nxt in starts[i + 1 :] if nxt is not None), len(norm_text))
        spans.append((start, end))
    return norm_text, spans


def extract_backup_item(url: str, session) -> tuple[str | None, bool]:
    try:
        from citypods.http import fetch_document_bytes

        content, content_type = fetch_document_bytes(session, url, timeout=30)
        text, _ = extract_document(
            content,
            content_type=content_type,
            source_url=url,
        )
        truncated = len(text) > BACKUP_ITEM_MAX_CHARS
        return (text[:BACKUP_ITEM_MAX_CHARS].strip() or None), truncated
    except Exception:
        return None, False


_OOXML_ZIP_MAGIC = b"PK\x03\x04"
_OOXML_MAX_PART_BYTES = 32_000_000
_OOXML_MAX_TOTAL_BYTES = 64_000_000


def _ooxml_kind(content: bytes) -> str | None:
    """Return ``docx`` or ``pptx`` for a bounded OOXML ZIP, else ``None``.

    Portals sometimes serve PowerPoint or Word documents from HTML-viewer URLs with an HTML
    content type. Detection is by ZIP magic and the OOXML package parts, never the response
    header or URL suffix (#2989).
    """
    if not content.startswith(_OOXML_ZIP_MAGIC):
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = set(archive.namelist())
    except Exception:  # noqa: BLE001 - malformed archives fall back to HTML handling
        return None
    if "[Content_Types].xml" not in names:
        return None
    if "word/document.xml" in names:
        return "docx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    return None


def _read_ooxml_part(archive: zipfile.ZipFile, name: str, budget: list[int]) -> bytes | None:
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size > _OOXML_MAX_PART_BYTES or info.file_size > budget[0]:
        return None
    # Reserve the allowance before decompression: a member whose CRC check fails can consume
    # the whole read and then raise, and must still count against the package total.
    budget[0] -= info.file_size
    try:
        with archive.open(info) as handle:
            data = handle.read(info.file_size + 1)
    except Exception:  # noqa: BLE001 - encrypted/corrupt members fail closed
        return None
    if len(data) > info.file_size:
        return None
    return data


def _reject_xml_declaration(*_args) -> None:
    raise ValueError("XML declarations are not allowed")


def _parse_ooxml_part(archive: zipfile.ZipFile, name: str, budget: list[int]) -> ET.Element | None:
    data = _read_ooxml_part(archive, name, budget)
    if data is None:
        return None
    try:
        # Expat sees declarations regardless of the XML byte encoding (for example UTF-16
        # with a BOM), before ElementTree parses the same member.
        scanner = expat.ParserCreate()
        scanner.StartDoctypeDeclHandler = _reject_xml_declaration
        scanner.EntityDeclHandler = _reject_xml_declaration
        scanner.Parse(data, True)
        return ET.fromstring(data)
    except (expat.ExpatError, ET.ParseError, LookupError, ValueError):
        return None


def _xml_local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _ooxml_paragraph_text(element: ET.Element) -> str:
    parts: list[str] = []
    for node in element.iter():
        name = _xml_local_name(node.tag)
        if name == "t":
            parts.append(node.text or "")
        elif name == "tab":
            parts.append("\t")
        elif name in {"br", "cr"}:
            parts.append("\n")
    return "".join(parts).strip()


def _extract_docx_text(archive: zipfile.ZipFile, budget: list[int]) -> str | None:
    root = _parse_ooxml_part(archive, "word/document.xml", budget)
    if root is None:
        return None
    paragraphs: list[str] = []
    for node in root.iter():
        if _xml_local_name(node.tag) != "p":
            continue
        text = _ooxml_paragraph_text(node)
        if text:
            paragraphs.append(text)
    return "\n".join(paragraphs)


def _pptx_slide_order(
    archive: zipfile.ZipFile, names: set[str], budget: list[int]
) -> list[str] | None:
    presentation = _parse_ooxml_part(archive, "ppt/presentation.xml", budget)
    if presentation is None:
        return None
    slide_ids: list[str] = []
    for node in presentation.iter():
        if _xml_local_name(node.tag) != "sldId":
            continue
        relation_id = next(
            (value for key, value in node.attrib.items() if key.endswith("}id") or key == "r:id"),
            None,
        )
        if not relation_id:
            # A declared slide without a relationship ID makes the order incomplete or
            # ambiguous; reject it instead of omitting it or falling back to filenames.
            return None
        slide_ids.append(relation_id)
    if not slide_ids:
        # No presentation ordering is declared: fall back to numeric slide filenames.
        return sorted(
            (name for name in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)),
            key=lambda name: int(name.rsplit("slide", 1)[1].removesuffix(".xml")),
        )
    rels_root = _parse_ooxml_part(archive, "ppt/_rels/presentation.xml.rels", budget)
    if rels_root is None:
        return None
    targets: dict[str, str] = {}
    for rel in rels_root.iter():
        if _xml_local_name(rel.tag) != "Relationship":
            continue
        rel_id = rel.get("Id")
        target = rel.get("Target")
        if not rel_id or not target:
            continue
        candidate = (
            target.lstrip("/")
            if target.startswith("/")
            else posixpath.normpath(posixpath.join("ppt", target))
        )
        if candidate in names:
            targets[rel_id] = candidate
    ordered: list[str] = []
    for relation_id in slide_ids:
        target = targets.get(relation_id)
        if not target:
            return None
        if target not in ordered:
            ordered.append(target)
    return ordered


def _extract_pptx_text(archive: zipfile.ZipFile, names: set[str], budget: list[int]) -> str | None:
    ordered = _pptx_slide_order(archive, names, budget)
    if ordered is None:
        return None
    slides: list[str] = []
    total = 0
    for slide_name in ordered:
        root = _parse_ooxml_part(archive, slide_name, budget)
        if root is None:
            return None
        if total >= MAX_TEXT_CHARS:
            # Keep validating later referenced slides, but stop retaining their text.
            continue
        lines: list[str] = []
        for node in root.iter():
            if _xml_local_name(node.tag) != "p":
                continue
            line = _ooxml_paragraph_text(node)
            if line:
                lines.append(line)
        if lines:
            slide_text = "\n".join(lines)
            slides.append(slide_text)
            total += len(slide_text) + 1
    return "\n".join(slides)


def _extract_ooxml(content: bytes, kind: str) -> tuple[str, list[DocumentLink]]:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = set(archive.namelist())
            budget = [_OOXML_MAX_TOTAL_BYTES]
            if kind == "docx":
                extracted = _extract_docx_text(archive, budget)
            elif kind == "pptx":
                extracted = _extract_pptx_text(archive, names, budget)
            else:
                extracted = None
    except Exception:  # noqa: BLE001 - malformed OOXML must fall back, never leak raw bytes
        return "", []
    if extracted is None:
        return "", []
    return extracted[:MAX_TEXT_CHARS], []


def extract_document(
    content: bytes, *, content_type: str = "", source_url: str | None = None
) -> tuple[str, list[DocumentLink]]:
    ooxml_kind = _ooxml_kind(content)
    if ooxml_kind is not None:
        return _extract_ooxml(content, ooxml_kind)
    if _is_pdf(content_type, source_url, content):
        return _extract_pdf(content, source_url=source_url)
    return extract_html(content, source_url)


# Scanned minutes carry no text layer. OCR text is only trusted when Tesseract itself is confident:
# a roster built from misread names would act as a correction constraint and suppress the right
# speaker matches, which is worse than no roster.
OCR_MINUTES_MIN_CONFIDENCE = 85.0
# Real minutes carry well over a thousand letters a page. A scan whose only selectable text is a
# running header ("City Council Meeting Minutes" on every page) clears the flat letter floor, so
# sparseness is also judged per page and by how much of the text is the same line repeated.
OCR_MIN_ALPHA_PER_PAGE = 150
_SPARSE_REPEATED_LINE_RATIO = 0.5


# A stored extract has lost its page count, so a five-page scan with one text-bearing page cannot
# be recognised by density. Real minutes run to thousands of letters; anything under this floor is
# re-fetched once, where the fresh extractor sees the page count and decides.
OCR_CACHED_MIN_ALPHA_CHARS = 600


def minutes_text_is_sparse(
    text: str, page_count: int | None = None, *, cached: bool = False
) -> bool:
    """Whether extracted minutes text is a scan's stray text layer rather than the document."""
    alpha = _alpha_chars(text)
    if alpha < (OCR_CACHED_MIN_ALPHA_CHARS if cached else OCR_MIN_ALPHA_CHARS):
        return True
    if page_count and alpha / page_count < OCR_MIN_ALPHA_PER_PAGE:
        return True
    return _repeated_line_ratio(text) > _SPARSE_REPEATED_LINE_RATIO


def states_members_or_votes(text: str) -> bool:
    """Whether a text layer names members present/absent or records an individual vote.

    An aggregate tally ("Vote: Yes: 5; No: 0") names no one, so it does not count.
    """
    if _member_rows(text):
        return True
    return any(
        any(char.isalpha() for char in str(vote.get("member") or "")) for vote in parse_votes(text)
    )


def _member_rows(text: str) -> list[dict]:
    """Roster rows for the body's members: a staff-only roster does not count as one."""
    return [row for row in parse_roster(text) if row.get("section") != "staff"]


def extract_minutes_document(
    content: bytes,
    *,
    content_type: str = "",
    source_url: str | None = None,
    ocr_runner=None,
    ocr_allowed=None,
) -> tuple[str, list[DocumentLink], str]:
    """Extract minutes text, falling back to OCR for a scanned PDF with no text layer.

    Returns ``(text, links, method)``. ``method`` is ``"native"`` or ``"ocr"`` for text,
    ``"none"`` when the document is deliberately empty or OCR was not confident enough, and two
    outcomes that must **not** be cached as empty: ``"retry"`` (Tesseract missing, timed out or
    failed -- a later run may succeed) and ``"deferred"`` (``ocr_allowed`` said the run's budget
    is spent, so the expensive scan was not started).

    OCR is attempted only when a PDF's native text is nearly empty, runs over at most
    ``OCR_MAX_PAGES`` pages, and is discarded as ``"none"`` when its mean confidence is under
    ``OCR_MINUTES_MIN_CONFIDENCE``. Rendering and recognition share one deadline for the whole
    document, sized from the page count (``OCR_FULL_SECONDS_PER_PAGE`` each); it is not enforced
    page by page.
    """
    native, links = extract_document(content, content_type=content_type, source_url=source_url)
    empty_method = "native" if native.strip() else "none"
    if not _is_pdf(content_type, source_url, content):
        return native, links, empty_method
    page_count = _pdf_page_count(content)
    if page_count <= 0 or not minutes_text_is_sparse(native, page_count):
        return native, links, empty_method
    if states_members_or_votes(native):
        # The text layer already states members or votes. It is the document: OCR would only add a
        # second reading to reconcile (and the cost of scanning it), so the sources are never mixed.
        return native, links, empty_method
    if ocr_allowed is not None and not ocr_allowed():
        return native, links, "deferred"
    pages = list(range(1, min(page_count, OCR_MAX_PAGES) + 1))
    runner = ocr_runner or _ocr_pdf_pages
    try:
        text, confidence = runner(
            content,
            pages,
            timeout=max(OCR_FULL_TIMEOUT_SECONDS, OCR_FULL_SECONDS_PER_PAGE * len(pages)),
            preserve_lines=True,
        )
    except (OcrUnavailableError, subprocess.SubprocessError, OSError):
        return native, links, "retry"
    if (
        confidence is None
        or confidence < OCR_MINUTES_MIN_CONFIDENCE
        or _alpha_chars(text) < OCR_MIN_ALPHA_CHARS
    ):
        return native, links, empty_method
    return text, links, "ocr"


def _dedupe_links(links: list[DocumentLink]) -> list[DocumentLink]:
    out: list[DocumentLink] = []
    seen: set[str] = set()
    for link in links:
        if link.url in seen:
            continue
        seen.add(link.url)
        out.append(link)
        if len(out) >= MAX_LINKS:
            break
    return out


def minutes_links(links: list[DocumentLink]) -> list[DocumentLink]:
    return [
        link
        for link in links
        if link.kind == "minutes" or _MINUTES_RE.search(f"{link.label} {link.url}")
    ]


# An optional qualifier may precede the status word ("MEMBERS PRESENT:", "STAFF PRESENT:"). It is
# what separates a council member from the City Attorney on the attendance list, and capturing it
# also *widens* extraction: with the status word previously anchored to the start of the line, the
# cities that helpfully label their sections were exactly the ones whose rosters parsed as empty.
_ATTENDANCE_STATUS_RE = re.compile(
    # An optional leading line number: some minutes PDFs carry printed line numbers ("10 PRESENT:").
    r"^[ \t]*(?:\d{1,3}[ \t]+)?(?P<qualifier>[A-Za-z][A-Za-z /&'-]{0,40}?)?[ \t]*"
    r"(?P<status>present|absent|excused|recused)"
    # "PRESENT IN PERSON:", "PRESENT VIRTUALLY:" -- how the member attended, not who they are.
    r"(?:[ \t]+(?:in[ \t]+person|virtually|remotely|via[ \t]+[A-Za-z]{3,12}))?"
    r"[ \t]*:[ \t]*(?P<names>.*)$",
    re.I | re.M,
)
_ATTENDANCE_SPLIT_RE = re.compile(r",|;|\s{2,}|\s+(?:and|&)\s+")
_ATTENDANCE_SPLIT_CAPTURE_RE = re.compile(r"(,|;|\s{2,}|\s+(?:and|&)\s+)")
_WHITESPACE_RE = re.compile(r"\s+")

# Qualifier vocabulary, matched on any contained word so "Council Members", "Board Members" and
# "City Staff" all resolve. Emitted canonically ("members"/"staff") rather than as raw text, so
# `citypods.speakers.classify_speaker_tier` does not have to re-derive one city's phrasing.
_ROSTER_MEMBER_WORDS = frozenset(
    {
        "member",
        "members",
        "councilmember",
        "councilmembers",
        "council",
        "board",
        "commission",
        "commissioners",
        "trustees",
        "aldermen",
        "supervisors",
        "directors",
    }
)
_ROSTER_STAFF_WORDS = frozenset(
    {
        "staff",
        "administration",
        "personnel",
        "employees",
        # "ALSO PRESENT:" is the conventional heading for the clerk, attorney and manager -- the
        # people present who are *not* on the body. It matched no vocabulary, so it fell through
        # as an unsectioned row, and an unsectioned roster hit tiers as `member`: the City
        # Manager would have been handed the cross-meeting speaker page §C.4.1 withholds.
        "also",
        "additionally",
    }
)
# Attendance lines that record who was in the *room*, not who serves the body. These must not
# enter the roster at all: it seeds the person registry and acts as a correction constraint, so an
# audience member landing there would be enrolled as a probable official and -- because an
# unsectioned roster hit tiers as `member` -- could be offered a cross-meeting speaker page.
# Anchoring the status word to the start of the line used to exclude these by accident; widening
# the pattern to capture section qualifiers means they now have to be excluded on purpose.
_ROSTER_EXCLUDED_WORDS = frozenset(
    {
        "others",
        "other",
        "guests",
        "guest",
        "public",
        "visitors",
        "audience",
        "applicants",
        "applicant",
        "petitioners",
        "speakers",
    }
)


def _roster_section(qualifier: str | None) -> str | None:
    """Map an attendance-line qualifier to a canonical roster section, or None if unclear.

    Silence beats a guess: an unrecognized qualifier leaves the row unsectioned, which
    `classify_speaker_tier` already handles by falling back to spoken-title vocabulary.
    """
    words = _qualifier_words(qualifier)
    if not words:
        return None
    # Staff wins a mixed qualifier ("Staff Members Present"): "members" is generic filler there,
    # while "staff" is the discriminating word. Misfiling a staffer as a member would hand them a
    # cross-meeting speaker page the tier policy deliberately withholds (review/31 §C.4.1).
    if words & _ROSTER_STAFF_WORDS:
        return "staff"
    if words & _ROSTER_MEMBER_WORDS:
        return "members"
    return None


def _qualifier_words(qualifier: str | None) -> set[str]:
    return {word for word in _WHITESPACE_RE.split(_norm_qualifier(qualifier)) if word}


def _norm_qualifier(value: str | None) -> str:
    return re.sub(r"[^a-z\s]", " ", str(value or "").casefold())


# Leading honorifics/offices to strip, longest first so "Mayor Pro Tem" beats "Mayor". Required
# for corroboration to work at all: the roster name has to match the *spoken* name, so a stored
# "Mayor Gerard Hudspeth" would never corroborate a chair cue proposing "Gerard Hudspeth" -- and
# it would fail for exactly the people who speak most.
_ROSTER_NAME_TITLES: tuple[tuple[str, ...], ...] = tuple(
    sorted(
        (
            ("chair", "pro", "tem"),
            ("chair", "pro", "tern"),
            ("members",),
            ("member",),
            ("alternate", "members"),
            ("alternate", "member"),
            ("mayor", "pro", "tem"),
            ("mayor", "pro", "tempore"),
            ("county", "judge"),
            # OCR/scan variant that shows up in real minutes ("Mayor Pro Tern Paul Meltzer").
            ("mayor", "pro", "tern"),
            # The bare office, as scanned minutes print it before a surname ("Pro Tem Gregory").
            ("pro", "tem"),
            ("pro", "tern"),
            ("pro", "tempore"),
            ("deputy", "mayor"),
            ("vice", "mayor"),
            ("vice", "chair"),
            ("council", "member"),
            ("council", "person"),
            ("council", "man"),
            ("council", "woman"),
            ("councilmember",),
            ("councilperson",),
            ("councilman",),
            ("councilwoman",),
            ("councilor",),
            ("councillor",),
            ("commissioner",),
            ("alderman",),
            ("alderwoman",),
            ("alderperson",),
            ("selectman",),
            ("selectwoman",),
            ("selectperson",),
            ("freeholder",),
            ("assemblyman",),
            ("assemblywoman",),
            ("assemblymember",),
            ("trustee",),
            ("supervisor",),
            ("representative",),
            ("senator",),
            ("delegate",),
            ("chairman",),
            ("chairwoman",),
            ("chairperson",),
            ("chair",),
            ("mayor",),
            ("dr",),
            ("mr",),
            ("ms",),
            ("mrs",),
        ),
        key=len,
        reverse=True,
    )
)

# Tokens that prove a captured span is prose or parliamentary boilerplate rather than a name.
# An attendance line is not guaranteed to hold names at all ("Present: a quorum was established",
# "Absent: None"), and what it holds flows straight into the person registry.
_NON_NAME_TOKENS = frozenset(
    {
        "a",
        "an",
        "absent",
        "all",
        "and",
        "at",
        # "Council Member Elect" (#2782): an office-holder not yet seated, named nowhere.
        "elect",
        "established",
        "excused",
        "held",
        "is",
        "meeting",
        "none",
        "no",
        "not",
        "of",
        "present",
        "quorum",
        "recused",
        "the",
        "there",
        "total",
        "vacant",
        "was",
        "were",
        "yes",
    }
)
# Words that make a span an organisation or a role, never a person: "Community Services
# Department", "Citizens Development Center", "Committee Chairman" were all enrolled as members
# from a presider or attendance line (Fort Worth 2009, Arlington 2008-09; #2782).
_ORGANIZATION_WORDS = frozenset(
    {
        "department",
        "division",
        "center",
        "centre",
        "bureau",
        "agency",
        "authority",
        "association",
        "services",
        "committee",
        "commission",
        "chairman",
        "chairwoman",
        "chairperson",
    }
)
# Role and modifier words that can lead a staff title. Stripped from the front of a roster entry
# one word at a time (see `_clean_roster_name`), which covers the open-ended real phrasings --
# "City Manager", "Interim Assistant City Manager", "Deputy Chief of Police" -- without trying to
# enumerate them. Kept separate from `_ROSTER_NAME_TITLES`, which holds whole elected offices.
_STAFF_ROLE_WORDS = frozenset(
    {
        "acting",
        "administrator",
        "analyst",
        "assistant",
        "associate",
        "attorney",
        "chief",
        "city",
        "clerk",
        "communication",
        "controller",
        "coordinator",
        "county",
        "deputy",
        "director",
        "engineer",
        "executive",
        "general",
        "interim",
        "manager",
        "officer",
        "outreach",
        "planner",
        "planning",
        "secretary",
        "senior",
        "specialist",
        "superintendent",
        "town",
        "village",
    }
)
# A span made only of these is an office or suffix left over from splitting a wrapped line
# ("... Mayor Pro Tem Kamp and Council" / "Members ..."), not a person.
_GENERIC_ROSTER_WORDS = frozenset(
    {
        "council",
        "member",
        "members",
        "mayor",
        "pro",
        "tem",
        "tern",
        "chair",
        "vice",
        "board",
        "committee",
        "commission",
        "commissioner",
        "commissioners",
        "jr",
        "sr",
        "ii",
        "iii",
        "iv",
    }
)
# Staff-office and program acronyms that trail a name in scanned attendance lists
# ("Mario Canizares, ACM, Mark Nelson, Todd Estes, CIP"). Matched case-sensitively, as printed in
# capitals: "Cao" and "Pio" are also real surnames and must survive as members.
_STAFF_ACRONYMS = frozenset({"ACM", "DCM", "ICM", "CIP", "CAO", "CFO", "COO", "PIO", "DPW"})
_NAME_PARTICLES = frozenset({"de", "del", "la", "le", "van", "von", "da", "di", "st", "mc", "mac"})
_MAX_ROSTER_NAME_WORDS = 5
_MAX_ROSTER_NAME_CHARS = 60


# "Vice-Chair" and the OCR'd "Vice- Chair" are the same title as "Vice Chair".
_VICE_CHAIR_HYPHEN_RE = re.compile(r"\bvice\s*-\s*chair\b", re.I)
# "Mayor Pro-Tem Wright", "Mayor Pro-Tern Meltzer" (#2782): the hyphen hid the title, so the
# office was kept as part of the name.
_PRO_TEM_HYPHEN_RE = re.compile(r"\bpro\s*-\s*(te(?:m|rn|mpore))\b", re.I)
# Scanned table rules ("Lauren Penn |") and outline markers ("I)") are layout, never part of a
# name.
_NAME_EDGE_JUNK = "|()[]{}"

# Scanned minutes split title words at a stray space ("Council Me mber Johnson", "Counci l
# Member Briggs", "Pro Te m Gregory"). Left alone, the broken title is not recognised as a title,
# so it is enrolled as part of the person's name and matches no spoken name. Only the closed set
# of title words is repaired, and only on these exact splits, so ordinary names are untouched.
_OCR_SPLIT_TITLE_FIXES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.I), replacement)
    for pattern, replacement in (
        (r"\bcou\s?n\s?c\s?i\s?l\b", "Council"),
        (r"\bme\s?m\s?b\s?e\s?r(s?)\b", r"Member\1"),
        (r"\bpro\s+t\s*e\s*(m|rn)\b", r"Pro Te\1"),
    )
)


# Titles scans are known to break mid-word. Fragment matching is limited to these so that an
# ordinary two-word name can never be read as a title ("Al Derman" is not "Alderman").
_FRAGMENTABLE_TITLES = frozenset(
    {
        "mayor",
        "protem",
        "protern",
        "mayorprotem",
        "mayorprotern",
        "chairprotem",
        "chairprotern",
        "vicemayor",
        "deputymayor",
        "vicechair",
        "councilmember",
        "councilperson",
        "councilman",
        "councilwoman",
    }
)


def _fragmented_title_length(lowered: tuple[str, ...], title: tuple[str, ...]) -> int:
    """Words a title occupies when a scan broke it mid-word ("Ma yor Pro Tem", "Pr o Tem").

    Compared with every space and hyphen removed. Only the reviewed titles in
    `_FRAGMENTABLE_TITLES`, and never a short one: joining two ordinary words must not be able to
    spell a title.
    """
    target = "".join(title)
    if len(target) < 5 or target not in _FRAGMENTABLE_TITLES:
        return 0
    joined = ""
    for count, word in enumerate(lowered, start=1):
        joined += word.replace("-", "")
        if joined == target:
            return count
        if not target.startswith(joined):
            return 0
    return 0


def _repair_ocr_split_titles(value: str) -> str:
    for pattern, replacement in _OCR_SPLIT_TITLE_FIXES:
        value = pattern.sub(replacement, value)
    return value


# A note in parentheses after a name ("Alice Smith (via phone)", "Erin Carney (previously Erin
# Carter/ex-officio)") describes the attendance, not the person. Kept in the name it would never
# equal the registry's bare display name, so the member would match nothing. An unclosed one
# (a scan that lost the bracket) runs to the end of the span.
_PAREN_NOTE_RE = re.compile(r"\([^()]{0,80}(?:\)|$)")
_CLOSED_PAREN_NOTE_RE = re.compile(r"[ \t]*\([^()]{0,80}\)")


def _normalize_roster_text(names_text: str) -> str:
    """Prepare a whole attendance span before it is split into entries.

    A closed parenthetical can hold a comma ("Alice Smith (remote, via Zoom)") that the entry
    split would cut in two, leaving the tail as a member. The note and the space before it are
    deleted, not blanked, so "Robert (Bob) Smith" closes up instead of reading as a column gap.
    Scan-split titles are repaired here too,
    so a broken plural ("Council Me mbers") reaches the plural-title removal as "Council Members".
    """
    return _repair_ocr_split_titles(_CLOSED_PAREN_NOTE_RE.sub("", names_text))


def _clean_roster_name(raw: str) -> str | None:
    """Return a bare person name, or ``None`` when the span is not name-shaped.

    Silence beats a guess here by a wide margin. A roster name is not merely displayed: it
    enrols a person in the body registry, is carried forward as standing membership, tiers as a
    **member** (the tier that earns a speaker page), and — through `roster_person_ids` — acts as a
    *correction constraint* that removes voice matches outside it. A single junk entry therefore
    suppresses correct naming for the whole meeting, which is strictly worse than extracting
    nothing: an empty roster already means "make no correction".
    """
    name = _VICE_CHAIR_HYPHEN_RE.sub(
        "Vice Chair",
        _repair_ocr_split_titles(_WHITESPACE_RE.sub(" ", _PAREN_NOTE_RE.sub(" ", raw))),
    )
    name = _PRO_TEM_HYPHEN_RE.sub(r"Pro \1", name)
    # Layout characters only: a printed digit ("Michael 10", "Precinct 1") must still reach the
    # digit check after title and district-prefix stripping, which rejects any digit left in a name.
    name = " ".join(
        word for word in (token.strip(_NAME_EDGE_JUNK) for token in name.split()) if word
    ).strip(" .,:;")
    if not name or len(name) > _MAX_ROSTER_NAME_CHARS:
        return None
    words = name.split(" ")
    office_stripped = False
    while words:
        lowered = tuple(word.casefold().strip(".") for word in words)
        for title in _ROSTER_NAME_TITLES:
            if lowered[: len(title)] == title:
                words = words[len(title) :]
                office_stripped = True
                break
            consumed = _fragmented_title_length(lowered, title)
            if consumed:
                words = words[consumed:]
                office_stripped = True
                break
        else:
            # Travis County prints "Commissioner Precinct 1 Jeffrey Travillion": strip the
            # district prefix after the office so the precinct number is not read as a name.
            prefix_value = words[1].strip(".,") if len(words) > 1 else ""
            if (
                len(words) > 2
                and lowered[0] in _DISTRICT_PREFIX_WORDS
                and _DISTRICT_NUMBER_RE.match(prefix_value)
                and (office_stripped or not (len(prefix_value) == 1 and prefix_value.isalpha()))
            ):
                words = words[2:]
                continue
            # Staff titles are open-ended phrases ("City Manager", "Interim Assistant Planning
            # Director"), so they are stripped word-by-word from the front rather than enumerated.
            # Leading-only, so a surname that happens to be a role word ("Mark Manager") survives.
            # Without this an "ALSO PRESENT:" line enrols the *title* as part of the person's
            # name, which then matches no spoken name and corroborates nothing.
            if len(words) > 1 and lowered[0] in _STAFF_ROLE_WORDS:
                words = words[1:]
                continue
            break
    if not 0 < len(words) <= _MAX_ROSTER_NAME_WORDS or any(
        char.isdigit() for char in " ".join(words)
    ):
        return None
    # A slash between office words joins two offices ("Engineering Director/City Engineer"), which
    # is never a person. A slash elsewhere ("Erin Carter/ex-officio") is left to the rest of the
    # checks: dropping it would silently lose a real member.
    if any(
        part.casefold().strip(".,()") in _STAFF_ROLE_WORDS
        for word in words
        if "/" in word
        for part in word.split("/")
    ):
        return None
    # An initial ("A. Piel") is not the article "a" (#2782).
    if any(
        word.casefold().strip(".") in _NON_NAME_TOKENS
        for word in words
        if not _INITIAL_RE.match(word) or not word.endswith(".")
    ):
        return None
    # An office listed with no name at all ("ALSO PRESENT: City Manager, City Attorney").
    # Leading-only stripping always spares the last word, so this would otherwise enrol people
    # called "Manager" and "Attorney" -- who then narrow `roster_person_ids` and remove correct
    # voice matches for the whole meeting. "Mark Manager" survives: "mark" is not a role word.
    if all(word.casefold().strip(".") in _STAFF_ROLE_WORDS for word in words):
        return None
    # A trailing staff title such as "Airport Director" or "Assistant Fire Chief" is not a
    # person: reject a span built only from office, department and role words.
    if _is_staff_title_phrase(" ".join(words)):
        return None
    cleaned = " ".join(words).strip(" .,:;")
    if len(cleaned) < 2 or not any(char.isalpha() for char in cleaned):
        return None
    if any(word.casefold().strip(".,") in _ORGANIZATION_WORDS for word in words):
        return None
    if all(
        word.casefold().strip(".,") in _GENERIC_ROSTER_WORDS or word.strip(".,") in _STAFF_ACRONYMS
        for word in words
    ):
        return None
    return cleaned


# "PRESENT: Chair A, Commissioners: B, C" -- a sub-label inside one line, not part of a name.
_INLINE_LABEL_RE = re.compile(
    r"\b(?:commissioners?|(?:board|council|committee|commission)\s+members?|members?)\s*:\s*",
    re.I,
)
_ROSTER_BLOCK_STOP_RE = re.compile(
    r"^[ \t]*(?:\d{1,3}[ \t]*[.)]?[ \t]+)?(?:[A-Za-z /&'-]{0,40}?)"
    r"(?:present|absent|excused|recused)\b[^\n]*:[ \t]*|^[ \t]*\d{1,3}[.)][ \t]|[^\n]*:[ \t]*$",
    re.I,
)
_MAX_ROSTER_CONTINUATION_LINES = 30
_HEADING_LOOKBACK_CHARS = 400
_HEADING_LOOKAHEAD_CHARS = 4000
# Section headings that follow an attendance block. A line that carries one ends the block, so
# "PUBLIC COMMENT" is never filed as a person.
_SECTION_HEADING_RE = re.compile(
    r"\b(?:public\s+comments?|citizens?\s+comments?|call\s+to\s+order|pledge|invocation|"
    r"agenda|minutes|approval|consent|regular\s+meeting|work\s+session|adjourn\w*|"
    r"announcements?|presentations?|new\s+business|old\s+business|executive\s+session|"
    r"roll\s+call|reports?|discussion|items?\s+for|recess|motions?|carried|seconded|ayes?|nays?)\b",
    re.I,
)


def _follows_heading(text: str, start: int) -> bool:
    """Whether the line above this one is itself an attendance heading with no names.

    "PRESENT IN PERSON:" / "PRESENT VIRTUALLY:" / "ABSENT:" followed by one line of names per
    heading is a flattened table: the names under the last heading belong to the first, not to it.
    """
    previous = text[max(0, start - _HEADING_LOOKBACK_CHARS) : start].rstrip().rsplit("\n", 1)[-1]
    heading = _ATTENDANCE_STATUS_RE.match(previous.strip())
    return bool(heading and not heading.group("names").strip())


_WRAP_STOP_WORDS = frozenset({"also", "staff", "city", "others", "guests", "excused", "none"})
# A staff or guest label ("Staff: Jane Doe", "Also present: ...") ends a member list even when
# names follow it on the same line.
_NON_MEMBER_LABEL_LINE_RE = re.compile(
    r"^(?:also\s+present|(?:city\s+)?staff|guests?|visitors?|others?|public|audience)\b[^\n:]{0,30}:",
    re.I,
)
_NUMBERED_ITEM_RE = re.compile(r"^\d{1,3}[.)]\s")
_NO_ATTENDANCE_RE = re.compile(r"^(?:none|n/a|no\s+one|nobody|vacant)\.?$", re.I)


_SURNAME_LIST_START_RE = re.compile(r"^[A-Z][A-Za-z'\u2019-]+(?:,|\s+and\b)")
_SHORT_NAME_TAIL_RE = re.compile(
    r"^(?:[A-Z][A-Za-z'\u2019.-]+)(?:\s+[A-Z][A-Za-z'\u2019.-]+)?[,.]?$"
)
_LIST_OPEN_END_RE = re.compile(r"(?:[,;&]|\band)\s*$", re.I)


def _continues_a_wrapped_list(previous: str, line: str) -> bool:
    """Whether ``line`` carries on a name list that ``previous`` left unfinished.

    Only two shapes qualify: the previous line ends mid-list (a comma, "and", "&"), or this line
    opens like the tail of a list (a surname then a comma, or a lone short name). Anything else
    -- a section heading ("WORK SESSION"), prose, a numbered item, "Also present ..." -- is the
    next part of the minutes, and appending it would turn it into names.
    """
    if len(line) > 120 or line.split(" ", 1)[0].casefold() in _WRAP_STOP_WORDS:
        return False
    if _LIST_OPEN_END_RE.search(previous):
        return bool(line[:1].isupper())
    if line.isupper():
        return False
    return _wraps_onto(previous, line)


_INITIAL_RE = re.compile(r"^[A-Z]\.?$")


def _last_entry_is_incomplete(previous: str) -> bool:
    """Whether the last entry of ``previous`` is a title and at most one name word.

    "Council Members Keely" and "Council Member Robert J." are unfinished (a surname follows on the
    next line); "Bob Jones" is a complete name.
    """
    # A label or sentence boundary also ends an entry: "Chair Roy Anderson. Commissioners: Linnie"
    # leaves "Linnie" unfinished, not a six-word name (#2782).
    last = re.split(r",|;|&|\band\b|:|(?<=[a-z]{2}\.)\s", previous)[-1]
    words = [
        w
        for w in last.split()
        if w.casefold().strip(".") not in _GENERIC_ROSTER_WORDS and not _INITIAL_RE.match(w)
    ]
    return len(words) <= 1


def _wraps_onto(previous: str, line: str) -> bool:
    """Evidence that ``line`` finishes an entry ``previous`` started, rather than starting its own.

    A surname then a comma ("Briggs, Jesse Davis"), or a lone short name straight after a title
    word ("Council Members Deb" / "Armintor"). A bare title-case line after a complete name
    ("Alice Smith" / "Public Comment") is the next part of the minutes, not the rest of a name.
    """
    if _SURNAME_LIST_START_RE.match(line):
        # Only if the previous entry is visibly unfinished ("Council Members Keely" / "Briggs,"):
        # after a complete name ("Bob Jones") a line like "Budget, Finance and Policy" is a heading.
        return _last_entry_is_incomplete(previous)
    words = previous.replace(",", " ").split()
    if (
        _LONE_SURNAME_RE.match(line)
        and line.casefold() not in _WRAP_HEADING_WORDS
        and _last_entry_is_incomplete(previous)
        and _has_full_name_entry(previous)
    ):
        # "..., Jeff King, and Clay" / "Thurmond": a full-name list that wraps between a first and
        # last name. Only after full names, so a list of bare surnames ("Cluck, Wolff") does not
        # swallow the next heading.
        return True
    return bool(
        _SHORT_NAME_TAIL_RE.match(line)
        and len(words) >= 2
        and words[-2].casefold().strip(".") in _GENERIC_ROSTER_WORDS
    )


_LONE_SURNAME_RE = re.compile(r"^[A-Z][a-z'\u2019-]{2,19}$")
_WRAP_HEADING_WORDS = frozenset(
    {"minutes", "agenda", "call", "pledge", "invocation", "roll", "regular", "special", "consent"}
)


def _has_full_name_entry(previous: str) -> bool:
    """Whether an entry before the last one is a first-and-last name (not a bare surname)."""
    entries = re.split(r",|;|&|\band\b|:|(?<=[a-z]{2}\.)\s", previous)[:-1]
    return any(
        len(
            [
                word
                for word in entry.split()
                if not _INITIAL_RE.match(word)
                and word.casefold().strip(".") not in _GENERIC_ROSTER_WORDS
            ]
        )
        >= 2
        for entry in entries
    )


_PRINTED_LINE_NUMBER_RE = re.compile(r"^\d{1,3}\s+(?=\S)")
_ABBREVIATED_END_RE = re.compile(r"(?:\b[A-Z]|\bJr|\bSr|\bDr|\bMr|\bMs|\bMrs)\.$")


def _continues_wrapped_title(previous: str, line: str) -> bool:
    before = [word.casefold().strip(".,;:") for word in previous.split()]
    after = [word.casefold().strip(".,;:") for word in line.split()]
    if not before or not after:
        return False
    return before[-1] in _STAFF_DEPARTMENT_WORDS and (
        after[0] in _STAFF_ROLE_WORDS or after[0] in _STAFF_ROLE_NOUNS
    )


def _titled_entry_line(line: str) -> bool:
    """A full member entry like "Commissioner Precinct 1 Jeffrey Travillion", not a heading."""
    if not line or ":" in line or _SECTION_HEADING_RE.search(line):
        return False
    stripped = _DISTRICT_SUFFIX_RE.sub("", line.strip()).strip()
    if not _starts_with_member_title(stripped):
        return False
    name = _clean_roster_name(stripped)
    return bool(name and _looks_like_cover_name(name))


def _ends_a_sentence(line: str) -> bool:
    """A closing period, but not the one on a suffix or initial ("Alice Smith Jr.", "Robert J.")."""
    return line.endswith(".") and not _ABBREVIATED_END_RE.search(line)


def _names_after_heading(
    text: str, end: int, *, wrapped: bool = False, previous: str = ""
) -> tuple[str, int] | None:
    """Names a heading like ``PRESENT:`` leaves for the lines below it.

    Returns ``(names, end_offset)`` -- the names and where the last line used ends in ``text``, so
    the row's evidence can show them -- or None when the list is cut off and must be rejected.

    Only a single heading followed by its own names qualifies. Minutes that print every heading
    first ("PRESENT:", "ABSENT:", then one line of names per heading) put the names in an order
    that cannot be matched to headings by position alone, so a second heading right below this
    one yields nothing: silence beats a guess.
    """
    names: list[str] = []
    ends: list[int] = []
    stopped_at_numbered = False
    joined = ""
    lookahead = text[end : end + _HEADING_LOOKAHEAD_CHARS]
    lines = lookahead.split("\n")
    clipped = end + _HEADING_LOOKAHEAD_CHARS < len(text)
    if clipped:
        lines = lines[:-1]  # the last line was cut mid-way and could be a half-read name
    ended = False
    consumed_end = end
    cursor = end + len(lines[0]) + 1
    for line in lines[1 : 1 + _MAX_ROSTER_CONTINUATION_LINES + 2]:
        line_end = cursor + len(line)
        cursor = line_end + 1
        # Minutes with printed line numbers number every line ("11 Alice Smith").
        stripped = _PRINTED_LINE_NUMBER_RE.sub("", line.strip())
        if not stripped:
            ended = True
            break
        if (
            _ROSTER_BLOCK_STOP_RE.match(line.strip())
            or _SECTION_HEADING_RE.search(stripped)
            or _NO_ATTENDANCE_RE.match(stripped)
            or _NON_MEMBER_LABEL_LINE_RE.match(stripped)
        ):
            ended = True  # "None" says nobody is listed, so the next line is not a name
            stopped_at_numbered = bool(_NUMBERED_ITEM_RE.match(line.strip()))
            break
        before = names[-1] if names else previous
        # A change from mixed case to ALL CAPS is a new section, not another member -- unless the
        # previous line ends with a comma or "and", which says the list visibly goes on.
        if (
            stripped.isupper()
            and len(stripped.split()) >= 3  # "BOB JONES" is a name; "NEW SECTION HEADING" is not
            and any(any(c.islower() for c in earlier) for earlier in names)
            and not _LIST_OPEN_END_RE.search(before)
        ):
            ended = True
            break
        wraps_title = _continues_wrapped_title(before, stripped)
        if wrapped and not (
            _continues_a_wrapped_list(before, stripped)
            or _titled_entry_line(stripped)
            or wraps_title
        ):
            ended = True
            break
        if len(names) >= _MAX_ROSTER_CONTINUATION_LINES:
            # More names follow than the bound allows: publishing the first few as the whole
            # roster would exclude the rest from speaker correction. None tells the caller to
            # reject the whole heading, which is not the same as "no continuation".
            return None
        if not names and previous and _titled_entry_line(stripped):
            joined = ", "  # a complete titled entry follows the inline names as its own entry
        if names:
            # Lines are separate entries unless one visibly wraps onto the next: joining
            # "ALICE SMITH" and "BOB JONES" with a space would make one four-word name.
            joiner = (
                " "
                if _LIST_OPEN_END_RE.search(before) or _wraps_onto(before, stripped) or wraps_title
                else ", "
            )
            joined += joiner
        joined += stripped
        names.append(stripped)
        ends.append(line_end)
        consumed_end = line_end
        if _ends_a_sentence(stripped):
            ended = True
            break
    else:
        # Ran out of lines without reaching an end. If the text was clipped, the list may go on.
        if clipped and not ended:
            return None
    if stopped_at_numbered and len(names) > 1 and names[-1].isupper():
        # An ALL CAPS line straight before a numbered item is that item's heading ("FINANCIAL
        # UPDATE" / "1. Discussion"), not one more member; the list ended a line earlier.
        joined = joined[: -len(names[-1])].rstrip(", ")
        consumed_end = ends[-2]
    return joined, consumed_end


_PLURAL_ROSTER_TITLE_RE = re.compile(
    r"\b(?:council\s*members?|commissioners?|(?:committee|board|commission)\s+members?|"
    r"trustees|directors|aldermen)\b",
    re.I,
)
_DASH_ROLE_SUFFIX_RE = re.compile(
    r"\s*[\u2013\u2014-]\s*(?:(?:vice|co)[- ]?)?(?:chair(?:man|woman|person)?|secretary|treasurer)"
    r"\s*$",
    re.I,
)
# A colon is not a boundary: "Staff: A and B were in attendance" must keep its label. A period
# after an initial or title abbreviation ("Robert J. Van Dyke", "Mr. Metayer") is not one either.
_NOT_AFTER_ABBREVIATION = (
    r"(?<!\b[A-Z]\.)(?<!\bJr\.)(?<!\bSr\.)(?<!\bDr\.)(?<!\bMr\.)(?<!\bMs\.)(?<!\bMrs\.)(?<!\bSt\.)"
)
_SENTENCE_START_RE = re.compile(rf"(?:^|{_NOT_AFTER_ABBREVIATION}(?<=\.)\s+(?=[A-Z]))")
# A structured attendance line can separate its members with sentences instead of commas ("PRESENT:
# Chair Roy Anderson. Vice-Chair Mary Anderson. Commissioners: ..."), which read as one over-long
# entry and lost both names (#2782). An initial or title abbreviation does not end one.
_ATTENDANCE_ENTRY_SPLIT_RE = re.compile(
    rf"(,|;|\s{{2,}}|\s+(?:and|&)\s+|{_NOT_AFTER_ABBREVIATION}(?<=\.)\s+(?=[A-Z]))"
)
# Prose is read from short cues ("... were in attendance"), looking back a bounded distance for the
# sentence they end. Scanning every position with a lazy sentence-spanning pattern was two orders
# of magnitude slower on a real document and ran for every episode.
_PROSE_LOOKBACK_CHARS = 500
_PRESIDER_LOOKBACK_CHARS = 120
_QUALIFIER_LOOKBACK_CHARS = 41
_PROSE_LOOKAHEAD_CHARS = 500
# "were present to give public comment" names visitors, not members: a purpose clause disqualifies.
_PRIOR_MEETING = r"(?:from|at|for|during|in)\s+(?:the\s+)?(?:previous|last|prior|earlier)\b"
_PROSE_PRESENT_CUE_RE = re.compile(
    r"\s+(?:was|were)\s+(?:in\s+attendance|present)\b"
    rf"(?!\s+(?:to|for|during|at\s+the\s+(?:podium|microphone)|{_PRIOR_MEETING}))",
    re.I,
)
# Words that show a sentence is about members of the body rather than whoever happened to be there.
_MEMBER_EVIDENCE_WORDS = _ROSTER_MEMBER_WORDS | frozenset(
    {"mayor", "chair", "vice", "commissioner", "tem", "councilmember", "councilmembers"}
)
_QUORUM_TAIL_RE = re.compile(r"\bquorum\s*$", re.I)
# "Ms. Jane Doe, 1440 Sierra Springs Drive, completed a citizen presentation card and was recognized
# by Mayor Price but was not present": a member of the public (and the mayor's name in the sentence
# is "member evidence"), not an absent member. Fort Worth's minutes carry one per speaker card.
_PUBLIC_PARTICIPANT_RE = re.compile(
    r"\b(?:citizen\s+presentation|presentation\s+card|speaker\s+card|comment\s+card|appeared\s+before)\b"
    r"|\b\d{2,5}\s+[A-Z][a-z]+\s+(?:[A-Z][a-z]+\s+)?(?:Dr|Drive|St|Street|Ave|Avenue|Rd|Road|Ln|Lane|Blvd|Way|Ct|Court)\b",
)
_PROSE_ABSENT_CUE_RE = re.compile(
    r"\s+(?:was|were)\s+(?P<phrase>absent|not\s+present|not\s+in\s+attendance|excused)\b"
    rf"(?!\s+{_PRIOR_MEETING})",
    re.I,
)
# A member who arrives after the roll call is still present: "Councilmember Ed Foe joined the
# meeting at 7:09pm." The sentence names a member by office and a meeting/session noun, so the
# same conservative sentence and name checks apply as for "were in attendance".
_MEETING_SESSION_WORDS = (
    r"(?:meeting|work\s*session|worksession|session|hearing|call|discussion|proceedings)"
)
_JOIN_EVENT_PATTERN = (
    rf"(?:(?:joined|entered)\s+(?:the\s+)?{_MEETING_SESSION_WORDS}\b"
    rf"|arrived\s+(?:(?:at|for)\s+(?:the\s+)?{_MEETING_SESSION_WORDS}\b"
    r"|at\s+\d{1,2}(?::\d{2})?(?!\d)))"
)
_PROSE_JOIN_CUE_RE = re.compile(
    rf"\s+{_JOIN_EVENT_PATTERN}(?!\s+{_PRIOR_MEETING})",
    re.I,
)
_LATE_JOIN_EVIDENCE_RE = re.compile(_JOIN_EVENT_PATTERN, re.I)
# "Mayor Jane Doe called the regular meeting to order": the presiding member is present and, being
# the one who speaks most, the person a roster most needs to hold.
_PRESIDER_CUE_RE = re.compile(
    r"\s+called\s+(?:the\s+)?(?:[A-Za-z]+\s+){0,3}?(?:meeting|work\s*session|session)\s+to\s+"
    r"order\b",
    re.I,
)
_PRESIDER_OFFICE_RE = re.compile(
    r"\b(?:mayor\s+pro\s+tem|vice[- ]\s*chair|chair(?:man|woman|person)?|mayor|commissioner)\b",
    re.I,
)
_PRESIDER_TITLE_WORDS = frozenset(
    {"mayor", "chair", "chairman", "chairwoman", "chairperson", "vice", "commissioner"}
)
_ENCLOSING_NON_MEMBER_LABEL_RE = re.compile(
    r"\b(?:guests?|visitors?|audience|public|others?|staff|applicants?|speakers?)\s*:\s*$", re.I
)
_QUALIFIED_CUE_RE = re.compile(r"\s+in\s+attendance(?:\s+include)?\s*:?\s+", re.I)
_TRAILING_WORDS_RE = re.compile(r"[A-Za-z ]{3,41}$")
_FROM_FIRST_CAPITAL_RE = re.compile(r"[A-Z][A-Za-z ]*$")
_ABBREVIATION_PERIOD_RE = re.compile(r"(?:\b[A-Z]|\bJr|\bSr|\bDr|\bMr|\bMs|\bMrs)\.$")


def _sentence_text_after(text: str) -> str:
    """``text`` up to the first period that ends a sentence (not one after an initial or title)."""
    for match in re.finditer(r"\.", text):
        if not _ABBREVIATION_PERIOD_RE.search(text[: match.end()]):
            return text[: match.start()]
    return text


# A run-on label ("... Lisa Ely Commissioners absent: ...") ends a name list without punctuation.
_RUN_ON_LABEL_RE = re.compile(
    r"\s+(?:commissioners?|members?|staff|city|absent|also|guests?)\b.*$", re.I | re.S
)


def _looks_like_prose_name(name: str) -> bool:
    """Prose is full of capitalised-or-not words, so a prose name must look like a name.

    Every word is capitalised (or a name particle) and at least two words long: the prose lists
    this reads give full names, and a lone lowercase or single word is far more likely to be a
    fragment ("seperately", "com Wednesday") than a person.
    """
    words = name.split()
    if len(words) < 2 or any(char in name for char in "()$@/"):
        return False
    last = words[-1].casefold().strip(".")
    if last in _STAFF_ROLE_WORDS | {"president", "vice"} and (
        len(words) > 2 or words[-2].casefold().strip(".") in _STAFF_ROLE_WORDS
    ):
        return False  # "PCDC Executive Director": an office, not a person ("Mark Manager" is)
    return all(w[0].isupper() or w.casefold().strip(".") in _NAME_PARTICLES for w in words)


_STAFF_ROLE_NOUNS = frozenset(
    {
        "administrator",
        "analyst",
        "attorney",
        "chief",
        "clerk",
        "controller",
        "coordinator",
        "director",
        "engineer",
        "manager",
        "officer",
        "planner",
        "secretary",
        "specialist",
        "superintendent",
    }
)


_STAFF_DEPARTMENT_WORDS = frozenset(
    {
        "airport", "animal", "budget", "building", "code", "communication", "communications",
        "community", "compliance", "court", "development", "economic", "emergency",
        "engineering", "finance",
        "fire", "human", "information", "legal", "library", "management", "municipal",
        "outreach", "parks", "planning", "police", "public", "recreation", "resources",
        "services", "shelter", "technology", "transportation", "utilities", "water",
        "works",
    }
)  # fmt: skip


def _is_staff_title_phrase(part: str) -> bool:
    """Whether a span after a comma is a job title ("Parks Director", "PCDC Executive Director").

    Needs a role noun and nothing but role words, department words or an acronym around it. A
    full name that happens to end in a role word ("Mark Manager") is not one: "Mark" is neither.
    """
    original = part.split()
    words = [w.casefold().strip(".") for w in original]
    if not words or not (_STAFF_ROLE_NOUNS & set(words)):
        return False
    # An upper-case token only counts as an acronym ("PCDC") beside mixed-case words. In an
    # all-caps line every word is upper case, so "MARK" would pass as one.
    acronyms_count = any(not o.isupper() for o in original)
    return all(
        w in _STAFF_ROLE_WORDS
        or w in _STAFF_DEPARTMENT_WORDS
        or (acronyms_count and o.isupper() and len(o) >= 2)
        for w, o in zip(words, original, strict=True)
    )


def _has_leading_staff_title(
    words: list[str], exempt: set[str] | frozenset[str] = frozenset()
) -> bool:
    """Whether an entry opens with a staff title ("City Attorney Bob Roe", "Parks Director X").

    Cleaning strips leading titles to reach the name, so a staffer would otherwise come out as a
    plain member. Only a title containing a role noun counts: "City Councilmember Wayne Cooper"
    and "County Commissioner Jane Doe" lead with "city"/"county" but name members, and a surname
    such as "Mark Manager" does not open with a title at all.
    """
    consumed: list[str] = []
    for word in words:
        if word not in _STAFF_ROLE_WORDS and word not in _STAFF_DEPARTMENT_WORDS:
            break
        consumed.append(word)
    if consumed == ["secretary"]:
        return (
            False  # a board's own "Secretary Thomas Plock" is a member; "City Secretary" is staff
        )
    nouns = (_STAFF_ROLE_NOUNS & set(consumed)) - set(exempt)
    return bool(consumed) and len(consumed) < len(words) and bool(nouns)


def _prose_roster_rows(names_text: str, status: str, section: str | None, evidence: str) -> list:
    """Rows for a prose list like "Mayor Pro Tem A and Councilmembers B, C and D".

    A person followed by a pure staff title ("Charles Zech, City Attorney") is a staffer who
    shares the sentence with the members, so both are dropped rather than filed as a member.
    """
    # Prose is already single-spaced, so the gap left by a removed title must be closed or it would
    # read as a column break and split "City Councilmembers Wayne Cooper" into "City" and a name.
    names_text = _WHITESPACE_RE.sub(
        " ", _PLURAL_ROSTER_TITLE_RE.sub(" ", _normalize_roster_text(names_text))
    )
    pieces = _ATTENDANCE_SPLIT_CAPTURE_RE.split(names_text)
    kept: list[str | None] = []
    for index in range(0, len(pieces), 2):
        part = _DASH_ROLE_SUFFIX_RE.sub("", pieces[index])
        after_comma = index > 0 and pieces[index - 1].strip() in {",", ";"}
        words = [w.casefold().strip(".") for w in _WHITESPACE_RE.sub(" ", part).split() if w]
        # A title that follows a name after a comma ("Charles Zech, City Attorney", "A, PCDC
        # Executive Director") belongs to that name's owner, who is staff, not a member. Joined
        # with "and" the same words can be a surname ("Mark Manager"), so only a comma counts.
        if _has_leading_staff_title(words):
            kept.append(
                None
            )  # "City Attorney Bob Roe": cleaning would strip the title, not the role
            continue
        is_title = bool(words) and (
            all(w in _STAFF_ROLE_WORDS for w in words)
            or (after_comma and _is_staff_title_phrase(part))
        )
        if is_title:
            if kept:
                kept[-1] = None  # the name just before a staff title is that staffer
            continue
        kept.append(_clean_roster_name(part))
    rows = []
    for name in kept:
        if not name or not _looks_like_prose_name(name):
            continue
        row = {"name": name, "status": status, "evidence": evidence[:500]}
        if section:
            row["section"] = section
        rows.append(row)
    return rows


# A call-to-order heading or convening statement, not any "to order" ("a motion to order supplies").
_CALL_TO_ORDER_RE = re.compile(
    r"\bcall(?:ed)?\s+(?:(?:the\s+)?(?:[A-Za-z]+\s+){0,3})?to\s+order\b", re.I
)
_PROSE_WINDOW_BEFORE = 400
_PROSE_WINDOW_AFTER = 2500


def _opening_window(flat: str) -> str:
    """The stretch of minutes where the body's own attendance is recorded.

    "... were in attendance" also introduces presenters, applicants and guests deep in the item
    discussion, and those are not members. Attendance is recorded around the call to order, so
    only that window is read; without a call to order the document's opening is used.
    """
    match = _CALL_TO_ORDER_RE.search(flat)
    if match is None:
        return flat[:_PROSE_WINDOW_AFTER]
    start = max(0, match.start() - _PROSE_WINDOW_BEFORE)
    return flat[start : match.end() + _PROSE_WINDOW_AFTER]


_EXPLICIT_NON_MEMBER_WORDS = frozenset(
    {
        "guests",
        "guest",
        "visitors",
        "audience",
        "staff",
        "employees",
        "applicants",
        "petitioners",
        "speakers",
        "others",
    }
)


def _non_member_lead(sentence: str) -> bool:
    """Whether a sentence is led by a staff or guest label ("Staff:", "Guests Jane Doe ...").

    The label is read before it is stripped, with or without a colon, so a staff or guest list is
    never admitted as members; "Commission Members:" and "Commissioners Jane Doe" still are.
    """
    lead = sentence.split(":")[0] if ":" in sentence else " ".join(sentence.split(" ")[:3])
    if _qualifier_words(lead) & (_ROSTER_STAFF_WORDS | _ROSTER_EXCLUDED_WORDS | {"staff"}):
        return True
    # A page header can precede the label ("City Council Minutes Invited guests Jane Doe ..."), so
    # an explicit guest/staff word anywhere in the sentence marks it, whatever its first words say.
    return bool(_qualifier_words(sentence) & _EXPLICIT_NON_MEMBER_WORDS)


def _member_sentence(span: str, *, require_member_evidence: bool = False) -> str | None:
    """The member list a matched span ends in, or None when it is a staff/guest list.

    Trims to the span's own sentence, refuses a staff or guest label, then drops a harmless
    "Commission Members:" label so only the names remain.
    """
    sentence = _SENTENCE_START_RE.split(span)[-1].strip()
    if _non_member_lead(sentence):
        return None
    if require_member_evidence and not _qualifier_words(sentence) & _MEMBER_EVIDENCE_WORDS:
        return None  # presence alone is not membership; the label counts as evidence
    if ":" in sentence:
        sentence = sentence.rsplit(":", 1)[1].strip()
    if _qualifier_words(sentence) & {"staff", "employees", "attending"}:
        return None
    return sentence


def _roster_key(name: str) -> str:
    """Dedupe key that keeps diacritics: "Jose" and "José" are different people on a roster."""
    return " ".join(name.casefold().split())


def _parse_prose_attendance(text: str) -> list[dict]:
    """Members named in attendance sentences ("... were in attendance", "... in attendance: A, B").

    Staff lists are skipped: their "Name, Title; Name, Title" shape cannot be told from a list of
    members without a title vocabulary, and a staffer filed as a member would be handed the
    cross-meeting speaker page the tier policy withholds (review/31 section C.4.1).
    """
    flat = _opening_window(_WHITESPACE_RE.sub(" ", text))
    rows: list[dict] = []
    for cue_re in (_PROSE_PRESENT_CUE_RE, _PROSE_JOIN_CUE_RE, _PROSE_ABSENT_CUE_RE):
        for match in cue_re.finditer(flat):
            status = "present"
            if cue_re is _PROSE_ABSENT_CUE_RE:
                status = "excused" if match.group("phrase").casefold() == "excused" else "absent"
            span = flat[max(0, match.start() - _PROSE_LOOKBACK_CHARS) : match.start()]
            sentence = _member_sentence(span, require_member_evidence=True)
            if sentence is None or len(sentence) < 3:
                continue
            if _QUORUM_TAIL_RE.search(sentence):
                continue  # "A quorum was not present." names nobody (#2782)
            if _PUBLIC_PARTICIPANT_RE.search(sentence):
                continue  # a speaker card or an address: a resident, not a member (#2782)
            evidence = f"{sentence} {match.group(0).strip()}"
            rows += _prose_roster_rows(sentence, status, None, evidence)
    presider = _PRESIDER_CUE_RE.search(flat)
    if presider is not None:
        span = flat[max(0, presider.start() - _PRESIDER_LOOKBACK_CHARS) : presider.start()]
        sentence = _member_sentence(span)
        if sentence is not None:
            # Flattening glues the line above ("City Council Minutes") onto the presider, so
            # read from the last office word: "Council Minutes Mayor Jane Doe" -> "Mayor Jane Doe".
            offices = list(_PRESIDER_OFFICE_RE.finditer(sentence))
            sentence = sentence[offices[-1].start() :] if offices else ""
        if sentence:
            rows += _prose_roster_rows(sentence, "present", None, f"{sentence} called to order")
    for match in _QUALIFIED_CUE_RE.finditer(flat):
        back_start = max(0, match.start() - _QUALIFIER_LOOKBACK_CHARS)
        back = flat[back_start : match.start()]
        run = _TRAILING_WORDS_RE.search(back)
        capital = _FROM_FIRST_CAPITAL_RE.search(run.group(0)) if run else None
        if run is None or capital is None:
            continue
        qualifier = capital.group(0)
        qualifier_start = back_start + run.start() + capital.start()
        if _ENCLOSING_NON_MEMBER_LABEL_RE.search(
            flat[max(0, qualifier_start - 60) : qualifier_start]
        ):
            continue  # "Guests: Commissioners in attendance: ..." -- the list is the guests'
        words = _qualifier_words(qualifier)
        if words & (_ROSTER_STAFF_WORDS | _ROSTER_EXCLUDED_WORDS):
            continue
        section = _roster_section(qualifier)
        if section != "members":
            continue
        ahead = flat[match.end() : match.end() + _PROSE_LOOKAHEAD_CHARS]
        names = _RUN_ON_LABEL_RE.sub("", _sentence_text_after(ahead))
        if len(names) < 3:
            continue
        rows += _prose_roster_rows(names, "present", section, f"{qualifier} in attendance: {names}")
    seen: set[tuple[str, str]] = set()
    unique = []
    for row in rows:
        key = (_roster_key(row["name"]), row["status"])
        if key not in seen:
            seen.add(key)
            unique.append(row)
    return unique


def _member_entries(
    names_text: str, section: str | None, qualifier: str | None = None
) -> list[str]:
    """Entries of a structured attendance list, without the staff a member heading may include.

    Under a member (or unlabeled) heading, "City Attorney Bob Roe" and "Jane Doe, City Attorney"
    are staff: the first opens with a title, the second is a title after a comma, which marks the
    name before it. Staff headings keep every entry.
    """
    pieces = _ATTENDANCE_ENTRY_SPLIT_RE.split(names_text)
    entries: list[str | None] = []
    for index in range(0, len(pieces), 2):
        piece = pieces[index]
        if section == "staff":
            entries.append(piece)
            continue
        after_comma = index > 0 and pieces[index - 1].strip() in {",", ";"}
        words = [w.casefold().strip(".") for w in piece.split()]
        if after_comma and _is_staff_title_phrase(piece):
            if entries:
                entries[-1] = None  # the name just before the title is that staffer
            continue
        own_offices = {w.rstrip("s") for w in _qualifier_words(qualifier)}
        staff_titled = _has_leading_staff_title(words, exempt=own_offices)
        # Under an explicit member heading the heading's own office stays ("Directors Present:
        # Director Alice Smith"), but "Council Members Present: ..., City Attorney X" is staff.
        entries.append(None if staff_titled else piece)
    return [entry for entry in entries if entry]


# Attendance printed as one titled member per line under a heading with no names of its own
# (#2782): Arlington's "... with the following members present, to-wit:" and Fort Worth's bare
# "Present" line, each followed by "Mayor J. Ross" / "Councilmember M. Galante" lines and then the
# staff ("Trey Yelverton, City Manager"). Neither heading has the "Present:" colon the structured
# pattern needs, so only the presider cue was read and each roster held one name.
_TITLED_BLOCK_CUE_RE = re.compile(
    r"(?:\bmembers\s+present,?\s+to[\s-]*wit\s*:"
    r"|^[ \t]*(?:(?:council|board|commission|committee)\s+)?(?:members\s+)?present[ \t]*:?[ \t]*$)",
    re.I | re.M,
)
# "Board Members:  Chair Susan Parker, Vice Chair Brendan Carroll, ... and Allen Bishop" and
# "Committee Members: Chair, ..., and Council Member Maguire participated in the meeting" (Denton,
# #2782): a member heading that names who attended without a status word.
_MEMBER_HEADING_RE = re.compile(
    r"^[ \t]*(?:(?:board|committee|commission|council)[ \t]+)members[ \t]*:[ \t]*",
    re.I | re.M,
)
_MEMBER_HEADING_END_RE = re.compile(
    r"\b(?:participated|attended|were\s+(?:present|in\s+attendance)|was\s+absent)\b"
    r"|\n[ \t]*\n|\n[ \t]*(?:absent|excused|staff|ex[ -]officio)\b",
    re.I,
)
_MAX_MEMBER_HEADING_CHARS = 400
_DISTRICT_SUFFIX_RE = re.compile(
    r"(?:\s*,\s*|\s+)(?:district|place|precinct|seat|ward)\s+\w+\s*$", re.I
)
_DISTRICT_PREFIX_WORDS = frozenset({"district", "place", "precinct", "seat", "ward"})
_DISTRICT_NUMBER_RE = re.compile(r"^(?:\d+|[ivxlc]+|[a-z])$", re.I)


def _starts_with_member_title(line: str) -> bool:
    lowered = tuple(
        word.casefold().strip(".,") for word in _PRO_TEM_HYPHEN_RE.sub(r"Pro \1", line).split()
    )
    return any(
        lowered[: len(title)] == title
        for title in _ROSTER_NAME_TITLES
        if title not in {("dr",), ("mr",), ("ms",), ("mrs",)}
    )


def _parse_titled_member_blocks(text: str) -> list[dict]:
    """Members listed one per line, each led by an office, under a heading that names nobody.

    The block ends at the first line that does not open with a member office -- the staff list
    ("Trey Yelverton, City Manager"), an outline marker ("I)") or the call to order -- so a staffer
    or a heading is never read as a member.
    """
    rows: list[dict] = []
    for cue in _TITLED_BLOCK_CUE_RE.finditer(text):
        line_end = text.find("\n", cue.end())
        if line_end < 0:
            continue
        # "Guest council members present, to-wit:" lists visitors, not the body's members. Only
        # the words just before the cue qualify it: "open to the public, with the following
        # members present" earlier in Arlington's sentence does not.
        lead = text[text.rfind("\n", 0, cue.start()) + 1 : cue.start()].split()[-3:]
        if _qualifier_words(" ".join(lead)) & (_EXPLICIT_NON_MEMBER_WORDS | _ROSTER_EXCLUDED_WORDS):
            continue
        lines = text[line_end + 1 :].split("\n", _MAX_ROSTER_CONTINUATION_LINES + 1)
        block: list[str] = []
        for raw in lines[: _MAX_ROSTER_CONTINUATION_LINES + 1]:
            line = _DISTRICT_SUFFIX_RE.sub("", raw.strip())
            if not line:
                if block:
                    break
                continue
            if not _starts_with_member_title(line) or "," in line or ":" in line:
                break
            block.append(line)
        if len(block) < 2:
            continue  # one titled line is a sentence, not a list
        if len(block) > _MAX_ROSTER_CONTINUATION_LINES:
            continue  # the list runs past what was read: a partial roster is worse than none
        evidence = text[cue.start() : cue.end()] + "\n" + "\n".join(block)
        for line in block:
            name = _clean_roster_name(line)
            if name:
                rows.append(
                    {
                        "name": name,
                        "status": "present",
                        "evidence": evidence[:500],
                        "section": "members",
                    }
                )
    for heading in _MEMBER_HEADING_RE.finditer(text):
        ahead = text[heading.end() : heading.end() + _MAX_MEMBER_HEADING_CHARS]
        end = _MEMBER_HEADING_END_RE.search(ahead)
        if end is None or end.group(0).casefold().startswith("was"):
            continue  # "Board Members: Alice Smith was absent." is the prose parser's sentence
        span_lines = ahead[: end.start()].split("\n")
        for index, line in enumerate(span_lines[1:], start=1):
            if _SECTION_HEADING_RE.search(line) or _ROSTER_BLOCK_STOP_RE.match(line.strip()):
                span_lines = span_lines[:index]  # "Invocation" below the names is not a name
                break
        # A line break here wraps a name ("Billy\nCheek"), it does not separate two.
        names_text = re.sub(r"\s*\n\s*", " ", "\n".join(span_lines)).strip(" .,;")
        if len(names_text) < 3:
            continue
        names_text = _PLURAL_ROSTER_TITLE_RE.sub(
            " ", _INLINE_LABEL_RE.sub(" ", _normalize_roster_text(names_text))
        )
        evidence = (text[heading.start() : heading.end()] + names_text)[:500]
        for raw_name in _member_entries(names_text, "members", heading.group(0)):
            name = _clean_roster_name(raw_name)
            if name:
                rows.append(
                    {"name": name, "status": "present", "evidence": evidence, "section": "members"}
                )
    return rows


# "Commissioners: Chair Patrice Lyke, Jim Owen, ..." then "Commissioners Absent: Melissa Carr":
# some minutes label the list of those who attended with the office alone and only the absentees
# with a status word (Denton Traffic Safety, #2782).
_BARE_MEMBER_LABEL_RE = re.compile(
    r"^([ \t]*(?:\d{1,3}[ \t]+)?"
    r"(?:commissioners?|(?:council|board|committee|commission)[ \t]*members?|members))"
    r"([ \t]*:[ \t]*\S)",
    re.I | re.M,
)
_IMPLIED_PRESENT_LOOKBACK_CHARS = 600


def _with_implied_present(text: str) -> str:
    """Label a bare member list "Present" when the minutes name only their absentees by status.

    Only when no line anywhere carries a ``present`` status (so nothing is overridden) and an
    ``absent``/``excused`` line follows the bare label within a short distance: the label then
    heads the attendees by the document's own structure, not by a guess about what it means.
    """
    statuses = list(_ATTENDANCE_STATUS_RE.finditer(text))
    # A staff list ("Staff Present: City Manager Evan Stone") is not the members' present line.
    if any(
        m.group("status").casefold() == "present"
        and _roster_section(m.group("qualifier")) != "staff"
        for m in statuses
    ):
        return text
    absent = next((m for m in statuses if m.group("status").casefold() != "recused"), None)
    if absent is None:
        return text
    window_start = max(0, absent.start() - _IMPLIED_PRESENT_LOOKBACK_CHARS)
    labels = list(_BARE_MEMBER_LABEL_RE.finditer(text, window_start, absent.start()))
    if not labels:
        return text
    label = labels[-1]
    return f"{text[: label.start(1)]}{label.group(1)} Present{text[label.start(2) :]}"


_MEMBER_OFFICE_PATTERN = (
    r"(?:mayor\s+pro\s+tem(?:pore)?|mayor|vice\s+mayor|deputy\s+mayor|county\s+judge|"
    r"vice\s*-?\s*chair(?:man|woman|person)?|council\s*member|councilmember|"
    r"councilperson|councilman|councilwoman|councilor|councillor|commissioner|"
    r"chair(?:man|woman|person)?|trustee|supervisor|alderman|alderwoman|alderperson|"
    r"selectman|selectwoman|assemblyman|assemblywoman|assemblymember|"
    r"representative|freeholder|senator|delegate)"
)
_COVER_TITLE_FIRST_RE = re.compile(rf"^(?P<office>(?i:{_MEMBER_OFFICE_PATTERN}))\s+(?P<name>\S.*)$")
_COVER_DASH_RE = re.compile(r"(?:\s*[\u2013\u2014]\s*|\s+-\s+)")
_ATTENDEE_HEADER_RE = re.compile(r"\battendee\s+name\b.*\bstatus\b", re.I)
_ATTENDEE_MEMBER_TITLE_RE = re.compile(
    rf"(?P<title>{_MEMBER_OFFICE_PATTERN}"
    r"(?:\s*,?\s*(?:district|place|precinct|seat|ward)\s+[A-Za-z0-9]+)?\s*)$",
    re.I,
)
_ATTENDEE_STATUS_RE = re.compile(r"\b(?P<status>present|absent|excused|recused)\b", re.I)
_ATTENDEE_ORG_RE = re.compile(
    r"\s+(?:(?:City|County|Town|Village|Borough)\s+of\s+\S+"
    r"|[A-Z][A-Za-z.'-]+\s+(?:City|County|Town|Village|Borough)\b(?!\s+of\b))",
    re.I,
)
_COVER_ABSENT_HEADING_RE = re.compile(
    r"^[ \t]*(?:[A-Za-z][A-Za-z /&'-]{0,40}?[ \t]*)?"
    r"(?P<status>absent|excused|recused)[ \t]*:?[ \t]*$",
    re.I,
)
_ROMAN_NUMERAL_RE = re.compile(r"^[IVXLCDM]+$")
_DISTRICT_LINE_RE = re.compile(r"^(?:district|place|precinct|seat|ward)\s+[A-Za-z0-9]+\s*$", re.I)
_VOTE_TALLY_LINE_RE = re.compile(r"\b(?:ayes?|nays?|abstain(?:ed)?|result|vote)\s*:", re.I)


def _looks_like_cover_name(name: str) -> bool:
    words = name.split()
    if not 2 <= len(words) <= _MAX_ROSTER_NAME_WORDS:
        return False
    return all(
        word[0].isupper()
        or word.casefold().strip(".'\"") in _NAME_PARTICLES
        or word.startswith(("'", '"'))
        for word in words
    )


def _cover_roster_name(line: str) -> str | None:
    """One agenda-cover roster line: title first (Austin) or name then a title (Waco)."""
    stripped = line.strip()
    if not stripped or ":" in stripped:
        return None
    stripped = _DISTRICT_SUFFIX_RE.sub("", stripped).strip()
    if _COVER_TITLE_FIRST_RE.match(stripped):
        name = _clean_roster_name(stripped)
    else:
        dash = _COVER_DASH_RE.search(stripped)
        if dash is None:
            return None
        left = stripped[: dash.start()].strip()
        right = stripped[dash.end() :].strip()
        if not right or not _starts_with_member_title(right):
            return None
        name = _clean_roster_name(left)
    if not name or not _looks_like_cover_name(name):
        return None
    return name


def _is_member_office_only(line: str) -> bool:
    if not line or ":" in line:
        return False
    return _starts_with_member_title(line) and _clean_roster_name(line) is None


def _vertical_cover_entry(lines: list[str], index: int) -> tuple[str, int, list[str]] | None:
    """Travis County: a name line, its office on the next line, optional Precinct line."""
    if index + 1 >= len(lines):
        return None
    name_line = lines[index].strip()
    title_line = lines[index + 1].strip()
    if not name_line or not title_line or not _is_member_office_only(title_line):
        return None
    if _COVER_TITLE_FIRST_RE.match(name_line) or _COVER_DASH_RE.search(name_line):
        return None
    name = _clean_roster_name(name_line)
    if not name or not _looks_like_cover_name(name):
        return None
    raw_lines = [name_line, title_line]
    cursor = index + 2
    if cursor < len(lines) and _DISTRICT_LINE_RE.match(lines[cursor].strip()):
        raw_lines.append(lines[cursor].strip())
        cursor += 1
    return name, cursor, raw_lines


def _cover_block_status(lines: list[str], index: int) -> str | None:
    """Status printed just above a cover block; None when another parser owns the block."""
    cursor = index - 1
    while cursor >= 0 and not lines[cursor].strip():
        cursor -= 1
    if cursor < 0:
        return "present"
    previous = lines[cursor].strip()
    status_match = _ATTENDANCE_STATUS_RE.match(previous)
    if status_match is not None and status_match.group("names").strip():
        return None  # the structured attendance parser reads this line and its continuation
    absent_match = _COVER_ABSENT_HEADING_RE.match(previous)
    if absent_match is not None:
        return absent_match.group("status").casefold()
    if _qualifier_words(previous) & (
        _EXPLICIT_NON_MEMBER_WORDS | _ROSTER_EXCLUDED_WORDS | _ROSTER_STAFF_WORDS
    ):
        return None  # a guest or staff block, not the body roster
    return "present"


def _cover_rows(entries: list[tuple[str, list[str]]], status: str = "present") -> list[dict]:
    evidence = "\n".join(line for _name, raw_lines in entries for line in raw_lines)[:500]
    return [
        {"name": name, "status": status, "evidence": evidence, "section": "members"}
        for name, _raw_lines in entries
    ]


def _parse_cover_roster_blocks(text: str) -> list[dict]:
    """Roster blocks printed on an agenda cover, without an attendance status heading.

    Cities print the body roster as a block of titled lines at the front of an agenda: Austin
    lists ``Mayor Kirk Watson`` / ``Council Member ..., District 1``; Waco lists ``Jim Holmes –
    Mayor``. A block needs at least two lines, and a block under an ``ABSENT:`` / ``EXCUSED:``
    heading keeps that status so an absentee is never marked present here.
    """
    lines = text.splitlines()
    rows: list[dict] = []
    index = 0
    while index < len(lines):
        vertical = _vertical_cover_entry(lines, index)
        if vertical is not None:
            entries: list[tuple[str, list[str]]] = []
            cursor = index
            oversize = False
            while cursor < len(lines):
                entry = _vertical_cover_entry(lines, cursor)
                if entry is None:
                    break
                name, cursor, raw_lines = entry
                entries.append((name, raw_lines))
                if len(entries) > _MAX_ROSTER_CONTINUATION_LINES:
                    oversize = True
                    break
            if oversize:
                while cursor < len(lines):
                    entry = _vertical_cover_entry(lines, cursor)
                    if entry is None:
                        break
                    _name, cursor, _raw_lines = entry
                index = max(index + 1, cursor)
                continue
            status = _cover_block_status(lines, index)
            if status is not None and 2 <= len(entries) <= _MAX_ROSTER_CONTINUATION_LINES:
                rows += _cover_rows(entries, status)
            index = max(index + 1, cursor)
            continue
        if _cover_roster_name(lines[index]) is None:
            index += 1
            continue
        block: list[tuple[str, list[str]]] = []
        cursor = index
        blanks = 0
        oversize = False
        while cursor < len(lines):
            raw = lines[cursor]
            if not raw.strip():
                blanks += 1
                if blanks > 2:
                    break
                cursor += 1
                continue
            name = _cover_roster_name(raw)
            if name is None:
                break
            block.append((name, [raw.strip()]))
            blanks = 0
            cursor += 1
            if len(block) > _MAX_ROSTER_CONTINUATION_LINES:
                oversize = True
                break
        if oversize:
            blanks = 0
            while cursor < len(lines):
                raw = lines[cursor]
                if not raw.strip():
                    blanks += 1
                    if blanks > 2:
                        break
                    cursor += 1
                    continue
                if _cover_roster_name(raw) is None:
                    break
                blanks = 0
                cursor += 1
            index = max(index + 1, cursor)
            continue
        status = _cover_block_status(lines, index)
        if status is not None and 2 <= len(block) <= _MAX_ROSTER_CONTINUATION_LINES:
            rows += _cover_rows(block, status)
        index = max(index + 1, cursor)
    return rows


def _attendee_name_has_acronym(name: str) -> bool:
    """Catch an unknown organization acronym left in a fallback name ("Pat Doe Waco ISD")."""
    words = name.split()
    mixed_case = any(not word.isupper() for word in words)
    return mixed_case and any(
        word.isupper() and len(word) >= 2 and not _ROMAN_NUMERAL_RE.match(word) for word in words
    )


def _parse_attendee_tables(text: str) -> list[dict]:
    """IQM2 minutes tables: ``Attendee Name Organization Title Status Arrived``.

    Rows hold a member title after the organization, so the title is read from the right and
    a recognized host organization is cut out before the name. When the organization is missing
    or named differently, the words before the title are read as the name when they are name-shaped.
    A non-member staff row has no member title and is skipped. Reading the table as structured
    attendance also keeps a later vote line (``ABSENT: A, B``) from overriding the table's status
    for a member who was present.
    """
    lines = text.splitlines()
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    index = 0
    while index < len(lines):
        if not _ATTENDEE_HEADER_RE.search(lines[index]):
            index += 1
            continue
        header = lines[index].strip()
        index += 1
        table_rows = 0
        while index < len(lines):
            stripped = lines[index].strip()
            if not stripped:
                if table_rows:
                    break
                index += 1
                continue
            status_matches = list(_ATTENDEE_STATUS_RE.finditer(stripped))
            if not status_matches:
                break
            match = status_matches[-1]
            left = stripped[: match.start()].strip()
            status = match.group("status").casefold()
            title_match = _ATTENDEE_MEMBER_TITLE_RE.search(left)
            if title_match is None:
                index += 1
                continue
            before_title = left[: title_match.start()].strip()
            org = _ATTENDEE_ORG_RE.search(before_title)
            name = _clean_roster_name(before_title[: org.start()] if org else before_title)
            if not name or not _looks_like_cover_name(name) or _attendee_name_has_acronym(name):
                index += 1
                continue
            key = (_roster_key(name), status)
            if key not in seen:
                seen.add(key)
                rows.append(
                    {
                        "name": name,
                        "status": status,
                        "evidence": f"{header}\n{stripped}"[:500],
                        "section": "members",
                    }
                )
            table_rows += 1
            index += 1
    return rows


def _preceded_by_vote_tally(text: str, start: int) -> bool:
    """Whether the line before a vote ``ABSENT:`` belongs to the same roll-call-free tally."""
    lines = text[:start].splitlines()
    checked = 0
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            break
        if _VOTE_TALLY_LINE_RE.search(stripped):
            return True
        checked += 1
        if checked >= 5:
            break
    return False


def parse_roster(text: str) -> list[dict]:
    """Conservative member extraction from attendance lines; never invents names."""
    attendee_rows = _parse_attendee_tables(text)
    if attendee_rows:
        # The IQM2 attendee table is the meeting's own roll call. Later vote lines such as
        # "ABSENT: A, B" describe one item, so they must not add or change membership rows.
        return attendee_rows
    text = _with_implied_present(text)
    result: list[dict] = []
    for match in _ATTENDANCE_STATUS_RE.finditer(text):
        qualifier = match.group("qualifier")
        if _qualifier_words(qualifier) & _ROSTER_EXCLUDED_WORDS:
            continue
        status = match.group("status").lower()
        if status in {"absent", "recused"} and _preceded_by_vote_tally(text, match.start()):
            continue
        section = _roster_section(qualifier)
        names_text = match.group("names").strip()
        evidence_end = match.end()
        if names_text and not _ends_a_sentence(names_text):
            # A long attendance line wraps ("... and Council Members Keely" / "Briggs, Jesse
            # Davis"): without the second line the member is kept as a bare first name.
            wrapped = _names_after_heading(text, match.end(), wrapped=True, previous=names_text)
            if wrapped is None:
                continue
            wrapped_text = wrapped[0]
            names_text = (
                f"{names_text}{wrapped_text}"
                if wrapped_text.startswith(",")
                else f"{names_text} {wrapped_text}".strip()
            )
            evidence_end = max(evidence_end, wrapped[1])
        if not names_text and section != "staff" and not _follows_heading(text, match.start()):
            # Staff blocks are "Name, Title; Name, Title" runs whose titles cannot be told from
            # names here, so only member headings read the lines below them.
            below = _names_after_heading(text, match.end())
            if below is None:
                continue
            names_text, evidence_end = below
        names_text = _PLURAL_ROSTER_TITLE_RE.sub(
            " ", _INLINE_LABEL_RE.sub(" ", _normalize_roster_text(names_text))
        )
        for raw_name in _member_entries(names_text, section, qualifier):
            name = _clean_roster_name(raw_name)
            if not name:
                continue
            # Evidence is the heading plus any continuation lines the names came from.
            evidence = text[match.start() : evidence_end][:500]
            row = {"name": name, "status": status, "evidence": evidence}
            if section:
                row["section"] = section
            result.append(row)
    titled = _parse_titled_member_blocks(text) + _parse_cover_roster_blocks(text)
    # A structured member list stays authoritative for the statuses it covers (reading prose beside
    # it adds junk such as "Minutes Planning" and OCR near-duplicates), but a status it does not
    # cover at all -- "ABSENT: Bob Jones" under prose naming who was present -- is read from the
    # prose. A "STAFF PRESENT:" line alone covers nothing.
    # A titled one-per-line block (#2782) covers its statuses the same way, with one exception:
    # the presiding member ("Mayor J. Ross called the meeting to order"), whom such a list can omit
    # when they attended virtually and are named in a sentence below it.
    covered = {row["status"] for row in result if row.get("section") != "staff"}
    covered_present_names = {
        _roster_key(row["name"])
        for row in result
        if row.get("section") != "staff" and row["status"] == "present"
    }
    titled_covered = {row["status"] for row in titled}
    titled_names = {_roster_key(row["name"]) for row in titled}
    titled_present_names = {
        _roster_key(row["name"]) for row in titled if row["status"] == "present"
    }
    prose = []
    for row in _parse_prose_attendance(text):
        name_key = _roster_key(row["name"])
        # A member who arrives after the roll call is present but absent from the roll-call
        # list: "ARRIVED LATE: Mayor Chris Watts arrived at 2:56 p.m." (Denton).
        late_join = (
            row["status"] == "present"
            and _LATE_JOIN_EVIDENCE_RE.search(row["evidence"]) is not None
            and name_key not in covered_present_names
            and name_key not in titled_present_names
        )
        if row["status"] in covered and not late_join:
            continue
        if row["status"] in titled_covered and not (
            (row["evidence"].endswith(" called to order") and name_key not in titled_names)
            or late_join
        ):
            continue
        prose.append(row)
    result = result + titled + prose
    if not result:
        return []
    # The attendance block is often repeated (a header on every page); keep each fact once.
    seen: set[tuple[str, str, str | None]] = set()
    unique = []
    for row in result:
        key = (_roster_key(row["name"]), row["status"], row.get("section"))
        if key not in seen:
            seen.add(key)
            unique.append(row)
    return unique


_VOTE_HEADING_RE = re.compile(r"\s*(?:item\s+)?(\d+[A-Za-z.]*)[.)\-:]\s*(.+)$", re.I)
_VOTE_KEYWORD_RE = re.compile(r"\b(vote|ayes?|nays?|motion|approved|opposed)\b", re.I)
_VOTE_MEMBER_FIRST_RE = re.compile(
    r"([A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){1,3})\s*[-:–]\s*(yes|no|absent|recused|abstain(?:ed)?)\b",
    re.I,
)
_VOTE_VALUE_FIRST_RE = re.compile(
    r"\b(yes|no|absent|recused|abstain(?:ed)?)\s*[:=-]\s*([^;]+)", re.I
)
_VOTE_SPLIT_RE = re.compile(r",|\band\b")


def parse_votes(text: str, *, roster: list[dict] | None = None) -> list[dict]:
    """Extract explicit per-member vote labels from simple minutes notation.

    Ambiguous prose is intentionally ignored.  Each returned item includes the original evidence.
    """
    allowed = {"yes", "no", "absent", "recused", "abstain", "abstained"}
    roster_names = {
        _name_key(str(member.get("name"))): str(member["name"])
        for member in (roster or [])
        if isinstance(member, dict) and member.get("name")
    }

    def canonical_member(name: str) -> str | None:
        if roster is None:
            return name
        return roster_names.get(_name_key(name))

    votes: list[dict] = []
    current_item: str | None = None
    for line in text.splitlines():
        heading = _VOTE_HEADING_RE.match(line)
        if heading:
            current_item = heading.group(2).strip()
        if not _VOTE_KEYWORD_RE.search(line):
            continue
        for name, value in _VOTE_MEMBER_FIRST_RE.findall(line):
            member = canonical_member(name.strip())
            if member is None:
                continue
            votes.append(
                {
                    "agenda_item": current_item,
                    "member": member,
                    "value": value.lower().replace("abstained", "abstain"),
                    "evidence": line[:500],
                }
            )
        for value, names in _VOTE_VALUE_FIRST_RE.findall(line):
            for name in _VOTE_SPLIT_RE.split(names):
                name = name.strip(" .")
                if name and name.lower() not in allowed:
                    member = canonical_member(name)
                    if member is None:
                        continue
                    votes.append(
                        {
                            "agenda_item": current_item,
                            "member": member,
                            "value": value.lower().replace("abstained", "abstain"),
                            "evidence": line[:500],
                        }
                    )
    return votes


def _name_key(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())
