"""Tests for the shared HTTP session: Retry-After clamping (B2) + per-host rate limiting (#39)."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from citypods.http import (
    _RETRY,
    GuardedHTTPAdapter,
    HostRateLimiter,
    StopRequested,
    _ClampedRetry,
    preflight_media_size,
    probe_source_media,
    source_media_is_gone,
)


class _Resp:
    """Minimal stand-in for a urllib3 response carrying a Retry-After header."""

    def __init__(self, retry_after):
        self.headers = {} if retry_after is None else {"Retry-After": retry_after}
        self.status = 429


class TestRetryAfterClamp:
    def test_long_retry_after_is_clamped(self):
        # A hostile/misconfigured Retry-After: 3600 must not stall the build for an hour.
        assert _RETRY.get_retry_after(_Resp("3600")) == _ClampedRetry.MAX_RETRY_AFTER_SECONDS

    def test_value_at_cap_is_unchanged(self):
        cap = _ClampedRetry.MAX_RETRY_AFTER_SECONDS
        assert _RETRY.get_retry_after(_Resp(str(cap))) == cap

    def test_short_retry_after_is_honored(self):
        assert _RETRY.get_retry_after(_Resp("5")) == 5

    def test_no_header_returns_none(self):
        assert _RETRY.get_retry_after(_Resp(None)) is None

    def test_policy_actually_consults_retry_after(self):
        # If this were False the clamp would be dead code (urllib3 skips get_retry_after).
        assert _RETRY.respect_retry_after_header is True

    def test_transport_retry_buckets_cover_connect_and_read(self):
        assert _RETRY.connect == 3
        assert _RETRY.read == 3
        assert _RETRY.status == 3

    def test_clamp_survives_copy(self):
        # urllib3 copies the Retry via new() during the loop; the subclass + cap must persist,
        # or a long Retry-After on a *later* attempt would hang the build.
        nxt = _RETRY.new()
        assert isinstance(nxt, _ClampedRetry)
        assert nxt.get_retry_after(_Resp("3600")) == _ClampedRetry.MAX_RETRY_AFTER_SECONDS


class TestHostRateLimiter:
    """#39: a per-registrable-domain concurrency cap shared by the requests session and the ffmpeg
    fetch paths, so a sharded burst never opens more than the configured number of simultaneous
    connections to one provider tenant."""

    @staticmethod
    def _burst(limiter, urls, threads):
        """Run ``threads`` workers that each hold ``limiter.slots(urls)`` briefly; return the peak
        observed concurrency inside the slot.

        A barrier holds every worker at the starting line until all ``threads`` have been
        created, so they all contend for the slot at once instead of trickling in over the
        20ms hold window -- making the peak deterministic rather than load/GIL-dependent."""
        active = [0]
        peak = [0]
        lock = threading.Lock()
        barrier = threading.Barrier(threads)

        def work():
            barrier.wait()
            with limiter.slots(urls):
                with lock:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                time.sleep(0.02)
                with lock:
                    active[0] -= 1

        ts = [threading.Thread(target=work, daemon=True) for _ in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        return peak[0]

    def test_concurrent_requests_to_one_host_serialize_to_the_cap(self):
        lim = HostRateLimiter()
        lim.configure({"granicus.com": 2})
        peak = self._burst(lim, ["https://archive-video.granicus.com/x.mp4"], threads=8)
        assert peak == 2  # never exceeds the configured cap under an 8-way burst

    def test_cap_of_one_fully_serializes(self):
        lim = HostRateLimiter()
        lim.configure({"swagit.com": 1})
        assert self._burst(lim, ["https://v.swagit.com/a.mp4"], threads=6) == 1

    def test_unconfigured_host_is_unlimited(self):
        lim = HostRateLimiter()
        lim.configure({"granicus.com": 1})
        # example.com has no configured cap → the no-op slot must let every worker run
        # concurrently. The barrier in _burst makes this deterministic: asserting the full
        # thread count (not just >= 2) actually proves no cap is applied, including a
        # regression that accidentally defaults unconfigured hosts to a small cap.
        threads = 5
        assert self._burst(lim, ["https://example.com/a.mp4"], threads=threads) == threads

    def test_registrable_domain_matches_any_subdomain(self):
        lim = HostRateLimiter()
        lim.configure({"granicus.com": 1})
        # archive-video.* and the bare apex both resolve to the granicus.com cap.
        assert lim._key_for("archive-video.granicus.com") == "granicus.com"
        assert lim._key_for("granicus.com") == "granicus.com"
        # A look-alike must NOT match (suffix is dotted).
        assert lim._key_for("evilgranicus.com") is None

    def test_longest_suffix_match_wins(self):
        lim = HostRateLimiter()
        lim.configure({"granicus.com": 5, "archive.granicus.com": 1})
        assert lim._key_for("x.archive.granicus.com") == "archive.granicus.com"

    def test_slots_dedupes_same_domain_so_one_call_takes_one_slot(self):
        # Two URLs on the same domain must consume ONE slot, not two — else a cap-1 multi-source
        # ffmpeg render would deadlock against itself.
        lim = HostRateLimiter()
        lim.configure({"granicus.com": 1})
        done = []

        def work():
            with lim.slots(["https://a.granicus.com/1.mp4", "https://b.granicus.com/2.mp4"]):
                done.append(True)

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(timeout=2.0)
        assert done == [True]  # completed without self-deadlock

    def test_local_paths_and_empty_are_no_ops(self):
        lim = HostRateLimiter()
        lim.configure({"granicus.com": 1})
        with lim.slots(["/tmp/cached.m4a", ""]):  # no host → no slot held
            pass
        with lim.slots([]):
            pass

    def test_nonpositive_caps_are_ignored(self):
        lim = HostRateLimiter()
        lim.configure({"granicus.com": 0, "swagit.com": -3})
        assert lim._key_for("x.granicus.com") is None
        assert lim._key_for("x.swagit.com") is None


class TestHostRateLimiterStopAware:
    """A queued slot wait yields ``StopRequested`` once the run's wall-clock budget expires,
    instead of blocking out the full queue."""

    def test_stop_firing_raises_instead_of_blocking(self):
        lim = HostRateLimiter()
        lim.configure({"granicus.com": 1})
        # Hold the only slot on a background thread so the foreground wait queues.
        holder_released = threading.Event()

        def hold():
            with lim.slots(["https://archive-video.granicus.com/x.mp4"]):
                holder_released.wait(timeout=2.0)

        t = threading.Thread(target=hold, daemon=True)
        t.start()
        try:
            with pytest.raises(StopRequested):
                with lim.slots(
                    ["https://archive-video.granicus.com/x.mp4"],
                    stop=lambda: True,
                    poll_seconds=0.01,
                ):
                    pass
        finally:
            holder_released.set()
            t.join()

    def test_stop_never_firing_still_acquires(self):
        lim = HostRateLimiter()
        lim.configure({"granicus.com": 1})
        with lim.slots(
            ["https://archive-video.granicus.com/x.mp4"], stop=lambda: False, poll_seconds=0.01
        ):
            pass  # acquired without raising

    def test_stop_does_not_leak_partially_acquired_slots(self):
        """Two distinct hosts, second blocked: stopping must release the first before raising, or
        the held semaphore would starve every other waiter on that host forever."""
        lim = HostRateLimiter()
        lim.configure({"granicus.com": 1, "swagit.com": 1})
        holder_released = threading.Event()

        def hold_swagit():
            with lim.slots(["https://v.swagit.com/a.mp4"]):
                holder_released.wait(timeout=2.0)

        t = threading.Thread(target=hold_swagit, daemon=True)
        t.start()
        try:
            with pytest.raises(StopRequested):
                with lim.slots(
                    ["https://archive-video.granicus.com/x.mp4", "https://v.swagit.com/a.mp4"],
                    stop=lambda: True,
                    poll_seconds=0.01,
                ):
                    pass
            # The granicus.com slot acquired before the swagit.com block must have been released.
            with lim.slots(["https://archive-video.granicus.com/x.mp4"]):
                pass
        finally:
            holder_released.set()
            t.join()


class Test403RetriedAsRateLimit:
    """#39 lifts the bespoke Granicus 403 retry into the shared layer: a 403 (provider throttle, not
    auth, since media bytes never go through requests) is now a retryable status."""

    def test_403_is_in_the_status_forcelist(self):
        assert 403 in _RETRY.status_forcelist

    def test_retry_after_clamp_is_preserved(self):
        # The B2 clamp must survive the #39 forcelist change.
        assert _RETRY.respect_retry_after_header is True
        assert _RETRY.get_retry_after(_Resp("3600")) == _ClampedRetry.MAX_RETRY_AFTER_SECONDS

    def test_only_idempotent_methods_retry(self):
        assert _RETRY.allowed_methods == frozenset({"GET", "HEAD"})


class TestGuardedAdapterHoldsHostSlot:
    def test_send_acquires_the_host_slot(self, monkeypatch):
        """The adapter holds the per-host slot for the network round-trip — concurrent sends to one
        host serialize to the cap (validated end-to-end through GuardedHTTPAdapter.send)."""
        from citypods import http as http_mod

        monkeypatch.setattr(http_mod, "validate_source_url", lambda *a, **k: None)
        http_mod.HOST_LIMITER.configure({"granicus.com": 2})

        active = [0]
        peak = [0]
        lock = threading.Lock()

        def fake_super_send(self, request, **kwargs):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.02)
            with lock:
                active[0] -= 1
            return SimpleNamespace(headers={})

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_super_send)
        adapter = GuardedHTTPAdapter()

        def work():
            adapter.send(SimpleNamespace(url="https://archive-video.granicus.com/x.mp4"))

        try:
            ts = [threading.Thread(target=work, daemon=True) for _ in range(8)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            assert peak[0] == 2
        finally:
            http_mod.HOST_LIMITER.configure({})  # reset the process-global singleton

    def test_slot_held_across_the_buffered_content_read_not_just_send(self, monkeypatch):
        """CR2-CP-10/H4: the host slot used to be released right after ``super().send()``, before
        the non-streaming path's buffered ``response.content`` read — the actual body transfer.
        Concurrent buffered downloads to the same host must still serialize to the cap."""
        from citypods import http as http_mod

        monkeypatch.setattr(http_mod, "validate_source_url", lambda *a, **k: None)
        http_mod.HOST_LIMITER.configure({"granicus.com": 2})

        active = [0]
        peak = [0]
        lock = threading.Lock()

        def fake_stream(amt=2**16, **kwargs):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.02)
            with lock:
                active[0] -= 1
            yield b"x" * 10

        def fake_send(self, request, **kwargs):
            resp = requests.Response()
            resp.status_code = 200
            resp.raw = SimpleNamespace(close=lambda: None, stream=lambda *a, **k: fake_stream())
            return resp

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
        adapter = GuardedHTTPAdapter()

        def work():
            adapter.send(
                SimpleNamespace(url="https://archive-video.granicus.com/x.mp4", method="GET")
            )

        try:
            ts = [threading.Thread(target=work, daemon=True) for _ in range(8)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            assert peak[0] == 2
        finally:
            http_mod.HOST_LIMITER.configure({})  # reset the process-global singleton


class TestGuardedAdapterTimeoutBackstop:
    """CR2-CP-09/M2: DEFAULT_TIMEOUT was defined but never applied — a caller that forgot
    timeout= would hang forever with no adapter-level backstop."""

    def test_applies_default_timeout_when_caller_omits_it(self, monkeypatch):
        from citypods import http as http_mod

        monkeypatch.setattr(http_mod, "validate_source_url", lambda *a, **k: None)
        captured = {}

        def fake_send(self, request, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(headers={})

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
        adapter = GuardedHTTPAdapter()
        adapter.send(SimpleNamespace(url="https://archive-video.granicus.com/x.mp4"))
        assert captured["timeout"] == http_mod.DEFAULT_TIMEOUT

    def test_preserves_explicit_timeout(self, monkeypatch):
        from citypods import http as http_mod

        monkeypatch.setattr(http_mod, "validate_source_url", lambda *a, **k: None)
        captured = {}

        def fake_send(self, request, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(headers={})

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
        adapter = GuardedHTTPAdapter()
        adapter.send(SimpleNamespace(url="https://archive-video.granicus.com/x.mp4"), timeout=5)
        assert captured["timeout"] == 5


class TestGuardedAdapterHeadExemption:
    """HEAD never transfers a body, so a big declared Content-Length isn't an over-buffering
    risk the way it is for a plain buffered GET (issue #497's media preflight needs HEAD on a
    legitimately multi-GB media URL to work at all)."""

    def test_head_with_oversized_content_length_does_not_raise(self, monkeypatch):
        from citypods import http as http_mod

        monkeypatch.setattr(http_mod, "validate_source_url", lambda *a, **k: None)

        def fake_send(self, request, **kwargs):
            return SimpleNamespace(headers={"Content-Length": str(500 * 1024 * 1024)})

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
        adapter = GuardedHTTPAdapter()
        request = SimpleNamespace(url="https://archive-video.granicus.com/x.mp4", method="HEAD")
        response = adapter.send(request)
        assert response.headers["Content-Length"] == str(500 * 1024 * 1024)

    def test_streamed_get_with_oversized_content_length_does_not_raise(self, monkeypatch):
        """A caller that explicitly streams (e.g. the ranged-GET preflight fallback) and never
        reads the body takes on the responsibility itself; only the buffered-by-default path
        needs the eager reject."""
        from citypods import http as http_mod

        monkeypatch.setattr(http_mod, "validate_source_url", lambda *a, **k: None)

        def fake_send(self, request, **kwargs):
            return SimpleNamespace(headers={"Content-Length": str(500 * 1024 * 1024)})

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
        adapter = GuardedHTTPAdapter()
        request = SimpleNamespace(url="https://archive-video.granicus.com/x.mp4", method="GET")
        response = adapter.send(request, stream=True)
        assert response.headers["Content-Length"] == str(500 * 1024 * 1024)

    def test_buffered_get_with_oversized_content_length_still_raises(self, monkeypatch):
        """Unchanged existing behavior: a normal (non-streamed) GET is still eager-rejected."""
        from citypods import http as http_mod
        from citypods.security import SecurityError

        monkeypatch.setattr(http_mod, "validate_source_url", lambda *a, **k: None)

        def fake_send(self, request, **kwargs):
            return SimpleNamespace(
                headers={"Content-Length": str(500 * 1024 * 1024)}, close=lambda: None
            )

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
        adapter = GuardedHTTPAdapter()
        request = SimpleNamespace(url="https://archive-video.granicus.com/x.mp4", method="GET")
        with pytest.raises(SecurityError):
            adapter.send(request)


class TestPreflightMediaSize:
    """Issue #497: HEAD-then-ranged-GET-fallback size check ahead of a direct ffmpeg fetch."""

    def _session(
        self,
        monkeypatch,
        head_headers=None,
        head_status=200,
        range_headers=None,
        range_status=206,
        validate=lambda *a, **k: None,
    ):
        from citypods import http as http_mod

        monkeypatch.setattr(http_mod, "validate_source_url", validate)

        def _fake_response(status_code, headers):
            resp = requests.Response()
            resp.status_code = status_code
            resp.headers.update(headers or {})
            # A bodyless response (HEAD, or a 206 this test never reads past headers for): give
            # ``.raw`` just enough surface for requests' auto-buffer-into-``.content`` path
            # (stream_requested=False for HEAD) to resolve to an empty body instead of crashing.
            resp.raw = SimpleNamespace(close=lambda: None, stream=lambda *a, **k: iter(()))
            return resp

        def fake_send(self, request, **kwargs):
            if request.method == "HEAD":
                return _fake_response(head_status, head_headers)
            return _fake_response(range_status, range_headers)

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
        return http_mod.make_session()

    def test_known_ok_from_head_content_length(self, monkeypatch):
        session = self._session(monkeypatch, head_headers={"Content-Length": "1000"})
        result = preflight_media_size(
            "https://archive-video.granicus.com/x.mp4", 2000, session=session
        )
        assert result.status == "known_ok"
        assert result.content_length == 1000

    def test_known_too_large_from_head_content_length(self, monkeypatch):
        session = self._session(monkeypatch, head_headers={"Content-Length": "5000"})
        result = preflight_media_size(
            "https://archive-video.granicus.com/x.mp4", 2000, session=session
        )
        assert result.status == "known_too_large"
        assert result.content_length == 5000

    def test_falls_back_to_ranged_get_when_head_omits_length(self, monkeypatch):
        session = self._session(
            monkeypatch,
            head_headers={},
            range_headers={"Content-Range": "bytes 0-0/9999"},
        )
        result = preflight_media_size(
            "https://archive-video.granicus.com/x.mp4", 2000, session=session
        )
        assert result.status == "known_too_large"
        assert result.content_length == 9999

    def test_unknown_when_neither_head_nor_range_discloses_a_size(self, monkeypatch):
        session = self._session(monkeypatch, head_headers={}, range_headers={})
        result = preflight_media_size(
            "https://archive-video.granicus.com/x.mp4", 2000, session=session
        )
        assert result.status == "unknown"
        assert result.content_length is None

    def test_error_response_content_length_is_not_trusted(self, monkeypatch):
        """CodeRabbit #800: a 403/404/5xx error page can carry its own small Content-Length —
        that must never be read as the real resource's size (a HEAD-disallowing CDN answering
        with a small error body would otherwise look "known_ok" for an actually huge source)."""
        session = self._session(
            monkeypatch,
            head_status=403,
            head_headers={"Content-Length": "50"},
            range_status=403,
            range_headers={"Content-Length": "50"},
        )
        result = preflight_media_size(
            "https://archive-video.granicus.com/x.mp4", 2000, session=session
        )
        assert result.status == "unknown"
        assert result.content_length is None

    def test_error_head_falls_back_to_a_successful_ranged_get(self, monkeypatch):
        """A HEAD that fails (ignored, so no size) can still resolve via a *successful* ranged
        GET — only the error response's own headers are untrusted, not the whole preflight."""
        session = self._session(
            monkeypatch,
            head_status=405,
            head_headers={"Content-Length": "50"},
            range_status=206,
            range_headers={"Content-Range": "bytes 0-0/9999"},
        )
        result = preflight_media_size(
            "https://archive-video.granicus.com/x.mp4", 2000, session=session
        )
        assert result.status == "known_too_large"
        assert result.content_length == 9999

    def test_security_error_propagates_instead_of_becoming_unknown(self, monkeypatch):
        """CodeRabbit #800: an SSRF/host-allowlist rejection must abort the fetch, not be treated
        as an inconclusive size that lets the caller proceed to hand the same URL to ffmpeg."""
        from citypods.security import SecurityError

        def _reject(*a, **k):
            raise SecurityError("blocked: resolves to a private IP")

        session = self._session(monkeypatch, validate=_reject)
        with pytest.raises(SecurityError):
            preflight_media_size("https://archive-video.granicus.com/x.mp4", 2000, session=session)


