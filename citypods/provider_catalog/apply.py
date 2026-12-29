"""Fail-closed additions/ignore planning; issue data never supplies a config write directly."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from glob import escape
from typing import Any

from citypods.compute.llm_lanes import LaneConfig
from citypods.provider_catalog.evidence import RouteEvidence, candidate_digest, digest
from citypods.provider_catalog.issue import (
    ADD,
    IGNORE,
    REMOVE,
    decision_choices,
    method_choice,
    migrate_ticks,
)
from citypods.provider_catalog.readiness import (
    effective_input_cap,
    effective_output_cap,
)
from citypods.provider_catalog.reconcile import CANARY_MEMORY_DAYS, RATE_LIMITED_VERDICT, Report
from citypods.provider_catalog.siblings import share_sibling_limits
from citypods.review_issues import DECISION_BLOCK_END, DECISION_BLOCK_START, checked_decisions

BRANCH = "automation/provider-catalog-additions"
PR_MARKER = "<!-- citypods:provider-catalog-additions -->"
SOURCE_PATHS = (
    "config/provider_limits.yml",
    "config/site_config.yml",
    "config/provider_catalog_decisions.yml",
)
COMPILED_PATHS = (
    "citypods/compute/llm_routes.json",
    "workers/llm-dispatch-v2/src/dispatch_limits.json",
    "workers/llm-dispatch-v2/src/ingress_reservations.json",
)


@dataclass(frozen=True)
class Decision:
    provider: str
    model: str
    action: str
    lanes: tuple[str, ...] = ()
    evidence: RouteEvidence | None = None
    candidate_digest: str | None = None
    offered_lanes: tuple[str, ...] = ()
    route_id: str | None = None
    route_digest: str | None = None
    discovery_digest: str | None = None
    # An output limit the tick took from a sibling account; a smaller one defers the addition.
    shared_output: int | None = None

    @property
    def key(self):
        return f"{self.provider}/{self.model}"


@dataclass(frozen=True)
class EditPlan:
    base_commit: str
    config_hashes: tuple[tuple[str, str], ...]
    routes: tuple[tuple[tuple[str, Any], ...], ...] = ()
    backups: tuple[tuple[str, str], ...] = ()
    ignored: tuple[tuple[str, str, str], ...] = ()
    applied: tuple[str, ...] = ()
    deferred: tuple[str, ...] = ()
    rejected: tuple[str, ...] = ()
    paid_routes: tuple[str, ...] = ()
    acknowledged: tuple[tuple[str, str, str], ...] = ()
    removed_routes: tuple[str, ...] = ()
    # Lane name, replacement models, replacement backups, retained reasoning pairs.
    lane_repairs: tuple[tuple[str, tuple[str, ...], tuple[str, ...], tuple], ...] = ()
    primary_changes: tuple[str, ...] = ()
    proposal_kind: str = "additions"
    # Scope, provider, target, metric, old/new scalar and authenticated target digest.
    rate_changes: tuple = ()
    context_changes: tuple = ()
    # Review/54 §8.14: (route ID, field, effective old, new) for each lowered cap; each gets a
    # producer packet-size review issue.
    reduced_caps: tuple = ()
    # route ID, exact account, repeated verdict, HTTP status, and independent check timestamp.
    removal_confirmations: tuple[tuple[str, str, str, int, str], ...] = ()
    # Route ID and safe, review-visible input-cap evidence notes for YAML and PR text.
    route_notes: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Model losing its last route, the lanes that list it, and ready-to-review alias targets.
    last_routes: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = ()
    # Route ID, verified replacement method, and the date it was verified.
    method_changes: tuple[tuple[str, str, str], ...] = ()


@dataclass(frozen=True)
class ApplyConfig:
    limits: Mapping[str, Any]
    lanes: Mapping[str, LaneConfig]
    texts: Mapping[str, str]
    base_commit: str
    today: date


def parse_decisions(body: str, snapshot: Report) -> tuple[Decision, ...]:
    """Read exact publisher choices; reject forged or duplicate checked rows.

    Ticks made under the earlier wording (`add route only`, `add as backup to ...`, `remove
    route`, `keep as a paid route`) are read as their add/ignore/remove equivalents.
    """
    body = migrate_ticks(body)
    if body.count(DECISION_BLOCK_START) != 1 or body.count(DECISION_BLOCK_END) != 1:
        raise ValueError("expected one complete decision block")
    start = body.index(DECISION_BLOCK_START) + len(DECISION_BLOCK_START)
    end = body.index(DECISION_BLOCK_END)
    if end < start:
        raise ValueError("invalid decision block")
    rows = re.findall(r"(?mi)^- \[x\] (.*?)\s*$", body[start:end])
    choices = decision_choices(snapshot)
    checked = checked_decisions(body, choices)
    if len(rows) != len(set(rows)) or set(rows) != set(checked):
        raise ValueError("unknown or duplicate checked decision")
    result = []
    for candidate in snapshot.candidates:
        prefix = f"`{candidate.key}`: "
        selected = {x.removeprefix(prefix) for x in checked if x.startswith(prefix)}
        if not selected:
            continue
        if selected == {ADD, IGNORE}:
            raise ValueError(f"{candidate.key}: tick add or ignore, not both")
        evidence = RouteEvidence.from_dict(candidate.evidence) if candidate.evidence else None
        if evidence and candidate.evidence_digest != candidate_digest(evidence, candidate.lanes):
            raise ValueError(f"{candidate.key}: invalid candidate evidence digest; refresh issue")
        discovery_digest = None
        if ADD in selected:
            shared = (candidate.shared_limits or {}).get("input_cap")
            input_evidence = shared or (candidate.discovery or {}).get("input_characterization")
            if isinstance(input_evidence, Mapping):
                stamp = input_evidence.get("evidence_digest")
                if isinstance(stamp, str) and re.fullmatch(r"[a-f0-9]{64}", stamp):
                    discovery_digest = stamp
        shared_output = None
        if ADD in selected and candidate.shared_limits:
            if candidate.shared_limits.get("output_source") == "sibling":
                shared_output = candidate.shared_limits.get("output")
        if ADD in selected and _needs_another_test(candidate):
            # Automatic tries are spent and no cap was found: `add` asks for one more bounded
            # test (the former `test again` box). The add itself follows once it is measured.
            result.append(Decision(candidate.provider, candidate.model, "test_again"))
            continue
        result.append(
            Decision(
                candidate.provider,
                candidate.model,
                "add" if ADD in selected else "ignore",
                (),
                evidence,
                candidate.evidence_digest,
                candidate.lanes,
                discovery_digest=discovery_digest,
                shared_output=shared_output,
            )
        )
    for anomaly in snapshot.anomalies:
        if anomaly.verdict != "not_entitled":
            continue
        selected = {
            x.removeprefix(f"`{anomaly.route_id}`: ")
            for x in checked
            if x.startswith(f"`{anomaly.route_id}`: ")
        }
        if len(selected) > 1:
            raise ValueError(f"{anomaly.route_id}: tick remove or ignore, not both")
        if selected:
            result.append(
                Decision(
                    anomaly.provider,
                    anomaly.model,
                    "remove" if selected == {REMOVE} else "keep_paid",
                    route_id=anomaly.route_id,
                    route_digest=anomaly.config_digest,
                )
            )
    for anomaly in snapshot.anomalies:
        if anomaly.verdict != "structured_output_invalid" or not anomaly.alternative_method:
            continue
        if method_choice(anomaly.route_id, anomaly.alternative_method) in checked:
            result.append(
                Decision(
                    anomaly.provider,
                    anomaly.alternative_method,
                    "set_method",
                    route_id=anomaly.route_id,
                    route_digest=anomaly.config_digest,
                )
            )
    for change in snapshot.rate_changes:
        if change.action == "offer_increase" and change.choice in checked:
            result.append(Decision(change.provider, change.choice, "increase_rate"))
    for change in snapshot.context_changes:
        from citypods.provider_catalog.limits import context_choice

        if context_choice(change) in checked:
            result.append(Decision("", context_choice(change), "context"))
    if not result:
        raise ValueError("select at least one supported decision")
    return tuple(result)


def _needs_another_test(candidate) -> bool:
    from citypods.provider_catalog.readiness import needs_another_test

    return needs_another_test(candidate)


# How old a stored JSON-output check may be when `/apply`'s re-check is rate-limited; the same
# window the daily run trusts a remembered canary for.
STORED_PROOF_MAX_DAYS = CANARY_MEMORY_DAYS


def _age_days(stamp: str | None, today: date) -> int | None:
    try:
        return (today - date.fromisoformat(str(stamp))).days if stamp else None
    except ValueError:
        return None


def _recheck_gap(decision: Decision, report: Report, old) -> str:
    """Say why `/apply` could not re-confirm a ticked route, in the maintainer's terms."""
    if not old:
        return (
            "no saved test result for this route yet; the daily run tests it, then comment "
            "`/apply` again (your tick stays)"
        )
    prefix = f"{decision.key}: free-marked but "
    seen = next((o[len(prefix) :] for o in report.observations if o.startswith(prefix)), None)
    if seen:
        return (
            f"the re-check just now did not get through ({seen}, after retries); the provider "
            "is probably busy. Your tick stays: comment `/apply` again later"
        )
    return (
        "the re-check just now did not reach this route (absent from the provider's catalog or "
        "no longer free). Your tick stays: comment `/apply` again after the next daily run"
    )


