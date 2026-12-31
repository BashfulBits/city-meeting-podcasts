"""Command-line entry point: ``citypods build`` / ``citypods bodies`` / ``citypods rebuild-audio``."""  # noqa: E501

from __future__ import annotations

import argparse
import collections
import contextlib
import json
import os
import sys

from citypods.bodies import is_excluded
from citypods.config import filter_city_configs, load_city_configs, load_site_config
from citypods.providers import ProviderError, get_provider
from citypods.run import build, install_signal_handlers, interrupt_requested


def _parse_batch_sizes(value: str) -> list[int]:
    """Parse ``--batch-sizes 0,4,8`` for the ASR batching canary."""
    try:
        sizes = [int(part.strip()) for part in value.split(",") if part.strip()]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected comma-separated integers") from exc
    if not sizes or any(size < 0 for size in sizes):
        raise argparse.ArgumentTypeError("values must be non-negative (0 = sequential)")
    return sizes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="citypods", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build", help="build feeds and pages into docs/")
    b.add_argument("--city", help="build only this city entity slug or feed slug")
    b.add_argument("--dry-run", action="store_true", help="fetch but write nothing")
    b.add_argument("--site-config", default="config/site_config.yml")
    b.add_argument("--config-dir", default="config")
    b.add_argument("--output-dir", default="docs")
    b.add_argument("--base-url", help="override Pages base URL")
    b.add_argument(
        "--phase",
        choices=["all", "render"],
        default="all",
        help="'all' (default) runs every stage and renders — a one-shot build for local/preview. "
        "'render' is the fast production phase: cheap stages + render docs/ (deploy this, then "
        "run `citypods enrich`). Heavy audio/chapters already in the store still render.",
    )
    b.add_argument(
        "--chapters-cap",
        type=int,
        default=None,
        help="max chapter pages scraped per source this run (for the PR preview; "
        "unset = bounded only by the wall-clock window, as in production)",
    )
    b.add_argument(
        "--no-refresh",
        action="store_true",
        help="render purely from the record store with NO provider connections (for the PR "
        "preview: verifies the build/render flow against the last-known state without depending "
        "on live provider availability). Only meaningful with --phase render.",
    )

    b.add_argument("--skip-search", action="store_true")
    b.add_argument("--search-context-output")
    search = sub.add_parser("search-index", help="build search from same-run retained records")
    search.add_argument("--state-dir", default=".citypods-state")
    search.add_argument("--output-dir", default="docs")
    search.add_argument("--site-config", default="config/site_config.yml")
    search.add_argument("--config-dir", default="config")
    search.add_argument("--base-url")
    search.add_argument("--context-path", required=True)

    e = sub.add_parser(
        "enrich",
        help="heavy backfill (chapters + audio) into object storage; no render/deploy. "
        "Run AFTER deploying `build --phase render`; output appears in the next render.",
    )
    e.add_argument("--city", help="enrich only this city entity slug or feed slug")
    e.add_argument("--site-config", default="config/site_config.yml")
    e.add_argument("--config-dir", default="config")
    e.add_argument("--output-dir", default="docs")
    e.add_argument("--base-url", help="override Pages base URL")
    e.add_argument(
        "--chapters-cap",
        type=int,
        default=None,
        help="max chapter pages scraped per source this run (unset = bounded only by the "
        "wall-clock window, as in production)",
    )
    e.add_argument("--dry-run", action="store_true", help="enrich but write nothing (no uploads)")
    e.add_argument(
        "--source", metavar="KEY", help="enrich only this source_key (H6b shard scoping)"
    )
    e.add_argument(
        "--shard",
        metavar="K/N",
        help="enrich only the sources in shard K of N (0-based), partitioned by "
        "weighted source_key assignment — the H6b sharded audio.yml/asr.yml workflows",
    )
    e.add_argument(
        "--lane",
        choices=[
            "audio",
            "transcribe",
            "align",
            "tag",
            "moments",
            "diarize",
            "speaker-identity",
            "chapter-agenda",
            "chapter-locator",
            "chapter",
            "chapter-titles",
            "judge",
            "slides",
        ],
        help="work class to run: 'audio' materializes audio only; 'transcribe' runs fresh ASR "
        "only; 'align' runs forced-alignment only; 'tag' runs bounded LLM topic tagging only; "
        "'moments' runs grounded moment extraction, judging, admission, and clip rendering. "
        "'diarize' runs native speaker diarization over hosted audio; 'speaker-identity' projects "
        "identities and queues private review candidates. "
        "'chapter-agenda' extracts agenda candidates; 'chapter-locator' locates them in the "
        "complete timed transcript; 'chapter' runs both chapter lanes; "
        "'chapter-titles' writes agenda-grounded titles for provider chapters (review/62); "
        "'slides' detects video slides as chapter images. Default runs the full "
        "enrich (audio + transcript). The sharded workflows pin one lane "
        "so the two ASR models never co-load.",
    )
    e.add_argument(
        "--shard-plan",
        metavar="PATH",
        help="consume an immutable canonical shard-assignment JSON instead of recomputing "
        "ownership",
    )
    e.add_argument(
        "--state-snapshot-restored",
        action="store_true",
        help="the canonical planner snapshot is already present locally; skip the durable-state "
        "pull",
    )

    li = sub.add_parser(
        "llm-ingress-status",
        help="preflight: would the LLM dispatch Worker admit new work for these lanes right now?",
    )
    li.add_argument(
        "--purpose",
        action="append",
        required=True,
        help="an llm_lanes purpose; repeat for a workflow that feeds several lanes",
    )
    li.add_argument(
        "--github-output",
        action="store_true",
        help="also write open=true|false to $GITHUB_OUTPUT (open if ANY listed lane is open)",
    )

    d = sub.add_parser("bodies", help="list the meeting bodies in a city's source")
    d.add_argument("slug", help="city slug to inspect")
    d.add_argument("--site-config", default="config/site_config.yml")
    d.add_argument("--config-dir", default="config")

    h = sub.add_parser("doctor", help="run feed-health checks (no GitHub side effects)")
    h.add_argument("--city", help="check only this city entity slug or feed slug")
    h.add_argument("--enclosures", action="store_true", help="also HEAD-probe enclosures (slow)")
    h.add_argument("--site-config", default="config/site_config.yml")
    h.add_argument("--config-dir", default="config")

    ms = sub.add_parser(
        "migrate-source-report",
        help="fetch a candidate provider config and compare it read-only with its durable archive",
    )
    ms.add_argument("--city", required=True, help="exact feed slug whose candidate config to check")
    ms.add_argument("--cutover", required=True, metavar="YYYY-MM-DD")
    ms.add_argument("--site-config", default="config/site_config.yml")
    ms.add_argument("--config-dir", default="config")
    ms.add_argument("--output-dir", default="docs")
    ms.add_argument("--state-dir", help="override the resolved local state directory")
    ms.add_argument("--json", action="store_true", help="emit the complete report as JSON")

    r = sub.add_parser("report", help="resource cost/time projection report + admin page")
    r.add_argument("--markdown", action="store_true", help="print a Markdown summary to stdout")
    r.add_argument("--site-config", default="config/site_config.yml")
    r.add_argument("--config-dir", default="config")
    r.add_argument("--output-dir", default="docs")

    h16 = sub.add_parser("h16-report", help="build the GH#353 Audio acceptance report")
    h16.add_argument("--input-dir", required=True, help="downloaded shard evidence directory")
    h16.add_argument("--output-dir", required=True, help="directory for JSON and Markdown reports")
    h16.add_argument("--run-id", required=True, help="GitHub Actions run ID to aggregate")
    h16.add_argument("--site-config", default="config/site_config.yml")
    h16.add_argument("--expected-shards", type=int, default=4)
    h16.add_argument("--markdown", action="store_true", help="also print Markdown to stdout")

    ra = sub.add_parser(
        "rebuild-audio",
        help="stamp the audio_rebuild nonce on a predicate-selected set of episodes "
        "(case 2: bug in the encode path, fixed in code) or drop corrupt audio objects "
        "(case 1: bad bytes, recipe was right). See design doc §4 for the three blast radii.",
    )
    ra.add_argument("--site-config", default="config/site_config.yml")
    ra.add_argument("--config-dir", default="config")
    ra.add_argument("--output-dir", default="docs")
    ra.add_argument("--base-url", help="base URL (needed for cloud storage drop)")
    ra.add_argument(
        "--encoded-after",
        metavar="ISO_DATE",
        help="select episodes whose audio was encoded on or after this date (inclusive)",
    )
    ra.add_argument(
        "--encoded-before",
        metavar="ISO_DATE",
        help="select episodes whose audio was encoded on or before this date (inclusive)",
    )
    ra.add_argument("--source", metavar="KEY", help="select episodes from this source key")
    ra.add_argument("--body", metavar="NAME", help="select episodes matching this body name")
    ra.add_argument(
        "--uid",
        action="append",
        metavar="UID",
        dest="uids",
        help="select this episode uid (repeatable)",
    )
    ra.add_argument(
        "--reason",
        metavar="TOKEN",
        help="nonce token mixed into audio_spec_hash (required unless --drop-object)",
    )
    ra.add_argument(
        "--drop-object",
        action="store_true",
        help="case 1: delete the audio object from storage and clear the record pointer "
        "so the next build re-encodes the same key. Mutually exclusive with --reason.",
    )
    ra.add_argument(
        "--all",
        action="store_true",
        help="explicitly stamp EVERY episode (required to proceed with --reason when no "
        "--uid/--source/--body/--encoded-* selector is given). Same blast radius as an "
        "AUDIO_PIPELINE_VERSION bump — use deliberately.",
    )
    ra.add_argument(
        "--dry-run", action="store_true", help="print what would be changed; write nothing"
    )

    ab = sub.add_parser(
        "asr-bench",
        help="dev diagnostic: measure ASR model WER and speed on a known episode "
        "(requires [asr-bench] extras and a hosted episode with a stored source transcript).",
    )
    ab.add_argument("--city", required=True, metavar="SLUG", help="city feed slug")
    ab.add_argument("--uid", required=True, metavar="UID", help="episode uid to benchmark")
    ab.add_argument(
        "--models",
        default="base.en,small.en,large-v3-turbo",
        metavar="M1,M2,...",
        help="comma-separated faster-whisper model names to compare "
        "(default: base.en,small.en,large-v3-turbo)",
    )
    ab.add_argument(
        "--cpu-threads", type=int, default=4, metavar="N", help="CPU threads per model (default: 4)"
    )
    ab.add_argument(
        "--beam-size",
        type=int,
        default=5,
        metavar="N",
        help="Whisper beam-search width (default: 5; lower is faster, often less accurate)",
    )
    ab.add_argument(
        "--device",
        default="cpu",
        help="faster-whisper device (default: cpu; use cuda for the GPU canary)",
    )
    ab.add_argument(
        "--batch-sizes",
        type=_parse_batch_sizes,
        default=[0],
        metavar="N[,N...]",
        help="comma-separated batch sizes to compare; 0 is sequential (default: 0)",
    )
    ab.add_argument(
        "--reference-file",
        metavar="PATH",
        help="score against this reference/gold text file instead of the stored transcript",
    )
    ab.add_argument(
        "--vtt-dir",
        metavar="DIR",
        help="write each config's VTT here so an offline judge can score it (H15 L2 CTC)",
    )
    ab.add_argument("--site-config", default="config/site_config.yml")
    ab.add_argument("--config-dir", default="config")
    ab.add_argument("--output-dir", default="docs")

    vb = sub.add_parser(
        "validate-build",
        help="validate generated feeds before publishing; exits non-zero on fatal errors",
    )
    vb.add_argument(
        "output_dir",
        nargs="?",
        default="docs",
        help="generated docs directory to validate (default: docs)",
    )
    vb.add_argument(
        "--state-dir",
        default=".citypods-state",
        help="state directory used to detect known-empty feeds (default: .citypods-state)",
    )
    vb.add_argument("--site-config", default="config/site_config.yml")
    vb.add_argument("--config-dir", default="config")

    cp = sub.add_parser(
        "compute", help="external-dispatch maintenance (H14): reconcile leases + free-tier budget"
    )
    cp_sub = cp.add_subparsers(dest="compute_command", required=True)
    cr = cp_sub.add_parser(
        "reconcile",
        help="reap expired dispatch leases (dead worker → re-queue), settle completed jobs, and "
        "roll the monthly free-tier budget — run at asr.yml start",
    )
    cr.add_argument("--site-config", default="config/site_config.yml")
    cr.add_argument("--config-dir", default="config")
    cr.add_argument("--output-dir", default="docs")
    cr.add_argument("--base-url", help="base URL (for resolving cloud storage)")
    cr.add_argument(
        "--dry-run", action="store_true", help="report leased/expired counts; write nothing"
    )
    cps = cp_sub.add_parser(
        "plan-shards",
        help="create one source-atomic shard assignment from the currently restored state snapshot",
    )
    cps.add_argument("--lane", choices=["audio", "transcribe", "align"], required=True)
    cps.add_argument("--shards", type=int, required=True, metavar="N")
    cps.add_argument("--output", required=True, metavar="PATH")
    cps.add_argument(
        "--matrix-output",
        metavar="PATH",
        help="also write a GitHub Actions matrix containing only positive-load shards",
    )
    cps.add_argument(
        "--restore-state",
        action="store_true",
        help="pull the canonical durable state once before planning",
    )
    cps.add_argument("--site-config", default="config/site_config.yml")
    cps.add_argument("--config-dir", default="config")
    cps.add_argument("--output-dir", default="docs")
    cps.add_argument("--base-url", help="base URL (for resolving cloud storage)")
    crt = cp_sub.add_parser(
        "reclaim-transcript",
        help="re-adopt an ASR artifact already in storage whose record transcript block was "
        "lost (e.g. GH#833) -- never re-transcribes; dry-run unless --write is passed",
    )
    crt.add_argument("--source-key", required=True)
    crt.add_argument("--episode-uid", required=True)
    crt.add_argument("--write", action="store_true", help="actually push the reclaimed record")
    crt.add_argument("--site-config", default="config/site_config.yml")
    crt.add_argument("--config-dir", default="config")
    crt.add_argument("--output-dir", default="docs")
    crt.add_argument("--base-url", help="base URL (for resolving cloud storage)")
    caud = cp_sub.add_parser(
        "asr-audit",
        help="scan stored ASR transcripts for batched-decode loops and invented fragments and "
        "repair them by sequential re-decode (review/67 §5.13); dry-run unless --write",
    )
    caud.add_argument("--source-key", help="audit one source only")
    caud.add_argument("--episode-uid", help="audit one episode only")
    caud.add_argument("--max-episodes", type=int, default=150, help="transcripts per run")
    caud.add_argument(
        "--time-budget-minutes",
        type=float,
        default=0,
        help="stop starting new episodes after this long (0 = no limit)",
    )
    caud.add_argument("--force", action="store_true", help="re-audit already-audited transcripts")
    caud.add_argument("--write", action="store_true", help="upload repairs and update records")
    caud.add_argument("--report", metavar="PATH", help="write the findings as JSON")
    caud.add_argument(
        "--low-confidence-config",
        default="config/asr_low_confidence.yml",
        help="unintelligible-audio flag settings (GH#3215)",
    )
    caud.add_argument("--site-config", default="config/site_config.yml")
    caud.add_argument("--config-dir", default="config")
    caud.add_argument("--output-dir", default="docs")
    caud.add_argument("--base-url", help="base URL (for resolving cloud storage)")
    rwl = cp_sub.add_parser(
        "requeue-failed-work-leases",
        help="reopen terminal failed leases for one transcript work class; dry-run unless --write",
    )
    rwl.add_argument(
        "--work-class",
        required=True,
        choices=(
            "transcript-asr",
            "transcript-asr-comparison",
            "transcript-align",
            "provider-transcript-align",
            "provider-transcript-diarize",
        ),
    )
    rwl.add_argument("--write", action="store_true", help="actually requeue failed leases")
    rwl.add_argument(
        "--source-key",
        action="append",
        default=None,
        help="limit recovery to this source key (repeatable; default is every source)",
    )
    rwl.add_argument("--site-config", default="config/site_config.yml")
    rwl.add_argument("--config-dir", default="config")
    rwl.add_argument("--output-dir", default="docs")
    rwl.add_argument("--base-url", help="base URL (for resolving cloud storage)")
    ciw = cp_sub.add_parser(
        "run-internal-worker",
        help="run one pull/claim transcribe worker inside GitHub Actions until the stop budget",
    )
    ciw.add_argument("--site-config", default="config/site_config.yml")
    ciw.add_argument("--config-dir", default="config")
    ciw.add_argument("--output-dir", default="docs")
    ciw.add_argument("--base-url", help="base URL (for resolving cloud storage)")
    ciw.add_argument("--owner", help="override the worker owner identity")
    ciw.add_argument("--max-claims", type=int, metavar="N")
    ciw.add_argument(
        "--max-scan",
        type=int,
        metavar="N",
        help="maximum lease probes, including denials (default: 256; env/policy override; 0: none)",
    )

    kd = cp_sub.add_parser(
        "kaggle-dispatch",
        help="claim items and push one Kaggle T4 x2 kernel run (review/73)",
    )
    kd.add_argument("--site-config", default="config/site_config.yml")
    kd.add_argument("--config-dir", default="config")
    kd.add_argument("--output-dir", default="docs")
    kd.add_argument("--base-url", help="base URL (for resolving cloud storage)")
    kd.add_argument("--kernel-id", help="<owner>/<slug> (default: $KAGGLE_KERNEL_ID)")
    kd.add_argument("--script", default="workers/kaggle-asr/run.py")
    kd.add_argument("--max-items", type=int, metavar="N", help="cap the run (canaries)")
    kd.add_argument(
        "--shuffle",
        action="store_true",
        help="randomize the item order and keep it in the kernel (profiling batches)",
    )
    kd.add_argument(
        "--precompute",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="run VAD and mel features in the kernel's prefetch threads "
        "(default: on when decoding is batched)",
    )
    kd.add_argument(
        "--dry-run", action="store_true", help="plan the run; claim, reserve and push nothing"
    )
    kh = cp_sub.add_parser(
        "kaggle-harvest",
        help="verify, promote and adopt staged Kaggle results; settle leases and quota",
    )
    kh.add_argument("--site-config", default="config/site_config.yml")
    kh.add_argument("--config-dir", default="config")
    kh.add_argument("--output-dir", default="docs")
    kh.add_argument("--base-url", help="base URL (for resolving cloud storage)")
    cp_sub.add_parser("kaggle-quota", help="print this week's Kaggle GPU quota (review/73)")

    tq = sub.add_parser(
        "transcript-quality",
        help="H15 transcript quality workflow: sample, evaluate, package review, ingest review",
    )
    tq.add_argument("transcript_quality_args", nargs=argparse.REMAINDER)

    audit_parser = sub.add_parser(
        "judge-audit", help="weekly blind human audit of the judge stack (review/53 PR6)"
    )
    audit_parser.add_argument("judge_audit_args", nargs=argparse.REMAINDER)
    r7 = sub.add_parser(
        "speaker-review", help="maintain R7 golden voice references and calibration"
    )
    r7.add_argument("speaker_review_args", nargs=argparse.REMAINDER)
    ar = sub.add_parser(
        "availability-review", help="ingest an authenticated H16 availability review"
    )
    ar.add_argument("availability_review_args", nargs=argparse.REMAINDER)
    sb = sub.add_parser(
        "speaker-benchmark", help="compare pyannote and WeSpeaker against private gold"
    )
    sb.add_argument("speaker_benchmark_args", nargs=argparse.REMAINDER)

    args = parser.parse_args(argv)

    if args.command == "llm-ingress-status":
        return _llm_ingress_status(args)

    if args.command == "bodies":
        return _bodies(args)

    if args.command == "doctor":
        return _doctor(args)

    if args.command == "migrate-source-report":
        return _migrate_source_report(args)

    if args.command == "report":
        return _report(args)

    if args.command == "h16-report":
        return _h16_report(args)

    if args.command == "search-index":
        from citypods.search import build_search_site

        outcome = build_search_site(
            state_dir=args.state_dir,
            output_dir=args.output_dir,
            site_config_path=args.site_config,
            config_dir=args.config_dir,
            base_url=args.base_url,
            context_path=args.context_path,
        )
        print(f"search: {outcome}")
        return 0

    if args.command == "build":
        if (args.skip_search or args.search_context_output) and args.phase != "render":
            parser.error("search handoff options require --phase render")
        return _run_build(args, phase=args.phase, dry_run=args.dry_run)

    if args.command == "enrich":
        return _run_build(args, phase="enrich", dry_run=args.dry_run)

    if args.command == "rebuild-audio":
        return _rebuild_audio(args)

    if args.command == "asr-bench":
        return _asr_bench(args)

    if args.command == "validate-build":
        return _validate_build(args)

    if args.command == "compute":
        if args.compute_command == "reconcile":
            return _compute_reconcile(args)
        if args.compute_command == "plan-shards":
            return _compute_plan_shards(args)
        if args.compute_command == "reclaim-transcript":
            return _compute_reclaim_transcript(args)
        if args.compute_command == "asr-audit":
            return _compute_asr_audit(args)
        if args.compute_command == "requeue-failed-work-leases":
            return _compute_requeue_failed_work_leases(args)
        if args.compute_command == "run-internal-worker":
            return _compute_run_internal_worker(args)
        if args.compute_command == "kaggle-dispatch":
            return _compute_kaggle_dispatch(args)
        if args.compute_command == "kaggle-harvest":
            return _compute_kaggle_harvest(args)
        if args.compute_command == "kaggle-quota":
            return _compute_kaggle_quota()
    if args.command == "transcript-quality":
        return _transcript_quality(args)
    if args.command == "judge-audit":
        from citypods.judging import audit_cli

        return audit_cli.main(args.judge_audit_args)
    if args.command == "speaker-review":
        from citypods import speaker_review

        return speaker_review.main(args.speaker_review_args)
    if args.command == "availability-review":
        from citypods import availability_review

        return availability_review.main(args.availability_review_args)
    if args.command == "speaker-benchmark":
        from citypods import speaker_benchmark

        return speaker_benchmark.main(args.speaker_benchmark_args)

    return 0