class _DocResponse:
    def __init__(self, url, body, content_type="text/html", status_code=200):
        self.url = url
        self.content = body
        self.headers = {"Content-Type": content_type}
        self.status_code = status_code
        self.closed = False

    def raise_for_status(self):
        return None

    def close(self):
        self.closed = True


class _DocSession:
    def __init__(self, responses):
        self.responses = responses
        self.requested = []
        self.headers_sent = []

    def get(self, url, timeout=None, headers=None, allow_redirects=None, hooks=None):
        self.requested.append(url)
        self.headers_sent.append(dict(headers or {}))
        return self.responses[url]


def test_a_document_redirect_off_the_allowlist_is_refused():
    """CodeRabbit on #2779: requests follows redirects inside the session, where the adapter
    checks SSRF targets but never the caller's provider allowlist, so an approved document URL
    could redirect to any other public host and hand back that host's bytes."""
    from citypods.http import _document_redirect_hook
    from citypods.security import SecurityError

    start = "https://fortworthgov.granicus.com/AgendaViewer.php?view_id=9&clip_id=4717"
    hook = _document_redirect_hook(
        start,
        allowed_hosts=("*.granicus.com",),
        wrapped_hosts=("www.fortworthtexas.gov", "fortworthtexas.gov"),
    )

    def redirect(location):
        return SimpleNamespace(url=start, headers={"Location": location})

    for allowed in (
        "/DocumentViewer.php?file=a.pdf",
        "https://archive-video.granicus.com/x.pdf",
        "https://www.fortworthtexas.gov/files/a.pdf",
        "https://docs.google.com/gview?url=https%3A%2F%2Fx.example%2Fa.pdf",
    ):
        assert hook(redirect(allowed)) is not None

    with pytest.raises(SecurityError):
        hook(redirect("https://evil.example/x.pdf"))


