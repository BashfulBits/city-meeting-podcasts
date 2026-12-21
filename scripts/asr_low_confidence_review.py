#!/usr/bin/env python3
"""Low-confidence audio review (GH#3215): weekly issue, ``/apply`` ingestion, threshold PR.

    weekly --previous prev.json --out-dir DIR [--open-pr]
        Record the ticks in the open review issue (if any), propose a threshold PR when the labels
        are confident, then write the next issue body to DIR/issue.md.
    apply --event EVENT --permission PERM --out result.json [--open-pr]
        A maintainer's ``/apply`` on the review issue: record its ticks, then the same proposal.

State lives in the bucket (``state/asr_low_confidence_review.json`` and ``..._labels.json``);
only those two files are pushed. The issue body is untrusted (see
:mod:`citypods.low_confidence_review`).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from citypods import asr_repair  # noqa: E402
from citypods import low_confidence_review as lcr  # noqa: E402
from citypods.github_permissions import (  # noqa: E402
    RepositoryPermissionError,
    require_repository_write,
)

CONFIG_PATH = ROOT / asr_repair.LOW_CONFIDENCE_POLICY_PATH
STATE_PATHS = [lcr.REVIEW_NAME, lcr.LABELS_NAME]


def _storage(args):
    from citypods.config import load_site_config
    from citypods.storage import make_storage

    site_config = load_site_config(args.site_config)
    storage = make_storage(site_config, site_config.get("base_url", ""), Path(args.output_dir))
    if storage is None:
        raise SystemExit("error: storage is not configured")
    return storage


def _week(now: datetime | None = None) -> str:
    year, week, _ = (now or datetime.now(UTC)).isocalendar()
    return f"{year}-W{week:02d}"


def ingest(state_dir: Path, body: str, *, actor: str, issue: int | None) -> tuple[int, list, int]:
    """Record an issue's ticks; returns (labels changed, problems, decided segments)."""
    review = lcr.load_review(state_dir)
    labels = lcr.load_labels(state_dir)
    parsed = lcr.parse_issue(body, review)
    changed = lcr.record_decisions(labels, review, parsed.decisions, actor=actor, issue=issue)
    lcr.save_labels(state_dir, labels)
    return changed, parsed.problems, len(parsed.decisions)


def _run(cmd: list[str]) -> str:
    done = subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True, text=True, timeout=300)
    return done.stdout.strip()


def open_threshold_pr(s: lcr.Suggestion, issue_url: str) -> str:
    """Edit the config on a deterministic branch from the current checkout and open or update the
    PR. Returns its URL, or "" when the committed value already matches."""
    text = CONFIG_PATH.read_text()
    new = lcr.set_threshold(text, s.best)
    if new == text:
        return ""
    branch = lcr.THRESHOLD_BRANCH
    title = f"chore(asr-audit): low-confidence threshold {s.current:g} → {s.best:g} (GH#3215)"
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(lcr.pr_body(s, issue_url))
        body_file = fh.name
    existing = _run(
        ["gh", "pr", "list", "--head", branch, "--base", "main", "--state", "open"]
        + ["--json", "url,title", "--jq", '.[0] | select(.) | .url + "\t" + .title']
    )
    pr, _, open_title = existing.partition("\t")
    if pr and open_title == title:
        # The open PR already proposes this value from this base: refresh its numbers only, so
        # the branch is not rewritten every week.
        _run(["gh", "pr", "edit", pr, "--body-file", body_file])
        return pr
    CONFIG_PATH.write_text(new)
    _run(["git", "switch", "-C", branch])
    _run(["git", "add", "--", str(CONFIG_PATH.relative_to(ROOT))])
    _run(["git", "config", "user.name", "github-actions[bot]"])
    _run(
        [
            "git",
            "config",
            "user.email",
            "41898282+github-actions[bot]@users.noreply.github.com",
        ]
    )
    _run(["git", "commit", "-m", title])
    _run(["git", "push", "--force", "origin", f"HEAD:{branch}"])
    if pr:
        _run(["gh", "pr", "edit", pr, "--title", title, "--body-file", body_file])
    else:
        pr = _run(
            ["gh", "pr", "create", "--head", branch, "--base", "main", "--title", title]
            + ["--body-file", body_file]
        )
    return pr


def propose(
    state_dir: Path,
    *,
    open_pr: bool,
    issue_url: str = "",
    policy: asr_repair.LowConfidencePolicy | None = None,
) -> tuple[lcr.Suggestion, str]:
    """Fit the threshold against the *committed* policy; open a PR for a confident change. Opening
    the PR edits the config file in the checkout, so a caller that still needs the committed
    policy must load it before calling this."""
    policy = policy or asr_repair.load_low_confidence_policy(CONFIG_PATH)
    s = lcr.suggest_threshold(lcr.load_labels(state_dir), policy.max_mean_p, policy=policy)
    pr = open_threshold_pr(s, issue_url) if s.action == "change" and open_pr else ""
    return s, pr


