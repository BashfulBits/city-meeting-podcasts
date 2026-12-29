"""Offline tests for provider membership scraping and the ClerkBase plugin."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from citypods.config import load_city_configs
from citypods.http import LIBRARY_USER_AGENT, USER_AGENT
from citypods.membership import (
    DOCUMENT_MEMBERSHIP_LOOKBACK_DAYS,
    backfill_roll_calls,
    ballotpedia_city_page_url,
    compare_roll_calls,
    fetch_city_membership,
    fetch_configured_membership_source_outcomes,
    ingest_document_roster,
    ingest_provider_membership,
    load_membership,
    membership_path,
    merge_membership_records,
    query_members,
    sync_city_membership,
)
from citypods.models import City, MembershipRecord
from citypods.providers import get_provider
from citypods.providers.ballotpedia import BallotpediaProvider, parse_city_page
from citypods.providers.base import ProviderError
from citypods.providers.citycouncil import CityCouncilProvider, parse_council_page
from citypods.providers.clerkbase import ClerkBaseProvider, parse_board_members
from citypods.providers.granicus import (
    GranicusProvider,
    parse_board_members_page,
    parse_member_appointments_page,
)
from citypods.providers.iqm2 import IQM2Provider, parse_board_page
from citypods.providers.legistar import LegistarProvider, parse_membership_payloads
from citypods.providers.onemeeting import OneMeetingProvider, parse_committee_members
from citypods.security import SecurityError, allowed_hosts_for_city, validate_city_sources
from citypods.statesync import (
    GLOBAL_CONTROL_PREFIXES,
    pull_state,
    push_membership_merged,
    push_state,
    shard_pull_prefixes,
)
from citypods.storage.local import LocalStorage

FIXTURES = Path(__file__).parent / "fixtures"


class _Response:
    def __init__(self, status_code: int = 200, content: bytes = b"", url: str | None = None):
        self.status_code = status_code
        self.content = content
        self.url = url


class _Session:
    def __init__(self, get_map=None, post_result=None):
        self.get_map = get_map or {}
        self.post_result = post_result or _Response(500)
        self.urls: list[str] = []
        self.posts: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self.urls.append(url)
        value = self.get_map(url) if callable(self.get_map) else self.get_map[url]
        if isinstance(value, Exception):
            raise value
        return value

    def post(self, url, **kwargs):
        self.posts.append({"url": url, **kwargs})
        return self.post_result


def _fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


# --- Legistar -------------------------------------------------------------------------


def test_legistar_membership_filters_staff_and_keeps_history():
    bodies = json.loads(_fixture_bytes("legistar_pflugerville_bodies.json"))
    records = json.loads(_fixture_bytes("legistar_pflugerville_office_records.json"))
    rows = parse_membership_payloads(
        bodies, records, api_base="https://webapi.legistar.com/v1/pflugerville"
    )
    bodies_seen = {row.body for row in rows}
    assert "City Council" in bodies_seen
    assert "Library Board" in bodies_seen
    assert "Pflugerville Community Development Corporation (PCDC)" in bodies_seen
    assert "Planning Dept" not in bodies_seen
    assert len(rows) == 4
    jeff = next(row for row in rows if row.full_name == "Jeff Coleman")
    assert not jeff.is_current(date(2026, 12, 26))
    kim = next(row for row in rows if row.full_name == "Kimberly Holiday")
    assert kim.is_current(date(2026, 12, 26))
    assert kim.person_id == "425"
    assert kim.source_url == "https://webapi.legistar.com/v1/pflugerville/officerecords"
    assert rows[0].start_date == date(2007, 5, 24)


def test_legistar_membership_cleans_zero_width_names_and_dedupes():
    rows = parse_membership_payloads(
        [{"BodyName": "City Council"}],
        [
            {
                "OfficeRecordFullName": "Rickey D. Callahan\u200b",
                "OfficeRecordBodyName": "City Council",
                "OfficeRecordTitle": "Councilmember",
                "OfficeRecordStartDate": "2017-02-27T00:00:00",
                "OfficeRecordEndDate": "2019-06-16T00:00:00",
            },
            {
                "OfficeRecordFullName": "Rickey D. Callahan",
                "OfficeRecordBodyName": "City Council",
                "OfficeRecordTitle": "Councilmember",
                "OfficeRecordStartDate": "2017-02-27T00:00:00",
                "OfficeRecordEndDate": "2019-06-16T00:00:00",
            },
        ],
        api_base="https://webapi.legistar.com/v1/example",
    )
    assert [row.full_name for row in rows] == ["Rickey D. Callahan"]


def test_legistar_membership_validation_and_fetch(monkeypatch):
    provider = LegistarProvider()
    assert "membership" in provider.capabilities
    provider.validate_membership_source(
        {"calendar_url": "https://pflugerville.legistar.com/Calendar.aspx"}
    )
    provider.validate_membership_source({"client": "pflugerville"})
    with pytest.raises(ValueError, match="calendar_url"):
        provider.validate_membership_source({})
    with pytest.raises(ValueError, match="https"):
        provider.validate_membership_source({"api_base": "http://webapi.legistar.com/v1/x"})

    bodies = _fixture_bytes("legistar_pflugerville_bodies.json")
    records = _fixture_bytes("legistar_pflugerville_office_records.json")
    base = "https://webapi.legistar.com/v1/pflugerville"
    session = _Session(lambda url: _Response(content=bodies if "/bodies?" in url else records))
    monkeypatch.setattr("citypods.providers.legistar.make_session", lambda: session)
    rows = provider.fetch_membership(
        {"calendar_url": "https://pflugerville.legistar.com/Calendar.aspx"}
    )
    assert len(rows) == 4
    assert session.urls == [
        f"{base}/bodies?$top=1000&$skip=0&$orderby=BodyId",
        f"{base}/officerecords?$top=1000&$skip=0&$orderby=OfficeRecordId",
    ]


def test_legistar_membership_fetches_all_pages(monkeypatch):
    body_rows = json.loads(_fixture_bytes("legistar_pflugerville_bodies.json"))
    record_rows = json.loads(_fixture_bytes("legistar_pflugerville_office_records.json"))
    base = "https://webapi.legistar.com/v1/example"

    def get(url, **kwargs):
        skip = int(url.split("$skip=")[1].split("&")[0])
        source = body_rows if "/bodies?" in url else record_rows
        return _Response(content=json.dumps(source[skip : skip + 2]).encode())

    session = _Session(get)
    monkeypatch.setattr("citypods.providers.legistar._LEGISTAR_PAGE_SIZE", 2)
    monkeypatch.setattr("citypods.providers.legistar.make_session", lambda: session)
    rows = LegistarProvider().fetch_membership({"api_base": base})
    assert len(rows) == 4
    assert any("/bodies?$top=2&$skip=2&$orderby=BodyId" in url for url in session.urls)
    assert any("/officerecords?$top=2&$skip=2&" in url for url in session.urls)
    assert any("/officerecords?$top=2&$skip=4&" in url for url in session.urls)


# --- OneMeeting / PrimeGov ------------------------------------------------------------


def test_onemeeting_membership_parser_and_validation():
    payload = [
        {
            "id": 902,
            "personId": "person-1",
            "serviceStart": "2025-12-03T00:00:00",
            "serviceEnd": "2027-12-02T00:00:00",
            "person": {"fullName": "Susie Hidalgo-Fahring", "id": "person-1"},
            "committeeName": "City Council",
            "positionName": "Mayor",
        },
        {
            "person": {"firstName": "Jake", "lastName": "Marsing"},
            "positionName": "At Large Representative",
        },
    ]
    rows = parse_committee_members(payload, "City Council", "https://example.primegov.com/members")
    assert len(rows) == 2
    assert rows[0].body == "City Council"
    assert rows[0].full_name == "Susie Hidalgo-Fahring"
    assert rows[0].title == "Mayor"
    assert rows[0].start_date == date(2025, 12, 3)
    assert rows[0].end_date == date(2027, 12, 2)
    assert rows[0].person_id == "person-1"
    assert rows[1].full_name == "Jake Marsing"
    assert rows[1].body == "City Council"
    with pytest.raises(ProviderError, match="member list"):
        parse_committee_members({"error": "bad"}, "City Council", "https://x.primegov.com")

    provider = OneMeetingProvider()
    assert "membership" in provider.capabilities
    provider.validate_membership_source({"portal_url": "https://example.primegov.com"})
    with pytest.raises(ValueError, match="portal_url"):
        provider.validate_membership_source({"portal_url": "http://example.primegov.com"})


def test_onemeeting_membership_fetch_skips_missing_committee(monkeypatch):
    portal = "https://example.primegov.com"
    committees = [
        {"id": 1, "name": "City Council"},
        {"id": 2, "name": "Missing Committee"},
    ]
    members = [
        {
            "person": {"fullName": "Alex Rivera"},
            "positionName": "Councilmember",
            "serviceStart": "2026-01-01T00:00:00",
        }
    ]
    session = _Session(
        {
            f"{portal}/api/committee/GetForPortal": _Response(
                content=json.dumps(committees).encode()
            ),
            f"{portal}/api/v1/CommitteeManager/Portal/GetMembers?committeeId=1": _Response(
                content=json.dumps(members).encode()
            ),
            f"{portal}/api/v1/CommitteeManager/Portal/GetMembers?committeeId=2": _Response(
                status_code=404
            ),
        }
    )
    monkeypatch.setattr("citypods.providers.onemeeting.make_session", lambda: session)
    rows = OneMeetingProvider().fetch_membership({"portal_url": portal})
    assert [(row.body, row.full_name) for row in rows] == [("City Council", "Alex Rivera")]


# --- Granicus Boards & Commissions ----------------------------------------------------


def test_granicus_membership_roster_parser():
    rows = parse_board_members_page(
        _fixture_bytes("granicus_boards_arlington_members.html"),
        "https://arlingtontx.granicus.com/boards/w/43683af8b2b75c7d/members",
    )[1]
    assert len(rows) == 3
    brent = rows[0]
    assert brent.body == "Library Board"
    assert brent.full_name == "Brent Sasley"
    assert brent.title == "At Large"
    assert brent.start_date == date(2025, 7, 1)
    assert brent.end_date == date(2027, 6, 30)
    assert brent.person_id == "1904145"
    assert brent.source_url.endswith("/members/1904145")


def test_granicus_membership_portal_members_parser():
    rows = parse_board_members_page(
        _fixture_bytes("granicus_boards_portal_members.html"),
        "https://denton-tx.granicus.com/boards/w/4620cd4aa299ee5f/members",
    )[1]
    assert len(rows) == 3
    baines = next(row for row in rows if row.full_name == "John Baines")
    assert baines.body == "Civil Service Commission"
    assert baines.title == ""
    assert baines.start_date == date(2023, 9, 1)
    assert baines.end_date == date(2026, 8, 31)
    assert baines.person_id == "1563711"
    assert baines.source_url == (
        "https://denton-tx.granicus.com/boards/w/4620cd4aa299ee5f/members/1563711"
    )
    abzug = next(row for row in rows if row.full_name == "Ben C Abzug")
    assert abzug.body == "Building and Fire Code Board of Appeals"
    assert abzug.title == "Vice Chair"
    assert all(row.full_name for row in rows)


def test_granicus_membership_member_detail_history_parser():
    rows = parse_member_appointments_page(
        _fixture_bytes("granicus_boards_arlington_member.html"),
        "https://arlingtontx.granicus.com/boards/w/43683af8b2b75c7d/members/1618170",
    )
    assert rows
    assert {row.full_name for row in rows} == {"Zoe E. Wilkerson"}
    assert {row.person_id for row in rows} == {"1618170"}
    assert all(row.body == "Library Board" for row in rows)
    assert any(
        row.start_date == date(2023, 1, 24) and row.end_date == date(2023, 6, 30) for row in rows
    )


def test_granicus_membership_validation_and_fetch(monkeypatch):
    provider = GranicusProvider()
    assert "membership" in provider.capabilities
    provider.validate_membership_source(
        {"membership_urls": ["https://arlingtontx.granicus.com/boards/w/x/members"]}
    )
    with pytest.raises(ValueError, match="membership_url"):
        provider.validate_membership_source({})
    with pytest.raises(ValueError, match="https"):
        provider.validate_membership_source({"membership_url": "http://x.granicus.com/boards/w/x"})
    with pytest.raises(ValueError, match="include_history"):
        provider.validate_membership_source(
            {
                "membership_url": "https://x.granicus.com/boards/w/x/members",
                "include_history": "yes",
            }
        )

    roster_url = "https://arlingtontx.granicus.com/boards/w/43683af8b2b75c7d/members"
    member_url = f"{roster_url}/1904145"
    responses = {
        roster_url: _Response(content=_fixture_bytes("granicus_boards_arlington_members.html")),
        member_url: _Response(content=_fixture_bytes("granicus_boards_arlington_member.html")),
        f"{roster_url}/1853716": _Response(content=b"<html></html>"),
        f"{roster_url}/1829174": _Response(content=b"<html></html>"),
    }
    requested: list[str] = []

    def fake_get(session, url, **kwargs):
        requested.append(url)
        return responses[url]

    session = _Session()
    monkeypatch.setattr("citypods.providers.granicus.make_session", lambda: session)
    monkeypatch.setattr("citypods.providers.granicus.provider_get", fake_get)
    rows = provider.fetch_membership({"membership_url": roster_url})
    # 3 roster appointments + 3 appointments from the member detail fixture (current + 2 past).
    assert len(rows) == 6
    assert any(row.start_date == date(2023, 1, 24) for row in rows)
    assert requested.count(roster_url) == 1

    requested.clear()
    current_only = provider.fetch_membership(
        {"membership_url": roster_url, "include_history": False}
    )
    assert len(current_only) == 3
    assert requested == [roster_url]


def test_granicus_board_page_members_hold_over_past_their_term(monkeypatch):
    url = "https://x.granicus.com/boards/w/abc/members"
    listed = [
        MembershipRecord(body="Board of Ethics", full_name=name, end_date=end, person_id=name)
        for name, end in (("Ann Lee", date(2020, 8, 31)), ("Dee Park", None))
    ]
    monkeypatch.setattr("citypods.providers.granicus.make_session", _Session)
    monkeypatch.setattr(
        "citypods.providers.granicus.provider_get", lambda *a, **k: _Response(content=b"")
    )
    monkeypatch.setattr(
        "citypods.providers.granicus.parse_board_members_page", lambda *a: ([], listed)
    )

    rows = GranicusProvider().fetch_membership({"membership_url": url, "include_history": False})

    # The page still lists Ann, so the lapsed term runs through today.
    assert [row.end_date for row in rows] == [date.today(), None]


# --- ClerkBase ------------------------------------------------------------------------


def test_clerkbase_parse_active_roster_fixture():
    rows = parse_board_members(
        _fixture_bytes("clerkbase_fort_worth_members.html"),
        "https://onboardgov.fortworthtexas.gov/board-members/",
    )
    shannon = next(row for row in rows if row.full_name == "Shannon Accardo")
    assert shannon.body == "Pedestrian and Bicycle Advisory Commission"
    assert shannon.title == "Member - District 6"
    assert shannon.start_date == date(2024, 10, 1)
    assert shannon.end_date == date(2026, 10, 1)
    assert shannon.person_id == "82058"
    assert shannon.source_url.endswith("/board-members/82058")
    don = [row for row in rows if row.full_name == "Don Allen"]
    assert {row.body for row in don} == {
        "Capital Improvements Plan Advisory Committee - Water/Wastewater",
        "Developer Advisory Council",
    }
    assert {row.title for row in don} == {
        "Vice-Chair - Position 7",
        "Member - Member",
    }
    life = next(row for row in rows if row.full_name == "Deborah Adams")
    assert life.start_date is not None
    assert life.end_date is None


def test_clerkbase_parse_reverses_name_without_title_attr():
    html = (
        '<table><tr><th scope="row">'
        '<a href="/board-members/7">Doe, Jane</a></th>'
        "<td><ul><li><a>Board of Appeals</a></li></ul></td>"
        "<td><ul><li><a>Member</a></li></ul></td>"
        '<td><ul><li class="text-nowrap">1/1/2024 - Life Term</li></ul></td>'
        "</tr></table>"
    )
    rows = parse_board_members(html.encode(), "https://example.gov/board-members/")
    assert len(rows) == 1
    assert rows[0].full_name == "Jane Doe"
    assert rows[0].end_date is None


def test_clerkbase_validation_and_registration():
    provider = get_provider("clerkbase")
    assert isinstance(provider, ClerkBaseProvider)
    assert "membership" in provider.capabilities
    provider.validate_membership_source(
        {"board_members_url": "https://onboardgov.fortworthtexas.gov/board-members/"}
    )
    with pytest.raises(ValueError, match="board_members_url"):
        provider.validate_membership_source({"board_members_url": "http://example.gov/x"})
    with pytest.raises(ValueError, match="include_history"):
        provider.validate_membership_source(
            {
                "board_members_url": "https://onboardgov.fortworthtexas.gov/board-members/",
                "include_history": 1,
            }
        )
    assert provider.fetch_episodes({}) == []
    assert provider.video_deeplink("x", 1) is None


def test_clerkbase_membership_fetch_uses_all_history_post(monkeypatch):
    url = "https://onboardgov.fortworthtexas.gov/board-members/"
    active = _fixture_bytes("clerkbase_fort_worth_members.html")
    history = _fixture_bytes("clerkbase_fort_worth_history.html")
    session = _Session(
        {url: _Response(content=active, url=url)},
        post_result=_Response(content=history, url=url),
    )
    monkeypatch.setattr("citypods.providers.clerkbase.make_session", lambda: session)
    rows = ClerkBaseProvider().fetch_membership({"board_members_url": url})
    assert len(session.posts) == 1
    post = session.posts[0]
    assert post["url"] == url
    assert post["data"]["board_member[active]"] == "0"
    assert post["data"]["board_member[_token]"] == "fixture-token"
    shannon = [row for row in rows if row.full_name == "Shannon Accardo"]
    assert {row.body for row in shannon} == {
        "Animal Shelter Advisory Committee",
        "Pedestrian and Bicycle Advisory Commission",
    }

    session = _Session({url: _Response(content=active, url=url)})
    monkeypatch.setattr("citypods.providers.clerkbase.make_session", lambda: session)
    active_rows = ClerkBaseProvider().fetch_membership(
        {"board_members_url": url, "include_history": False}
    )
    assert session.posts == []
    assert len(active_rows) == 5

    session = _Session(
        {url: _Response(content=active, url=url)}, post_result=_Response(status_code=500)
    )
    monkeypatch.setattr("citypods.providers.clerkbase.make_session", lambda: session)
    assert len(ClerkBaseProvider().fetch_membership({"board_members_url": url})) == 5


# --- Config + helper ------------------------------------------------------------------


def _write_config(tmp_path: Path, entity: str) -> None:
    (tmp_path / "cities").mkdir(exist_ok=True)
    (tmp_path / "feeds").mkdir(exist_ok=True)
    (tmp_path / "cities" / "foo-tx.yml").write_text("city_website: https://www.foo.gov\n" + entity)
    (tmp_path / "feeds" / "foo-tx.yml").write_text(
        "slug: foo-tx\n"
        "city: foo-tx\n"
        "provider: granicus\n"
        "source:\n"
        "  feed_url: https://foo.granicus.com/ViewPublisherRSS.php?view_id=2\n"
        "podcast_title: Foo Council\n"
        "podcast_author: City of Foo\n"
        'podcast_email: ""\n'
        "podcast_description: Meetings.\n"
    )


def test_membership_config_inherits_from_city_entity(tmp_path):
    _write_config(
        tmp_path,
        "membership_provider: legistar\n"
        "membership_source:\n"
        "  calendar_url: https://foo.legistar.com/Calendar.aspx\n",
    )
    city = load_city_configs(tmp_path, {})[0]
    assert city.membership_provider == "legistar"
    assert city.membership_source == {"calendar_url": "https://foo.legistar.com/Calendar.aspx"}
    with pytest.raises(ValueError, match="set together"):
        _write_config(tmp_path, "membership_provider: legistar\n")
        load_city_configs(tmp_path, {})
    with pytest.raises(ValueError, match="does not support membership"):
        _write_config(tmp_path, "membership_provider: swagit\nmembership_source: {}\n")
        load_city_configs(tmp_path, {})
    with pytest.raises(ValueError, match="board_members_url"):
        _write_config(tmp_path, "membership_provider: clerkbase\nmembership_source: {}\n")
        load_city_configs(tmp_path, {})


def test_actual_city_configs_configure_membership_sources():
    cities = load_city_configs("config", {})
    sources = {}
    for city in cities:
        if city.membership_sources:
            sources[city.city_entity] = city.membership_sources
    assert [row["provider"] for row in sources["addison-tx"]] == ["citycouncil"]
    assert [row["provider"] for row in sources["arlington-tx"]] == ["granicus", "citycouncil"]
    assert [row["provider"] for row in sources["austin-tx"]] == ["legistar", "granicus"]
    assert [row["provider"] for row in sources["dallas-tx"]] == ["legistar", "citycouncil"]
    assert [row["provider"] for row in sources["denton-tx"]] == ["legistar", "granicus"]
    assert [row["provider"] for row in sources["fort-worth-tx"]] == ["clerkbase", "citycouncil"]
    assert [row["provider"] for row in sources["gainesville-tx"]] == ["citycouncil"]
    assert [row["provider"] for row in sources["pflugerville-tx"]] == ["legistar"]
    assert [row["provider"] for row in sources["san-antonio-tx"]] == ["citycouncil"]
    assert sources["addison-tx"][0]["source"]["page_url"] == (
        "https://www.addisontx.gov/Government/City-Council"
    )
    assert sources["gainesville-tx"][0]["source"]["page_url"] == (
        "https://gainesville.tx.us/132/City-Council"
    )
    assert sources["dallas-tx"][1]["source"]["page_url"] == (
        "https://dallascityhall.com/government/Pages/contact_mcc.aspx"
    )
    assert sources["san-antonio-tx"][0]["source"]["page_url"] == (
        "https://www.sa.gov/Directory/Departments/Mayor-Council/City-Council"
    )
    # Every official council page states its size, so a bad read fails instead of replacing names.
    assert all(
        row["source"]["expected_seats"] > 0
        for rows in sources.values()
        for row in rows
        if row["provider"] == "citycouncil"
    )
    assert [row["provider"] for row in sources["travis-county-tx"]] == ["iqm2"]
    assert [row["provider"] for row in sources["waco-tx"]] == ["granicus"]
    assert sources["waco-tx"][0]["source"]["membership_url"] == (
        "https://waco-texas.granicus.com/boards/w/6737f0b6d9fe2858/members"
    )
    austin = sources["austin-tx"]
    assert austin[0]["source"] == {"client": "austintexas"}
    assert austin[1]["source"]["include_history"] is False


def test_membership_sources_config_inherits_and_rejects_mixed(tmp_path):
    _write_config(
        tmp_path,
        "membership_sources:\n"
        "- provider: legistar\n"
        "  source:\n"
        "    client: foo\n"
        "- provider: granicus\n"
        "  source:\n"
        "    membership_url: https://foo.granicus.com/boards/w/x/members\n",
    )
    city = load_city_configs(tmp_path, {})[0]
    assert [row["provider"] for row in city.membership_sources] == ["legistar", "granicus"]
    assert city.membership_provider == "legistar"
    assert city.membership_source == {"client": "foo"}
    with pytest.raises(ValueError, match="not both"):
        _write_config(
            tmp_path,
            "membership_provider: legistar\n"
            "membership_source:\n"
            "  client: foo\n"
            "membership_sources:\n"
            "- provider: legistar\n"
            "  source:\n"
            "    client: foo\n",
        )
        load_city_configs(tmp_path, {})
    with pytest.raises(ValueError, match="non-empty list"):
        _write_config(tmp_path, "membership_sources: []\n")
        load_city_configs(tmp_path, {})
    with pytest.raises(ValueError, match="exactly provider and source"):
        _write_config(
            tmp_path,
            "membership_sources:\n- provider: legistar\n",
        )
        load_city_configs(tmp_path, {})


def test_membership_feed_form_overrides_entity_form(tmp_path):
    _write_config(
        tmp_path,
        "membership_provider: legistar\n"
        "membership_source:\n"
        "  calendar_url: https://foo.legistar.com/Calendar.aspx\n",
    )
    feed_path = tmp_path / "feeds" / "foo-tx.yml"
    feed_path.write_text(
        feed_path.read_text() + "membership_sources:\n"
        "- provider: granicus\n"
        "  source:\n"
        "    membership_url: https://foo.granicus.com/boards/w/x/members\n"
    )
    city = load_city_configs(tmp_path, {})[0]
    assert [row["provider"] for row in city.membership_sources] == ["granicus"]
    assert city.membership_provider == "granicus"

    _write_config(
        tmp_path,
        "membership_sources:\n"
        "- provider: granicus\n"
        "  source:\n"
        "    membership_url: https://foo.granicus.com/boards/w/x/members\n",
    )
    feed_path.write_text(
        feed_path.read_text() + "membership_provider: legistar\n"
        "membership_source:\n"
        "  calendar_url: https://foo.legistar.com/Calendar.aspx\n"
    )
    city = load_city_configs(tmp_path, {})[0]
    assert [row["provider"] for row in city.membership_sources] == ["legistar"]
    assert city.membership_provider == "legistar"


def test_citycouncil_city_domain_is_allowed_for_membership_source():
    hosts = allowed_hosts_for_city("citycouncil", "https://www.gainesville.tx.us")
    assert "*.gainesville.tx.us" in hosts
    validate_city_sources(
        "citycouncil",
        {"page_url": "https://gainesville.tx.us/132/City-Council"},
        "https://www.gainesville.tx.us",
    )
    with pytest.raises(SecurityError, match="not in the allowlist"):
        validate_city_sources(
            "citycouncil",
            {"page_url": "https://evil.example/council"},
            "https://www.gainesville.tx.us",
        )


def test_citycouncil_parses_opencities_directory_table_and_contact_list():
    addison = b"""<div class="elected-official-list-container"><div class="grid">
        <article><header><a href="https://www.addisontx.gov/Government/City-Council/Bruce-Arfsten">
        <h2 class="list-item-title">Bruce Arfsten</h2></a> Mayor</header>
        <p>Profile</p></article>
        <article><header><a href="/Government/City-Council/Chris-DeFrancisco">
        <h2 class="list-item-title">Chris DeFrancisco</h2></a> Mayor Pro Tempore</header>
        <p>Profile</p></article></div></div>"""
    rows = parse_council_page(addison, "https://www.addisontx.gov/Government/City-Council")
    assert [(row.full_name, row.title) for row in rows] == [
        ("Bruce Arfsten", "Mayor"),
        ("Chris DeFrancisco", "Mayor Pro Tempore"),
    ]
    assert rows[0].source_url.endswith("/Government/City-Council/Bruce-Arfsten")
    assert rows[1].source_url == (
        "https://www.addisontx.gov/Government/City-Council/Chris-DeFrancisco"
    )

    gainesville = b"""<table><tr><th>Name</th><th>Position</th></tr>
        <tr><td><a href="/Directory.aspx?EID=3"></a>
        <a href="https://www.gainesville.tx.us/directory.aspx?EID=3">Linda Lewis</a></td>
        <td>Ward 1</td><td>(940) 297-9414</td></tr>
        <tr><td><a href="/Directory.aspx?EID=4">Dakota Nichols</a></td>
        <td>Ward 2, Mayor Pro Tem</td><td>(940) 284-0398</td></tr></table>"""
    rows = parse_council_page(gainesville, "https://gainesville.tx.us/132/City-Council")
    assert [(row.full_name, row.title, row.person_id) for row in rows] == [
        ("Linda Lewis", "Ward 1", "3"),
        ("Dakota Nichols", "Ward 2, Mayor Pro Tem", "4"),
    ]
    assert rows[0].source_url == "https://www.gainesville.tx.us/directory.aspx?EID=3"
    assert rows[1].source_url == "https://gainesville.tx.us/Directory.aspx?EID=4"

    dallas = """<ul><li><a href="/government/citymayor/Pages/contact.aspx">
        M\u200b\u200b\u200bayor&#58;&#160;Eric Johnson</a></li>
        <li><a href="/government/citycouncil/district2/Pages/Contacts.aspx">
        District 2\u200b&#58; Jesse Moreno (Mayor Pro Tem\u200b)</a></li></ul>""".encode()
    rows = parse_council_page(
        dallas, "https://dallascityhall.com/government/Pages/contact_mcc.aspx"
    )
    assert [(row.full_name, row.title) for row in rows] == [
        ("Eric Johnson", "Mayor"),
        ("Jesse Moreno", "District 2"),
    ]
    assert rows[1].source_url.endswith("/government/citycouncil/district2/Pages/Contacts.aspx")
    assert all(row.snapshot for row in rows)
    assert parse_council_page(b"<html><body>No roster</body></html>", "https://x.gov") == []


