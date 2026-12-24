import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from citypods.judging.backends import Item
from citypods.judging.decision_batch import (
    build_items,
    canonical_json,
    native_request,
    normalize_results,
    serialize_jsonl,
)
from citypods.judging.tag_task import SUPPORTED
from citypods.judging.tasks import Subject, make_evidence

# Frozen smoke fixtures: subject ID, original qid suffix, evidence digest, and v1 item ID.
KARPO_SMOKE = (
    (
        "subj-0b32787cf7b78ac0a5b43a3a",
        "045228c7a10561861d2ccfcecd9899f0",
        "f2d014a2b270adb7a2a3db727297c7b7d871000b717af5c9aa2a3fa1209bf493",
    ),
    (
        "subj-0c765cbedee962c4c3f3605c",
        "439353b60f324e2692d6b67371096306",
        "ef8ac7465e0ecd8e2ffd2db066c5cef1359d890f7da734259035cf1b7fc09297",
    ),
    (
        "subj-1253630d0db42275ee305eff",
        "46bfd0a88cbfcdaafb76cd0132d4321c",
        "4198e0d9fc2c96fbecb44c2aa6b77e05adce26dcbe9a50ae410d44467cbafd81",
    ),
    (
        "subj-131512f93586886bf5b3b696",
        "05a17c6903f7f8c1bcd2f6bfff3eaead",
        "174980d274145a5e2223d5ee9f514c9bc4ed0ce4fe0819f81cd7989786d16c07",
    ),
)


def test_karpo_smoke_matches_frozen_evidence_and_reference_verdicts():
    from citypods.judging.open_weight_eval import build_requests, load_manifest

    manifest = load_manifest()
    requests = build_requests(manifest, "holdout")
    reference_dir = Path("evals/open-weight-decision/results")
    results = [
        json.loads(
            (reference_dir / f"2026-11-18-holdout-karpo-{model}-fp8-holdout-main.json").read_text()
        )["answers"]
        for model in ("9b", "12b")
    ]
    expected = (False, True, True, False)
    for (subject_id, evidence_hash, item_id), verdict in zip(KARPO_SMOKE, expected, strict=True):
        source = next(entry for entry in manifest["tags"] if entry["id"] == subject_id)
        request = requests[f"tags/{subject_id}"]
        subject = Subject("tag", subject_id, source["uid"], None, None, {})
        candidate = Item(SUPPORTED, "T1", make_evidence("T1", request["state"]), (subject,))
        assert candidate.qid == f"{subject_id}:supported:T1"
        assert candidate.evidence.digest == evidence_hash
        row = build_items([candidate])[0]
        assert row["item_id"] == item_id
        assert row["question"] == request["questions"]["supported"]
        assert all((result[f"tags/{subject_id}"]["p"] >= 0.5) is verdict for result in results)


def test_karpo_canary_packets_are_bounded_and_deterministic():
    from scripts.decision_batch_pilot import _karpo_canary_packets

    for model in ("karpo-9b-fp8", "karpo-12b-fp8"):
        smoke = _karpo_canary_packets(model, "smoke")
        assert smoke == _karpo_canary_packets(model, "smoke")
        assert [len(packet["karpo"]["rows_by_qid"]) for packet in smoke] == [2, 2]
        assert [
            qid.split(":")[0] for packet in smoke for qid in packet["karpo"]["rows_by_qid"]
        ] == [row[0] for row in KARPO_SMOKE]
        envelope = _karpo_canary_packets(model, "envelope")
        counts = [len(packet["karpo"]["rows_by_qid"]) for packet in envelope]
        assert all(1 <= count <= 32 for count in counts)
        assert counts == [1] * 128
        source = Path("workers/llm-dispatch-v2/src/index.js").read_text()
        for packets in (smoke, envelope):
            digests = [
                hashlib.sha256(canonical_json(packet).encode()).hexdigest() for packet in packets
            ]
            assert hashlib.sha256(canonical_json(digests).encode()).hexdigest() in source


