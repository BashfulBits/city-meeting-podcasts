"""Report rework: artifact state, scoring fallbacks, per-model decisions, method switch."""

import io
import zipfile
from dataclasses import replace
from datetime import date

import requests

from citypods.compute.llm_lanes import LaneConfig
from citypods.provider_catalog.apply import (
    SOURCE_PATHS,
    ApplyConfig,
    Decision,
    parse_decisions,
    plan_apply,
    proposal_body,
)
from citypods.provider_catalog.config_edit import apply_config_edits
from citypods.provider_catalog.evidence import digest
from citypods.provider_catalog.issue import (
    decision_choices,
    decode_state,
    method_choice,
    render_body,
)
from citypods.provider_catalog.model_facts import catalog_facts, hugging_face_facts, plain
from citypods.provider_catalog.quality import AA_METRIC, QualityIndex, fetch_quality_index
from citypods.provider_catalog.reconcile import Anomaly, Candidate, Report
from citypods.provider_catalog.state_store import (
    ARTIFACT_PREFIX,
    STATE_FILE,
    bulk_ref,
    encode_bulk,
    restore_bulk,
    split_bulk,
)

TODAY = date(2026, 10, 31)


# --- state store -------------------------------------------------------------------------------


def _artifact(bulk, run_id="42", **meta):
    raw = encode_bulk(bulk)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(STATE_FILE, raw)
    listing = {
        "artifacts": [
            {"id": 7, "name": f"{ARTIFACT_PREFIX}{run_id}", "size_in_bytes": len(raw), **meta}
        ]
    }
    return listing, buffer.getvalue()


def _api(listing, **run):
    ours = {
        "path": ".github/workflows/provider-catalog-reconcile.yml",
        "head_branch": "main",
        "event": "schedule",
        "head_repository": {"full_name": "o/r"},
        **run,
    }
    return lambda path: listing if path.endswith("/artifacts?per_page=100") else ours


def test_bulk_state_leaves_the_issue_and_comes_back_by_run_and_digest():
    state = {"catalogs": {"a": {}}, "canaries": {"k": 1}, "structured_checks": {}, "last_full": {}}
    compact, bulk = split_bulk(state)
    assert set(compact) == {"last_full"} and set(bulk) == {
        "catalogs",
        "canaries",
        "structured_checks",
    }
    listing, archive = _artifact(bulk)
    issue_state = {**compact, "bulk_ref": bulk_ref(bulk, "42")}
    restored, note = restore_bulk(
        issue_state, repository="o/r", api=_api(listing), download=lambda _p: archive
    )
    assert restored["catalogs"] == {"a": {}} and restored["canaries"] == {"k": 1}
    assert "restored" in note


def test_a_missing_expired_or_tampered_artifact_costs_memory_only():
    _, bulk = split_bulk({"catalogs": {"a": {}}})
    ref = {"bulk_ref": bulk_ref(bulk, "42")}
    listing, archive = _artifact(bulk)
    cases = [
        ({"artifacts": []}, archive, "missing"),
        (_artifact(bulk, expired=True)[0], archive, "missing"),
        (listing, _artifact({"catalogs": {"x": {}}})[1], "digest"),
    ]
    for lst, data, word in cases:
        state, note = restore_bulk(
            dict(ref), repository="o/r", api=_api(lst), download=lambda _p, d=data: d
        )
        assert "catalogs" not in state and word in note
    for foreign in (
        {"head_branch": "evil"},
        {"path": ".github/workflows/x.yml"},
        {"event": "pull_request"},
    ):
        state, note = restore_bulk(
            dict(ref), repository="o/r", api=_api(listing, **foreign), download=lambda _p: archive
        )
        assert "catalogs" not in state and "not a reconcile run" in note
    bad = {"bulk_ref": {"run_id": "../x", "sha256": "z"}}
    assert "malformed" in restore_bulk(bad, repository="o/r", api=None, download=None)[1]
    # No reference: an inline (older) state is already complete.
    assert restore_bulk({"catalogs": {}}, repository="o/r", api=None, download=None)[1] == ""


