"""Shared HTTP session: polite User-Agent, transient-error retries, and an SSRF/abuse guard.

Every session returned by :func:`make_session` validates each outbound request — and each
redirect hop — against :func:`citypods.security.validate_source_url` (https-only, resolve the
host and reject private/loopback/link-local IPs), caps redirects, refuses oversized responses,
and retries transient failures (429/5xx, connection resets) with exponential backoff. See
``citypods/security.py`` for the trust-boundary rationale (audit #S1).

It also enforces a **per-host concurrency cap** (issue #39 / per-provider rate limiting) via the
process-global :data:`HOST_LIMITER`: every adapter ``send`` acquires the target host's slot, and
the ffmpeg fetch paths (``citypods/media.py``) acquire the *same* limiter, so a sharded burst of
workers never opens more than the configured number of simultaneous connections to one provider
tenant (the cause of the Granicus/Swagit ``403`` + truncated-fetch storm under H6b sharding).
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatch
from functools import partial
from typing import Literal
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from citypods.granicus_proxy import GranicusWorkerFallback
from citypods.security import (
    MAX_REDIRECTS,
    MAX_RESPONSE_BYTES,
    SecurityError,
    validate_source_url,
)

# The Granicus media CDN (archive-video.granicus.com) 403s non-browser User-Agents. The original
# ``citypods/0.1`` UA and ffmpeg's default ``Lavf/…`` were both blocked (#293). A first fix used
# ``Mozilla/5.0 (compatible; citypods/0.1; …)``, which passed briefly but Granicus CDN later also
# blocked the ``(compatible; citypods/…)`` bot-disclosure form. A plain Chrome-on-Linux UA is the
# only reliable option; citypods identity lives in the +URL comment that browsers include anyway.
# ``citypods/media.py`` passes this same string to ffmpeg/ffprobe via ``-user_agent``.
# The ``tests/live`` media-fetch contract check guards against a regression.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 30
# The plain library identity, used only for a document a city hosts on its *own* website (a
# viewer-wrapped document): Fort Worth serves that PDF to this UA and answers the browser UA above
# with an Akamai 403 (verified 2026-12-04). Provider hosts keep USER_AGENT.
LIBRARY_USER_AGENT = requests.utils.default_user_agent()
_MAX_RETRY_AFTER_SECONDS = 120


def clamped_retry_after_seconds(
    headers: Mapping[str, str], *, now: datetime | None = None
) -> float | None:
    """Parse ``Retry-After`` and cap it so one response cannot stall a whole worker."""
    value = headers.get("Retry-After")
    if value is None:
        return None
    value = str(value).strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime

            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        seconds = (retry_at - (now or datetime.now(UTC))).total_seconds()
    return min(max(0.0, seconds), _MAX_RETRY_AFTER_SECONDS)


# Retry transient failures (connection resets, 429s, 5xx) with exponential backoff. At ~80+
# feeds across a handful of shared provider tenants, an occasional blip shouldn't mark a city
# `error` for the whole run (which can file a false-positive feed-health issue). GET/HEAD only;
# we never retry non-idempotent verbs.
class _ClampedRetry(Retry):
    """Honor ``Retry-After`` but **cap** it. A provider returning ``Retry-After: 3600`` would
    otherwise hang the whole build for an hour inside urllib3's retry sleep (observed from a
    Granicus 429). Clamping keeps politeness for short, legitimate delays without letting one
    hostile/misconfigured header stall the run; a request that still fails after the bounded
    retries surfaces as a ``ProviderError`` so the next scheduled run retries cleanly."""

    # Longest we'll wait on a single Retry-After before falling back to plain backoff.
    MAX_RETRY_AFTER_SECONDS = _MAX_RETRY_AFTER_SECONDS

    def get_retry_after(self, response):
        return clamped_retry_after_seconds(response.headers)


# ``403`` is in the forcelist on purpose (issue #39): media bytes go to ffmpeg, never through this
# session, so every ``403`` a ``requests`` call sees here is a provider *rate-limit* signal — not an
# auth failure (Granicus ``DownloadFile.php`` throttles a concurrent caller with 403, not 429).
# Retrying it with backoff generalizes the bespoke Granicus retry that used to live in
# ``providers/granicus.py``.
_RETRY = _ClampedRetry(
    # Set transport buckets explicitly: status retries alone do not cover a provider that accepts
    # a connection and then stalls while reading its response (the Audio 200 failure mode).
    total=3,
    connect=3,
    read=3,
    status=3,
    backoff_factor=0.5,  # 0.5s, 1s, 2s
    status_forcelist=(403, 429, 500, 502, 503, 504),
    allowed_methods=frozenset({"GET", "HEAD"}),
    raise_on_status=False,
    respect_retry_after_header=True,  # honored, but clamped to MAX_RETRY_AFTER_SECONDS above
)


class StopRequested(Exception):
    """Raised by a coordination wait (host rate limit, distributed lease, source cache) when the
    caller's ``stop`` predicate fires before the wait could acquire its slot.

    These waits are otherwise unbounded — or bounded only by *another* thread's own work timeout —
    so without this a worker idle past the run's wall-clock budget still blocks on a queue position
    instead of yielding immediately (audio workflow review, 2026-06)."""


class HostRateLimiter:
    """Process-global per-registrable-domain concurrency cap (issue #39).

    Sharded ``audio.yml``/``asr.yml`` (H6b) run several workers per job, each concentrated on a few
    sources that share one provider CDN — which throttles the burst (Granicus ``403``; Swagit short
    responses ffmpeg copies and "succeeds" on). This bounds the number of *simultaneous* in-flight
    requests to each provider host across all worker threads in the process, so the burst stays
    polite inside the process. Cross-shard media coordination is handled separately by
    ``provider_distributed_leases`` in the ffmpeg/ffprobe media paths.

    Keyed by **registrable domain** (e.g. ``granicus.com``), not a provider short-name, because
    Swagit is Granicus-owned and serves media from ``*.granicus.com`` — keying by the host the
    tenant actually sees makes the shared-CDN case correct. Configured once at run start via
    :meth:`configure`; both :class:`GuardedHTTPAdapter` and the ffmpeg fetch paths in
    ``citypods/media.py`` acquire :meth:`slot` so a single cap covers requests *and* ffmpeg.
    """

    def __init__(self) -> None:
        self._limits: dict[str, int] = {}
        self._sems: dict[str, threading.BoundedSemaphore] = {}
        self._guard = threading.Lock()

    def configure(self, limits: Mapping[str, int] | None) -> None:
        """Set the per-domain caps (``{"granicus.com": 2, ...}``); a non-positive cap is ignored.

        Replaces any prior config and drops cached semaphores so they're rebuilt under the new caps.
        Call once before workers start (resettable for tests)."""
        cleaned: dict[str, int] = {}
        for key, value in (limits or {}).items():
            try:
                cap = int(value)
            except (TypeError, ValueError):
                continue
            if cap > 0:
                cleaned[str(key).strip().lower()] = cap
        with self._guard:
            self._limits = cleaned
            self._sems = {}

    def _key_for(self, host: str) -> str | None:
        """The configured domain governing ``host`` (exact or dotted-suffix; longest wins)."""
        host = (host or "").lower()
        best: str | None = None
        for key in self._limits:  # _limits is rebound atomically by configure(), safe to iterate
            if host == key or host.endswith("." + key):
                if best is None or len(key) > len(best):
                    best = key
        return best

    def _sem_for_key(self, key: str) -> threading.BoundedSemaphore:
        """The (lazily created) semaphore for an already-resolved configured domain ``key``."""
        with self._guard:
            sem = self._sems.get(key)
            if sem is None:
                sem = threading.BoundedSemaphore(self._limits[key])
                self._sems[key] = sem
            return sem

    def slot(
        self, url: str, *, stop: Callable[[], bool] | None = None, poll_seconds: float = 1.0
    ) -> _Slots:
        """Hold the cap slot for ``url``'s host. No-op when the host has no configured cap.

        ``stop``, if given, is polled every ``poll_seconds`` while waiting; if it fires before the
        slot is acquired, raises :class:`StopRequested` instead of blocking further."""
        return self.slots([url], stop=stop, poll_seconds=poll_seconds)

    def slots(
        self,
        urls: Iterable[str],
        *,
        stop: Callable[[], bool] | None = None,
        poll_seconds: float = 1.0,
    ) -> _Slots:
        """Hold the cap slots for every distinct configured host among ``urls`` (ffmpeg may read
        several remote sources in one invocation). Domains are deduped and acquired in a fixed
        (sorted) order so two concurrent multi-source renders can't deadlock. Local-file inputs and
        unconfigured hosts contribute nothing.

        ``stop``/``poll_seconds``: see :meth:`slot`."""
        keys: set[str] = set()
        for url in urls:
            key = self._key_for((urlsplit(url).hostname or "").lower())
            if key is not None:
                keys.add(key)
        return _Slots(self, sorted(keys), stop=stop, poll_seconds=poll_seconds)


class _Slots:
    """Context manager that acquires/releases a fixed, sorted set of host semaphores together."""

    def __init__(
        self,
        limiter: HostRateLimiter,
        keys: list[str],
        *,
        stop: Callable[[], bool] | None = None,
        poll_seconds: float = 1.0,
    ) -> None:
        self._limiter = limiter
        self._keys = keys
        self._stop = stop
        self._poll_seconds = poll_seconds

    def __enter__(self) -> None:
        self._acquired: list[threading.BoundedSemaphore] = []
        for key in self._keys:
            sem = self._limiter._sem_for_key(key)
            if self._stop is None:
                sem.acquire()
            else:
                while not sem.acquire(timeout=self._poll_seconds):
                    if self._stop():
                        for held in reversed(self._acquired):
                            held.release()
                        self._acquired = []
                        raise StopRequested(f"host rate limit wait for {key!r} stopped")
            self._acquired.append(sem)

    def __exit__(self, *_exc: object) -> None:
        for sem in reversed(self._acquired):
            sem.release()


# One limiter for the whole process; configured from site_config (``provider_rate_limits``) at the
# start of ``citypods.run.build`` before any fetching, and shared with the ffmpeg paths in media.py.
HOST_LIMITER = HostRateLimiter()


def _redact_url(url: str) -> str:
    """Strip query/fragment so signed params (S3/B2 auth, tokens) never land in an error message."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


class _CappedRaw:
    """Proxies a urllib3 raw response so bytes are counted as they stream through.

    Hooking ``.stream``/``.read`` lets the cap ride along the normal, fully-supported
    ``requests.Response.content``/``.iter_content()`` reading path. This deliberately avoids
    writing ``Response._content``/``_content_consumed`` directly — those are private
    implementation details requests doesn't guarantee across releases.
    """

    def __init__(self, raw, url: str) -> None:
        self._raw = raw
        self._url = url
        self._total = 0

    def _account(self, n: int) -> None:
        self._total += n
        if self._total > MAX_RESPONSE_BYTES:
            raise SecurityError(
                f"response from {_redact_url(self._url)} exceeds cap {MAX_RESPONSE_BYTES} bytes"
            )

    def stream(self, amt=2**16, **kwargs):
        for chunk in self._raw.stream(amt, **kwargs):
            self._account(len(chunk))
            yield chunk

    def read(self, amt=None, *args, **kwargs):
        data = self._raw.read(amt, *args, **kwargs)
        self._account(len(data))
        return data

    def __getattr__(self, name):
        return getattr(self._raw, name)


class GuardedHTTPAdapter(HTTPAdapter):
    """An adapter that validates the target of every request it sends (and retries transient
    failures via the shared ``_RETRY`` policy).

    requests routes the initial request *and* each redirect through the mounted adapter, so
    checking here blocks redirect-to-internal as well as the first hop. The host allowlist is
    enforced separately at config load (it needs the provider/city); here we enforce the
    universal invariants: https-only and no private/loopback/link-local destination.
    """

    def send(self, request, **kwargs):
        validate_source_url(request.url, resolve=True)
        # DEFAULT_TIMEOUT is a backstop, not the primary contract: every current call site is
        # disciplined about passing timeout= explicitly, but a future caller that forgets must
        # not hang forever with no adapter-level cap (CR2-CP-09/M2).
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = DEFAULT_TIMEOUT
        stream_requested = kwargs.get("stream", False)
        kwargs["stream"] = True
        # Per-host concurrency cap (#39): hold the provider's slot for the whole network
        # round-trip *and* the buffered body read below (CR2-CP-10/H4) — that read is the actual
        # data transfer for the non-streaming (default) path, so releasing the slot before it
        # would let concurrent buffered downloads to the same host bypass the cap entirely.
        with HOST_LIMITER.slot(request.url):
            response = super().send(request, **kwargs)
            length = response.headers.get("Content-Length")
            # Only fast-fail on the declared size when a body might actually get auto-buffered
            # into ``.content`` below — the case this cap exists to protect (see class
            # docstring). Two exemptions:
            #  * HEAD never has a body, regardless of the ``stream`` kwarg — the header only
            #    describes what a GET *would* return, so there's nothing here to buffer.
            #  * A caller that explicitly asked to stream (e.g. a Range preflight that reads no
            #    body at all — ``citypods.http.preflight_media_size``) takes responsibility for
            #    its own bytes; the incremental ``_CappedRaw`` wrapper below still bounds it if
            #    it *does* read.
            # Before this, a plain HEAD on a legitimately large media URL (which has no body to
            # buffer) tripped this the same as an oversized buffered GET.
            if (
                getattr(request, "method", None) != "HEAD"
                and not stream_requested
                and length is not None
                and length.isdigit()
                and int(length) > MAX_RESPONSE_BYTES
            ):
                response.close()
                raise SecurityError(
                    f"response from {_redact_url(request.url)} is {length} bytes, "
                    f"exceeds cap {MAX_RESPONSE_BYTES}"
                )
            raw = getattr(response, "raw", None)
            if raw is None:
                return response
            response.raw = _CappedRaw(raw, request.url)
            if not stream_requested:
                # Caller asked for a buffered response (the default): force the (now capped) read
                # through the public `.content` property so an oversized or missing/incorrect
                # Content-Length response can't be fully buffered into memory unchecked, and so
                # the cap is enforced at the same point a RequestException would otherwise
                # surface.
                try:
                    _ = response.content
                finally:
                    response.close()
        return response


def make_session(*, retries: bool = True) -> requests.Session:
    """A guarded session; ``retries=False`` for a caller that handles failed statuses itself."""
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    session.max_redirects = MAX_REDIRECTS
    adapter = GuardedHTTPAdapter(max_retries=_RETRY if retries else 0)
    session.mount("https://", adapter)
    session.mount("http://", adapter)  # guarded too: rejected at send (https-only)
    return session


def fetch_document_bytes(
    session: requests.Session,
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    allowed_hosts: Iterable[str] | None = None,
    wrapped_hosts: Iterable[str] | None = None,
) -> tuple[bytes, str]:
    """Fetch one document through the guarded session and return bounded buffered bytes.

    ``GuardedHTTPAdapter`` validates every redirect, applies retries, and caps buffered response
    bytes before this helper reads ``response.content``. Keeping document callers on this narrow
    helper makes that security boundary explicit rather than relying on each stage to remember it.

    ``allowed_hosts`` is the caller's host allowlist (``allowed_hosts_for_city``). When given, the
    document a viewer redirect wraps must match it too, except for the one exact host that
    :func:`_paired_document_host` derives from the requested host.

    ``wrapped_hosts`` is the city's *own* website host allowlist. A portal viewer may wrap a PDF
    the city hosts on that site rather than on a provider host (#2779), and only a caller that
    knows the city (and so its ``city_website``) passes it; it never widens a direct document.
    """
    from citypods.provider_request import WORKER_FALLBACK_STATUSES
    from citypods.provider_request import get as provider_get

    wrapped = tuple(wrapped_hosts or ())

    def _target(resp) -> str | None:
        # Read the redirect target before any status: Google's viewer shell answers 200, 204 or
        # an error page depending on its mood, and none of that says anything about the document.
        return _viewer_target(url, getattr(resp, "url", None), wrapped_hosts=wrapped)

    # A redirect is validated against the caller's allowlist before ``requests`` follows it: the
    # guarded adapter only checks SSRF targets, so an approved URL could otherwise redirect to
    # another public host and hand back that host's bytes.
    hooks = {
        "response": _document_redirect_hook(url, allowed_hosts=allowed_hosts, wrapped_hosts=wrapped)
    }
    hooked_get = partial(session.get, hooks=hooks)
    # Unwrap a viewer shell before treating a denied status as a denial, so a valid PDF behind a
    # 403 viewer page is still recovered. Only a document fetch that was denied outright (a
    # Swagit agenda URL) goes to its Workers, exactly once, through the shared provider policy.
    try:
        response = hooked_get(url, timeout=timeout, allow_redirects=True)
    except requests.RequestException:
        response = provider_get(
            session, url, timeout=timeout, allow_redirects=True, direct_get=hooked_get
        )
    else:
        if _target(response) is None and response.status_code in WORKER_FALLBACK_STATUSES:
            cached = response
            response = provider_get(
                session,
                url,
                timeout=timeout,
                allow_redirects=True,
                direct_get=lambda *_a, **_k: cached,
            )
    inner = _target(response)
    try:
        if inner is None:
            response.raise_for_status()
            return response.content, response.headers.get("Content-Type", "")
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    # The portal redirected to a Google Docs viewer page for its own document; that page is a
    # JavaScript shell, so fetch the document it wraps (one hop, from a host the portal owns).
    inner_host = (urlsplit(inner).hostname or "").lower()
    city_wrapped = _host_matches(inner_host, wrapped)
    allowed = tuple(allowed_hosts or ())
    if allowed_hosts is not None or city_wrapped:
        paired = _paired_document_host((urlsplit(url).hostname or "").lower())
        if paired is not None and inner_host == paired:
            allowed += (paired,)
        validate_source_url(inner, allowed_hosts=allowed + wrapped, resolve=True)
    # The inner fetch follows redirects inside the session too, so it gets the same allowlist
    # check: a wrapped city PDF could otherwise 302 to another public host's bytes.
    inner_hooks = {
        "response": _document_redirect_hook(inner, allowed_hosts=allowed, wrapped_hosts=wrapped)
    }
    # A city serves its own files to a non-spoofed client and 403s the browser UA above, so a
    # city-website document is fetched with the plain library UA instead.
    if city_wrapped:
        inner_response = session.get(
            inner,
            timeout=timeout,
            headers={"User-Agent": LIBRARY_USER_AGENT},
            hooks=inner_hooks,
        )
    else:
        inner_response = session.get(inner, timeout=timeout, hooks=inner_hooks)
    try:
        inner_response.raise_for_status()
        return inner_response.content, inner_response.headers.get("Content-Type", "")
    finally:
        close = getattr(inner_response, "close", None)
        if callable(close):
            close()


def _viewer_target(
    requested_url: str, final_url: str | None, *, wrapped_hosts: Iterable[str] = ()
) -> str | None:
    """The document URL wrapped by a ``docs.google.com/gview`` redirect, if the portal owns it.

    Granicus ``AgendaViewer.php`` answers some clips with a 302 to
    ``https://docs.google.com/gview?url=<its own DocumentViewer.php?file=...pdf>``. Only a target
    that :func:`_same_document_origin` accepts, or one the caller's ``wrapped_hosts`` (the city's
    own website) names, is returned, so a redirect cannot steer the fetch to a third party.
    """
    if not final_url:
        return None
    final = urlsplit(final_url)
    if (final.hostname or "").lower() != "docs.google.com" or final.path != "/gview":
        return None
    targets = parse_qs(final.query).get("url")
    if not targets:
        return None
    target = urlsplit(targets[0])
    if target.scheme != "https" or not target.hostname:
        return None
    requested_host = (urlsplit(requested_url).hostname or "").lower()
    target_host = target.hostname.lower()
    if not _same_document_origin(requested_host, target_host) and not _host_matches(
        target_host, wrapped_hosts
    ):
        return None
    return targets[0]


def _host_matches(host: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch(host, str(pattern).lower()) for pattern in patterns)


def _document_redirect_hook(
    requested_url: str,
    *,
    allowed_hosts: Iterable[str] | None,
    wrapped_hosts: Iterable[str],
):
    """A ``requests`` response hook that refuses a redirect outside the document allowlist.

    ``requests`` follows redirects inside the session, where ``GuardedHTTPAdapter`` validates each
    hop's SSRF target but cannot see the caller's provider allowlist, so an approved document URL
    could redirect to any other public host and hand back that host's bytes. Each redirect is
    checked here before it is sent: provider hosts, the city's own website and the Google viewer
    hop stay reachable, and the viewer's wrapped document is still validated against the same
    allowlist before it is fetched. A PrimeGov portal compiles its PDFs on demand and 302s to its
    own storage account (``_primegov_storage_target``); see review/29.
    """
    allowed = tuple(allowed_hosts or ())
    wrapped = tuple(wrapped_hosts)
    requested_host = (urlsplit(requested_url).hostname or "").lower()
    paired = _paired_document_host(requested_host)

    def _guard(response: requests.Response, **_kwargs) -> requests.Response:
        location = response.headers.get("Location")
        if not location:
            return response
        base = getattr(response, "url", None) or requested_url
        target = urljoin(base, location)
        parts = urlsplit(target)
        host = (parts.hostname or "").lower()
        if host == (urlsplit(base).hostname or "").lower():
            return response  # a same-host redirect never leaves the document's origin
        if host == "docs.google.com" and parts.path == "/gview":
            return response  # the viewer hop; its wrapped document is checked above
        if (
            host == paired
            or _host_matches(host, allowed)
            or _host_matches(host, wrapped)
            or _primegov_storage_target(requested_host, host, parts.path)
        ):
            return response
        raise SecurityError(f"document redirect to {_redact_url(target)} is not allowed")

    return _guard


_GRANICUS_SUFFIX = ".granicus.com"
# Granicus serves Legistar meeting files from ``<customer>.legistar1.com`` (it CNAMEs to Granicus'
# legistar cluster). Only the host whose customer label matches the requested Granicus host is
# paired; see ``_paired_document_host``.
_LEGISTAR_FILES_SUFFIX = ".legistar1.com"
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
# PrimeGov (the ``onemeeting`` provider) compiles agenda/minutes/packet PDFs on demand and
# 302s to a shared Azure Blob account whose first path segment is the portal's own tenant. The
# blob URL carries a short-lived SAS that must be fetched directly; review/29 records the live
# check.
_PRIMEGOV_SUFFIX = ".primegov.com"
_PRIMEGOV_STORAGE_SUFFIX = ".blob.core.windows.net"


def _paired_document_host(requested_host: str) -> str | None:
    """The one off-granicus.com host a ``<customer>.granicus.com`` viewer may wrap, or ``None``.

    Fort Worth's ``fortworthgov.granicus.com/AgendaViewer.php`` wraps agendas stored on
    ``fortworthgov.legistar1.com`` (#2779). The pair is derived from the requested host, not read
    from the redirect, so a viewer can name only its own customer's file host: no other
    ``*.legistar1.com`` host, and nothing for a requested host that is not a single customer label
    under granicus.com.
    """
    if not requested_host.endswith(_GRANICUS_SUFFIX):
        return None
    customer = requested_host[: -len(_GRANICUS_SUFFIX)]
    if not _DNS_LABEL_RE.match(customer):
        return None
    return f"{customer}{_LEGISTAR_FILES_SUFFIX}"


def _primegov_storage_target(requested_host: str, target_host: str, target_path: str) -> bool:
    """Whether a PrimeGov portal may redirect to the storage account holding its documents.

    The target's first path segment must be the requested ``<tenant>.primegov.com`` tenant, so a
    portal only ever reaches its own container and never another city's document.
    """
    if not requested_host.endswith(_PRIMEGOV_SUFFIX):
        return False
    tenant = requested_host[: -len(_PRIMEGOV_SUFFIX)]
    if not _DNS_LABEL_RE.match(tenant):
        return False
    if not target_host.endswith(_PRIMEGOV_STORAGE_SUFFIX):
        return False
    account = target_host[: -len(_PRIMEGOV_STORAGE_SUFFIX)]
    if not _DNS_LABEL_RE.match(account):
        return False
    container = target_path.lstrip("/").split("/", 1)[0].lower()
    return container == tenant


def _same_document_origin(requested_host: str, target_host: str) -> bool:
    """Whether a viewer-wrapped document may be fetched from ``target_host``.

    The same host always qualifies. Granicus also publishes a customer's documents from a sibling
    host (``MinutesViewer.php`` on ``city.granicus.com`` wraps a PDF on ``legistar1.granicus.com``),
    so two hosts under granicus.com qualify too, as does the customer's own Legistar file host
    (:func:`_paired_document_host`). Anything else is refused, including the city's own website
    (see review/29), and the guarded session still validates the fetch itself.
    """
    if target_host == requested_host:
        return True
    if requested_host.endswith(_GRANICUS_SUFFIX) and target_host.endswith(_GRANICUS_SUFFIX):
        return True
    return target_host == _paired_document_host(requested_host)


_CONTENT_RANGE_TOTAL_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)")


