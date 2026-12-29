"""Static contract tests for the GitHub Actions workflows.

These catch wiring mistakes that *no* build or unit test can surface, because the runtime fails
open. Case in point: graceful yield (``_newer_run_queued``) polls the Actions API and silently
returns False on any error — so a missing ``actions: read`` permission or an un-passed
``GITHUB_TOKEN`` disables it with zero signal (the build just runs to its wall-clock deadline).
Asserting the workflow wiring here fails the PR's ``test`` job the moment that regresses.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from citypods.compute.llm_policy import ROUTE_REGISTRY

_PINNED_SHA = re.compile(r"@[0-9a-f]{40}(?:\s|$)")

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
REPO_ROOT = WORKFLOWS.parents[1]


@pytest.mark.parametrize("workflow", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name)
def test_workflow_has_no_duplicate_yaml_keys(workflow):
    """GitHub rejects duplicate keys, but safe_load silently overwrites them."""

    def check(node):
        if isinstance(node, yaml.MappingNode):
            seen = set()
            for key, value in node.value:
                assert key.value not in seen, (
                    f"{workflow}:{key.start_mark.line + 1}: duplicate key {key.value!r}"
                )
                seen.add(key.value)
                check(value)
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                check(item)

    check(yaml.compose(workflow.read_text()))


# FFmpeg's runtime libraries are bundled in the checksum-pinned archive; the remaining OCR apt
# packages go through one shared, hardened, pin-enforced script (review/58 R2-B).
_FFMPEG_LIBS_CALL = "bash scripts/ci/install_ffmpeg_libs.sh"
_FFMPEG_LIBS_SCRIPT = REPO_ROOT / "scripts" / "ci" / "install_ffmpeg_libs.sh"
_FFMPEG_PIN_HELPER = ". scripts/ci/ffmpeg_pin.sh"


def _apt_pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    manifest = (REPO_ROOT / "constraints" / "ubuntu-noble-apt.txt").read_text()
    for line in manifest.splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            name, version = line.split("=", 1)
            pins[name] = version
    return pins


def _job(workflow_file: str, job_name: str | None = None) -> tuple[dict, dict]:
    wf = yaml.safe_load((WORKFLOWS / workflow_file).read_text())
    job = wf["jobs"][job_name] if job_name else next(iter(wf["jobs"].values()))
    return wf, job


def _on(wf: dict) -> dict:
    """Return a workflow's ``on`` block.

    PyYAML still treats the unquoted key ``on`` as a YAML 1.1 boolean, while GitHub Actions
    treats it as a string. Handle both so workflow tests can inspect triggers without forcing the
    workflow files to quote ``on`` just for the parser.
    """
    return wf.get("on") or wf.get(True) or {}


def _step_index(job: dict, needle: str) -> int:
    """Index of the first step whose `run` or `uses` contains `needle` (or -1)."""
    for i, s in enumerate(job["steps"]):
        if needle in str(s.get("run", "")) or needle in str(s.get("uses", "")):
            return i
    return -1


@pytest.mark.parametrize(
    ("workflow", "job_name", "step_name"),
    [
        ("audio.yml", "audio", "Audio (shard ${{ matrix.shard }}/4)"),
        ("deploy.yml", "render", "Render feeds"),
        ("tag.yml", "tag", "Produce bounded LLM topic-tag candidates"),
        ("moments.yml", "moments", "Produce bounded R6 moment candidates and judge assessments"),
        ("audit.yml", "audit", "Run audit"),
        ("contracts.yml", "contracts", "Probe endpoints + reconcile issues"),
    ],
)
def test_provider_fetch_workflows_wire_both_worker_fallbacks(workflow, job_name, step_name):
    """Every workflow that can fetch Granicus/Swagit uses the same recovery configuration."""
    _wf, job = _job(workflow, job_name)
    step = next(item for item in job["steps"] if item.get("name") == step_name)
    env = step.get("env") or {}
    for provider in ("GRANICUS", "SWAGIT"):
        for suffix in ("PROXY_BASE_URL", "PROXY_TOKEN"):
            secret = f"{provider}_{suffix}"
            assert env.get(secret) == f"${{{{ secrets.{secret} }}}}"


def test_stale_commands_are_authorized_review_prs_from_fresh_main():
    wf, job = _job("commands.yml", "stale-lifecycle-pr")
    assert "issue_comment" in _on(wf)
    assert wf["permissions"] == {}
    assert job["concurrency"] == {
        "group": "stale-command-${{ github.event.issue.number }}",
        "cancel-in-progress": False,
    }
    condition = job["if"]
    assert "OWNER" in condition and "MEMBER" in condition and "COLLABORATOR" in condition
    assert "github.event.issue.pull_request == null" in condition
    assert "startsWith(github.event.comment.body, '/stale ')" in condition
    assert job["permissions"] == {
        "contents": "write",
        "issues": "write",
        "pull-requests": "write",
    }

    checkout = next(step for step in job["steps"] if "actions/checkout@" in step.get("uses", ""))
    assert checkout["with"]["ref"] == "main"
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False

    prepare = next(
        step for step in job["steps"] if step.get("name") == "Validate command and prepare YAML"
    )
    assert prepare["env"]["EVENT_PATH"] == "${{ github.event_path }}"
    assert "scripts/stale_commands.py" in prepare["run"]
    assert "collaborators/$ACTOR/permission" in prepare["run"]
    assert "--permission actor-permission.json" in prepare["run"]
    assert "github.event.comment.body" not in prepare["run"]

    publish = next(
        step for step in job["steps"] if step.get("name") == "Open or update lifecycle PR"
    )
    run = publish["run"]
    assert "pytest -q tests/test_config.py tests/test_stale_commands.py" in run
    assert "gh pr list --head" in run
    assert "gh pr create --head" in run
    assert "git add --pathspec-from-file=stale-command-paths.txt" in run
    assert "git push --force-with-lease" in run
    assert "HEAD:$BRANCH" in run
    assert "HEAD:main" not in run


def test_remedy_workflows_request_static_minimum_permissions():
    commands, command_job = _job("commands.yml", "remedy")
    assert commands["permissions"] == {}
    assert command_job["permissions"] == {
        "actions": "write",
        "contents": "read",
        "issues": "write",
    }

    remedy, remedy_job = _job("remedy-unexpected-bodies.yml", "remedy")
    assert remedy["permissions"] == {"contents": "read", "issues": "write"}
    assert remedy_job["permissions"] == {
        "contents": "write",
        "issues": "write",
        "pull-requests": "write",
    }


def test_remedy_evidence_collection_is_authenticated_and_read_only():
    _wf, job = _job("remedy-unexpected-bodies.yml", "remedy")
    collect = next(
        step for step in job["steps"] if step.get("name") == "Collect unexpected-body evidence"
    )
    assert collect["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "--dry-run" in collect["run"]


def test_issue_command_workflows_share_exact_repository_permission_gate():
    for workflow_file, job_name, script in (
        ("commands.yml", "stale-lifecycle-pr", "scripts/stale_commands.py"),
        ("commands.yml", "r12", "scripts/r12_commands.py"),
    ):
        _wf, job = _job(workflow_file, job_name)
        command_step = next(step for step in job["steps"] if script in str(step.get("run", "")))
        run = command_step["run"]
        assert "collaborators/$ACTOR/permission" in run
        assert "--permission actor-permission.json" in run


def test_shared_review_resolution_isolates_one_bad_child_and_still_finalizes():
    _wf, job = _job("commands.yml", "review-resolve")
    run = next(
        step["run"] for step in job["steps"] if "resolve_review_issue.py" in step.get("run", "")
    )
    assert 'if ! gh issue view "$issue"' in run
    assert "if ! python scripts/resolve_review_issue.py" in run
    assert 'if ! gh issue close "$issue"' in run
    assert "continue" in run
    assert "finalize_review_batches.py" in next(
        step["run"] for step in job["steps"] if "finalize_review_batches.py" in step.get("run", "")
    )


def test_shared_review_resolver_can_recover_closed_issues_and_merge_ledger_evidence():
    """The scheduled sweep only sees open issues, so a decision checked on an issue that was
    closed (or whose ingest failed) needs explicit targeting — and a mirror-only batch needs its
    evidence unioned into the CAS ledger before the checked box can be read at all."""
    wf, job = _job("commands.yml", job_name="review-resolve")
    inputs = _on(wf)["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"review_issues", "ledger_merge_file"}

    resolve = next(
        step for step in job["steps"] if step.get("name") == "Resolve managed review children"
    )
    run = resolve["run"]
    assert resolve["env"]["EVENT_ISSUES"] == "${{ inputs.review_issues || '' }}"
    assert '"$EVENT_ISSUES"' in run
    # A hard ingest failure gets one marker-deduped comment naming the reason and the recovery run.
    assert "citypods-review-error" in run
    assert "review_issues=%s" in run
    # An already-closed issue still records the stored confirmation instead of reopening.
    assert 'issue_state" != "OPEN"' in run

    merge_index = _step_index(job, "merge-ledger --from-file")
    assert merge_index >= 0
    merge = job["steps"][merge_index]
    assert merge["name"] == "Merge recovered H15 evidence into the ledger"
    assert merge["if"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.ledger_merge_file != '' }}"
    )
    assert merge["env"]["LEDGER_MERGE_FILE"] == "${{ inputs.ledger_merge_file }}"
    assert merge_index < job["steps"].index(resolve)


# H6b split the combined enrich into two sharded, lane-pinned workflows.
# Third element is the job name within the workflow file (audio.yml has a wait-for-contracts
# pre-job so the heavy job must be addressed by name, not by position).
HEAVY_WORKFLOWS = [("audio.yml", "audio", "audio"), ("asr.yml", "transcribe", "asr")]


def test_workflows_use_node24_cache_actions_without_force_flag():
    """actions/cache v6 runs on Node 24; the old force flag should not linger. Cache actions are
    SHA-pinned to the current v6 tip (review/22 / GH#734), not the movable @v6 tag."""
    workflow_text = "\n".join(path.read_text() for path in WORKFLOWS.glob("*.yml"))
    assert "FORCE_JAVASCRIPT_ACTIONS_TO_NODE24" not in workflow_text
    assert "actions/cache@v4" not in workflow_text
    assert "actions/cache/restore@v4" not in workflow_text
    # SHA-pinned with a `# v6` readability comment; the bare movable tag must not linger.
    assert "actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6" in workflow_text
    assert "actions/cache@v6" not in workflow_text


def test_r7_diarization_workflow_runs_preflight_and_both_pilot_lanes():
    workflow, job = _job("r7-diarization.yml", "diarize")
    triggers = _on(workflow)
    assert triggers["schedule"] == [{"cron": "31 */6 * * *"}]
    assert "workflow_dispatch" in triggers
    assert workflow["concurrency"] == {
        "group": "r7-speaker-evaluation-state",
        "cancel-in-progress": False,
    }
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    assert job["timeout-minutes"] == 330
    preflight = next(
        step for step in job["steps"] if "preflight_diarization.py" in step.get("run", "")
    )
    # sherpa-onnx/TitaNet-Small (review/31 §A.1a) needs no HF auth -- neither model is gated.
    assert "env" not in preflight
    diarize = next(step for step in job["steps"] if "--lane diarize" in step.get("run", ""))
    identity = next(
        step for step in job["steps"] if "--lane speaker-identity" in step.get("run", "")
    )
    assert "--city denton-tx" in diarize["run"]
    assert "--city denton-tx" in identity["run"]
    assert "HF_TOKEN" not in diarize.get("env", {})
    for name in (
        "GRANICUS_PROXY_BASE_URL",
        "GRANICUS_PROXY_TOKEN",
        "SWAGIT_PROXY_BASE_URL",
        "SWAGIT_PROXY_TOKEN",
    ):
        assert identity["env"][name] == f"${{{{ secrets.{name} }}}}"
    cache_index = _step_index(job, "actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9")
    assert cache_index >= 0
    assert job["steps"][cache_index]["with"]["path"] == "/home/runner/.cache/citypods-diarize"
    assert job["steps"].index(preflight) > cache_index

    # The two diarize budget tiers only work if they stay ordered inside the job's own timeout:
    # the cutoff bounds what may start, the backstop bounds how long an in-flight item may keep
    # the job alive, and the remaining gap is what lets the run persist its records before
    # GitHub kills the runner (review/31 §A.4).
    import yaml

    defaults = yaml.safe_load(Path("config/site_config.yml").read_text())["defaults"]
    start_cutoff = float(defaults["diarize_start_cutoff_minutes"])
    backstop = float(defaults["diarize_backstop_minutes"])
    step_timeout = float(diarize["timeout-minutes"])
    job_timeout = float(job["timeout-minutes"])
    assert start_cutoff < backstop < step_timeout < job_timeout
    assert diarize["timeout-minutes"] == 325


def test_speaker_calibration_review_gate_matches_packaged_titles():
    workflow, package = _job("speaker-calibration-review.yml", "package")
    assert workflow["permissions"] == {"contents": "read", "issues": "write"}
    publish = next(
        step for step in package["steps"] if step.get("name") == "Publish R7 review batch"
    )
    assert "scripts/publish_review_batch.py" in publish["run"]
    assert '--child-title "R7 speaker review {candidate_id}"' in publish["run"]
    assert "set -euo pipefail" in publish["run"]
    package_step = next(
        step
        for step in package["steps"]
        if step.get("name") == "Package bounded R7 speaker review issues"
    )
    env = package_step["env"]
    # The routing backend must have its R2 coordination client or it reads a stale B2 manifest
    # and restores none of the R7 state files (#3133).
    for name in (
        "B2_ENDPOINT",
        "B2_KEY_ID",
        "B2_APP_KEY",
        "B2_BUCKET",
        "B2_PUBLIC_BASE_URL",
        "CLOUDFLARE_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET",
        "R2_PUBLIC_BASE_URL",
    ):
        assert env.get(name) == f"${{{{ secrets.{name} }}}}"


def test_shared_review_resolver_is_event_driven_and_scans_open_managed_children():
    wf, job = _job("commands.yml", job_name="review-resolve")
    triggers = _on(wf)
    assert set(triggers) >= {"issues", "issue_comment", "schedule", "workflow_dispatch"}
    assert wf["permissions"] == {}
    assert job["permissions"] == {"contents": "read", "issues": "write"}
    assert job["needs"] == ["review-debounce"]
    assert job["concurrency"] == {
        "group": "weekly-review-resolution",
        "cancel-in-progress": False,
    }

    _, debounce = _job("commands.yml", job_name="review-debounce")
    assert debounce["concurrency"] == {
        "group": "weekly-review-debounce",
        "cancel-in-progress": True,
    }
    wait_step = next(
        step for step in debounce["steps"] if step.get("name") == "Wait for review edits to cease"
    )
    assert "sleep 300" in wait_step["run"]

    resolve = next(
        step for step in job["steps"] if step.get("name") == "Resolve managed review children"
    )
    assert "agent:weekly-review" in resolve["run"]
    assert "scripts/resolve_review_issue.py" in resolve["run"]
    assert "result.log" in resolve["run"]
    assert "set -euo pipefail" in resolve["run"]
    finalize = next(step for step in job["steps"] if step.get("name") == "Finalize cleared batches")
    assert "scripts/finalize_review_batches.py" in finalize["run"]


def test_city_discovery_llm_route_is_committed_task_config_not_repo_variables():
    workflow = (WORKFLOWS / "city-discovery.yml").read_text()
    site_path = Path(__file__).resolve().parents[1] / "config" / "site_config.yml"
    site = yaml.safe_load(site_path.read_text())

    assert "vars.LLM_MODEL" not in workflow
    assert "vars.LLM_MODE" not in workflow
    assert site["city_discovery"] == {
        "llm_model": "gemini/gemini-3.8-flash",
        "llm_mode": "direct",
    }


def test_city_discovery_defers_invalid_model_output_but_surfaces_unexpected_failures():
    workflow = (WORKFLOWS / "city-discovery.yml").read_text()

    assert workflow.count("DISCOVERY_DEFERRED=75") == 2
    assert workflow.count('if [ "$status" -eq "$DISCOVERY_DEFERRED" ]; then') == 2
    assert workflow.count("failures=$((failures + 1))") == 2
    assert workflow.count('if [ "$failures" -ne 0 ]; then') >= 2


def test_city_discovery_auxiliary_body_is_bounded_and_uploaded():
    workflow = (WORKFLOWS / "city-discovery.yml").read_text()

    assert "scripts/r12_bound_issue_body.py" in workflow
    assert "city-discovery/aux/issue-body-full.md" in workflow
    assert "city-discovery-aux-body-${{ github.run_id }}" in workflow
    assert "actions/upload-artifact@" in workflow
    assert "if: ${{ always() }}" in workflow


@pytest.mark.parametrize(
    "workflow,environment,secret_names",
    [
        ("modal-deploy.yml", "modal-production", {"MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"}),
    ],
)
def test_external_worker_deploys_use_secret_scoped_environments(
    workflow, environment, secret_names
):
    """Provider credentials are stored as environment secrets, not repository secrets."""
    _wf, job = _job(workflow, "deploy")
    assert job.get("environment") == environment
    env = job.get("env", {})
    for name in secret_names:
        assert env.get(name) == f"${{{{ secrets.{name} }}}}"


def test_beam_transcribe_packages_are_all_pinned_in_the_asr_lock():
    """A lock refresh must not leave Beam indexing a removed transitive package.

    Beam resolves its minimal transcribe image package list from ``constraints/asr.txt`` before
    the deployment reaches the provider. Keep that list a subset of the shared lock so the CI
    test fails before a production deployment can raise a ``KeyError``.
    """
    app_tree = ast.parse((REPO_ROOT / "scripts/compute/beam_app.py").read_text())
    package_assignment = next(
        statement
        for statement in app_tree.body
        if isinstance(statement, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "_TRANSCRIBE_PACKAGES"
            for target in statement.targets
        )
    )
    packages = set(ast.literal_eval(package_assignment.value))
    pins = set(
        re.findall(
            r"^([A-Za-z0-9_.-]+)==",
            (REPO_ROOT / "constraints/asr.txt").read_text(),
            flags=re.MULTILINE,
        )
    )
    missing = packages - pins
    assert not missing, f"Beam packages missing from constraints/asr.txt: {missing}"


@pytest.mark.parametrize("workflow,lane,job_name", HEAVY_WORKFLOWS)
def test_heavy_workflow_wires_graceful_yield(workflow, lane, job_name):
    """Graceful yield needs the Actions API: ``actions: read`` AND ``GITHUB_TOKEN`` for the
    time-bounded heavy phase (Actions does not auto-export it). Missing either makes
    ``_newer_run_queued`` fail open — the shard ignores a queued run and only stops at the
    wall-clock window — so assert the wiring statically (running it can't catch it)."""
    wf, job = _job(workflow, job_name)
    assert wf.get("permissions", {}).get("actions") == "read", (
        f"{workflow} must grant `actions: read`, or graceful yield silently no-ops"
    )
    step = next(
        s
        for s in job["steps"]
        if "citypods enrich" in str(s.get("run", ""))
        or "citypods compute run-internal-worker" in str(s.get("run", ""))
    )
    token_sources = {**(job.get("env") or {}), **(step.get("env") or {})}
    assert "GITHUB_TOKEN" in token_sources, (
        f"{workflow} must pass GITHUB_TOKEN to the heavy phase; Actions does not auto-export it"
    )


@pytest.mark.parametrize("workflow,lane,job_name", HEAVY_WORKFLOWS)
def test_heavy_workflow_is_sharded_and_lane_pinned(workflow, lane, job_name):
    """Each heavy workflow runs a source-sharded matrix pinned to one lane, so concurrent shards own
    disjoint record files (scoped push_state) and the two ASR models never co-load."""
    wf, job = _job(workflow, job_name)
    matrix = job.get("strategy", {}).get("matrix", {})
    if workflow == "audio.yml":
        shards = matrix.get("shard")
        assert "fromJSON(needs.plan.outputs.matrix).shard" in str(shards)
    else:
        entries = matrix.get("include") or []
        assert [
            (entry.get("lane"), entry.get("slot"), entry.get("workers")) for entry in entries
        ] == [
            ("transcribe", 0, 3),
            ("transcribe", 1, 3),
            ("transcribe", 2, 3),
            ("align", 0, 2),
            ("align", 1, 2),
        ], f"{workflow} must run three transcribe and two align pull workers"
    step = next(
        s
        for s in job["steps"]
        if "citypods enrich" in str(s.get("run", ""))
        or "citypods compute run-internal-worker" in str(s.get("run", ""))
    )
    run = str(step["run"])
    if workflow == "audio.yml":
        assert f"--lane {lane}" in run, f"{workflow} must pin --lane {lane}"
        assert "--shard ${{ matrix.shard }}/4" in run, (
            f"{workflow} must pass --shard <matrix.shard>/4 matching the canonical plan"
        )
    else:
        assert "citypods compute run-internal-worker" in run
        assert "CITYPODS_INTERNAL_WORKER_SLOT" in str(step.get("env", {}))


@pytest.mark.parametrize("workflow,group", [("audio.yml", "audio"), ("asr.yml", "asr")])
def test_heavy_workflow_is_isolated_from_pages(workflow, group):
    """Each heavy workflow has its own concurrency group (distinct from `pages` and each other), is
    scheduled/manual (not on every push), and never deploys to Pages — so a deploy is never canceled
    by audio/ASR work."""
    wf, job = _job(workflow, job_name=group)
    triggers = _on(wf)
    assert set(triggers) >= {"schedule", "workflow_dispatch"}
    assert "push" not in triggers, f"{workflow} is scheduled/manual, not run on every push"
    assert wf.get("concurrency", {}).get("group") == group
    assert wf.get("concurrency", {}).get("group") != "pages"
    assert wf.get("concurrency", {}).get("cancel-in-progress") is False
    uses = " ".join(str(s.get("uses", "")) for s in job["steps"])
    assert "deploy-pages" not in uses and "upload-pages-artifact" not in uses


@pytest.mark.parametrize("workflow,_lane,job_name", HEAVY_WORKFLOWS)
def test_heavy_workflow_treats_graceful_yield_as_success(workflow, _lane, job_name):
    """A 143 (SIGTERM) is never a failed item, so neither shape of it goes red.

    The designed yield exits 0 (the shard stops starting new work after ``StopSignal`` fires,
    finishes in-flight work, then exits). A 143 *with* the stop marker is the Actions hard cap
    landing mid-yield; a 143 *without* it is the runner being reclaimed. Per-item completion is
    persisted either way, so both annotate and exit 0 -- a red run for a reclaim buries a real
    failure, and none of this touches the Pages deploy, which is a separate workflow.
    """
    _wf, job = _job(workflow, job_name)
    step = next(
        s
        for s in job["steps"]
        if "citypods enrich" in str(s.get("run", ""))
        or "citypods compute run-internal-worker" in str(s.get("run", ""))
    )
    run = str(step.get("run", ""))
    assert 'if [ "$code" -eq 143 ]; then' in run
    assert 'grep -q "stop: newer build queued behind this run"' in run
    assert "yielded to newer run" in run
    # A reclaim is only inferred when the worker logged no application error of its own; a
    # traceback keeps the step red rather than being filed as infrastructure noise.
    assert '! grep -q "Traceback (most recent call last)"' in run
    assert "worker reclaimed" in run
    # Only the fall-through exit may fail the step.
    assert run.count('exit "$code"') == 1


def test_no_combined_enrich_workflow():
    """H6b removed the combined enrich.yml — audio.yml + asr.yml replace it. A lingering enrich.yml
    would re-add a third full record writer and reopen the cross-writer clobber."""
    assert not (WORKFLOWS / "enrich.yml").exists()


def test_asr_workflow_runs_every_five_hours():
    wf, _ = _job("asr.yml")
    schedules = _on(wf).get("schedule", [])
    assert {item.get("cron") for item in schedules} == {"34 */5 * * *"}


def test_asr_reconcile_scopes_storage_secrets_to_the_step_that_needs_them():
    # CR2-GH-16/MR-GH-02: checkout/setup-python/install need no credentials.
    _wf, reconcile = _job("asr.yml", job_name="reconcile")
    assert "env" not in reconcile or not any(
        k.startswith(("B2_", "R2_", "CLOUDFLARE_")) for k in (reconcile.get("env") or {})
    )
    reconcile_step = next(
        s
        for s in reconcile["steps"]
        if s.get("name") == "Rebuild work index + reconcile dispatch leases + free-tier budget"
    )
    for var in ("B2_ENDPOINT", "R2_ACCESS_KEY_ID"):
        assert var in reconcile_step.get("env", {})
    for step in reconcile["steps"]:
        if step is reconcile_step:
            continue
        assert not any(k.startswith(("B2_", "R2_", "CLOUDFLARE_")) for k in (step.get("env") or {}))


def test_asr_uses_identical_pull_workers():
    _wf, reconcile = _job("asr.yml", job_name="reconcile")
    _wf, asr = _job("asr.yml", job_name="asr")

    reconcile_runs = "\n".join(str(step.get("run", "")) for step in reconcile["steps"])
    assert "citypods compute reconcile" in reconcile_runs
    assert "plan-shards" not in reconcile_runs
    assert not any("upload-artifact" in step.get("uses", "") for step in reconcile["steps"])
    assert not any("download-artifact" in step.get("uses", "") for step in asr["steps"])
    run_step = next(
        step
        for step in asr["steps"]
        if "citypods compute run-internal-worker" in str(step.get("run", ""))
    )
    assert "CITYPODS_INTERNAL_WORKER_SLOT" in run_step.get("env", {})


def test_asr_quality_eval_workflow_is_separate_and_uploads_artifacts():
    wf, job = _job("asr-quality-eval.yml", job_name="evaluate")
    triggers = _on(wf)
    assert set(triggers) >= {"schedule", "workflow_dispatch"}
    assert wf.get("concurrency", {}).get("group") == "asr-quality-eval"
    assert wf.get("concurrency", {}).get("cancel-in-progress") is False
    sample_step = next(
        step for step in job["steps"] if "transcript-quality sample" in str(step.get("run", ""))
    )
    assert "transcript-quality evaluate" in sample_step["run"]
    upload = next(
        step for step in job["steps"] if "actions/upload-artifact@" in str(step.get("uses", ""))
    )
    assert upload["with"]["retention-days"] == 14

    install = next(step for step in job["steps"] if step.get("name") == "Install")
    assert "asr-align2" in install["run"]
    assert "-c constraints/asr.txt" in install["run"]  # single lock file, no separate one
    cache = next(
        step for step in job["steps"] if step.get("name") == "Cache L2 CTC aligner model (MMS_FA)"
    )
    assert cache["with"]["path"] == "~/.cache/torch/hub/checkpoints"
    assert "actions/cache@" in cache["uses"]
    assert cache["with"]["key"] == "mms-fa-checkpoint-20ef12963ab"
    assert "restore-keys" not in cache["with"]
    prepare = next(
        step for step in job["steps"] if step.get("name") == "Prepare MMS_FA aligner model"
    )
    assert "scripts/prepare_mms_fa.py" in prepare["run"]


def test_asr_quality_review_workflow_is_weekly_issue_packaging():
    wf, job = _job("asr-quality-review.yml", job_name="review")
    triggers = _on(wf)
    assert set(triggers) >= {"schedule", "workflow_dispatch"}
    assert wf.get("permissions", {}).get("issues") == "write"
    package = next(
        step
        for step in job["steps"]
        if "transcript-quality package-review" in str(step.get("run", ""))
    )
    assert "package-review" in package["run"]
    publish = next(step for step in job["steps"] if step.get("name") == "Publish H15 review batch")
    assert "scripts/publish_review_batch.py" in publish["run"]
    assert "set -euo pipefail" in publish["run"]


def test_audio_lane_needs_no_whisper():
    """The audio lane never runs ASR, so it must not install the asr extra or download Whisper —
    that's wasted runner time and memory."""
    _wf, job = _job("audio.yml", job_name="audio")
    runs = " ".join(str(s.get("run", "")) for s in job["steps"])
    assert "prepare_whisper" not in runs
    assert '".[asr' not in runs and "[asr,storage]" not in runs


def test_audio_workflow_uploads_shard_evidence_and_builds_h16_report():
    wf, audio = _job("audio.yml", job_name="audio")
    _wf, validate = _job("audio.yml", job_name="validate-h16")

    assert validate["needs"] == ["schedule-guard", "plan", "audio", "audio-no-op"]
    assert validate["if"] == "always() && needs.schedule-guard.outputs.skip != 'true'"
    wait = wf["jobs"]["wait-for-contracts"]
    assert wait["needs"] == "schedule-guard"
    assert wait["if"] == "needs.schedule-guard.outputs.skip != 'true'"
    assert wf["permissions"]["actions"] == "read"
    assert audio["if"] == "needs.plan.outputs.has_work == 'true'"
    plan = wf["jobs"]["plan"]
    assert plan["outputs"]["matrix"] == "${{ steps.plan.outputs.matrix }}"
    plan_step = next(step for step in plan["steps"] if step.get("id") == "plan")
    assert "--restore-state" in plan_step["run"]
    assert "--matrix-output audio-plan/matrix.json" in plan_step["run"]
    assert "actions/upload-artifact@" in str(plan["steps"])
    planner_install = next(step for step in plan["steps"] if step.get("name") == "Install planner")
    assert 'pip install -e ".[storage]"' in planner_install["run"]
    assert "state-snapshot-restored" in " ".join(str(s.get("run", "")) for s in audio["steps"])

    upload = next(
        step for step in audio["steps"] if step.get("name") == "Upload H16 shard evidence"
    )
    assert upload["if"] == "always()"
    assert (
        upload["with"]["name"]
        == "audio-h16-${{ github.run_id }}-${{ github.run_attempt }}-${{ matrix.shard }}"
    )
    assert upload["with"]["path"] == "h16-evidence/*.json"
    assert upload["with"]["retention-days"] == 14
    collect = next(step for step in audio["steps"] if step.get("name") == "Collect H16 run event")
    assert "PYTHONPATH=. python scripts/scan_h16_log.py" in collect["run"]

    download = next(
        step for step in validate["steps"] if step.get("name") == "Download H16 shard evidence"
    )
    assert download["continue-on-error"] is True
    assert (
        download["with"]["pattern"] == "audio-h16-${{ github.run_id }}-${{ github.run_attempt }}-*"
    )
    assert download["with"]["merge-multiple"] is True

    report = next(
        step for step in validate["steps"] if step.get("name") == "Build H16 acceptance report"
    )
    assert "citypods h16-report" in report["run"]
    assert "needs.plan.outputs.shard_count || '0'" in report["run"]
    assert "mkdir -p h16-input" in report["run"]
    assert '>> "$GITHUB_STEP_SUMMARY"' in report["run"]

    report_upload = next(
        step for step in validate["steps"] if step.get("name") == "Upload H16 acceptance report"
    )
    assert report_upload["if"] == "always()"
    assert report_upload["with"]["retention-days"] == 30

    # validate-h16 runs repository code (pip install -e .), so its setup actions must be
    # SHA-pinned and the checkout must not persist the GITHUB_TOKEN into .git/config.
    checkout = next(
        step for step in validate["steps"] if "actions/checkout@" in step.get("uses", "")
    )
    assert _PINNED_SHA.search(checkout["uses"]), checkout["uses"]
    assert checkout["with"]["persist-credentials"] is False
    setup_python = next(
        step for step in validate["steps"] if "actions/setup-python@" in step.get("uses", "")
    )
    assert _PINNED_SHA.search(setup_python["uses"]), setup_python["uses"]


def test_checkout_and_setup_python_are_sha_pinned_everywhere():
    """Blanket supply-chain policy: every checkout/setup-python reference is pinned to a full
    commit SHA, not a floating ``@v6`` tag. Pinning one job while leaving siblings floating gives
    a false sense of safety, so this guards the whole workflow directory."""
    offenders = []
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        for line in workflow.read_text().splitlines():
            stripped = line.strip()
            if "actions/checkout@" in stripped or "actions/setup-python@" in stripped:
                if not _PINNED_SHA.search(stripped):
                    offenders.append(f"{workflow.name}: {stripped}")
    assert not offenders, "unpinned action references:\n" + "\n".join(offenders)


def test_checkout_disables_credential_persistence_everywhere():
    """Every job checks out the repo and then executes its code (pip install -e ., npm test),
    yet none push via the persisted GITHUB_TOKEN (state lands in B2/R2; Pages deploys via
    actions/deploy-pages OIDC). So no checkout needs persisted credentials — assert they are all
    disabled so a compromised setup.py/package script can't read the token."""
    offenders = []
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        wf = yaml.safe_load(workflow.read_text())
        for job_name, job in (wf.get("jobs") or {}).items():
            for step in job.get("steps", []):
                if "actions/checkout@" in str(step.get("uses", "")):
                    if (step.get("with") or {}).get("persist-credentials") is not False:
                        offenders.append(f"{workflow.name}:{job_name}")
    assert not offenders, "checkout without persist-credentials: false:\n" + "\n".join(offenders)


def test_audio_uses_pinned_runner_image_with_verified_host_fallback():
    wf, job = _job("audio.yml", job_name="audio")
    env = job["env"]
    image = env["AUDIO_RUNNER_IMAGE"]
    assert image.startswith("ghcr.io/bashfulbits/citypods-audio-runner:")
    assert not image.endswith(":latest")
    assert "FFMPEG_SHA256" not in env
    assert wf["permissions"]["packages"] == "read"
    image_wf, _ = _job("audio-runner-image.yml", job_name="build")
    assert image == image_wf["env"]["IMAGE"]

    select = next(s for s in job["steps"] if s.get("name") == "Select audio runtime")
    # Self-built ffmpeg (scripts/build_ffmpeg_static.sh) vendored to our own B2 bucket, not
    # fetched from an upstream/mirror host (review/22). The single pin lives in
    # constraints/ffmpeg.env, loaded through scripts/ci/ffmpeg_pin.sh.
    assert select["env"]["B2_PUBLIC_BASE_URL"] == "${{ secrets.B2_PUBLIC_BASE_URL }}"
    assert _FFMPEG_PIN_HELPER in select["run"]
    assert 'timeout 300 docker pull "${AUDIO_RUNNER_IMAGE}"' in select["run"]
    assert "import boto3, citypods" in select["run"]
    assert "libmp3lame" in select["run"]
    # Reject a stale image built from an old FFmpeg pin; fall back to the checkout pin.
    assert "EXPECTED_FFMPEG_SHA256=${FFMPEG_SHA256}" in select["run"]
    assert "/opt/citypods-ffmpeg/.sha256" in select["run"]
    assert "timeout 300 python scripts/install_static_ffmpeg.py" in select["run"]
    assert '--sha256 "${FFMPEG_SHA256}"' in select["run"]
    assert '"${FFMPEG_FALLBACK_DIR}/bin/ffprobe" -version' in select["run"]
    assert "poppler-utils tesseract-ocr" in select["run"]
    assert "pdftocairo -v" in select["run"]
    assert "tesseract --version" in select["run"]
    # FFmpeg runtime libraries are bundled in the archive; only OCR host tools still need apt
    # (host fallback path only -- the container path has them baked in).
    assert f"{_FFMPEG_LIBS_CALL} poppler-utils tesseract-ocr" in select["run"]

    runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
    assert "docker run --rm --init" in runs
    assert "python -m citypods.cli enrich --lane audio" in runs
    audio_step = next(s for s in job["steps"] if "citypods enrich" in str(s.get("run", "")))
    # CR-GH-25: storage/Granicus secrets are scoped to this step (the only one that touches
    # them), not the whole job -- checkout/setup-python/cache/runtime-select steps don't need them.
    step_env = audio_step.get("env") or {}
    assert step_env["GRANICUS_PROXY_BASE_URL"] == "${{ secrets.GRANICUS_PROXY_BASE_URL }}"
    assert step_env["GRANICUS_PROXY_TOKEN"] == "${{ secrets.GRANICUS_PROXY_TOKEN }}"
    assert "--env GRANICUS_PROXY_BASE_URL" in audio_step["run"]
    assert "--env GRANICUS_PROXY_TOKEN" in audio_step["run"]


def test_audio_runner_image_build_is_scheduled_and_publishes_ghcr():
    wf, job = _job("audio-runner-image.yml", job_name="build")
    assert {"schedule", "workflow_dispatch", "push"} <= set(_on(wf))
    assert wf["permissions"]["packages"] == "write"
    assert job["timeout-minutes"] == 30
    assert wf["env"]["IMAGE"].endswith(":py312-ffmpeg71-v2")
    assert not wf["env"]["IMAGE"].endswith(":latest")

    build = next(s for s in job["steps"] if "docker/build-push-action" in s.get("uses", ""))
    # CR-GH-12: push is gated to main so a manual dispatch from a feature branch never
    # overwrites the shared GHCR tag.
    assert build["with"]["push"] == "${{ github.ref == 'refs/heads/main' }}"
    assert build["with"]["platforms"] == "linux/amd64"
    assert build["with"]["file"] == ".github/audio-runner/Dockerfile"
    resolve = next(s for s in job["steps"] if s.get("name") == "Resolve pinned FFmpeg bundle")
    assert resolve["env"]["B2_PUBLIC_BASE_URL"] == "${{ secrets.B2_PUBLIC_BASE_URL }}"
    assert _FFMPEG_PIN_HELPER in resolve["run"]
    assert "url=${FFMPEG_URL}" in resolve["run"]
    assert "sha256=${FFMPEG_SHA256}" in resolve["run"]
    build_args = build["with"]["build-args"]
    assert "FFMPEG_SHA256=${{ steps.ffmpeg.outputs.sha256 }}" in build_args
    assert "FFMPEG_URL=${{ steps.ffmpeg.outputs.url }}" in build_args
    assert _step_index(job, "ffprobe -version") > _step_index(job, "docker/build-push-action")
    smoke = next(s for s in job["steps"] if s.get("name") == "Smoke-test runtime")
    assert "libmp3lame" in smoke["run"]

    _audio_wf, audio_job = _job("audio.yml", job_name="audio")
    select = next(s for s in audio_job["steps"] if s.get("name") == "Select audio runtime")
    # Both image build and host fallback resolve the same single pin through the shared helper.
    assert _FFMPEG_PIN_HELPER in select["run"]
    assert "FFMPEG_SHA256" not in audio_job["env"]

    dockerfile = (
        Path(__file__).resolve().parents[1] / ".github" / "audio-runner" / "Dockerfile"
    ).read_text()
    # Ubuntu noble for the host glibc ABI (codec/TLS libraries are bundled in the archive).
    assert "FROM ubuntu:24.04" in dockerfile
    assert "apt_pinned.sh" in dockerfile
    assert (
        "python3.12 python3-pip python-is-python3 ca-certificates poppler-utils tesseract-ocr"
        in dockerfile
    )
    # FFmpeg's runtime libraries are bundled in lib/, not installed by apt.
    assert "libgnutls30 libopus0 libvpx9 libdav1d7 libmp3lame0" not in dockerfile
    assert "apt-get install -y ffmpeg" not in dockerfile
    assert "ldd /opt/citypods-ffmpeg/bin/ffmpeg" in dockerfile


def test_asr_uses_verified_static_ffmpeg_without_baking_whisper_weights():
    _wf, job = _job("asr.yml", job_name="asr")
    env = job["env"]

    assert "FFMPEG_SHA256" not in env

    install = next(s for s in job["steps"] if s.get("name") == "Install verified static ffmpeg")
    run = install["run"]
    # Same single ffmpeg pin everywhere (review/22).
    assert install["env"]["B2_PUBLIC_BASE_URL"] == "${{ secrets.B2_PUBLIC_BASE_URL }}"
    assert _FFMPEG_PIN_HELPER in run
    assert "timeout 300 python scripts/install_static_ffmpeg.py" in run
    assert '--sha256 "${FFMPEG_SHA256}"' in run
    assert '"${FFMPEG_DIR}/bin/ffmpeg" -version' in run
    assert '"${FFMPEG_DIR}/bin" >> "$GITHUB_PATH"' in run
    assert "install_ffmpeg_libs.sh" not in run

    runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
    assert "prepare_whisper.py" in runs
    assert "docker run" not in runs
    assert "faster-whisper-large-v3-turbo" in str(job["steps"])
    cache = next(
        s for s in job["steps"] if s.get("name") == "Cache large-v3-turbo transcription model"
    )
    prepare = next(s for s in job["steps"] if s.get("name") == "Prepare Whisper model")
    align_cache = next(s for s in job["steps"] if s.get("name") == "Cache aligner model")
    assert cache["if"] == "matrix.lane == 'transcribe'"
    assert prepare["if"] == "matrix.lane == 'transcribe'"
    assert align_cache["if"] == "matrix.lane == 'align'"
    assert "restore-keys" not in align_cache["with"]
    install = next(s for s in job["steps"] if s.get("name") == "Install")
    assert 'pip install -e ".[asr-transcribe,storage]"' in install["run"]
    assert 'pip install -e ".[asr-align,storage]"' in install["run"]


def test_prune_duplicate_uids_does_not_queue_with_audio():
    """The prune is safe beside writers (record lock, pruned-uid list), so it must not wait
    behind Audio runs or cancel the one already waiting."""
    wf, _job_ = _job("prune-duplicate-uids.yml")

    assert wf["concurrency"] == {"group": "prune-duplicate-uids", "cancel-in-progress": False}


def test_granicus_sustained_probe_is_manual_isolated_and_archived():
    wf, job = _job("granicus-probe.yml", job_name="probe")

    assert set(_on(wf)) == {"workflow_dispatch"}
    inputs = _on(wf)["workflow_dispatch"]["inputs"]
    assert inputs["probe_kind"]["default"] == "transport"
    assert inputs["probe_kind"]["options"] == [
        "transport",
        "worker",
        "chunked-canary",
        "sustained",
    ]
    assert wf["permissions"] == {"contents": "read", "actions": "read"}
    assert wf["concurrency"]["group"] == "audio"
    assert wf["concurrency"]["cancel-in-progress"] is False

    runs = "\n".join(str(step.get("run", "")) for step in job["steps"])
    assert "probe_granicus_sustained.py" in runs
    assert "probe_granicus_transport.py" in runs
    assert "probe_granicus_worker.py" in runs
    assert "probe_granicus_chunked.py" in runs
    assert "--range-mib" in runs
    assert "--full-download-max-mib" in runs
    assert "--full-download-count" in runs
    assert "$((" not in runs
    assert "audio.yml --status in_progress" in runs
    assert "audio.yml --status queued" in runs
    assert "--sha256" in runs

    # `durations` is a free-form string input; must be passed via env, never inlined into
    # `run:` shell text (script-injection guard — the other inputs used inline here are
    # GitHub-validated `number`s, so they can't carry shell metacharacters).
    assert "${{ inputs.durations }}" not in runs
    sustained_step = next(
        step for step in job["steps"] if step.get("name") == "Run sustained Granicus matrix"
    )
    assert sustained_step["env"]["DURATIONS"] == "${{ inputs.durations }}"
    assert '--durations "$DURATIONS"' in sustained_step["run"]

    chunked_step = next(
        step
        for step in job["steps"]
        if step.get("name") == "Run chunked Worker byte-accuracy canary"
    )
    assert chunked_step["env"]["CANARY_URL"] == "${{ inputs.canary_url }}"
    assert '--url "$CANARY_URL"' in chunked_step["run"]

    upload = next(step for step in job["steps"] if "upload-artifact" in step.get("uses", ""))
    assert upload["if"] == "always()"
    assert upload["with"]["path"] == "granicus-*-results.json"


def test_ci_has_a_concurrency_group():
    # MR-GH-05: ci.yml runs on every pull_request push with no concurrency group, so rapid
    # pushes ran overlapping CI to completion instead of canceling the superseded run.
    wf, _job_dict = _job("ci.yml")
    assert wf.get("concurrency", {}).get("cancel-in-progress") is True
    assert "${{ github.ref }}" in wf["concurrency"]["group"]


def test_ci_runs_granicus_worker_unit_tests():
    _wf, job = _job("ci.yml", job_name="test")
    expected_workers = {
        "Test Granicus Cloudflare Worker": "workers/granicus-media-proxy",
        "Test Swagit List Proxy Worker": "workers/swagit-list-proxy",
        "Test LLM Dispatch v2 Worker": "workers/llm-dispatch-v2",
        "Test City Request Intake Worker": "workers/city-request-intake",
        "Test Kaggle Ingest Worker": "workers/kaggle-ingest",
    }
    for step_name, work_dir in expected_workers.items():
        step = next(step for step in job["steps"] if step.get("name") == step_name)
        assert step["working-directory"] == work_dir
        assert step["run"] == "npm test"


def test_swagit_worker_credentials_reach_provider_fetch_lanes():
    for workflow, job_name, step_name in (
        ("tag.yml", "tag", "Produce bounded LLM topic-tag candidates"),
        ("audio.yml", "audio", "Audio (shard ${{ matrix.shard }}/4)"),
    ):
        _wf, job = _job(workflow, job_name=job_name)
        step = next(step for step in job["steps"] if step.get("name") == step_name)
        assert step["env"]["SWAGIT_PROXY_BASE_URL"] == "${{ secrets.SWAGIT_PROXY_BASE_URL }}"
        assert step["env"]["SWAGIT_PROXY_TOKEN"] == "${{ secrets.SWAGIT_PROXY_TOKEN }}"
        if workflow == "audio.yml":
            assert "--env SWAGIT_PROXY_BASE_URL" in step["run"]
            assert "--env SWAGIT_PROXY_TOKEN" in step["run"]


def test_tag_lane_uses_async_llm_dispatch_and_keeps_provider_key_off_runner():
    _wf, job = _job("tag.yml", job_name="tag")
    step = next(
        step
        for step in job["steps"]
        if step.get("name") == "Produce bounded LLM topic-tag candidates"
    )
    env = step["env"]
    assert env["LLM_DISPATCH_V2_URL"] == "${{ secrets.LLM_DISPATCH_V2_URL }}"
    assert env["LLM_DISPATCH_V2_AUTH_TOKEN"] == "${{ secrets.LLM_DISPATCH_V2_AUTH_TOKEN }}"
    assert "LLM_DISPATCH_URL" not in env  # the v1 dispatch Worker is retired
    for key in ("GEMINI_API_KEY", "KILO_API_KEY", "ORCAROUTER_API_KEY"):
        assert key not in env  # every tagger model is dispatched by the Worker, never the runner

    site = yaml.safe_load((WORKFLOWS.parent.parent / "config" / "site_config.yml").read_text())
    assert site["tagging"]["llm_mode"] == "dispatch"
    # The tag lane's routes moved out of `tagging.llm_model`/`llm_models` and into the canonical
    # `llm_lanes` registry, which also carries the lane's ingress write budget (review/44 Phase 4).
    # models[0] is the recipe/calibration key; the rest are throughput spill (2026-09-24).
    assert site["llm_lanes"]["topic-tags:tagger"]["models"] == [
        "gemini/gemini-3.5-flash-lite",
        "openrouter/nvidia/nemotron-3.5-super-vl:free",
        "deepseek/deepseek-v4-flash",
        "gemini/gemini-3.1-flash-lite",
    ]


def test_granicus_worker_deploy_is_path_scoped_and_uses_cloudflare_secrets():
    wf, job = _job("granicus-worker-deploy.yml", job_name="deploy")
    triggers = _on(wf)
    paths = triggers["push"]["paths"]
    assert triggers["push"]["branches"] == ["main"]
    assert "workers/granicus-media-proxy/src/**" in paths
    assert "workers/granicus-media-proxy/wrangler.jsonc" in paths
    assert "workers/granicus-media-proxy/README.md" not in paths
    assert "workflow_dispatch" in triggers
    assert wf["permissions"] == {"contents": "read"}

    test_step = next(step for step in job["steps"] if step.get("name") == "Test Worker")
    assert test_step["working-directory"] == "workers/granicus-media-proxy"
    deploy = next(step for step in job["steps"] if step.get("name") == "Deploy Worker")
    # SHA-pinned per review/22 / GH#734 (the `# v4` comment is stripped by the YAML parser).
    assert deploy["uses"] == "cloudflare/wrangler-action@953926a2e2182532811c01a25e53647d93bf07c0"
    assert deploy["with"]["workingDirectory"] == "workers/granicus-media-proxy"
    assert deploy["with"]["apiToken"] == "${{ secrets.CLOUDFLARE_API_TOKEN }}"
    assert deploy["with"]["accountId"] == "${{ secrets.CLOUDFLARE_ACCOUNT_ID }}"
    assert "secrets" not in deploy["with"], "PROXY_TOKEN must stay Cloudflare-managed"


def test_kaggle_ingest_worker_deploy_is_path_scoped_and_keeps_secrets_cloudflare_side():
    wf, job = _job("kaggle-ingest-deploy.yml", job_name="deploy")
    triggers = _on(wf)
    assert triggers["push"]["branches"] == ["main"]
    assert "workers/kaggle-ingest/src/**" in triggers["push"]["paths"]
    assert "workers/kaggle-ingest/README.md" not in triggers["push"]["paths"]
    assert "workflow_dispatch" in triggers
    assert wf["permissions"] == {"contents": "read"}

    steps = {step.get("name"): step for step in job["steps"]}
    assert steps["Test Worker"]["working-directory"] == "workers/kaggle-ingest"
    # The R2 bucket name stays out of the public repo: substituted from a secret at deploy time.
    assert "R2_BUCKET" in steps["Bind the staging bucket"]["env"]["R2_BUCKET"]
    deploy = steps["Deploy Worker"]
    assert deploy["uses"] == "cloudflare/wrangler-action@953926a2e2182532811c01a25e53647d93bf07c0"
    assert deploy["with"]["workingDirectory"] == "workers/kaggle-ingest"
    assert "secrets" not in deploy["with"], "INGEST_SECRET must stay Cloudflare-managed"
    names = list(steps)
    assert names.index("Test Worker") < names.index("Bind the staging bucket")
    assert names.index("Bind the staging bucket") < names.index("Deploy Worker")


def test_kaggle_canary_is_manual_only_serialized_and_pinned():
    wf, job = _job("kaggle-canary.yml", job_name="canary")
    triggers = _on(wf)
    assert set(triggers) == {"workflow_dispatch"}, "the canary spends quota; never schedule it"
    assert wf["permissions"] == {"contents": "read"}
    assert wf["concurrency"] == {"group": "kaggle-asr", "cancel-in-progress": False}
    assert job["environment"] == "kaggle-production"
    install = next(s for s in job["steps"] if s.get("name") == "Install")["run"]
    assert 'pip install "kaggle==2.2.5"' in install or '"kaggle==2.2.5"' in install
    for step in job["steps"]:
        if step.get("uses"):
            assert "@" in step["uses"] and len(step["uses"].split("@")[1].split()[0]) == 40
    assert job["env"]["KAGGLE_API_TOKEN"] == "${{ secrets.KAGGLE_API_TOKEN }}"


def test_kaggle_asr_workflow_harvests_before_it_dispatches_and_is_opt_in():
    wf, job = _job("kaggle-asr.yml", job_name="kaggle")
    triggers = _on(wf)
    assert {"schedule", "workflow_dispatch"} <= set(triggers)
    assert wf["permissions"] == {"contents": "read"}
    # One group with the canary: a push and a harvest never interleave.
    assert wf["concurrency"] == {"group": "kaggle-asr", "cancel-in-progress": False}
    assert job["environment"] == "kaggle-production"
    # Scheduled runs are inert until an operator sets the repository variable after the canary.
    assert job["env"]["KAGGLE_ENABLED"] == "${{ vars.KAGGLE_ENABLED }}"
    names = [step.get("name") for step in job["steps"]]
    assert names.index("Harvest") < names.index("Dispatch")
    dispatch = next(s for s in job["steps"] if s.get("name") == "Dispatch")
    assert "kaggle-dispatch" in dispatch["run"] and "dispatch" in dispatch["if"]
    install = next(s for s in job["steps"] if s.get("name") == "Install")["run"]
    assert '"kaggle==2.2.5"' in install
    for step in job["steps"]:
        if step.get("uses"):
            assert len(step["uses"].split("@")[1].split()[0]) == 40


def test_deploy_is_render_only():
    """H11b: deploy.yml is a render-only job — it publishes feeds/pages and never runs the heavy
    phase, so encoding/transcription can't block or redden the Pages deploy. Guard that the enrich
    step (and the ffmpeg/Whisper machinery + graceful-yield token it needed) is GONE, and that
    render still precedes deploy."""
    wf, job = _job("deploy.yml")
    runs = " ".join(str(s.get("run", "")) for s in job["steps"])
    uses = " ".join(str(s.get("uses", "")) for s in job["steps"])
    assert "citypods enrich" not in runs, "deploy.yml must not run the heavy enrich phase (H11b)"
    assert "apt-get install -y ffmpeg" not in runs, "render-only deploy needs no ffmpeg"
    assert "prepare_whisper" not in runs, "render-only deploy needs no Whisper model"
    # The graceful-yield token is only for the time-bounded enrich phase, which moved out. The one
    # remaining Actions-API use is the render job's cross-run download of a staged search index, so
    # `actions: read` stays scoped to that job and never reaches the workflow or the deploy job.
    assert "actions" not in (wf.get("permissions") or {})
    assert (wf["jobs"]["render"].get("permissions") or {}).get("actions") == "read"
    assert "actions" not in (wf["jobs"]["deploy"].get("permissions") or {})
    render = _step_index(job, "citypods build --phase render --no-refresh")
    deploy_job = wf["jobs"]["deploy"]
    deploy = _step_index(deploy_job, "actions/deploy-pages")
    assert render >= 0 and deploy >= 0, "render and deploy steps required"
    # Search builds in its own workflow (search.yml) so a 2h index build can't gate the publish.
    assert set(wf["jobs"]) == {"render", "deploy"}
    assert deploy_job["needs"] == "render"
    uses = " ".join(str(s.get("uses", "")) for s in deploy_job["steps"])
    # The Pages plumbing stays on deploy, not enrich.
    assert "actions/upload-pages-artifact" in uses and "actions/deploy-pages" in uses


def test_deploy_scopes_storage_secrets_to_render_step_only():
    """CR2-GH-16/MR-GH-02: B2/R2 secrets must not sit in job-level env where checkout/
    setup-python/cache/configure-pages/upload-pages-artifact/deploy-pages steps (none of which
    touch storage) can see them — only the render step (which pulls durable state) needs them."""
    wf, job = _job("deploy.yml")
    assert "env" not in job or not any(
        k.startswith(("B2_", "R2_", "CLOUDFLARE_")) for k in (job.get("env") or {})
    )
    render = next(
        s
        for s in job["steps"]
        if str(s.get("run", "")).startswith("citypods build --phase render --no-refresh")
    )
    env = render.get("env", {})
    for var in ("B2_ENDPOINT", "B2_KEY_ID", "B2_APP_KEY", "B2_BUCKET", "B2_PUBLIC_BASE_URL"):
        assert var in env, f"deploy.yml's render step is missing {var}"
    for var in ("CLOUDFLARE_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"):
        assert var in env, f"deploy.yml's render step is missing {var}"
    non_render_steps = [s for s in job["steps"] if s is not render]
    assert not any(
        k.startswith(("B2_", "R2_", "CLOUDFLARE_"))
        for s in non_render_steps
        for k in (s.get("env") or {})
    )


def test_deploy_job_has_a_timeout():
    # CR2-GH-16: a stalled render/deploy must not hold the `pages` concurrency slot for hours.
    _wf, job = _job("deploy.yml")
    assert job.get("timeout-minutes")


def test_deploy_resource_report_does_not_block_deploy_on_failure():
    # CR2-GH-15: a bug in the cosmetic resource-report generator must not block feed validation
    # or the deploy itself.
    _wf, job = _job("deploy.yml")
    report_step = next(s for s in job["steps"] if s.get("name") == "Resource report")
    assert report_step.get("continue-on-error") is True


def test_deploy_skips_docs_only_pushes_but_not_deploy_inputs():
    """Docs/review-only merges to main should not start the expensive Build & Deploy workflow.

    Keep the ignore list narrow: generated Pages output and build inputs must still trigger a
    deploy when they change.
    """
    wf, _ = _job("deploy.yml")
    push = _on(wf)["push"]
    ignored = set(push.get("paths-ignore", []))

    assert push.get("branches") == ["main"]
    assert {
        "review/**",
        "AGENTS.md",
        "ARCHITECTURE.md",
        "CHANGELOG.md",
        "CLAUDE.md",
        "README.md",
        "ROADMAP.md",
        "PLAN.md",
        "CONTRIBUTING.md",
        "MIGRATION.md",
        "SECURITY.md",
        "VISION.md",
        ".github/ADD_CITY.md",
        ".github/ISSUE_TEMPLATE/**",
        ".github/PULL_REQUEST_TEMPLATE.md",
    } <= ignored

    assert (
        not {
            "docs/**",
            "config/**",
            "templates/**",
            "citypods/**",
            "scripts/**",
            ".github/workflows/**",
        }
        & ignored
    )


def test_asr_bench_workflow_is_manual_serial_and_publishes_report():
    """H6a is a manual benchmark harness, not another scheduled production worker."""
    wf, job = _job("asr-bench.yml")
    triggers = _on(wf)
    assert set(triggers) == {"workflow_dispatch"}

    assert wf.get("permissions", {}).get("contents") == "read"
    assert wf.get("concurrency", {}).get("group") == "asr-bench"
    assert wf.get("concurrency", {}).get("cancel-in-progress") is False
    assert job.get("timeout-minutes") == 350

    inputs = _on(wf)["workflow_dispatch"]["inputs"]
    assert inputs["models"]["default"] == "large-v3-turbo,small.en,base.en"
    assert inputs["beam_sizes"]["default"] == "5,3,1"
    assert inputs["cpu_threads"]["default"] == "4,2,1"

    ffmpeg = next(s for s in job["steps"] if s.get("name") == "Install verified static ffmpeg")
    assert "scripts/install_static_ffmpeg.py" in ffmpeg["run"]
    whisper = next(s for s in job["steps"] if s.get("name") == "Prepare Whisper model")
    assert "scripts/prepare_whisper.py" in whisper["run"]
    assert whisper["if"] == "github.ref == 'refs/heads/main'"
    assert "HF_TOKEN" not in job.get("env", {})

    install = next(s for s in job["steps"] if s.get("name") == "Install")
    assert 'pip install -e ".[asr-bench,storage]"' in install["run"]
    assert job["steps"].index(whisper) > job["steps"].index(install)

    bench = next(s for s in job["steps"] if s.get("name") == "Run ASR benchmark")
    run = bench["run"]
    assert bench["env"]["ASR_MODEL_PATH"] == ""
    assert bench["env"]["HF_TOKEN"] == "${{ secrets.HF_TOKEN }}"
    assert "python -m citypods.cli asr-bench" in run
    assert '--beam-size "$beam"' in run
    assert 'timeout "${PROFILE_TIMEOUT_MINUTES}m"' in run
    assert "exactly three comma-separated values for max,med,min" in run
    assert 'cat "$log" >> "$GITHUB_STEP_SUMMARY"' in run

    assert _step_index(job, "actions/upload-artifact") > _step_index(
        job, "python -m citypods.cli asr-bench"
    )


def test_audit_workflow_pulls_canonical_state_not_a_borrowed_cache():
    """audit.yml must not rely on actions/cache's ``build-state-`` restore-key prefix: that
    prefix collides with audio.yml's per-shard caches (``build-state-audio-...``) and
    preview.yml's PR caches (``build-state-preview-...``), so a restore could land on a
    partial/unrelated snapshot and compare an EDL against a served-duration captured at a
    different point in the pipeline's history (the cause of GH#464-478/#490-491's false
    positives). The audit must instead pull the bucket's canonical state directly, same as
    deploy.yml/audio.yml already do, with actions/cache no longer in the picture at all."""
    wf, job = _job("audit.yml")

    assert not any("actions/cache" in str(s.get("uses", "")) for s in job["steps"]), (
        "audit.yml should pull state from the bucket, not restore an actions/cache blob"
    )

    install = next(s for s in job["steps"] if s.get("name") == "Install")
    assert 'pip install -e ".[storage]"' in install["run"]

    run_audit = next(s for s in job["steps"] if s.get("name") == "Run audit")
    env = run_audit.get("env", {})
    for var in ("B2_ENDPOINT", "B2_KEY_ID", "B2_APP_KEY", "B2_BUCKET", "B2_PUBLIC_BASE_URL"):
        assert var in env, f"audit.yml's Run audit step is missing {var} (needed for pull_state)"


def test_audit_workflow_exposes_guarded_timeline_repair_cohort_dispatch():
    wf, job = _job("audit.yml")
    inputs = _on(wf)["workflow_dispatch"]["inputs"]

    assert inputs["timeline_repair"]["type"] == "boolean"
    assert inputs["timeline_repair"]["default"] is False
    assert inputs["timeline_repair_min_delta"]["default"] == "1.0"
    assert inputs["timeline_repair_cohort"]["default"] == ""
    assert inputs["timeline_diagnostics"]["type"] == "boolean"
    assert inputs["timeline_diagnostics"]["default"] is False
    assert inputs["timeline_finding_min_delta"]["default"] == "1.0"

    audit_step = next(s for s in job["steps"] if s.get("name") == "Run audit")
    run = audit_step["run"]
    assert "timeline_diagnostics_requested=false" in run
    assert '"$TIMELINE_DIAGNOSTICS_INPUT" = "true"' in run
    assert "timeline_diagnostics_requested=true" in run
    assert 'if [ "$timeline_diagnostics_requested" = "true" ]; then' in run
    assert "--timeline-diagnostics audit-timeline-integrity.jsonl" in run
    assert "--timeline-finding-min-delta" in run
    assert "--persist-timeline-integrity" in run
    assert "--timeline-repair-min-delta" in run
    assert "--timeline-repair-cohort" in run
    assert '"$GIT_REF" != "refs/heads/main"' in run
    assert "timeline_repair_cohort is required" in run
    # Free-form string inputs must be passed via env, never inlined into `run:` shell text
    # (script-injection guard, same shape as the fixed CR2-GH-07/C1).
    assert "${{ inputs.timeline_repair_min_delta }}" not in run
    assert "${{ inputs.timeline_repair_cohort }}" not in run
    assert "${{ inputs.timeline_finding_min_delta }}" not in run
    step_env = audit_step["env"]
    assert step_env["TIMELINE_REPAIR_MIN_DELTA"] == "${{ inputs.timeline_repair_min_delta }}"
    assert step_env["TIMELINE_REPAIR_COHORT"] == "${{ inputs.timeline_repair_cohort }}"


def test_reset_backoff_workflow_exposes_targeted_hosted_filters():
    wf, job = _job("maintenance-resets.yml", "materialization")
    inputs = _on(wf)["workflow_dispatch"]["inputs"]

    assert inputs["provider"]["default"] == ""
    assert inputs["source"]["default"] == ""
    assert inputs["uid"]["default"] == ""
    assert inputs["error"]["default"] == ""
    assert inputs["include_hosted"]["type"] == "boolean"
    assert inputs["include_hosted"]["default"] is False
    assert inputs["apply"]["type"] == "boolean"
    assert inputs["apply"]["default"] is False

    reset_step = next(s for s in job["steps"] if s.get("name") == "Reset materialization")
    run = reset_step["run"]
    assert 'ARGS+=(--provider "$PROVIDER")' in run
    assert 'ARGS+=(--source "$SOURCE")' in run
    assert 'ARGS+=(--uid "$RECORD_UID")' in run
    assert 'ARGS+=(--error "$ERROR_CODE")' in run
    assert "ARGS+=(--include-hosted)" in run
    assert "ARGS+=(--apply)" in run
    assert '"$GIT_REF" != "refs/heads/main"' in run
    # bash's own readonly UID builtin would shadow an env var literally named UID (CR2-GH-06/C2).
    step_env = reset_step["env"]
    assert "UID" not in step_env
    assert step_env["RECORD_UID"] == "${{ inputs.uid }}"


@pytest.mark.parametrize(
    ("workflow", "expected_key"),
    [
        ("chapter-agenda.yml", "maintenance-leases/chapter-agenda.json"),
        ("chapter-locator.yml", "maintenance-leases/chapter-locator.json"),
    ],
)
def test_chapter_workflows_use_per_lane_maintenance_leases(workflow, expected_key):
    _wf, job = _job(workflow)
    step = next(s for s in job["steps"] if s.get("name") and "agenda" in s["name"].lower())
    env = step["env"]
    assert env["CITYPODS_MAINTENANCE_LEASE_KEY"] == expected_key
    assert "github.run_id" in env["CITYPODS_MAINTENANCE_LEASE_OWNER"]
    for name in (
        "CLOUDFLARE_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET",
    ):
        assert name in env


@pytest.mark.parametrize(
    ("workflow", "expected_group"),
    [
        ("chapter-agenda.yml", "chapter-agenda"),
        ("chapter-locator.yml", "chapter-locator"),
    ],
)
def test_chapter_workflows_have_independent_concurrency_groups(workflow, expected_group):
    wf, _job_obj = _job(workflow)
    assert wf["concurrency"] == {"group": expected_group, "cancel-in-progress": False}


@pytest.mark.parametrize(
    ("workflow", "job_name"),
    [("chapter-agenda.yml", "extract"), ("chapter-locator.yml", "locate")],
)
def test_chapter_workflows_wire_graceful_yield(workflow, job_name):
    """Chapter producers also use the bounded StopSignal path, so they need Actions API access
    to yield when a newer run is queued instead of waiting for the full wall-clock window."""
    wf, job = _job(workflow, job_name)
    assert wf["permissions"] == {"contents": "read", "actions": "read", "issues": "write"}
    step = next(s for s in job["steps"] if "enrich --lane" in str(s.get("run", "")))
    assert step["env"]["GITHUB_TOKEN"] == "${{ github.token }}"


def test_chapter_workflows_use_alternating_two_hour_schedules():
    agenda, _agenda_job = _job("chapter-agenda.yml")
    locator, _locator_job = _job("chapter-locator.yml")

    assert _on(agenda)["schedule"] == [{"cron": "06 */2 * * *"}]
    assert _on(locator)["schedule"] == [{"cron": "17 1-23/2 * * *"}]


def test_moments_workflow_is_bounded_and_uses_v2_dispatch():
    wf, job = _job("moments.yml", job_name="moments")
    step = next(
        item
        for item in job["steps"]
        if item.get("name") == "Produce bounded R6 moment candidates and judge assessments"
    )

    # One regular two-hourly fallback slot (review/58 section 12.1), not nine irregular crons.
    assert [item["cron"] for item in _on(wf)["schedule"]] == ["28 1-23/2 * * *"]
    assert _on(wf)["repository_dispatch"] == {"types": ["moments"]}
    assert wf["permissions"] == {"contents": "read", "actions": "read", "issues": "write"}
    assert wf["concurrency"] == {
        "group": "r7-speaker-evaluation-state",
        "cancel-in-progress": False,
    }
    assert job["timeout-minutes"] == 180
    assert "python -m citypods.cli enrich --lane moments" in step["run"]
    assert step["env"]["CITYPODS_MOMENTS_SPLIT"] == "1"
    assert "CITYPODS_MOMENTS_FIT_SMALLEST" not in step["env"]
    assert "video" in next(item for item in job["steps"] if item.get("name") == "Install")["run"]
    for name in ("LLM_DISPATCH_V2_URL", "LLM_DISPATCH_V2_AUTH_TOKEN", "B2_ENDPOINT"):
        assert step["env"][name] == f"${{{{ secrets.{name} }}}}"


def test_duration_normalize_workflow_is_manual_bounded_and_archived():
    wf, job = _job("duration-normalize.yml")
    assert set(_on(wf)) == {"workflow_dispatch"}
    inputs = _on(wf)["workflow_dispatch"]["inputs"]

    assert inputs["source"]["default"] == ""
    assert inputs["uid"]["default"] == ""
    assert inputs["max_items"]["default"] == "200"
    assert inputs["probe_existing"]["type"] == "boolean"
    assert inputs["probe_existing"]["default"] is True
    assert inputs["apply"]["type"] == "boolean"
    assert inputs["apply"]["default"] is False
    assert wf["permissions"] == {"contents": "read"}
    assert wf["concurrency"]["group"] == "audio"
    assert wf["concurrency"]["cancel-in-progress"] is False
    assert "FFMPEG_SHA256" not in job["env"]

    normalize_step = next(s for s in job["steps"] if s.get("name") == "Normalize durations")
    run = normalize_step["run"]
    assert 'ARGS=(--max-items "$MAX_ITEMS")' in run
    assert 'ARGS+=(--source "$SOURCE")' in run
    assert 'ARGS+=(--uid "$RECORD_UID")' in run
    assert "ARGS+=(--no-probe-existing)" in run
    assert "ARGS+=(--apply)" in run
    assert 'ARGS+=(--ffmpeg-binary "${FFMPEG_DIR}/bin/ffmpeg")' in run
    assert "python scripts/normalize_durations.py" in run
    assert '"$GIT_REF" != "refs/heads/main"' in run
    # bash's own readonly UID builtin would shadow an env var literally named UID.
    step_env = normalize_step["env"]
    assert "UID" not in step_env
    assert step_env["RECORD_UID"] == "${{ inputs.uid }}"

    install = next(s for s in job["steps"] if s.get("name") == "Install pinned ffmpeg")
    # Self-built ffmpeg vendored to our own B2 bucket, not fetched from an upstream/mirror host
    # (review/22). The single pin lives in constraints/ffmpeg.env, loaded via the shared helper.
    assert install["env"]["B2_PUBLIC_BASE_URL"] == "${{ secrets.B2_PUBLIC_BASE_URL }}"
    assert _FFMPEG_PIN_HELPER in install["run"]
    assert "python scripts/install_static_ffmpeg.py" in install["run"]
    assert '--sha256 "${FFMPEG_SHA256}"' in install["run"]
    assert '"${FFMPEG_DIR}/bin/ffprobe" -version >/dev/null' in install["run"]
    assert "install_ffmpeg_libs.sh" not in install["run"]

    upload = next(step for step in job["steps"] if "upload-artifact" in step.get("uses", ""))
    assert upload["if"] == "always()"
    assert "duration-normalize/normalize.jsonl" in upload["with"]["path"]
    assert "duration-normalize/summary.json" in upload["with"]["path"]


def _run_reset_materialization(tmp_path, **env):
    """Run the workflow's shell with a stand-in `python` that records the command it was given."""
    _wf, job = _job("maintenance-resets.yml", "materialization")
    step = next(s for s in job["steps"] if s.get("name") == "Reset materialization")
    calls = tmp_path / "calls"
    (tmp_path / "python").write_text(f'#!/bin/sh\necho "$@" > "{calls}"\n')
    (tmp_path / "python").chmod(0o755)
    base = dict.fromkeys(step["env"], "")
    base |= {"MODE": "backoff", "GIT_REF": "refs/heads/main", "PATH": f"{tmp_path}:/usr/bin:/bin"}
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]], env=base | env, capture_output=True, text=True
    )
    return result.returncode, calls.read_text().split() if calls.exists() else None


