"""Item-window fallback tier (GH#2859, review/62 §14.13)."""

from citypods.chapter_title_window import (
    SHORT_HARD,
    absent_ungrounded,
    build_messages,
    chapter_windows,
    item_window,
    rejected_answer,
    served_titles,
    ungrounded_terms,
    window_failures,
    window_text,
)

AGENDA = """CITY COUNCIL REGULAR MEETING
1. Call to Order
2. Approve a contract with Acme Paving for the
   resurfacing of Elm Street and Oak Avenue
3. Zoning case for 418 Elm Street porch changes

EXECUTIVE SESSION
A. Discuss the appointment of an interim City Manager
   (Section 551.074)
B. Consult with attorney on pending litigation
PUBLIC COMMENT
4. Adjourn"""
LINES = AGENDA.splitlines()


def test_an_item_window_ends_at_the_next_marker_or_blank_line():
    assert item_window(LINES, 3) == (3, 4)
    assert item_window(LINES, 5) == (5, 5)


def test_a_heading_takes_its_marked_sub_items_and_stops_at_the_next_heading():
    start, end = item_window(LINES, 7)
    assert (start, end) == (7, 10)
    assert "interim City Manager" in "\n".join(LINES[start - 1 : end])
    assert "PUBLIC COMMENT" not in "\n".join(LINES[start - 1 : end])


def test_a_window_never_reaches_the_next_chapters_anchor():
    assert item_window(LINES, 7, stop=9) == (7, 8)


def test_chapter_windows_locate_items_and_mark_missing_ones_absent():
    chapters = [
        {"title": "Item 2"},
        {"title": "Executive Session"},
        {"title": "Addendum Item 16"},
    ]
    windows = chapter_windows(AGENDA, chapters)
    assert windows[0]["status"] == "item" and windows[0]["start"] == 3
    assert "Acme Paving" in window_text(AGENDA, windows[0])
    assert windows[1]["status"] == "item" and windows[1]["start"] == 7
    assert windows[2] == {"status": "absent"}
    assert window_text(AGENDA, windows[2]) == ""


def test_the_prompt_carries_each_window_and_never_the_whole_agenda():
    chapters = [{"title": "Item 2"}, {"title": "Addendum Item 16"}]
    messages = build_messages(
        body="City Council",
        published="2026-11-30",
        agenda_text=AGENDA,
        chapters=chapters,
        rows=[("m:0", 0), ("m:1", 1)],
    )
    user = messages[1]["content"]
    assert "Acme Paving" in user
    assert "418 Elm Street" not in user  # item 3 is not either chapter's window
    assert "(missing: the agenda has no line for this chapter)" in user


def test_a_short_title_over_45_characters_is_rejected():
    text = window_text(AGENDA, {"status": "item", "start": 3, "end": 4})
    long = "Acme Paving resurfacing contract for Elm Street and Oak Avenue"
    assert len(long) > SHORT_HARD
    assert "short_overlong" in window_failures(
        {"short_title": long, "standard_title": long}, text, "Item 2"
    )
    ok = {"short_title": "Elm Street resurfacing", "standard_title": "Acme Paving contract"}
    assert window_failures(ok, text, "Item 2") == []


def test_words_the_window_does_not_contain_are_ungrounded():
    text = window_text(AGENDA, {"status": "item", "start": 3, "end": 4})
    assert ungrounded_terms("Resurfacing of Maple Street", text) == ["Maple"]
    assert ungrounded_terms("Elm Street work for 2027", text) == ["2027"]
    # Descriptive words are the model's own: only names and numbers are held to the window.
    assert ungrounded_terms("Elm Street repaving", text) == []
    cand = {"short_title": "Resurfacing of Maple Street", "standard_title": "Maple Street"}
    assert "ungrounded" in window_failures(cand, text, "Item 2")


def test_inflected_forms_of_window_words_count_as_grounded():
    assert ungrounded_terms("Honouring the Riverside Commons", "riverside common") == []
    assert ungrounded_terms("Award for Employees", "recognizing employees") == []
    assert ungrounded_terms("Sheriff asset forfeiture", "the Sheriff's asset forfeiture") == []
    assert ungrounded_terms("FY 2013 program", "Fiscal Year 2013 program") == []
    assert ungrounded_terms("Audit FY2026", "audit for fiscal year 2026") == []
    assert ungrounded_terms("Audit FY2027", "audit for fiscal year 2026") == ["FY2027"]
    assert ungrounded_terms("1700 5th Avenue COA10-03", "COA10-03: 1700 5th Avenue") == []
    assert ungrounded_terms("Fifth floor, Suite 15", "Suite 1510 on the 5th floor") == ["15"]


