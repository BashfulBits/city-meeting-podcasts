import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from citypods.agenda_text import (
    AGENDA_TEXT_EXTRACTOR_REVISION,
    OCR_FULL_SECONDS_PER_PAGE,
    AgendaTitleCandidate,
    OcrUnavailableError,
    _extract_pdf,
    _is_corrupted_native_text,
    agenda_title_similarity,
    assess_agenda_document,
    attribute_links_by_content,
    attribute_links_to_chapters,
    chapter_text_matches,
    classify_agenda_text,
    extract_agenda_outline,
    extract_agenda_text,
    extract_agenda_title_candidates,
    extract_document,
    extract_html,
    extract_pdf_layout_text,
    is_rejected_by_older_extractor,
    item_identifiers,
    parse_roster,
    parse_votes,
    resolve_chapter_spans,
    with_extractor_retry_consumed,
)
from citypods.models import Episode
from citypods.records import (
    agenda_text_backoff_until,
    episode_to_record,
    merge_persisted,
    record_to_episode,
)
from citypods.stages import _previous_same_body

FIXTURES = Path(__file__).parent / "fixtures" / "agenda_text"


def test_minutes_parser_keeps_explicit_member_votes_and_roster():
    text = "Present: Alice Smith, Bob Jones\nVote: Yes: Alice Smith, Carol Outsider; No: Bob Jones"
    roster = parse_roster(text)
    votes = parse_votes(text, roster=roster)
    assert {row["name"] for row in roster} == {"Alice Smith", "Bob Jones"}
    assert {(row["member"], row["value"]) for row in votes} == {
        ("Alice Smith", "yes"),
        ("Bob Jones", "no"),
    }
    assert all(row["member"] != "Carol Outsider" for row in votes)


def test_agenda_minutes_can_target_previous_same_body_only():
    # Midday keeps the same-day fixtures on the same calendar date in every CI timezone/run time.
    newer_at = datetime(2026, 1, 15, 12, tzinfo=UTC)
    older = Episode("old", "Older", newer_at - timedelta(days=7), "video", body="Council")
    newer = Episode("new", "Newer", newer_at, "video", body="Council")
    other = Episode("other", "Other", newer_at, "video", body="Planning")
    assert _previous_same_body(newer, [older, newer, other]) is older
    same_day_a = Episode(
        "same-a", "Earlier", newer.published - timedelta(hours=2), "video", body="Council"
    )
    same_day_b = Episode(
        "same-b", "Later", newer.published - timedelta(hours=1), "video", body="Council"
    )
    assert _previous_same_body(newer, [same_day_a, same_day_b, newer]) is None
    no_body_old = Episode("none-old", "Older", older.published, "video")
    no_body_new = Episode("none-new", "Newer", newer.published, "video")
    assert _previous_same_body(no_body_new, [no_body_old, no_body_new]) is None


def test_record_round_trip_preserves_document_artifacts():
    episode = Episode("g", "Meeting", datetime.now(UTC), "video", body="Council")
    episode.minutes_text_url = "https://example.test/minutes.pdf"
    episode.minutes_votes = [{"member": "Alice Smith", "value": "yes"}]
    episode.minutes_roster = [{"name": "Alice Smith", "status": "present"}]
    restored = record_to_episode(episode_to_record(episode))
    assert restored.minutes_text_url == episode.minutes_text_url
    assert restored.minutes_votes == episode.minutes_votes
    assert restored.minutes_roster == episode.minutes_roster


def test_record_round_trip_preserves_agenda_quality_metadata():
    episode = Episode("g", "Meeting", datetime.now(UTC), "video", body="Council")
    episode.agenda_text_url = "https://example.test/agenda.pdf"
    episode.agenda_text_quality = {
        "status": "rejected",
        "eligibility": "unknown",
        "method": "none",
        "reason": "ambiguous-native-and-ocr",
        "pipeline_version": "2",
        "document_hash": "abc",
        "assessment_attempts": 3,
    }
    restored = record_to_episode(episode_to_record(episode))
    assert restored.agenda_text_quality == episode.agenda_text_quality


def test_provider_minutes_link_overrides_persisted_agenda_derived_link():
    persisted = Episode("g", "Meeting", datetime.now(UTC), "video", body="Council")
    persisted.links = {
        "minutes": "https://example.test/agenda-derived.pdf",
        "minutes_source": "agenda_link",
    }
    fresh = Episode("g", "Meeting", persisted.published, "video", body="Council")
    fresh.uid = persisted.uid = "uid"
    fresh.links = {"minutes": "https://example.test/provider-minutes.pdf"}
    merge_persisted([fresh], {"uid": episode_to_record(persisted)})
    assert fresh.links["minutes"] == "https://example.test/provider-minutes.pdf"
    assert "minutes_source" not in fresh.links


def test_portal_is_preferred_and_noise_is_removed():
    class Response:
        headers = {"Content-Type": "text/html"}
        content = (
            b"<nav>noise</nav><main>Official agenda text for council</main><script>bad</script>"
        )
        status_code = 200

        def raise_for_status(self):
            return None

    class Session:
        def __init__(self):
            self.urls = []

        def get(self, url, timeout, **kwargs):
            self.urls.append(url)
            return Response()

    session = Session()
    text = extract_agenda_text(
        "https://example.test/agenda.pdf", "https://example.test/portal", session
    )
    assert "Official agenda text" in text
    assert session.urls == ["https://example.test/portal"]


def test_link_attribution_is_bounded_and_chapter_aware():
    result = attribute_links_to_chapters(
        [(1, "https://example.test/a.pdf"), (8, "https://example.test/b.pdf")],
        [{"title": "Item A"}, {"title": "Item B"}],
        10,
    )
    assert [row[0] for row in result] == [0, 1]


def test_agenda_text_backoff_is_nonzero_after_failure():
    episode = Episode("g", "Meeting", datetime.now(UTC), "video")
    episode.agenda_text_attempts = 1
    episode.agenda_text_last_attempt = datetime.now(UTC).isoformat()
    assert agenda_text_backoff_until(episode) is not None


def test_quality_classifier_preserves_short_notice_and_rejects_viewer_shell():
    assert classify_agenda_text("Meeting canceled due to weather") == "short-notice"
    assert classify_agenda_text("Loading…") == "viewer-placeholder"
    assert classify_agenda_text("https://example.test/documentviewer.php") == "viewer-placeholder"


def test_quality_classifier_preserves_line_structure_for_real_agenda_text():
    text = (
        "Public meeting information\n"
        "1. Housing and neighborhood improvements\n"
        "2. Budget and transportation planning\n"
        "3. Public safety capital program update\n"
        + ("The loading dock report is included in the supporting materials.\n" * 12)
    )
    assert classify_agenda_text(text) == "complete"


def test_pdf_quality_gate_keeps_good_native_text_without_ocr():
    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    calls = []

    def ocr(*args, **kwargs):
        calls.append((args, kwargs))
        return "", None

    assessment, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://example.test/agenda.pdf",
        ocr_runner=ocr,
    )
    assert assessment.status == "accepted"
    assert assessment.method == "native"
    assert calls == []


def test_a_zero_byte_document_is_a_settled_rejection_not_a_probe_failure():
    """Austin's 200 with an empty body reproduced `ocr-probe-failed` forever (#2779)."""
    calls = []

    def ocr(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("an empty document must not be probed with OCR")

    assessment, links = assess_agenda_document(
        b"",
        content_type="application/pdf",
        source_url=(
            "https://swagit-attachments.granicus.com/archive/agendas/33459/original/"
            "document_CA64D73F.pdf"
        ),
        ocr_runner=ocr,
    )
    assert assessment.status == "rejected"
    assert assessment.source_type == "pdf"
    assert assessment.reason == "empty-document"
    assert assessment.native_chars == 0
    assert assessment.ocr_chars == 0
    assert calls == []
    assert links == []


def test_pdf_quality_gate_accepts_ocr_when_embedded_text_is_a_placeholder(monkeypatch):
    import citypods.agenda_text as agenda_text

    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    monkeypatch.setattr(agenda_text, "extract_document", lambda *args, **kwargs: ("Loading…", []))
    calls = []

    def ocr(_content, pages, *, timeout, preserve_lines=False):
        calls.append((pages, timeout))
        return (
            "AGENDA\n1. Housing approval and neighborhood improvements\n"
            "2. Street improvements and transportation planning\n"
            "3. Public safety capital program update",
            91.0,
        )

    assessment, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://example.test/agenda.pdf",
        ocr_runner=ocr,
    )
    assert assessment.status == "accepted"
    assert assessment.method == "ocr"
    assert assessment.reason == "ocr-materially-better"
    assert len(calls) == 2
    assert calls[1][1] >= OCR_FULL_SECONDS_PER_PAGE * len(calls[1][0])


def test_pdf_quality_gate_fails_closed_when_ocr_is_ambiguous(monkeypatch):
    import citypods.agenda_text as agenda_text

    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    monkeypatch.setattr(
        agenda_text,
        "extract_document",
        lambda *args, **kwargs: ("Short embedded message", []),
    )
    assessment, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://example.test/agenda.pdf",
        ocr_runner=lambda *args, **kwargs: ("Unclear", 42.0),
    )
    assert assessment.status == "rejected"
    assert assessment.reason == "ambiguous-native-and-ocr"


def test_is_terminal_agenda_rejection_settles_only_deterministic_reasons():
    from citypods.agenda_text import (
        AGENDA_TEXT_QUALITY_VERSION,
        is_terminal_agenda_rejection,
    )

    def assessment(reason, attempts=3, version=AGENDA_TEXT_QUALITY_VERSION, status="rejected"):
        return {
            "status": status,
            "reason": reason,
            "assessment_attempts": attempts,
            "pipeline_version": version,
        }

    assert is_terminal_agenda_rejection(assessment("ambiguous-native-and-ocr"))
    assert is_terminal_agenda_rejection(assessment("corrupted-native-text", attempts=4))
    # Zero bytes are the publisher's stored document, so they reproduce exactly like the above.
    assert is_terminal_agenda_rejection(assessment("empty-document"))
    assert not is_terminal_agenda_rejection(assessment("ocr-probe-failed"))
    # A retry can legitimately change these: the fetch may land on the real document next time.
    assert not is_terminal_agenda_rejection(assessment("placeholder-or-low-quality-html"))
    assert not is_terminal_agenda_rejection(assessment("ocr-timeout"))
    # Not yet reproduced enough times, or decided by a different quality pipeline.
    assert not is_terminal_agenda_rejection(assessment("ambiguous-native-and-ocr", attempts=2))
    assert not is_terminal_agenda_rejection(assessment("ambiguous-native-and-ocr", version="2"))
    assert not is_terminal_agenda_rejection(
        assessment("ambiguous-native-and-ocr", status="accepted")
    )
    assert not is_terminal_agenda_rejection(None)


def test_pdf_quality_gate_rejects_raw_pdf_bytes_leaking_through_as_native_text(monkeypatch):
    """End-to-end regression: even if some extraction path leaks the PDF's own undecoded bytes as
    "native text" (as _extract_pdf's ImportError fallback used to), the quality gate must not
    accept it as a real agenda_text_artifact. Raw PDF container syntax and garbled
    compressed-stream bytes decode into plausible, keyword-bearing noise that would otherwise
    clear the alpha-char/agenda-content-score thresholds by chance."""
    import citypods.agenda_text as agenda_text

    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    raw_pdf_like = "%PDF-1.5\n1 0 obj\n<<\n>>\nendobj\n" + "agenda 1. item x" * 200
    monkeypatch.setattr(agenda_text, "extract_document", lambda *args, **kwargs: (raw_pdf_like, []))
    assessment, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://example.test/agenda.pdf",
        ocr_runner=lambda *args, **kwargs: ("", None),
    )
    assert assessment.status == "rejected"


def test_pdf_quality_gate_records_ocr_unavailability(monkeypatch):
    import citypods.agenda_text as agenda_text

    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    monkeypatch.setattr(agenda_text, "extract_document", lambda *args, **kwargs: ("Loading…", []))
    monkeypatch.setattr(agenda_text.shutil, "which", lambda name: None)
    assessment, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://example.test/agenda.pdf",
    )
    assert assessment.status == "rejected"
    assert assessment.reason == "ocr-unavailable"


def test_pdf_quality_gate_fails_closed_when_full_ocr_times_out(monkeypatch):
    import citypods.agenda_text as agenda_text

    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    monkeypatch.setattr(agenda_text, "extract_document", lambda *args, **kwargs: ("Loading…", []))
    calls = 0

    def ocr(_content, pages, *, timeout, preserve_lines=False):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise subprocess.TimeoutExpired("ocr", timeout)
        return (
            "AGENDA\n1. Housing approval and neighborhood improvements\n"
            "2. Street improvements and transportation planning\n"
            "3. Public safety capital program update",
            91.0,
        )

    assessment, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://example.test/agenda.pdf",
        ocr_runner=ocr,
    )
    assert assessment.status == "rejected"
    assert assessment.reason == "ocr-timeout"


def test_pdf_quality_gate_detects_corrupted_font_and_falls_back_to_ocr():
    fixture_path = FIXTURES / "fort_worth_budget_2026_08_11_corrupted_font.pdf"
    content = fixture_path.read_bytes()
    native, _ = _extract_pdf(content)
    assert _is_corrupted_native_text(native)

    assessment, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://example.test/fort_worth_budget.pdf",
    )
    assert assessment.status == "accepted"
    assert assessment.method == "ocr"
    assert assessment.reason == "ocr-materially-better"
    assert "FORT WORTH" in assessment.text.upper() or "BUDGET" in assessment.text.upper()


def test_pdf_quality_gate_rejects_corrupted_font_when_ocr_unavailable():
    fixture_path = FIXTURES / "fort_worth_budget_2026_08_11_corrupted_font.pdf"
    content = fixture_path.read_bytes()

    def unavailable_ocr(*_args, **_kwargs):
        raise OcrUnavailableError("ocr unavailable")

    assessment, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://example.test/fort_worth_budget.pdf",
        ocr_runner=unavailable_ocr,
    )
    assert assessment.status == "rejected"
    assert assessment.method == "none"
    assert assessment.reason == "corrupted-native-text"