@pytest.mark.parametrize(
    ("env", "command"),
    [
        ({"RECORD_UID": "abc"}, ["scripts/reset_materialize_backoff.py", "--uid", "abc"]),
        (
            {"MODE": "run", "RUN_ID": "12", "DELETE_OBJECTS_INPUT": "true", "APPLY_INPUT": "true"},
            ["scripts/clear_run_materializations.py", "12", "--delete-objects", "--apply"],
        ),
    ],
)
def test_reset_materialization_runs_the_script_for_its_mode(tmp_path, env, command):
    assert _run_reset_materialization(tmp_path, **env) == (0, command)


@pytest.mark.parametrize(
    "env",
    [
        {"RUN_ID": "12"},
        {"DELETE_OBJECTS_INPUT": "true"},
        {"MODE": "run"},
        {"MODE": "run", "RUN_ID": "12; id"},
        {"MODE": "run", "RUN_ID": "12", "SOURCE": "abc"},
        {"MODE": "run", "RUN_ID": "12", "INCLUDE_HOSTED_INPUT": "true"},
        {"APPLY_INPUT": "true", "GIT_REF": "refs/heads/feat/x"},
    ],
)
def test_reset_materialization_refuses_before_touching_state(tmp_path, env):
    assert _run_reset_materialization(tmp_path, **env) == (1, None)