# Real cross-host document redirect chains, measured live 2026-12-04:
#   Austin (Swagit): /videos/45598/agenda -> 302 v2.swagit.com -> 301
#     swagit-attachments.granicus.com -> 200 application/pdf, 0 bytes.
#   Waco (PrimeGov): /Public/CompiledDocument?meetingTemplateId=1668 -> 302
#     pgwest.blob.core.windows.net/wacotexas/... -> 200 application/pdf, 324,766 bytes.
_AUSTIN_AGENDA = "https://austintx.new.swagit.com/videos/45598/agenda"
_AUSTIN_V2_PDF = (
    "https://v2.swagit.com/system/agendas/33459/original/"
    "document_CA64D73F-9341-747E-D82990B92A54D949.pdf"
)
_AUSTIN_ATTACHMENT_PDF = (
    "https://swagit-attachments.granicus.com/archive/agendas/33459/original/"
    "document_CA64D73F-9341-747E-D82990B92A54D949.pdf"
)
_WACO_DOCUMENT = (
    "https://wacotexas.primegov.com/Public/CompiledDocument"
    "?meetingTemplateId=1668&compileOutputType=1"
)
_WACO_BLOB_PDF = (
    "https://pgwest.blob.core.windows.net/wacotexas/Meetings/338/"
    "Agenda_20251231085749867.pdf?sv=2017-04-17&sr=b&sig=abc&sp=r"
)