def test_extract_agenda_title_candidates_strips_stray_bullets_and_preserves_proper_names():
    text = (
        "AGENDA\n"
        "Å 1. Call to Order\n"
        "• 2. Approval of Minutes\n"
        "Åsa Lindgren\n"
        "- 3. Public Hearing on Zoning\n"
        "• CALL TO ORDER\n"
        "Å APPROVAL OF MINUTES\n"
    )
    candidates = extract_agenda_title_candidates(text)
    titles = [c.title for c in candidates]
    assert "1. Call to Order" in titles
    assert "2. Approval of Minutes" in titles
    assert "3. Public Hearing on Zoning" in titles
    assert "CALL TO ORDER" in titles
    assert "APPROVAL OF MINUTES" in titles
    assert "sa Lindgren" not in titles


def test_is_corrupted_native_text_heuristics():
    # Glyph name sequence (pypdf unmapped font tokens)
    glyph_dump = "/i255 /1 /2 /3 /4 /5 /6 /7 /8 /9 /10 /11 /12 /13 /14"
    assert _is_corrupted_native_text(glyph_dump)

    # Unmapped replacement char flood
    unmapped = "meeting notice " + "\ufffd" * 20 + " items"
    assert _is_corrupted_native_text(unmapped)

    # Clean text with URLs should not be marked corrupted
    clean_text = (
        "City Council Agenda\n"
        "Item 1. Discussion on road infrastructure\n"
        "See https://example.gov/agenda/2026/08/11/packet.pdf for materials.\n"
        "Item 2. Consideration of municipal budget amendments\n"
    )
    assert not _is_corrupted_native_text(clean_text)


def test_extract_html_no_longer_gates_backup_links_on_english_keywords():
    """Regression guard for the fix: a link with no "agenda/packet/backup/attachment/supporting"
    keyword in its label or href (e.g. a bare Legistar-style "File #" link) must still be
    discovered -- different cities' agenda platforms label these links differently, or not with
    words at all, and gating on a fixed English keyword set silently dropped them."""
    html = (
        b"<html><body>"
        b'<a href="https://example.test/LegislationDetail.aspx?ID=123">2026-0071</a>'
        b"</body></html>"
    )
    _, links = extract_html(html, source_url="https://example.test/MeetingDetail.aspx")
    assert any(link.url.endswith("ID=123") for link in links)


# Real, currently-live agenda PDFs fetched during investigation (public government records):
# the Arlington Planning & Zoning Commission agenda that produced the real GH #1057/#1068
# zoning-reform/neighborhood-engagement false positives, and a real Legistar attachment PDF
# (Pflugerville). Used here instead of synthetic fixtures so this logic is validated against
# actual production documents, not a hand-built approximation.
_ARLINGTON_CHAPTER_TITLES = [
    "I. Call to Order",
    "II. Approval of Minutes",
    "III.A Zoning Case PD20-25",
    "III.B Specific Use Permit SUP20-6",
    "III.C Zoning Case ZA20-8",
    "IV. Miscellaneous",
]


def _load_arlington_agenda():
    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    return _extract_pdf(content)


def test_item_identifiers_extracts_real_zoning_case_numbers():
    assert item_identifiers("III.A Zoning Case PD20-25") == ["PD20-25"]
    assert item_identifiers("III.B Specific Use Permit SUP20-6") == ["SUP20-6"]


def test_chapter_text_matches_real_backup_filenames_by_case_identifier():
    # Real backup-document filenames from the fixture agenda embed the case number.
    assert chapter_text_matches(
        "FINAL_PD20-25_The_Mark_at_Arlington_Staff_Report.pdf", "III.A Zoning Case PD20-25"
    )
    assert not chapter_text_matches("FINAL_SUP20-6_Staff_Report.pdf", "III.A Zoning Case PD20-25")


def test_chapter_text_matches_does_not_let_a_shorter_case_number_match_a_longer_one():
    """CodeRabbit regression: raw substring containment let "PD20-2" match inside the unrelated,
    longer case number "PD20-25" (one case number is a prefix of another). The match must be
    boundary-aware."""
    assert not chapter_text_matches(
        "FINAL_PD20-25_The_Mark_at_Arlington_Staff_Report.pdf", "III.A Zoning Case PD20-2"
    )
    assert chapter_text_matches(
        "FINAL_PD20-25_The_Mark_at_Arlington_Staff_Report.pdf", "III.A Zoning Case PD20-25"
    )


def test_attribute_links_by_content_on_real_granicus_agenda():
    """Validates chapter attribution against the actual real agenda that produced GH #1057 --
    each zoning case's real staff-report/case-info backup documents resolve to that case's own
    chapter; documents with no case number in their filename (e.g. a generic location map) are
    left unattributed rather than guessed."""
    _, links = _load_arlington_agenda()
    chapters = [{"title": title} for title in _ARLINGTON_CHAPTER_TITLES]
    attributed = attribute_links_by_content(links, chapters)
    by_filename = {link.url.rsplit("/", 1)[-1]: (index, title) for index, title, link in attributed}
    assert by_filename["FINAL_PD20-25_The_Mark_at_Arlington_Staff_Report.pdf"] == (
        2,
        "III.A Zoning Case PD20-25",
    )
    assert by_filename["PD20-25_Case_Info.pdf"] == (2, "III.A Zoning Case PD20-25")
    assert by_filename["FINAL_SUP20-6_Staff_Report.pdf"] == (
        3,
        "III.B Specific Use Permit SUP20-6",
    )
    assert by_filename["Final_Staff_Report_ZA20-8.pdf"] == (4, "III.C Zoning Case ZA20-8")
    # A generic, identifier-less filename is not guessed into any chapter.
    assert by_filename["ZONING_LOCATION_MAP.pdf"] == (None, None)


def test_resolve_chapter_spans_excludes_boilerplate_preamble_on_real_agenda():
    """Validates the boilerplate-stripping premise (4c) against the real document behind GH
    #1068: the standard hearing sign-up instructions sit before the first resolved chapter title
    and nowhere else, so slicing on chapter-title position drops exactly that text."""
    text, _ = _load_arlington_agenda()
    norm_text, spans = resolve_chapter_spans(text, _ARLINGTON_CHAPTER_TITLES)
    assert [span is not None for span in spans] == [True] * len(_ARLINGTON_CHAPTER_TITLES)
    # Spans are ordered and non-overlapping.
    starts = [span[0] for span in spans]
    assert starts == sorted(starts)
    for span, next_span in zip(spans, spans[1:], strict=False):
        assert span[1] == next_span[0]
    first_start = spans[0][0]
    preamble = norm_text[:first_start]
    body = norm_text[first_start:]
    assert "817-459-6652" in preamble  # the real #1068 boilerplate phone-number instructions
    assert "817-459-6652" not in body
    assert body.startswith("i. call to order")


def test_real_legistar_attachment_pdf_extracts_cleanly():
    content = (FIXTURES / "pflugerville_legistar_attachment.pdf").read_bytes()
    text, _ = _extract_pdf(content)
    assert "PARKS AND RECREATION MONTH" in text


def test_extract_pdf_treats_missing_pypdf_as_extraction_failure_not_raw_bytes(monkeypatch):
    """Regression: pypdf is a required dependency (pyproject.toml declares `pypdf>=5.0`), so this
    should never happen in a correctly provisioned production run -- but when
    `from pypdf import PdfReader` fails, _extract_pdf used to decode the PDF's own raw bytes as
    UTF-8 and hand that back as if it were extracted text. Real PDF container syntax and garbled
    compressed-stream bytes decode into plausible, keyword-bearing noise rather than raising, so
    that corruption slipped past assess_agenda_document's quality gate and was persisted as a
    genuine agenda_text_artifact."""
    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    monkeypatch.setitem(sys.modules, "pypdf", None)
    text, links = _extract_pdf(content, source_url="https://example.test/agenda.pdf")
    assert text == ""
    assert links == []


def test_pdf_layout_text_treats_missing_pypdf_as_extraction_failure(monkeypatch):
    """Same failure mode as _extract_pdf's ImportError branch, for the parallel layout-mode
    extractor that shared the identical raw-bytes-decode anti-pattern."""
    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    monkeypatch.setitem(sys.modules, "pypdf", None)
    assert extract_pdf_layout_text(content) == ""


def test_classify_agenda_text_rejects_raw_undecoded_pdf_bytes():
    """Regression for the gap in placeholder detection: raw PDF container bytes decoded as UTF-8
    (see the _extract_pdf ImportError fallback bug) read as substantial, keyword-bearing prose to
    the placeholder heuristics below it -- decompressed-stream noise easily clears the alpha-char
    and agenda-content-score thresholds by chance. The %PDF- file-signature guard catches it
    structurally instead of relying on those score-based checks."""
    raw_pdf_like = "%PDF-1.5\n%\x93\x8c\x8b\x9e\n1 0 obj\n<<\n>>\nendobj\n" + (
        "agenda item xyz garbled endstream " * 40
    )
    assert classify_agenda_text(raw_pdf_like) == "viewer-placeholder"


def test_extract_agenda_title_candidates_handles_numbered_and_split_pdf_lines():
    text = """Denton County
Agenda
CALL TO ORDER
2.
CONSENT AGENDA
6.
A.
Approval of annual purchase of tires, and any appropriate action.
Attachment:
Agenda Memo
"""

    assert extract_agenda_title_candidates(text) == [
        AgendaTitleCandidate("CALL TO ORDER", 3),
        AgendaTitleCandidate("2. CONSENT AGENDA", 5),
        AgendaTitleCandidate(
            "6. A. Approval of annual purchase of tires, and any appropriate action.", 8
        ),
    ]


def test_extract_agenda_title_candidates_starts_all_caps_sections_at_agenda_marker():
    text = """CITY OF EXAMPLE
AGENDA
CALL TO ORDER
PUBLIC HEARINGS
1. Rezoning: Example Case
PERMANENT COMMITTEE UPDATES
"""

    assert [item.title for item in extract_agenda_title_candidates(text)] == [
        "CALL TO ORDER",
        "PUBLIC HEARINGS",
        "1. Rezoning: Example Case",
        "PERMANENT COMMITTEE UPDATES",
    ]


def test_agenda_title_similarity_tolerates_numbering_but_not_unrelated_items():
    assert agenda_title_similarity("2. CONSENT AGENDA", "Consent Agenda") == 1.0
    assert agenda_title_similarity("Approve zoning case", "Budget adoption") < 0.5


def test_extract_agenda_title_candidates_carries_parent_number_to_lettered_siblings():
    text = """AGENDA
6. A. First purchase item
C.
Third purchase item
"""

    assert [item.title for item in extract_agenda_title_candidates(text)] == [
        "6. A. First purchase item",
        "6. C. Third purchase item",
    ]


def test_html_outline_preserves_semantic_and_granicus_agenda_headings():
    outline = extract_agenda_outline(
        b"""<h1>Commissioners Court</h1>
        <div><a class='Agenda Agenda0'>CALL TO ORDER</a></div>
        <div><a class='Document'>Agenda Memo</a></div>
        <h2>Consent Agenda</h2>""",
        content_type="text/html",
        source_url="https://example.test/agenda",
    )

    assert outline.splitlines() == [
        "# Commissioners Court",
        "## CALL TO ORDER",
        "## Consent Agenda",
    ]
    assert [item.title for item in extract_agenda_title_candidates(outline)] == [
        "Commissioners Court",
        "CALL TO ORDER",
        "Consent Agenda",
    ]


def test_pdf_layout_outline_uses_existing_pypdf_layout_mode():
    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()

    plain, _ = _extract_pdf(content)
    layout = extract_pdf_layout_text(content)
    outline = extract_agenda_outline(
        content,
        content_type="application/pdf",
        source_url="https://example.test/agenda.pdf",
    )

    assert "CALL TO ORDER" in layout
    assert layout != plain
    assert outline == layout


def test_roster_rejects_spans_that_are_not_name_shaped():
    """A roster entry is not merely displayed: it enrols a person in the body registry, carries
    forward as standing membership, tiers as a *member*, and acts as a correction constraint that
    removes voice matches outside it. One junk entry therefore suppresses correct naming for the
    whole meeting -- strictly worse than extracting nothing, since an empty roster already means
    "make no correction"."""
    junk = [
        "Present: a quorum of the Council was established at 6:02 p.m.",
        "Present: 7",
        "Members Present: Jane Doe Bob Chair Ann Lee",  # run-on: one 6-word "name"
        "MEMBERS PRESENT: J4ne D0e, ., B",
        "Present: Yes.  Absent: None",
        "Others Present: Random Citizen",  # in the room, not on the body
    ]
    for text in junk:
        assert parse_roster(text) == [], text


def test_roster_strips_leading_titles_so_names_can_corroborate_cues():
    """Corroboration compares the roster name to the *spoken* name, so a stored "Mayor Gerard
    Hudspeth" would never corroborate a chair cue proposing "Gerard Hudspeth" -- failing for
    exactly the people who speak most."""
    rows = parse_roster(
        "PRESENT: Mayor Gerard Hudspeth, Council Member Vicki Byrd, Mayor Pro Tem Brian Beck"
    )
    assert [row["name"] for row in rows] == ["Gerard Hudspeth", "Vicki Byrd", "Brian Beck"]


def test_roster_labels_member_and_staff_sections():
    members = parse_roster("MEMBERS PRESENT: Jane Doe")
    staff = parse_roster("City Staff Present: Matt Bodine")
    flat = parse_roster("Present: Alice Smith")
    assert members[0]["section"] == "members"
    assert staff[0]["section"] == "staff"
    # A flat list carries no section; tiering falls back to spoken-title vocabulary.
    assert "section" not in flat[0]
    # Staff wins a mixed qualifier: "members" is filler there, "staff" discriminates.
    assert parse_roster("Staff Members Present: Sam Staffer")[0]["section"] == "staff"