def test_reset_materialization_never_interpolates_inputs_into_shell_text():
    """CR2-GH-07/C1: `run_id` and the filters are free-form dispatch inputs."""
    wf, job = _job("maintenance-resets.yml", "materialization")
    step = next(s for s in job["steps"] if s.get("name") == "Reset materialization")
    assert "${{" not in step["run"]
    assert step["env"]["RUN_ID"] == "${{ inputs.run_id }}"
    assert _on(wf)["workflow_dispatch"]["inputs"]["operation"]["options"] == [
        "backoff",
        "run",
        "failures",
        "agenda-jobs",
    ]


def _run_reset_check(**env):
    _wf, job = _job("maintenance-resets.yml", "check")
    step = job["steps"][0]
    base = dict.fromkeys(step["env"], "") | {
        "RECORD_FLAGS": "false",
        "FAILURE_FLAGS": "false",
        "FAILURE_SCOPE": "tag exhausted,structural_blocked 7 8",
        "AGENDA_SCOPE": "chapter-agenda 24 25000 100",
    }
    return subprocess.run(["bash", "-e", "-c", step["run"]], env=base | env).returncode


@pytest.mark.parametrize(
    ("env", "code"),
    [
        ({"OPERATION": "backoff", "RECORD_FILTERS": "abc"}, 0),
        ({"OPERATION": "failures", "FAILURE_FILTERS": "abc"}, 0),
        ({"OPERATION": "agenda-jobs"}, 0),
        ({"OPERATION": "backoff", "FAILURE_FILTERS": "abc"}, 1),
        ({"OPERATION": "failures", "RECORD_FILTERS": "abc"}, 1),
        ({"OPERATION": "failures", "RECORD_FLAGS": "true"}, 1),
        ({"OPERATION": "agenda-jobs", "FAILURE_FLAGS": "true"}, 1),
        ({"OPERATION": "backoff", "FAILURE_SCOPE": "tag exhausted,structural_blocked 1 8"}, 1),
        ({"OPERATION": "failures", "AGENDA_SCOPE": "any 24 25000 100"}, 1),
        ({"OPERATION": "failures", "FAILURE_SCOPE": "all exhausted 0 8"}, 0),
    ],
)
def test_maintenance_resets_refuses_another_operations_inputs(env, code):
    assert _run_reset_check(**env) == code