def test_a_swagit_agenda_redirect_chain_keeps_its_two_granicus_owned_hops():
    """#2779: Austin's agenda URL is not a `403` for the project UA — it 302s to
    `v2.swagit.com` and that 301s to the Granicus-owned attachment CDN, so both hops of a
    legitimate chain must stay reachable (measured live 2026-12-04)."""
    from citypods.http import _document_redirect_hook
    from citypods.security import SecurityError, allowed_hosts_for_city

    allowed = allowed_hosts_for_city("swagit", "https://www.austintexas.gov")
    assert allowed == ("*.swagit.com", "*.granicus.com")
    for base, location in (
        (_AUSTIN_AGENDA, _AUSTIN_V2_PDF),
        (_AUSTIN_V2_PDF, _AUSTIN_ATTACHMENT_PDF),
    ):
        hook = _document_redirect_hook(base, allowed_hosts=allowed, wrapped_hosts=())
        redirect = SimpleNamespace(url=base, headers={"Location": location})
        assert hook(redirect) is not None

    hook = _document_redirect_hook(_AUSTIN_AGENDA, allowed_hosts=allowed, wrapped_hosts=())
    for refused in (
        "https://evil.example/x.pdf",
        # look-alike hosts that only *end* with the allowlisted label
        "https://v2.swagit.com.evil.example/x.pdf",
        "https://swagit-attachments.granicus.com.evil.example/x.pdf",
    ):
        with pytest.raises(SecurityError):
            hook(SimpleNamespace(url=_AUSTIN_AGENDA, headers={"Location": refused}))