def test_also_present_is_a_staff_section_not_an_unsectioned_member_row():
    """ "ALSO PRESENT:" is the conventional heading for the clerk, attorney and manager. It matched
    no vocabulary, so it fell through as an unsectioned row -- and an unsectioned roster hit tiers
    as `member`, which would hand the City Manager the speaker page reserved for officials."""
    rows = parse_roster("ALSO PRESENT: City Manager Sara Hensley, City Attorney Mack Reinwand")
    assert [(row["name"], row["section"]) for row in rows] == [
        ("Sara Hensley", "staff"),
        ("Mack Reinwand", "staff"),
    ]


def test_staff_titles_are_stripped_from_roster_names():
    """Stripped word-by-word from the front, because real staff titles are open-ended phrases.
    Leaving the title in place stores it as part of the person's name, where it matches no spoken
    name and corroborates nothing."""
    rows = parse_roster("Also Present: Interim Assistant City Manager Jane Doe")
    assert [row["name"] for row in rows] == ["Jane Doe"]


def test_a_surname_that_is_also_a_role_word_survives():
    """Leading-only stripping: "Manager" is a title at the front and a surname at the back."""
    assert [row["name"] for row in parse_roster("Present: Mark Manager")] == ["Mark Manager"]


def test_an_office_listed_without_a_name_is_not_a_person():
    """Leading-only role-word stripping always spares the last word, so "City Manager, City
    Attorney" would enrol people called "Manager" and "Attorney" -- who then narrow
    `roster_person_ids` and remove correct voice matches for the whole meeting."""
    assert parse_roster("ALSO PRESENT: City Manager, City Attorney") == []
    # A real name after the office still resolves, and a role-word surname still survives.
    assert [r["name"] for r in parse_roster("ALSO PRESENT: City Manager Sara Hensley")] == [
        "Sara Hensley"
    ]
    assert [r["name"] for r in parse_roster("Present: Mark Manager")] == ["Mark Manager"]


def test_pdf_served_as_octet_stream_from_an_extensionless_url_is_read_as_a_pdf():
    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    assessment, _ = assess_agenda_document(
        content,
        content_type="application/octet-stream",
        source_url="https://example.test/videos/46567/agenda",
        ocr_runner=lambda *args, **kwargs: ("", None),
    )
    assert assessment.status == "accepted"
    assert assessment.reason != "placeholder-or-low-quality-html"


def test_html_that_merely_mentions_pdf_is_not_sniffed_as_a_pdf():
    from citypods.agenda_text import _is_pdf

    assert not _is_pdf("text/html", "https://example.test/a", b"<html>%PDF- later</html>")
    assert _is_pdf("application/octet-stream", "https://example.test/a", b"\n %PDF-1.7\n...")


def _ooxml_zip(parts: dict[str, str | bytes]) -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return buffer.getvalue()


_PPTX_NS = (
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
)
_OOXML_CONTENT_TYPES = (
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'
)
_DOCX_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _pptx_slide(lines: list[str]) -> str:
    paragraphs = "".join(f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in lines)
    return (
        f'<?xml version="1.0"?>'
        f"<p:sld {_PPTX_NS}><p:cSld><p:spTree><p:sp><p:txBody>{paragraphs}"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )


def _pptx_parts() -> dict[str, str | bytes]:
    slide_one = _pptx_slide(
        [
            "1. Call to Order and Roll Call",
            "2. Public Comment and Citizen Presentations",
            "6. Consent Agenda: Approval of Minutes and Monthly Financial Report",
        ]
    )
    slide_two = _pptx_slide(
        [
            "3. Bid Opening for Wastewater Treatment Plant Improvements",
            "4. Award recommendation and contract approval",
            "5. Adjournment",
            "7. Public Hearing: Zoning Case 26-014 for Commercial Development",
        ]
    )
    presentation = (
        f'<?xml version="1.0"?><p:presentation {_PPTX_NS}><p:sldIdLst>'
        '<p:sldId id="256" r:id="rId2"/><p:sldId id="257" r:id="rId3"/>'
        "</p:sldIdLst></p:presentation>"
    )
    rels = (
        '<?xml version="1.0"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/slide" Target="slides/slide2.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/slide" Target="slides/slide1.xml"/>'
        "</Relationships>"
    )
    return {
        "[Content_Types].xml": _OOXML_CONTENT_TYPES,
        "ppt/presentation.xml": presentation,
        "ppt/_rels/presentation.xml.rels": rels,
        "ppt/slides/slide1.xml": slide_one,
        "ppt/slides/slide2.xml": slide_two,
        "ppt/slides/slide3.xml": _pptx_slide(["8. Unreferenced appendix"]),
    }


def _pptx_agenda() -> bytes:
    return _ooxml_zip(_pptx_parts())


def test_pptx_agenda_served_as_html_is_extracted_and_accepted():
    """GH#2989: Fort Worth's Bid Opening AgendaViewer URL serves a PPTX as text/html."""
    content = _pptx_agenda()
    url = "https://fortworthgov.granicus.com/AgendaViewer.php?view_id=5&clip_id=6454"
    text, links = extract_document(content, content_type="text/html", source_url=url)
    assert links == []
    # Presentation relationships decide slide order, not numeric filenames.
    assert text.index("Bid Opening") < text.index("Call to Order")
    assert "Consent Agenda: Approval of Minutes" in text
    assert "Unreferenced appendix" not in text
    assessment, _ = assess_agenda_document(content, content_type="text/html", source_url=url)
    assert assessment.status == "accepted"
    assert assessment.source_type == "pptx"
    assert assessment.method == "native"
    assert assessment.reason == "native-quality-pass"
    assert assessment.text == text
    # A misleading PDF header or URL does not override recognized OOXML.
    misleading, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://example.test/agenda.pdf",
    )
    assert misleading.status == "accepted"
    assert misleading.source_type == "pptx"


def test_pptx_without_declared_slide_ids_falls_back_to_numeric_order():
    parts = _pptx_parts()
    parts["ppt/presentation.xml"] = (
        f'<?xml version="1.0"?><p:presentation {_PPTX_NS}><p:sldIdLst/></p:presentation>'
    )
    text, links = extract_document(_ooxml_zip(parts), content_type="text/html")
    assert links == []
    assert (
        text.index("Call to Order")
        < text.index("Bid Opening")
        < text.index("Unreferenced appendix")
    )


def _docx_agenda() -> bytes:
    document = (
        '<?xml version="1.0"?>'
        f"<w:document {_DOCX_NS}>"
        "<w:body>"
        "<w:p><w:r><w:t>AGENDA</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>1. Call to Order</w:t></w:r><w:r><w:tab/><w:t>9:00 AM</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>2. Review the budget</w:t><w:br/><w:t>Second line</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>3. Award recommendation and contract approval</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>4. Public Hearing: Zoning Case 26-014</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>5. Consent Agenda: Approval of Minutes and Monthly Financial "
        "Report</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>6. City Manager's Report: Water and Wastewater Utility Capital "
        "Program Update</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>7. Adjournment</w:t></w:r></w:p>"
        "</w:body></w:document>"
    )
    return _ooxml_zip(
        {
            "[Content_Types].xml": _OOXML_CONTENT_TYPES,
            "word/document.xml": document,
        }
    )


def test_docx_agenda_is_extracted_with_paragraphs_tabs_and_breaks():
    content = _docx_agenda()
    url = "https://example.test/AgendaViewer.php?clip_id=2"
    text, links = extract_document(content, content_type="text/html", source_url=url)
    assert links == []
    assert "1. Call to Order\t9:00 AM" in text
    assert "2. Review the budget\nSecond line" in text
    assessment, _ = assess_agenda_document(content, content_type="text/html", source_url=url)
    assert assessment.status == "accepted"
    assert assessment.source_type == "docx"
    assert assessment.reason == "native-quality-pass"


@pytest.mark.parametrize("kind", ["docx", "pptx"])
def test_ooxml_entity_declarations_fail_closed_in_utf16(kind):
    declaration = '<!DOCTYPE x [<!ENTITY a "boom">]>'
    if kind == "docx":
        document = (
            '<?xml version="1.0" encoding="utf-16"?>'
            + declaration
            + f"<w:document {_DOCX_NS}><w:body><w:p><w:r><w:t>&a;</w:t></w:r></w:p>"
            "</w:body></w:document>"
        ).encode("utf-16")
        content = _ooxml_zip(
            {"[Content_Types].xml": _OOXML_CONTENT_TYPES, "word/document.xml": document}
        )
    else:
        slide = (
            '<?xml version="1.0" encoding="utf-16"?>'
            + declaration
            + f"<p:sld {_PPTX_NS}><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>&a;</a:t>"
            "</a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
        ).encode("utf-16")
        parts = _pptx_parts()
        parts["ppt/slides/slide1.xml"] = slide
        content = _ooxml_zip(parts)
    text, links = extract_document(content, content_type="text/html")
    assert text == "" and links == []
    assessment, _ = assess_agenda_document(
        content, content_type="text/html", source_url="https://example.test/AgendaViewer.php"
    )
    assert assessment.status == "rejected"
    assert assessment.source_type == kind


@pytest.mark.parametrize(
    "mutation",
    [
        "malformed-slide",
        "missing-slide",
        "invalid-presentation",
        "missing-rels",
        "missing-slide-rid",
        "missing-all-slide-rids",
    ],
)
def test_pptx_referenced_part_failures_reject_the_package(mutation):
    parts = _pptx_parts()
    presentation = parts["ppt/presentation.xml"]
    if mutation == "malformed-slide":
        parts["ppt/slides/slide2.xml"] = parts["ppt/slides/slide2.xml"].replace("</p:sld>", "")
    elif mutation == "missing-slide":
        del parts["ppt/slides/slide2.xml"]
    elif mutation == "invalid-presentation":
        parts["ppt/presentation.xml"] = "<p:presentation"
    elif mutation == "missing-slide-rid":
        parts["ppt/presentation.xml"] = presentation.replace(' r:id="rId2"', "")
    elif mutation == "missing-all-slide-rids":
        parts["ppt/presentation.xml"] = presentation.replace(' r:id="rId2"', "").replace(
            ' r:id="rId3"', ""
        )
    else:
        del parts["ppt/_rels/presentation.xml.rels"]
    content = _ooxml_zip(parts)
    text, links = extract_document(content, content_type="text/html")
    assert text == "" and links == []
    assessment, _ = assess_agenda_document(
        content, content_type="text/html", source_url="https://example.test/AgendaViewer.php"
    )
    assert assessment.status == "rejected"
    assert assessment.source_type == "pptx"


def test_pptx_text_cap_still_validates_later_referenced_slides(monkeypatch):
    import citypods.agenda_text as agenda_text

    monkeypatch.setattr(agenda_text, "MAX_TEXT_CHARS", 100)
    parts = _pptx_parts()
    parts["ppt/slides/slide2.xml"] = _pptx_slide(["x" * 200])
    text, links = extract_document(_ooxml_zip(parts), content_type="text/html")
    assert text == "x" * 100 and links == []
    parts["ppt/slides/slide1.xml"] = parts["ppt/slides/slide1.xml"].replace("</p:sld>", "")
    assert extract_document(_ooxml_zip(parts), content_type="text/html") == ("", [])


_GRANICUS_UNPUBLISHED = (
    b"<p style='font-size:18.0pt'>This agenda is not currently published.  Please try again later "
    b"or contact the publisher.</p><hr /><p>If you are authorized to publish the agenda, please "
    b"log in to view the draft agenda.</p>"
)


def test_publisher_unpublished_agenda_gets_its_own_reason():
    assessment, _ = assess_agenda_document(
        _GRANICUS_UNPUBLISHED,
        content_type="text/html; charset=utf-8",
        source_url="https://example.granicus.com/AgendaViewer.php?view_id=1&clip_id=2",
    )
    assert assessment.status == "rejected"
    assert assessment.reason == "agenda-not-published"


def test_other_low_quality_html_keeps_the_generic_reason():
    assessment, _ = assess_agenda_document(
        b"<html><body>Loading...</body></html>",
        content_type="text/html",
        source_url="https://example.test/viewer",
    )
    assert assessment.reason == "placeholder-or-low-quality-html"


def test_is_unpublished_agenda_recognizes_new_reason_and_the_legacy_granicus_hash():
    from citypods.agenda_text import is_unpublished_agenda

    legacy = {
        "reason": "placeholder-or-low-quality-html",
        "document_hash": "96075776f783fdd68189d7dfa02a8515d5697b6d76b632209342235e2f41e4a1",
    }
    assert is_unpublished_agenda({"reason": "agenda-not-published"})
    assert is_unpublished_agenda(legacy)
    assert not is_unpublished_agenda({"reason": "placeholder-or-low-quality-html"})
    assert not is_unpublished_agenda({"reason": "ambiguous-native-and-ocr"})
    assert not is_unpublished_agenda(None)


def test_a_real_agenda_mentioning_unpublished_items_is_not_marked_not_published():
    body = (
        "<html><body>"
        + "Item 1. Review reports not currently published on the city website. " * 3
        + "Loading... "
        + "x" * 600
        + "</body></html>"
    ).encode()
    assessment, _ = assess_agenda_document(
        body, content_type="text/html", source_url="https://example.test/viewer"
    )
    assert assessment.reason != "agenda-not-published"


def _names(rows, status="present"):
    return [row["name"] for row in rows if row["status"] == status]