def test_the_issue_keeps_only_decision_state_when_a_bulk_reference_exists():
    report = Report(state={"catalogs": {"p": {"models": [["m"] * 6] * 500}}, "last_full": {}})
    inline = decode_state(render_body(report, run_date="2026-10-31"))
    assert "catalogs" in inline
    report.state["bulk_ref"] = bulk_ref(split_bulk(report.state)[1], "9")
    slim = decode_state(render_body(report, run_date="2026-10-31"))
    assert "catalogs" not in slim and slim["bulk_ref"]["run_id"] == "9"


# --- scoring -----------------------------------------------------------------------------------


class _Session:
    def __init__(self, routes):
        self.routes, self.urls = routes, []

    def get(self, url, **kwargs):
        self.urls.append(url)
        status, payload = self.routes.get(url, (404, {}))
        response = requests.Response()
        response.status_code = status
        response.json = lambda: payload
        return response


def _row(creator, slug, value, creator_slug=None):
    return {
        "model_creator": {"name": creator, "slug": creator_slug or creator.lower()},
        "slug": slug,
        "evaluations": {AA_METRIC: value},
    }


def test_a_moved_endpoint_falls_back_and_a_total_failure_is_reported(monkeypatch):
    monkeypatch.setenv("ARTIFICIAL_ANALYSIS_API_KEY", "k")
    old = "https://artificialanalysis.ai/api/v2/language/models/free"
    new = "https://artificialanalysis.ai/api/v2/data/llms/models"
    session = _Session({old: (200, {"data": [_row("MiniMax", "minimax-m3-1-flash", 29)]})})
    index = fetch_quality_index(session)
    assert index.error is None and session.urls == [new, old]
    assert index.score("minimaxai/minimax-m3.1-flash") == 29
    failed = fetch_quality_index(_Session({}))
    assert "HTTP 404" in failed.error and failed.error.count("Artificial Analysis") == 2


def test_size_suffix_and_publisher_aliases_match_aa_slugs():
    index = QualityIndex(scores={("mistral", "mistral-large-4"): 26.0})
    assert index.score("mistralai/mistral-large-4-1t-a52b") == 26.0
    # A different size is a different model, so it is never matched by stripping.
    assert index.score("mistralai/mistral-large-4-8b") is None


# --- facts -------------------------------------------------------------------------------------


def test_catalog_facts_are_short_inert_text():
    facts = catalog_facts(
        "cohere/north-mini-code-30b-a3b:free",
        {
            "description": "Great <b>model</b> [click](http://evil) @everyone " + "x" * 400,
            "created": 1_780_000_000,
            "expiration_date": "2026-10-31",
            "architecture": {"input_modalities": ["text", "image"]},
        },
    )
    assert facts["size"] == "30B (3B active)" and facts["expires"] == "2026-10-31"
    assert facts["inputs"] == "text, image" and facts["released"].startswith("2026-")
    assert len(facts["summary"]) <= 220 and not any(c in facts["summary"] for c in "<>[]@")
    assert plain("a `b` | c\nd") == "a b c d"


def test_hugging_face_needs_one_unambiguous_match():
    row = {
        "id": "org/Model-X",
        "createdAt": "2026-07-21T00:00:00Z",
        "tags": ["license:mit"],
        "safetensors": {"total": 29_776_626_688},
    }
    one = _Session({"https://huggingface.co/api/models": (200, [row])})
    facts = hugging_face_facts(one, "vendor/model-x:free")
    assert facts["license"] == "mit" and facts["params"] == "29.8B parameters"
    two = _Session({"https://huggingface.co/api/models": (200, [row, {**row, "id": "o2/model-x"}])})
    assert hugging_face_facts(two, "vendor/model-x") == {}


# --- report ------------------------------------------------------------------------------------