def test_karpo_claim_checks_digest_and_preserves_duplicate_row_bindings():
    from citypods.compute.llm import _dispatch_request_digest
    from citypods.compute.llm_policy import LLMRequestPolicy
    from scripts.decision_batch_pilot import _karpo_canary_packets, _plan_karpo_claim

    payload = _karpo_canary_packets("karpo-9b-fp8", "smoke")[0]
    policy = LLMRequestPolicy(allowed_route_ids=("cloud_run_karpo_9b_fp8",))
    digest = _dispatch_request_digest(payload, policy)
    claim = {
        "model": "karpo-9b-fp8",
        "mode": "canary",
        "claim_id": "claim",
        "utc_day": "2026-12-03",
        "packets": [
            {"job_id": "first", "request_digest": digest, "payload": payload},
            {"job_id": "second", "request_digest": digest, "payload": payload},
        ],
    }
    plan = _plan_karpo_claim(claim, "a" * 64)
    assert plan["retain"] == ["first", "second"]
    assert len(plan["rows"]) == 2
    assert len(plan["settings"]["bindings"]) == 2
    broken = {**claim, "packets": [{**claim["packets"][0], "request_digest": "wrong"}]}
    with pytest.raises(ValueError, match="digest mismatch"):
        _plan_karpo_claim(broken, "a" * 64)


@pytest.mark.parametrize("question_id", ["supported", "publishable", "usefulness"])
def test_karpo_claim_accepts_moment_packets(question_id):
    """The producer packs moment questions for Karpo; the planner once rejected them all."""
    from citypods.compute.llm import _dispatch_request_digest
    from citypods.compute.llm_policy import LLMRequestPolicy
    from citypods.judging import moment_task
    from citypods.judging.backends import Item, KarpoBackend, Packet
    from citypods.judging.tasks import Subject, make_evidence
    from scripts.decision_batch_pilot import _plan_karpo_claim

    spec = {
        "supported": moment_task.SUPPORTED,
        "publishable": moment_task.PUBLISHABLE,
        "usefulness": moment_task.USEFULNESS,
    }[question_id]
    subject = Subject("moment", "m1", "uid", None, None, {})
    item = Item(spec, "T1", make_evidence("T1", "A quote and its transcript."), (subject,))
    job = KarpoBackend().build(Packet("judge:anchor", "anchor", "karpo-9b-fp8", (item,)))
    payload = {
        "model": "karpo-9b-fp8",
        "systemone": job.inputs["systemone"],
        "stream": False,
        "karpo": job.inputs["karpo"],
        "max_tokens": job.inputs["max_tokens"],
    }
    digest = _dispatch_request_digest(
        payload, LLMRequestPolicy(allowed_route_ids=("cloud_run_karpo_9b_fp8",))
    )
    claim = {
        "model": "karpo-9b-fp8",
        "mode": "live",
        "claim_id": "claim",
        "utc_day": "2026-12-23",
        "packets": [{"job_id": "moment", "request_digest": digest, "payload": payload}],
    }
    plan = _plan_karpo_claim(claim, "a" * 64)
    assert plan["retain"] == ["moment"] and plan["rejected"] == []


def test_karpo_moment_packets_are_keyed_apart_from_the_rejected_ones():
    from citypods.judging import moment_task
    from citypods.judging.backends import Item, Packet
    from citypods.judging.tasks import Subject, make_evidence

    def digest(task, model):
        subject = Subject(task, "s", "uid", None, None, {})
        item = Item(moment_task.SUPPORTED, "T1", make_evidence("T1", "text"), (subject,))
        return Packet("judge:anchor", "anchor", model, (item,)).recipe_hash

    assert digest("moment", "karpo-9b-fp8") != digest("tag", "karpo-9b-fp8")
    assert digest("moment", "gemini/gemini-decision-1") == digest("tag", "gemini/gemini-decision-1")