def test_roster_reads_a_prose_attendance_sentence_and_the_presiding_member():
    text = (
        "City of Springfield\nMinutes - Final\nCity Council\nCall to Order1.\n"
        "Mayor Jane Doe called the meeting to order at 7:00pm. Mayor Pro Tem Ann Lee and\n"
        "Councilmembers Bob Roe, Cy Poe, and Di Moe were in attendance. Councilmember Ed Foe\n"
        "joined the meeting at 7:09pm. City staff in attendance: Al Noe, City Manager; Bo Zoe,\n"
        "City Attorney.\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "Bob Roe", "Cy Poe", "Di Moe", "Ed Foe", "Jane Doe"]
    assert all(row.get("section") != "staff" for row in rows)


def test_prose_roster_ignores_guests_who_were_in_attendance_later_in_the_minutes():
    filler = "Item discussion continued. " * 150
    text = (
        "Mayor Jane Doe called the meeting to order at 7:00pm. Councilmembers Ann Lee and Bob Roe "
        "were in attendance. " + filler + "Amy Guest, Acme Executive Director, was in attendance."
    )
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe", "Jane Doe"]


def test_prose_roster_drops_a_staffer_listed_beside_the_members():
    text = (
        "Vice Chair Jo Park called the meeting to order at 7:00 p.m. Commissioners Ann Lee, Bob "
        "Roe, and Cy Poe, City Attorney, were in attendance. Chair Di Moe was not present."
    )
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "Bob Roe", "Jo Park"]  # Cy Poe is the City Attorney
    assert _names(rows, "absent") == ["Di Moe"]


def test_prose_roster_reads_a_qualified_in_attendance_list_but_not_the_staff_one():
    text = (
        "Chair Ann Lee called the meeting to order at 7:00pm. Commissioners in attendance: Ann "
        "Lee, Bob Roe, Cy Poe Commissioners absent: Di Moe. Staff in attendance: Al Noe, "
        "Director; Bo Zoe, Planner."
    )
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe", "Cy Poe"]


def test_prose_roster_rejects_fragments_and_single_words():
    text = (
        "The meeting was called to order at 7:00pm. The motion carried separately and "
        "seperately were in attendance."
    )
    assert parse_roster(text) == []


def test_roster_reads_a_status_line_with_a_line_number_prefix():
    text = (
        "9\n10 PRESENT: Chair Ann Lee, Commissioners: Bob Roe, Cy Poe, and Di Moe\n11 ABSENT: None"
    )
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe", "Cy Poe", "Di Moe"]


def test_roster_reads_in_person_and_virtual_headings():
    text = (
        "PRESENT IN PERSON: Mayor Ann Lee and Council Members Bob Roe, Cy Poe\n"
        "PRESENT VIRTUALLY: Di Moe"
    )
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe", "Cy Poe", "Di Moe"]


def test_roster_reads_names_on_the_line_below_a_heading():
    text = (
        "PRESENT:\nMayor Ann Lee, Mayor Pro Tem Bob Roe, Council Member Cy Poe and Council Member "
        "Di Moe.\nABSENT:\nCouncil Member Ed Foe.\n1.\nRequests for clarification"
    )
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "Bob Roe", "Cy Poe", "Di Moe"]
    assert _names(rows, "absent") == ["Ed Foe"]


def test_roster_leaves_a_flattened_heading_table_empty_rather_than_guess():
    """Every heading printed first, then one line of names per heading: the names cannot be
    matched to headings by position, and mis-filing the present members as absent would be worse
    than no roster."""
    text = (
        "PRESENT IN PERSON:\nPRESENT VIRTUALLY:\nABSENT:\n"
        "Mayor Ann Lee and Council Members Bob Roe, Cy Poe\n"
        "Mayor Pro Tem Di Moe\nNone\n"
    )
    assert parse_roster(text) == []


def test_roster_drops_office_fragments_and_ocr_mayor_pro_tern():
    text = "PRESENT: Mayor Ann Lee, Mayor Pro Tern Bob Roe and Council\nABSENT: Jr"
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "Bob Roe"]
    assert _names(rows, "absent") == []


def test_roster_strips_an_inline_commissioners_label():
    text = "PRESENT: Chair Ann Lee, Commissioners: Bob Roe, Cy Poe"
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe", "Cy Poe"]


def test_roster_joins_a_wrapped_attendance_line():
    text = (
        "PRESENT: Mayor Ann Lee, Mayor Pro Tem Bob Roe and Council Members Cy\n"
        "Poe, Di Moe, and Ed Foe\n"
        "ABSENT: None\n"
    )
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe", "Cy Poe", "Di Moe", "Ed Foe"]


def test_roster_joins_a_wrapped_first_name_to_its_surname():
    text = "PRESENT: Mayor Ann Lee and Council Members Bob\nRoe, Cy Poe\n1. Citizen Comments\n"
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe", "Cy Poe"]


def test_roster_does_not_swallow_the_section_that_follows_an_attendance_line():
    text = "PRESENT: Chair Ann Lee, Bob Roe\nABSENT: Commissioner Cy Poe\nWORK SESSION\n1. Items\n"
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "Bob Roe"]
    assert _names(rows, "absent") == ["Cy Poe"]


def test_roster_does_not_read_a_vote_line_as_the_end_of_the_attendance_list():
    text = "Present: Alice Smith, Bob Jones\nVote: Yes: Alice Smith, Carol Outsider; No: Bob Jones"
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Jones"]


def test_roster_keeps_each_repeated_attendance_fact_once():
    block = "PRESENT: Mayor Ann Lee, Bob Roe\n"
    assert _names(parse_roster(block * 3)) == ["Ann Lee", "Bob Roe"]


def test_roster_strips_hyphenated_and_ocr_spaced_vice_chair_and_members_labels():
    text = "PRESENT: Vice-Chair Ann Lee, Vice- Chair Bob Roe, Members Cy Poe, Chair Pro Tem Di Moe"
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe", "Cy Poe", "Di Moe"]


_SCANNED_PDF = b"%PDF-1.4 scanned"


def _scanned(monkeypatch, pages=3):
    import citypods.agenda_text as agenda_text

    monkeypatch.setattr(agenda_text, "extract_document", lambda *a, **k: ("", []))
    monkeypatch.setattr(agenda_text, "_pdf_page_count", lambda content: pages)
    return agenda_text


def test_minutes_ocr_reads_a_scanned_pdf_with_confident_text(monkeypatch):
    agenda_text = _scanned(monkeypatch)
    seen = {}

    def runner(content, pages, *, timeout, preserve_lines):
        seen.update(pages=pages, timeout=timeout, preserve_lines=preserve_lines)
        return "PRESENT: Mayor Ann Lee, Bob Roe\n" + "Minutes of the regular meeting. " * 20, 95.0

    text, _, method = agenda_text.extract_minutes_document(
        _SCANNED_PDF, content_type="application/pdf", ocr_runner=runner
    )
    assert method == "ocr"
    assert text.startswith("PRESENT:")
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe"]
    assert seen["pages"] == [1, 2, 3] and seen["preserve_lines"] is True
    assert seen["timeout"] >= agenda_text.OCR_FULL_SECONDS_PER_PAGE * 3


def test_minutes_ocr_discards_unconfident_text_but_keeps_failures_retryable(monkeypatch):
    agenda_text = _scanned(monkeypatch)
    body = "Minutes of the regular meeting. " * 20

    def blurry(content, pages, *, timeout, preserve_lines):
        return body, 60.0

    def missing(content, pages, *, timeout, preserve_lines):
        raise agenda_text.OcrUnavailableError

    def too_slow(content, pages, *, timeout, preserve_lines):
        raise subprocess.TimeoutExpired("ocr", timeout)

    outcomes = {}
    for name, runner in (("blurry", blurry), ("missing", missing), ("too_slow", too_slow)):
        text, _, method = agenda_text.extract_minutes_document(
            _SCANNED_PDF, content_type="application/pdf", ocr_runner=runner
        )
        outcomes[name] = (text, method)
    # A deliberate quality rejection is final; a tool failure must be retried, not cached.
    assert outcomes == {
        "blurry": ("", "none"),
        "missing": ("", "retry"),
        "too_slow": ("", "retry"),
    }


def test_minutes_ocr_is_deferred_when_the_run_budget_is_spent(monkeypatch):
    agenda_text = _scanned(monkeypatch)

    def runner(*args, **kwargs):
        raise AssertionError("OCR must not start once the budget is spent")

    text, _, method = agenda_text.extract_minutes_document(
        _SCANNED_PDF,
        content_type="application/pdf",
        ocr_runner=runner,
        ocr_allowed=lambda: False,
    )
    assert (text, method) == ("", "deferred")


def test_minutes_ocr_is_not_attempted_when_native_text_exists_or_the_document_is_html(monkeypatch):
    import citypods.agenda_text as agenda_text

    def runner(*args, **kwargs):
        raise AssertionError("OCR must not run")

    native = "Minutes of the regular meeting of the council. " * 60
    monkeypatch.setattr(agenda_text, "extract_document", lambda *a, **k: (native, []))
    monkeypatch.setattr(agenda_text, "_pdf_page_count", lambda content: 3)
    text, _, method = agenda_text.extract_minutes_document(
        _SCANNED_PDF, content_type="application/pdf", ocr_runner=runner
    )
    assert (text, method) == (native, "native")
    monkeypatch.setattr(agenda_text, "extract_document", lambda *a, **k: ("", []))
    _, _, method = agenda_text.extract_minutes_document(
        b"<html></html>", content_type="text/html", ocr_runner=runner
    )
    assert method == "none"


def test_ocr_can_keep_tesseract_line_breaks(monkeypatch):
    import citypods.agenda_text as agenda_text

    header = "\t".join(
        "level page_num block_num par_num line_num word_num left top width height conf text".split()
    )

    def row(block, line, word, conf, text):
        return f"5\t1\t{block}\t1\t{line}\t{word}\t0\t0\t1\t1\t{conf}\t{text}"

    tsv = "\n".join(
        [
            header,
            row(1, 1, 1, 96, "PRESENT:"),
            row(1, 1, 2, 96, "Ann"),
            row(1, 1, 3, 96, "Lee"),
            row(1, 2, 1, 94, "ABSENT:"),
            row(1, 2, 2, 94, "None"),
        ]
    )

    def fake_run(command, **kwargs):
        stdout = tsv if command[0] == "tesseract" else ""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(agenda_text.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(agenda_text.subprocess, "run", fake_run)
    flat, _ = agenda_text._ocr_pdf_pages(b"%PDF", [1], timeout=30)
    lined, confidence = agenda_text._ocr_pdf_pages(b"%PDF", [1], timeout=30, preserve_lines=True)
    assert flat == "PRESENT: Ann Lee ABSENT: None"
    assert lined == "PRESENT: Ann Lee\nABSENT: None"
    assert confidence == pytest.approx(95.2)


def test_prose_roster_checks_a_staff_or_guest_label_before_stripping_it():
    staff = (
        "Chair Ann Lee called the meeting to order. Staff: Jane Doe and Bob Roe were in attendance."
    )
    assert _names(parse_roster(staff)) == ["Ann Lee"]
    guests = (
        "Chair Ann Lee called the meeting to order. Guests Jane Doe and Bob Roe were in attendance."
    )
    assert _names(parse_roster(guests)) == ["Ann Lee"]
    members = (
        "Chair Ann Lee called the meeting to order. Commission Members: Jane Doe and Bob Roe "
        "were in attendance."
    )
    assert _names(parse_roster(members)) == ["Jane Doe", "Bob Roe", "Ann Lee"]
    plain = (
        "Chair Ann Lee called the meeting to order. Commissioners Jane Doe and Bob Roe were in "
        "attendance."
    )
    assert _names(parse_roster(plain)) == ["Jane Doe", "Bob Roe", "Ann Lee"]


def test_roster_does_not_append_an_unrelated_heading_to_a_members_name():
    assert _names(parse_roster("PRESENT: Alice Smith\nPublic Comment\n")) == ["Alice Smith"]
    assert _names(parse_roster("PRESENT: Alice Smith\nNew Business\nABSENT: None")) == [
        "Alice Smith"
    ]


def test_roster_keeps_the_lines_of_a_vertical_attendance_list_separate():
    rows = parse_roster("PRESENT:\nALICE SMITH\nBOB JONES\nCARY LEE\n")
    assert _names(rows) == ["ALICE SMITH", "BOB JONES", "CARY LEE"]


def test_prose_roster_keeps_excused_distinct_from_absent():
    text = (
        "Chair Ann Lee called the meeting to order. Commissioner Bob Roe was excused. "
        "Commissioner Cy Poe was not present. Commissioner Di Moe was absent."
    )
    rows = parse_roster(text)
    assert _names(rows, "excused") == ["Bob Roe"]
    assert _names(rows, "absent") == ["Cy Poe", "Di Moe"]


def test_roster_dedupe_keeps_names_that_differ_only_by_a_diacritic():
    assert _names(parse_roster("PRESENT: José Silva, Jose Silva, José Silva")) == [
        "José Silva",
        "Jose Silva",
    ]
    prose = (
        "Chair Ann Lee called the meeting to order. Commissioners José Silva and Jose Silva "
        "were in attendance."
    )
    assert sorted(_names(parse_roster(prose))) == ["Ann Lee", "Jose Silva", "José Silva"]


def test_roster_only_a_real_empty_attendance_heading_makes_the_next_heading_a_table():
    assert _names(parse_roster("ROLL CALL:\nPRESENT:\nAlice Smith, Bob Jones\n")) == [
        "Alice Smith",
        "Bob Jones",
    ]


def test_prose_roster_does_not_mistake_a_surname_for_a_staff_title():
    text = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith and Mark Manager "
        "were in attendance."
    )
    assert _names(parse_roster(text)) == ["Alice Smith", "Mark Manager", "Ann Lee"]
    staffer = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith, Cy Poe, City "
        "Attorney, were in attendance."
    )
    assert _names(parse_roster(staffer)) == ["Alice Smith", "Ann Lee"]


def test_prose_members_are_read_when_structured_parsing_found_only_staff():
    text = (
        "STAFF PRESENT: Al Noe, City Manager.\n"
        "Chair Ann Lee called the meeting to order at 7:00 p.m. Commissioners Bob Roe and Cy Poe "
        "were in attendance."
    )
    rows = parse_roster(text)
    assert any(row.get("section") == "staff" for row in rows)
    members = [row["name"] for row in rows if row.get("section") != "staff"]
    assert sorted(members) == ["Ann Lee", "Bob Roe", "Cy Poe"]