def _cand(provider, model, **kw):
    return Candidate(
        provider,
        model,
        None,
        None,
        1000,
        (("Hub", "https://example.test"),),
        (),
        "2026-10-31",
        structured_output_method="json_schema",
        **kw,
    )


def test_decisions_are_grouped_per_model_and_every_row_is_still_machine_readable():
    # `CANDIDATE` with ready discovery gets add/ignore checkboxes under ## Decisions.
    ready_discovery = {
        "axes": [
            {"axis": "input", "admitted": 12_000, "count_basis": "input", "control": "input:v2"},
            {"axis": "output", "admitted": 4_096, "count_basis": "output", "control": "output:v2"},
        ],
        "input_characterization": {
            "admitted_input": 12_000,
            "generated_output": 200,
            "count_basis": "input",
            "control": "input:v2",
            "identity": "id",
            "parser_version": "p1",
            "fixture_version": "discovery-v1",
            "evidence_digest": "a" * 64,
        },
    }
    report = Report(
        candidates=[
            _cand(
                "kilo",
                "x/new:free",
                discovery=ready_discovery,
                facts={"summary": "A *fine* model", "expires": "2026-11-30"},
            ),
            _cand("openrouter", "x/new:free", discovery=ready_discovery),
            _cand("nvidia", "y/other", discovery=ready_discovery),
        ],
        quality_error="Artificial Analysis HTTP 401",
    )
    body = render_body(report, run_date="2026-10-31")
    assert body.count("**`x/new`**") == 1 and "**`y/other`**" in body
    assert "**free tier ends 2026-11-30**" in body
    assert "Quality data unavailable: Artificial Analysis HTTP 401" in body
    block = body.split("<!-- citypods-review-decisions:start -->")[1].split(
        "<!-- citypods-review-decisions:end -->"
    )[0]
    rows = [line[6:] for line in block.splitlines() if line.startswith("- [ ] ")]
    assert set(rows) == set(decision_choices(report)) and len(rows) == 6
    ticked = body.replace("- [ ] `kilo/x/new:free`: ignore", "- [x] `kilo/x/new:free`: ignore")
    # Re-rendering keeps the tick, and parse_decisions still reads it through the new layout.
    assert "- [x] `kilo/x/new:free`: ignore" in render_body(
        report, run_date="2026-11-01", previous_body=ticked
    )
    [decision] = parse_decisions(ticked, report)
    assert decision.action == "ignore" and decision.key == "kilo/x/new:free"


def test_testing_candidates_render_without_checkboxes_and_keep_last_full():
    waiting = _cand(
        "nvidia",
        "thinkingmachines/inkling-2-small",
        discovery={
            "axes": [
                {"axis": "input", "admitted": 1_000_000, "count_basis": "input", "control": "v2"}
            ],
            "input_characterization": {
                "admitted_input": 1_000_000,
                "generated_output": 200,
                "count_basis": "input",
                "control": "v2",
                "identity": "id",
                "parser_version": "p1",
                "fixture_version": "discovery-v1",
                "evidence_digest": "a" * 64,
            },
        },
    )
    report = Report(candidates=[waiting])
    assert decision_choices(report) == ()
    assert not report.actionable
    body = render_body(report, run_date="2026-12-03")
    assert "**Measuring (no action needed yet)**" in body
    assert "**`nvidia/thinkingmachines/inkling-2-small`**" not in body
    assert "**`thinkingmachines/inkling-2-small`**" in body
    assert "<!-- citypods-review-decisions:start -->" not in body
    assert "- [ ]" not in body