def test_karpo_claim_accepts_256_two_question_jobs():
    from citypods.compute.llm import _dispatch_request_digest
    from citypods.compute.llm_policy import LLMRequestPolicy
    from scripts.decision_batch_pilot import _karpo_canary_packets, _plan_karpo_claim

    payload = _karpo_canary_packets("karpo-9b-fp8", "smoke")[0]
    digest = _dispatch_request_digest(
        payload, LLMRequestPolicy(allowed_route_ids=("cloud_run_karpo_9b_fp8",))
    )
    claim = {
        "model": "karpo-9b-fp8",
        "mode": "live",
        "claim_id": "claim",
        "utc_day": "2026-12-03",
        "packets": [
            {"job_id": f"job-{i:03d}", "request_digest": digest, "payload": payload}
            for i in range(256)
        ],
    }
    plan = _plan_karpo_claim(claim, "a" * 64)
    assert len(plan["retain"]) == 256
    assert len(plan["settings"]["bindings"]) == 256
    assert plan["deferred"] == []


def test_karpo_claim_export_paginates_and_rejects_changed_claim(monkeypatch):
    from scripts import decision_batch_pilot as pilot

    packets = [{"job_id": f"job-{i:03d}"} for i in range(129)]
    calls = []

    def bridge(action, body):
        assert action == "claim"
        calls.append(body["offset"])
        return {
            "status": "claimed",
            "offset": body["offset"],
            "total": len(packets),
            "claim": {
                "claim_id": "other" if body["offset"] == 32 and changed[0] else "claim",
                "packets": packets[body["offset"] : body["offset"] + 16],
            },
        }

    changed = [False]
    monkeypatch.setattr(pilot, "_karpo_bridge_post", bridge)
    assert pilot._karpo_export_claim("karpo-9b-fp8", "live")["claim"]["packets"] == packets
    assert calls == list(range(0, 129, 16))
    changed[0] = True
    with pytest.raises(ValueError, match="changed during export"):
        pilot._karpo_export_claim("karpo-9b-fp8", "live")


def test_karpo_envelope_seed_is_paginated_with_stable_fixture_digests(monkeypatch):
    from scripts import decision_batch_pilot as pilot

    calls = []

    def bridge(action, body):
        assert action == "seed-canary"
        calls.append(body)
        return {"accepted": [{} for _ in body["packets"]], "rejected": []}

    monkeypatch.setattr(pilot, "_karpo_bridge_post", bridge)
    pilot._karpo_seed_canary("karpo-9b-fp8", "envelope")
    assert [page["offset"] for page in calls] == list(range(0, 128, 16))
    assert all(
        len(page["packets"]) == 16 and page["digests"] == calls[0]["digests"] for page in calls
    )
    assert len(calls[0]["digests"]) == 128


def test_karpo_canary_variant_is_sent_only_when_given_and_validated(monkeypatch):
    from scripts import decision_batch_pilot as pilot

    calls = []

    def bridge(action, body):
        calls.append(body)
        return {"accepted": [{} for _ in body["packets"]], "rejected": []}

    monkeypatch.setattr(pilot, "_karpo_bridge_post", bridge)
    pilot._karpo_seed_canary("karpo-9b-fp8", "smoke")
    assert "variant" not in calls[0]
    pilot._karpo_seed_canary("karpo-9b-fp8", "smoke", "r2")
    assert calls[1]["variant"] == "r2"
    assert calls[1]["digests"] == calls[0]["digests"]
    for bad in ("", "R2", "a b", "x" * 17):
        with pytest.raises(ValueError, match="variant"):
            pilot._karpo_seed_canary("karpo-9b-fp8", "smoke", bad)