def test_roster_parsing_stays_fast_with_many_repeated_attendance_headings():
    import time

    text = ("PRESENT: Chair Ann Lee, Bob Roe\nABSENT: None\n" + "Item text. " * 40 + "\n") * 2500
    started = time.monotonic()
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe"]
    assert time.monotonic() - started < 5


def test_prose_roster_does_not_split_a_name_at_an_initial():
    text = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith and Robert J. Van "
        "Dyke were in attendance."
    )
    assert _names(parse_roster(text)) == ["Alice Smith", "Robert J. Van Dyke", "Ann Lee"]
    titled = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith, Mr. Bob Roe and "
        "Cy Poe Jr. were in attendance."
    )
    assert _names(parse_roster(titled)) == ["Alice Smith", "Bob Roe", "Cy Poe Jr", "Ann Lee"]


def test_prose_roster_does_not_enrol_a_staff_titled_entry_as_a_member():
    text = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith and City Attorney "
        "Bob Roe were in attendance."
    )
    assert _names(parse_roster(text)) == ["Alice Smith", "Ann Lee"]
    elected = (
        "Mayor Ann Lee called the meeting to order. City Councilmembers Wayne Cooper and County "
        "Commissioner Jane Doe were in attendance."
    )
    assert _names(parse_roster(elected)) == ["Wayne Cooper", "Jane Doe", "Ann Lee"]


def test_roster_rejects_a_vertical_list_longer_than_the_bound_instead_of_truncating_it():
    from citypods.agenda_text import _MAX_ROSTER_CONTINUATION_LINES

    members = [f"Member{chr(65 + i)} Person" for i in range(_MAX_ROSTER_CONTINUATION_LINES + 3)]
    assert parse_roster("PRESENT:\n" + "\n".join(members) + "\n") == []
    fitting = members[:12]
    assert len(_names(parse_roster("PRESENT:\n" + "\n".join(fitting) + "\n"))) == 12


def test_roster_stops_a_vertical_list_at_the_next_section_heading():
    text = "PRESENT:\nAlice Smith\nBob Jones\nPUBLIC COMMENT\n1. Discussion\n"
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Jones"]
    caps = "PRESENT:\nALICE SMITH\nBOB JONES\nCALL TO ORDER\n"
    assert _names(parse_roster(caps)) == ["ALICE SMITH", "BOB JONES"]
    case_change = "PRESENT:\nAlice Smith\nNEW SECTION HEADING\n"
    assert _names(parse_roster(case_change)) == ["Alice Smith"]
    assert parse_roster("PRESENT:\nPUBLIC COMMENT\n") == []


def test_prose_roster_keeps_semicolon_separated_names():
    text = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith; Bob Roe were "
        "present."
    )
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Roe", "Ann Lee"]


def test_roster_keeps_reading_a_vertical_list_past_a_suffix_period():
    text = "PRESENT:\nAlice Smith Jr.\nBob Jones\nABSENT: None\n"
    assert _names(parse_roster(text)) == ["Alice Smith Jr", "Bob Jones"]
    initial = "PRESENT:\nRobert J.\nBob Jones\n"
    assert "Bob Jones" in _names(parse_roster(initial))


def test_prose_roster_keeps_a_full_name_that_ends_in_a_role_word_after_a_comma():
    text = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith, Mark Manager, and "
        "Bob Roe were present."
    )
    assert _names(parse_roster(text)) == ["Alice Smith", "Mark Manager", "Bob Roe", "Ann Lee"]
    staff = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith, Shane Mize, Parks "
        "Director, and Bob Roe were present."
    )
    assert _names(parse_roster(staff)) == ["Alice Smith", "Bob Roe", "Ann Lee"]
    acronym = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith, Amy Madison, PCDC "
        "Executive Director, and Bob Roe were present."
    )
    assert _names(parse_roster(acronym)) == ["Alice Smith", "Bob Roe", "Ann Lee"]


def test_prose_roster_rejects_a_prefixed_guest_label():
    text = (
        "Chair Ann Lee called the meeting to order. Invited guests Alice Smith and Bob Roe were "
        "in attendance."
    )
    assert _names(parse_roster(text)) == ["Ann Lee"]
    staff = (
        "Chair Ann Lee called the meeting to order. City staff Alice Smith and Bob Roe were in "
        "attendance."
    )
    assert _names(parse_roster(staff)) == ["Ann Lee"]


def test_prose_roster_drops_a_leading_department_title():
    text = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith and Parks Director "
        "Bob Roe were present."
    )
    assert _names(parse_roster(text)) == ["Alice Smith", "Ann Lee"]


def test_roster_reads_an_all_caps_list_that_continues_after_a_comma():
    text = "PRESENT: ALICE SMITH,\nBOB JONES, CAROL BROWN\nABSENT: NONE\n"
    assert _names(parse_roster(text)) == ["ALICE SMITH", "BOB JONES", "CAROL BROWN"]


def test_roster_ignores_printed_line_numbers_on_a_vertical_list():
    text = "10 PRESENT:\n11 Alice Smith\n12 Bob Jones\n13 ABSENT: None\n"
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Jones"]


def test_roster_rejects_a_vertical_list_cut_off_by_the_lookahead_limit():
    from citypods.agenda_text import _HEADING_LOOKAHEAD_CHARS

    clipped = (
        "PRESENT:\n" + " " * (_HEADING_LOOKAHEAD_CHARS - 4) + "Alice Smith\nBob Jones\n" + "x" * 50
    )
    assert parse_roster(clipped) == []
    short = "PRESENT:\nAlice Smith\nBob Jones\n"
    assert _names(parse_roster(short)) == ["Alice Smith", "Bob Jones"]


def test_roster_splits_an_ampersand_between_wrapped_names():
    assert _names(parse_roster("PRESENT: Alice Smith &\nBob Jones\nABSENT: None\n")) == [
        "Alice Smith",
        "Bob Jones",
    ]


def test_prose_roster_does_not_infer_membership_from_presence_alone():
    visitors = (
        "Chair Ann Lee called the meeting to order. Jane Doe and Bob Roe were present to give "
        "public comment."
    )
    assert _names(parse_roster(visitors)) == ["Ann Lee"]
    untitled = "Chair Ann Lee called the meeting to order. Jane Doe and Bob Roe were in attendance."
    assert _names(parse_roster(untitled)) == ["Ann Lee"]
    members = (
        "Chair Ann Lee called the meeting to order. Commissioners Jane Doe and Bob Roe were "
        "present."
    )
    assert _names(parse_roster(members)) == ["Jane Doe", "Bob Roe", "Ann Lee"]


def test_roster_keeps_reading_after_a_members_initial():
    text = "PRESENT: Council Member Robert J.\nSmith, Alice Brown\nABSENT: None\n"
    assert _names(parse_roster(text)) == ["Robert J. Smith", "Alice Brown"]


def test_roster_rejects_the_whole_heading_when_a_wrapped_list_is_truncated():
    from citypods.agenda_text import _MAX_ROSTER_CONTINUATION_LINES

    lines = [f"Member{chr(65 + i)} Person," for i in range(_MAX_ROSTER_CONTINUATION_LINES + 2)]
    assert parse_roster("PRESENT: Alice Smith,\n" + "\n".join(lines) + "\n") == []


def test_minutes_ocr_runs_when_the_only_selectable_text_is_a_repeated_page_header(monkeypatch):
    import citypods.agenda_text as agenda_text

    header = "City Council Meeting Minutes - Regular Meeting\n" * 8
    monkeypatch.setattr(agenda_text, "extract_document", lambda *a, **k: (header, []))
    monkeypatch.setattr(agenda_text, "_pdf_page_count", lambda content: 8)
    assert agenda_text._alpha_chars(header) >= agenda_text.OCR_MIN_ALPHA_CHARS  # clears the floor

    def runner(content, pages, *, timeout, preserve_lines):
        return "PRESENT: Mayor Ann Lee, Bob Roe\n" + "Minutes of the regular meeting. " * 20, 95.0

    text, _, method = agenda_text.extract_minutes_document(
        _SCANNED_PDF, content_type="application/pdf", ocr_runner=runner
    )
    assert method == "ocr" and text.startswith("PRESENT:")


def test_minutes_text_sparseness_uses_pages_and_repeated_lines():
    from citypods.agenda_text import minutes_text_is_sparse

    real = "The council discussed the budget and approved the consent agenda items. " * 40
    assert not minutes_text_is_sparse(real, 3)
    assert minutes_text_is_sparse(real, 40)  # a page or two of text spread over 40 pages
    assert minutes_text_is_sparse("City Council Minutes\n" * 20 + "x" * 10)
    assert minutes_text_is_sparse("City Council Minutes\nPage 1")


def test_roster_stops_a_vertical_list_at_a_standalone_none():
    assert parse_roster("PRESENT:\nNone\nMotion Carried\n") == []
    assert _names(parse_roster("PRESENT:\nAlice Smith\nNone\nMotion Carried\n")) == ["Alice Smith"]
    assert _names(parse_roster("PRESENT:\nAlice Smith\nBob Jones\n")) == [
        "Alice Smith",
        "Bob Jones",
    ]


def test_roster_evidence_for_a_vertical_list_includes_the_source_lines():
    rows = parse_roster("PRESENT:\nAlice Smith\nBob Jones\nPUBLIC COMMENT\n")
    assert [row["name"] for row in rows] == ["Alice Smith", "Bob Jones"]
    assert all("Alice Smith" in row["evidence"] and "Bob Jones" in row["evidence"] for row in rows)
    assert all("PUBLIC COMMENT" not in row["evidence"] for row in rows)
    inline = parse_roster("PRESENT: Alice Smith, Bob Jones\nABSENT: None\n")
    assert inline[0]["evidence"] == "PRESENT: Alice Smith, Bob Jones"


def test_prose_window_anchors_on_a_real_call_to_order():
    front = "A motion to order supplies was filed. " + "Background item text. " * 150
    text = (
        front
        + "Chair Ann Lee called the meeting to order at 7:00pm. Commissioners Bob Roe and Cy Poe "
        "were in attendance."
    )
    assert _names(parse_roster(text)) == ["Bob Roe", "Cy Poe", "Ann Lee"]
    heading = "Call to Order1. Chair Ann Lee opened it. Commissioners Bob Roe were in attendance."
    assert "Bob Roe" in _names(parse_roster(heading))


def test_prose_roster_checks_a_guest_label_that_encloses_a_qualified_list():
    text = (
        "Chair Ann Lee called the meeting to order. Guests: Commissioners in attendance: Jane "
        "Doe and Bob Roe."
    )
    assert _names(parse_roster(text)) == ["Ann Lee"]
    plain = (
        "Chair Ann Lee called the meeting to order. Commissioners in attendance: Jane Doe and "
        "Bob Roe."
    )
    assert sorted(_names(parse_roster(plain))) == ["Ann Lee", "Bob Roe", "Jane Doe"]


def test_minutes_ocr_keeps_a_native_roster_the_scan_body_missed(monkeypatch):
    import citypods.agenda_text as agenda_text

    monkeypatch.setattr(
        agenda_text, "extract_document", lambda *a, **k: ("PRESENT: Mayor Ann Lee, Bob Roe", [])
    )
    monkeypatch.setattr(agenda_text, "_pdf_page_count", lambda content: 3)

    def runner(content, pages, *, timeout, preserve_lines):
        return "Minutes of the regular meeting. " * 30, 95.0

    text, _, method = agenda_text.extract_minutes_document(
        _SCANNED_PDF, content_type="application/pdf", ocr_runner=runner
    )
    # OCR missed the attendance line, so the text layer wins; the sources are never joined.
    assert (text, method) == ("PRESENT: Mayor Ann Lee, Bob Roe", "native")
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe"]


def test_structured_roster_does_not_enrol_a_staff_titled_entry_under_a_member_heading():
    text = "PRESENT:\nAlice Smith\nCity Attorney Bob Roe\nABSENT: None\n"
    assert _names(parse_roster(text)) == ["Alice Smith"]
    inline = "PRESENT: Alice Smith, Deputy City Manager Cy Poe, Di Moe\n"
    assert _names(parse_roster(inline)) == ["Alice Smith", "Di Moe"]
    staff = "ALSO PRESENT: City Attorney Bob Roe\n"
    assert [r["name"] for r in parse_roster(staff) if r.get("section") == "staff"] == ["Bob Roe"]


def test_an_all_caps_given_name_is_not_a_staff_acronym():
    text = (
        "Chair Ann Lee called the meeting to order. Commissioners ALICE SMITH, MARK MANAGER, and "
        "BOB ROE were present."
    )
    assert _names(parse_roster(text)) == ["ALICE SMITH", "MARK MANAGER", "BOB ROE", "Ann Lee"]


def test_roster_keeps_reading_an_all_caps_line_after_a_comma_in_a_mixed_case_list():
    text = "PRESENT:\nAlice Smith,\nBOB JONES, CAROL BROWN\nABSENT: None\n"
    assert _names(parse_roster(text)) == ["Alice Smith", "BOB JONES", "CAROL BROWN"]


def test_a_boards_own_secretary_is_a_member_but_a_city_secretary_is_staff():
    text = (
        "ABSENT: Chair Ann Lee, Secretary Thomas Plock, Bob Roe\n"
        "PRESENT: City Secretary Di Moe, Cy Poe\n"
    )
    rows = parse_roster(text)
    assert _names(rows, "absent") == ["Ann Lee", "Thomas Plock", "Bob Roe"]
    assert _names(rows) == ["Cy Poe"]


