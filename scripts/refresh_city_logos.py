#!/usr/bin/env python3
"""Reviewed city-logo refresh tool.

Uses the benchmark's winning fallback chain (site_crawl -> site_metadata -> logo_cdn) and
writes proposals for review. It never edits citypods/assets/seals/ and never installs a
logo without an explicit ``approve`` or ``override`` command.

Examples:
    PYTHONPATH=. python scripts/refresh_city_logos.py refresh --city dallas-tx
    PYTHONPATH=. python scripts/refresh_city_logos.py list
    PYTHONPATH=. python scripts/refresh_city_logos.py approve dallas-tx --reviewer eric
    PYTHONPATH=. python scripts/refresh_city_logos.py override dallas-tx \
        --file /path/logo.png --source-url https://... --note "current mark"
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from citypods.city_logos import (
    GuardedFetcher,
    LogoStore,
    LogoSubject,
    RefreshResult,
    run_refresh,
    subject_from_city,
)
from citypods.config import load_city_configs, load_site_config
from citypods.http import make_session
from citypods.logo_review_issues import (
    GitHubClient,
    apply_review_body,
    approval_batch_pr_body,
    approval_branch,
    approval_pr_body,
    approval_pr_title,
    entry_cover_stamp,
    pending_approval_entries,
    publish_proposal,
    render_approval_previews,
)
from citypods.models import City
from citypods.storage.s3 import b2_from_env

ROOT = Path(__file__).resolve().parent.parent


def _selector_tokens(selector: list[str] | None) -> list[str]:
    tokens: list[str] = []
    for item in selector or []:
        tokens.extend(part.strip() for part in str(item).split(",") if part.strip())
    return tokens


def _load_subjects(selector: list[str] | None = None) -> list[LogoSubject]:
    site = load_site_config(ROOT / "config" / "site_config.yml")
    cities = load_city_configs(ROOT / "config", site.get("defaults", {}))
    first_by_entity: dict[str, City] = {}
    for city in cities:
        entity = city.city_entity or city.slug
        first_by_entity.setdefault(entity, city)
    subjects = [subject_from_city(city) for city in first_by_entity.values()]
    if selector is None:
        return sorted(subjects, key=lambda s: s.entity)
    tokens = _selector_tokens(selector)
    if not tokens:
        raise ValueError("no city selection: pass --city values or 'all'")
    if any(token.lower() in ("all", "*") for token in tokens):
        return sorted(subjects, key=lambda s: s.entity)
    wanted = set(tokens)
    matched = [s for s in subjects if s.entity in wanted or s.key in wanted]
    known = {s.entity for s in matched} | {s.key for s in matched}
    unknown = sorted(wanted - known)
    if unknown:
        raise ValueError(f"unknown city entity or key: {', '.join(unknown)}")
    return sorted(matched, key=lambda s: s.entity)


def _find_subject(identifier: str) -> LogoSubject:
    for subject in _load_subjects():
        if identifier in (subject.entity, subject.key):
            return subject
    raise ValueError(f"unknown city entity or key: {identifier}")


def _print_refresh(result: RefreshResult) -> None:
    line = f"{result.entity}: {result.status}"
    if result.method:
        line += f" ({result.method})"
    if result.source_url:
        line += f" {result.source_url}"
    if result.proposal:
        count = len(result.proposal.get("options") or [])
        if count:
            line += f" [{count} options]"
    if result.message:
        line += f" - {result.message}"
    print(line)


def _cmd_refresh(args) -> int:
    if args.publish and not _selector_tokens(args.city):
        print("error: --publish requires at least one --city selection", file=sys.stderr)
        return 2
    subjects = _load_subjects(args.city)
    if not subjects:
        print("no matching city entities", file=sys.stderr)
        return 2
    storage = github = None
    if args.publish:
        storage = b2_from_env()
        if storage is None:
            print(
                "error: --publish needs B2 storage env (B2_ENDPOINT, B2_KEY_ID, "
                "B2_APP_KEY, B2_BUCKET, B2_PUBLIC_BASE_URL)",
                file=sys.stderr,
            )
            return 2
        github = GitHubClient()
    store = LogoStore(work_dir=args.work_dir) if args.work_dir else LogoStore()
    with make_session() as session:
        fetcher = GuardedFetcher(session)
        results = run_refresh(store, subjects, fetcher)
    for result in results:
        _print_refresh(result)
        if args.publish and result.proposal is not None:
            outcome = publish_proposal(
                store,
                result.entity,
                storage=storage,
                github=github,
                skip_unchanged=True,
            )
            _print_publish(outcome)
    errors = sum(1 for r in results if r.status == "error")
    return 1 if errors else 0


def _cmd_list(args) -> int:
    store = LogoStore(work_dir=args.work_dir) if args.work_dir else LogoStore()
    proposals = store.list_proposals()
    if not proposals:
        print("no pending logo proposals")
        return 0
    for p in proposals:
        print(f"{p.get('entity')} [{p.get('key')}] {p.get('reason')}")
        options = p.get("options") or []
        if not options:
            print(
                f"  {p.get('method')} {p.get('width')}x{p.get('height')} <- {p.get('source_url')}"
            )
            continue
        for o in options:
            size = f"{o.get('width')}x{o.get('height')}"
            ratio = o.get("aspect_ratio")
            if ratio:
                size += f" {ratio:.2f} {o.get('aspect', '')}".rstrip()
            mark = " [recommended]" if o.get("recommended") else ""
            print(f"  {o.get('id')}. {o.get('method')} {size}{mark} <- {o.get('source_url')}")
    return 0


def _cmd_approve(args) -> int:
    store = LogoStore(work_dir=args.work_dir) if args.work_dir else LogoStore()
    entry = store.approve(
        args.key,
        option=args.option,
        duotone=args.duotone,
        approved_by=args.reviewer,
        approval_ref=args.approval_ref,
    )
    print(f"approved {entry['entity']} [{entry['key']}]: {entry['image']}")
    if entry.get("method"):
        print(f"method: {entry['method']}")
    print(f"duotone: {bool(entry.get('duotone', False))}")
    print(f"source: {entry['source_url']}")
    return 0


def _cmd_reject(args) -> int:
    store = LogoStore(work_dir=args.work_dir) if args.work_dir else LogoStore()
    if not store.reject(args.key):
        print(f"no pending logo proposal for {args.key!r}", file=sys.stderr)
        return 1
    print(f"rejected proposal for {args.key}")
    return 0


def _cmd_override(args) -> int:
    subject = _find_subject(args.key)
    store = LogoStore(work_dir=args.work_dir) if args.work_dir else LogoStore()
    entry = store.add_override(
        subject,
        args.file,
        source_url=args.source_url or "",
        note=args.note or "",
        duotone=args.duotone,
        added_by=args.reviewer,
    )
    print(f"override saved for {subject.entity} [{subject.key}]: {entry['image']}")
    if entry["source_url"]:
        print(f"source: {entry['source_url']}")
    return 0


def _print_publish(outcome: dict) -> None:
    issue = outcome.get("issue") or {}
    parent = issue.get("parent_issue")
    line = f"{outcome.get('action')} issue {issue.get('url') or issue.get('number')}"
    if parent:
        line += f" (linked under #{parent})" if outcome.get("linked") else f" (parent #{parent})"
    print(line)
    if outcome.get("link_error"):
        print(f"warning: sub-issue link failed: {outcome['link_error']}", file=sys.stderr)


def _cmd_publish(args) -> int:
    storage = b2_from_env()
    if storage is None:
        print(
            "error: publish needs B2 storage env (B2_ENDPOINT, B2_KEY_ID, B2_APP_KEY, "
            "B2_BUCKET, B2_PUBLIC_BASE_URL)",
            file=sys.stderr,
        )
        return 2
    store = LogoStore(work_dir=args.work_dir) if args.work_dir else LogoStore()
    outcome = publish_proposal(
        store,
        args.key,
        storage=storage,
        github=GitHubClient(),
        parent_issue=args.parent_issue,
    )
    _print_publish(outcome)
    return 0


def _cmd_apply_review(args) -> int:
    body = Path(args.body_file).read_text(encoding="utf-8")
    base_manifest = None
    if getattr(args, "base_manifest", None):
        base_manifest = json.loads(Path(args.base_manifest).read_text(encoding="utf-8"))
    store = LogoStore(work_dir=args.work_dir) if args.work_dir else LogoStore()
    storage = b2_from_env()
    result = apply_review_body(
        store,
        body,
        key=args.key,
        actor=args.actor,
        issue_url=args.issue_url or "",
        storage=storage,
    )
    entry = result["entry"]
    decision = result["decision"]
    if base_manifest is not None:
        entries = pending_approval_entries(base_manifest, store.load_manifest())
    else:
        entries = [entry]
    title = approval_pr_title(entries)
    covers_by_key: dict[str, dict[str, str]] = {}
    if storage is not None:
        for pending in entries:
            pending_key = str(pending.get("key") or pending.get("entity") or "")
            try:
                subject = _find_subject(str(pending.get("entity") or pending_key))
                pending_covers = render_approval_previews(
                    store, subject, pending, storage, stamp=entry_cover_stamp(pending)
                )
            except Exception as exc:
                print(f"warning: could not render approval covers: {exc}", file=sys.stderr)
                continue
            if pending_covers:
                covers_by_key[pending_key] = pending_covers
    current_key = str(entry.get("key") or entry.get("entity") or "")
    covers = covers_by_key.get(current_key, {})
    if args.result_file:
        payload = {
            "entity": entry.get("entity"),
            "key": entry.get("key"),
            "image": entry.get("image"),
            "method": entry.get("method"),
            "source_url": entry.get("source_url"),
            "option": decision["option"],
            "duotone": bool(decision["duotone"]),
            "branch": approval_branch(),
            "title": title,
            "covers": covers,
        }
        Path(args.result_file).write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    if args.pr_body_file:
        if base_manifest is not None:
            text = approval_batch_pr_body(entries, covers_by_key=covers_by_key)
        else:
            text = approval_pr_body(
                args.issue_url or "",
                option=decision["option"],
                duotone=bool(decision["duotone"]),
                cover_urls=covers,
            )
        Path(args.pr_body_file).write_text(text, encoding="utf-8")
    print(f"approved {entry['entity']} [{entry['key']}]: {entry['image']}")
    print(f"method: {entry.get('method', '')}")
    print(f"option: {decision['option']} duotone: {decision['duotone']}")
    print(f"source: {entry['source_url']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    work = argparse.ArgumentParser(add_help=False)
    work.add_argument("--work-dir", help="proposal work dir (default .citypods-state/city-logos)")

    p = sub.add_parser("refresh", parents=[work], help="check sources and write proposals")
    p.add_argument(
        "--city",
        action="append",
        help="city entity slug or key (repeatable or comma-separated), or 'all' for every city",
    )
    p.add_argument(
        "--publish",
        action="store_true",
        help="publish each selected city proposal as a GitHub sub-issue (needs --city, B2, "
        "GITHUB_TOKEN; unchanged open reviews skip uploads)",
    )
    p.set_defaults(func=_cmd_refresh)

    p = sub.add_parser("list", parents=[work], help="list pending logo proposals")
    p.set_defaults(func=_cmd_list)

    p = sub.add_parser("approve", parents=[work], help="approve a pending proposal")
    p.add_argument("key", help="city entity slug or author key")
    p.add_argument(
        "--option",
        help="option number or method from the proposal (default: recommended)",
    )
    p.add_argument(
        "--duotone",
        action="store_true",
        help="render the approved logo as a two-color mark with the city palette",
    )
    p.add_argument("--reviewer", default="operator")
    p.add_argument("--approval-ref", default="")
    p.set_defaults(func=_cmd_approve)

    p = sub.add_parser("reject", parents=[work], help="delete a pending proposal")
    p.add_argument("key", help="city entity slug or author key")
    p.set_defaults(func=_cmd_reject)

    p = sub.add_parser("override", parents=[work], help="pin an operator-chosen logo")
    p.add_argument("key", help="city entity slug or author key")
    p.add_argument("--file", required=True, help="local image file (PNG/JPEG/SVG/...)")
    p.add_argument("--source-url", default="", help="URL the image came from (recommended)")
    p.add_argument("--note", default="", help="review note")
    p.add_argument("--duotone", action="store_true", help="render in duotone")
    p.add_argument("--reviewer", default="operator")
    p.set_defaults(func=_cmd_override)

    p = sub.add_parser(
        "publish",
        parents=[work],
        help="upload previews and create/update the GitHub logo review sub-issue",
    )
    p.add_argument("key", help="city entity slug or author key")
    p.add_argument("--parent-issue", type=int, help="parent issue number (auto-detected)")
    p.set_defaults(func=_cmd_publish)

    p = sub.add_parser(
        "apply-review",
        parents=[work],
        help="approve a proposal from a GitHub issue body's checked boxes",
    )
    p.add_argument(
        "key",
        nargs="?",
        help="city entity slug or author key (default: read from the issue marker)",
    )
    p.add_argument("--body-file", required=True, help="downloaded issue body markdown")
    p.add_argument("--issue-url", default="", help="review issue URL for the approval record")
    p.add_argument("--actor", default="operator")
    p.add_argument("--result-file", help="write the approved result as JSON")
    p.add_argument("--pr-body-file", help="write the approval PR body markdown")
    p.add_argument(
        "--base-manifest",
        help="main-branch logo manifest JSON; lists every pending approval and its covers",
    )
    p.set_defaults(func=_cmd_apply_review)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