def test_outcomes_and_clipped_titles_are_rejected():
    text = "Approve a contract with Acme Paving"
    assert "invented_outcome" in window_failures(
        {"short_title": "Acme Paving contract approved", "standard_title": "Acme Paving"},
        text,
        "Item 2",
    )
    assert "clipped" in window_failures(
        {"short_title": "Acme Paving contract for the", "standard_title": "Acme Paving"},
        text,
        "Item 2",
    )


def test_an_absent_item_is_titled_from_the_provider_title_alone():
    cand = {"short_title": "Addendum Item 16", "standard_title": "Addendum Item 16"}
    assert window_failures(cand, "", "Addendum Item 16") == []
    invented = {"short_title": "Addendum: park bonds", "standard_title": "Park bonds"}
    assert "ungrounded" in window_failures(invented, "", "Addendum Item 16")


def test_the_standard_title_falls_back_to_the_short_one():
    assert served_titles({"short_title": "Elm Street resurfacing", "standard_title": ""}) == {
        "short_title": "Elm Street resurfacing",
        "standard_title": "Elm Street resurfacing",
    }
    over = {"short_title": "Elm Street", "standard_title": "x" * 90}
    assert served_titles(over)["standard_title"] == "Elm Street"


def test_abbreviations_numbers_and_acronyms_count_as_grounded():
    # review/62 §14.19: a title may expand or abbreviate what the agenda wrote.
    assert ungrounded_terms("Oak Street rezoning", "rezoning of 100 Oak St.") == []
    assert ungrounded_terms("Oak St. rezoning", "rezoning of 100 Oak Street") == []
    assert ungrounded_terms("Pecan Road paving", "paving of Pecan Rd") == []
    assert ungrounded_terms("Ranch PID assessments", "Ranch Public Improvement District") == []
    assert ungrounded_terms("Fiscal Year 2027 budget", "the FY2027 budget") == []
    assert ungrounded_terms("36 new positions", "thirty-six new positions") == []
    assert ungrounded_terms("HHW collection event", "Household Hazardous Waste collection") == []
    # An invented name or number still fails, including a part of a spelled-out number and an
    # expansion the source never states (CodeRabbit, PR #2936).
    assert ungrounded_terms(
        "Oak Street 6-acre rezoning", "rezoning thirty-six acres on Oak Street"
    ) == ["6"]
    assert ungrounded_terms("Police Investigation Department", "PID assessment") == [
        "Department",
        "Investigation",
        "Police",
    ]
    assert ungrounded_terms("Elm Street rezoning", "rezoning of 100 Oak St.") == ["Elm"]
    assert ungrounded_terms("FY2026 budget", "the FY2027 budget") == ["FY2026"]


def test_a_first_word_that_opens_a_name_is_held_to_the_source():
    src = "Resurfacing of Oak Street; approval of the minutes"
    assert ungrounded_terms("Maple Street resurfacing", src) == ["Maple"]
    assert ungrounded_terms("Oak Street resurfacing", src) == []
    # A capitalised first word alone, or before a date or a colon, is sentence case.
    assert ungrounded_terms("Resurfacing of Oak Street", src) == []
    assert ungrounded_terms("Minutes: June 17, 2015", "minutes of June 17, 2015") == []


def test_without_agenda_text_every_content_word_comes_from_the_provider_title():
    assert absent_ungrounded("Public hearing", "Addendum Item 16") == ["hearing", "public"]
    assert absent_ungrounded("Addendum item 16", "Addendum Item 16") == []
    assert absent_ungrounded("Call to order", "CALL TO ORDER") == []


def test_a_short_numbered_item_stops_at_its_next_sibling():
    lines = ["1. Oak Street rezoning", "2. Pine Street rezoning", "3. Other"]
    assert item_window(lines, 1) == (1, 1)
    lines = ["A. CONSENT AGENDA", "1. Minutes", "2. Contract", "B. REGULAR AGENDA"]
    assert item_window(lines, 1) == (1, 3)