@pytest.mark.parametrize("model", ["karpo-9b-fp8", "karpo-12b-fp8"])
def test_karpo_l4_planner_accepts_128_distinct_frozen_jobs(model):
    from citypods.compute.llm import _dispatch_request_digest
    from citypods.compute.llm_policy import LLMRequestPolicy
    from citypods.judging.backends import Item, KarpoBackend, Packet
    from citypods.judging.open_weight_eval import build_requests, load_manifest
    from citypods.judging.tag_task import SUPPORTED
    from citypods.judging.tasks import Subject, make_evidence
    from scripts.decision_batch_pilot import _fit_karpo_claim

    manifest = load_manifest()
    requests = build_requests(manifest, "holdout")
    tags = sorted(
        (row for row in manifest["tags"] if row["split"] == "holdout"), key=lambda r: r["id"]
    )
    packets = []
    route = "cloud_run_karpo_9b_fp8" if model == "karpo-9b-fp8" else "cloud_run_karpo_12b_fp8"
    policy = LLMRequestPolicy(allowed_route_ids=(route,))
    for tag in tags[:128]:
        subject = Subject("tag", tag["id"], tag["uid"], None, None, {})
        item = Item(
            SUPPORTED, "T1", make_evidence("T1", requests[f"tags/{tag['id']}"]["state"]), (subject,)
        )
        job = KarpoBackend().build(Packet("judge:anchor", "anchor", model, (item,)))
        payload = {
            "model": model,
            "systemone": job.inputs["systemone"],
            "stream": False,
            "karpo": job.inputs["karpo"],
            "max_tokens": job.inputs["max_tokens"],
        }
        packets.append(
            {
                "job_id": f"job-{len(packets):03d}",
                "payload": payload,
                "request_digest": _dispatch_request_digest(payload, policy),
            }
        )
    claim = {
        "model": model,
        "mode": "canary",
        "claim_id": "claim",
        "utc_day": "2026-12-03",
        "packets": packets,
    }
    batch, plan = _fit_karpo_claim(claim, "a" * 64)
    assert len(batch["retain"]) == 128
    assert len(batch["rows"]) == 128
    assert plan.chosen.timeout_seconds <= 420
    smaller, smaller_plan = _fit_karpo_claim(claim, "a" * 64, reservation_limit=90_000)
    assert 0 < len(smaller["retain"]) < 128
    assert smaller["retain"] == [packet["job_id"] for packet in packets[: len(smaller["retain"])]]
    assert smaller_plan.chosen.reservation_microdollars <= 90_000


def test_karpo_canary_claim_fits_the_estimated_l4_envelope():
    from citypods.compute.llm import _dispatch_request_digest
    from citypods.compute.llm_policy import LLMRequestPolicy
    from scripts.decision_batch_pilot import _fit_karpo_claim, _karpo_canary_packets

    model = "karpo-9b-fp8"
    payload = _karpo_canary_packets(model, "smoke")[0]
    policy = LLMRequestPolicy(allowed_route_ids=("cloud_run_karpo_9b_fp8",))
    claim = {
        "model": model,
        "mode": "canary",
        "claim_id": "claim",
        "utc_day": "2026-12-03",
        "packets": [
            {
                "job_id": "first",
                "request_digest": _dispatch_request_digest(payload, policy),
                "payload": payload,
            }
        ],
    }
    result, plan = _fit_karpo_claim(claim, "a" * 64)
    assert result["retain"] == ["first"]
    assert plan.chosen.gpu == "L4_KARPO" and plan.chosen.timeout_seconds <= 420
    _, live_plan = _fit_karpo_claim({**claim, "mode": "live"}, "a" * 64)
    assert live_plan is not None and live_plan.chosen.gpu == "L4_KARPO"


def item(name="one"):
    subject = Subject("tag", name, "episode", None, None, {"truth": True})
    return Item(SUPPORTED, "T1", make_evidence("T1", "évidence"), (subject,))


def response(row, **answer):
    return {
        "model": "karpo-9b-fp8",
        "answers": {row["item_id"]: {"type": "noul", "noul": 0.775, **answer}},
        "usage": {"input_tokens": 316, "output_tokens": 0},
    }