def _advertised_total_bytes(headers: Mapping[str, str]) -> int | None:
    """Total size a response's headers claim, from ``Content-Range`` (a ranged request's real
    total, e.g. ``bytes 0-0/123456``) or else ``Content-Length`` (a HEAD, or a GET the server
    chose not to range). Returns ``None`` when neither is present/parseable — some providers omit
    both or use chunked transfer, which this preflight cannot see through."""
    content_range = headers.get("Content-Range")
    if content_range:
        m = _CONTENT_RANGE_TOTAL_RE.search(content_range)
        if m:
            return int(m.group(1))
    length = headers.get("Content-Length")
    if length is not None and length.isdigit():
        return int(length)
    return None


_GONE_STATUS = frozenset({404, 410})
# A real recording is megabytes. A whole object under this size that is an HTML page is an error
# page stored where the media should be.
_ERROR_PAGE_MAX_BYTES = 64 * 1024


def _is_error_page(resp: requests.Response) -> bool:
    """True when the whole response is a small HTML "404" page rather than media.

    Swagit's storage answers 200 for some Denton recordings with a 1 KB "404 - File or directory
    not found" page.
    """
    match = _CONTENT_RANGE_TOTAL_RE.search(resp.headers.get("Content-Range") or "")
    total = match.group(1) if match else resp.headers.get("Content-Length")
    if total is None or not str(total).isdigit() or int(total) > _ERROR_PAGE_MAX_BYTES:
        return False
    head = next(resp.iter_content(chunk_size=4096), b"").lstrip().lower()
    # The page must say it is a 404: a temporary challenge or error page is not evidence of removal.
    return head.startswith((b"<!doctype html", b"<html")) and b"<title>404" in head