def test_title_case_descriptive_words_are_still_held_to_the_source():
    # review/62 §14.27: the Title Case rule (§14.20) was measured and not adopted, so a
    # capitalised descriptive word missing from the agenda is still rejected.
    src = "Waiver of External Funding Application Policies - Sasha Kane, FY 2013 program"
    title = "FY 2013 Program and External Funding Application Policy Waiver"
    assert ungrounded_terms(title, src) == ["Policy"]


def test_a_rejected_answer_is_recorded_for_any_reason():
    src = "Waiver of External Funding Application Policies"
    cand = {
        "short_title": "Funding Rules Waiver",
        "standard_title": "External Funding Rules Waiver",
    }
    record = rejected_answer(cand, src, "Item 4")
    assert record["terms"] == ["Rules"] and record["window"] == "agenda"
    assert record["short"] == "Funding Rules Waiver"
    assert record["source_excerpt"].startswith("Waiver")
    long = {**cand, "short_title": "x" * (SHORT_HARD + 1)}
    assert rejected_answer(long, src, "Item 4")["short"] == long["short_title"]
    # With no agenda text, every word must come from the provider title.
    absent = rejected_answer(cand, "Item 4", "Item 4")
    assert absent["window"] == "absent" and "funding" in absent["terms"]


# --- bundled calls (review/62 §14.21) -----------------------------------------------------------


def test_pack_bundles_keeps_order_and_respects_both_bounds():
    from citypods.chapter_title_window import pack_bundles

    sizes = [(10, 100), (10, 100), (10, 100), (5, 100)]
    assert pack_bundles(sizes, max_chapters=20, max_chars=10_000) == [[0, 1], [2, 3]]
    # The character bound closes a bundle before the chapter bound does.
    assert pack_bundles(sizes, max_chapters=100, max_chars=250) == [[0, 1], [2, 3]]
    # A meeting over a bound alone is its own bundle; none splits.
    assert pack_bundles([(40, 1), (3, 1)], max_chapters=30, max_chars=10_000) == [[0], [1]]
    assert pack_bundles([]) == []


def test_a_bundle_prompt_names_each_meeting_and_counts_every_chapter():
    from citypods.chapter_title_window import WINDOW_PROMPT, build_bundle_messages

    chapters = [{"title": "Item 1", "start": 0}, {"title": "Item 2", "start": 60}]
    agenda = "1. Parks master plan\n2. Water main repairs\n"
    system, user = build_bundle_messages(
        [
            {
                "body": "City Council",
                "published": "2026-08-01T00:00:00",
                "agenda_text": agenda,
                "chapters": chapters,
                "rows": [("a|c1", 0)],
            },
            {
                "body": "Planning Board",
                "published": "2026-08-02T00:00:00",
                "agenda_text": agenda,
                "chapters": chapters,
                "rows": [("b|c1", 0), ("b|c2", 1)],
            },
        ]
    )
    assert system["content"] == WINDOW_PROMPT  # the single-meeting prompt, unchanged
    text = user["content"]
    assert "2 meetings follow, 3 chapters in all" in text and "exactly 3 entries" in text
    assert text.index("Meeting: City Council") < text.index("Meeting: Planning Board")
    assert "Chapter id: a|c1" in text and "Chapter id: b|c2" in text


def test_unbundle_answers_returns_only_one_meetings_chapters_under_their_own_ids():
    from citypods.provider_chapter_titles import bundle_chapter_id, unbundle_answers

    flat = {
        bundle_chapter_id("ep-1", "c1"): {"short_title": "One"},
        bundle_chapter_id("ep-2", "c1"): {"short_title": "Two"},
    }
    assert unbundle_answers(flat, "ep-2") == {"c1": {"short_title": "Two"}}
    assert unbundle_answers(flat, "ep-3") == {}


