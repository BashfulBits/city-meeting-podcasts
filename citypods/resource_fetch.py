"""Production single-hop fetcher for :mod:`citypods.resource_verify` (review/64 PR 4).

Goes through the guarded session in :mod:`citypods.http` (https-only, public-IP, size-capped,
retrying) but with ``allow_redirects=False`` so ``verify()`` can re-validate every hop against the
candidate's host allowlist itself.
"""

from __future__ import annotations

import requests

from .http import DEFAULT_TIMEOUT, make_session
from .resource_verify import Fetcher, FetchError, FetchResponse


def make_fetcher(
    session: requests.Session | None = None, *, timeout: float = DEFAULT_TIMEOUT
) -> Fetcher:
    sess = session or make_session()

    def fetch_once(url: str) -> FetchResponse:
        try:
            resp = sess.get(url, timeout=timeout, allow_redirects=False)
        except requests.RequestException as exc:
            raise FetchError(str(exc)) from exc
        try:
            if resp.status_code == 429 or resp.status_code >= 500:
                raise FetchError(f"transient status {resp.status_code}")
            return FetchResponse(
                status=resp.status_code,
                content_type=resp.headers.get("Content-Type", ""),
                body=resp.content,
                location=resp.headers.get("Location"),
            )
        finally:
            resp.close()

    return fetch_once