def test_minutes_ocr_keeps_a_native_member_roster_when_ocr_finds_only_staff(monkeypatch):
    import citypods.agenda_text as agenda_text

    monkeypatch.setattr(
        agenda_text, "extract_document", lambda *a, **k: ("PRESENT: Mayor Ann Lee, Bob Roe", [])
    )
    monkeypatch.setattr(agenda_text, "_pdf_page_count", lambda content: 3)

    def runner(content, pages, *, timeout, preserve_lines):
        return "STAFF PRESENT: Jane Doe\n" + "Minutes of the regular meeting. " * 30, 95.0

    text, _, method = agenda_text.extract_minutes_document(
        _SCANNED_PDF, content_type="application/pdf", ocr_runner=runner
    )
    assert method == "native"
    members = [r["name"] for r in parse_roster(text) if r.get("section") != "staff"]
    assert members == ["Ann Lee", "Bob Roe"]


def test_a_cached_extract_below_the_cached_floor_is_sparse_but_a_fresh_one_may_not_be():
    from citypods.agenda_text import minutes_text_is_sparse

    one_text_page = "The council discussed the budget and approved the consent agenda. " * 5
    assert not minutes_text_is_sparse(one_text_page, 1)  # a real one-page document
    assert minutes_text_is_sparse(one_text_page, 5)  # the same text spread over a 5-page scan
    assert minutes_text_is_sparse(one_text_page, cached=True)  # page count lost: re-fetch
    real = "The council discussed the budget and approved the consent agenda. " * 40
    assert not minutes_text_is_sparse(real, cached=True)


def test_prose_presider_does_not_swallow_the_header_line_above_it():
    text = (
        "City Council Minutes\nMayor Jane Doe called the meeting to order at 7:00pm. "
        "Councilmembers Ann Lee and Bob Roe were in attendance.\n"
    )
    assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe", "Jane Doe"]
    wrapped = (
        "City of Springfield Minutes\nMayor Pro Tem\nKimberly Holiday called the meeting to "
        "order. Councilmembers Ann Lee were in attendance."
    )
    assert "Kimberly Holiday" in _names(parse_roster(wrapped))


def test_roster_does_not_read_a_motion_result_as_a_continued_name():
    text = "PRESENT: Alice Smith,\nMotion Carried.\nABSENT: None\n"
    assert _names(parse_roster(text)) == ["Alice Smith"]
    vertical = "PRESENT:\nAlice Smith\nMotion Carried\n"
    assert _names(parse_roster(vertical)) == ["Alice Smith"]


def test_directors_stay_members_under_an_explicit_member_label():
    text = "Directors Present: Director Alice Smith, Bob Roe\nAlso Present: City Attorney Cy Poe\n"
    rows = parse_roster(text)
    assert [r["name"] for r in rows if r.get("section") == "members"] == ["Alice Smith", "Bob Roe"]
    unlabeled = "PRESENT: City Attorney Cy Poe, Di Moe\n"
    assert _names(parse_roster(unlabeled)) == ["Di Moe"]


def test_minutes_ocr_keeps_native_members_that_ocr_only_partly_recovered(monkeypatch):
    import citypods.agenda_text as agenda_text

    monkeypatch.setattr(
        agenda_text,
        "extract_document",
        lambda *a, **k: ("PRESENT: Alice Smith, Bob Roe", []),
    )
    monkeypatch.setattr(agenda_text, "_pdf_page_count", lambda content: 3)

    def runner(content, pages, *, timeout, preserve_lines):
        return "PRESENT: Alice Smith\n" + "Minutes of the regular meeting. " * 30, 95.0

    text, _, method = agenda_text.extract_minutes_document(
        _SCANNED_PDF, content_type="application/pdf", ocr_runner=runner
    )
    assert (text, method) == ("PRESENT: Alice Smith, Bob Roe", "native")
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Roe"]


def test_roster_stops_a_member_list_at_an_explicit_staff_label():
    text = "PRESENT: Alice Smith,\nStaff: Jane Doe\nABSENT: None\n"
    assert _names(parse_roster(text)) == ["Alice Smith"]
    vertical = "PRESENT:\nAlice Smith\nBob Jones\nAlso present: Jane Doe, Clerk\n"
    members = [r["name"] for r in parse_roster(vertical) if r.get("section") != "staff"]
    assert members == ["Alice Smith", "Bob Jones"]  # Jane Doe is read, but as staff
    guests = "PRESENT: Alice Smith,\nGuests: Jane Doe\n"
    assert _names(parse_roster(guests)) == ["Alice Smith"]


def test_minutes_ocr_keeps_the_native_text_when_ocr_reads_opposite_statuses(monkeypatch):
    import citypods.agenda_text as agenda_text

    native = "PRESENT: Alice Smith\nABSENT: Bob Jones"
    monkeypatch.setattr(agenda_text, "extract_document", lambda *a, **k: (native, []))
    monkeypatch.setattr(agenda_text, "_pdf_page_count", lambda content: 3)

    def runner(content, pages, *, timeout, preserve_lines):
        return "PRESENT: Bob Jones\nABSENT: Alice Smith\n" + "Minutes of the meeting. " * 40, 95.0

    text, _, method = agenda_text.extract_minutes_document(
        _SCANNED_PDF, content_type="application/pdf", ocr_runner=runner
    )
    assert (text, method) == (native, "native")
    assert {(r["name"], r["status"]) for r in parse_roster(text)} == {
        ("Alice Smith", "present"),
        ("Bob Jones", "absent"),
    }


def test_minutes_ocr_keeps_a_native_vote_line_ocr_missed(monkeypatch):
    import citypods.agenda_text as agenda_text

    native = "Present: Alice Smith, Bob Jones\nVote: Yes: Alice Smith; No: Bob Jones"
    monkeypatch.setattr(agenda_text, "extract_document", lambda *a, **k: (native, []))
    monkeypatch.setattr(agenda_text, "_pdf_page_count", lambda content: 3)

    def runner(content, pages, *, timeout, preserve_lines):
        return "Present: Alice Smith, Bob Jones\n" + "Minutes of the meeting. " * 40, 95.0

    text, _, method = agenda_text.extract_minutes_document(
        _SCANNED_PDF, content_type="application/pdf", ocr_runner=runner
    )
    assert (text, method) == (native, "native")
    votes = {(v["member"], v["value"]) for v in agenda_text.parse_votes(text)}
    assert ("Alice Smith", "yes") in votes and ("Bob Jones", "no") in votes


def test_a_structured_absence_does_not_hide_prose_that_names_who_was_present():
    text = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith and Jane Doe were "
        "present.\nABSENT: Bob Jones\n"
    )
    rows = parse_roster(text)
    assert sorted(_names(rows)) == ["Alice Smith", "Ann Lee", "Jane Doe"]
    assert _names(rows, "absent") == ["Bob Jones"]


def test_a_structured_list_stays_authoritative_for_the_statuses_it_covers():
    text = (
        "Chair Ann Lee called the meeting to order. Commissioners Alice Smith and Minutes "
        "Planning were present.\nPRESENT: Alice Smith, Bob Jones\n"
    )
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Jones"]


def test_an_all_caps_heading_before_a_numbered_item_is_not_a_member():
    text = "PRESENT:\nALICE SMITH\nFINANCIAL UPDATE\n1. Discussion\n"
    rows = parse_roster(text)
    assert _names(rows) == ["ALICE SMITH"]
    assert "FINANCIAL UPDATE" not in rows[0]["evidence"]


def test_minutes_ocr_runs_when_the_text_layer_states_no_members_or_votes(monkeypatch):
    import citypods.agenda_text as agenda_text

    native = "STAFF PRESENT: Jane Doe, City Clerk"  # staff only: no member roll call, no vote
    monkeypatch.setattr(agenda_text, "extract_document", lambda *a, **k: (native, []))
    monkeypatch.setattr(agenda_text, "_pdf_page_count", lambda content: 3)
    body = "PRESENT: Alice Smith, Bob Jones\n" + "Minutes of the meeting. " * 40

    text, _, method = agenda_text.extract_minutes_document(
        _SCANNED_PDF,
        content_type="application/pdf",
        ocr_runner=lambda *a, **k: (body, 95.0),
    )
    assert (text, method) == (body, "ocr")


def test_minutes_ocr_does_not_run_when_the_text_layer_already_states_members_or_votes(
    monkeypatch,
):
    import citypods.agenda_text as agenda_text

    def runner(*args, **kwargs):
        raise AssertionError("OCR must not run: the text layer already states the roll call")

    monkeypatch.setattr(agenda_text, "_pdf_page_count", lambda content: 3)
    for native in (
        "PRESENT: Alice Smith, Bob Jones",
        "Present: Alice Smith, Bob Jones\nVote: Yes: Alice Smith; No: Bob Jones",
        "Vote: Yes: Alice Smith; No: Bob Jones",
    ):
        monkeypatch.setattr(
            agenda_text, "extract_document", lambda *a, native=native, **k: (native, [])
        )
        text, _, method = agenda_text.extract_minutes_document(
            _SCANNED_PDF, content_type="application/pdf", ocr_runner=runner
        )
        assert (text, method) == (native, "native")


def test_prose_roster_ignores_attendance_at_a_previous_meeting():
    text = (
        "Chair Ann Lee called the meeting to order. Commissioner Bob Jones was absent from the "
        "previous meeting. Commissioners Cy Poe and Di Moe were present at the last meeting. "
        "Commissioners Ed Foe and Flo Roe were in attendance."
    )
    rows = parse_roster(text)
    assert sorted(_names(rows)) == ["Ann Lee", "Ed Foe", "Flo Roe"]
    assert _names(rows, "absent") == []


def test_roster_does_not_extend_a_complete_inline_list_from_a_heading_with_a_comma():
    text = "PRESENT: Alice Smith, Bob Jones\nBudget, Finance and Policy\nABSENT: None\n"
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Jones"]
    wrapped = "PRESENT: Mayor Ann Lee and Council Members Keely\nBriggs, Jesse Davis\n"
    assert _names(parse_roster(wrapped)) == ["Ann Lee", "Keely Briggs", "Jesse Davis"]


def test_structured_roster_drops_a_name_followed_by_a_staff_title():
    text = "PRESENT: Alice Smith, Jane Doe, City Attorney, Bob Jones\n"
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Jones"]
    vertical = "PRESENT:\nAlice Smith\nJane Doe, City Attorney\n"
    assert _names(parse_roster(vertical)) == ["Alice Smith"]
    staff = "ALSO PRESENT: Jane Doe, City Attorney\n"
    assert [r["name"] for r in parse_roster(staff) if r.get("section") == "staff"] == ["Jane Doe"]


def test_roster_parsing_is_fast_on_a_long_document_with_many_attendance_cues():
    import time

    sentence = "The council reviewed the item and Mayor Ann Lee and Bob Roe were in attendance. "
    text = "Mayor Ann Lee called the meeting to order at 7:00pm. " + sentence * 4 + "x. " * 4000
    text = "PRESENT: Mayor Ann Lee, Bob Roe\n" + text + ("Item text. " * 40 + "\n") * 1500
    started = time.monotonic()
    for _ in range(5):
        parse_roster(text)
    assert time.monotonic() - started < 3  # about 1 ms a document in practice


def test_an_aggregate_vote_tally_does_not_suppress_ocr(monkeypatch):
    import citypods.agenda_text as agenda_text

    monkeypatch.setattr(
        agenda_text, "extract_document", lambda *a, **k: ("Vote: Yes: 5; No: 0", [])
    )
    monkeypatch.setattr(agenda_text, "_pdf_page_count", lambda content: 3)
    body = "PRESENT: Alice Smith, Bob Jones\n" + "Minutes of the meeting. " * 40
    text, _, method = agenda_text.extract_minutes_document(
        _SCANNED_PDF, content_type="application/pdf", ocr_runner=lambda *a, **k: (body, 95.0)
    )
    assert (text, method) == (body, "ocr")
    assert agenda_text.states_members_or_votes("Vote: Yes: Alice Smith; No: Bob Jones")
    assert not agenda_text.states_members_or_votes("Vote: Yes: 5; No: 0")


def test_a_page_header_does_not_make_a_guest_list_look_like_members():
    text = (
        "Chair Ann Lee called the meeting to order.\nCity Council Minutes\nInvited guests Jane Doe "
        "and Bob Roe were in attendance."
    )
    assert _names(parse_roster(text)) == ["Ann Lee"]


def test_roster_keeps_a_two_word_all_caps_name_but_stops_at_a_heading():
    text = "PRESENT:\nAlice Smith\nBOB JONES\nABSENT: None\n"
    assert _names(parse_roster(text)) == ["Alice Smith", "BOB JONES"]
    heading = "PRESENT:\nAlice Smith\nNEW SECTION HEADING\n"
    assert _names(parse_roster(heading)) == ["Alice Smith"]


def test_staff_titles_under_an_explicit_member_heading_are_dropped_but_its_own_office_stays():
    text = "Council Members Present: Alice Smith, City Attorney Bob Roe\n"
    assert _names(parse_roster(text)) == ["Alice Smith"]
    directors = "Directors Present: Director Alice Smith, Bob Roe\n"
    assert _names(parse_roster(directors)) == ["Alice Smith", "Bob Roe"]


def test_roster_repairs_titles_a_scan_split_at_a_stray_space():
    text = (
        "PRESENT: Council Me mber Johnson, Counci l Member Briggs, Pro Te m Gregory, "
        "Mayor Pro Te rn Meltzer, Alice Smith\nABSENT: None\n"
    )
    assert _names(parse_roster(text)) == ["Johnson", "Briggs", "Gregory", "Meltzer", "Alice Smith"]


def test_roster_does_not_read_staff_acronyms_as_members():
    text = "PRESENT: Mario Canizares, ACM, Mark Nelson, Todd Estes, CIP, Keely Briggs\n"
    assert _names(parse_roster(text)) == [
        "Mario Canizares",
        "Mark Nelson",
        "Todd Estes",
        "Keely Briggs",
    ]