def test_full_state_handoff_restores_latest_v2_artifact_and_ignores_legacy():
    from datetime import UTC, datetime

    from citypods.provider_catalog.state_store import (
        ARTIFACT_PREFIX,
        STATE_FILE,
        encode_full_state,
        restore_latest_state,
    )

    state = {
        "last_full": {"candidates": [{"provider": "nvidia", "model": "inkling-2-small"}]},
        "route_checks": {"r1": "2026-12-03"},
        "catalogs": {"nvidia": {}},
    }
    raw = encode_full_state(state)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(STATE_FILE, raw)
    archive_bytes = buf.getvalue()

    def api(path):
        if path == "repos/o/r":
            return {"default_branch": "main"}
        if "workflows/provider-catalog-reconcile.yml/runs" in path:
            return {
                "workflow_runs": [
                    {
                        "id": 99,
                        "path": ".github/workflows/provider-catalog-reconcile.yml",
                        "head_branch": "main",
                        "event": "schedule",
                        "head_repository": {"full_name": "o/r"},
                        "created_at": "2026-12-03T10:00:00Z",
                    }
                ]
            }
        if path.endswith("/artifacts?per_page=100"):
            return {
                "artifacts": [
                    {
                        "id": 7,
                        "name": f"{ARTIFACT_PREFIX}99",
                        "size_in_bytes": len(raw),
                        "expired": False,
                    }
                ]
            }
        raise AssertionError(path)

    restored, note = restore_latest_state(
        repository="o/r",
        now=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
        api=api,
        download=lambda _p: archive_bytes,
    )
    assert restored is not None and restored["route_checks"] == {"r1": "2026-12-03"}
    assert restored["catalogs"] == {"nvidia": {}}
    assert "99" in note

    # Pre-v2 bulk-only artifact triggers legacy fallback (returns None).
    legacy_buf = io.BytesIO()
    legacy_raw = encode_bulk({"catalogs": {"nvidia": {}}})
    with zipfile.ZipFile(legacy_buf, "w") as archive:
        archive.writestr(STATE_FILE, legacy_raw)
    legacy_bytes = legacy_buf.getvalue()
    fallback, fallback_note = restore_latest_state(
        repository="o/r",
        now=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
        api=api,
        download=lambda _p: legacy_bytes,
    )
    assert fallback is None and "predates full-state handoff" in fallback_note


def test_every_anomaly_says_what_happens_next():
    def anomaly(rid, verdict, absent=True, **kw):
        return Anomaly("p", rid, "m", verdict, "why", absent, **kw)

    report = Report(
        anomalies=[
            anomaly("gone", "retired", lane_usage=(("lane", ("other",)),)),
            anomaly("stalls", "retired", lane_usage=(("lane", ()),)),
            anomaly("listed", "not_served", absent=False),
            anomaly("paid", "not_entitled"),
            anomaly("json", "structured_output_invalid", alternative_method="json_object"),
        ]
    )
    body = render_body(report, run_date="2026-10-31")
    # The three without a checkbox say what happens next; the paid route is a remove/ignore tick.
    assert body.count("Next:") == 4
    # A model the provider still lists is never removed (maintainer decision 2026-12-26).
    assert "kept while the provider still lists the model" in body
    assert "opens a removal PR" in body and "no automatic removal while a lane would stall" in body
    assert "switch to `json_object`" in body and "keep as a paid route" in body
    assert "- [ ] `paid`: remove" in body and "- [ ] `paid`: ignore" in body
    assert "Slice 3" not in body


# --- method switch and provisional unlisted routes ---------------------------------------------

ROUTES_YAML = """routes:
  - route_id: r1
    model: m
    provider: host
    upstream_model: creator/m
    account_id: primary
    structured_output_method: json_schema
    structured_output_verified_on: 2026-10-01
    rpm: 1
    concurrency: 1
    free: true
"""