def test_citycouncil_validation_and_fetch(monkeypatch):
    provider = get_provider("citycouncil")
    assert isinstance(provider, CityCouncilProvider)
    assert "membership" in provider.capabilities
    provider.validate_membership_source({"page_url": "https://example.gov/council"})
    with pytest.raises(ValueError, match="page_url"):
        provider.validate_membership_source({"page_url": "http://example.gov/council"})
    with pytest.raises(ValueError, match="body"):
        provider.validate_membership_source(
            {"page_url": "https://example.gov/council", "body": "  "}
        )

    url = "https://www.addisontx.gov/Government/City-Council"
    content = (
        b'<article><header><a href="/council/Bruce-Arfsten">'
        b'<h2 class="list-item-title">Bruce Arfsten</h2></a> Mayor</header></article>'
    )

    class _RecordingSession(_Session):
        def __init__(self, get_map=None):
            super().__init__(get_map)
            self.headers: list[dict] = []

        def get(self, target, **kwargs):
            self.headers.append(kwargs.get("headers", {}))
            return super().get(target, **kwargs)

    session = _RecordingSession({url: _Response(content=content, url=url)})
    monkeypatch.setattr("citypods.providers.citycouncil.make_session", lambda: session)
    rows = provider.fetch_membership({"page_url": url, "body": "City Council"})
    assert [(row.body, row.full_name, row.title) for row in rows] == [
        ("City Council", "Bruce Arfsten", "Mayor")
    ]
    assert session.headers == [{"User-Agent": USER_AGENT}]

    class _FallbackSession(_Session):
        def __init__(self):
            super().__init__()
            self.headers: list[dict] = []

        def get(self, target, **kwargs):
            self.headers.append(kwargs.get("headers", {}))
            if len(self.headers) == 1:
                return _Response(status_code=403)
            return _Response(content=content, url=url)

    fallback = _FallbackSession()
    monkeypatch.setattr("citypods.providers.citycouncil.make_session", lambda: fallback)
    assert len(provider.fetch_membership({"page_url": url})) == 1
    assert fallback.headers == [
        {"User-Agent": USER_AGENT},
        {"User-Agent": LIBRARY_USER_AGENT},
    ]
    assert provider.fetch_episodes({}) == []
    assert provider.video_deeplink("x", 1) is None