def _transcript_quality(args) -> int:
    from citypods import transcript_quality

    return transcript_quality.main(args.transcript_quality_args)


def _parse_shard(spec: str | None) -> tuple[int, int] | None:
    """Parse a ``--shard K/N`` spec into ``(k, n)``; ``None`` for no sharding."""
    if not spec:
        return None
    try:
        k_str, n_str = spec.split("/", 1)
        k, n = int(k_str), int(n_str)
    except ValueError as exc:
        raise SystemExit(f"--shard must be K/N (e.g. 0/4), got {spec!r}") from exc
    if not (n >= 1 and 0 <= k < n):
        raise SystemExit(f"--shard {spec} out of range: need N>=1 and 0<=K<N")
    return (k, n)


def _run_build(args, *, phase: str, dry_run: bool) -> int:
    # GH#377: convert SIGTERM (GitHub cancel, lost-comms) into the existing graceful-stop path so
    # in-flight workers defer and the build still persists records + writes a run-history entry on
    # the way out, instead of the process dying mid-queue with everything since the last persist
    # lost. Installed only here at the CLI entry, never in importable library code.
    install_signal_handlers()
    results = build(
        site_config_path=args.site_config,
        config_dir=args.config_dir,
        output_dir=args.output_dir,
        base_url=args.base_url,
        only_slug=args.city,
        dry_run=dry_run,
        chapters_cap=args.chapters_cap,
        phase=phase,
        shard=_parse_shard(getattr(args, "shard", None)),
        source=getattr(args, "source", None),
        lane=getattr(args, "lane", None),
        no_refresh=getattr(args, "no_refresh", False),
        shard_plan_path=getattr(args, "shard_plan", None),
        state_snapshot_restored=getattr(args, "state_snapshot_restored", False),
        skip_search=getattr(args, "skip_search", False),
        search_context_output=getattr(args, "search_context_output", None),
    )
    built = sum(r.status == "built" for r in results)
    skipped = sum(r.status == "skipped" for r in results)
    held = sum(r.status == "held" for r in results)
    errors = [r for r in results if r.status == "error"]
    for r in results:
        mark = {"built": "✓", "skipped": "·", "held": "⏸", "error": "✗"}.get(r.status, "?")
        extra = f" ({r.episode_count} eps)" if r.status == "built" else ""
        if r.status in ("error", "held") and r.detail:
            extra = f" — {r.detail}"
        print(f"  {mark} {r.slug}{extra}")
    suffix = " (dry run)" if dry_run else ""
    held_part = f", {held} held" if held else ""
    print(f"\n{built} built, {skipped} skipped{held_part}, {len(errors)} errors{suffix}")
    if errors:
        return 1
    # GH#377: a run cut short by SIGTERM persisted what it could, but it did NOT finish the backlog.
    # Surface it as the conventional 128+SIGTERM(15) code so `continue-on-error` / log readers don't
    # mistake a killed run for a clean success. A graceful wall-clock/superseded yield is *not* an
    # interrupt and still returns 0.
    if interrupt_requested():
        print("interrupted by signal — partial run persisted; exiting 143")
        return 143
    return 0