def _method_fixture():
    route = {
        "route_id": "r1",
        "model": "m",
        "provider": "host",
        "upstream_model": "creator/m",
        "account_id": "primary",
        "structured_output_method": "json_schema",
        "structured_output_verified_on": "2026-10-01",
        "rpm": 1,
        "concurrency": 1,
        "free": True,
    }
    texts = dict.fromkeys(SOURCE_PATHS, "x: 1\n")
    texts[SOURCE_PATHS[0]] = ROUTES_YAML
    config = ApplyConfig(
        {
            "providers": {"host": {"accounts": [{"id": "primary"}]}},
            "routes": [route],
            "structured_output_methods": {"json_schema": {}, "json_object": {}},
        },
        {"lane": LaneConfig("lane", ("m",), 1, 1, 1)},
        texts,
        "sha",
        TODAY,
    )
    anomaly = Anomaly(
        "host",
        "r1",
        "creator/m",
        "structured_output_invalid",
        "bad",
        False,
        observed_on=TODAY.isoformat(),
        config_digest=digest(route),
        contended=False,
        alternative_method="json_object",
    )
    return config, anomaly, route


def test_switching_a_routes_structured_output_method_is_reverified_and_edited_in_place():
    config, anomaly, route = _method_fixture()
    report = Report(anomalies=[anomaly])
    ticked = render_body(report, run_date=TODAY.isoformat()).replace(
        f"- [ ] {method_choice('r1', 'json_object')}", f"- [x] {method_choice('r1', 'json_object')}"
    )
    [decision] = parse_decisions(ticked, report)
    assert decision.action == "set_method" and decision.model == "json_object"
    plan = plan_apply(report, (decision,), config)
    assert plan.method_changes == (("r1", "json_object", TODAY.isoformat()),)
    out = apply_config_edits(config.texts, plan)[SOURCE_PATHS[0]]
    assert "structured_output_method: json_object" in out
    assert "structured_output_verified_on: 2026-10-31" in out
    assert "`r1` → `json_object`" in proposal_body(plan)
    # A changed route, a stale proof or an inherited method never produces an edit.
    stale = replace(anomaly, observed_on="2026-10-30")
    assert plan_apply(Report(anomalies=[stale]), (decision,), config).deferred
    config.limits["routes"][0] = {**route, "free": True, "rpm": 2}
    assert plan_apply(report, (decision,), config).deferred
    config.limits["routes"][0] = {k: v for k, v in route.items() if k != "structured_output_method"}
    inherited = replace(anomaly, config_digest=digest(config.limits["routes"][0]))
    moved = replace(decision, route_digest=inherited.config_digest)
    assert "inherits" in plan_apply(Report(anomalies=[inherited]), (moved,), config).deferred[0]


def test_a_route_needs_a_measured_output_limit_when_no_claim_exists():
    from tests.test_provider_catalog_apply import CANDIDATE, DISCOVERY, PROOF, config

    proof = replace(PROOF, output_context_limit=None)
    digest_ = DISCOVERY["input_characterization"]["evidence_digest"]
    decision = Decision("host", "creator/new", "add", (), proof, discovery_digest=digest_)

    def planned(discovery):
        report = Report(
            candidates=[replace(CANDIDATE, evidence=proof.to_dict(), discovery=discovery)]
        )
        return plan_apply(report, (decision,), config())

    unmeasured = planned(DISCOVERY)
    assert not unmeasured.routes and "output limit is not" in unmeasured.deferred[0]
    output_axis = {
        "axis": "output",
        "admitted": 8192,
        "count_basis": "completion_including_reasoning",
        "control": "output:v2",
        "published": None,
    }
    measured = planned({**DISCOVERY, "axes": [*DISCOVERY["axes"], output_axis]})
    route = dict(measured.routes[0])
    assert route["output_context_limit"] == 8192
    assert "measured output search" in measured.route_notes[0][1][-1]
    # An unverified count basis or a missing control is not a measurement.
    for bad in ({"count_basis": "local_estimate"}, {"control": ""}, {"admitted": 0}):
        flawed = planned({**DISCOVERY, "axes": [*DISCOVERY["axes"], {**output_axis, **bad}]})
        assert not flawed.routes


