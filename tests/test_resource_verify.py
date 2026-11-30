"""review/64 PR 3: verify() gate with an injected fetcher. Offline."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from citypods.resource_links import Candidate
from citypods.resource_verify import (
    FetchError,
    FetchResponse,
    VerifyResult,
    needs_reverify,
    next_status,
    renderable,
    verify,
)

NOW = datetime(2026, 11, 30, tzinfo=UTC)
HOST = "statutes.capitol.texas.gov"
URL = f"https://{HOST}/Docs/LG/htm/LG.211.htm"
CAND = Candidate("tx_statute", "Texas Local Government Code § 211.006", URL, (HOST,), "211.006")
PUBLIC = lambda host: ["93.184.216.34"]  # noqa: E731


class Fake:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def html(body="Sec. 211.006. Administrative appeal"):
    return FetchResponse(200, "text/html; charset=utf-8", body.encode())


def run(fake, cand=CAND, resolver=PUBLIC):
    return verify(cand, fetch_once=fake, now=NOW, resolver=resolver)


def test_ok_stamps_final_url_and_time():
    r = run(Fake(html()))
    assert r.ok and r.final_url == URL and r.verified_at == NOW.isoformat()


def test_soft_404_200_without_identifier_rejected():
    r = run(Fake(html("Section not found")))
    assert not r.ok and r.reject_reason == "soft_404_missing_identifier"


def test_needle_is_not_a_substring_of_a_longer_number():
    assert not run(Fake(html("Sec. 1211.0065 only"))).ok


def test_private_ip_rejected_before_fetch():
    fake = Fake(html())
    r = run(fake, resolver=lambda h: ["10.0.0.1"])
    assert not r.ok and r.reject_reason.startswith("url_rejected") and fake.urls == []


def test_off_allowlist_redirect_rejected_without_fetching_it():
    fake = Fake(FetchResponse(302, location="https://evil.example.net/x"), html())
    r = run(fake)
    assert not r.ok and r.reject_reason.startswith("url_rejected") and fake.urls == [URL]


def test_http_downgrade_redirect_rejected():
    fake = Fake(FetchResponse(301, location=f"http://{HOST}/x"))
    assert run(fake).reject_reason.startswith("url_rejected")


def test_private_ip_on_redirect_hop_rejected():
    calls = iter([["93.184.216.34"], ["169.254.169.254"]])
    fake = Fake(FetchResponse(302, location="/other"), html())
    r = run(fake, resolver=lambda h: next(calls))
    assert not r.ok and r.reject_reason.startswith("url_rejected") and len(fake.urls) == 1


def test_relative_redirect_followed_and_final_url_recorded():
    fake = Fake(FetchResponse(302, location="/Docs/LG/htm/LG.211.htm?x=1"), html())
    r = run(fake)
    assert r.ok and r.final_url.endswith("?x=1")


def test_redirect_loop_bounded():
    fake = Fake(*[FetchResponse(302, location="/a")] * 10)
    assert run(fake).reject_reason == "too_many_redirects"


@pytest.mark.parametrize("status", [404, 403, 500, 204])
def test_non_200_rejected(status):
    assert run(Fake(FetchResponse(status, "text/html", b"x"))).reject_reason == f"status_{status}"


def test_bad_content_type_and_empty_body():
    assert run(Fake(FetchResponse(200, "application/json", b"{}"))).reject_reason == "content_type"
    assert run(Fake(FetchResponse(200, "text/html", b""))).reject_reason == "empty_body"


def test_fetch_error_is_deferred_not_failed():
    r = run(Fake(FetchError("timeout")))
    assert not r.ok and r.deferred
    assert next_status("ok", r) == "ok" and next_status("recheck", r) == "recheck"


def test_pdf_packet_magic_number():
    cand = Candidate(
        "agenda_packet", "A", f"https://{HOST}/a.pdf", (HOST,), None, content_kind="pdf"
    )
    assert run(Fake(FetchResponse(200, "application/pdf", b"%PDF-1.7 x")), cand).ok
    assert (
        run(Fake(FetchResponse(200, "application/pdf", b"<html>")), cand).reject_reason
        == "not_a_pdf"
    )
    assert run(Fake(html("x")), cand).reject_reason == "content_type"


def test_status_lifecycle_and_render_gate():
    fail, good = VerifyResult(ok=False, reject_reason="status_404"), VerifyResult(ok=True)
    assert next_status(None, good) == "ok"
    assert next_status("ok", fail) == "recheck"
    assert next_status("recheck", fail) == "dead"
    assert next_status("recheck", good) == "ok"
    assert next_status("dead", fail) == "dead"
    assert renderable("ok") and renderable("recheck") and not renderable("dead")


def test_reverify_window():
    assert needs_reverify(None, NOW)
    assert needs_reverify("garbage", NOW)
    assert not needs_reverify((NOW - timedelta(days=29)).isoformat(), NOW)
    assert needs_reverify((NOW - timedelta(days=30)).isoformat(), NOW)