def paid_fulfilled(decision: Decision, config: ApplyConfig) -> bool:
    from citypods.provider_catalog.config_edit import load_config

    route = next(
        (r for r in config.limits.get("routes") or [] if r.get("route_id") == decision.route_id),
        None,
    )
    entries = load_config(config.texts[SOURCE_PATHS[2]]).get("acknowledged") or []
    return bool(
        route
        and route.get("provider") == decision.provider
        and route.get("upstream_model") == decision.model
        and route.get("free") is False
        and any(
            a.get("provider") == decision.provider
            and a.get("model_glob") == escape(decision.model)
            and a.get("verdict") == "not_entitled"
            for a in entries
        )
    )


def plan_apply(report: Report, decisions: tuple[Decision, ...], config: ApplyConfig) -> EditPlan:
    share_sibling_limits(report, config.limits)
    candidates = {c.key: c for c in report.candidates}
    routes, backups, ignored, applied, deferred, rejected = [], [], [], [], [], []
    route_notes = []
    existing = list(config.limits.get("routes") or [])
    paid_routes, acknowledged, removals, method_changes = [], [], [], []
    anomalies = {a.route_id: a for a in report.anomalies}
    providers = config.limits.get("providers") or {}
    for decision in decisions:
        provider = providers.get(decision.provider)
        if not provider or not any(a.get("id") for a in provider.get("accounts") or []):
            rejected.append(f"{decision.key}: provider/account no longer configured")
            continue
        if decision.action == "remove":
            route = next((r for r in existing if r.get("route_id") == decision.route_id), None)
            if route is None:
                applied.append(f"{decision.route_id}: remove already fulfilled")
                continue
            proof = anomalies.get(decision.route_id)
            if (
                route.get("provider") != decision.provider
                or route.get("upstream_model") != decision.model
                or not proof
                or proof.verdict != "not_entitled"
                or proof.contended
                or proof.observed_on != config.today.isoformat()
                or proof.config_digest != digest(route)
                or decision.route_digest != digest(route)
                or proof.provider != decision.provider
                or proof.model != decision.model
            ):
                deferred.append(
                    f"{decision.route_id}: fresh paused unchanged not_entitled proof required"
                )
                continue
            removals.append(decision.route_id)
            continue
        if decision.action == "set_method":
            route = next((r for r in existing if r.get("route_id") == decision.route_id), None)
            proof = anomalies.get(decision.route_id)
            if route is None:
                rejected.append(f"{decision.route_id}: route missing")
            elif (
                route.get("provider") != decision.provider
                or not proof
                or proof.verdict != "structured_output_invalid"
                or proof.alternative_method != decision.model
                or proof.contended
                or proof.observed_on != config.today.isoformat()
                or proof.config_digest != digest(route)
                or decision.route_digest != digest(route)
            ):
                deferred.append(
                    f"{decision.route_id}: fresh paused unchanged structured-output proof required"
                )
            elif decision.model not in config.limits.get("structured_output_methods", {}):
                rejected.append(f"{decision.route_id}: unknown method {decision.model}")
            elif not route.get("structured_output_method"):
                deferred.append(
                    f"{decision.route_id}: the route inherits its method from the provider; "
                    "edit the provider default manually"
                )
            else:
                method_changes.append((decision.route_id, decision.model, config.today.isoformat()))
                applied.append(
                    f"{decision.route_id}: structured-output method "
                    f"{route['structured_output_method']} → {decision.model}"
                )
            continue
        if decision.action == "keep_paid":
            matches = [r for r in existing if r.get("route_id") == decision.route_id]
            if len(matches) != 1:
                rejected.append(f"{decision.route_id}: route missing or ambiguous")
                continue
            route = matches[0]
            if (
                route.get("provider") != decision.provider
                or route.get("upstream_model") != decision.model
            ):
                deferred.append(
                    f"{decision.route_id}: the route changed since the issue was written; wait for "
                    "the next reconciliation run to update the issue, then tick again and "
                    "comment `/apply`"
                )
                continue
            if not isinstance(route.get("free"), bool):
                rejected.append(f"{decision.route_id}: explicit boolean free field required")
                continue
            model_glob = escape(decision.model)
            if paid_fulfilled(decision, config):
                applied.append(f"{decision.route_id}: keep paid already fulfilled")
                continue
            proof = anomalies.get(decision.route_id)
            if (
                not proof
                or proof.verdict != "not_entitled"
                or proof.contended
                or proof.observed_on != config.today.isoformat()
                or proof.config_digest != digest(route)
                or decision.route_digest != digest(route)
                or proof.provider != decision.provider
                or proof.model != decision.model
                or route.get("rpd") == 0
            ):
                deferred.append(
                    f"{decision.route_id}: fresh paused unchanged not_entitled proof required"
                )
                continue
            if any(
                r.get("provider") == decision.provider
                and r.get("upstream_model") == decision.model
                and r.get("route_id") != decision.route_id
                and r.get("free") is True
                for r in existing
            ):
                deferred.append(
                    f"{decision.route_id}: acknowledgement covers other free routes; "
                    "review manually"
                )
                continue
            # Evaluate the complete proposed paid batch, preserving a free primary pool.
            proposed = set(paid_routes) | {decision.route_id}
            losing = []
            for purpose, lane in config.lanes.items():

                def serves(r, lane=lane):
                    return set(lane.models) & {
                        str(r.get("model") or ""),
                        str(r.get("model_key") or ""),
                        *map(str, r.get("also_serves") or []),
                    }

                before = [
                    r for r in existing if r.get("free") is True and r.get("rpd") != 0 and serves(r)
                ]
                if not any(r.get("route_id") == decision.route_id for r in before):
                    continue
                if not any(r.get("route_id") not in proposed for r in before):
                    losing.append(purpose)
            if losing:
                rejected.append(
                    f"{decision.route_id}: would empty free lane pool: {', '.join(losing)}"
                )
                continue
            impacted = [
                purpose
                for purpose, lane in config.lanes.items()
                if set((*lane.models, *lane.backup_models))
                & {
                    str(route.get("model") or ""),
                    str(route.get("model_key") or ""),
                    *map(str, route.get("also_serves") or []),
                }
            ]
            paid_routes.append(decision.route_id)
            acknowledged.append((decision.provider, model_glob, config.today.isoformat()))
            applied.append(
                f"{decision.route_id}: keep paid; loses free eligibility in "
                f"{', '.join(impacted) or 'no lanes'}"
            )
            continue
        if decision.action == "ignore":
            ignored.append((decision.provider, decision.model, config.today.isoformat()))
            applied.append(f"{decision.key}: ignore")
            continue
        if decision.action != "add":
            rejected.append(f"{decision.key}: unsupported decision")
            continue
        # Already present in main: this choice is fulfilled; never duplicate a physical route.
        physical = [
            r
            for r in existing
            if r.get("provider") == decision.provider and r.get("upstream_model") == decision.model
        ]
        current = candidates.get(decision.key)
        if physical:
            if not any(r.get("free") is True and r.get("rpd") != 0 for r in physical):
                deferred.append(f"{decision.key}: configured route is paused or not free")
                continue
            keys = {str(r.get("model_key") or r["model"]) for r in physical}
            if len(keys) != 1:
                rejected.append(f"{decision.key}: ambiguous configured identity")
                continue
            model_key = next(iter(keys))
        else:
            proof = (
                RouteEvidence.from_dict(current.evidence) if current and current.evidence else None
            )
            old = decision.evidence
            if not proof or not old:
                deferred.append(f"{decision.key}: {_recheck_gap(decision, report, old)}")
                continue
            comparison = (
                "provider",
                "upstream_model",
                "account_id",
                "free",
                "input_context_limit",
                "output_context_limit",
                "model_key",
            )
            # The whole-provider `catalog_digest` is deliberately not compared: an unrelated model
            # appearing or disappearing in a busy catalog (Kilo, OpenRouter, NVIDIA, BeatAPI) used
            # to defer every selection. Evidence that carries a per-model digest is held to it.
            if any(getattr(proof, k) != getattr(old, k) for k in comparison) or (
                old.model_digest and proof.model_digest != old.model_digest
            ):
                deferred.append(
                    f"{decision.key}: the model's limits or identity changed since you ticked it; "
                    "re-tick it in the updated issue (re-tested values are shown there), "
                    "then comment `/apply`"
                )
                continue
            stored_on = None
            if proof.verdict == RATE_LIMITED_VERDICT:
                # Today's re-check stayed rate-limited after its retries. The catalog values were
                # re-compared above; trust the stored JSON check only while it is recent.
                age = _age_days(old.structured_output_verified_on, config.today)
                if (
                    old.verdict != "proven"
                    or age is None
                    or age > STORED_PROOF_MAX_DAYS
                    or old.structured_output_method
                    not in config.limits.get("structured_output_methods", {})
                ):
                    deferred.append(
                        f"{decision.key}: the re-check was rate-limited and the saved test result "
                        f"is missing or older than {STORED_PROOF_MAX_DAYS} days; comment `/apply` "
                        "again later (your tick stays)"
                    )
                    continue
                stored_on = old.structured_output_verified_on
                proof = replace(
                    proof,
                    verdict="proven",
                    structured_output_method=old.structured_output_method,
                    structured_output_verified_on=stored_on,
                )
            # A contended proof (the provider was not drained first) still shows the route
            # answering with valid JSON; only its rate signals are unreliable, and those are not
            # copied below. `/apply` does not drain providers for additions (review/48 rework).
            if (
                not proof.catalog_complete
                or not proof.free
                or proof.verdict != "proven"
                or proof.observed_at != config.today.isoformat()
                or (
                    stored_on is None
                    and proof.structured_output_verified_on != config.today.isoformat()
                )
                or proof.structured_output_method
                not in config.limits.get("structured_output_methods", {})
            ):
                deferred.append(
                    f"{decision.key}: today's JSON-output check did not pass or was interrupted; "
                    "comment `/apply` again later (it re-checks the route each time)"
                )
                continue
            model_key = proof.model_key or new_pool_name(decision.model)
            if not proof.model_key and model_key in {
                str(r.get("model_key") or r.get("model")) for r in existing
            }:
                deferred.append(
                    f"{decision.key}: its name matches more than one configured model; add a "
                    "`model_key` for it in `config/provider_limits.yml` by hand, or tick `ignore`"
                )
                continue
            cap = effective_input_cap(current) if current else None
            if cap and not (
                decision.discovery_digest and cap["evidence_digest"] == decision.discovery_digest
            ):
                cap = None
            if not cap:
                deferred.append(
                    f"{decision.key}: input limit not tested (or retested since you ticked); "
                    "the daily run measures it. Then comment `/apply` again (your tick stays)"
                )
                continue
            provider_context_claim = (
                proof.input_context_limit
                if type(proof.input_context_limit) is int and proof.input_context_limit > 0
                else None
            )
            output_context_limit, output_origin = effective_output_cap(
                current, proof.output_context_limit
            )
            output_source = {
                "measured": "a measured output search",
                "provider": "the provider catalog",
                "litellm": "LiteLLM",
                "provisional": "a provisional default (no measurement or published claim)",
                "sibling": "the other account that reaches this model on the same endpoint",
            }.get(output_origin)
            measured_output = output_origin == "measured"
            if not output_context_limit:
                deferred.append(
                    f"{decision.key}: input limit is tested; the output limit is not. The next "
                    "daily run measures it -- comment `/apply` again after that (your tick stays)"
                )
                continue
            if decision.shared_output and output_context_limit < decision.shared_output:
                deferred.append(
                    f"{decision.key}: the other account's output limit you ticked was not "
                    "available this time; comment `/apply` again (your tick stays)"
                )
                continue
            account = proof.account_id
            if account not in {a.get("id") for a in provider["accounts"]}:
                rejected.append(f"{decision.key}: account changed")
                continue
            rid = re.sub(r"[^a-zA-Z0-9_]+", "_", f"{decision.provider}_{decision.model}").strip("_")
            if any(r.get("route_id") == rid for r in existing + [dict(r) for r in routes]):
                rejected.append(f"{decision.key}: route ID collision")
                continue
            route = {
                "route_id": rid,
                "model": model_key,
                "provider": decision.provider,
                "upstream_model": decision.model,
                "account_id": account,
                "input_context_limit": max(
                    provider_context_claim or 0,
                    cap["admitted_input"] + cap["generated_output"],
                ),
                "hard_input_ceiling": cap["admitted_input"],
                "structured_output_method": proof.structured_output_method,
                "structured_output_verified_on": proof.structured_output_verified_on,
                "rpm": 1,
                "concurrency": 1,
                "free": True,
                # Every route pins its response timeout (review/58 §12.5): an ordinary route uses
                # 720 s, never the 780 s ceiling reserved for slow reasoning routes.
                "response_timeout_seconds": 720,
            }
            if provider_tier(existing, decision.provider) == "backup":
                route["tier"] = "backup"
            # Only route-scoped positive observations, measured while the provider was drained,
            # can supply independent route limits.
            for observation in () if proof.contended else proof.limits:
                if observation.scope == "route" and observation.metric in {"rpm", "tpm", "rpd"}:
                    route[observation.metric] = observation.value
            route["output_context_limit"] = output_context_limit
            route_notes.append(
                (
                    rid,
                    (
                        *(
                            (
                                f"Added on the stored test result from {stored_on}: today's "
                                "re-check was rate-limited (HTTP 429 or spent quota) after "
                                "retries.",
                            )
                            if stored_on
                            else ()
                        ),
                        (
                            f"Input cap shared from {cap['shared_from']}, which reaches the same "
                            f"model on the same endpoint: {cap['admitted_input']} input tokens."
                            if cap.get("shared_from")
                            else f"Input cap evidence: {cap['admitted_input']} provider-counted "
                            f"input tokens admitted; {cap['generated_output']} output tokens "
                            f"generated in the same request (control {cap['control']})."
                        ),
                        "The hard_input_ceiling is the admitted input lower bound; the estimated "
                        "rejection is not used as a cap.",
                        (
                            f"Provider/catalog input_context_limit claim: "
                            f"{provider_context_claim or 'not published'}; source: "
                            f"{cap['source'] or 'unavailable'}. Operational context is at least "
                            f"the empirically observed input plus generated output."
                        ),
                        (
                            f"Output context: configured value {output_context_limit} is sourced "
                            f"from {output_source}"
                            + (
                                " (a verified lower bound, not a proven maximum)."
                                if measured_output
                                else " and is subject to this PR's review."
                            )
                        ),
                    ),
                )
            )
        bad_lanes = [
            lane
            for lane in decision.lanes
            if lane not in config.lanes
            or not config.lanes[lane].accepts_catalog_backups
            or (current and lane not in current.lanes)
        ]
        if bad_lanes:
            rejected.append(f"{decision.key}: no longer eligible for {', '.join(bad_lanes)}")
            continue
        missing_backups = tuple(
            (lane, model_key)
            for lane in decision.lanes
            if model_key not in config.lanes[lane].backup_models
        )
        if physical and missing_backups:
            # Once another change adds the route, an old candidate checkbox is not fresh lane
            # admission evidence. It could now refer to a task plugin or changed eligibility.
            deferred.append(f"{decision.key}: route now configured; review missing lane placement")
            continue
        if not physical:
            routes.append(tuple(route.items()))
        backups.extend(missing_backups)
        applied.append(f"{decision.key}: add ({', '.join(decision.lanes) or 'route only'})")
    removed, repairs, primaries, last_routes = [], (), (), ()
    if removals:
        if backups or paid_routes:
            deferred.extend(
                f"{rid}: remove in a separate /apply; lane repair cannot share a PR with "
                "lane additions or paid-route decisions"
                for rid in removals
            )
        else:
            # Routes added by this same plan count as replacement capacity.
            planned = replace(
                config,
                limits={**config.limits, "routes": [*existing, *(dict(r) for r in routes)]},
            )
            removed, repairs, primaries, last_routes = _plan_removals(
                removals, planned, applied, rejected
            )
    return EditPlan(
        config.base_commit,
        tuple((p, digest(config.texts[p])) for p in SOURCE_PATHS),
        tuple(routes),
        tuple(backups),
        tuple(ignored),
        tuple(applied),
        tuple(deferred),
        tuple(rejected),
        tuple(paid_routes),
        tuple(acknowledged),
        removed_routes=tuple(removed),
        lane_repairs=repairs,
        primary_changes=primaries,
        route_notes=tuple(route_notes),
        last_routes=last_routes,
        method_changes=tuple(method_changes),
    )