def test_the_bar_is_the_weakest_scored_model_our_lanes_run():
    from citypods.provider_catalog.reconcile import production_floor

    quality = QualityIndex(scores={("openai", "gpt-oss-120b"): 30.0, ("nvidia", "x"): 50.0})
    assert production_floor({"a": [41.0, 33.5], "b": [38.0], "c": []}, quality) == (
        33.5,
        "weakest AA-scored model our lanes run",
    )
    # No lane model is scored: fall back to the pinned reference models, and say so.
    assert production_floor({"a": []}, quality)[1] == "pinned reference models"


def test_measurement_plan_orders_input_before_output_and_skips_weak_or_claimed_models():
    from citypods.provider_catalog.reconcile import measurement_plan

    def cand(model, score, discovery=None, provider=None):
        return {
            "provider": provider or f"p-{model}",
            "model": model,
            "score": score,
            "discovery": discovery,
        }

    measured_input = {
        "axes": [{"axis": "input", "admitted": 9000}, {"axis": "output", "admitted": None}]
    }
    claimed = {
        "axes": [
            {"axis": "input", "admitted": 9000},
            {"axis": "output", "admitted": None, "published": 4096},
        ]
    }
    state = {
        "last_full": {
            "candidates": [
                cand("unscored", None),
                cand("good", 40.0),
                cand("weak", 5.5),
                cand("deferred", 31.0, {"reason": "automatic_discovery_deferred_run_budget"}),
                cand("needs-output", 35.0, measured_input),
                cand("has-claim", 36.0, claimed),
                cand(
                    "done",
                    37.0,
                    {"axes": [{"axis": "input", "admitted": 1}, {"axis": "output", "admitted": 2}]},
                ),
            ]
        }
    }
    assert measurement_plan(state, 30.0, 2) == {
        "p-needs-output/needs-output": "output",
        "p-good/good": "input",
        "p-deferred/deferred": "input",
        "p-unscored/unscored": "input",
    }
    assert list(measurement_plan(state, 30.0, 9)) == [
        "p-needs-output/needs-output",
        "p-good/good",
        "p-deferred/deferred",
        "p-unscored/unscored",
    ]
    assert measurement_plan(state, 30.0, 0) == {
        "p-needs-output/needs-output": "output",
        "p-good/good": "input",
    }
    contended = {"reason": "automatic_discovery_deferred_pause_contended"}
    retry = {"last_full": {"candidates": [cand("again", 31.0, contended)]}}
    assert measurement_plan(retry, 30.0, 1) == {"p-again/again": "input"}


def test_measurement_plan_names_one_candidate_per_provider_with_fallback_providers():
    from citypods.provider_catalog.reconcile import measurement_plan

    rows = [
        {"provider": "nvidia", "model": "a", "score": 50.0},
        {"provider": "nvidia", "model": "b", "score": 49.0},
        {"provider": "kilo", "model": "c", "score": None},
        {"provider": "groq", "model": "d", "score": None},
        {"provider": "zai", "model": "e", "score": None},
    ]
    plan = measurement_plan({"last_full": {"candidates": rows}}, 10.0, 1)
    # NVIDIA's second model waits; the slot limit (1) plus two fallback providers.
    assert list(plan) == ["nvidia/a", "groq/d", "kilo/c"]


def test_a_method_switch_keeps_the_quoting_of_tool_written_routes():
    config, anomaly, route = _method_fixture()
    quoted = ROUTES_YAML.replace(
        "structured_output_verified_on: 2026-10-01", "structured_output_verified_on: '2026-10-01'"
    )
    config.texts[SOURCE_PATHS[0]] = quoted
    config.limits["routes"][0]["structured_output_verified_on"] = "2026-10-01"
    report = Report(anomalies=[anomaly])
    decision = Decision(
        "host", "json_object", "set_method", route_id="r1", route_digest=digest(route)
    )
    plan = plan_apply(report, (decision,), config)
    out = apply_config_edits(config.texts, plan)[SOURCE_PATHS[0]]
    assert "structured_output_verified_on: '2026-10-31'" in out


