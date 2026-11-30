"""Verification gate for resource-link candidates (review/64 §6, GH#2250 PR 3).

Pure logic over an *injected* single-hop fetcher: this module never imports a network client, so
it is fully testable offline. ``verify`` follows redirects itself so that **every hop** re-runs
:func:`citypods.security.validate_source_url` (https only, public IPs, the candidate's host
allowlist); an off-allowlist or private-IP redirect is rejected before it is fetched.

Gates, in order (any failure ⇒ a rejected result with ``reject_reason``, never rendered):
  1. static + DNS URL validation on the first URL and each redirect target;
  2. bounded redirects (:data:`MAX_REDIRECTS`), final host still in the allowlist;
  3. final status exactly 200 and content type ``text/html`` or ``application/pdf``;
  4. content check against soft-404s: the cited section number must appear in an HTML body; a
     PDF must be non-empty and start with ``%PDF-``;
  5. stamp ``verified_at`` and the final URL.

Network trouble (the fetcher raising :class:`FetchError`) is **deferred**, not failed: it never
counts toward ``dead`` (AGENTS.md "deferred ≠ failed").
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal
from urllib.parse import urljoin

if TYPE_CHECKING:  # pydantic-free at import time (render environment)
    from .resource_links import Candidate

from .security import MAX_REDIRECTS, SecurityError, validate_source_url

REVERIFY_AFTER = timedelta(days=30)
MAX_BODY_BYTES = 5 * 1024 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

Status = Literal["ok", "recheck", "dead"]


class FetchError(Exception):
    """Transient fetch failure (timeout, connection error, 5xx/429). Deferred, not failed."""


@dataclass(frozen=True)
class FetchResponse:
    status: int
    content_type: str = ""
    body: bytes = b""
    location: str | None = None  # Location header for redirects


# One HTTP hop, *no* redirect following. May raise FetchError.
Fetcher = Callable[[str], FetchResponse]


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    deferred: bool = False
    reject_reason: str | None = None
    final_url: str | None = None
    verified_at: str | None = None


def _needle_present(needle: str, body: bytes) -> bool:
    text = body[:MAX_BODY_BYTES].decode("utf-8", errors="replace")
    return re.search(rf"(?<![\w.]){re.escape(needle)}(?![\w])", text) is not None


def verify(
    candidate: Candidate,
    *,
    fetch_once: Fetcher,
    now: datetime,
    resolver=None,
) -> VerifyResult:
    """Verify one candidate. ``resolver`` is the injectable DNS resolver for validate_source_url."""
    kwargs = {} if resolver is None else {"resolver": resolver}
    url = candidate.url
    for _hop in range(MAX_REDIRECTS + 1):
        try:
            validate_source_url(url, allowed_hosts=candidate.allowed_hosts, resolve=True, **kwargs)
        except SecurityError as exc:
            return VerifyResult(ok=False, reject_reason=f"url_rejected: {exc}")
        try:
            resp = fetch_once(url)
        except FetchError:
            return VerifyResult(ok=False, deferred=True, reject_reason="fetch_deferred")
        if resp.status in _REDIRECT_STATUSES:
            if not resp.location:
                return VerifyResult(ok=False, reject_reason="redirect_without_location")
            url = urljoin(url, resp.location)
            continue
        if resp.status != 200:
            return VerifyResult(ok=False, reject_reason=f"status_{resp.status}")
        ctype = resp.content_type.split(";", 1)[0].strip().casefold()
        if ctype not in {"text/html", "application/pdf"}:
            return VerifyResult(ok=False, reject_reason="content_type")
        if not resp.body:
            return VerifyResult(ok=False, reject_reason="empty_body")
        if ctype == "application/pdf":
            if not resp.body.startswith(b"%PDF-"):
                return VerifyResult(ok=False, reject_reason="not_a_pdf")
        elif candidate.content_kind == "pdf":
            return VerifyResult(ok=False, reject_reason="content_type")
        elif candidate.verify_needle and not _needle_present(candidate.verify_needle, resp.body):
            return VerifyResult(ok=False, reject_reason="soft_404_missing_identifier")
        return VerifyResult(ok=True, final_url=url, verified_at=now.isoformat())
    return VerifyResult(ok=False, reject_reason="too_many_redirects")


def next_status(previous: Status | None, result: VerifyResult) -> Status:
    """Lifecycle (review/64 §6): ok → recheck → dead on consecutive failures; deferral is a no-op.

    A first-ever verification that fails is never admitted by the caller (no row), so ``None`` with
    a failure maps to ``dead`` only to be hidden; callers must not render non-``ok|recheck`` rows.
    """
    if result.deferred:
        return previous or "recheck"
    if result.ok:
        return "ok"
    if previous in (None, "dead"):
        return "dead"
    return "recheck" if previous == "ok" else "dead"


def needs_reverify(verified_at: str | None, now: datetime) -> bool:
    if not verified_at:
        return True
    try:
        then = datetime.fromisoformat(verified_at)
    except ValueError:
        return True
    return now - then >= REVERIFY_AFTER


def renderable(status: str | None) -> bool:
    return status in ("ok", "recheck")