def new_pool_name(upstream_model: str) -> str:
    """The pool a model with no configured identity starts: its name without free decorations.

    The same model offered by two providers (BeatAPI's two accounts, say) gets the same name, so
    their routes share one pool.
    """
    from citypods.provider_catalog.evidence import _pool_form

    return _pool_form(upstream_model)


def provider_tier(routes, provider: str) -> str | None:
    """`backup` when every chat route this provider already has is a backup (BeatAPI's are)."""
    chat = [
        r
        for r in routes
        if r.get("provider") == provider and r.get("api_shape", "chat") in {"chat", None}
    ]
    if chat and all(r.get("tier") == "backup" for r in chat):
        return "backup"
    return None


def _plan_removals(removals, config, applied, rejected):
    """Remove each proven route whose lanes can be repaired; flag models losing their last route."""
    from citypods.provider_catalog.retire import _repair_lanes

    routes = list(config.limits.get("routes") or [])
    by_id = {r["route_id"]: r for r in routes}
    removed = []
    for rid in sorted(removals):
        _, _, blocked = _repair_lanes(config, (*removed, rid))
        if blocked or len(removed) + 1 == len(routes):
            rejected.append(
                f"{rid}: no safe replacement; review pool alternatives for "
                + (", ".join(blocked) or "the route catalog")
            )
            continue
        removed.append(rid)
        applied.append(f"{rid}: remove route that became paid")
    repairs, primaries, _ = _repair_lanes(config, removed)
    left = [r for r in routes if r["route_id"] not in removed]
    last = []
    for key in sorted({str(by_id[rid].get("model_key") or by_id[rid]["model"]) for rid in removed}):
        if any(str(r.get("model_key") or r["model"]) == key for r in left):
            continue
        lanes = tuple(
            sorted(
                p for p, lane in config.lanes.items() if key in (*lane.models, *lane.backup_models)
            )
        )
        last.append((key, lanes, alias_candidates(key, left, config.lanes)))
    return removed, repairs, primaries, tuple(last)