def test_rows_are_deterministic_content_addressed_and_gold_free():
    first = item()
    rows = build_items([first, item("two")])
    assert rows == build_items([item("two"), first])
    assert [r["item_id"] for r in rows] == sorted(r["item_id"] for r in rows)
    line = serialize_jsonl(rows)
    assert "évidence" in line and "truth" not in line
    assert [json.loads(x) for x in line.splitlines()] == rows
    assert line == serialize_jsonl(list(reversed(rows)))
    assert (
        build_items([first])[0]["item_id"]
        != build_items([replace(first, evidence=make_evidence("T1", "different"))])[0]["item_id"]
    )
    changed = replace(first.question, instruction="different rubric")
    assert (
        build_items([first])[0]["item_id"]
        != build_items([replace(first, question=changed)])[0]["item_id"]
    )
    with pytest.raises(ValueError):
        build_items([first, first])
    with pytest.raises(ValueError):
        canonical_json({"x": float("nan")})


def test_native_request_and_round_trip():
    rows = build_items([item(), item("two")])
    row = rows[0]
    assert native_request(row) == {
        "state": "évidence",
        "questions": {row["item_id"]: {"type": "noul", "instructions": SUPPORTED.instruction}},
    }
    replies = [response(rows[1]), response(rows[0], confidence=0.549)]
    result = normalize_results(rows, replies)
    assert [r["item_id"] for r in result] == [r["item_id"] for r in rows]
    assert result[0] == {
        "schema_version": 1,
        "item_id": row["item_id"],
        "status": "ok",
        "answer": {"type": "noul", "noul": 0.775, "confidence": 0.549},
        "input_tokens": 316,
    }
    with pytest.raises(ValueError):
        native_request({**row, "question": {"type": "choice", "instructions": "x"}})


def test_native_request_rejects_tampering_and_nontext_state():
    row = build_items([item()])[0]
    with pytest.raises(ValueError, match="item ID does not match content"):
        native_request({**row, "state": "different evidence"})
    with pytest.raises(ValueError, match="text evidence"):
        native_request({**row, "state": ["image"]})
    with pytest.raises(ValueError, match="schema version"):
        native_request({**row, "schema_version": True})


def test_launch_modes_share_a_job_and_manifest():
    from scripts.eval_decision_batch import cloud_run_command

    fields = {
        "job": "projects/test/locations/us-central1/jobs/decision-batch",
        "region": "us-central1",
        "manifest_id": "m",
        "attempt_id": "a",
    }
    regular = cloud_run_command(mode="regular", **fields)
    delayed = cloud_run_command(mode="delayed", **fields)
    assert "--async" in regular and "--wait" not in regular
    assert "--no-delay-execution" in regular
    assert "--delay-execution" in delayed
    regular.remove("--no-delay-execution")
    delayed.remove("--delay-execution")
    assert regular == delayed


@pytest.mark.parametrize("value", [True, "0.5", None, -0.1, 1.1, float("nan"), float("inf")])
@pytest.mark.parametrize("field", ["noul", "confidence"])
def test_invalid_probability(field, value):
    rows = build_items([item()])
    with pytest.raises(ValueError):
        normalize_results(rows, [response(rows[0], **{field: value})])


@pytest.mark.parametrize("value", [True, -1, 1.5, "10", None])
def test_invalid_token_count(value):
    rows = build_items([item()])
    reply = response(rows[0])
    reply["usage"]["input_tokens"] = value
    with pytest.raises(ValueError):
        normalize_results(rows, [reply])


def test_rejects_wrong_ids_and_cardinality():
    rows = build_items([item(), item("two")])
    good = response(rows[0])
    unknown = response({"item_id": "unknown"})
    for replies in ([good], [good, good], [good, unknown], [good, good, good]):
        with pytest.raises(ValueError):
            normalize_results(rows, replies)
    multi = response(rows[0])
    multi["answers"].update(response(rows[1])["answers"])
    with pytest.raises(ValueError):
        normalize_results(rows, [multi, response(rows[1])])


def moment_item(question, *, reverse=False):
    from citypods.judging.tasks import Subject

    subject = Subject("moment", "candidate-1", "episode", "episode", None, {"truth": True})
    options = (
        (("A", "candidate-2"), ("B", "candidate-1"))
        if reverse
        else (("A", "candidate-1"), ("B", "candidate-2"))
    )
    return Item(
        question,
        "T1",
        make_evidence("T1", "A: quote one\nB: quote two"),
        (subject,),
        options=options if question.kind == "choose" else (),
        order="_r" if reverse else "",
    )