def test_roster_repairs_titles_a_scan_broke_mid_word_and_alternate_prefixes():
    text = (
        "PRESENT: Ma yor Pro Tem Kamp, Pr o Tem Gregory, C ouncil Member Duff, Pro-Tem Ryan, "
        "Alternate Member David Zoltner, Alice Smith\nABSENT: None\n"
    )
    assert _names(parse_roster(text)) == [
        "Kamp",
        "Gregory",
        "Duff",
        "Ryan",
        "David Zoltner",
        "Alice Smith",
    ]


def test_roster_drops_two_offices_joined_by_a_slash():
    text = "PRESENT: Alice Smith, Engineering Director/City Engineer, Bob Roe\n"
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Roe"]


def test_roster_keeps_a_member_whose_entry_carries_a_slash_note():
    text = "PRESENT: Alice Smith, Erin Carney (previously Erin Carter/ex-officio), Bob Roe\n"
    assert _names(parse_roster(text)) == ["Alice Smith", "Erin Carney", "Bob Roe"]


def test_roster_drops_an_attendance_note_in_parentheses_from_the_name():
    text = (
        "PRESENT: Alice Smith (via phone), Mayor Pro Tem Kamp (remote), Bob Roe (arrived 6:15), "
        "Dana Lee (Chair), Joe Public (late\n"
    )
    assert _names(parse_roster(text)) == [
        "Alice Smith",
        "Kamp",
        "Bob Roe",
        "Dana Lee",
        "Joe Public",
    ]


def test_roster_keeps_surnames_that_spell_a_staff_acronym():
    text = "PRESENT: Alice Cao, Cao, Bob Pio, Pio, CAO, Keely Briggs\n"
    assert _names(parse_roster(text)) == ["Alice Cao", "Cao", "Bob Pio", "Pio", "Keely Briggs"]


def test_roster_does_not_read_an_ordinary_name_as_a_split_title():
    text = "PRESENT: Al Derman, Ma yor Pro Tem Kamp, Alice Smith\n"
    assert _names(parse_roster(text)) == ["Al Derman", "Kamp", "Alice Smith"]


def test_roster_keeps_a_comma_inside_a_parenthetical_note_out_of_the_members():
    text = "PRESENT: Alice Smith (remote, via Zoom), Bob Roe\n"
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Roe"]


def test_roster_strips_a_plural_title_a_scan_split():
    text = "PRESENT: Council Me mbers Johnson, Alice Smith\n"
    assert _names(parse_roster(text)) == ["Johnson", "Alice Smith"]


def test_roster_closes_up_a_parenthetical_nickname_inside_a_name():
    text = "PRESENT: Robert (Bob) Smith, Alice Jones (via phone)  Dana Lee\n"
    assert _names(parse_roster(text)) == ["Robert Smith", "Alice Jones", "Dana Lee"]


def test_ocr_probe_is_compared_with_the_native_text_of_the_same_pages(monkeypatch):
    """#2779: a long native agenda flagged only for repeated lines (a roster or exhibit list
    printed per item) was compared in full against an OCR probe of three pages, so it could never
    reach the similarity threshold and was withheld."""
    import citypods.agenda_text as agenda_text

    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    monkeypatch.setattr(agenda_text, "_repeated_line_ratio", lambda _text: 0.9)
    monkeypatch.setattr(agenda_text, "_ocr_page_numbers", lambda _count: [1])
    page_one = agenda_text._pdf_pages_text(content, [1], 3)
    full_native, _ = agenda_text.extract_document(content, content_type="application/pdf")
    assert page_one and len(page_one) * 2 < len(full_native)
    calls = []

    def ocr(_content, pages, *, timeout, preserve_lines=False):
        calls.append(pages)
        return page_one, 92.0

    assessment, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://example.test/agenda.pdf",
        ocr_runner=ocr,
    )
    assert assessment.status == "accepted"
    assert assessment.method == "native"
    assert assessment.reason == "native-ocr-agreement"
    assert assessment.native_ocr_similarity > 0.9
    assert calls == [[1]]


def test_pages_text_is_empty_when_the_probe_covers_the_whole_document():
    import citypods.agenda_text as agenda_text

    content = (FIXTURES / "arlington_pz_2021_01_20_agenda.pdf").read_bytes()
    assert agenda_text._pdf_pages_text(content, [1, 2, 3], 3) == ""
    assert agenda_text._pdf_pages_text(b"not a pdf", [1], 3) == ""


def test_scanned_agenda_with_a_sparse_text_layer_is_read_by_ocr():
    """#2779: a Xerox scan whose capture layer holds 149 letters. OCR read the whole agenda, but
    it came back as one line per page, so the line-anchored item numbers and titles scored lower
    than the scrap of native text and the OCR could never count as materially better."""
    content = (FIXTURES / "dallas_public_safety_2015_11_09_scanned_agenda.pdf").read_bytes()
    ocr_text = (FIXTURES / "dallas_public_safety_2015_11_09_scanned_agenda.ocr.txt").read_text()
    calls = []

    def ocr(_content, pages, *, timeout, preserve_lines=False):
        calls.append(preserve_lines)
        return (ocr_text if preserve_lines else " ".join(ocr_text.split())), 89.7

    assessment, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://dallastx.new.swagit.com/videos/202973/agenda",
        ocr_runner=ocr,
    )
    assert assessment.status == "accepted"
    assert assessment.reason == "ocr-materially-better"
    assert "1. Approval of Minutes" in assessment.text
    assert calls == [True, True]


def test_quorum_notice_with_no_action_is_accepted_as_a_short_notice():
    """#2779: Austin posts a one-page notice when a quorum attends a forum or community meeting;
    it has no numbered items, so it scored zero and was withheld as ambiguous."""
    content = (FIXTURES / "austin_council_discussion_2019_10_30_quorum_notice.pdf").read_bytes()

    def ocr(*_args, **_kwargs):
        raise AssertionError("a short notice needs no OCR")

    assessment, _ = assess_agenda_document(
        content,
        content_type="application/pdf",
        source_url="https://austintx.new.swagit.com/videos/45797/agenda",
        ocr_runner=ocr,
    )
    assert assessment.status == "accepted"
    assert assessment.eligibility == "notice"
    assert assessment.reason == "short-notice"
    assert "No action will be taken" in assessment.text


def test_a_long_agenda_saying_no_action_is_not_a_short_notice():
    text = "AGENDA\n" + "\n".join(f"{n}. Item number {n} for discussion" for n in range(1, 60))
    text += "\nA quorum of Council members may be present. No action will be taken."
    assert classify_agenda_text(text) == "complete"


def test_short_agenda_with_items_saying_no_action_stays_an_agenda():
    # CodeRabbit on #2779: the phrase can qualify one part of a real agenda.
    text = (
        "CITY COUNCIL AGENDA\n1. Approve the fiscal year budget amendment\n"
        "2. Executive session. No action will be taken in executive session.\n"
    )
    assert classify_agenda_text(text) == "complete"
    assert (
        classify_agenda_text(
            "COUNCIL DISCUSSION\nForum 7:00 PM\nA quorum of Council members may be present. "
            "No action will be taken."
        )
        == "short-notice"
    )


# --- #2782: attendance shapes found by the roster-quality audit -------------------------------