def _family(name: str) -> str:
    tail = name.lower().rsplit("/", 1)[-1].removesuffix(":free")
    return re.sub(r"[-_.]+", "-", re.sub(r"\d+(\.\d+)*", "", tail)).strip("-")


def alias_candidates(retired: str, routes, lanes) -> tuple[str, ...]:
    """Pools that could stand in for a model that lost its last route, best first.

    Same family at another version comes first, then pools sharing the retired model's lanes.
    This is advisory: quality, context and structured-output equivalence are a reviewer's call.
    """
    pools = {
        str(r.get("model_key") or r["model"])
        for r in routes
        if r.get("free") is True and r.get("rpd") != 0
    } - {retired}
    used = {p for p, lane in lanes.items() if retired in (*lane.models, *lane.backup_models)}

    def shared(pool):
        return len(
            used & {p for p, lane in lanes.items() if pool in (*lane.models, *lane.backup_models)}
        )

    family = _family(retired)
    ranked = sorted(pools, key=lambda p: (_family(p) != family, -shared(p), p))
    return tuple(p for p in ranked if _family(p) == family or shared(p))[:3]


OUTPUT_BASES = {"output", "completion_including_reasoning", "generated_output"}


def _verified_output_cap(discovery):
    """The output tokens an isolated output search verified, or None.

    Only a comparable, provider-counted bracket qualifies: a positive admitted lower bound with a
    recognized output count basis and a control. It is a floor on what the route can produce, so
    it is the cap used for the route; a later, deeper search may raise it.
    """
    if not isinstance(discovery, Mapping):
        return None
    axis = next(
        (
            row
            for row in discovery.get("axes") or []
            if isinstance(row, Mapping) and row.get("axis") == "output"
        ),
        None,
    )
    admitted = axis.get("admitted") if axis else None
    if (
        type(admitted) is int
        and admitted > 0
        and axis.get("count_basis") in OUTPUT_BASES
        and isinstance(axis.get("control"), str)
        and axis["control"]
    ):
        return admitted
    return None


