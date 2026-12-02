"""Item-window fallback tier (GH#2859, review/62 §14.13)."""

from citypods.chapter_title_window import (
    SHORT_HARD,
    absent_ungrounded,
    build_messages,
    chapter_windows,
    item_window,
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