def test_a_primegov_portal_may_redirect_to_its_own_tenants_storage():
    """#2779: Waco's PrimeGov compiled-document URL 302s to the storage account holding
    that tenant's PDFs (`onemeeting` has no host allowlist of its own), so the requested
    tenant's container must be reachable without widening anything else."""
    from citypods.http import _document_redirect_hook
    from citypods.security import SecurityError, allowed_hosts_for_city, city_website_hosts

    allowed = allowed_hosts_for_city("onemeeting", "https://www.waco-texas.com")
    wrapped = city_website_hosts("https://www.waco-texas.com")
    assert allowed is None  # this provider constrains its source URL, not the redirect
    hook = _document_redirect_hook(_WACO_DOCUMENT, allowed_hosts=allowed, wrapped_hosts=wrapped)
    assert hook(SimpleNamespace(url=_WACO_DOCUMENT, headers={"Location": _WACO_BLOB_PDF}))

    for refused in (
        # another tenant's container on the same shared storage account
        "https://pgwest.blob.core.windows.net/traviscotx/Meetings/1/Agenda.pdf",
        # a look-alike storage suffix or a sub-path that is not the tenant container
        "https://pgwest.blob.core.windows.net.evil.example/wacotexas/a.pdf",
        "https://pgwest.blob.core.windows.net/wacotexas.evil.example/a.pdf",
        "https://pgwest.blob.core.windows.net/other/wacotexas/a.pdf",
    ):
        with pytest.raises(SecurityError):
            hook(SimpleNamespace(url=_WACO_DOCUMENT, headers={"Location": refused}))

    for portal in (
        # a look-alike portal, the bare apex, and a deeper subdomain (two labels)
        "https://evilprimegov.com/Public/CompiledDocument?meetingTemplateId=1",
        "https://primegov.com/Public/CompiledDocument?meetingTemplateId=1",
        "https://a.b.primegov.com/Public/CompiledDocument?meetingTemplateId=1",
    ):
        lookalike = _document_redirect_hook(portal, allowed_hosts=None, wrapped_hosts=())
        with pytest.raises(SecurityError):
            lookalike(SimpleNamespace(url=portal, headers={"Location": _WACO_BLOB_PDF}))


def test_a_viewer_denial_is_unwrapped_before_a_worker_attempt(monkeypatch):
    """CodeRabbit on #2779: a Google viewer page can answer 403 while the PDF it wraps is
    fine, so the unwrap must run before a denial is handed to the provider Worker fallback."""
    from citypods.http import fetch_document_bytes

    monkeypatch.setenv("GRANICUS_PROXY_BASE_URL", "https://worker.example")
    monkeypatch.setenv("GRANICUS_PROXY_TOKEN", "secret")
    monkeypatch.delenv("SWAGIT_PROXY_BASE_URL", raising=False)
    monkeypatch.setattr("citypods.provider_request.validate_source_url", lambda *a, **k: None)
    monkeypatch.setattr("citypods.granicus_proxy.validate_source_url", lambda *a, **k: None)

    start = "https://city.granicus.com/AgendaViewer.php?view_id=1&clip_id=9"
    inner = "https://city.granicus.com/DocumentViewer.php?file=a.pdf&view=1"
    wrapped = (
        "https://docs.google.com/gview?url="
        + requests.utils.quote(inner, safe="")
        + "&embedded=true"
    )
    session = _DocSession(
        {
            start: _DocResponse(wrapped, b"<html>shell</html>", status_code=403),
            inner: _DocResponse(inner, b"%PDF-1.7 real", "application/pdf"),
        }
    )
    assert fetch_document_bytes(session, start) == (b"%PDF-1.7 real", "application/pdf")
    assert session.requested == [start, inner]  # no Worker attempt for a viewer shell


def test_a_swagit_agenda_url_denied_directly_gets_exactly_one_worker_attempt(monkeypatch):
    """#2779: an agenda URL that Swagit 403s must be retried through the Worker exactly once, and
    the retried document must come back as the real agenda text instead of the 403 body."""
    from citypods.http import fetch_document_bytes

    monkeypatch.setenv("SWAGIT_PROXY_BASE_URL", "https://worker.example")
    monkeypatch.setenv("SWAGIT_PROXY_TOKEN", "secret")
    monkeypatch.setattr("citypods.provider_request.validate_source_url", lambda *a, **k: None)
    monkeypatch.setattr("citypods.swagit_proxy.validate_source_url", lambda *a, **k: None)

    start = "https://austintx.new.swagit.com/videos/45598/agenda"
    worker = "https://worker.example/v1/swagit/austintx.new.swagit.com/videos/45598/agenda"
    session = _DocSession(
        {
            start: _DocResponse(start, b"Forbidden", status_code=403),
            worker: _DocResponse(worker, b"%PDF-1.7 recovered", "application/pdf"),
        }
    )
    assert fetch_document_bytes(session, start) == (b"%PDF-1.7 recovered", "application/pdf")
    assert session.requested == [start, worker]  # exactly one direct try plus one Worker retry


def test_fetch_document_bytes_unwraps_a_same_origin_google_viewer_redirect():
    from citypods.http import fetch_document_bytes

    start = "https://city.granicus.com/AgendaViewer.php?view_id=1&clip_id=9"
    inner = "https://city.granicus.com/DocumentViewer.php?file=a.pdf&view=1"
    wrapped = (
        "https://docs.google.com/gview?url="
        + requests.utils.quote(inner, safe="")
        + "&embedded=true"
    )
    session = _DocSession(
        {
            start: _DocResponse(wrapped, b"<html>shell</html>"),
            inner: _DocResponse(inner, b"%PDF-1.7 real", "application/pdf"),
        }
    )
    assert fetch_document_bytes(session, start) == (b"%PDF-1.7 real", "application/pdf")
    assert session.requested == [start, inner]


def _gview(inner: str) -> str:
    return (
        "https://docs.google.com/gview?url="
        + requests.utils.quote(inner, safe="")
        + "&embedded=true"
    )


_FW_VIEWER = "https://fortworthgov.granicus.com/AgendaViewer.php?view_id=9&clip_id=4717"
_FW_LEGISTAR_PDF = (
    "https://fortworthgov.legistar1.com/fortworthgov/meetings/2022/2/"
    "1221_A_CITY_COUNCIL_22-02-22_Meeting_Agenda.pdf"
)
_FW_WEBSITE_PDF = (
    "https://www.fortworthtexas.gov/files/assets/public/v/1/city-secretary/documents/"
    "calendar/2026-agendas/committees/liac-leg-amp-intergovernmental/"
    "12-01-2026-legislative-affairs.pdf"
)