def _report(args) -> int:
    from pathlib import Path

    from citypods.report import (
        build_report,
        build_status,
        to_admin_html,
        to_markdown,
        to_status_html,
    )
    from citypods.state import resolve_state_dir

    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    output_dir = Path(args.output_dir)
    state_dir = resolve_state_dir(site_config, output_dir)

    report = build_report(cities, site_config=site_config, state_dir=state_dir)

    admin = output_dir / "admin"
    admin.mkdir(parents=True, exist_ok=True)
    (admin / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    (admin / "index.html").write_text(to_admin_html(report))

    status = build_status(cities, site_config=site_config, state_dir=state_dir)
    admin_status = admin / "status"
    admin_status.mkdir(parents=True, exist_ok=True)
    (admin_status / "index.html").write_text(to_status_html(status))
    (admin_status / "status.json").write_text(json.dumps(status, indent=2) + "\n")

    md = to_markdown(report)
    if args.markdown:
        print(md)
    else:
        c = report["current"]
        print(
            f"{report['generated_for_feeds']} feeds · {c['storage_gb']:.1f} GB "
            f"(${c['monthly_cost_usd']:.2f}/mo) · {c['per_run_throughput']}/run · "
            f"backfill {c['full_backfill_days']:.0f}d → wrote {admin}/index.html + report.json"
        )
    return 0


def _h16_report(args) -> int:
    from pathlib import Path

    from citypods.h16_report import build_h16_report, to_markdown, write_h16_report

    report = build_h16_report(
        Path(args.input_dir),
        run_id=args.run_id,
        site_config_path=Path(args.site_config),
        expected_shards=args.expected_shards,
    )
    write_h16_report(report, Path(args.output_dir))
    if args.markdown:
        print(to_markdown(report), end="")
    return 0


def _asr_bench(args) -> int:
    from citypods.bench import run_bench

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    return run_bench(
        city_slug=args.city,
        episode_uid=args.uid,
        models=models,
        site_config_path=args.site_config,
        config_dir=args.config_dir,
        output_dir=args.output_dir,
        cpu_threads=args.cpu_threads,
        beam_size=args.beam_size,
        device=args.device,
        batch_sizes=args.batch_sizes,
        reference_file=args.reference_file,
        vtt_dir=args.vtt_dir,
    )


def _llm_ingress_status(args: argparse.Namespace) -> int:
    """Print each lane's admission preflight; always exits 0 (a closed lane is not a failure).

    The operator view of the preflight ``build()`` runs for each enabled lane: why a lane is closed
    (daily DO row budget, pending-queue cap, daily job cap, the lane's own budget, or an
    unavailable preflight). The ``--github-output`` flag lets a workflow branch on it. If the
    configured Worker cannot report its budget, the affected lane reports closed.
    """
    from citypods.compute.llm import dispatch_v2_ingress_open

    any_open = False
    for purpose in args.purpose:
        is_open, status = dispatch_v2_ingress_open(purpose)
        any_open = any_open or is_open
        reasons = ", ".join((status or {}).get("reasons") or []) or "-"
        rows = ((status or {}).get("row_budget") or {}).get("rows_written_today")
        print(
            f"{purpose}: {'open' if is_open else 'closed'} (reasons: {reasons}; "
            f"DO rows written today: {rows if rows is not None else 'unknown'})",
            flush=True,
        )
        if status is not None:
            print(json.dumps(status, sort_keys=True), flush=True)
    output_path = os.environ.get("GITHUB_OUTPUT")
    if args.github_output and output_path:
        with open(output_path, "a", encoding="utf-8") as handle:
            handle.write(f"open={'true' if any_open else 'false'}\n")
    return 0


def _bodies(args) -> int:
    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    city = next((c for c in cities if c.slug == args.slug), None)
    if city is None:
        print(f"no city with slug {args.slug!r}")
        return 1

    episodes = get_provider(city.provider).fetch_episodes(city.source)
    counts: dict[str, int] = collections.Counter(e.body or "(unknown)" for e in episodes)
    latest: dict[str, object] = {}
    for e in episodes:
        key = e.body or "(unknown)"
        if key not in latest or e.published > latest[key]:
            latest[key] = e.published

    print(f"{len(episodes)} meetings across {len(counts)} bodies in {args.slug}:")
    print(f"(denylist: {city.body_exclude or '(none)'} — ✗ = excluded from feeds)\n")
    print(f"  {'':1} {'count':>5}  {'latest':<12}  body")
    for body, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        mark = "✗" if is_excluded(body, city.body_exclude) else "✓"
        print(f"  {mark} {n:>5}  {latest[body].date()!s:<12}  {body}")
    return 0


def _doctor(args) -> int:
    from citypods.audit import audit_all

    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    if args.city:
        cities = filter_city_configs(cities, args.city)
        if not cities:
            print(f"no feed or city entity with slug {args.city!r}")
            return 1

    findings = audit_all(cities, site_config=site_config, check_enclosures_net=args.enclosures)
    if not findings:
        print(f"✓ no issues across {len(cities)} feed(s)")
        return 0

    icon = {"error": "✗", "warn": "⚠"}
    for f in sorted(findings, key=lambda f: (f.severity != "error", f.slug, f.check)):
        print(f"  {icon.get(f.severity, '?')} {f.slug} [{f.check}] {f.message}")
    errors = sum(f.severity == "error" for f in findings)
    print(f"\n{len(findings)} finding(s): {errors} error(s), {len(findings) - errors} warning(s)")
    return 1 if errors else 0


def _migrate_source_report(args) -> int:
    """Read-only provider cutover report; nonzero means the migration is not safe to merge."""
    from datetime import date
    from pathlib import Path

    from citypods.migration import compare_provider_migration
    from citypods.records import assign_uids, load_records, source_key
    from citypods.state import resolve_state_dir

    try:
        cutover = date.fromisoformat(args.cutover)
    except ValueError:
        print("error: --cutover must be YYYY-MM-DD", file=sys.stderr)
        return 2

    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    city = next((item for item in cities if item.slug == args.city), None)
    if city is None:
        print(f"error: no feed with exact slug {args.city!r}", file=sys.stderr)
        return 2
    if not city.source_id:
        print(
            "error: candidate config must pin source_id to the existing record namespace",
            file=sys.stderr,
        )
        return 2

    state_dir = (
        Path(args.state_dir)
        if args.state_dir
        else resolve_state_dir(site_config, Path(args.output_dir))
    )
    archive = load_records(state_dir, source_key(city))
    if not archive:
        print(
            f"error: no archive found for source_id {city.source_id!r} under {state_dir}",
            file=sys.stderr,
        )
        return 2

    try:
        episodes = get_provider(city.provider).fetch_episodes(city.source)
        assign_uids(city, episodes)
        report = compare_provider_migration(city, episodes, archive, cutover=cutover)
    except (ProviderError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        verdict = "READY" if report.ready else "BLOCKED"
        print(f"provider migration {verdict}: {report.slug} ({report.mode})")
        print(
            f"archive={report.archive_count} candidate={report.candidate_count} "
            f"projected={report.projected_count} matched={len(report.matched_history)} "
            f"new={len(report.new_episodes)} ambiguous={len(report.ambiguous_history)} "
            f"overrides={len(report.overrides_applied)}"
        )
        for item in report.ambiguous_history:
            print(
                f"  ambiguous pre-cutover: guid={item.guid} uid={item.uid} "
                f"published={item.published} title={item.title!r}"
            )
        for message in report.invalid_overrides:
            print(f"  invalid override: {message}")
        for uid, guids in sorted(report.duplicate_uids.items()):
            print(f"  duplicate uid: {uid} <- {', '.join(guids)}")
    return 0 if report.ready else 2


def _rebuild_audio(args) -> int:
    """Stamp the audio_rebuild nonce on a predicate-selected set (case 2: encode-path bug)
    or drop corrupt audio objects (case 1: bad bytes, correct recipe).

    The three blast radii (design doc §4):
      1. --drop-object: delete the object + clear the audio pointer → same key re-encodes.
      2. --reason TOKEN: stamp the nonce → new spec hash → new key → stamped-only re-encodes.
      3. AUDIO_PIPELINE_VERSION bump (not this command): re-encodes the whole catalog.
    """
    from datetime import UTC, datetime
    from pathlib import Path

    from citypods.records import load_records, save_records, source_key
    from citypods.state import resolve_state_dir
    from citypods.storage import make_storage

    drop = args.drop_object
    reason = args.reason or ""

    if not drop and not reason:
        print("error: --reason TOKEN is required (or use --drop-object for case 1)")
        return 1
    if drop and reason:
        print("error: --drop-object and --reason are mutually exclusive")
        return 1

    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    output_dir = Path(args.output_dir)
    state_dir = resolve_state_dir(site_config, output_dir)

    storage = None
    if drop:
        base_url = getattr(args, "base_url", None) or site_config.get("base_url", "")
        storage = make_storage(site_config, base_url, output_dir)

    # Parse date bounds (inclusive, either optional → open-ended)
    after: datetime | None = None
    before: datetime | None = None
    try:
        if args.encoded_after:
            after = datetime.fromisoformat(args.encoded_after).replace(tzinfo=UTC)
        if args.encoded_before:
            before = datetime.fromisoformat(args.encoded_before).replace(tzinfo=UTC)
    except ValueError as exc:
        print(f"error: invalid date: {exc}")
        return 1

    target_uids: set[str] = set(args.uids or [])
    target_source = args.source
    target_body = args.body

    # Guard the foot-gun: stamping the nonce, or dropping object pointers, with no selector
    # would hit the ENTIRE catalog — the blunt blast radius the nonce is meant to be the
    # scalpel against. Require an explicit --all to do that on purpose.
    has_selector = bool(target_uids or target_source or target_body or after or before)
    if not has_selector and not args.all:
        if drop:
            print(
                "error: --drop-object with no selector would clear every audio object pointer. "
                "Pass a selector (--uid/--source/--body/--encoded-after/--encoded-before), "
                "or --all to deliberately rebuild the whole catalog."
            )
            return 1
        print(
            "error: --reason with no selector would stamp every episode for re-encode. "
            "Pass a selector (--uid/--source/--body/--encoded-after/--encoded-before), "
            "or --all to deliberately rebuild the whole catalog."
        )
        return 1

    total_matched = 0
    total_sources = 0

    for city in cities:
        key = source_key(city)
        if target_source and key != target_source:
            continue
        records = load_records(state_dir, key)
        if not records:
            continue

        changed: dict[str, dict] = {}
        for uid, rec in records.items():
            # uid filter
            if target_uids and uid not in target_uids:
                continue
            # body filter
            if target_body and (rec.get("body") or "").lower() != target_body.lower():
                continue
            # date range filter (records without encode_time are excluded from date-range selects)
            audio = rec.get("audio") or {}
            encode_time_str = audio.get("encode_time")
            if after or before:
                if not encode_time_str:
                    continue  # unknown encode time — exclude conservatively
                try:
                    encode_time = datetime.fromisoformat(encode_time_str).replace(tzinfo=UTC)
                except ValueError:
                    continue
                if after and encode_time < after:
                    continue
                if before and encode_time > before:
                    continue

            total_matched += 1
            rec = dict(rec)  # shallow copy before mutation

            if drop:
                obj_key = audio.get("key")
                if obj_key and storage and hasattr(storage, "delete"):
                    if not args.dry_run:
                        try:
                            storage.delete(obj_key)
                        except Exception as exc:  # noqa: BLE001
                            print(f"  warn: could not delete {obj_key}: {exc}")
                    else:
                        print(f"  [dry-run] would delete object {obj_key}")
                # Clear the audio pointer so next build re-encodes the same key.
                rec["audio"] = {
                    k: v
                    for k, v in audio.items()
                    if k not in ("key", "url", "spec_hash", "encode_time", "duration_served")
                }
                rec["audio"]["attempts"] = 0
                rec["audio"]["last_attempt"] = None
                rec["audio"]["error"] = None
            else:
                # Stamp the nonce: changes audio_spec_hash → new object key → re-encode.
                new_audio = dict(audio)
                new_audio["rebuild"] = reason
                rec["audio"] = new_audio

            changed[uid] = rec

        if changed:
            total_sources += 1
            merged = {**records, **changed}
            if not args.dry_run:
                save_records(state_dir, key, merged)
            action = "drop-object" if drop else f"nonce={reason!r}"
            print(
                f"  {'[dry-run] ' if args.dry_run else ''}"
                f"{city.slug} ({key}): {len(changed)} episode(s) [{action}]"
            )

    suffix = " (dry run)" if args.dry_run else ""
    print(f"\n{total_matched} episode(s) across {total_sources} source(s) updated{suffix}")
    return 0


def _compute_reconcile(args) -> int:
    """Reap expired dispatch leases (dead worker → re-queue), settle completed jobs, and roll the
    monthly free-tier budget. Run at ``asr.yml`` start so a crashed worker's slot/budget is
    reclaimed before the run dispatches more work (H14a)."""
    from datetime import UTC, datetime
    from pathlib import Path

    from citypods.compute import reconcile_compute
    from citypods.compute.budget import load_budget, load_budget_cas, storage_supports_cas
    from citypods.ops.workqueue import (
        is_leased,
        load_manifest,
        rebuild_manifest_from_state,
        save_manifest,
    )
    from citypods.state import resolve_state_dir
    from citypods.statesync import ensure_remote_manifest, pull_state, push_state
    from citypods.storage import make_storage

    site_config = load_site_config(args.site_config)
    output_dir = Path(args.output_dir)
    state_dir = resolve_state_dir(site_config, output_dir)
    base_url = getattr(args, "base_url", None) or site_config.get("base_url", "")
    storage = make_storage(site_config, base_url, output_dir)
    # The Stage-2 work-lease reaper stays dormant until external pull workers (H14b/H14c) claim
    # against the ledger; until then sweeping it is pointless backlog-scaled GETs (review/18 §4.2).
    # Lives under `defaults:` in site_config.yml (sibling to `compute_backend`), not the document
    # root — GH#706 §6(b) found this read at the root silently defaulted to False in production
    # for the life of the flag, so the sweep never actually ran despite the config saying `true`.
    sweep_work_leases = bool(
        (site_config.get("defaults") or {}).get("work_lease_reaper_enabled", False)
    )
    # GH#1018: the active-lease index sweep is the default once the reaper is on; flip to False
    # only as a rollback if the index ever needs to be bypassed without a code change.
    use_lease_index = bool(
        (site_config.get("defaults") or {}).get("work_lease_index_enabled", True)
    )

    if args.dry_run:
        # Predict what a real run would reap WITHOUT touching durable or real local state. A real
        # reconcile pulls the durable snapshot first, so mirror it: pull into a throwaway dir and
        # read the manifest there; read the budget from R2 (CAS) when available, else from the same
        # pulled snapshot. Keeps the manifest and budget views consistent (both durable) instead of
        # mixing a durable budget with a possibly-stale local work.json.
        import tempfile

        from citypods.compute.dispatch import (
            REAPABLE_WORK_CLASSES,
            _transcript_artifact_present,
        )
        from citypods.ops import work_leases
        from citypods.ops.work_leases import integrity_partition_for
        from citypods.ops.work_leases import reap as reap_work_leases
        from citypods.ops.work_leases import reap_indexed as reap_work_leases_indexed

        now = datetime.now(UTC)
        cas = storage_supports_cas(storage)
        lease_preview = {"completed": 0, "requeued": 0, "in_flight": 0}
        with tempfile.TemporaryDirectory() as td:
            snapshot = Path(td)
            pull_state(storage, snapshot)
            manifest = load_manifest(snapshot)
            leased = [wi for wi in manifest if wi.lease_owner]
            budget = load_budget_cas(storage)[0] if cas else load_budget(snapshot)
            if cas and sweep_work_leases:
                # Read-only preview of the Stage-2 work-lease sweep the real reconcile would do, so
                # the dry-run output matches it (not just legacy work.json leases). Gated by the
                # same flags, so the preview reflects whether the reaper (and which sweep) is
                # actually enabled.
                candidates = [
                    (wi.source_key, wi.episode_uid)
                    for wi in manifest
                    if wi.work_class in REAPABLE_WORK_CLASSES and wi.state != "done"
                ]
                pending_keys = set(candidates)
                diarize_candidates = [
                    (
                        work_leases.lease_source_key(wi.source_key, "transcript-diarize"),
                        wi.episode_uid,
                    )
                    for wi in manifest
                    if wi.work_class == "transcript-diarize" and wi.state != "done"
                ]
                diarize_pending_keys = {
                    (wi.source_key, wi.episode_uid)
                    for wi in manifest
                    if wi.work_class == "transcript-diarize" and wi.state != "done"
                }
                diarize_done_keys = {
                    (wi.source_key, wi.episode_uid)
                    for wi in manifest
                    if wi.work_class == "transcript-diarize" and wi.state == "done"
                }
                work_classes_by_key: dict[tuple[str, str], set[str]] = {}
                for wi in manifest:
                    if wi.work_class in REAPABLE_WORK_CLASSES:
                        work_classes_by_key.setdefault((wi.source_key, wi.episode_uid), set()).add(
                            wi.work_class
                        )

                def artifact_present(source_key: str, uid: str) -> bool:
                    base_sk, ns_class = work_leases.split_lease_source_key(source_key)
                    if ns_class == "transcript-diarize":
                        return (base_sk, uid) in diarize_done_keys
                    return _transcript_artifact_present(
                        storage, source_key, uid, work_classes_by_key.get((source_key, uid))
                    )

                def manifest_pending(source_key: str, uid: str) -> bool:
                    base_sk, ns_class = work_leases.split_lease_source_key(source_key)
                    if ns_class == "transcript-diarize":
                        return (base_sk, uid) in diarize_pending_keys
                    return (source_key, uid) in pending_keys

                if use_lease_index:
                    lease_preview = reap_work_leases_indexed(
                        storage,
                        artifact_present=artifact_present,
                        now=now,
                        dry_run=True,
                        integrity_candidates=candidates + diarize_candidates,
                        integrity_partition=integrity_partition_for(now),
                        manifest_pending=manifest_pending,
                    )
                else:
                    lease_preview = reap_work_leases(
                        storage,
                        candidates,
                        artifact_present=artifact_present,
                        now=now,
                        dry_run=True,
                        manifest_pending=manifest_pending,
                    )
                    if diarize_candidates:
                        diar_preview = reap_work_leases(
                            storage,
                            diarize_candidates,
                            artifact_present=artifact_present,
                            now=now,
                            dry_run=True,
                            manifest_pending=manifest_pending,
                        )
                        for k in ("completed", "requeued", "in_flight"):
                            lease_preview[k] = lease_preview.get(k, 0) + diar_preview.get(k, 0)
        expired = sum(1 for wi in leased if not is_leased(wi, now=now))
        reservations = sum(led.inflight_count for led in budget.backends.values())
        print(
            f"compute reconcile (dry run): {len(leased)} leased "
            f"({expired} expired → would reap), {reservations} budget reservation(s); "
            f"work-leases would: {lease_preview['requeued']} requeue, "
            f"{lease_preview['completed']} settle ({lease_preview['in_flight']} in-flight)"
        )
        return 0

    # Operate on the durable (bucket) state: pull the snapshot, reconcile, push back only the
    # files reconcile owns (so it never clobbers records). On a CAS backend the budget ledger is
    # written directly by reconcile via CAS and push_state skips it (CAS-managed); on a non-CAS
    # backend (plain B2 / local) it rides this bulk push as before. No-op for a sync-less backend.
    pull_state(storage, state_dir)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    save_manifest(
        state_dir,
        rebuild_manifest_from_state(cities, site_config=site_config, state_dir=state_dir),
    )
    summary = reconcile_compute(
        state_dir, storage, sweep_work_leases=sweep_work_leases, use_lease_index=use_lease_index
    )
    # If the R2 catalog manifest is missing, pull_state() above restored the complete durable
    # snapshot from B2's listing. Seed the complete R2 index before the scoped work.json push, or
    # that push could publish only its owned subset and hide the other B2 state files from workers.
    ensure_remote_manifest(storage, state_dir)
    push_state(storage, state_dir, only_prefixes=["work.json", "compute_budget.json"])
    leases = summary.get("leases", {})
    lease_note = (
        f"; work-leases: {leases.get('requeued', 0)} requeued, "
        f"{leases.get('completed', 0)} settled, {leases.get('in_flight', 0)} in-flight"
        if leases
        else ""
    )
    print(
        f"compute reconcile: {summary['reaped']} reaped, {summary['settled']} settled, "
        f"{summary['in_flight']} in-flight{lease_note}"
    )
    return 0


def _compute_requeue_failed_work_leases(args) -> int:
    """Explicitly reopen failed Stage-2 leases for one transcript work class.

    The default is read-only. This is intentionally separate from ``compute reconcile`` so a
    poison item remains terminal until an operator confirms the failure was transient.
    """
    import json
    import tempfile
    from pathlib import Path

    from citypods.compute.dispatch import requeue_failed_work_leases
    from citypods.ops.workqueue import rebuild_manifest_from_state, save_manifest
    from citypods.state import resolve_state_dir
    from citypods.statesync import pull_state
    from citypods.storage import make_storage

    site_config = load_site_config(args.site_config)
    output_dir = Path(args.output_dir)
    state_dir = resolve_state_dir(site_config, output_dir)
    base_url = getattr(args, "base_url", None) or site_config.get("base_url", "")
    storage = make_storage(site_config, base_url, output_dir)
    if storage is None:
        print("error: failed work-lease recovery requires configured storage")
        return 1
    # A dry run must not even rewrite the local snapshot: pull and rebuild into a throwaway
    # directory, then discard it after the read-only lease inspection. Write mode deliberately
    # keeps the existing resolved state directory behavior for the operator's durable operation.
    with tempfile.TemporaryDirectory() as temporary_state:
        recovery_state_dir = state_dir if args.write else Path(temporary_state)
        pull_state(storage, recovery_state_dir)
        cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
        save_manifest(
            recovery_state_dir,
            rebuild_manifest_from_state(
                cities, site_config=site_config, state_dir=recovery_state_dir
            ),
        )
        summary = requeue_failed_work_leases(
            recovery_state_dir,
            storage,
            work_class=args.work_class,
            source_keys=args.source_key,
            dry_run=not args.write,
        )
    summary.update({"work_class": args.work_class, "dry_run": not args.write})
    print(json.dumps(summary, indent=2))
    return 0


def _compute_kaggle_dispatch(args) -> int:
    from citypods.compute.kaggle_dispatch import run_kaggle_dispatch

    summary = run_kaggle_dispatch(
        site_config_path=args.site_config,
        config_dir=args.config_dir,
        output_dir=args.output_dir,
        base_url=args.base_url,
        kernel_id=args.kernel_id,
        script_path=args.script,
        dry_run=args.dry_run,
        max_items=args.max_items,
        shuffle=args.shuffle,
        precompute=args.precompute,
    )
    print(json.dumps(summary, indent=2))
    return 1 if summary.get("status") == "push-failed" else 0


def _compute_kaggle_harvest(args) -> int:
    from citypods.compute.kaggle_harvest import run_kaggle_harvest

    # The adoption path logs with print(); those lines belong on stderr so stdout is only the JSON
    # summary the workflows parse (the canary's completion check read harvest.json and missed the
    # pass where the run finished because log lines preceded the JSON).
    with contextlib.redirect_stdout(sys.stderr):
        summary = run_kaggle_harvest(
            site_config_path=args.site_config,
            config_dir=args.config_dir,
            output_dir=args.output_dir,
            base_url=args.base_url,
        )
    print(json.dumps(summary, indent=2))
    # Untrusted results and unexpected errors fail the run so workflow-health reports them.
    return 1 if summary.get("rejected") or summary.get("errors") else 0


def _compute_kaggle_quota() -> int:
    from dataclasses import asdict

    from citypods.compute.kaggle import KaggleCli

    quota = KaggleCli().quota()
    print(json.dumps(asdict(quota) if quota else {"quota": None}, indent=2))
    return 0 if quota else 1


def _compute_run_internal_worker(args) -> int:
    from citypods.compute.external_worker import run_internal_worker

    install_signal_handlers()
    summary = run_internal_worker(
        owner=args.owner,
        max_claims=args.max_claims,
        max_scan=args.max_scan,
        site_config_path=args.site_config,
        config_dir=args.config_dir,
        output_dir=args.output_dir,
        base_url=args.base_url,
    )
    print(json.dumps(summary, indent=2))
    # A failed recording is retried or settled by its own lease, so a few are a warning. A nonzero
    # exit, which reaches the workflow-health issue, means nothing completed or failures are
    # widespread (more than one attempt in four).
    failed = summary.get("failed") or 0
    # Adopting an already-stored transcript is not an attempt, so it cannot offset a failure.
    completed = (summary.get("completed") or 0) - (summary.get("adopted") or 0)
    if failed and (not completed or failed * 4 > completed + failed):
        return 1
    if failed:
        print(f"::warning::asr-worker: {failed} of {completed + failed} recording(s) failed")
    if interrupt_requested():
        print("interrupted by signal — partial run persisted; exiting 143")
        return 143
    return 0


def _compute_reclaim_transcript(args) -> int:
    """Re-adopt an ASR artifact already uploaded to storage whose record ``transcript`` block was
    lost — e.g. GH#833's owned-block-merge bug, where a better remote plan silently dropped a
    just-written transcript even though the VTT/words artifact had already landed. This never
    re-transcribes: it recomputes the SAME recipe hash the original worker used
    (``_asr_recipe_hash``, deterministic from the current city config + episode fields) and
    re-attaches the existing keys if they're present. Read-only unless ``--write`` is passed."""
    from pathlib import Path

    from citypods.records import (
        episode_to_record,
        load_records,
        protected_blocks_for_lane,
        record_to_episode,
        save_records,
        source_key,
    )
    from citypods.stages import (
        _adopt_asr_keys,
        _asr_object_key,
        _asr_recipe_hash,
        _asr_words_object_key,
    )
    from citypods.state import resolve_state_dir
    from citypods.statesync import pull_state, push_records_merged
    from citypods.storage import make_storage

    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    output_dir = Path(args.output_dir)
    base_url = getattr(args, "base_url", None) or site_config.get("base_url", "")
    storage = make_storage(site_config, base_url, output_dir)
    if storage is None:
        print("error: storage is not configured")
        return 1

    city = next((c for c in cities if source_key(c) == args.source_key), None)
    if city is None:
        print(f"error: no configured city has source_key={args.source_key!r}")
        return 1

    state_dir = resolve_state_dir(site_config, output_dir)
    pull_state(storage, state_dir)
    records = load_records(state_dir, args.source_key)
    rec = records.get(args.episode_uid)
    if rec is None:
        print(f"error: no record for {args.source_key}/{args.episode_uid}")
        return 1

    ep = record_to_episode(rec)
    if ep.transcript_key and ep.transcript_words_key:
        print(
            f"nothing to do: {args.source_key}/{args.episode_uid} already has a transcript "
            f"(key={ep.transcript_key})"
        )
        return 0

    recipe = _asr_recipe_hash(city, ep, None)
    asr_key = _asr_object_key(args.source_key, args.episode_uid, recipe)
    words_key = _asr_words_object_key(args.source_key, args.episode_uid, recipe)
    if not (storage.exists(asr_key) and storage.exists(words_key)):
        print(
            f"error: no existing ASR artifact at recipe={recipe} for "
            f"{args.source_key}/{args.episode_uid} (asr_key={asr_key}) -- nothing to reclaim; "
            "this episode needs to be re-transcribed, not reclaimed"
        )
        return 1

    print(
        f"found existing artifact for {args.source_key}/{args.episode_uid}: "
        f"recipe={recipe} asr_key={asr_key} words_key={words_key}"
    )
    if not args.write:
        print("dry run (pass --write to actually reclaim): would adopt keys and push the record")
        return 0

    _adopt_asr_keys(ep, storage, asr_key, words_key, recipe)
    records[args.episode_uid] = episode_to_record(ep)
    save_records(state_dir, args.source_key, records)
    pushed = push_records_merged(
        storage,
        state_dir,
        [args.source_key],
        protected_blocks=protected_blocks_for_lane("transcribe"),
        lane="transcribe",
        owned_uids={args.source_key: frozenset({args.episode_uid})},
    )
    if pushed != 1:
        print(f"error: failed to push reclaimed record for {args.source_key}/{args.episode_uid}")
        return 1
    print(f"reclaimed transcript for {args.source_key}/{args.episode_uid}")
    return 0


def _compute_asr_audit(args) -> int:
    """Audit stored ASR transcripts for batched-decode failures (review/67 §5.13)."""
    import contextlib
    import tempfile
    from pathlib import Path

    from citypods.state import resolve_state_dir
    from citypods.storage import make_storage

    if args.max_episodes < 1:
        raise SystemExit("--max-episodes must be >= 1")
    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    output_dir = Path(args.output_dir)
    base_url = getattr(args, "base_url", None) or site_config.get("base_url", "")
    storage = make_storage(site_config, base_url, output_dir)
    if storage is None:
        print("error: storage is not configured")
        return 1
    with contextlib.ExitStack() as stack:
        # A dry run must leave nothing behind, including the pulled state.
        if args.write:
            state_dir = resolve_state_dir(site_config, output_dir)
        else:
            state_dir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        return _run_asr_audit(args, storage, state_dir, cities)


def _run_asr_audit(args, storage, state_dir, cities) -> int:
    from pathlib import Path

    from citypods import asr_repair
    from citypods.ops import asr_audit
    from citypods.statesync import pull_state, push_state

    pull_state(storage, state_dir)

    def publish_ledger() -> None:
        if args.write:
            push_state(storage, state_dir, only_paths=[asr_audit.LEDGER_NAME])

    try:
        summary = asr_audit.run_audit(
            storage,
            state_dir,
            cities,
            write=args.write,
            max_episodes=args.max_episodes,
            source_key=args.source_key,
            episode_uid=args.episode_uid,
            force=args.force,
            progress=publish_ledger,
            time_budget_seconds=(args.time_budget_minutes * 60) or None,
            policy=asr_repair.load_low_confidence_policy(
                getattr(args, "low_confidence_config", asr_repair.LOW_CONFIDENCE_POLICY_PATH)
            ),
        )
    finally:
        # Also when the run dies: repairs are already in the records, and the marks are what keep
        # the next run from reading those transcripts again.
        publish_ledger()
    report = summary.as_dict()
    counts = {k: v for k, v in report.items() if k != "episodes"}
    print(f"asr-audit ({'write' if args.write else 'dry run'}): {json.dumps(counts)}")
    print(
        f"asr-audit coverage: {summary.audited} of {summary.eligible} ASR transcripts audited at "
        f"repair v{asr_repair.REPAIR_VERSION} ({summary.eligible - summary.audited} remaining)"
    )
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=1) + "\n")
    # After the ledger and report are written, so an error never loses the rest of the run's work.
    # An errored episode is retried after the ones not yet attempted, so a few are a
    # warning. A nonzero exit, which reaches the workflow-health issue, means errors are widespread.
    if summary.errors > 10 or summary.errors * 10 > summary.scanned:
        return 1
    if summary.errors:
        print(f"::warning::asr-audit: {summary.errors} of {summary.scanned} episode(s) errored")
    return 0