# A public bucket read without list permission: a missing key is AccessDenied, not 404. Throttling
# from the same storage is a 503.
_ARCHIVE_HOST = "archive-video.granicus.com"
# Streams the same recordings as HLS. A file it does not hold is a plain 404.
GRANICUS_STREAM_HOST = "archive-stream.granicus.com"


def _probe_once(
    session: requests.Session, url: str, *, archive: bool, headers: Mapping[str, str] | None = None
) -> tuple[Literal["ok", "gone", "unknown"], int | None]:
    """One ranged GET of *url*: the verdict and the HTTP status (``None`` if it never answered).

    ``archive`` says the media lives in Granicus's public archive, whoever relays the answer.
    """
    try:
        resp = session.get(
            url,
            timeout=DEFAULT_TIMEOUT,
            headers={"Range": f"bytes=0-{_ERROR_PAGE_MAX_BYTES - 1}", **(headers or {})},
            stream=True,
        )
    except requests.RequestException:
        return "unknown", None
    try:
        status = resp.status_code
        if status in _GONE_STATUS:
            return "gone", status
        if status == 403 and archive:
            head = next(resp.iter_content(chunk_size=4096), b"")
            return ("gone" if b"<Code>AccessDenied</Code>" in head else "unknown"), status
        if status not in (200, 206):
            return "unknown", status
        return ("gone" if _is_error_page(resp) else "ok"), status
    except requests.RequestException:
        return "unknown", resp.status_code
    finally:
        resp.close()