def _verified_input_cap(discovery):
    """Return only provider-counted, authenticated input evidence suitable for an add proposal."""
    if not isinstance(discovery, Mapping):
        return None
    axes = discovery.get("axes")
    characterization = discovery.get("input_characterization")
    if not isinstance(axes, list) or not isinstance(characterization, Mapping):
        return None
    axis = next(
        (row for row in axes if isinstance(row, Mapping) and row.get("axis") == "input"),
        None,
    )
    admitted = characterization.get("admitted_input")
    generated = characterization.get("generated_output")
    count_basis = characterization.get("count_basis")
    control = characterization.get("control")
    stamp = characterization.get("evidence_digest")
    identity = characterization.get("identity")
    parser_version = characterization.get("parser_version")
    fixture_version = characterization.get("fixture_version")
    source = axis.get("source") if isinstance(axis, Mapping) else None
    if (
        not isinstance(axis, Mapping)
        or axis.get("admitted") != admitted
        or type(admitted) is not int
        or admitted <= 0
        or type(generated) is not int
        or generated < 0
        or count_basis not in {"input", "prompt_tokens"}
        or count_basis != axis.get("count_basis")
        or not isinstance(control, str)
        or not control
        or control != axis.get("control")
        or not isinstance(stamp, str)
        or not re.fullmatch(r"[a-f0-9]{64}", stamp)
        or not isinstance(identity, str)
        or not identity
        or not isinstance(parser_version, str)
        or not parser_version
        or fixture_version != "discovery-v1"
    ):
        return None
    return {
        "admitted_input": admitted,
        "generated_output": generated,
        "count_basis": count_basis,
        "control": control,
        "identity": identity,
        "parser_version": parser_version,
        "fixture_version": fixture_version,
        "evidence_digest": stamp,
        "source": source if isinstance(source, str) else None,
    }