def test_the_nvidia_card_fetch_refuses_foreign_hosts_and_never_follows_redirects():
    from citypods.provider_catalog.model_facts import nvidia_card_summary

    class Boom:
        def get(self, *a, **k):
            raise AssertionError("must not fetch")

    assert nvidia_card_summary(Boom(), (("NVIDIA Build", "https://evil.test/x"),)) == ""


def test_placeholder_release_dates_and_vendor_boilerplate_are_not_facts(monkeypatch):
    from citypods.provider_catalog.model_facts import nvidia_card_summary

    assert "released" not in catalog_facts("x/y", {"created": 735790403})
    assert catalog_facts("x/y", {"created": "2026-08-10"})["released"] == "2026-08-10"

    class Card:
        def __init__(self, text):
            self.text, self.ok = text, True

    class Session_:
        def get(self, *a, **k):
            return Card(
                "Our AI models are designed and/or optimized to run on NVIDIA GPU-accelerated "
                "systems, leveraging hardware and software frameworks for speed.\n\n"
                "Muse Glimmer is a multimodal reasoning model built for local agents, "
                "coding and tool use."
            )

    monkeypatch.setattr(
        "citypods.provider_catalog.model_facts.validate_source_url", lambda *a, **k: None
    )
    summary = nvidia_card_summary(Session_(), (("NVIDIA Build", "https://build.nvidia.com/x"),))
    assert summary.startswith("Muse Glimmer is a multimodal")


def test_the_header_names_the_bar_and_where_it_comes_from():
    report = Report(floor=33.5, ceiling=52.0, floor_source="weakest AA-scored model our lanes run")
    body = render_body(report, run_date="d")
    assert "the models our lanes run score 33.5–52" in body
    assert "models at or below 33.5 are skipped automatically" in body
    assert "No quality bar" in render_body(Report(), run_date="d")


def test_a_future_free_tier_expiry_is_kept_but_a_future_release_date_is_not():
    facts = catalog_facts("x/y", {"expiration_date": "2099-01-01", "created": "2099-01-01"})
    assert facts["expires"] == "2099-01-01" and "released" not in facts


def test_a_new_session_keeps_the_axes_it_did_not_measure():
    from citypods.provider_catalog.reconcile import _merge_discovery

    previous = {
        "axes": [
            {"axis": "input", "admitted": 9000},
            {"axis": "output", "admitted": None},
        ],
        "input_characterization": {"evidence_digest": "a" * 64},
    }
    new = {"axes": [{"axis": "output", "admitted": 4096}], "reason": "complete"}
    merged = _merge_discovery(previous, new)
    assert [(a["axis"], a["admitted"]) for a in merged["axes"]] == [
        ("input", 9000),
        ("output", 4096),
    ]
    assert merged["input_characterization"] == previous["input_characterization"]
    assert _merge_discovery(None, new) is new


def test_measurement_plan_requeues_unfinished_input_searches_with_a_bounded_number_of_tries():
    from citypods.provider_catalog.reconcile import measurement_plan

    def cand(model, discovery):
        return {"provider": "nvidia", "model": model, "score": None, "discovery": discovery}

    outage = {
        "reason": "outage",
        "retryable": True,
        "axes": [{"axis": "input", "reason": "outage"}],
    }
    stalled = {"retryable": True, "axes": [{"axis": "input", "reason": "stalled"}]}
    stub = {"reason": "below_automatic_quality_floor", "axes": []}
    state = {
        "last_full": {"candidates": [cand("out", outage), cand("stall", stalled), cand("s", stub)]},
        "canaries": {"nvidia/stall": {"measure_attempts": 4}},
    }
    # Time-bound mode lists several candidates of one provider; the exhausted and stub ones wait.
    assert measurement_plan(state, 10.0, 16, per_provider=False) == {"nvidia/out": "input"}
    state["canaries"]["nvidia/stall"]["measure_attempts"] = 3
    assert measurement_plan(state, 10.0, 16, per_provider=False) == {
        "nvidia/out": "input",
        "nvidia/stall": "input",
    }
    assert len(measurement_plan(state, 10.0, 16)) == 1  # fixed mode: one per provider
    assert len(measurement_plan(state, 10.0, 1, per_provider=False)) == 1