def _archive_worker(url: str) -> tuple[str, dict[str, str]] | None:
    """The Granicus Worker's URL and headers for *url*, if it is configured and relays it."""
    try:
        fallback = GranicusWorkerFallback.from_env()
    except ValueError:  # a half-configured Worker, or an origin the SSRF gate refuses
        return None
    proxy_url = fallback.proxy_url(url) if fallback is not None else None
    if fallback is None or proxy_url is None:
        return None
    return proxy_url, fallback.headers()


# "ok" and "gone" answers this process already has. One recording's source is asked about by the
# resolver, the planner and the audio step, and each question can cost a Worker request.
_PROBE_ANSWERS: dict[str, Literal["ok", "gone"]] = {}


def forget_probe_answers() -> None:
    _PROBE_ANSWERS.clear()


def probe_source_media(
    url: str,
    *,
    session: requests.Session | None = None,
    log: Callable[[str], None] | None = None,
) -> Literal["ok", "gone", "unknown"]:
    """Whether the media at *url* can be fetched, is not there, or could not be told.

    ``gone`` is a 404/410, an HTML "404" page in the media's place, or Granicus's public archive
    answering 403 ``AccessDenied``, which is how its storage says a file is not there. Any other
    403, 429, 5xx and a connection error are ``unknown``: a publisher answers them to throttle a
    caller, so they say nothing about whether the media exists. Uses :func:`make_session`, so the
    SSRF/host gate applies.

    GitHub runners can be answered by the archive's CDN rather than its storage, which hides that
    ``AccessDenied``. A 403 that says neither is therefore asked again through the Granicus Worker,
    when one is configured. ``log`` receives what each route answered.

    An archive URL that names no file (``/<tenant>/``) is ``gone`` without a request: Granicus's
    ``DownloadFile.php`` redirects there for a clip it holds no file for.

    A caller that passes no ``session`` asks without retries, because a 403 is the usual answer for
    a missing file and the shared retry policy would ask four times. Its ``ok`` and ``gone``
    answers are remembered until the process exits; ``unknown`` is asked again.
    """
    parts = urlsplit(url)
    archive = parts.hostname == _ARCHIVE_HOST
    if archive and parts.path.endswith("/"):
        if log is not None:
            log("source media probe verdict=gone: the archive URL names no file")
        return "gone"
    if session is None and url in _PROBE_ANSWERS:
        return _PROBE_ANSWERS[url]
    sess = session or make_session(retries=False)
    verdict, status = _probe_once(sess, url, archive=archive)
    relayed: int | None = None
    if archive and verdict == "unknown" and status == 403:
        worker = _archive_worker(url)
        if worker is not None:
            verdict, relayed = _probe_once(sess, worker[0], archive=True, headers=worker[1])
            # The Worker answers 404 itself for a tenant or path it does not relay.
            if relayed in _GONE_STATUS:
                verdict = "unknown"
    if log is not None:
        log(f"source media probe verdict={verdict} direct={status} worker={relayed}")
    if session is None and verdict != "unknown":
        _PROBE_ANSWERS[url] = verdict
    return verdict


