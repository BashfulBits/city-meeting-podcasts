"""The absolute chapter-title rubric (GH#2859, review/62 §14)."""

from __future__ import annotations

import pytest

from citypods import chapter_title_rubric as rubric

LINES = [
    "12) COA11-86 1623 Alston Avenue; C / HC",  # 1
    "Applicant/Agent: Willem DeVijlder Fairmount",  # 2
    "Request: front porch steps and brick skirting",  # 3
    "13) COA11-87 2201 Fairmount Avenue",  # 4
    "Informal Reports",  # 5
]
REF = rubric.item_text(LINES, 1)


def _score(title: str, surface: str = "app", **kw) -> dict:
    base = {"reference": REF, "correct": True, "supported": True}
    return rubric.score_title(title, surface=surface, **{**base, **kw})


def test_item_text_stops_at_the_next_outline_marker():
    assert "porch steps" in REF
    assert "2201" not in REF


def test_specific_detailed_readable_fitting_app_title_scores_full_marks():
    s = _score("1623 Alston Avenue porch changes")
    assert s["score"] == 5
    assert {"1623", "alston"} <= set(s["specific_terms"])


def test_ungrounded_title_scores_zero_whatever_else_it_does():
    assert _score("1623 Alston Avenue porch changes", correct=False)["score"] == 0
    assert _score("1623 Alston Avenue porch changes", supported=False)["score"] == 0
    # No anchor to check against is not a failure.
    assert _score("1623 Alston Avenue porch changes", correct=None)["score"] == 5


def test_generic_title_is_not_specific():
    s = _score("Historic Case Review")
    assert not s["specific"] and not s["detailed"]


def test_provider_style_titles_lose_readability():
    long = "12) COA11-86 1623 Alston Avenue; C / HC Applicant/Agent: Willem DeVijlder Fairmount"
    s = _score(long, surface="page")
    assert {"outline_marker", "legal_residue", "unexplained_acronym"} <= set(
        s["readability_issues"]
    )
    assert not s["fits"]
    assert "position_only" in rubric.readability_issues("Item 3B")
    assert "position_only" in rubric.readability_issues("Item C1 (Part 2 of 5)")
    assert "boilerplate_lead" in rubric.readability_issues("Approval of a proclamation")
    assert "all_caps" in rubric.readability_issues("CASE FOR RECONSIDERATION")


@pytest.mark.parametrize(
    ("title", "surface", "fits"),
    [
        # Five words is advice only (review/62 §13.3): 7 words within 45 characters fits.
        ("Front porch changes at 1623 Alston Avenue", "app", True),
        ("1623 Alston Avenue porch changes", "app", True),
        ("x" * 45, "app", True),
        ("x" * 46, "app", False),
        ("x" * 75, "page", True),
        ("x" * 76, "page", False),
    ],
)
def test_surface_limits(title, surface, fits):
    assert rubric.fits(title, surface) is fits


def test_procedural_and_featureless_items_need_only_a_plain_name():
    proc = rubric.score_title(
        "Public Comment",
        surface="page",
        reference="PUBLIC COMMENT",
        correct=True,
        supported=True,
        procedural=True,
    )
    assert proc["score"] == 5
    plain = rubric.score_title(
        "Informal Reports",
        surface="page",
        reference=rubric.item_text(LINES, 5),
        correct=True,
        supported=True,
    )
    assert plain["specific"] and plain["detailed"]


def test_detail_asks_for_no_more_terms_than_the_item_offers():
    s = rubric.score_title(
        "Heliport Update",
        surface="page",
        reference="Heliport Update",
        correct=True,
        supported=True,
    )
    assert s["detailed"]
    thin = _score("Alston Avenue porch work", surface="page")
    rich = _score("Porch steps and brick skirting at 1623 Alston Avenue", surface="page")
    assert len(thin["specific_terms"]) >= 3 and rich["detailed"]
    one = _score("Fairmount Avenue item", surface="page")
    assert one["specific"] and not one["detailed"]


def test_more_than_five_words_is_a_soft_flag_on_the_app_surface_only():
    title = "Front porch changes at 1623 Alston Avenue"
    app = rubric.score_title(
        title, surface="app", reference="porch 1623 Alston Avenue", correct=True, supported=True
    )
    page = rubric.score_title(
        title, surface="page", reference="porch 1623 Alston Avenue", correct=True, supported=True
    )
    assert app["fits"] and app["soft_flags"] == ["over_five_words"]
    assert page["soft_flags"] == []


def test_hyphenated_agenda_names_match_spaced_titles():
    terms = rubric.specific_terms(
        "Courthouse on the Square restoration", "Courthouse-on-the-Square restoration project"
    )
    assert terms == ["courthouse", "restoration", "square"]