def test_maintenance_resets_check_knows_every_form_default():
    wf, job = _job("maintenance-resets.yml", "check")
    inputs = _on(wf)["workflow_dispatch"]["inputs"]
    run = job["steps"][0]["run"]
    for names in (
        ("task", "status", "days", "read_concurrency"),
        ("lane", "older_than_hours", "max_row_writes", "run_time_budget_minutes"),
    ):
        assert '"' + " ".join(str(inputs[name]["default"]) for name in names) + '"' in run


def test_maintenance_resets_keeps_each_jobs_lock_and_checks_inputs_first():
    wf, _ = _job("maintenance-resets.yml", "check")
    groups = {
        name: job["concurrency"]["group"]
        for name, job in wf["jobs"].items()
        if "concurrency" in job
    }
    assert groups == {
        "materialization": "audio",
        "failures": "llm-deferred-failures",
        "agenda-jobs": "llm-deferred-maintenance",
    }
    assert all(wf["jobs"][name]["needs"] == "check" for name in groups)


def test_reclaim_transcript_workflow_guards_write_to_main():
    wf, job = _job("reclaim-transcript.yml")
    step = next(s for s in job["steps"] if s.get("name") == "Run transcript recovery")
    run = step["run"]
    assert step["env"]["GIT_REF"] == "${{ github.ref }}"
    assert '"$GIT_REF" != "refs/heads/main"' in run
    assert "args+=(--write)" in run
    inputs = _on(wf)["workflow_dispatch"]["inputs"]
    assert inputs["operation"]["type"] == "choice"
    assert inputs["operation"]["default"] == "reclaim-transcript"
    assert inputs["operation"]["options"] == ["reclaim-transcript", "requeue-failed-work-leases"]
    assert "llm_model_prefix" not in inputs
    assert "legacy_created_before" not in inputs
    assert inputs["source_key"]["required"] is False
    assert inputs["episode_uid"]["required"] is False
    assert inputs["work_class"]["default"] == "provider-transcript-align"
    assert 'python -m citypods.cli compute requeue-failed-work-leases "${args[@]}"' in run
    assert "R2_RECLAIM_ACCESS_KEY" not in step["env"]
    assert "llm-dispatch" not in run
    assert '"$GIT_REF" != "refs/heads/main"' in run
    assert "source_key and episode_uid are required" in run
    assert job["env"]["AUDIO_STORAGE_BACKEND"] == "routing"
    assert set(_on(wf)) == {"workflow_dispatch"}