def source_media_is_gone(
    url: str,
    *,
    session: requests.Session | None = None,
    log: Callable[[str], None] | None = None,
) -> bool:
    """True when the media at *url* does not exist (see :func:`probe_source_media`).

    Separates a recording the publisher removed from a failed fetch.
    """
    return probe_source_media(url, session=session, log=log) == "gone"


@dataclass(frozen=True)
class MediaSizePreflight:
    """Result of :func:`preflight_media_size`.

    ``status`` is one of ``"known_ok"``, ``"known_too_large"``, or ``"unknown"`` — three outcomes
    on purpose (issue #497): a source can honestly disclose a safe size, honestly disclose an
    oversized one, or disclose nothing verifiable (no HEAD support, range ignored, chunked
    transfer, or a server that simply lies). Only the middle case can be rejected before ffmpeg
    ever starts; ``unknown`` is a policy choice for the caller, not a measurement.
    """

    status: str
    content_length: int | None = None


def preflight_media_size(
    url: str, max_bytes: int, *, session: requests.Session | None = None
) -> MediaSizePreflight:
    """Best-effort check of a remote media URL's advertised size before handing it to ffmpeg.

    ffmpeg reads media URLs directly via libavformat — never through this session — so nothing
    here can enforce a byte cap on the eventual fetch; it only refuses a source that *honestly
    discloses* an oversized total before any ffmpeg process starts (issue #497 Option A). Tries
    ``HEAD`` first (cheap, no body); falls back to a ``Range: bytes=0-0`` ``GET`` for the CDNs
    that reject/ignore HEAD. Both go through :func:`make_session`'s SSRF/host-allowlist gate, so a
    bad URL is rejected here exactly as it would be for any other guarded fetch — and that
    rejection (``SecurityError``) propagates rather than being read as an inconclusive size: a
    blocked/redirected-to-private-IP URL must never be treated as safe-to-hand-to-ffmpeg.
    """
    sess = session or make_session()
    try:
        resp = sess.head(url, timeout=DEFAULT_TIMEOUT, allow_redirects=True)
        # Only trust a response's declared size when it actually succeeded (2xx/206). A CDN that
        # disallows HEAD or blocks the request can answer with a small error page instead of the
        # real resource; reading its Content-Length would misreport an oversized source as
        # "known_ok".
        total = _advertised_total_bytes(resp.headers) if resp.ok else None
        if total is None:
            resp = sess.get(
                url,
                timeout=DEFAULT_TIMEOUT,
                headers={"Range": "bytes=0-0"},
                stream=True,
            )
            try:
                total = _advertised_total_bytes(resp.headers) if resp.ok else None
            finally:
                resp.close()
    except SecurityError:
        # An SSRF/host-allowlist rejection is not an inconclusive size — it means this URL must
        # not be fetched at all. Propagate so the caller aborts instead of treating it as
        # "unknown, proceed" and handing the same URL to ffmpeg unguarded.
        raise
    except requests.RequestException:
        return MediaSizePreflight(status="unknown")
    if total is None:
        return MediaSizePreflight(status="unknown")
    if total > max_bytes:
        return MediaSizePreflight(status="known_too_large", content_length=total)
    return MediaSizePreflight(status="known_ok", content_length=total)