@pytest.mark.parametrize("count", [255, 256])
def test_native_option_limit_for_choice_and_score(count):
    from citypods.judging.moment_task import BEST, USEFULNESS

    options = tuple((str(i), f"candidate-{i}") for i in range(count))
    levels = tuple(f"level-{i}" for i in range(count))
    items = [
        replace(moment_item(BEST), options=options),
        moment_item(replace(USEFULNESS, levels=levels)),
    ]
    for row in build_items(items):
        if count == 255:
            assert len(native_request(row)["questions"][row["item_id"]]["criteria"]) == count
        else:
            with pytest.raises(ValueError, match="invalid question"):
                native_request(row)


def test_moment_native_shapes_and_reverse_mapping():
    from citypods.judging.moment_task import BEST, PUBLISHABLE, SUPPORTED, USEFULNESS

    for spec in (SUPPORTED, PUBLISHABLE):
        row = build_items([moment_item(spec)])[0]
        assert row["task"] == "moment"
        assert native_request(row)["questions"][row["item_id"]] == {
            "type": "noul",
            "instructions": spec.instruction,
        }
    score = build_items([moment_item(USEFULNESS)])[0]
    assert score["question"]["criteria"] == list(USEFULNESS.levels)
    choice = build_items([moment_item(BEST, reverse=True)])[0]
    assert choice["question_id"] == "best_r"
    assert choice["subject_ids"] == {"A": "candidate-2", "B": "candidate-1"}
    assert native_request(choice)["questions"][choice["item_id"]]["criteria"] == {
        "A": "Quote A",
        "B": "Quote B",
    }
    answers = [
        {
            "answers": {
                score["item_id"]: {
                    "type": "score",
                    "score": 2,
                    "expected_level": 1.86,
                    "confidence": 0.73,
                    "probabilities": {"0": 0.1, "1": 0.2, "2": 0.6, "3": 0.1},
                }
            }
        },
        {
            "answers": {
                choice["item_id"]: {
                    "type": "choice",
                    "choice": "A",
                    "confidence": 0.6,
                    "probabilities": {"A": 0.8, "B": 0.2},
                }
            }
        },
    ]
    results = normalize_results([score, choice], answers)
    assert results[0]["answer"] == answers[0]["answers"][score["item_id"]]
    assert results[1]["answer"] == answers[1]["answers"][choice["item_id"]]


@pytest.mark.parametrize(
    "field,value",
    [
        ("score", True),
        ("score", 1.5),
        ("score", 4),
        ("expected_level", float("nan")),
        ("expected_level", 4),
        ("expected_level", True),
        ("probabilities", {"0": 0.5}),
        ("probabilities", {"0": 0.1, "1": 0.2, "2": float("inf"), "3": 0.1}),
    ],
)
def test_invalid_score_answers(field, value):
    from citypods.judging.moment_task import USEFULNESS

    row = build_items([moment_item(USEFULNESS)])[0]
    answer = {"type": "score", "score": 2, field: value}
    with pytest.raises(ValueError):
        normalize_results([row], [{"answers": {row["item_id"]: answer}}])


def test_invalid_choice_and_error_results():
    from citypods.judging.moment_task import BEST

    row = build_items([moment_item(BEST)])[0]
    for answer in (
        {"type": "choice", "choice": "C"},
        {"type": "choice", "choice": "A", "probabilities": {"A": 1}},
        {"type": "choice", "choice": "A", "probabilities": {"A": True, "B": 0}},
    ):
        with pytest.raises(ValueError):
            normalize_results([row], [{"answers": {row["item_id"]: answer}}])
    error = {"item_id": row["item_id"], "status": "too_large"}
    assert normalize_results([row], [error]) == [{"schema_version": 1, **error}]
    with pytest.raises(ValueError):
        normalize_results([row], [{**error, "error": "raw exception"}])