def test_fetch_document_bytes_unwraps_a_viewer_redirect_to_the_customers_legistar_file_host():
    """#2779: Fort Worth's AgendaViewer wraps PDFs on fortworthgov.legistar1.com."""
    from citypods.http import fetch_document_bytes

    session = _DocSession(
        {
            _FW_VIEWER: _DocResponse(_gview(_FW_LEGISTAR_PDF), b"<html>shell</html>"),
            _FW_LEGISTAR_PDF: _DocResponse(_FW_LEGISTAR_PDF, b"%PDF-1.7 fw", "application/pdf"),
        }
    )
    assert fetch_document_bytes(session, _FW_VIEWER) == (b"%PDF-1.7 fw", "application/pdf")
    assert session.requested == [_FW_VIEWER, _FW_LEGISTAR_PDF]


def test_a_grouped_viewer_unwraps_the_pdf_the_city_hosts_on_its_own_website():
    """#2779: Fort Worth's AgendaViewer wraps a PDF on www.fortworthtexas.gov, which 403s the
    browser UA but serves the plain library UA."""
    from citypods.http import LIBRARY_USER_AGENT, fetch_document_bytes

    session = _DocSession(
        {
            _FW_VIEWER: _DocResponse(_gview(_FW_WEBSITE_PDF), b"<html>shell</html>"),
            _FW_WEBSITE_PDF: _DocResponse(_FW_WEBSITE_PDF, b"%PDF-1.7 fw-site", "application/pdf"),
        }
    )
    content, content_type = fetch_document_bytes(
        session,
        _FW_VIEWER,
        allowed_hosts=("*.granicus.com",),
        wrapped_hosts=("www.fortworthtexas.gov", "fortworthtexas.gov"),
    )
    assert (content, content_type) == (b"%PDF-1.7 fw-site", "application/pdf")
    assert session.headers_sent[-1] == {"User-Agent": LIBRARY_USER_AGENT}


def test_a_grouped_viewer_still_refuses_a_city_it_was_not_told_about():
    """Without ``wrapped_hosts`` the city website is not a viewer target (review/29)."""
    from citypods.http import fetch_document_bytes

    session = _DocSession({_FW_VIEWER: _DocResponse(_gview(_FW_WEBSITE_PDF), b"shell")})
    assert fetch_document_bytes(session, _FW_VIEWER)[0] == b"shell"
    assert session.requested == [_FW_VIEWER]


def test_the_unwrapped_city_hop_refuses_a_redirect_off_the_allowlist(monkeypatch):
    """The inner (wrapped) fetch follows redirects inside the session too, so it applies the
    same allowlist check as the first request instead of returning another host's bytes."""
    from citypods.http import fetch_document_bytes
    from citypods.security import SecurityError

    monkeypatch.setattr("citypods.http.validate_source_url", lambda *args, **kwargs: None)
    outer = _DocResponse(_gview(_FW_WEBSITE_PDF), b"<html>shell</html>")
    inner = _DocResponse(_FW_WEBSITE_PDF, b"%PDF-1.7 evil", "application/pdf")
    inner.headers["Location"] = "https://evil.example/fw.pdf"

    class Session(_DocSession):
        def get(self, url, timeout=None, headers=None, allow_redirects=None, hooks=None):
            self.requested.append(url)
            self.headers_sent.append(dict(headers or {}))
            response = outer if url != _FW_WEBSITE_PDF else inner
            hook = (hooks or {}).get("response")
            return hook(response) if hook is not None else response

    with pytest.raises(SecurityError):
        fetch_document_bytes(
            Session({}),
            _FW_VIEWER,
            allowed_hosts=("*.granicus.com",),
            wrapped_hosts=("www.fortworthtexas.gov", "fortworthtexas.gov"),
        )


@pytest.mark.parametrize(
    "inner",
    [
        # another customer's file host
        "https://dallascitycouncil.legistar1.com/x/meetings/a.pdf",
        # the bare apex and a lookalike suffix
        "https://legistar1.com/fortworthgov/a.pdf",
        "https://fortworthgov.legistar1.com.evil.example/a.pdf",
        "https://evil.fortworthgov.legistar1.com/a.pdf",
        # the city's own website is not trusted as a viewer target (review/29)
        "https://www.fortworthtexas.gov/files/assets/public/agenda.pdf",
        # plain http is never unwrapped
        "http://fortworthgov.legistar1.com/fortworthgov/a.pdf",
    ],
)
def test_a_granicus_viewer_cannot_reach_another_legistar_or_city_host(inner):
    from citypods.http import fetch_document_bytes

    session = _DocSession({_FW_VIEWER: _DocResponse(_gview(inner), b"shell")})
    assert fetch_document_bytes(session, _FW_VIEWER)[0] == b"shell"
    assert session.requested == [_FW_VIEWER]


def test_only_a_single_customer_label_gets_a_paired_legistar_host():
    from citypods.http import _paired_document_host

    assert _paired_document_host("fortworthgov.granicus.com") == "fortworthgov.legistar1.com"
    assert _paired_document_host("a.b.granicus.com") is None
    assert _paired_document_host("granicus.com") is None
    assert _paired_document_host("fortworthgov.legistar.com") is None
    assert _paired_document_host("city.example") is None


def test_a_non_granicus_viewer_cannot_reach_a_legistar_file_host():
    from citypods.http import fetch_document_bytes

    start = "https://fortworthgov.example/AgendaViewer.php"
    session = _DocSession({start: _DocResponse(_gview(_FW_LEGISTAR_PDF), b"shell")})
    assert fetch_document_bytes(session, start)[0] == b"shell"
    assert session.requested == [start]


def test_a_viewer_shell_error_status_does_not_block_the_unwrap():
    """Google's shell answers 200, 204 or a throttling error; only the document's status counts."""
    from citypods.http import fetch_document_bytes

    class _Throttled(_DocResponse):
        def raise_for_status(self):
            raise requests.HTTPError("429 Too Many Requests")

    session = _DocSession(
        {
            _FW_VIEWER: _Throttled(_gview(_FW_LEGISTAR_PDF), b""),
            _FW_LEGISTAR_PDF: _DocResponse(_FW_LEGISTAR_PDF, b"%PDF-1.7 fw", "application/pdf"),
        }
    )
    assert fetch_document_bytes(session, _FW_VIEWER)[0] == b"%PDF-1.7 fw"