def test_clerkbase_city_domain_is_allowed_for_membership_source():
    hosts = allowed_hosts_for_city("clerkbase", "https://www.fortworthtexas.gov")
    assert "*.clerkbase.com" in hosts
    assert "*.fortworthtexas.gov" in hosts
    validate_city_sources(
        "clerkbase",
        {"board_members_url": "https://onboardgov.fortworthtexas.gov/board-members/"},
        "https://www.fortworthtexas.gov",
    )
    with pytest.raises(SecurityError, match="not in the allowlist"):
        validate_city_sources(
            "clerkbase",
            {"board_members_url": "https://evil.example/board-members/"},
            "https://www.fortworthtexas.gov",
        )


def test_merge_membership_records_overlap_and_history():
    rows = merge_membership_records(
        [
            MembershipRecord(
                body="City Council",
                full_name="Jane Doe",
                title="Council Member",
                start_date=date(2024, 1, 1),
                end_date=date(2026, 12, 31),
                person_id="10",
                provider="legistar",
                sources=("legistar",),
            ),
            MembershipRecord(
                body="City Council",
                full_name="Jane  Doe",
                start_date=date(2024, 1, 1),
                end_date=date(2026, 12, 31),
                provider="ballotpedia",
                sources=("ballotpedia",),
            ),
            MembershipRecord(
                body="City Council",
                full_name="Jane Doe",
                title="Council Member",
                start_date=date(2020, 1, 1),
                end_date=date(2023, 12, 31),
                provider="legistar",
                sources=("legistar",),
            ),
            MembershipRecord(
                body="Library Board",
                full_name="Jane Doe",
                provider="granicus",
                sources=("granicus",),
            ),
        ]
    )
    council = [row for row in rows if row.body == "City Council"]
    assert len(council) == 2
    current = next(row for row in council if row.end_date == date(2026, 12, 31))
    assert set(current.sources) == {"legistar", "ballotpedia"}
    assert current.title == "Council Member"
    assert current.person_id == "10"
    history = next(row for row in council if row.end_date == date(2023, 12, 31))
    assert history.start_date == date(2020, 1, 1)