def _summary(changed: int, decided: int, problems: list, s: lcr.Suggestion, pr: str) -> str:
    lines = [
        f"Recorded {decided} segment decision(s); {changed} labelled minute(s) new or changed."
    ]
    lines += [f"- {p}" for p in problems]
    lines.append("")
    lines.append(f"**Calibration:** {s.status()}")
    if pr:
        lines.append(f"\nThreshold PR: {pr}")
    return "\n".join(lines)


def cmd_apply(args) -> int:
    from citypods.statesync import pull_state, push_state

    event = json.loads(Path(args.event).read_text())
    issue = event.get("issue") or {}
    out: dict = {"accepted": False}
    try:
        require_repository_write(json.loads(Path(args.permission).read_text()))
    except (RepositoryPermissionError, OSError, ValueError) as exc:
        out["comment"] = f"❌ {exc}"
        Path(args.out).write_text(json.dumps(out))
        return 1
    if lcr.ISSUE_MARKER not in str(issue.get("body") or ""):
        out["comment"] = "❌ This is not a low-confidence audio review issue."
        Path(args.out).write_text(json.dumps(out))
        return 1
    storage = _storage(args)
    with tempfile.TemporaryDirectory() as tmp:
        state_dir = Path(tmp)
        pull_state(storage, state_dir, only_paths=STATE_PATHS)
        actor = str((event.get("comment") or {}).get("user", {}).get("login") or "")
        changed, problems, decided = ingest(
            state_dir, str(issue.get("body") or ""), actor=actor, issue=issue.get("number")
        )
        push_state(storage, state_dir, only_paths=[lcr.LABELS_NAME])
        s, pr = propose(state_dir, open_pr=args.open_pr, issue_url=str(issue.get("html_url", "")))
    out.update(accepted=True, comment="✅ " + _summary(changed, decided, problems, s, pr), pr=pr)
    Path(args.out).write_text(json.dumps(out))
    return 0


def _read_sidecar(storage):
    from citypods.ops.asr_audit import _read_bytes

    def read(words_key: str):
        raw = _read_bytes(storage, words_key)
        if raw is None:
            return None
        try:
            doc = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(doc, dict) or doc.get("basis") != "served":
            return None  # times in a source asset could not be listened to on the served audio
        segs = doc.get("segments")
        return segs if asr_repair.validate_segments(segs) is None else None

    return read


def cmd_weekly(args) -> int:
    from citypods.ops.asr_audit import load_ledger
    from citypods.records import load_records
    from citypods.statesync import pull_state, push_state

    previous = json.loads(Path(args.previous).read_text()) if args.previous else None
    if isinstance(previous, list):
        previous = previous[0] if previous else None
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    storage = _storage(args)
    week = _week()
    # Loaded before propose(), which may switch the checkout to the threshold PR's branch: the
    # batch is chosen with the threshold that is actually live.
    policy = asr_repair.load_low_confidence_policy(CONFIG_PATH)
    with tempfile.TemporaryDirectory() as tmp:
        state_dir = Path(tmp)
        pull_state(storage, state_dir)
        changed = decided = 0
        problems: list = []
        if previous and lcr.ISSUE_MARKER in str(previous.get("body") or ""):
            changed, problems, decided = ingest(
                state_dir,
                str(previous["body"]),
                actor="weekly-sweep",
                issue=previous.get("number"),
            )
        issue_url = str((previous or {}).get("url", ""))
        s, pr = propose(state_dir, open_pr=args.open_pr, issue_url=issue_url, policy=policy)
        cache: dict = {}

        def records_for(sk: str):
            if sk not in cache:
                cache[sk] = load_records(state_dir, sk)
            return cache[sk]

        segments = lcr.select_segments(
            load_ledger(state_dir),
            records_for,
            _read_sidecar(storage),
            policy,
            week=week,
            labels=lcr.load_labels(state_dir),
        )
        review = lcr.load_review(state_dir)
        lcr.add_batch(review, segments, week)
        lcr.save_review(state_dir, review)
        push_state(storage, state_dir, only_paths=STATE_PATHS)
    summary = _summary(changed, decided, problems, s, pr) if previous else s.status()
    (out_dir / "summary.md").write_text(summary + "\n")
    if segments:
        body = lcr.render_issue(segments, policy, week=week, status=s.status())
        (out_dir / "issue.md").write_text(body)
        (out_dir / "title.txt").write_text(f"Low-confidence audio review {week}\n")
    print(summary)
    print(f"{len(segments)} segment(s) packaged for {week}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site-config", default="config/site_config.yml")
    parser.add_argument("--output-dir", default="docs")
    sub = parser.add_subparsers(dest="command", required=True)
    w = sub.add_parser("weekly")
    w.add_argument("--previous", help="gh issue list JSON of the open review issue (may be [])")
    w.add_argument("--out-dir", required=True)
    w.add_argument("--open-pr", action="store_true")
    a = sub.add_parser("apply")
    a.add_argument("--event", required=True)
    a.add_argument("--permission", required=True)
    a.add_argument("--out", required=True)
    a.add_argument("--open-pr", action="store_true")
    args = parser.parse_args(argv)
    return cmd_weekly(args) if args.command == "weekly" else cmd_apply(args)


if __name__ == "__main__":
    raise SystemExit(main())
