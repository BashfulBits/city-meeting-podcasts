"""Tests for the unexpected-body remedy command-line workflow."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_script = Path(__file__).parent.parent / "scripts" / "remedy_unexpected_bodies.py"
_spec = importlib.util.spec_from_file_location("remedy_unexpected_bodies", _script)
_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _mod
_spec.loader.exec_module(_mod)


def test_issue_number_accepts_only_ascii_decimal_values():
    assert _mod.parse_args(["--evidence-file", "evidence.json", "--issue", "123"]).issue == "123"
    assert _mod.parse_args(["--evidence-file", "evidence.json"]).max_batches == 24
    with pytest.raises(SystemExit):
        _mod.parse_args(["--evidence-file", "evidence.json", "--issue", "--repo"])
    with pytest.raises(SystemExit):
        _mod.parse_args(["--evidence-file", "evidence.json", "--issue", "١٢٣"])


def test_max_batches_accepts_github_actions_decimal_formatted_number_input():
    """A GitHub Actions `workflow_dispatch` input declared `type: number` renders as a decimal-
    formatted string (e.g. "12.0") even for a plain integer value or default -- a bare `type=int`
    on --max-batches rejected that shape outright and failed this workflow's manual dispatch
    before it did anything."""
    args = _mod.parse_args(["--evidence-file", "evidence.json", "--max-batches", "12.0"])
    assert args.max_batches == 12
    assert isinstance(args.max_batches, int)
    with pytest.raises(SystemExit):
        _mod.parse_args(["--evidence-file", "evidence.json", "--max-batches", "12.5"])


def test_checkout_remedy_branch_reuses_a_remote_digest_branch(tmp_path, monkeypatch):
    commands: list[list[str]] = []
    branch = "fix/12-unexpected-feed-bodies-digest"

    def fake_run(command, *, cwd, check=True):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0 if command[1] == "fetch" else 1, "", "")

    monkeypatch.setattr(_mod, "_run", fake_run)
    _mod._checkout_remedy_branch(branch, tmp_path)

    assert commands == [
        ["gh", "auth", "setup-git"],
        ["git", "fetch", "origin", f"{branch}:{branch}"],
        ["git", "rev-parse", "--verify", branch],
        ["git", "checkout", branch],
    ]


def test_checkout_remedy_branch_creates_a_branch_when_no_remote_exists(tmp_path, monkeypatch):
    commands: list[list[str]] = []
    branch = "fix/12-unexpected-feed-bodies-digest"

    def fake_run(command, *, cwd, check=True):
        commands.append(command)
        return subprocess.CompletedProcess(command, 1, "", "")

    monkeypatch.setattr(_mod, "_run", fake_run)
    _mod._checkout_remedy_branch(branch, tmp_path)

    assert commands[-1] == ["git", "checkout", "-b", branch]


def test_main_handles_classification_failure_gracefully(tmp_path, monkeypatch):
    evidence_file = tmp_path / "evidence.json"
    evidence_file.write_text(
        '{"sources": [{"source_key": "granicus:fake-source", "unexpected_findings": '
        '[{"unexpected_body": "Council", "episodes": []}]}]}',
        encoding="utf-8",
    )
    output_report = tmp_path / "report.md"

    monkeypatch.setattr(_mod, "load_site_config", lambda path: {})
    monkeypatch.setattr(_mod, "make_storage", lambda cfg, url, out: None)
    monkeypatch.setattr(_mod, "load_city_configs", lambda path, reg: [])
    monkeypatch.setattr(_mod, "feed_paths_by_slug", lambda root: {})

    def fake_classify(bundle, storage=None, **kwargs):
        raise ConnectionError("API Gateway returned 404: Not Found")

    monkeypatch.setattr(_mod, "classify_unexpected_bodies", fake_classify)

    code = _mod.main(
        [
            "--evidence-file",
            str(evidence_file),
            "--output",
            str(output_report),
            "--repo-root",
            str(tmp_path),
        ]
    )
    assert code == 1
    assert output_report.exists()
    content = output_report.read_text(encoding="utf-8")
    assert "#### `granicus:fake-source`" in content
    assert "> Classification failed: ConnectionError" in content
    assert "API Gateway returned" not in content


def test_partial_classification_failure_opens_pr_and_only_warns(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from citypods.audit_remedy import BodyProposal, RemedyOutput, RemedyPlan

    bundle = {
        "source_key": "test",
        "city": {"slug": "test-city"},
        "existing_feeds": [{"slug": "council"}],
        "unexpected_findings": [{"unexpected_body": "Special", "episodes": []}],
    }
    evidence = tmp_path / "evidence.json"
    evidence.write_text(json.dumps({"sources": [bundle, bundle]}))
    monkeypatch.setattr(_mod, "load_site_config", lambda path: {})
    monkeypatch.setattr(_mod, "make_storage", lambda *args: None)
    monkeypatch.setattr(_mod, "load_city_configs", lambda *args: [SimpleNamespace(slug="council")])
    monkeypatch.setattr(_mod, "feed_paths_by_slug", lambda *args: {})
    calls = []
    proposal = BodyProposal(
        source_key="test",
        unexpected_body="Special",
        action="union",
        target_feeds=["council"],
        rationale="Council special session",
    )

    def classify(*args, **kwargs):
        calls.append("classify")
        if len(calls) == 1:
            raise TimeoutError()
        return RemedyOutput(proposals=[proposal], model="test-model")

    monkeypatch.setattr(_mod, "classify_unexpected_bodies", classify)
    monkeypatch.setattr(_mod, "validate_proposals", lambda *args: RemedyPlan(accepted=[proposal]))
    monkeypatch.setattr(_mod.SourceContext, "from_city", lambda *args: None)
    monkeypatch.setattr(_mod, "apply_remedy_plan", lambda *args, **kwargs: [tmp_path / "feed.yml"])
    monkeypatch.setattr(_mod, "verify_remedy_mutations", lambda **kwargs: (True, "passed"))
    monkeypatch.setattr(_mod, "_open_pull_request", lambda *args: "https://example.test/pr/1")
    comments = []
    monkeypatch.setattr(
        _mod, "_post_final_comment", lambda *args, **kwargs: comments.append(kwargs)
    )
    assert (
        _mod.main(
            [
                "--evidence-file",
                str(evidence),
                "--repo-root",
                str(tmp_path),
                "--output",
                str(tmp_path / "report.md"),
                "--issue",
                "1231",
                "--apply",
            ]
        )
        == 0
    )
    assert comments[0]["pr_url"] == "https://example.test/pr/1"
    assert comments[0]["failed_total"] == 1
    assert "Verification: passed" in comments[0]["report_md"]


def test_empty_evidence_posts_a_terminal_report(tmp_path, monkeypatch):
    evidence = tmp_path / "empty.json"
    evidence.write_text('{"sources": []}')
    comments = []
    monkeypatch.setattr(
        _mod, "_post_final_comment", lambda *args, **kwargs: comments.append(kwargs)
    )
    assert _mod.main(["--evidence-file", str(evidence), "--issue", "1231"]) == 0
    assert "no unexpected labels" in comments[0]["report_md"]


def test_main_apply_reconciles_variant_flags_dormant_feed_and_writes_regressions(
    tmp_path, monkeypatch
):
    import json
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from citypods.audit_remedy import BodyProposal, RemedyOutput, RemedyPlan

    dormant_feed = tmp_path / "config" / "feeds" / "dormant-council.yml"
    dormant_feed.parent.mkdir(parents=True)
    dormant_feed.write_text("lifecycle:\n  status: dormant\n", encoding="utf-8")
    feed_paths = {"dormant-council": dormant_feed}

    recent = datetime.now(UTC).strftime("%Y-%m-%dT12:00:00+00:00")
    bundle = {
        "source_key": "test",
        "city": {"slug": "test-city"},
        "existing_feeds": [{"slug": "dormant-council"}],
        "unexpected_findings": [
            {
                "unexpected_body": "Special Session",
                "episodes": [{"provider_guid": "g1", "published": recent}],
            },
            {
                "unexpected_body": "Special Sessions",
                "episodes": [{"provider_guid": "g2", "published": recent}],
            },
        ],
    }
    evidence = tmp_path / "evidence.json"
    evidence.write_text(json.dumps({"sources": [bundle]}), encoding="utf-8")

    monkeypatch.setattr(_mod, "load_site_config", lambda path: {})
    monkeypatch.setattr(_mod, "make_storage", lambda *args: None)
    monkeypatch.setattr(
        _mod, "load_city_configs", lambda *args: [SimpleNamespace(slug="dormant-council")]
    )
    monkeypatch.setattr(_mod, "feed_paths_by_slug", lambda *args: feed_paths)
    monkeypatch.setattr(_mod.SourceContext, "from_city", lambda *args: None)

    proposal = BodyProposal(
        source_key="test",
        unexpected_body="Special Session",
        action="union",
        target_feeds=["dormant-council"],
        rationale="Council special session",
    )
    monkeypatch.setattr(
        _mod,
        "classify_unexpected_bodies",
        lambda *args, **kwargs: RemedyOutput(
            proposals=[proposal],
            unresolved={"Special Sessions": "plural variant"},
            model="test-model",
        ),
    )
    monkeypatch.setattr(
        _mod, "validate_proposals", lambda remedy, *args: RemedyPlan(accepted=remedy.proposals)
    )

    applied_labels: list[str] = []

    def fake_apply(plan, **kwargs):
        applied_labels.extend(p.unexpected_body for p in plan.accepted)
        return [dormant_feed]

    monkeypatch.setattr(_mod, "apply_remedy_plan", fake_apply)
    monkeypatch.setattr(_mod, "unmatched_after_apply", lambda *args: {"test": []})
    monkeypatch.setattr(_mod, "verify_remedy_mutations", lambda **kwargs: (True, "passed"))
    monkeypatch.setattr(_mod, "_open_pull_request", lambda *args: "https://example.test/pr/2")
    comments = []
    monkeypatch.setattr(
        _mod, "_post_final_comment", lambda *args, **kwargs: comments.append(kwargs)
    )

    code = _mod.main(
        [
            "--evidence-file",
            str(evidence),
            "--repo-root",
            str(tmp_path),
            "--output",
            str(tmp_path / "report.md"),
            "--issue",
            "1232",
            "--apply",
        ]
    )
    assert code == 0
    assert applied_labels == ["Special Session", "Special Sessions"]

    regressions = [
        json.loads(line)
        for line in (tmp_path / _mod.ROUTING_REGRESSIONS).read_text(encoding="utf-8").splitlines()
    ]
    assert regressions == [
        {"feed": "dormant-council", "label": "Special Session"},
        {"feed": "dormant-council", "label": "Special Sessions"},
    ]

    summary = (tmp_path / "remedy-summary.md").read_text(encoding="utf-8")
    assert "2 rule(s) applied" in summary
    assert "### Reviewer checklist" in summary
    assert "`dormant-council` is `dormant`" in summary

    assert comments[0]["pr_url"] == "https://example.test/pr/2"
    assert comments[0]["verification_failed"] is False
    report = comments[0]["report_md"]
    assert "Reconciled spelling variants" in report
    assert "Lifecycle impact:" in report
    assert "Post-apply audit check: 0 label(s) still unmatched" in report
    assert "Verification: passed" in report


def test_main_reverts_when_applied_label_remains_unmatched(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from citypods.audit_remedy import BodyProposal, RemedyOutput, RemedyPlan

    feed_file = tmp_path / "config" / "feeds" / "council.yml"
    feed_file.parent.mkdir(parents=True)
    feed_file.write_text("lifecycle:\n  status: active\n", encoding="utf-8")

    bundle = {
        "source_key": "test",
        "city": {"slug": "test-city"},
        "existing_feeds": [{"slug": "council"}],
        "unexpected_findings": [
            {"unexpected_body": "Special", "episodes": [{"provider_guid": "g1"}]}
        ],
    }
    evidence = tmp_path / "evidence.json"
    evidence.write_text(json.dumps({"sources": [bundle]}), encoding="utf-8")

    monkeypatch.setattr(_mod, "load_site_config", lambda path: {})
    monkeypatch.setattr(_mod, "make_storage", lambda *args: None)
    monkeypatch.setattr(_mod, "load_city_configs", lambda *args: [SimpleNamespace(slug="council")])
    monkeypatch.setattr(_mod, "feed_paths_by_slug", lambda *args: {"council": feed_file})
    monkeypatch.setattr(_mod.SourceContext, "from_city", lambda *args: None)

    proposal = BodyProposal(
        source_key="test",
        unexpected_body="Special",
        action="union",
        target_feeds=["council"],
        rationale="Council special session",
    )
    monkeypatch.setattr(
        _mod,
        "classify_unexpected_bodies",
        lambda *args, **kwargs: RemedyOutput(proposals=[proposal], model="test-model"),
    )
    monkeypatch.setattr(_mod, "validate_proposals", lambda *args: RemedyPlan(accepted=[proposal]))
    monkeypatch.setattr(_mod, "apply_remedy_plan", lambda *args, **kwargs: [feed_file])
    monkeypatch.setattr(_mod, "unmatched_after_apply", lambda *args: {"test": ["Special"]})

    reverted: list[object] = []
    monkeypatch.setattr(_mod, "_revert_edits", lambda root: reverted.append(root))
    comments = []
    monkeypatch.setattr(
        _mod, "_post_final_comment", lambda *args, **kwargs: comments.append(kwargs)
    )

    code = _mod.main(
        [
            "--evidence-file",
            str(evidence),
            "--repo-root",
            str(tmp_path),
            "--output",
            str(tmp_path / "report.md"),
            "--issue",
            "1233",
            "--apply",
        ]
    )
    assert code == 1
    assert reverted == [tmp_path]
    assert comments[0]["pr_url"] is None
    assert comments[0]["verification_failed"] is True
    assert "Accepted labels still unmatched after applying" in comments[0]["report_md"]


def test_main_skips_findings_with_blocking_recorded_disposition(tmp_path, monkeypatch):
    import json

    import yaml

    from citypods.audit_remedy import RemedyOutput

    bundle = {
        "source_key": "test-source",
        "city": {"slug": "test-city"},
        "existing_feeds": [],
        "unexpected_findings": [
            {"unexpected_body": "Excluded Label", "episodes": []},
            {"unexpected_body": "Open Label", "episodes": []},
        ],
    }
    evidence = tmp_path / "evidence.json"
    evidence.write_text(json.dumps({"sources": [bundle]}), encoding="utf-8")
    config = tmp_path / "config" / "remedy_dispositions.yml"
    config.parent.mkdir(parents=True)
    config.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "dispositions": [
                    {
                        "source_key": "test-source",
                        "body": "Excluded Label",
                        "disposition": "excluded",
                        "decided_at": "2026-12-21",
                        "rationale": "Not a meeting",
                        "approval_ref": "https://example.test/pr/3",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(_mod, "load_site_config", lambda path: {})
    monkeypatch.setattr(_mod, "make_storage", lambda *args: None)
    monkeypatch.setattr(_mod, "load_city_configs", lambda *args: [])
    monkeypatch.setattr(_mod, "feed_paths_by_slug", lambda *args: {})
    classified: list[str] = []

    def fake_classify(source, **kwargs):
        classified.extend(f["unexpected_body"] for f in source["unexpected_findings"])
        return RemedyOutput(proposals=[], model="test-model")

    monkeypatch.setattr(_mod, "classify_unexpected_bodies", fake_classify)
    output = tmp_path / "report.md"
    code = _mod.main(
        [
            "--evidence-file",
            str(evidence),
            "--repo-root",
            str(tmp_path),
            "--output",
            str(output),
        ]
    )
    assert code == 0
    assert classified == ["Open Label"]
    report = output.read_text(encoding="utf-8")
    assert "1 skipped by prior disposition" in report
    assert "recorded maintainer dispositions (no proposal)" in report
    assert "Excluded Label: excluded (2026-12-21)" in report


def test_main_does_not_reconcile_spelling_variant_with_blocking_disposition(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    import yaml

    from citypods.audit_remedy import BodyProposal, RemedyOutput, RemedyPlan

    feed_file = tmp_path / "config" / "feeds" / "council.yml"
    feed_file.parent.mkdir(parents=True)
    feed_file.write_text("lifecycle:\n  status: active\n", encoding="utf-8")
    bundle = {
        "source_key": "test-source",
        "city": {"slug": "test-city"},
        "existing_feeds": [{"slug": "council"}],
        "unexpected_findings": [
            {
                "unexpected_body": "Joint Education Task Force",
                "episodes": [{"provider_guid": "g1"}],
            },
            {
                "unexpected_body": "Joint Education Taskforce",
                "episodes": [{"provider_guid": "g2"}],
            },
        ],
    }
    evidence = tmp_path / "evidence.json"
    evidence.write_text(json.dumps({"sources": [bundle]}), encoding="utf-8")
    config = tmp_path / "config" / "remedy_dispositions.yml"
    config.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "dispositions": [
                    {
                        "source_key": "test-source",
                        "body": "Joint Education Taskforce",
                        "disposition": "not_pursued",
                        "decided_at": "2026-10-07",
                        "rationale": "Prior decision",
                        "approval_ref": "review/evidence/old.csv",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(_mod, "load_site_config", lambda path: {})
    monkeypatch.setattr(_mod, "make_storage", lambda *args: None)
    monkeypatch.setattr(_mod, "load_city_configs", lambda *args: [SimpleNamespace(slug="council")])
    monkeypatch.setattr(_mod, "feed_paths_by_slug", lambda *args: {"council": feed_file})
    monkeypatch.setattr(_mod.SourceContext, "from_city", lambda *args: None)

    proposal = BodyProposal(
        source_key="test-source",
        unexpected_body="Joint Education Task Force",
        action="union",
        target_feeds=["council"],
        rationale="Council task force",
    )
    monkeypatch.setattr(
        _mod,
        "classify_unexpected_bodies",
        lambda *args, **kwargs: RemedyOutput(
            proposals=[proposal],
            unresolved={"Joint Education Taskforce": "spelling variant"},
            model="test-model",
        ),
    )
    monkeypatch.setattr(
        _mod, "validate_proposals", lambda remedy, *args: RemedyPlan(accepted=remedy.proposals)
    )
    applied_labels: list[str] = []

    def fake_apply(plan, **kwargs):
        applied_labels.extend(p.unexpected_body for p in plan.accepted)
        return [feed_file]

    monkeypatch.setattr(_mod, "apply_remedy_plan", fake_apply)
    monkeypatch.setattr(_mod, "unmatched_after_apply", lambda *args: {"test-source": []})
    monkeypatch.setattr(_mod, "verify_remedy_mutations", lambda **kwargs: (True, "passed"))
    monkeypatch.setattr(_mod, "_open_pull_request", lambda *args: "https://example.test/pr/4")
    comments = []
    monkeypatch.setattr(
        _mod, "_post_final_comment", lambda *args, **kwargs: comments.append(kwargs)
    )
    output = tmp_path / "report.md"
    code = _mod.main(
        [
            "--evidence-file",
            str(evidence),
            "--repo-root",
            str(tmp_path),
            "--output",
            str(output),
            "--issue",
            "1234",
            "--apply",
        ]
    )
    assert code == 0
    assert applied_labels == ["Joint Education Task Force"]
    report = comments[0]["report_md"]
    assert "Recorded maintainer dispositions for spelling variants (no proposal)" in report
    assert "Joint Education Taskforce: not_pursued (2026-10-07)" in report


def test_classification_batches_wait_concurrently_and_report_in_order(tmp_path, monkeypatch):
    import json
    import threading

    from citypods.audit_remedy import RemedyOutput

    findings = [{"unexpected_body": f"Body {n:02d}", "episodes": []} for n in range(24)]
    evidence = tmp_path / "evidence.json"
    evidence.write_text(
        json.dumps({"sources": [{"source_key": "s", "unexpected_findings": findings}]})
    )
    monkeypatch.setattr(_mod, "load_site_config", lambda path: {})
    monkeypatch.setattr(_mod, "make_storage", lambda *args: None)
    monkeypatch.setattr(_mod, "load_city_configs", lambda *args: [])
    monkeypatch.setattr(_mod, "feed_paths_by_slug", lambda *args: {})
    barrier = threading.Barrier(2, timeout=5)

    def classify(bundle, **kwargs):
        barrier.wait()  # only passes if both batches are in flight at once
        first = bundle["unexpected_findings"][0]["unexpected_body"]
        return RemedyOutput(proposals=[], unresolved={first: "why"}, model="m")

    monkeypatch.setattr(_mod, "classify_unexpected_bodies", classify)
    report = tmp_path / "report.md"
    code = _mod.main(
        ["--evidence-file", str(evidence), "--repo-root", str(tmp_path), "--output", str(report)]
    )
    assert code == 0
    text = report.read_text()
    assert text.index("Body 00") < text.index("Body 12")