def test_ungrounded_terms_handles_short_possessives_year_spans_quarters_and_txdot():
    from citypods.chapter_title_window import ungrounded_terms

    # Short possessives ('Sam's', 'Ann's') normalize consistently on both sides.
    assert (
        ungrounded_terms(
            "Sam's Club Variance Request",
            "Consider variance request from Sam's Club on Main Street.",
        )
        == []
    )
    assert (
        ungrounded_terms(
            "Ann’s Grocery Site Plan",
            "Public hearing for Ann's Grocery site plan approval.",
        )
        == []
    )
    assert ungrounded_terms("Bob's Club Request", "Request from Sam's Club.") == ["Bob"]

    # Fiscal year spans ('2024-25', '1999-00') accept two-digit end years from 4-digit years.
    assert (
        ungrounded_terms(
            "FY 2024-25 Budget Presentation",
            "Presentation of the Fiscal Year 2024 and 2025 proposed budgets.",
        )
        == []
    )
    assert (
        ungrounded_terms(
            "Audit 1999-00 Review",
            "Review of 1999 and 2000 municipal financial audit.",
        )
        == []
    )
    assert ungrounded_terms("FY 2024-25 Budget", "Fiscal Year 2024 budget review.") == ["25"]
    assert ungrounded_terms(
        "FY 2024-25 Budget for 25 Schools",
        "Fiscal Year 2024 and 2025 budget for schools.",
    ) == ["25"]

    # Quarter shorthand ('Q1'..'Q4') matches ordinal quarter phrases.
    assert (
        ungrounded_terms(
            "FY2023 Q1 Investment Results",
            "Presentation of First Quarter FY2023 financial and investment results.",
        )
        == []
    )
    assert ungrounded_terms("FY2023 Q1 Report", "Fourth Quarter FY2023 report.") == ["Q1"]

    # Mixed-case acronym alias ('TxDOT') matches expanded agency name.
    assert (
        ungrounded_terms(
            "TxDOT Grant Agreement",
            "Execute agreement with the Texas Department of Transportation for grant funds.",
        )
        == []
    )
    assert ungrounded_terms(
        "FDOT Grant Agreement",
        "Execute agreement with the Texas Department of Transportation for grant funds.",
    ) == ["FDOT"]


def test_a_bare_marker_line_takes_the_text_below_it():
    # Austin: the item number alone on a line, its text on the next lines (review/62 §14.29).
    lines = ["87.", "District(s): District 7", "C14-2019-0008 - Honeycomb Park rezoning", "88."]
    assert item_window(lines, 1) == (1, 3)
    addison = ["S2", "RECONVENE INTO REGULAR SESSION:", "S3"]
    assert item_window(addison, 1) == (1, 2)


def test_a_heading_without_sub_items_takes_its_paragraph():
    lines = [
        "A. CITIZEN COMMUNICATION",
        "",
        "The first four speakers signed up prior to the meeting may speak",
        "for three minutes on items not posted.",
        "",
        "B. APPROVAL OF MINUTES",
    ]
    assert item_window(lines, 1) == (1, 4)


# --- the agenda span (review/62 §14.31) ---------------------------------------------------------


def _texts(agenda: str, titles: list[str]) -> list[str]:
    windows = chapter_windows(agenda, [{"title": t} for t in titles])
    return [window_text(agenda, w) for w in windows]


def test_a_window_stops_at_any_line_another_chapter_points_at():
    # Taken out of order: item 3 is heard before item 2, so "up to the next chapter" in time
    # order would run item 1 into item 3's text.
    agenda = (
        "1. Rezoning of 100 Oak Street\ncontinued detail\n2. Library contract\n3. Park master plan"
    )
    first, third, second = _texts(agenda, ["Item 1", "Item 3", "Item 2"])
    assert first == "1. Rezoning of 100 Oak Street\ncontinued detail"
    assert third == "3. Park master plan" and second == "2. Library contract"


def test_a_long_item_is_no_longer_cut_at_twelve_lines():
    body = [f"line {i} about the Elm Street paving" for i in range(30)]
    agenda = "\n".join(["1. Paving contract", *body, "2. Adjourn"])
    (text,) = _texts(agenda, ["Item 1"])
    assert text.splitlines()[-1] == "line 29 about the Elm Street paving"


def test_a_multi_item_chapter_runs_to_the_end_of_its_last_item():
    agenda = "55. Water rates\n56. Sewer rates\n57. Drainage fee\n58. Library hours"
    (text, other) = _texts(agenda, ["Items 55 - 57", "Item 58"])
    assert "Water rates" in text and "Drainage fee" in text and "Library" not in text
    assert other == "58. Library hours"
    # A list names each item; the unnamed ones between are left out.
    (listed,) = _texts(agenda, ["Items 55 & 57"])
    assert "Water rates" in listed and "Drainage fee" in listed and "Sewer" not in listed
    assert "[...]" in listed