def test_roster_reads_a_titled_member_per_line_after_a_to_wit_heading():
    """Arlington: one titled member per line under "... members present, to-wit:", then staff."""
    text = (
        "The City Council convened in Regular Session, with the meeting being open to the public,"
        " with the following members present, to-wit:\n"
        "Mayor A. Lee\nMayor Pro Tempore B. Roe\nCouncilmember A. Poe\nCouncilmember D. Moe\n"
        "Trey Doe, City Manager\nMolly Roe, City Attorney\n"
        "I)\nCALL TO ORDER\nMayor A. Lee called the meeting to order at 6:30 p.m.\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == ["A. Lee", "B. Roe", "A. Poe", "D. Moe"]
    assert {row["section"] for row in rows} == {"members"}


def test_roster_reads_absent_names_below_a_to_wit_block_without_reading_the_outline():
    text = (
        "with the following members present, to-wit:\n"
        "Chairperson Lee\nCommissioner Roe\nCommissioner Poe\n"
        "ABSENT:\nCommissioner Moe\nI)\nCALL TO ORDER\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == ["Lee", "Roe", "Poe"]
    assert _names(rows, "absent") == ["Moe"]


def test_roster_reads_a_titled_block_under_a_bare_present_heading():
    """Fort Worth: a "Present" (or "Present:") line, then "Council Member X, District N" lines."""
    for heading in ("Present", "Present:\n"):
        text = (
            f"REGULAR CITY COUNCIL MEETING\n{heading}\n"
            "Mayor Ann Lee\nMayor Pro tem Bob Roe, District 8\n"
            "Council Member Cy Poe, District 2\nCouncil Member Elect\n"
            "Staff Present\nDi Moe, City Manager\nI.\nCALL TO ORDER\n"
        )
        assert _names(parse_roster(text)) == ["Ann Lee", "Bob Roe", "Cy Poe"]


def test_roster_keeps_the_presider_a_titled_list_omits():
    """A member attending virtually is named in a sentence, not the list; the presider cue
    still names them."""
    text = (
        "with the following members present, to-wit:\n"
        "Councilmember B. Roe\nCouncilmember C. Poe\n"
        "Mayor A. Lee attended the meeting virtually.\nCALL TO ORDER\n"
        "Mayor A. Lee called the meeting to order at 6:30 p.m.\n"
    )
    assert _names(parse_roster(text)) == ["B. Roe", "C. Poe", "A. Lee"]


def test_roster_ignores_one_titled_sentence_after_a_present_heading():
    text = "Present\nMayor Ann Lee welcomed everyone.\nCALL TO ORDER\n"
    assert parse_roster(text) == []


def test_roster_reads_a_waco_agenda_cover_roster_with_name_then_title():
    text = (
        "City of Waco Page 1 Updated 8/1/2025 2:45 PM\n"
        "Jim Holmes – Mayor\n\n"
        "Andrea J. Barefield – Mayor Pro Tem, District I\n\n"
        "Isabel Lozano – Council Member, District II\n\n"
        "Docusign Envelope ID: 32D85F86\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == ["Jim Holmes", "Andrea J. Barefield", "Isabel Lozano"]
    assert {row["section"] for row in rows} == {"members"}


def test_roster_reads_an_austin_agenda_cover_roster_with_title_first():
    text = (
        "Thursday, December 3, 2026\n"
        "Mayor Kirk Watson\n"
        "Mayor Pro Tem José ''Chito'' Vela, District 4\n"
        "Council Member Natasha Harper-Madison, District 1\n"
        "The City Council will convene at 10:00 AM\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == ["Kirk Watson", "José ''Chito'' Vela", "Natasha Harper-Madison"]
    assert {row["section"] for row in rows} == {"members"}


def test_roster_does_not_treat_an_attendance_block_as_an_agenda_cover_roster():
    text = (
        "Present\n"
        "Mayor Ann Lee\n"
        "Council Member Bob Roe, District 1\n"
        "Absent\n"
        "Council Member Cy Poe, District 2\n"
        "Council Member Di Moe, District 3\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "Bob Roe"]
    assert _names(rows, "absent") == ["Cy Poe", "Di Moe"]


def test_roster_reads_a_waco_iqm2_attendee_table_and_keeps_the_table_status():
    text = (
        "CALL TO ORDER\n"
        "Attendee Name Organization Title Status Arrived\n"
        "Jim Holmes City of Waco Mayor Present\n"
        "Andrea Barefield City of Waco Mayor Pro Tem, District I Absent\n"
        "Isabel Lozano City of Waco Council Member, District II Present\n"
        "Darius Ewing City of Waco Council Member, District IV Present\n"
        "Sam Jones Travis County Council Member Present\n"
        "Sarah Staff City of Waco City Manager Present\n"
        "Pat Doe Waco ISD Council Member Present\n"
        "WORK SESSION\n"
        "ABSENT: Barefield, Ewing\n"
    )
    rows = parse_roster(text)
    assert [(row["name"], row["status"]) for row in rows] == [
        ("Jim Holmes", "present"),
        ("Andrea Barefield", "absent"),
        ("Isabel Lozano", "present"),
        ("Darius Ewing", "present"),
        ("Sam Jones", "present"),
    ]
    assert {row["section"] for row in rows} == {"members"}


def test_prose_roster_reads_pflugerville_absent_and_late_join_sentences():
    text = (
        "Mayor Doug Weiss called the meeting to order at 6:04pm. Mayor Pro Tem Kimberly "
        "Holiday and Councilmembers Rudy Metayer, Melody Ryan, and David Rogers were in "
        "attendance. Councilmember Jonathan Coffman joined the meeting at 6:13pm. "
        "Councilmember Ceasar Ruiz was not in attendance.\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == [
        "Kimberly Holiday",
        "Rudy Metayer",
        "Melody Ryan",
        "David Rogers",
        "Jonathan Coffman",
        "Doug Weiss",
    ]
    assert _names(rows, "absent") == ["Ceasar Ruiz"]


def test_roster_reads_a_travis_county_vertical_agenda_roster():
    text = (
        "TRAVIS COUNTY\nCOMMISSIONERS COURT\n"
        "Andy Brown\nCounty Judge\n"
        "Jeffrey W. Travillion, Sr.\nCommissioner\nPrecinct 1\n"
        "Brigid Shea\nCommissioner\nPrecinct 2\n"
        "Ann Howard\nCommissioner\nPrecinct 3\n"
        "George Morales III\nCommissioner\nPrecinct 4\n\n"
        "AGENDA\nVOTING SESSION\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == [
        "Andy Brown",
        "Jeffrey W. Travillion, Sr",
        "Brigid Shea",
        "Ann Howard",
        "George Morales III",
    ]
    assert {row["section"] for row in rows} == {"members"}


def test_roster_reads_travis_county_precinct_attendance_and_ignores_vote_absentees():
    text = (
        "Minutes for the Travis County Commissioners Court\n"
        "Present: County Judge Andy Brown\n"
        "Commissioner Precinct 1 Jeffrey Travillion\n"
        "Commissioner Precinct 2 Brigid Shea\n"
        "Commissioner Precinct 3 Ann Howard\n"
        "Commissioner Precinct 4 George Morales\n\n"
        "Consent Motion\n"
        "AYES: Andy Brown, Jeffrey Travillion, Ann Howard, George Morales\n"
        "ABSENT: Brigid Shea\n"
        "AYES: Jeffrey Travillion, Brigid Shea, Ann Howard, George Morales\n"
        "ABSENT: Andy Brown\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == [
        "Andy Brown",
        "Jeffrey Travillion",
        "Brigid Shea",
        "Ann Howard",
        "George Morales",
    ]
    assert _names(rows, "absent") == []


def test_roster_joins_a_staff_title_wrapped_across_a_pdf_line():
    text = (
        "MEMBERS PRESENT: Mayor Ann Lee, Blair Brown.\n"
        "STAFF PRESENT: Barry Sullivan, City Manager; Andrew Holley, Airport\n"
        "Director; Jason James, Assistant Fire Chief.\n"
    )
    rows = parse_roster(text)
    members = [row["name"] for row in rows if row.get("section") != "staff"]
    assert members == ["Ann Lee", "Blair Brown"]
    staff = [row["name"] for row in rows if row.get("section") == "staff"]
    assert staff == ["Barry Sullivan", "Andrew Holley", "Jason James"]


def test_roster_adds_a_late_joiner_who_arrived_for_the_meeting():
    text = (
        "PRESENT: Mayor Ann Lee, Council Member Bob Roe.\n"
        "Council Member Cy Poe arrived for the meeting at 7:05pm.\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "Bob Roe", "Cy Poe"]


def test_roster_reads_a_roll_call_block_as_an_agenda_cover_roster():
    text = "ROLL CALL\nMayor Ann Lee\nCouncil Member Bob Roe, District 1\n"
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "Bob Roe"]


def test_roster_reads_an_agenda_cover_roster_after_a_long_header():
    text = "City of Waco\n" * 160 + "Mayor Ann Lee\nCouncil Member Bob Roe, District 1\n"
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "Bob Roe"]


def test_roster_reads_iqm2_rows_without_an_org_or_comma_district():
    text = (
        "Attendee Name Organization Title Status Arrived\n"
        "Jane Roe Council Member District VI Present\n"
        "John Doe City of Waco Council Member District VII Absent\n"
    )
    rows = parse_roster(text)
    assert [(row["name"], row["status"]) for row in rows] == [
        ("Jane Roe", "present"),
        ("John Doe", "absent"),
    ]


def test_roster_adds_a_late_joiner_listed_absent_at_roll_call():
    text = (
        "PRESENT: Mayor Ann Lee, Council Member Bob Roe.\n"
        "ABSENT: Council Member Cy Poe.\n"
        "Council Member Cy Poe arrived for the meeting at 7:05pm.\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "Bob Roe", "Cy Poe"]
    assert _names(rows, "absent") == ["Cy Poe"]


def test_roster_ignores_vote_absentees_after_a_wrapped_tally():
    text = (
        "PRESENT: County Judge Andy Brown, Commissioner Precinct 2 Brigid Shea.\n"
        "Motion carried.\n"
        "AYES: Andy Brown,\n"
        "Brigid Shea\n"
        "ABSENT: Brigid Shea\n"
    )
    rows = parse_roster(text)
    assert _names(rows, "absent") == []


def test_roster_keeps_a_surname_that_looks_like_a_ward_prefix():
    assert _names(parse_roster("PRESENT: Ward A. Smith\n")) == ["Ward A. Smith"]


def test_roster_separates_an_inline_name_from_a_titled_continuation():
    text = "PRESENT: Alice Smith\nMayor Bob Jones\nABSENT: None\n"
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Jones"]


def test_roster_adds_a_late_joiner_after_a_titled_attendance_block():
    text = (
        "Present\n"
        "Mayor Alice Smith\n"
        "Council Member Bob Jones\n"
        "Call to order.\n"
        "Council Member Carol White joined the meeting at 7:09pm.\n"
    )
    assert _names(parse_roster(text)) == ["Alice Smith", "Bob Jones", "Carol White"]


def test_roster_rejects_an_oversized_single_line_cover_block():
    assert parse_roster("Mayor Ann Lee\n" * 34) == []


def test_roster_rejects_an_oversized_vertical_cover_block():
    assert parse_roster("Ann Lee\nMayor\n" * 34) == []


def test_roster_keeps_a_one_word_surname_that_also_names_a_department():
    text = "PRESENT: Parks, Smith\n"
    assert _names(parse_roster(text)) == ["Parks", "Smith"]


def test_roster_reads_a_denton_arrived_late_member_after_the_roll_call():
    text = (
        "PRESENT: Mayor Pro Tem Nick Stevens and Council Members George Ferrie, Joe Holland, "
        "Jill Jester, and Suzi Rumohr.\n"
        "ARRIVED LATE: Mayor Chris Watts arrived at 2:56 p.m.\n"
        "ABSENT: Jordan Villarreal\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == [
        "Nick Stevens",
        "George Ferrie",
        "Joe Holland",
        "Jill Jester",
        "Suzi Rumohr",
        "Chris Watts",
    ]
    assert _names(rows, "absent") == ["Jordan Villarreal"]


def test_roster_reads_a_board_members_heading_without_a_status_word():
    """Denton: "Board Members:" / "Committee Members:" name who attended, wrapping lines."""
    text = (
        "Board Members:  Chair Ann Lee, Vice Chair Bob Roe, Cy Poe, Di\nMoe and Ed Foe\n\n"
        "Absent:  Fay Goe\n\nEx Officio Member:  Gus Hoe, ACM\n"
    )
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "Bob Roe", "Cy Poe", "Di Moe", "Ed Foe"]
    assert _names(rows, "absent") == ["Fay Goe"]
    committee = (
        "Committee Members: Chair, Mayor Pro-Tem Lee, and Council Member Roe participated in\n"
        "the meeting in-person. Vice-Chair, Council Member Poe was absent.\n"
    )
    assert _names(parse_roster(committee)) == ["Lee", "Roe"]


def test_roster_drops_layout_junk_and_keeps_an_initial_a():
    text = "PRESENT: Mayor Ann Lee, Council Member A. Roe, Cy Poe |\nABSENT: Di Moe |\n"
    rows = parse_roster(text)
    assert _names(rows) == ["Ann Lee", "A. Roe", "Cy Poe"]
    assert _names(rows, "absent") == ["Di Moe"]


def test_roster_reads_nobody_from_a_missing_quorum():
    text = (
        "Planning and Zoning Commission\n5:00 PM 1611 Main Lane Monday, August 3, 2026\n"
        "Worksession\nCall to Order\nA quorum was not present.\nCitizens Communication\n"
    )
    assert parse_roster(text) == []


def test_titled_block_longer_than_the_read_limit_is_rejected():
    # CodeRabbit on #2782: a block cut at the continuation limit would drop a member silently.
    lines = "\n".join(
        f"Councilmember Person{chr(65 + n // 26)}{chr(65 + n % 26)}" for n in range(31)
    )
    rows = parse_roster(f"Present\n{lines}\n\nCall to order")
    assert not [row for row in rows if row["name"].startswith("Person")]


def test_guest_titled_block_is_not_read_as_members():
    text = (
        "Guest council members present, to-wit:\n"
        "Councilmember Ann Visitor\nCouncilmember Bob Caller\n\nStaff"
    )
    assert parse_roster(text) == []


def test_member_heading_with_an_absence_sentence_is_not_read_as_present():
    rows = parse_roster("Board Members: Alice Smith was absent.\n")
    assert all(row["status"] != "present" for row in rows if row["name"] == "Alice Smith")


def test_member_heading_stops_at_the_next_section_heading():
    rows = parse_roster(
        "Board Members: Chair Susan Parker, Vice Chair Brendan Jones\nInvocation\n\nItems"
    )
    names = {row["name"] for row in rows}
    assert "Brendan Jones" in names
    assert not any("Invocation" in name for name in names)


def test_roster_splits_sentence_separated_titled_members_and_rejoins_a_wrapped_line():
    """HLC minutes print "PRESENT: Chair Roy Anderson. Vice-Chair Mary Anderson. Commissioners:
    Linnie" and wrap onto a line-numbered "McAdams, ..." (#2782)."""
    text = (
        "7 Hall, 215 E. McKinney Street , Denton , Texas , at which the following items were "
        "considered:\n"
        "8 PRESENT: Chair Roy Anderson. Vice-Chair Mary Anderson. Commissioners: Linnie \n"
        "9 McAdams, Melody Kohout, Angie Stripling, Evan Stone and Janell Cottam. \n"
        "10 \n"
        "ABSENT: Commissioners : Kady Finley. \n"
    )
    rows = parse_roster(text)
    present = [r["name"] for r in rows if r["status"] == "present"]
    assert present == [
        "Roy Anderson",
        "Mary Anderson",
        "Linnie McAdams",
        "Melody Kohout",
        "Angie Stripling",
        "Evan Stone",
        "Janell Cottam",
    ]


def test_roster_reads_a_bare_member_label_as_present_when_only_absentees_carry_a_status():
    text = (
        "Commissioners: Chair Patrice Lyke, Jim Owen, Daniel Krutka, Henry Jason, Jeff King, and "
        "Clay\nThurmond\n"
        "Commissioners Absent: Melissa Carr\n"
        "Staff Members: Pritam Deshmukh, City Traffic Engineer\n"
    )
    rows = {(r["name"], r["status"]) for r in parse_roster(text)}
    assert ("Patrice Lyke", "present") in rows
    assert ("Clay Thurmond", "present") in rows
    assert ("Melissa Carr", "absent") in rows


def test_roster_leaves_a_bare_member_list_alone_when_a_member_present_line_exists():
    text = "Commissioners: Jane Doe, Bob Roe\nPRESENT: Alice Smith, Carl Jones\nABSENT: Dee Park\n"
    rows = {(r["name"], r["status"]) for r in parse_roster(text)}
    assert rows == {("Alice Smith", "present"), ("Carl Jones", "present"), ("Dee Park", "absent")}


def test_roster_recovers_a_bare_member_list_despite_a_staff_present_line():
    text = (
        "Commissioners: Alice Smith, Bob Jones, Carol Brown\n"
        "Commissioners Absent: Dee Park\n"
        "Staff Present: City Manager Evan Stone\n"
    )
    members = {(r["name"], r["status"]) for r in parse_roster(text) if r.get("section") != "staff"}
    assert {("Alice Smith", "present"), ("Bob Jones", "present")} <= members


def test_roster_keeps_st_inside_a_name_and_a_heading_out_of_a_wrapped_surname():
    rows = parse_roster("PRESENT: Mary St. Clair, John Doe, Jane Roe\n")
    assert "Mary St. Clair" in {r["name"] for r in rows}
    rows = parse_roster("PRESENT: Council Members Cluck, Wolff\nFinance\n\n")
    assert "Wolff Finance" not in {r["name"] for r in rows}


def test_roster_ignores_a_speaker_card_sentence_that_mentions_the_mayor():
    text = (
        "XVI. CITIZEN PRESENTATIONS\n"
        "Ms. Shawna Bateman, 1440 Sierra Springs Drive, Bedford, Texas, completed a citizen "
        "presentation card and was recognized by Mayor Price but was not present in the Council "
        "Chamber.\n"
    )
    assert parse_roster(text) == []


def test_roster_rejects_an_organisation_or_office_as_a_member_name():
    from citypods.agenda_text import _clean_roster_name

    for junk in (
        "Community Services Department",
        "Citizens Development Center",
        "Committee Chairman",
    ):
        assert _clean_roster_name(junk) is None
    assert _clean_roster_name("Mario Canizares") == "Mario Canizares"


def test_agenda_text_cap_accepts_long_documents_without_truncating():
    from citypods.agenda_text import (
        AGENDA_TEXT_MAX_CHARS,
        MAX_TEXT_CHARS,
        assess_agenda_document,
    )

    assert AGENDA_TEXT_MAX_CHARS == 3_000_000
    assert MAX_TEXT_CHARS == 3_000_000
    body = "\n".join(f"{i}. Agenda item {i} discussion and action" for i in range(1, 2500))
    assert len(body) > 50_000
    html = f"<html><body><pre>{body}</pre></body></html>".encode()
    assessment, _links = assess_agenda_document(
        html, content_type="text/html", source_url="https://example.test/agenda"
    )
    assert assessment.status == "accepted"
    assert len(assessment.text) > 50_000
    assert assessment.truncated is False


def test_only_older_extractor_format_rejections_skip_backoff():
    rejected = {"status": "rejected", "reason": "placeholder-or-low-quality-html"}
    assert is_rejected_by_older_extractor(rejected)  # stored before revisions existed
    assert is_rejected_by_older_extractor({"status": "accepted", "last_assessment": rejected})
    current = {**rejected, "extractor_revision": AGENDA_TEXT_EXTRACTOR_REVISION}
    assert not is_rejected_by_older_extractor(current)
    assert not is_rejected_by_older_extractor({**rejected, "reason": "corrupted-native-text"})
    assert not is_rejected_by_older_extractor(None)
    for stored in (rejected, {"status": "accepted", "last_assessment": rejected}):
        consumed = with_extractor_retry_consumed(stored)
        assert not is_rejected_by_older_extractor(consumed)
        assert consumed is not stored and "extractor_revision" not in rejected


@pytest.mark.parametrize(
    "text",
    [
        "No Bid Reading Scheduled The city will not conduct a bid reading today due to the "
        "city-observed holiday.",
        "The commission will not hold a meeting this week.",
    ],
)
def test_holiday_notice_is_a_short_notice_not_a_rejection(text):
    """A publisher's "nothing is happening" notice is the agenda for that date (#3322)."""
    assessment, _ = assess_agenda_document(
        text.encode(), content_type="text/plain", source_url="https://example.com/a.txt"
    )
    assert assessment.status == "accepted"