def test_merge_membership_records_preserves_overlapping_coverage():
    merged = merge_membership_records(
        [
            MembershipRecord(
                body="City Council",
                full_name="Jane Doe",
                start_date=date(2020, 1, 1),
                end_date=date(2022, 12, 31),
                provider="legistar",
            ),
            MembershipRecord(
                body="City Council",
                full_name="Jane Doe",
                start_date=date(2022, 1, 1),
                end_date=date(2024, 12, 31),
                provider="ballotpedia",
            ),
        ]
    )
    assert len(merged) == 1
    assert merged[0].start_date == date(2020, 1, 1)
    assert merged[0].end_date == date(2024, 12, 31)


def test_canonical_membership_query_and_document_ingestion(tmp_path):
    city_slug = "demo-tx"
    added = ingest_provider_membership(
        tmp_path,
        city_slug,
        [
            MembershipRecord(
                body="City Council",
                full_name="Jane Doe",
                title="Council Member",
                start_date=date(2024, 1, 1),
                end_date=date(2026, 12, 31),
                person_id="10",
            ),
            MembershipRecord(
                body="Parks Board",
                full_name="John Smith",
                title="Member",
                start_date=date(2022, 1, 1),
            ),
        ],
        provider="legistar",
    )
    assert added == 2
    assert (
        ingest_document_roster(
            tmp_path,
            city_slug,
            "City Council",
            date(2026, 6, 1),
            [
                {"name": "Jane Doe", "status": "present", "section": "members"},
                {"name": "Bob New", "status": "absent"},
                {"name": "Staff Person", "section": "staff"},
            ],
            source_kind="minutes",
            source_url="https://example.gov/minutes.pdf",
        )
        == 2
    )
    assert (
        ingest_document_roster(
            tmp_path,
            city_slug,
            "Parks Board",
            date(2026, 6, 1),
            ["John Smith", "Alex Guest"],
            source_kind="agenda",
            source_url="https://example.gov/agenda.pdf",
        )
        == 2
    )
    on_meeting = query_members(tmp_path, city_slug, body="City Council", on=date(2026, 6, 1))
    assert [row.full_name for row in on_meeting] == ["Bob New", "Jane Doe"]
    jane = next(row for row in on_meeting if row.full_name == "Jane Doe")
    assert jane.title == "Council Member"
    assert jane.person_id == "10"
    assert set(jane.sources) == {"legistar", "minutes"}
    assert jane.observed_on == date(2026, 6, 1)
    assert jane.status == "present"
    # Term end excludes the future date, and the old minutes roster is outside the lookback.
    assert query_members(tmp_path, city_slug, body="City Council", on=date(2027, 1, 1)) == []
    parks_future = query_members(tmp_path, city_slug, body="Parks Board", on=date(2026, 7, 1))
    assert {row.full_name for row in parks_future} == {"John Smith"}
    parks_meeting = query_members(tmp_path, city_slug, body="Parks Board", on=date(2026, 6, 1))
    assert {row.full_name for row in parks_meeting} == {"Alex Guest", "John Smith"}
    assert (
        ingest_document_roster(
            tmp_path,
            city_slug,
            "Library Board",
            date(2026, 6, 1),
            ["Pat Minute"],
            source_kind="minutes",
        )
        == 1
    )
    library_future = query_members(tmp_path, city_slug, body="Library Board", on=date(2026, 7, 1))
    assert [row.full_name for row in library_future] == ["Pat Minute"]
    beyond = date(2026, 6, 1).toordinal() + DOCUMENT_MEMBERSHIP_LOOKBACK_DAYS + 1
    assert (
        query_members(
            tmp_path,
            city_slug,
            body="Library Board",
            on=date.fromordinal(beyond),
        )
        == []
    )