def _compute_plan_shards(args) -> int:
    """Write one deterministic shard plan from the state already restored by reconcile."""
    from pathlib import Path

    from citypods.sharding import create_shard_plan, save_shard_plan
    from citypods.stages import ASR_PIPELINE_VERSION
    from citypods.state import resolve_state_dir
    from citypods.statesync import pull_state
    from citypods.storage import make_storage

    if args.shards < 1:
        raise SystemExit("--shards must be >= 1")
    site_config = load_site_config(args.site_config)
    defaults = site_config.get("defaults", {})
    cities = load_city_configs(args.config_dir, defaults)
    state_dir = resolve_state_dir(site_config, Path(args.output_dir))
    if args.restore_state:
        storage = make_storage(
            site_config, args.base_url or site_config.get("base_url", ""), args.output_dir
        )
        restored = pull_state(storage, state_dir)
        print(f"plan preflight: restored {restored} state file(s)")
    plan = create_shard_plan(
        cities,
        state_dir,
        lane=args.lane,
        num_shards=args.shards,
        defaults=defaults,
        asr_pipeline_version=ASR_PIPELINE_VERSION,
    )
    save_shard_plan(args.output, plan)
    if args.matrix_output:
        from citypods.sharding import matrix_for_plan

        matrix = matrix_for_plan(plan)
        Path(args.matrix_output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.matrix_output).write_text(json.dumps(matrix, sort_keys=True) + "\n")
    loads = [0.0] * plan.num_shards
    for key, owner in plan.assignment.items():
        loads[owner] += plan.weights[key]
    unit_label = "episode" if plan.unit == "episode" else "source"
    print(
        f"compute plan-shards: wrote {len(plan.assignment)} {unit_label}(s) across "
        f"{plan.num_shards} {plan.lane} shard(s) to {args.output}; "
        f"loads={','.join(f'{load:.1f}' for load in loads)}"
    )
    return 0