def test_an_ordinary_error_status_still_raises():
    from citypods.http import fetch_document_bytes

    class _Missing(_DocResponse):
        def raise_for_status(self):
            raise requests.HTTPError("404 Not Found")

    url = "https://city.granicus.com/AgendaViewer.php?view_id=1&clip_id=9"
    with pytest.raises(requests.HTTPError):
        fetch_document_bytes(_DocSession({url: _Missing(url, b"")}), url)


def _offline_validation(monkeypatch):
    import citypods.http as http
    from citypods.security import validate_source_url

    seen = []

    def validate(url, *, allowed_hosts=None, resolve=True):
        seen.append((url, allowed_hosts))
        validate_source_url(url, allowed_hosts=allowed_hosts, resolve=False)

    monkeypatch.setattr(http, "validate_source_url", validate)
    return seen


def test_the_unwrapped_hop_passes_the_city_allowlist_plus_only_the_paired_host(monkeypatch):
    from citypods.http import fetch_document_bytes
    from citypods.security import allowed_hosts_for_city

    seen = _offline_validation(monkeypatch)
    allowed = allowed_hosts_for_city("granicus", "https://www.fortworthtexas.gov")
    session = _DocSession(
        {
            _FW_VIEWER: _DocResponse(_gview(_FW_LEGISTAR_PDF), b"shell"),
            _FW_LEGISTAR_PDF: _DocResponse(_FW_LEGISTAR_PDF, b"%PDF fw", "application/pdf"),
        }
    )
    assert fetch_document_bytes(session, _FW_VIEWER, allowed_hosts=allowed)[0] == b"%PDF fw"
    assert seen == [(_FW_LEGISTAR_PDF, (*allowed, "fortworthgov.legistar1.com"))]


def test_the_unwrapped_hop_is_refused_when_it_falls_outside_the_city_allowlist(monkeypatch):
    from citypods.http import fetch_document_bytes
    from citypods.security import SecurityError

    _offline_validation(monkeypatch)
    start = "https://city.granicus.com/MinutesViewer.php?view_id=1&clip_id=9"
    inner = "https://legistar1.granicus.com/City/minutes.pdf"
    session = _DocSession({start: _DocResponse(_gview(inner), b"shell")})
    with pytest.raises(SecurityError):
        fetch_document_bytes(session, start, allowed_hosts=("city.granicus.com",))
    assert session.requested == [start]


def test_document_fetches_use_the_city_allowlist_without_the_city_website():
    import citypods.stages as stages

    city = SimpleNamespace(provider="granicus", city_website="https://www.fortworthtexas.gov")
    assert stages._document_allowed_hosts(city) == ("*.granicus.com",)


def test_document_fetches_include_aux_provider_hosts():
    import citypods.stages as stages

    pf = SimpleNamespace(
        provider="granicus",
        city_website="https://www.pflugervilletx.gov",
        aux_provider="legistar",
        aux_source={"calendar_url": "https://pflugerville.legistar.com/Calendar.aspx"},
    )
    assert stages._document_allowed_hosts(pf) == ("*.granicus.com", "*.legistar.com")

    waco = SimpleNamespace(
        provider="swagit",
        city_website="https://www.waco-texas.com",
        aux_provider="onemeeting",
        aux_source={"portal_url": "https://wacotexas.primegov.com"},
    )
    assert stages._document_allowed_hosts(waco) == (
        "*.swagit.com",
        "*.granicus.com",
        "wacotexas.primegov.com",
    )

    unknown = SimpleNamespace(
        provider="granicus",
        city_website="https://example.gov",
        aux_provider="future-provider",
        aux_source={},
    )
    assert stages._document_allowed_hosts(unknown) == ("*.granicus.com",)


def test_fetch_document_bytes_ignores_a_viewer_redirect_to_another_host():
    from citypods.http import fetch_document_bytes

    start = "https://city.granicus.com/AgendaViewer.php?view_id=1&clip_id=9"
    wrapped = "https://docs.google.com/gview?url=https%3A%2F%2Fevil.example%2Fx.pdf&embedded=true"
    session = _DocSession({start: _DocResponse(wrapped, b"shell")})
    assert fetch_document_bytes(session, start)[0] == b"shell"
    assert session.requested == [start]


def test_fetch_document_bytes_leaves_ordinary_responses_alone():
    from citypods.http import fetch_document_bytes

    url = "https://city.example/agenda.pdf"
    session = _DocSession({url: _DocResponse(url, b"%PDF-1.4", "application/pdf")})
    assert fetch_document_bytes(session, url) == (b"%PDF-1.4", "application/pdf")
    assert session.requested == [url]


def test_fetch_document_bytes_unwraps_a_viewer_redirect_to_a_sibling_granicus_host():
    from citypods.http import fetch_document_bytes

    start = "https://city.granicus.com/MinutesViewer.php?view_id=1&clip_id=9&doc_id=x"
    inner = "https://legistar1.granicus.com/City/meetings/2026/10/minutes.pdf"
    wrapped = (
        "https://docs.google.com/gview?url="
        + requests.utils.quote(inner, safe="")
        + "&embedded=true"
    )
    session = _DocSession(
        {
            start: _DocResponse(wrapped, b"<html>Loading...</html>"),
            inner: _DocResponse(inner, b"%PDF-1.7 minutes", "application/pdf"),
        }
    )
    assert fetch_document_bytes(session, start) == (b"%PDF-1.7 minutes", "application/pdf")
    assert session.requested == [start, inner]


def test_a_granicus_viewer_cannot_steer_the_fetch_to_a_lookalike_host():
    from citypods.http import fetch_document_bytes

    start = "https://city.granicus.com/MinutesViewer.php?view_id=1&clip_id=9"
    inner = "https://granicus.com.evil.example/x.pdf"
    wrapped = (
        "https://docs.google.com/gview?url="
        + requests.utils.quote(inner, safe="")
        + "&embedded=true"
    )
    session = _DocSession({start: _DocResponse(wrapped, b"shell")})
    assert fetch_document_bytes(session, start)[0] == b"shell"
    assert session.requested == [start]