def test_membership_ledger_keeps_metadata_enrichment_and_best_display_name(tmp_path):
    city_slug = "demo-tx"
    ingest_document_roster(
        tmp_path,
        city_slug,
        "City Council",
        date(2026, 6, 1),
        ["ALICE SMITH"],
        source_kind="agenda",
    )
    ingest_provider_membership(
        tmp_path,
        city_slug,
        [
            MembershipRecord(
                body="City Council",
                full_name="Alice Smith",
                title="Council Member",
                start_date=date(2024, 1, 1),
                end_date=date(2026, 12, 31),
                person_id="42",
                member_type="Member",
            )
        ],
        provider="legistar",
    )
    ingest_provider_membership(
        tmp_path,
        city_slug,
        [
            MembershipRecord(
                body="City Council",
                full_name="Alice Smith",
                title="Council Member",
                start_date=date(2024, 1, 1),
                end_date=date(2026, 12, 31),
            )
        ],
        provider="legistar",
    )
    rows = query_members(tmp_path, city_slug, body="City Council", on=date(2026, 6, 1))
    assert [row.full_name for row in rows] == ["Alice Smith"]
    assert rows[0].person_id == "42"
    assert rows[0].member_type == "Member"


def test_membership_ledger_rejects_an_unreadable_existing_file(tmp_path):
    path = membership_path(tmp_path, "demo-tx")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json")
    with pytest.raises(ValueError, match="unreadable membership ledger"):
        ingest_document_roster(
            tmp_path,
            "demo-tx",
            "City Council",
            date(2026, 6, 1),
            ["Alice Smith"],
            source_kind="minutes",
        )
    assert path.read_text() == "not json"