def test_no_workflow_inlines_a_free_form_dispatch_input_in_run_text():
    """Generalizes MR-GH-04's ask: broaden the injection guard beyond a single regex for one
    action, to any workflow_dispatch `type: string` (or untyped, which defaults to string) input
    interpolated directly into `run:` shell text rather than passed through `env:`. GitHub
    template-expands `${{ }}` before the shell ever runs, so a free-form string spliced straight
    into script text is a script-injection shape (the same one CR2-GH-07/C1 fixed); `boolean`/
    `number`/`choice` inputs are GitHub-validated and excluded since they can't carry shell
    metacharacters.
    """
    offenders = []
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        wf = yaml.safe_load(workflow.read_text())
        dispatch = (_on(wf) or {}).get("workflow_dispatch") or {}
        string_inputs = {
            name
            for name, spec in (dispatch.get("inputs") or {}).items()
            if (spec or {}).get("type", "string") == "string"
        }
        if not string_inputs:
            continue
        for job_name, job in (wf.get("jobs") or {}).items():
            for step in job.get("steps", []):
                run_text = str(step.get("run", ""))
                for name in string_inputs:
                    # Matches both `inputs.<name>` and the older `github.event.inputs.<name>` form.
                    if re.search(rf"\binputs\.{re.escape(name)}\b", run_text):
                        offenders.append(f"{workflow.name}:{job_name}: inputs.{name}")
    assert not offenders, "free-form string input inlined in run: shell text:\n" + "\n".join(
        offenders
    )


def test_contracts_wait_loop_polls_both_audio_and_granicus_probe():
    # CR2-GH-19: granicus-probe.yml shares audio.yml's `group: audio` concurrency slot, so a wait
    # loop that only checks audio.yml can proceed to probe Granicus while granicus-probe.yml is
    # actively running — the exact 403-storm scenario this gate exists to prevent.
    _wf, job = _job("contracts.yml")
    wait_step = next(
        s for s in job["steps"] if s.get("name") == "Wait for active audio runs to finish"
    )
    run = wait_step["run"]
    assert "audio.yml granicus-probe.yml" in run or (
        "audio.yml" in run and "granicus-probe.yml" in run
    )


def test_contracts_wait_loop_does_not_merge_stderr_into_the_json_comparison():
    # CR2-GH-18: `2>&1` would merge stderr into the captured value, so a successful call that
    # also emits an incidental stderr warning could corrupt the "[]" comparison.
    _wf, job = _job("contracts.yml")
    wait_step = next(
        s for s in job["steps"] if s.get("name") == "Wait for active audio runs to finish"
    )
    run = wait_step["run"]
    assert "2>&1" not in run


def test_contracts_workflow_installs_dev_dependencies_with_dev_constraints():
    # contracts.yml probes AI Gateway custom-provider routing via `pytest`, so it requires
    # pytest (part of the `dev` extra) pinned via `constraints/dev.txt`.
    _wf, job = _job("contracts.yml")
    install_step = next(s for s in job["steps"] if s.get("name") == "Install")
    run = install_step["run"]
    assert 'pip install -e ".[dev]" -c constraints/dev.txt' in run


# Every provider API key any route can be dispatched with. Derived from the compiled catalog
# rather than hand-listed, so a provider added to config/provider_limits.yml (e.g. #1223/#1135's
# SambaNova, SiliconFlow, Kilo, OpenRouter, and the Gemini secondary account) is covered
# automatically instead of silently bypassing the gateway-auth assertion below.
_DIRECT_PROVIDER_KEYS = frozenset(
    route.api_key_env for route in ROUTE_REGISTRY.values() if route.api_key_env
)