def test_measurement_plan_remeasures_a_partial_input_bound_left_by_a_drained_search():
    from citypods.provider_catalog.reconcile import measurement_plan

    def cand(model, reason, admitted):
        discovery = {
            "reason": reason,
            "retryable": True,
            "axes": [
                {"axis": "input", "admitted": admitted},
                {"axis": "output", "published": 8192},
            ],
        }
        return {"provider": "gemini", "model": model, "score": None, "discovery": discovery}

    state = {
        "last_full": {
            "candidates": [
                cand("drained", "quota_deferred", 84_948),
                cand("done", "complete", 219_000),
            ]
        },
        "canaries": {"gemini/drained": {"measure_attempts": 1}},
    }
    plan = measurement_plan(state, 10.0, 16, per_provider=False)
    assert plan == {"gemini/drained": "input"}
    state["canaries"]["gemini/drained"]["measure_attempts"] = 4
    assert measurement_plan(state, 10.0, 16, per_provider=False) == {}


def test_measurement_plan_remeasures_an_input_bound_that_stalled():
    from citypods.provider_catalog.reconcile import measurement_plan

    def cand(model, axis_reason):
        discovery = {
            "reason": "partial",
            "retryable": True,
            "axes": [
                {"axis": "input", "admitted": 84_950, "reason": axis_reason},
                {"axis": "output", "published": 8192},
            ],
        }
        return {"provider": "gemini", "model": model, "score": None, "discovery": discovery}

    state = {"last_full": {"candidates": [cand("stuck", "stalled"), cand("edge", "complete")]}}
    assert measurement_plan(state, 10.0, 16, per_provider=False) == {"gemini/stuck": "input"}


def test_measurement_plan_moves_on_to_output_after_a_drained_input_bound_was_tried():
    """Admitted-then-429 input is a lower bound; do not re-send it daily (#2554)."""
    from citypods.provider_catalog.reconcile import measurement_plan

    discovery = {
        "reason": "quota_deferred",
        "retryable": True,
        "axes": [{"axis": "input", "admitted": 484_083, "reason": "quota_deferred"}],
    }
    row = {"provider": "beatapi_secondary", "model": "hy4", "score": None, "discovery": discovery}
    state = {
        "last_full": {"candidates": [row]},
        "canaries": {"beatapi_secondary/hy4": {"measure_attempts": 1}},
    }
    assert measurement_plan(state, 10.0, 16, per_provider=False) == {
        "beatapi_secondary/hy4": "output"
    }
    state["canaries"]["beatapi_secondary/hy4"]["measure_attempts"] = 0
    assert measurement_plan(state, 10.0, 16, per_provider=False) == {
        "beatapi_secondary/hy4": "input"
    }


def test_admitted_then_refused_session_gives_up_the_quota_retry_loop():
    from citypods.provider_catalog.reconcile import _admitted_then_refused

    admitted = {"observation": {"outcome": "admitted", "verified": True}}
    quota = {"observation": {"outcome": "quota"}}
    assert _admitted_then_refused({"attempts": [admitted, quota]})
    assert not _admitted_then_refused({"attempts": [quota, quota]})  # never admitted: keep waiting
    assert not _admitted_then_refused({"attempts": [quota, admitted]})  # last answer was fine


def test_usage_total_accepts_unitemised_thought_tokens_but_not_a_short_total():
    from citypods.provider_catalog.rules import _usage_total

    base = {"prompt_tokens": 12_000, "completion_tokens": 100}
    assert _usage_total({**base, "total_tokens": 12_400}) == 12_400  # thoughts in total only
    assert _usage_total({**base, "total_tokens": 12_000}) == 12_100  # short total stays invalid
    assert _usage_total({**base, "total_tokens": 99_000}) == 12_100  # absurd total stays invalid