def proposal_body(plan: EditPlan) -> str:
    marker = PR_MARKER
    if plan.proposal_kind == "removals":
        from citypods.provider_catalog.retire import PR_MARKER as marker
    elif plan.proposal_kind == "limits":
        marker = "<!-- citypods:provider-catalog-limits -->"
    if plan.proposal_kind == "context":
        marker = "<!-- citypods:provider-catalog-context -->"
    lines = [marker, "Provider catalog evidence reverified against current main.", ""]
    if plan.primary_changes:
        lines += [
            "Primary changes require human verification: " + ", ".join(plan.primary_changes),
            "",
        ]
    if plan.context_changes:
        lines += [
            "Source: explicit `/apply` context cap selection; no extra blanket cap margin.",
            "Provider-counted bounds retain existing estimator and route-selection safeguards.",
            "Budget-limited lower bounds are not exact maxima.",
            "",
        ]
    for change in plan.context_changes:
        from citypods.provider_catalog.limits import context_choice

        lines.append("- " + context_choice(change))
    for change in plan.rate_changes:
        lines.append(
            f"- {change.scope} `{change.target}` {change.metric}: {change.old} → {change.new}"
            + (" (material tightening greater than 50%)" if change.material else "")
        )
    if plan.rate_changes:
        lines += [
            "Source: explicit `/apply` rate increase"
            if any(c.action == "offer_increase" for c in plan.rate_changes)
            else "Source: proven automatic tightening",
            "",
        ]
    if plan.removal_confirmations:
        lines += ["Fresh removal confirmations:"]
        lines.extend(
            f"- `{route_id}` on account `{account_id}`: {verdict} (HTTP {status}) at `{checked_at}`"
            for route_id, account_id, verdict, status, checked_at in plan.removal_confirmations
        )
        lines.append("")
    if plan.method_changes:
        lines += ["Structured-output method changes (re-verified on the route today):"]
        lines.extend(
            f"- `{rid}` → `{method}` (verified {on})" for rid, method, on in plan.method_changes
        )
        lines.append("")
    if plan.routes:
        lanes_by_pool: dict[str, list[str]] = {}
        for lane, key in plan.backups:
            lanes_by_pool.setdefault(key, []).append(lane)
        lines += [
            "Route assignments (each route joins an existing or new model pool):",
            "",
            "| Route | Provider model | Account | Pool (`model_key`) | Lane backups |",
            "| --- | --- | --- | --- | --- |",
        ]
        for items in plan.routes:
            route = dict(items)
            lines.append(
                f"| `{route['route_id']}` | `{route['upstream_model']}` | `{route['account_id']}` "
                f"| `{route['model']}` | "
                + (", ".join(f"`{x}`" for x in lanes_by_pool.get(route["model"], [])) or "none")
                + " |"
            )
        lines.append("")
    if plan.route_notes:
        lines += ["Input-cap evidence for proposed routes (measured, or marked provisional):"]
        for route_id, notes in plan.route_notes:
            lines.append(f"- `{route_id}`")
            lines.extend(f"  - {note}" for note in notes)
        lines.append("")
    for model, model_lanes, targets in plan.last_routes:
        lines += [
            f"Last route for `{model}` removed. Lanes listing it: "
            f"{', '.join(f'`{x}`' for x in model_lanes) or 'none'}. Queued jobs naming it fail as "
            "`route_retired` unless it is aliased to a pool that serves them.",
        ]
        if targets:
            lines += [
                "Possible alias targets (verify score, context and JSON method first):",
                *[f"- `{model}` → `{t}`" for t in targets],
                "",
                "```yaml",
                "model_aliases:",
                f"  {model}:",
                f"    to: {targets[0]}",
                '    reason: "<evidence>"',
                '    decided_on: "<date>"',
                "```",
            ]
        lines.append("")
    for label, values in (
        ("Selected", plan.applied),
        ("Deferred (still ticked)", plan.deferred),
        ("Rejected", plan.rejected),
    ):
        if values:
            lines += [f"{label}:", *[f"- {value}" for value in values], ""]
    lines += [
        f"Base: `{plan.base_commit}`.",
        "Validated with both compilers and catalog/lane/limit tests in the workflow.",
        "No automatic merge/deployment, pipeline bump or completed-artifact invalidation.",
        "Lane repairs apply to newly created jobs; stored queued-job policies are unchanged."
        if plan.proposal_kind == "removals" or plan.removed_routes
        else "No primary changes or catalog backfill.",
    ]
    return "\n".join(lines) + "\n"


def parse_context_choice(value):
    """Strict exact syntax; a parsed choice is advisory until trusted history rebuilds it.

    Accepts the older visible `(context <digest>)` wording so existing ticks still parse; the
    current wording keeps the digest in a hidden HTML comment for readability.
    """
    match = re.fullmatch(
        r"`([A-Za-z0-9_.:-]{1,128})`: set "
        r"`(input_context_limit|hard_input_ceiling|output_context_limit)` "
        r"from (null|[1-9][0-9]*) to ([1-9][0-9]*) <!-- context ([a-f0-9]{64}) -->",
        value,
    ) or re.fullmatch(
        r"([A-Za-z0-9_.:-]{1,128}): set (hard_input_ceiling|output_context_limit) "
        r"from (null|[1-9][0-9]*) to ([1-9][0-9]*) \(context ([a-f0-9]{64})\)",
        value,
    )
    if not match:
        raise ValueError("invalid context choice")
    rid, field, old, new, stamp = match.groups()
    return rid, field, None if old == "null" else int(old), int(new), stamp
