from citypods.asr_vocab import (
    MAX_HOTWORD_TOKENS,
    AsrVocabulary,
    agenda_terms,
    build_hotwords,
    prior_roster,
    roster_rows,
)

AGENDA = """CITY COUNCIL AGENDA
Presentation by Dana Villarreal regarding the SXSW contract with Acceleron.
Consider approval of the budget amendment. Discussion of the budget.
"""


def _words(text: str) -> int:
    return len(text.split())


def test_agenda_terms_keeps_names_and_acronyms_not_ordinary_words():
    terms = agenda_terms(AGENDA)
    assert {"Dana Villarreal", "SXSW", "Acceleron"} <= set(terms)
    assert not {"Presentation", "Consider", "Discussion", "AGENDA"} & set(terms)


def test_hotwords_are_the_roster_then_new_agenda_terms():
    vocabulary = AsrVocabulary(("Ann Lee",), AGENDA)
    text = build_hotwords(vocabulary, _words)
    assert text.startswith("Ann Lee. ")
    assert "Acceleron" in text


def test_hotwords_stay_within_the_token_budget():
    roster = tuple(f"Member{i} Surname{i}" for i in range(300))
    text = build_hotwords(AsrVocabulary(roster, AGENDA), _words)
    assert 0 < _words(text) <= MAX_HOTWORD_TOKENS
    assert not text.endswith("Surname")


def test_prior_roster_uses_only_the_latest_earlier_meeting_of_the_same_body():
    def record(body, published, name):
        return {"body": body, "published": published, "minutes_roster": {"members": [name]}}

    rows = roster_rows(
        [
            record("Council", "2026-01-01", {"name": "Old"}),
            record("Council", "2026-02-01", {"name": "Latest"}),
            record("Council", "2026-03-01", {"name": "Same Day"}),
            record("Parks", "2026-02-15", {"name": "Other Body"}),
        ]
    )
    assert prior_roster(rows, "Council", "2026-03-01") == ("Latest",)
    assert prior_roster(rows, "Council", "2026-01-01") == ()