def test_a_non_granicus_viewer_cannot_reach_a_granicus_host():
    from citypods.http import fetch_document_bytes

    start = "https://city.example/MinutesViewer.php"
    inner = "https://legistar1.granicus.com/x.pdf"
    wrapped = (
        "https://docs.google.com/gview?url="
        + requests.utils.quote(inner, safe="")
        + "&embedded=true"
    )
    session = _DocSession({start: _DocResponse(wrapped, b"shell")})
    assert fetch_document_bytes(session, start)[0] == b"shell"


@pytest.mark.parametrize(("status", "gone"), [(404, True), (410, True), (403, False), (206, False)])
def test_source_media_is_gone_only_on_not_found(status, gone):
    session = MagicMock()
    session.get.return_value.status_code = status
    session.get.return_value.headers = {}
    assert source_media_is_gone("https://x.example/v.mp4", session=session) is gone


@pytest.mark.parametrize(
    ("total", "body", "gone"),
    [
        (1245, b"<!DOCTYPE html><head><title>404 - File or directory not found.</title>", True),
        (1245, b"<!DOCTYPE html><head><title>Just a moment...</title>", False),
        (1245, b"\x00\x00\x00\x20ftypisom", False),
        (5_000_000, b"<html><title>404</title>", False),
    ],
)
def test_source_media_is_gone_when_an_error_page_stands_in_for_it(total, body, gone):
    session = MagicMock()
    response = session.get.return_value
    response.status_code = 206
    response.headers = {"Content-Range": f"bytes 0-{total - 1}/{total}"}
    response.iter_content.return_value = iter([body])
    assert source_media_is_gone("https://x.example/v.mp4", session=session) is gone


def test_source_media_is_not_gone_when_unreachable():
    session = MagicMock()
    session.get.side_effect = requests.ConnectionError("down")
    assert source_media_is_gone("https://x.example/v.mp4", session=session) is False


@pytest.mark.parametrize(
    ("url", "body", "gone"),
    [
        ("https://archive-video.granicus.com/a/a_1.mp4", b"<Code>AccessDenied</Code>", True),
        ("https://archive-video.granicus.com/a/a_1.mp4", b"<title>403 Forbidden</title>", False),
        ("https://other.example/a.mp4", b"<Code>AccessDenied</Code>", False),
    ],
)
def test_source_media_is_gone_when_the_public_archive_denies_a_missing_file(url, body, gone):
    session = MagicMock()
    response = session.get.return_value
    response.status_code = 403
    response.headers = {}
    response.iter_content.return_value = iter([body])
    assert source_media_is_gone(url, session=session) is gone


_ARCHIVE_URL = "https://archive-video.granicus.com/sanantonio/sanantonio_1.mp4"


def _answer(status, body=b""):
    response = MagicMock()
    response.status_code = status
    response.headers = {}
    response.iter_content.return_value = iter([body])
    return response


@pytest.mark.parametrize(
    ("relayed", "verdict"),
    [
        (_answer(403, b"<Error><Code>AccessDenied</Code></Error>"), "gone"),
        (_answer(403, b"<title>403 Forbidden</title>"), "unknown"),
        (_answer(206), "ok"),
        (_answer(502), "unknown"),
        (_answer(404), "unknown"),  # the Worker's own "not found", not the archive's
    ],
)
def test_archive_403_is_asked_again_through_the_worker(monkeypatch, relayed, verdict):
    monkeypatch.setenv("GRANICUS_PROXY_BASE_URL", "https://worker.example")
    monkeypatch.setenv("GRANICUS_PROXY_TOKEN", "secret")
    monkeypatch.setattr("citypods.granicus_proxy.validate_source_url", lambda *_a, **_k: None)
    session = MagicMock()
    session.get.side_effect = [_answer(403, b"<title>Request blocked</title>"), relayed]
    lines = []

    assert probe_source_media(_ARCHIVE_URL, session=session, log=lines.append) == verdict

    worker_call = session.get.call_args_list[1]
    assert worker_call.args[0] == ("https://worker.example/v1/archive/sanantonio/sanantonio_1.mp4")
    assert worker_call.kwargs["headers"]["Authorization"] == "Bearer secret"
    assert lines == [
        f"source media probe verdict={verdict} direct=403 worker={relayed.status_code}"
    ]


def test_archive_403_stays_unknown_without_a_worker(monkeypatch):
    monkeypatch.delenv("GRANICUS_PROXY_BASE_URL", raising=False)
    monkeypatch.delenv("GRANICUS_PROXY_TOKEN", raising=False)
    session = MagicMock()
    session.get.return_value = _answer(403, b"<title>Request blocked</title>")

    assert probe_source_media(_ARCHIVE_URL, session=session) == "unknown"
    assert session.get.call_count == 1


def test_other_hosts_are_never_relayed(monkeypatch):
    monkeypatch.setenv("GRANICUS_PROXY_BASE_URL", "https://worker.example")
    monkeypatch.setenv("GRANICUS_PROXY_TOKEN", "secret")
    session = MagicMock()
    session.get.return_value = _answer(403, b"<Code>AccessDenied</Code>")

    assert probe_source_media("https://other.example/a.mp4", session=session) == "unknown"
    assert session.get.call_count == 1


@pytest.mark.parametrize(("status", "requests_made"), [(206, 1), (404, 1), (502, 2)])
def test_a_definite_answer_is_asked_for_once_without_retries(monkeypatch, status, requests_made):
    session = MagicMock()
    session.get.side_effect = lambda *_a, **_k: _answer(status)
    made = []

    def factory(**kwargs):
        made.append(kwargs)
        return session

    monkeypatch.setattr("citypods.http.make_session", factory)

    assert probe_source_media(_ARCHIVE_URL) == probe_source_media(_ARCHIVE_URL)
    assert session.get.call_count == requests_made
    assert made == [{"retries": False}] * requests_made


def test_an_archive_url_that_names_no_file_is_gone_without_a_request():
    session = MagicMock()
    url = "https://archive-video.granicus.com/fortworthgov/"

    assert probe_source_media(url, session=session) == "gone"
    session.get.assert_not_called()