def test_membership_name_key_preserves_unicode_letters(tmp_path):
    ingest_document_roster(
        tmp_path,
        "demo-tx",
        "City Council",
        date(2026, 6, 1),
        ["Zoë Martin", "Zoé Martin", "李 娜"],
        source_kind="minutes",
    )
    names = {
        row.full_name
        for row in query_members(tmp_path, "demo-tx", body="City Council", on=date(2026, 6, 1))
    }
    assert names == {"Zoë Martin", "Zoé Martin", "李 娜"}


def test_provider_snapshot_replaces_previous_current_roster(tmp_path):
    assert (
        ingest_provider_membership(
            tmp_path,
            "demo-tx",
            [
                MembershipRecord(
                    body="City Council",
                    full_name="Alice First",
                    snapshot=True,
                    observed_on=date(2026, 1, 1),
                ),
                MembershipRecord(
                    body="City Council",
                    full_name="Bob Old",
                    snapshot=True,
                    observed_on=date(2026, 1, 1),
                ),
            ],
            provider="citycouncil",
        )
        == 2
    )
    assert query_members(tmp_path, "demo-tx", body="City Council", on=date(2025, 12, 31)) == []
    assert {
        row.full_name
        for row in query_members(tmp_path, "demo-tx", body="City Council", on=date(2026, 2, 1))
    } == {"Alice First", "Bob Old"}
    assert (
        ingest_provider_membership(
            tmp_path,
            "demo-tx",
            [
                MembershipRecord(
                    body="City Council",
                    full_name="Alice First",
                    snapshot=True,
                    observed_on=date(2026, 6, 1),
                ),
                MembershipRecord(
                    body="City Council",
                    full_name="Carol New",
                    snapshot=True,
                    observed_on=date(2026, 6, 1),
                ),
            ],
            provider="citycouncil",
        )
        == 2
    )
    assert {
        row.full_name
        for row in query_members(tmp_path, "demo-tx", body="City Council", on=date(2026, 3, 1))
    } == {"Alice First", "Bob Old"}
    assert {
        row.full_name
        for row in query_members(tmp_path, "demo-tx", body="City Council", on=date(2026, 7, 1))
    } == {"Alice First", "Carol New"}


def test_membership_query_closes_a_superseded_open_ended_term(tmp_path):
    for end_date in (None, date(2024, 12, 31)):
        ingest_provider_membership(
            tmp_path,
            "demo-tx",
            [
                MembershipRecord(
                    body="City Council",
                    full_name="Jane Doe",
                    title="Council Member",
                    start_date=date(2020, 1, 1),
                    end_date=end_date,
                )
            ],
            provider="legistar",
        )
    assert len(load_membership(tmp_path, "demo-tx").claims) == 2
    assert query_members(tmp_path, "demo-tx", body="City Council", on=date(2025, 1, 1)) == []
    current = query_members(tmp_path, "demo-tx", body="City Council", on=date(2023, 1, 1))
    assert current[0].end_date == date(2024, 12, 31)


def test_clerkbase_keeps_apostrophe_in_title_attribute():
    content = (
        b"<table><tr><td>City Council</td><td>Member</td>"
        b"<td>01/01/2024 - Present</td>"
        b'<td><a href="/board-members/123" title="John O\'Neil">O\'Neil, John</a></td>'
        b"</tr></table>"
    )
    rows = parse_board_members(content, "https://example.clerkbase.com/board-members/")
    assert [row.full_name for row in rows] == ["John O'Neil"]


