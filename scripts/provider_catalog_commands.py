#!/usr/bin/env python3
"""Authorized /apply on the rolling catalog issue; prepares a reviewed additions/ignore PR."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The row cap that lane reservations are split from (review/58 section 12.11).
TUNING_PATH = ROOT / "config" / "dispatch_tuning.yml"
RECONCILE_WORKFLOW_PATH = ".github/workflows/provider-catalog-reconcile.yml"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from citypods.compute.llm_dispatch_pause import DispatchPauseError  # noqa: E402
from citypods.compute.llm_lanes import parse_site_lanes  # noqa: E402
from citypods.github_permissions import (  # noqa: E402
    RepositoryPermissionError,
    require_repository_write,
)
from citypods.provider_catalog.apply import (  # noqa: E402
    BRANCH,
    COMPILED_PATHS,
    PR_MARKER,
    SOURCE_PATHS,
    ApplyConfig,
    paid_fulfilled,
    parse_decisions,
    plan_apply,
    proposal_body,
)
from citypods.provider_catalog.config_edit import apply_config_edits, load_config  # noqa: E402
from citypods.provider_catalog.decisions import load_decisions  # noqa: E402
from citypods.provider_catalog.evidence import (  # noqa: E402
    digest,
    discover_discovery_references,
    discover_rate_references,
    discovery_retry_receipt,
    verified_discovery_history,
    verified_rate_history,
)
from citypods.provider_catalog.issue import decode_state, find_issue, is_catalog_issue  # noqa: E402
from citypods.provider_catalog.limits import (  # noqa: E402
    PRODUCER_REVIEW_LABELS,
    configured_limit_changes,
    merge_context_changes,
    producer_review_body,
    producer_review_title,
    rate_edit_plan,
    reduced_caps,
    remeasure_notes,
    remeasure_review,
    scope_recent_runs,
)
from citypods.provider_catalog.quality import QualityIndex, fetch_quality_index  # noqa: E402
from citypods.provider_catalog.reconcile import (  # noqa: E402
    RETIREMENT_VERDICTS,
    NoDispatchControl,
    Report,
    _merge_into_last_full,
    reconcile,
)
from citypods.provider_catalog.siblings import sibling_keys  # noqa: E402
from scripts.reconcile_provider_routes import _control  # noqa: E402

# A command ends in one of three ways, and the Actions run must tell them apart. Before this,
# every non-published outcome exited 1, so a designed deferral ("main moved, retry /apply", a
# provider pause, a gate that is not met yet) went red exactly like a crash: three consecutive
# deferred `/apply` runs on 2026-12-05 read as breakage. 78 is sysexits' EX_CONFIG, reused here as
# "nothing changed, nothing is broken".
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_DEFERRED = 78


class Deferral(ValueError):
    """A designed, retryable outcome: the command ran correctly and published nothing."""


# Every command is bounded: a hung subprocess (a stalled download, a test that never returns) held
# the whole /apply job until its 120-minute timeout, with nothing logged, because output is captured
# (2026-11-23). A timeout fails the command like any other error and is reported on the issue.
COMMAND_TIMEOUT_SECONDS = 300
TEST_TIMEOUT_SECONDS = 1200


def _step_label(cmd):
    """A fixed, secret-free name for a command (program/script names only, never arguments)."""
    cmd = [str(part) for part in (cmd if isinstance(cmd, list | tuple) else [cmd])]
    if len(cmd) > 1 and cmd[0] == sys.executable and cmd[1] == "-m":
        return "tests (" + " ".join(cmd[2:4]) + ")"
    if len(cmd) > 1 and cmd[0] == sys.executable:
        return f"validation script {Path(cmd[1]).name}"
    if cmd and cmd[0] == "git":
        return "git " + (cmd[1] if len(cmd) > 1 else "")
    if cmd and cmd[0] == "gh":
        return "gh " + " ".join(cmd[1:3])
    return Path(cmd[0]).name if cmd else "a command"


def _progress(message):
    print(f"[apply] {message}", file=sys.stderr, flush=True)


def _log_test_failure(exc, limit=150):
    """Put the tail of a failed pytest run in the workflow log, never in the public comment.

    The comment names only the failing node IDs (see describe_failed_command), which left a
    deterministic CI-only failure undiagnosable. The workflow log masks registered secrets, so the
    assertion text is safe there.
    """
    parts = []
    for stream in (exc.stdout, exc.stderr):
        if isinstance(stream, bytes):
            stream = stream.decode("utf-8", "replace")
        if isinstance(stream, str) and stream.strip():
            parts.append(stream.strip())
    tail = "\n".join("\n".join(parts).splitlines()[-limit:])
    _progress(f"tests failed; last {limit} lines of output follow\n{tail}")


def run(args):
    label = _step_label(args)
    timeout = TEST_TIMEOUT_SECONDS if label.startswith("tests") else COMMAND_TIMEOUT_SECONDS
    started = time.monotonic()
    _progress(f"start {label}")
    try:
        out = subprocess.run(
            args, cwd=ROOT, check=True, capture_output=True, text=True, timeout=timeout
        ).stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        if label.startswith("tests"):
            _log_test_failure(exc)
        raise
    _progress(f"done {label} in {time.monotonic() - started:.0f}s")
    return out


_FAILED_TEST = re.compile(
    r"^FAILED (tests/[A-Za-z0-9_./-]+(?:::[A-Za-z0-9_\[\].:-]{1,120})?)", re.M
)


def describe_failed_command(exc):
    """Name the failing step for the public comment without echoing any command output.

    Output can carry provider secrets, so only fixed program/script names, the exit code and
    pytest node IDs (matched against a strict pattern) are repeated.
    """
    cmd = [str(part) for part in (exc.cmd if isinstance(exc.cmd, list | tuple) else [exc.cmd])]
    step = _step_label(cmd)
    if isinstance(exc, subprocess.TimeoutExpired):
        detail = f"{step} did not finish within {exc.timeout:.0f}s and was stopped"
        failed = []
    else:
        detail = f"{step} failed with exit code {exc.returncode}"
        failed = list(
            dict.fromkeys(_FAILED_TEST.findall(exc.stdout if isinstance(exc.stdout, str) else ""))
        )
    if failed:
        detail += "; failing tests: " + ", ".join(f"`{item}`" for item in failed[:5])
        if len(failed) > 5:
            detail += f" (+{len(failed) - 5} more)"
    if cmd and cmd[0] in {"git", "gh"}:
        return (
            detail + ". Publication failed and main is unchanged. A pull request for another "
            "proposal kind may already exist. See the workflow run log, then comment `/apply` "
            "again."
        )
    return (
        detail + ". No pull request was opened and main is unchanged. The proposed change did not "
        "pass the repository checks; see the workflow run log, fix the cause, then comment "
        "`/apply` again."
    )


def process_event(event, permission):
    issue = event.get("issue") or {}
    number = issue.get("number")
    result = {"accepted": False, "issue_number": number, "comment": "Rejected /apply command."}
    try:
        require_repository_write(permission)
    except RepositoryPermissionError as exc:
        return {**result, "comment": str(exc)}
    if (
        event.get("action") != "created"
        or (event.get("comment") or {}).get("body") != "/apply"
        or issue.get("pull_request") is not None
        or isinstance(number, bool)
        or not isinstance(number, int)
        or number <= 0
        or not is_catalog_issue(issue.get("body") or "")
    ):
        return result
    return {**result, "accepted": True, "comment": "Checking current catalog selections."}


def reconcile_providers(decisions, selected, paid):
    """Providers to load: every selected key's, including unticked siblings, and paid routes'."""
    return {key.partition("/")[0] for key in selected} | {
        d.provider for d in decisions if d.route_id in paid
    }


def prepare(body, base_commit, proposal_kind=None):
    state = decode_state(body)
    snapshot = Report()
    _merge_into_last_full(snapshot, state.get("last_full") or {}, set())
    from citypods.provider_catalog.apply import parse_context_choice

    # Context selections are exact syntax, but editable issue state cannot authorize a cap.
    context_selected = tuple(
        parse_context_choice(choice)
        for choice in re.findall(
            r"(?mi)^- \[x\] (.*? (?:\(context [a-f0-9]{64}\)"
            r"|<!-- context [a-f0-9]{64} -->))\s*$",
            body,
        )
    )
    snapshot.context_changes = list(context_selected)
    decisions = tuple(
        d for d in parse_decisions(body, snapshot) if d.action not in {"test_again", "aa_match"}
    )
    context_selections = tuple(d.model for d in decisions if d.action == "context")
    if proposal_kind == "context" or (
        proposal_kind is None
        and context_selections
        and all(d.action == "context" for d in decisions)
    ):
        return prepare_context(base_commit, selected=context_selections)
    rate_selections = tuple(d.model for d in decisions if d.action == "increase_rate")
    if proposal_kind == "limits" or (
        proposal_kind is None and all(d.action == "increase_rate" for d in decisions)
    ):
        return prepare_limits(base_commit, selected=rate_selections)
    decisions = tuple(d for d in decisions if d.action not in {"increase_rate", "context"})
    texts = {p: (ROOT / p).read_text() for p in SOURCE_PATHS}
    limits = load_config(texts[SOURCE_PATHS[0]])
    lanes = parse_site_lanes(load_config(texts[SOURCE_PATHS[1]]), tuning_path=TUNING_PATH)
    config = ApplyConfig(limits, lanes, texts, base_commit, datetime.now(UTC).date())
    selected = {d.key for d in decisions if d.action == "add"}
    # Ignores spend no provider quota. Already-configured selections require no new-route proof.
    configured = {f"{r['provider']}/{r['upstream_model']}" for r in limits.get("routes") or []}
    selected -= configured
    # A sibling account's measurements count for a ticked route, so load its evidence too.
    selected = sibling_keys(snapshot.candidates, limits, selected)
    paid = {
        d.route_id
        for d in decisions
        if (d.action == "keep_paid" and not paid_fulfilled(d, config))
        or (d.action == "remove" and d.route_id in {r["route_id"] for r in limits["routes"]})
        or d.action == "set_method"
    }
    report = Report()
    if selected or paid:
        # Additions re-check an unconfigured route that production never calls, so they need no
        # drained provider pause: waiting up to 13 minutes per provider for in-flight jobs made a
        # 13-route `/apply` take 40 minutes and stalled production meanwhile (2026-11-20). Paid,
        # removal and method decisions judge a configured route, so they still drain first.
        control = _control(False) if paid else NoDispatchControl()
        if paid and isinstance(control, NoDispatchControl):
            raise Deferral("route changes require a configured exclusive dispatch pause")
        discovery_history = ()
        discovery_history_gaps = ()
        discovery_history_calls = {}
        discovery_successful_input_evidence = set()
        if selected:
            now = datetime.now(UTC)
            repository = os.environ.get("GITHUB_REPOSITORY")
            if not repository:
                raise Deferral("route additions require authenticated discovery provenance")
            _progress("downloading evidence history")
            references = discover_discovery_references(repository=repository, now=now)
            discovery_history, accepted, discovery_history_gaps = verified_discovery_history(
                references,
                repository=repository,
                now=now,
            )
            for accepted_run in accepted:
                for identity, calls in accepted_run.get("call_counts", {}).items():
                    discovery_history_calls[identity] = (
                        discovery_history_calls.get(identity, 0) + calls
                    )
                discovery_successful_input_evidence.update(
                    accepted_run.get("successful_input_evidence", [])
                )
        session = requests.Session()
        report = reconcile(
            limits,
            lanes,
            load_decisions(),
            fetch_quality_index(session),
            {},
            session=session,
            control=control,
            today=config.today,
            providers=reconcile_providers(decisions, selected, paid),
            candidate_keys=selected,
            route_ids=paid,
            discovery_history=discovery_history,
            discovery_history_calls=discovery_history_calls,
            discovery_successful_input_evidence=discovery_successful_input_evidence,
        )
        report.observations.extend(discovery_history_gaps)
    plan = plan_apply(report, decisions, config)
    output = apply_config_edits(texts, plan)
    for path in SOURCE_PATHS:
        (ROOT / path).write_text(output[path])
    return plan


def prepare_limits(base_commit, *, selected=(), automatic=False):
    """Rebuild rate changes entirely from main and authenticated scheduled artifacts."""
    texts = {p: (ROOT / p).read_text() for p in SOURCE_PATHS}
    limits = load_config(texts[SOURCE_PATHS[0]])
    now = datetime.now(UTC)
    config = ApplyConfig(
        limits,
        parse_site_lanes(load_config(texts[SOURCE_PATHS[1]]), tuning_path=TUNING_PATH),
        texts,
        base_commit,
        now.date(),
    )
    _progress("downloading evidence history")
    references = discover_rate_references(repository=os.environ["GITHUB_REPOSITORY"], now=now)
    observations, accepted, deferred = verified_rate_history(
        references,
        limits,
        repository=os.environ["GITHUB_REPOSITORY"],
        now=now,
    )
    if deferred:
        raise Deferral("rate history unavailable; no scalar changes prepared")
    recent = scope_recent_runs(accepted, limits)
    changes, deferred = configured_limit_changes(observations, limits, now=now, recent_runs=recent)
    plan = rate_edit_plan(
        changes, config, selected=selected, automatic=automatic, deferred=deferred
    )
    output = apply_config_edits(texts, plan)
    for path in SOURCE_PATHS:
        (ROOT / path).write_text(output[path])
    return plan


def prepare_context(base_commit, *, selected=()):
    """No provider calls: rebuild exact cap choices from fresh main and authenticated history."""
    from citypods.provider_catalog.evidence import (
        discover_context_references,
        verified_context_history,
    )
    from citypods.provider_catalog.limits import context_cap_changes, context_edit_plan

    texts = {p: (ROOT / p).read_text() for p in SOURCE_PATHS}
    limits = load_config(texts[SOURCE_PATHS[0]])
    now = datetime.now(UTC)
    repository = os.environ["GITHUB_REPOSITORY"]
    _progress("downloading evidence history")
    references = discover_context_references(repository=repository, now=now)
    history, _accepted, deferred = verified_context_history(
        references, limits, repository=repository, now=now
    )
    if deferred:
        raise Deferral("context history unavailable; no cap changes prepared")
    # Review/54 §8.14 re-measure offers come from authenticated discovery history. If that history
    # is incomplete, only those offers are withheld (a ticked one is then reported unavailable).
    discovery_history, _runs, discovery_gaps = verified_discovery_history(
        discover_discovery_references(repository=repository, now=now),
        repository=repository,
        now=now,
    )
    review = None if discovery_gaps else remeasure_review(discovery_history, limits, now=now)
    config = ApplyConfig(
        limits,
        parse_site_lanes(load_config(texts[SOURCE_PATHS[1]]), tuning_path=TUNING_PATH),
        texts,
        base_commit,
        now.date(),
    )
    changes = merge_context_changes(
        context_cap_changes(history, limits, now=now), review.changes if review else ()
    )
    plan = context_edit_plan(
        changes,
        config,
        selected=selected,
        history=history,
        now=now,
        details=review.details if review else {},
    )
    if review is not None:
        notes = remeasure_notes(plan.context_changes, review.details)
        plan = replace(plan, applied=(*plan.applied, *notes))
    plan = replace(
        plan,
        reduced_caps=reduced_caps(
            plan.context_changes, review.details if review else {}, limits.get("routes") or ()
        ),
    )
    output = apply_config_edits(texts, plan)
    for path in SOURCE_PATHS:
        (ROOT / path).write_text(output[path])
    return plan


def prepare_retirements(base_commit):
    """Rebuild retirement proposals from fresh catalogs and account-level confirmations."""
    from citypods.provider_catalog.reconcile import confirm_retirement_candidates
    from citypods.provider_catalog.retire import RETIREMENTS_ENABLED, plan_retirements

    if not RETIREMENTS_ENABLED:
        raise ValueError("removal publication awaits reviewed recovery-canary activation")
    texts = {p: (ROOT / p).read_text() for p in SOURCE_PATHS}
    limits = load_config(texts[SOURCE_PATHS[0]])
    # Rebuilds must use this main snapshot, rather than the process-level lane cache.
    lanes = parse_site_lanes(load_config(texts[SOURCE_PATHS[1]]), tuning_path=TUNING_PATH)
    config = ApplyConfig(limits, lanes, texts, base_commit, datetime.now(UTC).date())
    control = _control(False)
    if isinstance(control, NoDispatchControl):
        raise Deferral("removals require a configured exclusive dispatch pause")
    route_ids = {r["route_id"] for r in limits.get("routes") or []}
    # Re-probe only the routes the rolling issue already reports as retired or not served; a
    # daily run then confirms and proposes a removal in minutes instead of re-checking the catalog.
    issue = find_issue()
    flagged = None
    if issue and is_catalog_issue(issue.get("body") or ""):
        flagged = (decode_state(issue["body"]).get("last_full") or {}).get("anomalies")
    elif os.environ.get("GITHUB_REPOSITORY"):
        from citypods.provider_catalog.evidence import _gh_download, _gh_json
        from citypods.provider_catalog.state_store import restore_latest_state

        latest, _ = restore_latest_state(
            repository=os.environ["GITHUB_REPOSITORY"],
            now=datetime.now(UTC),
            api=_gh_json,
            download=_gh_download,
        )
        if latest:
            flagged = (latest.get("last_full") or {}).get("anomalies")
    if isinstance(flagged, list):
        route_ids &= {
            str(a.get("route_id")) for a in flagged if a.get("verdict") in RETIREMENT_VERDICTS
        }
    if not route_ids:
        plan = plan_retirements(Report(), config)
        output = apply_config_edits(texts, plan)
        for path in SOURCE_PATHS:
            (ROOT / path).write_text(output[path])
        return plan
    session = requests.Session()
    try:
        report = reconcile(
            limits,
            lanes,
            load_decisions(),
            QualityIndex(),
            {},
            session=session,
            control=control,
            today=config.today,
            candidate_keys=set(),
            route_ids=route_ids,
        )
        confirm_retirement_candidates(
            report,
            limits,
            session=session,
            control=control,
            today=config.today,
        )
    finally:
        session.close()
    plan = plan_retirements(report, config)
    output = apply_config_edits(texts, plan)
    for path in SOURCE_PATHS:
        (ROOT / path).write_text(output[path])
    return plan


def validate(run_fn=run):
    run_fn([sys.executable, "scripts/compile_llm_limits.py"])
    run_fn([sys.executable, "scripts/compile_llm_lanes.py"])
    run_fn(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "tests/test_llm_lanes.py",
            "tests/test_compile_llm_limits.py",
            "tests/test_provider_catalog_contract.py",
            "tests/test_provider_catalog_reconcile.py",
            "tests/test_provider_catalog_apply.py",
            "tests/test_provider_catalog_config_edit.py",
            "tests/test_provider_catalog_evidence.py",
            "tests/test_provider_catalog_retire.py",
            "tests/test_provider_catalog_limits.py",
            "tests/test_provider_catalog_context.py",
            # Route-limit consumers: probe and calibration edits move their configured bounds.
            "tests/test_chapter_locator.py",
            "tests/test_compute_llm_policy.py",
            "tests/test_compute_llm_scheduler.py",
            "tests/test_tags.py",
        ]
    )


def file_producer_reviews(plan, *, run_fn=run):
    """One producer-review issue per reduced cap (review/54 §8.14.D), linked from the PR body.

    Filed before publication so the PR names it; an open issue with the same title is reused, so a
    rebuilt or repeated `/apply` neither duplicates it nor changes the proposed body. A failure
    is written into the PR body instead of blocking the proposal.
    """
    lines = []
    for change in plan.reduced_caps:
        title = producer_review_title(change)
        try:
            found = json.loads(
                run_fn(
                    [
                        "gh",
                        "issue",
                        "list",
                        "--state",
                        "open",
                        "--search",
                        f'"{title}" in:title',
                        "--json",
                        "title,url",
                    ]
                )
            )
            url = next((row["url"] for row in found if row.get("title") == title), None)
            if url is None:
                command = ["gh", "issue", "create", "--title", title]
                command += ["--body", producer_review_body(change)]
                for label in PRODUCER_REVIEW_LABELS:
                    command += ["--label", label]
                url = run_fn(command).strip()
            lines.append(f"Producer review for `{change[0]}` {change[1]}: {url}")
        except (
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            OSError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            lines.append(
                f"Producer review issue for `{change[0]}` {change[1]} could not be filed "
                f"({type(exc).__name__}); file it by hand: {title}"
            )
    return replace(plan, applied=(*plan.applied, *lines)) if lines else plan


def publish(plan, *, run_fn=run):
    """Bounded managed-branch publication. Return None on changed main for a full rebuild."""
    branch, marker = BRANCH, PR_MARKER
    title = "Provider catalog: selected additions, ignores and paid decisions"
    if plan.proposal_kind == "removals":
        from citypods.provider_catalog.retire import BRANCH as removal_branch
        from citypods.provider_catalog.retire import PR_MARKER as removal_marker
        from citypods.provider_catalog.retire import RETIREMENTS_ENABLED

        if not RETIREMENTS_ENABLED:
            raise Deferral("removal publication awaits reviewed recovery-canary activation")
        branch, marker = removal_branch, removal_marker
        title = "Provider catalog: proven retirements and lane repair"
    elif plan.proposal_kind == "limits":
        branch, marker = (
            "automation/provider-catalog-limits",
            "<!-- citypods:provider-catalog-limits -->",
        )
        title = "Provider catalog: verified rate maintenance"
    elif plan.proposal_kind == "context":
        branch, marker = (
            "automation/provider-catalog-context",
            "<!-- citypods:provider-catalog-context -->",
        )
        title = "Provider catalog: reviewed context cap calibration"
    elif plan.proposal_kind != "additions":
        raise ValueError("unsupported proposal kind")
    run_fn(["git", "fetch", "origin", "main"])
    if run_fn(["git", "rev-parse", "origin/main"]) != plan.base_commit:
        return None
    prs = json.loads(
        run_fn(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "open",
                "--head",
                branch,
                "--json",
                "number,body,author,baseRefName,isCrossRepository",
            ]
        )
    )
    if len(prs) > 1 or any(
        marker not in p["body"]
        or p["author"]["login"] not in {"github-actions[bot]", "app/github-actions"}
        or p["baseRefName"] != "main"
        or p["isCrossRepository"]
        for p in prs
    ):
        raise Deferral("automation branch has a human-owned/unmanaged PR")
    if plan.proposal_kind == "context" and prs:
        proposed = proposal_body(plan)
        if prs[0]["body"] != proposed:
            return "Waiting: the open context proposal must finish before new choices."
    if plan.proposal_kind == "limits" and prs:
        existing_increase = "Source: explicit `/apply` rate increase" in prs[0]["body"]
        proposed_increase = any(c.action == "offer_increase" for c in plan.rate_changes)
        if existing_increase != proposed_increase:
            return "Waiting: the open opposite-direction rate proposal must finish first."
    remote = run_fn(["git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}"])
    expected = remote.split()[0] if remote else ""
    if expected:
        run_fn(["git", "fetch", "origin", f"refs/heads/{branch}"])
        email = run_fn(["git", "show", "-s", "--format=%ae", "FETCH_HEAD"])
        message = run_fn(["git", "show", "-s", "--format=%B", "FETCH_HEAD"])
        if (
            email != "41898282+github-actions[bot]@users.noreply.github.com"
            or marker not in message
        ):
            raise Deferral("refusing to replace a human-owned automation branch")
    run_fn(["git", "add", "--", *SOURCE_PATHS, *COMPILED_PATHS])
    if not run_fn(["git", "diff", "--cached", "--name-only"]):
        return "Selections already present on main; no PR needed."
    run_fn(["git", "config", "user.name", "github-actions[bot]"])
    run_fn(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
    run_fn(
        [
            "git",
            "commit",
            "-m",
            f"{title}\n\n{marker}"
            + (
                "\nSource: explicit `/apply` rate increase"
                if any(c.action == "offer_increase" for c in plan.rate_changes)
                else ""
            ),
        ]
    )
    # Recheck immediately before pushing, including the long compiler/test period.
    run_fn(["git", "fetch", "origin", "main"])
    if run_fn(["git", "rev-parse", "origin/main"]) != plan.base_commit:
        return None
    run_fn(
        [
            "git",
            "push",
            f"--force-with-lease=refs/heads/{branch}:{expected}",
            "origin",
            f"HEAD:refs/heads/{branch}",
        ]
    )
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "body.md"
        path.write_text(proposal_body(plan))
        if prs:
            run_fn(
                [
                    "gh",
                    "pr",
                    "edit",
                    str(prs[0]["number"]),
                    "--title",
                    title,
                    "--body-file",
                    str(path),
                ]
            )
            if plan.primary_changes:
                run_fn(
                    [
                        "gh",
                        "pr",
                        "edit",
                        str(prs[0]["number"]),
                        "--add-label",
                        "needs:human-verification",
                    ]
                )
            return run_fn(
                ["gh", "pr", "view", str(prs[0]["number"]), "--json", "url", "--jq", ".url"]
            )
        return run_fn(
            [
                "gh",
                "pr",
                "create",
                "--base",
                "main",
                "--head",
                branch,
                "--title",
                title,
                "--body-file",
                str(path),
                *(["--label", "needs:human-verification"] if plan.primary_changes else []),
            ]
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True)
    parser.add_argument("--permission")
    automatic = parser.add_mutually_exclusive_group()
    automatic.add_argument("--automatic-limits", action="store_true")
    automatic.add_argument("--automatic-retirements", action="store_true")
    parser.add_argument("--retry-receipt", type=Path)
    parser.add_argument("--out", required=True)
    # All publication operations are confined to the repository's own trusted Actions runner.
    args = parser.parse_args(argv)
    event = json.loads(Path(args.event).read_text())
    if args.automatic_limits or args.automatic_retirements:
        source = event.get("workflow_run") or {}
        result = {
            "accepted": bool(
                event.get("action") == "completed"
                and source.get("conclusion") == "success"
                and source.get("event") == "schedule"
                and source.get("head_branch") == "main"
                # `name` is the run-name ("... (daily-incremental)"), so match the workflow file.
                and source.get("path") == RECONCILE_WORKFLOW_PATH
                and (source.get("head_repository") or {}).get("full_name")
                == os.environ.get("GITHUB_REPOSITORY", "")
                and (
                    not args.automatic_retirements
                    or source.get("display_title")
                    in {
                        "Provider catalog reconciliation (weekly-full)",
                        "Provider catalog reconciliation (daily-incremental)",
                    }
                )
            ),
            "comment": (
                "Preparing evidence-gated route removals."
                if args.automatic_retirements
                else "Preparing verified automatic rate tightening."
            ),
        }
    else:
        if not args.permission:
            parser.error("/apply requires --permission")
        permission = json.loads(Path(args.permission).read_text())
        result = process_event(event, permission)
    # An event that does not authorize a write is a no-op, not a failure; a later crash is not.
    deferred = not result["accepted"]
    try:
        if result["accepted"] and os.environ.get("GITHUB_ACTIONS") != "true":
            raise ValueError("publication only runs in an ephemeral GitHub Actions checkout")
        if result["accepted"] and args.automatic_limits:
            for _ in range(3):
                run(["git", "fetch", "origin", "main"])
                base = run(["git", "rev-parse", "origin/main"])
                run(["git", "reset", "--hard", base])
                plan = prepare_limits(base, automatic=True)
                if not plan.rate_changes:
                    result["comment"] = "No proven automatic tightening is available."
                    break
                validate()
                url = publish(plan)
                if url is not None:
                    result["comment"] = url
                    if not url.startswith("Waiting:"):
                        result["comment"] += "\n\n" + proposal_body(plan)
                        result["plan"] = asdict(plan)
                    break
            else:
                raise Deferral("main changed repeatedly; defer rate maintenance")
        elif result["accepted"] and args.automatic_retirements:
            for _ in range(3):
                run(["git", "fetch", "origin", "main"])
                base = run(["git", "rev-parse", "origin/main"])
                run(["git", "reset", "--hard", base])
                plan = prepare_retirements(base)
                if not plan.removed_routes:
                    result["comment"] = "No route has fresh evidence qualifying it for removal."
                    break
                validate()
                url = publish(plan)
                if url is not None:
                    result["comment"] = url
                    if not url.startswith("Waiting:"):
                        result["comment"] += "\n\n" + proposal_body(plan)
                        result["plan"] = asdict(plan)
                    break
            else:
                raise Deferral("main changed repeatedly; defer route-removal publication")
        elif result["accepted"]:
            number = result["issue_number"]
            current = json.loads(
                run(["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/issues/{number}"])
            )
            rolling = find_issue()
            if (
                not rolling
                or rolling["number"] != number
                or current.get("pull_request")
                or current.get("state") != "open"
                or not is_catalog_issue(current.get("body") or "")
            ):
                raise Deferral("/apply only runs on the current open rolling catalog issue")
            body = current["body"]
            snapshot = Report()
            _merge_into_last_full(snapshot, decode_state(body).get("last_full") or {}, set())
            from citypods.provider_catalog.apply import parse_context_choice

            snapshot.context_changes = [
                parse_context_choice(choice)
                for choice in re.findall(
                    r"(?mi)^- \[x\] (.*? (?:\(context [a-f0-9]{64}\)"
                    r"|<!-- context [a-f0-9]{64} -->))\s*$",
                    body,
                )
            ]
            decisions = parse_decisions(body, snapshot)
            retries = [d for d in decisions if d.action == "test_again"]
            retry_receipt = None
            if retries:
                # One retest is queued per command (one receipt artifact); the others keep their
                # `add` tick and are queued by the next `/apply`.
                if args.retry_receipt is None:
                    raise ValueError("a retest needs the retry artifact path")
                retry_receipt = prepare_discovery_retry(
                    retries[0],
                    event=event,
                    issue_number=number,
                    now=datetime.now(UTC),
                )
            kinds = []
            matches = [d for d in decisions if d.action == "aa_match"]
            if any(
                d.action not in {"increase_rate", "context", "test_again", "aa_match"}
                for d in decisions
            ):
                kinds.append("additions")
            if any(d.action == "increase_rate" for d in decisions):
                kinds.append("limits")
            if any(d.action == "context" for d in decisions):
                kinds.append("context")
            comments, plans = [], []
            for kind in kinds:
                for _ in range(3):
                    run(["git", "fetch", "origin", "main"])
                    base = run(["git", "rev-parse", "origin/main"])
                    # Each proposal rebuilds from main; policy and rates use separate branches.
                    run(["git", "reset", "--hard", base])
                    plan = prepare(body, base, proposal_kind=kind)
                    validate()
                    if kind == "context":
                        plan = file_producer_reviews(plan)
                    current = json.loads(
                        run(
                            [
                                "gh",
                                "api",
                                f"repos/{os.environ['GITHUB_REPOSITORY']}/issues/{number}",
                            ]
                        )
                    )
                    if current["body"] != body:
                        raise Deferral("issue changed during verification; retry /apply")
                    url = publish(plan)
                    if url is not None:
                        comments.append(url)
                        if not url.startswith("Waiting:"):
                            comments[-1] += "\n\n" + proposal_body(plan)
                            plans.append(asdict(plan))
                        break
                else:
                    raise Deferral("main changed repeatedly; retry /apply")
            if matches:
                comments.append(
                    "AA match accepted for "
                    + ", ".join(f"`{d.key}`" for d in matches)
                    + ". No PR is needed: the next daily run reads the ticked row and scores the "
                    "model from that AA entry. This command makes no provider request."
                )
            if retries and retry_receipt is None:
                comments.append(
                    f"`{retries[0].key}`: no saved test results exist to retry (the run that "
                    "measured it ended before its results were saved). Nothing is lost: the "
                    "daily run measures a candidate with no saved results from scratch, and "
                    "this command makes no provider request."
                )
            if retry_receipt:
                comments.append(
                    f"`{retries[0].key}`: one more limit test is queued for the next eligible UTC "
                    "day; keep its `add` tick and comment `/apply` once the issue shows it ready."
                    + (
                        " Also waiting for a retest (comment `/apply` again to queue the next): "
                        + ", ".join(f"`{d.key}`" for d in retries[1:])
                        if retries[1:]
                        else ""
                    )
                )
                result["retry_receipt_id"] = retry_receipt["payload"]["receipt_id"]
                result["retry_receipt"] = retry_receipt
            result["comment"] = "\n\n".join(comments) or "No current selections require a PR."
            result["plans"] = plans
    except Deferral as exc:
        deferred = True
        result.update(accepted=False, comment=f"/apply deferred: {exc}")
    except DispatchPauseError as exc:
        # A provider pause is a designed, retryable stop, not a broken command.
        deferred = True
        result.update(
            accepted=False, comment=f"/apply deferred: DispatchPauseError: {exc.diagnostic}"
        )
    except (
        ValueError,
        TypeError,
        KeyError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as exc:
        # Never include subprocess stdout/stderr (could contain provider secrets).
        result.update(
            accepted=False,
            comment=f"/apply failed: {type(exc).__name__}: "
            + (
                describe_failed_command(exc)
                if isinstance(exc, subprocess.CalledProcessError | subprocess.TimeoutExpired)
                else str(exc)
            ),
        )
    if result.get("accepted") and result.get("retry_receipt") and args.retry_receipt:
        args.retry_receipt.write_text(json.dumps(result["retry_receipt"], indent=2) + "\n")
    accepted = bool(result["accepted"])
    # The Actions caller only consumes the public comment; do not persist event-derived gates.
    result.pop("accepted", None)
    Path(args.out).write_text(json.dumps(result, indent=2) + "\n")
    if accepted:
        return EXIT_OK
    return EXIT_DEFERRED if deferred else EXIT_FAILED


def prepare_discovery_retry(decision, *, event, issue_number, now):
    """Authorize one retry from authenticated result artifacts, never issue numeric state."""
    from citypods.provider_catalog.discovery import (
        Bracket,
        default_discovery_seed,
        discovery_identity,
    )
    from citypods.provider_catalog.probe import chat_url
    from citypods.provider_catalog.registry import rules_for

    repository = os.environ["GITHUB_REPOSITORY"]
    provider, model = decision.provider, decision.model
    texts = {p: (ROOT / p).read_text() for p in SOURCE_PATHS}
    limits = load_config(texts[SOURCE_PATHS[0]])
    provider_cfg = (limits.get("providers") or {}).get(provider)
    rules = rules_for(provider)
    accounts = (provider_cfg or {}).get("accounts") or []
    if not accounts:
        raise ValueError("candidate provider account unavailable")
    account_id = str(accounts[0].get("id") or "")
    endpoint = chat_url(rules, provider_cfg)
    identity = discovery_identity(provider, account_id, model, endpoint)
    references = discover_discovery_references(repository=repository, now=now)
    observations, _accepted, gaps = verified_discovery_history(
        references, repository=repository, now=now
    )
    if gaps:
        raise Deferral(
            "saved request-cap results could not be verified right now (GitHub artifacts "
            "unavailable); comment `/apply` again later"
        )
    compatible = [
        item
        for item in observations
        if item.request.identity == identity
        and item.request.parser_version == rules.discovery_parser_version
        and item.request.fixture_version == "discovery-v1"
    ]
    if not compatible:
        return None
    unresolved = False
    for axis in rules.discovery_axes:
        bracket = Bracket(axis, default_discovery_seed(axis))
        for item in compatible:
            if item.request.axis == axis:
                bracket.observe(item)
        unresolved |= not bracket.converged
    if not unresolved:
        raise Deferral(
            "every request-cap axis is already fully measured, so there is nothing to retry; "
            "comment `/apply` again once the issue shows it as ready"
        )
    revision = digest([asdict(item) for item in compatible])
    comment = event.get("comment") or {}
    return discovery_retry_receipt(
        repository=repository,
        issue_number=issue_number,
        candidate_key=decision.key,
        result_revision=revision,
        comment_id=comment.get("id"),
        comment_created_at=comment.get("created_at"),
        command_run_id=os.environ["GITHUB_RUN_ID"],
        command_head_sha=os.environ["GITHUB_SHA"],
        now=now,
    )


if __name__ == "__main__":
    raise SystemExit(main())