def _validate_build(args) -> int:
    from pathlib import Path

    from citypods.bodies import record_matches_body, source_body_filter, source_body_inclusions
    from citypods.records import load_records, source_key
    from citypods.validate import validate_build

    output_dir = Path(args.output_dir)
    state_dir = Path(args.state_dir)
    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))

    known_empty: set[str] = set()
    if state_dir.exists():
        for city in cities:
            key = source_key(city)
            records = load_records(state_dir, key)
            body = source_body_filter(city.source)
            inclusions = source_body_inclusions(city.source)
            hosted = sum(
                1
                for r in records.values()
                if record_matches_body(r, body, inclusions) and (r.get("audio") or {}).get("url")
            )
            if hosted == 0:
                known_empty.add(city.slug)

    fatals, warnings = validate_build(output_dir, known_empty)

    for msg in warnings:
        print(f"WARN  {msg}")
    for msg in fatals:
        print(f"ERROR {msg}")

    if fatals:
        print(f"\nvalidate-build: {len(fatals)} fatal error(s), {len(warnings)} warning(s) — FAIL")
        return 1
    if warnings:
        print(f"\nvalidate-build: 0 fatal errors, {len(warnings)} warning(s) — PASS")
    else:
        print(f"validate-build: {sum(1 for _ in output_dir.rglob('*.xml'))} feed(s) valid")
    return 0


if __name__ == "__main__":
    sys.exit(main())