def test_push_state_can_exclude_membership_prefix(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state"
    ingest_provider_membership(
        state_dir,
        "demo-tx",
        [MembershipRecord(body="City Council", full_name="Alex Sync")],
        provider="ballotpedia",
    )
    assert push_state(bucket, state_dir, exclude_prefixes=["membership/"]) == 0
    assert not bucket.exists("state/membership/demo-tx.json")


def test_sync_city_membership_uses_all_sources(tmp_path, monkeypatch):
    class _FakeProvider:
        capabilities = frozenset({"membership"})

        def fetch_membership(self, source):
            return [
                MembershipRecord(
                    body=source["body"],
                    full_name=source["name"],
                    title=source.get("title", ""),
                    start_date=date(2024, 1, 1),
                )
            ]

    monkeypatch.setattr("citypods.membership.get_provider", lambda name: _FakeProvider())
    city = City(
        slug="foo-tx-city-council",
        city_entity="foo-tx",
        provider="granicus",
        source={},
        podcast_title="Foo",
        podcast_author="Foo",
        podcast_email="",
        podcast_description="Foo",
        membership_provider="granicus",
        membership_source={"body": "Library Board", "name": "Pat Lee"},
        membership_sources=[
            {"provider": "granicus", "source": {"body": "Library Board", "name": "Pat Lee"}},
            {"provider": "legistar", "source": {"body": "City Council", "name": "Sam Park"}},
        ],
    )
    assert fetch_city_membership(city)
    assert sync_city_membership(city, tmp_path) == 2
    names = {
        row.body: row.full_name for row in query_members(tmp_path, "foo-tx", on=date(2026, 1, 1))
    }
    assert names == {"City Council": "Sam Park", "Library Board": "Pat Lee"}
    assert sync_city_membership(city, tmp_path) == 0


def test_configured_membership_source_outcomes_report_empty_sources(monkeypatch):
    class _FakeProvider:
        capabilities = frozenset({"membership"})

        def fetch_membership(self, source):
            if source.get("page_url"):
                return []
            return [MembershipRecord(body="City Council", full_name="Pat Lee")]

    monkeypatch.setattr("citypods.membership.get_provider", lambda name: _FakeProvider())
    city = City(
        slug="foo-tx-city-council",
        city_entity="foo-tx",
        provider="granicus",
        source={},
        podcast_title="Foo",
        podcast_author="Foo",
        podcast_email="",
        podcast_description="Foo",
        membership_sources=[
            {
                "provider": "citycouncil",
                "source": {"page_url": "https://example.gov/council"},
            },
            {"provider": "legistar", "source": {"client": "foo"}},
        ],
    )
    outcomes = fetch_configured_membership_source_outcomes(city)
    assert [(row.provider, row.count) for row in outcomes] == [
        ("citycouncil", 0),
        ("legistar", 1),
    ]
    assert outcomes[0].reference == "https://example.gov/council"


def test_iqm2_board_page_parser_and_provider():
    rows = parse_board_page(
        _fixture_bytes("iqm2_travis_board.html"),
        "https://traviscountytx.iqm2.com/Citizens/Board",
    )
    assert [(row.body, row.full_name, row.title) for row in rows] == [
        ("Travis County Commissioners Court", "Andy Brown", "County Judge"),
        ("Travis County Commissioners Court", "Jeffrey W. Travillion Sr", "Commissioner"),
        ("Planning Commission", "Jane Doe", "Chair"),
    ]
    assert rows[0].person_id == "1966"
    assert rows[0].source_url.endswith("/Citizens/Board-Member/1966-Andy-Brown")
    assert all(row.full_name != "Gillian Porter" for row in rows)
    provider = get_provider("iqm2")
    assert isinstance(provider, IQM2Provider)
    assert "membership" in provider.capabilities
    provider.validate_membership_source(
        {"boards_url": "https://traviscountytx.iqm2.com/Citizens/Board"}
    )
    with pytest.raises(ValueError, match="boards_url"):
        provider.validate_membership_source({"boards_url": "http://x.iqm2.com/Citizens/Board"})


def test_ballotpedia_city_page_parser_and_provider():
    rows = parse_city_page(
        _fixture_bytes("ballotpedia_dallas_city.html"),
        "https://ballotpedia.org/Dallas,_Texas",
    )
    by_name = {row.full_name: row for row in rows}
    assert set(by_name) == {"Eric Johnson", "Chad West", "Jesse Moreno"}
    assert by_name["Eric Johnson"].title == "Mayor"
    assert by_name["Eric Johnson"].start_date == date(2019, 6, 17)
    chad = by_name["Chad West"]
    assert chad.body == "City Council"
    assert chad.title == "District 1"
    assert chad.start_date == date(2019, 6, 17)
    assert chad.end_date == date(2027, 12, 31)
    empty = parse_city_page(
        b"<html><body><h1>Small, Texas</h1></body></html>",
        "https://ballotpedia.org/Small,_Texas",
    )
    assert empty == []
    provider = get_provider("ballotpedia")
    assert isinstance(provider, BallotpediaProvider)
    assert "membership" in provider.capabilities
    provider.validate_membership_source({"page_url": "https://ballotpedia.org/Dallas,_Texas"})
    with pytest.raises(ValueError, match="page_url"):
        provider.validate_membership_source({"page_url": "https://example.gov/Dallas,_Texas"})


def test_ballotpedia_automatic_fallback_for_unconfigured_city(tmp_path, monkeypatch):
    seen = []

    class _FallbackProvider:
        capabilities = frozenset({"membership"})

        def fetch_membership(self, source):
            seen.append(source)
            return [
                MembershipRecord(
                    body="City Council",
                    full_name="Pat Fallback",
                    title="Mayor",
                    start_date=date(2025, 1, 1),
                )
            ]

    monkeypatch.setattr("citypods.membership.get_provider", lambda name: _FallbackProvider())
    city = City(
        slug="waco-tx-city-council",
        city_entity="waco-tx",
        provider="granicus",
        source={},
        podcast_title="Waco",
        podcast_author="City of Waco, TX",
        podcast_email="",
        podcast_description="Waco",
        state="TX",
    )
    assert ballotpedia_city_page_url(city) == "https://ballotpedia.org/Waco,_Texas"
    assert (
        ballotpedia_city_page_url(
            City(
                slug="denton-county-tx",
                city_entity="denton-county-tx",
                provider="granicus",
                source={},
                podcast_title="Denton County",
                podcast_author="Denton County, TX",
                podcast_email="",
                podcast_description="Denton County",
                state="TX",
            )
        )
        is None
    )
    rows = fetch_city_membership(city)
    assert rows[0].full_name == "Pat Fallback"
    assert rows[0].sources == ("ballotpedia",)
    assert seen == [{"page_url": "https://ballotpedia.org/Waco,_Texas"}]
    assert sync_city_membership(city, tmp_path) == 1
    assert (
        query_members(tmp_path, "waco-tx", body="City Council", on=date(2026, 6, 1))[0].full_name
        == "Pat Fallback"
    )
    # A configured source must not trigger the fallback check.
    seen.clear()
    configured = City(
        slug="demo-tx-city-council",
        city_entity="demo-tx",
        provider="granicus",
        source={},
        podcast_title="Demo",
        podcast_author="City of Demo, TX",
        podcast_email="",
        podcast_description="Demo",
        state="TX",
        membership_provider="granicus",
        membership_source={"body": "Library Board"},
    )
    assert fetch_city_membership(configured)
    assert seen == [{"body": "Library Board"}]


def test_concurrent_membership_producers_keep_all_claims(tmp_path):
    def add(index: int) -> int:
        return ingest_document_roster(
            tmp_path,
            "demo-tx",
            "City Council",
            date(2026, 6, 1),
            [{"name": f"Member {index}"}],
            source_kind="minutes",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        added = list(pool.map(add, range(64)))
    assert sum(added) == 64
    assert len(load_membership(tmp_path, "demo-tx").claims) == 64
    assert len(query_members(tmp_path, "demo-tx", body="City Council", on=date(2026, 6, 1))) == 64


def test_membership_ledger_is_included_in_state_sync(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    state_dir = tmp_path / "state-a"
    ingest_provider_membership(
        state_dir,
        "demo-tx",
        [
            MembershipRecord(
                body="City Council",
                full_name="Alex Sync",
                start_date=date(2025, 1, 1),
            )
        ],
        provider="ballotpedia",
    )
    assert "membership/" in GLOBAL_CONTROL_PREFIXES
    assert "membership/" in shard_pull_prefixes([])
    assert push_state(bucket, state_dir) == 1
    assert bucket.exists("state/membership/demo-tx.json")
    assert not bucket.exists("state/membership/demo-tx.json.lock")

    restored = tmp_path / "state-b"
    assert pull_state(bucket, restored) == 1
    rows = query_members(restored, "demo-tx", body="City Council", on=date(2026, 6, 1))
    assert [row.full_name for row in rows] == ["Alex Sync"]


def test_push_membership_merged_unions_concurrent_claim_sets(tmp_path):
    bucket = LocalStorage(root=tmp_path / "bucket", url_prefix="https://x")
    first = tmp_path / "first"
    second = tmp_path / "second"
    ingest_provider_membership(
        first,
        "demo-tx",
        [MembershipRecord(body="City Council", full_name="First Claim")],
        provider="ballotpedia",
    )
    ingest_provider_membership(
        second,
        "demo-tx",
        [MembershipRecord(body="City Council", full_name="Second Claim")],
        provider="ballotpedia",
    )
    assert push_membership_merged(bucket, first) == 1
    assert push_membership_merged(bucket, second) == 1
    names = {row.full_name for row in query_members(second, "demo-tx", body="City Council")}
    assert names == {"First Claim", "Second Claim"}
    restored = tmp_path / "restored"
    assert pull_state(bucket, restored) == 1
    names = {row.full_name for row in query_members(restored, "demo-tx", body="City Council")}
    assert names == {"First Claim", "Second Claim"}


def test_fetch_city_membership_helper(monkeypatch):
    city = City(
        slug="foo-tx",
        provider="granicus",
        source={},
        podcast_title="Foo",
        podcast_author="Foo",
        podcast_email="",
        podcast_description="Foo",
        membership_provider="fake",
        membership_source={"key": "value"},
    )
    assert (
        fetch_city_membership(
            City(
                slug="bar-tx",
                provider="granicus",
                source={},
                podcast_title="Bar",
                podcast_author="Bar",
                podcast_email="",
                podcast_description="Bar",
            )
        )
        == []
    )

    class _Provider:
        capabilities = frozenset({"membership"})

        def __init__(self):
            self.source = None

        def fetch_membership(self, source):
            self.source = source
            return []

    provider = _Provider()
    monkeypatch.setattr("citypods.membership.get_provider", lambda name: provider)
    assert fetch_city_membership(city) == []
    assert provider.source == {"key": "value"}


def test_ballotpedia_bot_challenge_is_an_error_not_an_empty_roster(monkeypatch):
    class _Session:
        def get(self, url, timeout=None):
            return SimpleNamespace(
                status_code=202, headers={"x-amzn-waf-action": "challenge"}, content=b""
            )

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("citypods.providers.ballotpedia.make_session", _Session)
    with pytest.raises(ProviderError, match=r"202 \(bot challenge\)"):
        BallotpediaProvider().fetch_membership(
            {"page_url": "https://ballotpedia.org/Fort_Worth,_Texas"}
        )


def test_citycouncil_reads_the_person_beside_or_below_a_seat_title():
    url = "https://city.gov/Government/City-Council"
    beside = b"""<article><header><a href="/c/Mayor"><h2 class="list-item-title">Mayor</h2></a>
        Jim Holmes</header></article>
        <article><header><a href="/c/District-Five">
        <h2 class="list-item-title">District Five, Mayor Pro Tem</h2></a> George Chase</header>
        </article>
        <article><header><a href="/c/x"><h2 class="list-item-title">Mayor Dr. Jim Ross</h2></a>
        Mayor</header></article>"""
    assert [(row.full_name, row.title) for row in parse_council_page(beside, url)] == [
        ("Jim Holmes", "Mayor"),
        ("George Chase", "District Five, Mayor Pro Tem"),
        ("Jim Ross", "Mayor"),
    ]

    below = b"""<a href="/Mayor-Council/Mayor/Biography">Gina Ortiz Jones</a>
        <article><a href="/c/D9"><h2 class="list-item-title">District 9</h2>
        <p>Learn about District 9's councilmember, Elizabeth M. Beck. Find resources.</p></a>
        </article>
        <article><h2 class="list-item-title">District 10</h2>
        <p>District 10's councilmember, Dr. Jane Smith. Find resources.</p></article>
        <article><h2 class="list-item-title">City Council Agendas</h2><p>Meetings.</p></article>"""
    assert [(row.full_name, row.title) for row in parse_council_page(below, url)] == [
        ("Elizabeth M. Beck", "District 9"),
        ("Jane Smith", "District 10"),
        ("Gina Ortiz Jones", "Mayor"),
    ]


def test_citycouncil_wrong_seat_count_is_an_error(monkeypatch):
    url = "https://www.addisontx.gov/Government/City-Council"
    content = (
        b'<article><header><h2 class="list-item-title">Bruce Arfsten</h2> Mayor</header></article>'
    )
    monkeypatch.setattr(
        "citypods.providers.citycouncil.make_session",
        lambda: _Session({url: _Response(content=content, url=url)}),
    )
    provider = get_provider("citycouncil")
    assert len(provider.fetch_membership({"page_url": url, "expected_seats": 1})) == 1
    with pytest.raises(ProviderError, match="read 1 members, expected 7"):
        provider.fetch_membership({"page_url": url, "expected_seats": 7})
    with pytest.raises(ValueError, match="expected_seats"):
        provider.validate_membership_source({"page_url": url, "expected_seats": "7"})


def test_official_council_page_replaces_ballotpedia(tmp_path):
    ingest_provider_membership(
        tmp_path,
        "demo-tx",
        [MembershipRecord(body="City Council", full_name="Michael Crain")],
        provider="ballotpedia",
    )

    def names(on):
        rows = query_members(tmp_path, "demo-tx", body="City Council", on=on)
        return [row.full_name for row in rows]

    assert names(date(2026, 2, 1)) == ["Michael Crain"]
    ingest_provider_membership(
        tmp_path,
        "demo-tx",
        [
            MembershipRecord(
                body="City Council",
                full_name="Michael D. Crain",
                snapshot=True,
                observed_on=date(2026, 3, 1),
            )
        ],
        provider="citycouncil",
    )
    # Dates before the page was first read keep what was known then.
    assert names(date(2026, 2, 1)) == ["Michael Crain"]
    assert names(date(2026, 3, 1)) == ["Michael D. Crain"]


_LISTED = ["Ann Lee", "Bo Diaz", "Cal Moore"]
_MEETINGS = [date(2026, month, 1) for month in (9, 8, 7, 6)]


def _roll_call(*present: str, absent: tuple[str, ...] = ()) -> list[dict]:
    return [{"name": name, "status": "present"} for name in present] + [
        {"name": name, "status": "absent"} for name in absent
    ]


def test_roll_calls_report_unlisted_attendees_and_unnamed_members() -> None:
    calls = [(day, _roll_call("Ann Lee", "B. Díaz", "Dee Park")) for day in _MEETINGS]

    found = compare_roll_calls(_LISTED, calls, on=date(2026, 9, 15))

    assert found is not None
    assert (found.meetings, found.first, found.last) == (4, _MEETINGS[-1], _MEETINGS[0])
    assert found.unlisted == ("Dee Park",)
    assert found.unnamed == ("Cal Moore",)


@pytest.mark.parametrize(
    "extra",
    [
        {_MEETINGS[0]: _roll_call("Dee Park")},  # once
        {day: _roll_call("Dee Park") for day in _MEETINGS[2:]},  # left before the newest two
        {day: _roll_call(absent=("Dee Park",)) for day in _MEETINGS},  # never attends
        {day: _roll_call("Park") for day in _MEETINGS},  # presider cue
        {day: [{"name": "Dee Park", "status": "present", "section": "staff"}] for day in _MEETINGS},
    ],
)
def test_roll_calls_do_not_take_weak_evidence_for_membership(extra: dict) -> None:
    calls = [(day, _roll_call("Ann Lee") + extra.get(day, [])) for day in _MEETINGS]

    found = compare_roll_calls(_LISTED, calls, on=date(2026, 9, 15))

    assert found is not None
    assert found.unlisted == ()


def test_roll_calls_ignore_a_roster_naming_nobody_listed() -> None:
    calls = [(day, _roll_call("Ann Lee")) for day in _MEETINGS]
    calls += [(date(2026, month, 2), _roll_call("Dee Park")) for month in (9, 8)]

    found = compare_roll_calls(_LISTED, calls, on=date(2026, 9, 15))

    assert found is not None
    assert found.meetings == 4
    assert found.unlisted == ()


def test_roll_calls_need_enough_recent_meetings() -> None:
    calls = [(day, _roll_call("Ann Lee", "Dee Park")) for day in _MEETINGS]

    assert compare_roll_calls(_LISTED, calls[:3], on=date(2026, 9, 15)) is None
    assert compare_roll_calls(_LISTED, calls, on=date(2027, 6, 1)) is None
    assert compare_roll_calls([], calls, on=date(2026, 9, 15)) is None


def test_backfilled_roll_calls_add_missing_members_without_removing_any(tmp_path: Path) -> None:
    ingest_provider_membership(
        tmp_path,
        "demo-tx",
        [MembershipRecord(body="City Council", full_name=name) for name in _LISTED],
        provider="legistar",
    )
    records = {
        f"uid{day.month}": {
            "published": f"{day.isoformat()}T18:00:00+00:00",
            "body": f"City Council on {day.isoformat()} 6:00 PM",
            "minutes_roster": {"members": _roll_call("Ann Lee", "Dee Park")},
        }
        for day in _MEETINGS
    }

    assert backfill_roll_calls(tmp_path, "demo-tx", records, today=date(2026, 9, 15)) == 8
    assert backfill_roll_calls(tmp_path, "demo-tx", records, today=date(2026, 9, 15)) == 0

    members = query_members(tmp_path, "demo-tx", body="City Council", on=date(2026, 9, 15))
    assert [member.full_name for member in members] == [*_LISTED[:2], _LISTED[2], "Dee Park"]
    assert members[-1].sources == ("minutes",)


def test_backfill_skips_old_and_disjoint_rosters(tmp_path: Path) -> None:
    roster = {"members": _roll_call("Dee Park")}
    records = {
        "old": {"published": "2019-01-01", "body": "City Council", "minutes_roster": roster},
        "wrong": {
            "published": "2026-09-01",
            "body": "City Council",
            "minutes_roster": {**roster, "status": "disjoint@1"},
        },
    }

    assert backfill_roll_calls(tmp_path, "demo-tx", records, today=date(2026, 9, 15)) == 0