def _direct_llm_steps() -> list[tuple[str, dict]]:
    found = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        wf = yaml.safe_load(path.read_text())
        for job in (wf.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                env = step.get("env") or {}
                if any(key in env for key in _DIRECT_PROVIDER_KEYS):
                    found.append((path.name, step))
    return found


def test_direct_llm_steps_that_reach_the_gateway_can_authenticate_to_it():
    """A step routed through the AI Gateway must carry the token the gateway may require.

    `citypods.compute.llm` routes direct calls via the gateway whenever `CLOUDFLARE_ACCOUNT_ID`
    is present (the `LLM_AI_GATEWAY=0` kill switch aside). That account id is set in nearly every
    workflow for R2, so a step that gained provider keys without `AI_GATEWAY_AUTH_TOKEN` would
    silently start failing against an authenticated gateway.
    """
    steps = _direct_llm_steps()
    assert steps, "expected at least one direct-provider LLM step"
    missing = [
        f"{name}: {step.get('name', '<unnamed>')}"
        for name, step in steps
        if "CLOUDFLARE_ACCOUNT_ID" in (step.get("env") or {})
        and "AI_GATEWAY_AUTH_TOKEN" not in (step.get("env") or {})
    ]
    assert missing == []


def test_remedy_has_direct_diagnostics_verification_tools_and_bounded_fallback():
    import subprocess

    workflow, job = _job("remedy-unexpected-bodies.yml", "remedy")
    assert job["timeout-minutes"] < 60
    install = next(s for s in job["steps"] if s.get("name") == "Install")
    assert ".[dev,storage,wer,llm]" in install["run"]
    assert "constraints/dev.txt" in install["run"]
    assert "constraints/chapter-research.txt" in install["run"]
    classify = next(s for s in job["steps"] if s.get("id") == "classify")
    assert classify["env"]["LLM_SAFE_DIAGNOSTICS"] == "1"
    # Classification is queued on the Worker's interactive lane (#2249), not called directly.
    assert "LLM_DISPATCH_V2_URL" in classify["env"]
    assert "LLM_DISPATCH_V2_AUTH_TOKEN" in classify["env"]
    assert "timeout --signal=TERM" in classify["run"]
    fallback = next(
        s for s in job["steps"] if s.get("name") == "Report interrupted or failed execution"
    )
    assert "always()" in fallback["if"]
    assert "remedy-comment-posted" in fallback["run"]
    subprocess.run(["bash", "-n"], input=fallback["run"], text=True, check=True)


def test_llm_rate_probe_workflow_contract():
    """Static contract test for llm-rate-probe.yml per review/45 §20.10."""
    wf, job = _job("llm-rate-probe.yml", "probe")
    assert wf["permissions"] == {"contents": "read"}
    assert job["timeout-minutes"] == 240
    assert wf.get("concurrency", {}).get("group") == "llm-rate-probe"

    for step in job["steps"]:
        uses = step.get("uses", "")
        if uses:
            assert _PINNED_SHA.search(uses), f"Unpinned action: {uses}"


def test_llm_rate_probe_workflow_passes_inputs_as_single_arguments():
    """A dispatch input must never be able to add CLI arguments (e.g. `1000000 --apply`)."""
    _wf, job = _job("llm-rate-probe.yml", "probe")
    script = next(step["run"] for step in job["steps"] if "llm_rate_probe" in step.get("run", ""))
    assert 'ARGS=""' not in script and 'ARGS="$ARGS' not in script
    assert "ARGS=()" in script
    assert '"${ARGS[@]}"' in script
    assert '--route "$INPUT_ROUTE"' in script
    assert '--max-search-tokens "$INPUT_MAX_SEARCH_TOKENS"' in script


def test_deferred_llm_producers_run_at_least_three_times_daily():
    """Producer cadence must give each production deferred lane repeated quota opportunities."""
    expected_minimums = {
        "chapter-agenda.yml": 3,
        "chapter-locator.yml": 3,
        "tag.yml": 3,
        "moments.yml": 3,
        "llm-deferred-sweep.yml": 3,
    }

    def daily_occurrences(cron: str) -> int:
        hours = cron.split()[1]
        if hours == "*":
            return 24
        if hours.startswith("*/"):
            return 24 // int(hours[2:])
        total = 0
        for value in hours.split(","):
            if "-" in value:
                span, _, raw_step = value.partition("/")
                start, end = (int(part) for part in span.split("-"))
                total += ((end - start) // int(raw_step or "1")) + 1
            else:
                total += 1
        return total

    for workflow, minimum in expected_minimums.items():
        schedules = _on(yaml.safe_load((WORKFLOWS / workflow).read_text())).get("schedule", [])
        occurrences = sum(daily_occurrences(item["cron"]) for item in schedules)
        assert occurrences >= minimum, f"{workflow} has only {occurrences} daily runs"


def test_chapter_locator_stop_budget_fires_before_the_step_timeout_with_push_margin():
    """review/58 B5: a 38m step timeout killed a lane whose own stop budget is 204m. The code's
    stop() must fire first, leaving room for the 7 to 8 minute state push and reconcile."""
    site = WORKFLOWS.parents[1] / "config" / "site_config.yml"
    defaults = yaml.safe_load(site.read_text())["defaults"]
    # run.py falls back to 240 when chapter_run_time_budget_minutes is unset.
    stop_budget = float(defaults.get("chapter_run_time_budget_minutes", 240)) * float(
        defaults["budget_safety"]
    )
    _wf, job = _job("chapter-locator.yml", "locate")
    step = next(s for s in job["steps"] if "enrich --lane chapter-locator" in s.get("run", ""))
    assert stop_budget + 15 <= step["timeout-minutes"] < job["timeout-minutes"]


def test_tag_workflow_runs_every_two_hours():
    wf, _job_ = _job("tag.yml", "tag")
    crons = [item["cron"] for item in _on(wf)["schedule"]]
    assert crons == ["19 */2 * * *"]
    tag = next(entry for entry in _PRODUCER_TRIGGERS if entry["workflow"] == "tag.yml")
    assert (tag["every_n_hours"], tag["minute"], tag["schedule_guard_minutes"]) == (2, 14, 90)


def test_llm_deferred_sweep_is_hourly_with_a_45_minute_budget():
    """Review/58 WP5: hourly collection, never overlapping, stopping cleanly inside 45 minutes."""
    wf, job = _job("llm-deferred-sweep.yml", "sweep")
    crons = [item["cron"] for item in _on(wf)["schedule"]]
    assert len(crons) == 1
    minute, *rest = crons[0].split()
    assert rest == ["*", "*", "*", "*"], "sweep must run every hour"
    for path in WORKFLOWS.glob("*.yml"):
        if path.name == "llm-deferred-sweep.yml":
            continue
        for item in _on(yaml.safe_load(path.read_text())).get("schedule", []):
            assert item["cron"].split()[0] != minute, f"{path.name} shares minute {minute}"
    assert wf["concurrency"] == {"group": "llm-deferred-sweep", "cancel-in-progress": False}
    assert job["timeout-minutes"] == 45
    step = next(s for s in job["steps"] if "llm_deferred_sweep.py" in s.get("run", ""))
    assert step["timeout-minutes"] == 41
    match = re.search(r"--run-time-budget-minutes (\d+)", step["run"])
    assert match is not None
    budget = float(match.group(1))
    assert budget == 32
    # Deadline checks run between chunks: keep room for an in-flight chunk and the final index
    # writes so the step is never killed mid-write.
    assert step["timeout-minutes"] - budget >= 8
    assert budget < step["timeout-minutes"] < job["timeout-minutes"]


def test_stuck_chapter_agenda_workflow_is_dry_run_by_default():
    wf, job = _job("maintenance-resets.yml", "agenda-jobs")
    assert job["timeout-minutes"] == 120
    inputs = _on(wf)["workflow_dispatch"]["inputs"]
    assert inputs["apply"]["type"] == "boolean"
    assert inputs["apply"]["default"] is False
    assert inputs["older_than_hours"]["default"] == 24
    assert inputs["max_row_writes"]["default"] == 25000
    step = next(
        item
        for item in job["steps"]
        if item.get("name") == "Classify and optionally supersede stale chapter-agenda handles"
    )
    assert step["timeout-minutes"] == 110
    assert "args=(--dry-run)" in step["run"]
    assert "args=(--apply)" in step["run"]
    assert '--max-row-writes "$MAX_ROW_WRITES"' in step["run"]
    assert step["env"]["MAX_ROW_WRITES"] == "${{ inputs.max_row_writes }}"
    assert '"$GIT_REF" != "refs/heads/main"' in step["run"]
    assert step["env"]["LLM_DISPATCH_V2_AUTH_TOKEN"] == "${{ secrets.LLM_DISPATCH_V2_AUTH_TOKEN }}"


def test_deferred_full_prune_workflow_runs_weekly_and_is_main_only():
    wf, job = _job("llm-deferred-full-prune.yml", "prune")
    schedules = _on(wf)["schedule"]
    assert schedules == [{"cron": "14 4 * * 0"}]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["timeout-minutes"] == 180
    step = next(item for item in job["steps"] if "purge" in item.get("name", "").lower())
    assert step["timeout-minutes"] == 165
    assert "--full-prune-only" in step["run"]
    assert "--run-time-budget-minutes 120" in step["run"]
    # The one-purpose purge is opt-in per dispatch and dry unless purge_apply is ticked: it deletes
    # pending records that no Worker owns, which is not something a scheduled run may do.
    inputs = _on(wf)["workflow_dispatch"]["inputs"]
    assert inputs["purge_purpose"]["default"] == ""
    assert inputs["purge_apply"]["default"] is False
    assert step["env"]["PURGE_PURPOSE"] == "${{ inputs.purge_purpose }}"
    assert step["env"]["PURGE_APPLY"] == "${{ inputs.purge_apply }}"
    assert "--purge-apply" in step["run"]


def test_provider_catalog_reconcile_is_issue_only_paused_and_keyed_from_config():
    """review/48 Slice 1: observe/propose only, and every configured route can be health-checked.

    The key secrets are derived from config/provider_limits.yml, so adding a provider or account
    without wiring its key here fails CI instead of silently skipping that route's health check.
    """
    wf, job = _job("provider-catalog-reconcile.yml", "reconcile")
    assert wf["permissions"] == {}
    assert job["permissions"] == {"contents": "read", "issues": "write", "actions": "read"}
    crons = {entry["cron"] for entry in _on(wf)["schedule"]}
    assert crons == {"07 10 * * 1", "27 8 * * *"}
    step = job["steps"][_step_index(job, "reconcile_provider_routes.py")]
    assert "--sync-issues" in step["run"] and "--due-only" in step["run"]
    assert "--apply" not in step["run"] and "--open-pr" not in step["run"]
    env = step["env"]
    for name in (
        "LLM_DISPATCH_V2_URL",
        "LLM_DISPATCH_V2_AUTH_TOKEN",
        "ARTIFICIAL_ANALYSIS_API_KEY",
    ):
        assert env.get(name) == f"${{{{ secrets.{name} }}}}"
    limits = yaml.safe_load((REPO_ROOT / "config" / "provider_limits.yml").read_text())
    # The planner health-checks the first unpaused route per (provider, upstream model), with that
    # route's own account key; catalogs and candidates use each provider's first account.
    needed = {
        cfg["accounts"][0]["api_key_env"]
        for cfg in limits["providers"].values()
        if cfg.get("accounts")
    }
    seen = set()
    for route in limits["routes"]:
        key = (route["provider"], route["upstream_model"])
        if route.get("rpd") == 0 or key in seen:
            continue
        seen.add(key)
        accounts = limits["providers"][route["provider"]].get("accounts") or []
        needed |= {a["api_key_env"] for a in accounts if a["id"] == route.get("account_id")}
    for name in sorted(needed):
        assert env.get(name) == f"${{{{ secrets.{name} }}}}", name


def test_new_route_discovery_requires_one_explicit_manual_candidate():
    wf, job = _job("provider-catalog-reconcile.yml", "reconcile")
    inputs = _on(wf)["workflow_dispatch"]["inputs"]
    assert inputs["discovery_enabled"]["default"] is False
    assert inputs["discovery_candidate"]["default"] == ""
    assert inputs["discovery_axis"]["default"] == "all"
    assert inputs["discovery_axis"]["options"] == ["all", "input", "output"]
    step = next(s for s in job["steps"] if s.get("name") == "Reconcile provider catalogs")
    assert step["env"]["DISCOVERY_CANDIDATE"] == "${{ inputs.discovery_candidate }}"
    assert step["env"]["DISCOVERY_AXIS"] == "${{ inputs.discovery_axis }}"
    run = step["run"]
    assert "Manual discovery requires discovery_candidate=provider/model" in run
    assert 'args+=(--discovery-candidate "$DISCOVERY_CANDIDATE")' in run
    assert 'args+=(--discovery-axis "$DISCOVERY_AXIS")' in run
    assert (
        "DISCOVERY_SCHEDULED_ENABLED = True"
        in (REPO_ROOT / "citypods" / "provider_catalog" / "reconcile.py").read_text()
    )


def test_contracts_probe_artificial_analysis_with_production_secret():
    _wf, job = _job("contracts.yml", "artificial-analysis")
    assert job["permissions"] == {"contents": "read"}
    assert not job.get("needs"), "Quality contract must run independently of media probes"
    step = next(
        s for s in job["steps"] if s.get("name") == "Probe Artificial Analysis quality catalog"
    )
    assert step["env"]["ARTIFICIAL_ANALYSIS_API_KEY"] == (
        "${{ secrets.ARTIFICIAL_ANALYSIS_API_KEY }}"
    )
    assert "tests/live/test_artificial_analysis_contract.py -m live" in step["run"]
    assert not step.get("continue-on-error")
    assert not job.get("continue-on-error")


@pytest.mark.parametrize(
    ("workflow_file", "job_name", "step_name", "job_timeout", "step_timeout"),
    [
        ("tag.yml", "tag", "Produce bounded LLM topic-tag candidates", 180, 165),
        (
            "moments.yml",
            "moments",
            "Produce bounded R6 moment candidates and judge assessments",
            180,
            165,
        ),
        ("chapter-agenda.yml", "extract", "Extract agenda candidates", 240, 225),
        (
            "chapter-locator.yml",
            "locate",
            "Locate agenda candidates in complete transcripts",
            240,
            225,
        ),
        ("r7-diarization.yml", "diarize", "Diarize Denton pilot meetings", 330, 325),
        ("audio.yml", "audio", "Audio (shard ${{ matrix.shard }}/4)", 360, 330),
        (
            "llm-deferred-sweep.yml",
            "sweep",
            "Reconcile pending deferred/dispatched LLM requests",
            45,
            41,
        ),
        (
            "asr.yml",
            "asr",
            "${{ matrix.lane }} worker ${{ matrix.slot }}/${{ matrix.workers }}",
            360,
            330,
        ),
        (
            "asr.yml",
            "reconcile",
            "Rebuild work index + reconcile dispatch leases + free-tier budget",
            60,
            50,
        ),
    ],
)
def test_workflow_step_level_timeouts_and_ordering(
    workflow_file: str, job_name: str, step_name: str, job_timeout: int, step_timeout: int
):
    """Review/45 Initiative 6: All primary long-running steps have step-level timeouts.

    Invariant: in-process cutoff < in-process backstop < step timeout < job timeout.
    This guarantees that steps fail visibly (red) instead of the entire run being
    cancelled (grey), allowing trailing post-processing and reporting steps to execute.
    """
    _wf, job = _job(workflow_file, job_name)
    actual_job_timeout = job.get("timeout-minutes")
    assert actual_job_timeout == job_timeout, (
        f"{workflow_file} :: {job_name} job timeout is {actual_job_timeout}, expected {job_timeout}"
    )
    step = next((s for s in job["steps"] if s.get("name") == step_name), None)
    assert step is not None, f"Step {step_name!r} not found in {workflow_file} :: {job_name}"
    actual_step_timeout = step.get("timeout-minutes")
    assert actual_step_timeout == step_timeout, (
        f"{workflow_file} :: {job_name} :: {step_name} step timeout is {actual_step_timeout}, "
        f"expected {step_timeout}"
    )
    assert step["timeout-minutes"] < job["timeout-minutes"]


def test_provider_catalog_commands_use_trusted_base_permissions_and_shared_lock():
    wf, job = _job("commands.yml", "catalog-apply")
    observe, _ = _job("provider-catalog-reconcile.yml", "reconcile")
    assert _on(wf)["issue_comment"]["types"] == ["created"]
    assert wf["permissions"] == {}
    assert job["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "issues": "write",
        "actions": "read",
    }
    # The same writer lock as the reconciliation; only real writers take it (see
    # test_only_real_writers_share_the_provider_catalog_writer_lock).
    assert wf["concurrency"]["cancel-in-progress"] == observe["concurrency"]["cancel-in-progress"]
    assert f"'{observe['concurrency']['group']}'" in wf["concurrency"]["group"]
    condition = job["if"]
    assert "pull_request == null" in condition and "body == '/apply'" in condition
    assert "author_association" in condition
    checkout = job["steps"][0]
    assert checkout["with"] == {"ref": "main", "persist-credentials": False, "fetch-depth": 0}
    step = job["steps"][_step_index(job, "provider_catalog_commands.py")]
    assert "collaborators/$ACTOR/permission" in step["run"]
    assert "--body-file provider-catalog-command.md" in step["run"]
    assert "jq -e '.retry_receipt'" not in step["run"]
    assert "github.event.comment.body" not in step["run"]
    assert all("${{ github.event" not in s.get("run", "") for s in job["steps"])
    for provider in yaml.safe_load((REPO_ROOT / "config/provider_limits.yml").read_text())[
        "providers"
    ].values():
        for account in provider.get("accounts", [])[:1]:
            name = account["api_key_env"]
            assert step["env"].get(name) == f"${{{{ secrets.{name} }}}}"


def test_rate_consumer_uses_trusted_main_and_read_only_artifacts_without_provider_secrets():
    wf, job = _job("provider-catalog-automation.yml", "catalog-limits")
    assert _on(wf)["workflow_run"] == {
        "workflows": ["Provider catalog reconciliation"],
        "types": ["completed"],
    }
    assert job["permissions"] == {"contents": "write", "pull-requests": "write", "actions": "read"}
    assert job["steps"][0]["with"] == {
        "ref": "main",
        "fetch-depth": 0,
        "persist-credentials": False,
    }
    assert "head_repository.full_name == github.repository" in job["if"]
    assert "conclusion == 'success'" in job["if"] and "event == 'schedule'" in job["if"]
    assert "--automatic-limits" in job["steps"][-1]["run"]
    assert "secrets." not in str(job)
    assert "download-artifact" not in str(job)  # script verifies bounded data; never executes it
    _, producer = _job("provider-catalog-reconcile.yml", "reconcile")
    upload = next(
        step for step in producer["steps"] if step.get("name") == "Retain scoped rate evidence"
    )
    assert upload["with"]["retention-days"] == 90
    assert upload["with"]["name"] == "provider-catalog-rate-evidence-${{ github.run_id }}"


def test_manual_dispatch_can_repeat_the_daily_incremental_run():
    producer, job = _job("provider-catalog-reconcile.yml", "reconcile")
    inputs = producer[True]["workflow_dispatch"]["inputs"]
    assert inputs["incremental"]["type"] == "boolean" and inputs["incremental"]["default"] is False
    step = next(s for s in job["steps"] if s.get("name") == "Reconcile provider catalogs")
    assert "inputs.incremental == true" in step["env"]["DUE_ONLY"]
    assert "inputs.incremental == true" in step["env"]["INCREMENTAL"]
    assert "'27 8 * * *'" in step["env"]["INCREMENTAL"]
    assert 'if [ "$INCREMENTAL" = "true" ]' in step["run"] and "--incremental" in step["run"]
    # The incremental run measures candidates, so it needs the evidence path and a long timeout.
    assert "--discovery-evidence" in step["run"].split('elif [ "$INCREMENTAL" = "true" ]')[1][:200]
    assert "'27 8 * * *' && 180" in job["timeout-minutes"]
    assert "inputs.incremental == true && 180" in job["timeout-minutes"]


def test_route_removals_run_only_after_weekly_full_reconcile_under_writer_lock():
    producer, _ = _job("provider-catalog-reconcile.yml", "reconcile")
    workflow, job = _job("provider-catalog-automation.yml", "catalog-retirements")
    assert "weekly-full" in producer["run-name"]
    assert "daily-incremental" in producer["run-name"]
    assert job["needs"] == "catalog-limits"
    assert "always()" in job["if"]
    assert "workflow_run.path == '.github/workflows/provider-catalog-reconcile.yml'" in job["if"]
    assert "display_title == 'Provider catalog reconciliation (weekly-full)'" in job["if"]
    assert "display_title == 'Provider catalog reconciliation (daily-incremental)'" in job["if"]
    assert "head_repository.full_name == github.repository" in job["if"]
    assert "conclusion == 'success'" in job["if"] and "event == 'schedule'" in job["if"]
    assert job["permissions"] == {"contents": "write", "pull-requests": "write", "actions": "read"}
    # The reconciliation's writer lock; the commands workflow lets only real writers take it.
    assert (
        workflow["concurrency"]["cancel-in-progress"]
        == producer["concurrency"]["cancel-in-progress"]
    )
    assert f"'{producer['concurrency']['group']}'" in workflow["concurrency"]["group"]
    assert "--automatic-retirements" in job["steps"][-1]["run"]
    assert job["timeout-minutes"] == 120
    env = job["steps"][-1]["env"]
    assert env["LLM_DISPATCH_V2_URL"] == "${{ secrets.LLM_DISPATCH_V2_URL }}"
    assert env["LLM_DISPATCH_V2_AUTH_TOKEN"] == "${{ secrets.LLM_DISPATCH_V2_AUTH_TOKEN }}"
    assert {key for key in env if key.endswith("_API_KEY")} == {
        "AIRFORCE_API_KEY",
        "BEATAPI_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "KILO_API_KEY",
        "NVIDIA_API_KEY",
        "OPENROUTER_API_KEY",
        "ORCAROUTER_API_KEY",
        "SAMBANOVA_API_KEY",
        "SILICONFLOW_API_KEY",
        "ZAI_API_KEY",
    }


def test_context_artifact_is_weekly_main_only_and_apply_keeps_writer_lock():
    wf, producer = _job("provider-catalog-reconcile.yml", "reconcile")
    run = next(s for s in producer["steps"] if s.get("name") == "Reconcile provider catalogs")
    assert '"$GITHUB_EVENT_SCHEDULE" = "07 10 * * 1"' in run["run"]
    assert "--context-evidence" in run["run"]
    upload = next(s for s in producer["steps"] if s.get("name") == "Retain scoped context evidence")
    assert "github.event_name == 'schedule'" in upload["if"]
    assert "github.event.schedule == '07 10 * * 1'" in upload["if"]
    assert upload["with"]["retention-days"] == 90
    assert wf["concurrency"]["group"] == "provider-catalog-writers"


def test_manual_context_trigger_uses_environment_inputs_and_separate_artifact():
    text = Path(".github/workflows/provider-catalog-reconcile.yml").read_text()
    assert "args=(--manual-context --context-evidence" in text
    for name in (
        "ROUTES",
        "DIMENSION",
        "CALLS",
        "INPUT",
        "OUTPUT",
        "INPUT_BUDGET",
        "OUTPUT_BUDGET",
        "PURPOSE",
    ):
        assert f'"$CONTEXT_{name}"' in text
    assert "provider-catalog-manual-context-evidence-${{ github.run_id }}" in text
    assert "Manual context canary cannot be combined with due-only" in text
    command = text.split("        run: |", 1)[1].split("      - name:", 1)[0]
    assert "${{ inputs." not in command


def test_manual_context_diagnostic_artifact_uploads_even_after_failure():
    text = Path(".github/workflows/provider-catalog-reconcile.yml").read_text()
    step = text.split("- name: Retain manual context evidence", 1)[1]
    assert "if: always() && github.event_name == 'workflow_dispatch'" in step


def test_discovery_has_bounded_weekly_and_manual_time_without_extending_ordinary_runs():
    workflow = yaml.safe_load(Path(".github/workflows/provider-catalog-reconcile.yml").read_text())
    timeout = workflow["jobs"]["reconcile"]["timeout-minutes"]
    assert "github.event_name == 'workflow_dispatch'" in timeout
    assert "inputs.discovery_enabled == true" in timeout
    assert "180 || 120" in timeout
    assert "&& 360 ||" in timeout  # review/54 §8.14 re-measure
    # The manual weekly path gets the same runner-maximum budget the scheduled one does.
    assert "inputs.weekly_full == true && 360" in timeout
    inputs = (
        workflow[True]["workflow_dispatch"]["inputs"]
        if True in workflow
        else workflow["on"]["workflow_dispatch"]["inputs"]
    )
    assert inputs["weekly_full"]["type"] == "boolean" and inputs["weekly_full"]["default"] is False


def test_p3_daily_worker_is_main_only_minimally_privileged_and_preserves_reports():
    workflow, job = _job("remedy-p3-daily.yml", "p3")
    assert set(_on(workflow)) == {"schedule", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert workflow["concurrency"]["cancel-in-progress"] is False
    run = next(step for step in job["steps"] if step.get("name") == "Run fail-closed daily P3 pass")
    assert run["env"]["AUDIO_STORAGE_BACKEND"] == "routing"
    assert "LLM_DISPATCH_V2_URL" in run["env"]
    assert "B2_APP_KEY" in run["env"]
    assert "R2_SECRET_ACCESS_KEY" in run["env"]
    upload = next(step for step in job["steps"] if step.get("name") == "Upload P3 run report")
    assert upload["if"] == "always()"
    publication_upload = next(
        step for step in job["steps"] if step.get("name") == "Upload publication inputs"
    )
    assert publication_upload["if"] == "steps.p3.outputs.report_ready_count != '0'"
    publish = workflow["jobs"]["publish"]
    assert publish["needs"] == "p3"
    assert job["outputs"]["report_ready_count"] == "${{ steps.p3.outputs.report_ready_count }}"
    assert publish["permissions"] == {
        "contents": "write",
        "issues": "write",
        "pull-requests": "write",
    }
    assert "needs.p3.outputs.report_ready_count != '0'" in publish["if"]
    assert any(
        step.get("name") == "Download current-run publication inputs" for step in publish["steps"]
    )


def test_interactive_recovery_workflow_runs_writer_only_when_result_is_ready():
    workflow, check = _job("remedy-interactive-recovery.yml", "check")
    assert set(_on(workflow)) == {"schedule", "workflow_dispatch"}
    assert _on(workflow)["schedule"] == [{"cron": "51 * * * *"}]
    assert workflow["permissions"] == {"contents": "read"}
    assert "github.ref == 'refs/heads/main'" in check["if"]
    assert check["outputs"]["ready_count"] == "${{ steps.check.outputs.ready_count }}"
    check_step = next(
        step for step in check["steps"] if step.get("name") == "Check ready recovery requests"
    )
    assert "--check" in check_step["run"]

    recover = workflow["jobs"]["recover"]
    assert recover["needs"] == "check"
    assert "github.ref == 'refs/heads/main'" in recover["if"]
    assert "needs.check.outputs.ready_count != '0'" in recover["if"]
    assert recover["permissions"] == {
        "contents": "write",
        "issues": "write",
        "pull-requests": "write",
    }
    assert recover["concurrency"]["group"] == "remedy-taxonomy-writes"
    run = next(
        step for step in recover["steps"] if step.get("name") == "Run ready recovery requests"
    )
    assert run["env"]["AUDIO_STORAGE_BACKEND"] == "routing"
    assert "scripts/remedy_interactive_recovery.py" in run["run"]
    assert "--run" in run["run"]


def test_internal_scan_windows_use_the_matrix_lane_worker_count():
    _, job = _job("asr.yml", "asr")
    step = next(s for s in job["steps"] if "run-internal-worker" in s.get("run", ""))
    assert step["env"]["CITYPODS_INTERNAL_WORKER_COUNT"] == "${{ matrix.workers }}"
    assert step["env"]["CITYPODS_INTERNAL_WORKER_SLOT"] == "${{ matrix.slot }}"


@pytest.mark.parametrize("workflow_path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name)
def test_ffmpeg_native_jobs_pin_noble_runner(workflow_path):
    """The vendored binary's SONAMEs require noble for both build and host consumers."""
    workflow = yaml.safe_load(workflow_path.read_text())
    for name, job in workflow.get("jobs", {}).items():
        runs = "\n".join(str(step.get("run", "")) for step in job.get("steps", []))
        if "install_static_ffmpeg.py" in runs or "scripts/build_ffmpeg_static.sh" in runs:
            assert job["runs-on"] == "ubuntu-24.04", f"{workflow_path.name}:{name}"


def test_search_index_build_pins_the_noble_runner():
    """It is the longest-running job (21-140 min), so it must not ride `ubuntu-latest`'s 26.04
    migration -- the widest window in the repo for a mid-build runner reclaim."""
    _, job = _job("search.yml", "build")
    assert job["runs-on"] == "ubuntu-24.04"


def test_deploy_pages_retries_stay_within_the_action_timeout_ceiling():
    """actions/deploy-pages caps polling at 10 minutes; asking for more only warns, so use the
    real ceiling and spend the budget on a fourth attempt with longer backoff."""
    wf, _ = _job("deploy.yml")
    job = wf["jobs"]["deploy"]
    steps = [
        step
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/deploy-pages@")
    ]
    assert len(steps) == 4
    assert all(step["with"]["timeout"] == 600000 for step in steps)
    assert job["timeout-minutes"] >= 60


# ---- review/58 WP6b: Worker-cron repository_dispatch trigger + schedule fallback guard --------

_PRODUCER_TRIGGERS = yaml.safe_load(
    (REPO_ROOT / "config" / "producer_triggers.yml").read_text(encoding="utf-8")
)["triggers"]
_GUARD_CONDITION = "steps.schedule_guard.outputs.skip != 'true'"
_GUARD_SCRIPT = REPO_ROOT / "scripts" / "producer_schedule_guard.sh"
_PRODUCER_CONCURRENCY = {
    "llm-deferred-sweep.yml": "llm-deferred-sweep",
    "chapter-agenda.yml": "chapter-agenda",
    "chapter-locator.yml": "chapter-locator",
    "tag.yml": "llm-topic-tags",
    "judge.yml": "llm-judge",
    "moments.yml": "r7-speaker-evaluation-state",
    "chapter-titles.yml": "chapter-titles",
    "decision-batch.yml": "decision-batch-control",
    "audio.yml": "audio",
    "tpu-dispatch.yml": "tpu-dispatch",
}


def _cron_hours(field: str) -> list[int]:
    """Hours a cron hour field fires on (the forms the producer workflows use)."""
    hours: set[int] = set()
    for part in field.split(","):
        span, _, step = part.partition("/")
        if span == "*":
            start, end = 0, 23
        elif "-" in span:
            start, end = (int(v) for v in span.split("-"))
        else:
            start = end = int(span)
        hours.update(range(start, end + 1, int(step or "1")))
    return sorted(hours)


def _expected_hours(entry: dict) -> list[int]:
    if "hours" in entry:
        return sorted(entry["hours"])
    return list(range(entry.get("hour_offset", 0), 24, entry["every_n_hours"]))


def test_producer_trigger_table_covers_exactly_the_producer_workflows():
    assert {entry["workflow"] for entry in _PRODUCER_TRIGGERS} == set(_PRODUCER_CONCURRENCY)


@pytest.mark.parametrize("entry", _PRODUCER_TRIGGERS, ids=lambda e: e["workflow"])
def test_producer_workflow_accepts_the_worker_dispatch_and_keeps_its_schedule(entry):
    wf, _job_ = _job(entry["workflow"])
    on = _on(wf)
    assert on["repository_dispatch"] == {"types": [entry["event_type"]]}
    assert "workflow_dispatch" in on
    # The GitHub schedule stays as the fallback, at the hours the Worker fires, a few minutes
    # after the Worker's minute so the two never coincide.
    crons = [item["cron"] for item in on["schedule"]]
    assert len(crons) == 1
    minute, hour_field, *_rest = crons[0].split()
    assert _cron_hours(hour_field) == _expected_hours(entry)
    assert 1 <= int(minute) - entry["minute"] <= 10
    assert wf["concurrency"] == {
        "group": _PRODUCER_CONCURRENCY[entry["workflow"]],
        "cancel-in-progress": False,
    }
    # audio.yml needs packages: read for its pinned GHCR runner image; the Karpo tick opens no
    # issues (its OIDC grant is on the job, behind the environment).
    expected = {"contents": "read", "actions": "read"}
    if entry["workflow"] == "tpu-dispatch.yml":
        expected["id-token"] = "write"  # Workload Identity login; it opens no issues
    elif entry["workflow"] == "audio.yml":
        expected["packages"] = "read"
    elif entry["workflow"] != "decision-batch.yml":
        expected["issues"] = "write"
    assert wf["permissions"] == expected


@pytest.mark.parametrize("entry", _PRODUCER_TRIGGERS, ids=lambda e: e["workflow"])
def test_producer_workflow_schedule_guard_skips_only_schedule_runs(entry):
    _wf, job = _job(entry["workflow"])
    steps = job["steps"]
    assert "actions/checkout" in steps[0]["uses"]
    assert "if" not in steps[0]
    guard = steps[1]
    assert guard["id"] == "schedule_guard"
    assert guard["if"] == "github.event_name == 'schedule'"
    assert guard["run"] == "bash scripts/producer_schedule_guard.sh"
    expected_env = {
        "GH_TOKEN": "${{ github.token }}",
        "WORKFLOW_FILE": entry["workflow"],
        "WINDOW_MINUTES": str(entry["schedule_guard_minutes"]),
    }
    if entry["workflow"] == "decision-batch.yml":
        expected_env["DISPATCH_ONLY"] = "true"
    assert guard["env"] == expected_env
    # Fail-open twice over: the script never exits non-zero on its own, and a crash anyway must
    # not fail the run or skip its steps.
    assert guard["continue-on-error"] is True
    for step in steps[2:]:
        condition = step.get("if", "")
        assert condition in (_GUARD_CONDITION, f"always() && {_GUARD_CONDITION}"), step.get(
            "name"
        ) or step.get("uses")


def test_moments_has_no_per_pass_slot_budget_text():
    """review/58 section 12.1: Worker-side admission replaces the per-pass slot counter."""
    text = (WORKFLOWS / "moments.yml").read_text(encoding="utf-8")
    assert "slots per pass" not in text
    assert "passes/day" not in text


def test_producer_workflows_that_run_citypods_enrich_ignore_schedule_fallbacks():
    from citypods import run as citypods_run

    lanes = {}
    for entry in _PRODUCER_TRIGGERS:
        text = (WORKFLOWS / entry["workflow"]).read_text(encoding="utf-8")
        match = re.search(r"citypods(?:\.cli)? enrich --lane ([a-z-]+)", text)
        if match:
            lanes[entry["workflow"]] = match.group(1)
    assert len(lanes) == 7
    assert set(lanes.values()) == set(citypods_run._SCHEDULE_FALLBACK_LANES)


def test_producer_triggers_are_regular_and_never_share_a_minute():
    """Tag and moments sit on regular two-hourly slots with distinct Worker and fallback minutes."""
    by_workflow = {entry["workflow"]: entry for entry in _PRODUCER_TRIGGERS}
    for name in (
        "tag.yml",
        "moments.yml",
        "judge.yml",
        "chapter-agenda.yml",
        "chapter-locator.yml",
    ):
        assert by_workflow[name]["every_n_hours"] == 2
        assert by_workflow[name]["schedule_guard_minutes"] == 90
    assert by_workflow["audio.yml"]["every_n_hours"] == 4
    assert by_workflow["audio.yml"]["schedule_guard_minutes"] == 230
    minutes = [entry["minute"] for entry in _PRODUCER_TRIGGERS]
    assert len(minutes) == len(set(minutes))
    fallback = []
    for entry in _PRODUCER_TRIGGERS:
        wf, _job_ = _job(entry["workflow"])
        fallback.append(int(_on(wf)["schedule"][0]["cron"].split()[0]))
    assert len(fallback) == len(set(fallback))


def test_no_workflow_reads_repository_dispatch_client_payload():
    """client_payload is caller-shaped data; no workflow interpolates or reads it."""
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        assert "event.client_payload" not in workflow.read_text(encoding="utf-8"), workflow.name


def _run_guard(
    tmp_path,
    *,
    gh_stdout="",
    gh_exit=0,
    window="90",
    workflow="tag.yml",
    repository="example-owner/example-repo",
    branch="main",
    dispatch_only="",
):
    import os
    import subprocess

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$@" > "{tmp_path}/gh-args.txt"\n'
        f"printf '%s' '{gh_stdout}'\n"
        f"[ {gh_exit} -eq 0 ] || echo 'HTTP 403: denied' >&2\n"
        f"exit {gh_exit}\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    output = tmp_path / "out.txt"
    output.write_text("", encoding="utf-8")
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REPOSITORY": repository,
        "GITHUB_REF_NAME": branch,
        "RUNNER_TEMP": str(tmp_path),
        "WORKFLOW_FILE": workflow,
        "WINDOW_MINUTES": window,
        "DISPATCH_ONLY": dispatch_only,
    }
    result = subprocess.run(
        ["bash", str(_GUARD_SCRIPT)], env=env, capture_output=True, text=True, check=False
    )
    return result, output.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("kwargs", "skips"),
    [
        ({"gh_stdout": "12"}, True),
        ({"gh_stdout": "0"}, True),
        ({"gh_stdout": "89"}, True),
        ({"gh_stdout": "90"}, False),
        ({"gh_stdout": "400"}, False),
        ({"gh_stdout": ""}, False),  # no dispatched run yet: the fallback runs
        ({"gh_stdout": "null"}, False),  # unexpected output: fail open
        ({"gh_stdout": "12", "gh_exit": 1}, False),  # API failure: fail open
        ({"gh_stdout": "12", "window": ""}, False),  # misconfigured: fail open
        ({"gh_stdout": "12", "workflow": "../x"}, False),
        ({"gh_stdout": "12", "repository": ""}, False),
        ({"gh_stdout": "12", "branch": ""}, False),
    ],
)
def test_schedule_guard_script_skips_only_on_a_recent_dispatched_success(tmp_path, kwargs, skips):
    result, output = _run_guard(tmp_path, **kwargs)
    assert result.returncode == 0, result.stderr
    assert ("skip=true" in output) is skips
    if skips:
        assert "::notice::Skipping this scheduled run" in result.stdout
    args_file = tmp_path / "gh-args.txt"
    assert args_file.exists() or not skips
    if args_file.exists():
        # Include failed runs when looking up completed runs on the scheduled branch.
        args = args_file.read_text(encoding="utf-8").splitlines()
        assert "status=completed" in args
        assert f"branch={kwargs.get('branch', 'main')}" in args


@pytest.mark.parametrize(("dispatch_only", "counts_manual"), [("", True), ("true", False)])
def test_schedule_guard_can_ignore_manual_runs(tmp_path, dispatch_only, counts_manual):
    result, _ = _run_guard(tmp_path, gh_stdout="12", dispatch_only=dispatch_only)
    assert result.returncode == 0, result.stderr
    query = (tmp_path / "gh-args.txt").read_text(encoding="utf-8")
    assert ('.event == "repository_dispatch"' in query) is True
    assert ('.event == "workflow_dispatch"' in query) is counts_manual


def test_schedule_guard_filter_counts_only_dispatched_runs_by_start_time():
    """The jq filter ignores schedule runs (a skipped run also ends 'success') and takes the
    youngest dispatched start before checking its conclusion."""
    import json
    import shutil
    import subprocess
    from datetime import UTC, datetime, timedelta

    jq = shutil.which("jq")
    if jq is None:
        pytest.skip("jq not installed")
    match = re.search(r"filter='(.*?)'\n", _GUARD_SCRIPT.read_text(encoding="utf-8"), flags=re.S)
    assert match is not None
    now = datetime.now(UTC)

    def stamp(minutes_ago: int) -> str:
        return (now - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def age(runs: list[dict]) -> str:
        out = subprocess.run(
            [jq, match.group(1)],
            input=json.dumps({"workflow_runs": runs}),
            capture_output=True,
            text=True,
            check=True,
        )
        return out.stdout.strip()

    runs = [
        {"event": "schedule", "run_started_at": stamp(2), "conclusion": "success"},
        {"event": "repository_dispatch", "run_started_at": stamp(50), "conclusion": "success"},
        {"event": "workflow_dispatch", "run_started_at": stamp(30), "conclusion": "success"},
        {"event": "workflow_dispatch", "run_started_at": None, "conclusion": "success"},
    ]
    assert int(age(runs)) in (29, 30)
    assert age(runs[:1]) == ""
    failed = {"event": "repository_dispatch", "run_started_at": stamp(5), "conclusion": "failure"}
    assert age([*runs, failed]) == ""
    assert int(age([*runs, {**failed, "run_started_at": stamp(40)}])) in (29, 30)


def test_ocr_install_uses_the_shared_hardened_pinned_apt_script_everywhere():
    """No workflow may carry its own apt block for OCR tools (it hangs when the runner cannot
    resolve Ubuntu's mirrors); each OCR caller uses the shared script from a step with its own
    timeout, after checkout. Every apt package it installs must be pinned in the manifest."""
    script = _FFMPEG_LIBS_SCRIPT.read_text()
    for needle in (
        "apt_pinned.sh",
        "Acquire::Retries",
        "Acquire::http::Timeout",
        "azure.archive.ubuntu.com",
        "dig +short",
        "packages\\.microsoft\\.com",
    ):
        assert needle in script
    assert "libgnutls" not in script
    assert "ldconfig" not in script
    assert "docker" not in script
    assert "ffmpeg-runtime-image.yml" not in script
    pins = _apt_pins()
    assert {"poppler-utils", "tesseract-ocr"} <= pins.keys()

    users = []
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        text = workflow.read_text()
        assert "libgnutls30" not in text, f"{workflow.name}: inline ffmpeg-lib apt block"
        assert (
            "apt-get install -y -qq --no-install-recommends poppler-utils tesseract-ocr" not in text
        ), f"{workflow.name}: inline OCR apt block"
        wf = yaml.safe_load(text)
        for job in wf["jobs"].values():
            steps = job.get("steps", [])
            for index, step in enumerate(steps):
                run = str(step.get("run", ""))
                if _FFMPEG_LIBS_CALL not in run:
                    continue
                users.append(workflow.name)
                assert "poppler-utils tesseract-ocr" in run, f"{workflow.name}: unpinned OCR call"
                assert "timeout-minutes" in step, f"{workflow.name}: {step.get('name')} unbounded"
                assert any(
                    "actions/checkout" in str(earlier.get("uses", "")) for earlier in steps[:index]
                ), f"{workflow.name}: script called before checkout"
    assert sorted(set(users)) == [
        "audio.yml",
        "ci.yml",
        "remedy-interactive-recovery.yml",
        "remedy-p3-daily.yml",
        "remedy-unexpected-bodies.yml",
    ], users


def test_ffmpeg_bundle_pin_is_single_source_and_renovate_tracked():
    pin_text = (REPO_ROOT / "constraints" / "ffmpeg.env").read_text()
    assert re.search(r"^FFMPEG_VERSION=\d+\.\d+(?:\.\d+)?$", pin_text, re.M)
    bundle = re.search(
        r"^FFMPEG_BUNDLE_VERSION=(\d+\.\d+(?:\.\d+)?)(?:-[0-9a-z.]+)?$", pin_text, re.M
    )
    assert bundle
    version = re.search(r"^FFMPEG_VERSION=(\d+\.\d+(?:\.\d+)?)$", pin_text, re.M)
    assert version and bundle.group(1) == version.group(1)
    assert re.search(r"^FFMPEG_SHA256=[0-9a-f]{64}$", pin_text, re.M)
    helper = (REPO_ROOT / "scripts" / "ci" / "ffmpeg_pin.sh").read_text()
    assert "constraints/ffmpeg.env" in helper
    assert "${FFMPEG_BUNDLE_VERSION:-${FFMPEG_VERSION}}" in helper
    assert "${FFMPEG_BUNDLE_VERSION}-linux64-static-bundled.tar.xz" in helper

    renovate = (REPO_ROOT / ".github" / "renovate.json5").read_text()
    assert "/^constraints/ffmpeg\\\\.env$/" in renovate
    assert 'depNameTemplate: "FFmpeg/FFmpeg"' in renovate
    assert 'matchStrings: ["FFMPEG_VERSION=(?<currentValue>' in renovate
    assert "FFMPEG_BUNDLE_VERSION" in renovate
    assert "FFMPEG_BUNDLE_VERSION" in pin_text
    build_wf_text = (WORKFLOWS / "build-ffmpeg.yml").read_text()
    assert "FFmpeg bump runbook" in build_wf_text
    assert "bundle_version whose" in build_wf_text
    assert "FFMPEG_BUNDLE_VERSION and" in build_wf_text
    assert "FFMPEG_SHA256 in constraints/ffmpeg.env" in build_wf_text
    assert "numeric base" in build_wf_text
    assert "always runs with FLAME_CC=clang" in build_wf_text
    assert "bundle_version:" in build_wf_text
    assert "BUNDLE_VERSION: ${{ inputs.bundle_version || inputs.version }}" in build_wf_text
    assert 'versioningTemplate: "semver-coerced"' in renovate
    assert "/^constraints/ubuntu-noble-apt\\\\.txt$/" in renovate
    assert 'matchDatasources: ["deb"]' in renovate
    for url in (
        "https://archive.ubuntu.com/ubuntu?suite=noble&components=main,universe&binaryArch=amd64",
        "https://archive.ubuntu.com/ubuntu?suite=noble-updates&components=main,universe"
        "&binaryArch=amd64",
        "https://security.ubuntu.com/ubuntu?suite=noble-security&components=main,universe"
        "&binaryArch=amd64",
    ):
        assert url in renovate

    consumers = 0
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        text = workflow.read_text()
        assert "FFMPEG_SHA256:" not in text, f"{workflow.name}: duplicated ffmpeg sha pin"
        assert "/deps/ffmpeg/" not in text, f"{workflow.name}: hardcoded ffmpeg URL"
        wf = yaml.safe_load(text)
        for job in wf["jobs"].values():
            for step in job.get("steps", []):
                run = str(step.get("run", ""))
                if "install_static_ffmpeg.py" not in run:
                    continue
                consumers += 1
                assert _FFMPEG_PIN_HELPER in run, f"{workflow.name}: {step.get('name')}"
                env = step.get("env") or {}
                assert env.get("B2_PUBLIC_BASE_URL") == "${{ secrets.B2_PUBLIC_BASE_URL }}"
                assert "timeout-minutes" in step, f"{workflow.name}: {step.get('name')} unbounded"
                for line in run.splitlines():
                    if "install_ffmpeg_libs.sh" in line:
                        assert "poppler-utils tesseract-ocr" in line, workflow.name
    assert consumers >= 10, consumers


def test_build_ffmpeg_bundles_runtime_closure_and_pins_apt_packages():
    script = (REPO_ROOT / "scripts" / "build_ffmpeg_static.sh").read_text()
    for needle in (
        "apt_pinned.sh",
        "ldd",
        "patchelf",
        "$ORIGIN/../lib",
        "echo '== Patching $ORIGIN-relative RPATHs =='",
        "--force-rpath",
        "SYSTEM_LIB_RE",
        "licenses",
        "-linux64-static",
        "constraints/ffmpeg.env",
        "FLAME_COMMIT",
        "FLAME_REPO",
        "scripts/patches/ffmpeg-libmp3lame-flame.patch",
        "-flame",
    ):
        assert needle in script
    assert "python scripts/install_static_ffmpeg.py" not in script
    assert 'FLAME_CC="${FLAME_CC:-clang}"' in script
    assert 'CC="${FLAME_CC}" sh configure' in script
    assert "-E -dM" in script
    assert "#define FQ_NEON 1" in script
    assert "quantize.c" in script

    patch = (REPO_ROOT / "scripts" / "patches" / "ffmpeg-libmp3lame-flame.patch").read_text()
    assert "LAME_FLAME_FLUSH_BUFFER_SIZE" in patch
    assert "lame_set_flame_option" in patch
    assert '"flame"' in patch

    pins = _apt_pins()
    for pkg in (
        "build-essential",
        "clang",
        "yasm",
        "nasm",
        "pkg-config",
        "git",
        "git-man",
        "zlib1g-dev",
        "libgnutls28-dev",
        "libopus-dev",
        "libvpx-dev",
        "libdav1d-dev",
        "patchelf",
        "python3.12",
        "python3-pip",
        "python-is-python3",
        "ca-certificates",
        "poppler-utils",
        "tesseract-ocr",
    ):
        assert pkg in pins, pkg
        assert pins[pkg], pkg
    assert len(pins) == 19

    build_wf = (WORKFLOWS / "build-ffmpeg.yml").read_text()
    assert "ffmpeg-${BUNDLE_VERSION}-linux64-static-bundled.tar.xz" in build_wf
    assert "constraints/ffmpeg.env" in build_wf

    _wf, job = _job("build-ffmpeg.yml", job_name="build")
    build_step = next(s for s in job["steps"] if s.get("name") == "Build ffmpeg")
    assert build_step["env"]["FLAME_CC"] == "clang"

    _wf, report_job = _job("build-ffmpeg.yml", job_name="report-failure")
    checkout = next(s for s in report_job["steps"] if "actions/checkout@" in str(s.get("uses", "")))
    assert checkout["with"]["persist-credentials"] is False
    # A sparse-checkout list containing constraints/gh-cli.txt trips python_lanes.py (it reads
    # every constraints/*.txt in the job as a pip lane), so keep the full checkout.
    assert "sparse-checkout" not in checkout["with"]


def test_constraints_drift_gate_is_bounded_and_never_skips_silently():
    _wf, job = _job("ci.yml", job_name="deps")
    gate = next(s for s in job["steps"] if s.get("name") == "Constraints drift gate")
    assert gate["timeout-minutes"] < job["timeout-minutes"]
    assert "scripts/compile_constraints.sh" in gate["run"]
    assert "git diff --exit-code -- constraints/" in gate["run"]
    script = (REPO_ROOT / "scripts" / "compile_constraints.sh").read_text()
    # Bounded per lane, bounded retries, and every failure path ends in a non-zero exit.
    assert "timeout --kill-after=10" in script
    assert "PIP_DEFAULT_TIMEOUT" in script and "PIP_RETRIES" in script
    assert "timeouts_left=1" in script
    assert "exit 1" in script
    # --pip-args would land in the generated header and so in the drift diff.
    code = [ln for ln in script.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("--pip-args" in ln for ln in code)


def test_only_real_writers_share_the_provider_catalog_writer_lock():
    # A skipped comment or reconciliation event in the shared group would replace a queued
    # `/apply` (one pending run per group) and cancel it.
    wf = yaml.safe_load(Path(".github/workflows/commands.yml").read_text())
    group = wf["concurrency"]["group"]
    assert wf["concurrency"]["cancel-in-progress"] is False
    assert "'provider-catalog-writers'" in group
    assert "provider-catalog-ignored-{0}" in group and "github.run_id" in group
    # The same conditions that let the apply job run decide who may take the lock.
    for needle in (
        "github.event.comment.body == '/apply'",
        "<!-- citypods:provider-catalog v=",
        "github.event.comment.author_association",
    ):
        assert needle in group
    automation = yaml.safe_load((WORKFLOWS / "provider-catalog-automation.yml").read_text())
    group = automation["concurrency"]["group"]
    assert automation["concurrency"]["cancel-in-progress"] is False
    assert "'provider-catalog-writers'" in group and "github.run_id" in group
    for needle in (
        "github.event.workflow_run.conclusion == 'success'",
        "github.event.workflow_run.event == 'schedule'",
        "github.event.workflow_run.head_branch == 'main'",
    ):
        assert needle in group
    reconcile = yaml.safe_load(Path(".github/workflows/provider-catalog-reconcile.yml").read_text())
    assert reconcile["concurrency"]["group"] == "provider-catalog-writers"


def test_one_workflow_listens_for_issue_comments_and_the_retired_files_are_gone():
    """One run per comment. A second `issue_comment` listener recreates the skipped-run noise."""
    listeners = [
        path.name
        for path in sorted(WORKFLOWS.glob("*.yml"))
        if "issue_comment" in _on(yaml.safe_load(path.read_text()))
    ]
    assert listeners == ["commands.yml"]
    for retired in (
        "stale-commands.yml",
        "r12-commands.yml",
        "remedy-commands.yml",
        "provider-catalog-commands.yml",
        "review-issue-resolve.yml",
    ):
        assert not (WORKFLOWS / retired).exists(), f"{retired} would add a skipped run per comment"


def test_every_issue_command_keeps_its_own_gate_prefix_and_permissions():
    """Merging files merges the trigger, never the authority: one prefix, one gate, one grant."""
    wf = yaml.safe_load((WORKFLOWS / "commands.yml").read_text())
    claimed: dict[str, set[str]] = {}
    for name, job in wf["jobs"].items():
        condition = str(job.get("if") or "")
        if "github.event.comment" not in condition:
            continue  # workflow_run / issues / schedule jobs gate on their own event payload
        head = condition.strip().removeprefix("${{").strip()
        assert head.startswith("github.event_name == 'issue_comment'"), name
        assert "github.event.comment.author_association" in condition, name
        assert 'contains(fromJSON(\'["OWNER","MEMBER","COLLABORATOR"]\')' in condition, name
        assert isinstance(job.get("permissions"), dict) and job["permissions"], name
        # `/remedy`, `/remedy ` and `/remedy reopen ` are all the `remedy` command family.
        for literal in re.findall(r"'/([^']*)'", condition):
            claimed.setdefault(literal.split()[0], set()).add(name)
    assert claimed == {
        "stale": {"stale-lifecycle-pr"},
        "r12": {"r12"},
        "body-disposition": {"body-disposition"},
        "remedy": {"remedy", "remedy-reopen"},
        "apply": {"catalog-apply", "asr-low-confidence-apply"},
    }


def test_per_issue_command_order_moved_to_the_job_that_needs_it():
    wf = yaml.safe_load((WORKFLOWS / "commands.yml").read_text())
    jobs = wf["jobs"]
    assert jobs["stale-lifecycle-pr"]["concurrency"] == {
        "group": "stale-command-${{ github.event.issue.number }}",
        "cancel-in-progress": False,
    }
    for name in ("body-disposition", "remedy"):
        assert jobs[name]["concurrency"] == {
            "group": "remedy-command-${{ github.event.issue.number }}",
            "cancel-in-progress": False,
        }
    assert jobs["remedy-reopen"]["concurrency"]["group"] == "remedy-taxonomy-writes"
    assert jobs["review-debounce"]["concurrency"]["cancel-in-progress"] is True
    assert jobs["review-resolve"]["concurrency"]["group"] == "weekly-review-resolution"


def test_clear_terminal_failures_exposes_safe_tag_reset_on_main_only():
    wf, job = _job("maintenance-resets.yml", "failures")
    assert _on(wf)["workflow_dispatch"]["inputs"]["reset_tag_exhausted"]["default"] is False
    step = next(s for s in job["steps"] if s.get("name") == "Clear terminal failure markers")
    assert step["env"]["RESET_TAG_EXHAUSTED_INPUT"] == "${{ inputs.reset_tag_exhausted }}"
    assert "--reset-tag-exhausted" in step["run"]
    assert '"$GIT_REF" != "refs/heads/main"' in step["run"]


def test_no_workflow_uses_pull_request_target():
    """GitHub blocks `pull_request_target` by default in public repositories (enforced 2026-12-02).

    A workflow that uses it does not start: the run is a zero-job `startup_failure` with no log.
    Every merged PR produced one of those for days before anyone connected it to the platform
    change, and each looked exactly like a real breakage. The fix belongs in the trigger, so there
    is deliberately no per-file allowance here -- a workflow that genuinely needs this event also
    needs an explicit repository Actions policy, which is a maintainer decision, not a code one.
    """
    offenders = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        # GitHub accepts a mapping, a scalar (`on: pull_request_target`) and a list
        # (`on: [pull_request_target]`); all three mean the same trigger.
        triggers = _on(yaml.safe_load(path.read_text()))
        if isinstance(triggers, str):
            triggers = {triggers: None}
        elif isinstance(triggers, list):
            triggers = dict.fromkeys(str(name) for name in triggers)
        if isinstance(triggers, dict) and "pull_request_target" in triggers:
            offenders.append(path.name)
    assert not offenders, (
        "pull_request_target cannot start in a public repository; use pull_request instead:\n"
        + "\n".join(offenders)
    )


def test_workflow_health_reports_only_executed_failures_on_a_staggered_schedule():
    wf, job = _job("workflow-health.yml", "health")
    # Off the hour tick, and a minute no other scheduled workflow claims.
    assert _on(wf)["schedule"] == [{"cron": "41 6 * * *"}]
    assert set(_on(wf)) == {"schedule", "workflow_dispatch"}
    assert job["permissions"] == {
        "contents": "read",
        "issues": "write",
        "actions": "read",
        "checks": "read",
    }
    step = next(s for s in job["steps"] if s.get("name") == "Report executed failures")
    assert step["timeout-minutes"] == 10 and job["timeout-minutes"] == 15
    # Free-form dispatch inputs are read from the environment, never interpolated into shell text.
    assert "inputs." not in step["run"]
    assert step["env"]["DAYS_INPUT"] == "${{ inputs.days }}"
    assert step["env"]["DRY_RUN_INPUT"] == "${{ inputs.dry_run }}"
    assert "scripts/workflow_health.py" in step["run"]


def test_every_provider_catalog_job_maps_a_designed_deferral_to_a_warning():
    """Exit 78 means "nothing published, nothing broken"; a caller that misses it stays red."""
    cases = (
        ("catalog-apply", "provider_catalog_commands.py", "/apply deferred"),
        ("catalog-limits", "--automatic-limits", "Rate maintenance deferred"),
        ("catalog-retirements", "--automatic-retirements", "Route removals deferred"),
    )
    for job_name, needle, marker in cases:
        workflow = (
            "commands.yml" if job_name == "catalog-apply" else "provider-catalog-automation.yml"
        )
        _wf, job = _job(workflow, job_name)
        run = str(job["steps"][_step_index(job, needle)]["run"])
        assert 'if [ "$code" -eq 78 ]; then' in run, job_name
        after = run.split('if [ "$code" -eq 78 ]; then')[1]
        # 78 becomes a warning and a success ...
        assert "exit 0" in after[:400], job_name
        assert marker in run, job_name
        # ... while anything else still fails the job.
        assert 'exit "$code"' in after, job_name


def test_asr_audit_workflow_is_scheduled_and_writes_only_from_main():
    wf, job = _job("asr-audit.yml")
    triggers = _on(wf)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert len(triggers["schedule"]) == 1  # one cadence; a scheduled run writes
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["write"]["type"] == "boolean" and inputs["write"]["default"] is False
    assert inputs["force"]["default"] is False
    assert wf["concurrency"] == {"group": "asr-audit", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "read"}
    # Production credentials reach only the steps that use them, never install or cache steps.
    assert not any(k.startswith(("B2_", "R2_", "CLOUDFLARE_")) for k in (job.get("env") or {}))
    step = next(s for s in job["steps"] if s.get("name") == "Audit stored transcripts")
    for name in ("B2_KEY_ID", "B2_APP_KEY", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        assert name in step["env"]
    assert step["env"]["AUDIO_STORAGE_BACKEND"] == "routing"
    holders = [s["name"] for s in job["steps"] if "B2_APP_KEY" in (s.get("env") or {})]
    assert holders == ["Prepare Whisper model", "Audit stored transcripts"]
    # The repair re-decodes through ffmpeg on PATH; ubuntu-latest no longer ships it, so the job
    # installs the same checksum-pinned static bundle as asr.yml (and fails fast if it is absent).
    assert job["runs-on"] == "ubuntu-24.04"
    install_ffmpeg = next(
        s for s in job["steps"] if s.get("name") == "Install verified static ffmpeg"
    )
    assert install_ffmpeg["env"]["B2_PUBLIC_BASE_URL"] == "${{ secrets.B2_PUBLIC_BASE_URL }}"
    ffmpeg_run = install_ffmpeg["run"]
    assert _FFMPEG_PIN_HELPER in ffmpeg_run
    assert "install_static_ffmpeg.py" in ffmpeg_run
    assert 'echo "${FFMPEG_DIR}/bin" >> "$GITHUB_PATH"' in ffmpeg_run
    check_ffmpeg = next(s for s in job["steps"] if s.get("name") == "Check ffmpeg")
    assert "command -v ffmpeg" in check_ffmpeg["run"]
    assert "set -o pipefail" in check_ffmpeg["run"]
    run = step["run"]
    assert "set -o pipefail" in run  # `| tee` must not hide a failing audit
    assert step["env"]["GIT_REF"] == "${{ github.ref }}"
    assert step["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    # A schedule has no inputs, so it supplies its own write flag and bound.
    assert 'if [ "$EVENT_NAME" = "schedule" ]; then' in run
    assert "WRITE=true" in run and "MAX_EPISODES=400" in run
    # The main-only guard runs for every write, scheduled or dispatched.
    assert run.index("WRITE=true") < run.index('"$GIT_REF" != "refs/heads/main"')
    assert "args+=(--write)" in run
    assert "python -m citypods.cli compute asr-audit" in run
    assert "--time-budget-minutes 150" in run  # ends cleanly inside the job timeout
    assert "constraints/asr.txt" in next(
        s["run"] for s in job["steps"] if s.get("name") == "Install"
    )


def test_llm_reports_run_once_daily_and_fail_independently():
    wf, job = _job("llm-reports.yml")
    schedules = _on(wf).get("schedule", [])
    assert {item.get("cron") for item in schedules} == {"17 6 * * *"}
    assert "workflow_dispatch" in _on(wf)
    assert job["strategy"]["fail-fast"] is False
    reports = job["strategy"]["matrix"]["include"]
    root = WORKFLOWS.parent.parent
    assert all((root / report["script"]).is_file() for report in reports)
    # The titles are how each report finds the issue it already opened.
    assert [report["title"] for report in reports] == [
        "LLM jobs with no route",
        "LLM token-budget monitor",
        "LLM dispatch Worker health",
    ]


def test_city_logo_workflow_publishes_selected_city_and_applies_closed_review():
    from citypods.logo_review_issues import approval_branch

    wf = yaml.safe_load((WORKFLOWS / "city-logos.yml").read_text())
    triggers = _on(wf)
    assert set(triggers) == {"schedule", "workflow_dispatch", "issues"}
    assert triggers["issues"] == {"types": ["closed"]}
    cron = triggers["schedule"][0]["cron"].split()
    assert len(cron) == 5 and cron[2] == "1" and cron[4] == "*"
    assert wf["permissions"] == {}

    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"city", "issue_number"}
    assert inputs["city"]["required"] is False
    assert inputs["issue_number"]["required"] is False
    assert "'monthly'" in wf["concurrency"]["group"]
    assert "'approvals'" in wf["concurrency"]["group"]
    assert "inputs.issue_number" not in wf["concurrency"]["group"]

    publish = wf["jobs"]["publish"]
    assert publish["permissions"] == {"contents": "read", "issues": "write"}
    assert "github.event_name == 'schedule'" in publish["if"]
    assert "github.event_name == 'workflow_dispatch'" in publish["if"]
    assert "inputs.issue_number == ''" in publish["if"]
    install = next(s for s in publish["steps"] if s.get("name") == "Install")
    assert 'pip install -e ".[storage]" -c constraints/prod.txt' in install["run"]
    svg = next(s for s in publish["steps"] if s.get("name") == "Install SVG renderer")
    assert "librsvg2-bin" in svg["run"]
    step = next(
        s
        for s in publish["steps"]
        if s.get("name") == "Refresh and publish city logo review sub-issue"
    )
    assert step["env"]["CITY"] == "${{ github.event_name == 'schedule' && 'all' || inputs.city }}"
    assert 'refresh --city "$CITY" --publish' in step["run"]
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GITHUB_REPOSITORY"):
        assert name in step["env"]
    for name in ("B2_ENDPOINT", "B2_KEY_ID", "B2_APP_KEY", "B2_BUCKET", "B2_PUBLIC_BASE_URL"):
        assert step["env"][name] == f"${{{{ secrets.{name} }}}}"

    apply = wf["jobs"]["apply"]
    assert apply["permissions"] == {
        "contents": "write",
        "issues": "write",
        "pull-requests": "write",
    }
    assert "github.event.action == 'closed'" in apply["if"]
    assert "contains(github.event.issue.labels.*.name, 'city-logo')" in apply["if"]
    assert "contains(github.event.issue.labels.*.name, 'needs:logo-review')" in apply["if"]
    assert "<!-- citypods:city-logo-review " in apply["if"]
    assert "github.event_name == 'workflow_dispatch' && inputs.issue_number != ''" in apply["if"]
    apply_step = next(
        s for s in apply["steps"] if s.get("name") == "Apply checked boxes and open approval PR"
    )
    env = apply_step["env"]
    assert env["EVENT_NAME"] == "${{ github.event_name }}"
    assert "inputs.issue_number" in env["ISSUE_NUMBER"]
    assert "inputs.issue_number" in env["ISSUE_URL"]
    assert env["APPROVAL_BRANCH"] == approval_branch()
    run = apply_step["run"]
    assert "collaborators/$ACTOR/permission" in run
    assert "apply-review" in run
    assert "--base-manifest base-manifest.json" in run
    assert "--result-file apply-result.json" in run
    assert "--pr-body-file pr-body.md" in run
    assert "apply.log" in run and "tail -c 1200 apply.log" in run
    assert "gh issue comment" in run and '"$FAILURE"' in run
    assert 'if [ "$EVENT_NAME" = "workflow_dispatch" ]; then' in run
    assert 'gh issue reopen "$ISSUE_NUMBER"' in run
    assert "git fetch origin main:refs/remotes/origin/main" in run
    assert "git show origin/main:citypods/assets/logos/manifest.json" in run
    assert 'if git ls-remote --exit-code --heads origin "$BRANCH"' in run
    assert 'git switch --force-create "$BRANCH" "origin/$BRANCH"' in run
    assert "gh auth setup-git" in run
    assert "jq -r .title apply-result.json" in run
    assert 'git push origin "HEAD:refs/heads/$BRANCH"' in run
    assert 'gh pr list --head "$BRANCH"' in run
    assert '--remove-label "needs:logo-review"' in run
    assert "gh pr create" in run and "--body-file pr-body.md" in run
    assert "gh pr edit" in run and '--title "$TITLE"' in run


def test_scripts_run_by_path_can_import_the_scripts_package(tmp_path):
    """``python scripts/x.py`` puts ``scripts/`` on ``sys.path``, not the repo root."""
    pattern = re.compile(r"python3? (scripts/\w+\.py)")
    invoked = {
        match
        for workflow in (REPO_ROOT / ".github" / "workflows").glob("*.yml")
        for match in pattern.findall(workflow.read_text(encoding="utf-8"))
    }
    unreachable = []
    for name in sorted(invoked):
        source = (REPO_ROOT / name).read_text(encoding="utf-8")
        top_level = re.search(r"^(from|import) scripts\b", source, re.M)
        if top_level and "sys.path.insert" not in source[: top_level.start()]:
            unreachable.append(name)
    assert not unreachable
