"""Treat the accounts that reach one model on one endpoint as one route when judging its limits.

BeatAPI's primary and secondary accounts are two providers with one ``api_base``. A token limit
measured, or already configured, on either holds for both, and each takes the larger. Only limits
are shared: every account still needs its own free and structured-output proof.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from citypods.provider_catalog.evidence import digest

_OUTPUT_RANK = {"measured": 3, "provider": 2, "litellm": 1, "provisional": 0}


def chat_endpoint(limits: Mapping[str, Any], provider: str) -> str | None:
    """The chat URL a provider's calls reach; accounts that share it reach the same models."""
    config = (limits.get("providers") or {}).get(provider) or {}
    if not config.get("api_base"):
        return None
    path = str(config.get("chat_path") or "/chat/completions")
    return str(config["api_base"]).rstrip("/") + "/" + path.lstrip("/")


def sibling_keys(candidates, limits: Mapping[str, Any], keys: set[str]) -> set[str]:
    """``keys`` plus every candidate that reaches the same model on the same endpoint as one."""
    groups = {
        (chat_endpoint(limits, c.provider), c.model)
        for c in candidates
        if c.key in keys and chat_endpoint(limits, c.provider)
    }
    return set(keys) | {
        c.key for c in candidates if (chat_endpoint(limits, c.provider), c.model) in groups
    }


def _route_input_cap(route) -> dict[str, Any] | None:
    ceiling, window = route.get("hard_input_ceiling"), route.get("input_context_limit")
    if type(ceiling) is not int or ceiling <= 0:
        return None
    return {
        "admitted_input": ceiling,
        "generated_output": max(0, window - ceiling) if type(window) is int else 0,
        "control": "configured",
        "source": None,
        "evidence_digest": digest([route.get("route_id"), ceiling, window]),
        "shared_from": route.get("route_id"),
    }


def share_sibling_limits(report, limits: Mapping[str, Any]) -> None:
    """Set each candidate's ``shared_limits`` from its siblings' measurements and routes."""
    from citypods.provider_catalog.apply import _verified_input_cap
    from citypods.provider_catalog.readiness import output_cap_for

    for candidate in report.candidates:
        candidate.shared_limits = None
    for candidate in report.candidates:
        base = chat_endpoint(limits, candidate.provider)
        if not base:
            continue
        peers = [
            c
            for c in report.candidates
            if c.model == candidate.model and chat_endpoint(limits, c.provider) == base
        ]
        routes = [
            r
            for r in limits.get("routes") or []
            if r.get("upstream_model") == candidate.model
            and chat_endpoint(limits, r.get("provider")) == base
            and r.get("api_shape", "chat") in {"chat", None}
        ]
        if len(peers) < 2 and not routes:
            continue
        caps, outputs = [], []
        # The candidate's own evidence comes first, so it wins a tie.
        for peer in sorted(peers, key=lambda c: c is not candidate):
            cap = _verified_input_cap(peer.discovery)
            if cap:
                caps.append(cap if peer is candidate else {**cap, "shared_from": peer.key})
            claim = (peer.evidence or {}).get("output_context_limit")
            value, source = output_cap_for(peer.discovery, claim)
            if value:
                outputs.append((_OUTPUT_RANK[source], value, source, peer is candidate))
        for route in routes:
            if cap := _route_input_cap(route):
                caps.append(cap)
            value = route.get("output_context_limit")
            if type(value) is int and value > 0:
                outputs.append((_OUTPUT_RANK["measured"], value, "configured", False))
        cap = max(caps, key=lambda c: c["admitted_input"], default=None)
        # The kind of evidence decides before size: one account's published claim must not
        # outrank what the other account was measured (or is configured) to produce.
        best = max(outputs, key=lambda o: o[:2], default=None)
        output = source = None
        if best:
            _rank, output, source, own = best
            if not own and source != "provisional":
                source = "sibling"
        candidate.shared_limits = {
            "input_cap": cap,
            "output": output,
            "output_source": source,
        }
